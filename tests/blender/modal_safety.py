"""Modal operators: cancel(self, context), idempotent _cleanup, ESC handling order,
non-blocking high-res downloads, zero-image guards and module unregister() cleanup.
"""
import os
import tempfile
import threading
import time
from pathlib import Path
from types import MethodType, SimpleNamespace

import bpy

MODULE = os.environ["ADDON_MODULE"]
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


if MODULE not in bpy.context.preferences.addons:
    bpy.context.preferences.addons.new().module = MODULE

constants = __import__(MODULE + ".constants", fromlist=["x"])
draw_mod = __import__(MODULE + ".operators.op_draw_import_progress", fromlist=["x"])
hi_mod = __import__(MODULE + ".operators.op_view_high_res_previews", fromlist=["x"])

DrawCls = draw_mod.AB_OT_draw_import_progress
HiCls = hi_mod.AB_OT_view_high_res_previews


def bind_stub(cls, method_names, extra=None):
    stub = SimpleNamespace()
    stub.reports = []
    stub.report = lambda *args, **kwargs: stub.reports.append((args, kwargs))
    for name in method_names:
        setattr(stub, name, MethodType(getattr(cls, name), stub))
    if extra:
        for k, v in extra.items():
            setattr(stub, k, v)
    return stub


def event_obj(type_name="MOUSEMOVE", x=0, y=0):
    return SimpleNamespace(
        type=type_name,
        mouse_x=x,
        mouse_y=y,
        mouse_region_x=x,
        mouse_region_y=y,
        value="PRESS" if type_name.endswith("MOUSE") else "NONE",
    )


# Generate a real small PNG on disk so bpy.data.images.load works without GPU.
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    seed_img = bpy.data.images.new("SeedPngGen", 8, 8, alpha=True)
    seed_path = td / "seed.png"
    seed_img.filepath_raw = str(seed_path)
    seed_img.file_format = "PNG"
    seed_img.save()
    bpy.data.images.remove(seed_img)
    png_bytes = seed_path.read_bytes()

    # ---------- A. draw_import_progress ----------------------------------------------
    removed_draw = []
    added_draw = []
    modal_added = []
    cursor_restored = []
    tex_created = []
    cancel_calls = []
    orig_draw = {k: getattr(draw_mod, k) for k in (
        "_add_draw_handler", "_remove_draw_handler", "_add_modal_handler",
        "_image_texture", "_restore_cursor", "get_asset_lists",
    )}
    orig_cancel_task = draw_mod.cancel_task

    try:
        draw_mod._add_draw_handler = lambda cb, args: added_draw.append(("H", len(added_draw) + 1)) or added_draw[-1]
        draw_mod._remove_draw_handler = lambda h: removed_draw.append(h)
        draw_mod._add_modal_handler = lambda ctx, op: modal_added.append(op)
        draw_mod._image_texture = lambda img: tex_created.append(("tex", id(img))) or object()
        draw_mod._restore_cursor = lambda ctx=None: cursor_restored.append(True)
        draw_mod.get_asset_lists = lambda: SimpleNamespace(
            all_assets={
                "ph_fake_mat": SimpleNamespace(preview_file=seed_path),
            }
        )
        draw_mod.cancel_task = lambda name: cancel_calls.append(name) or {"CANCELLED"}

        # 1) cancel() + idempotent cleanup + image removal after dropping textures.
        s1 = bind_stub(DrawCls, ["_invoke", "invoke", "get_task", "modal", "cancel", "finish", "_cleanup", "draw_callback_px"], {
            "task_name": "task_cleanup_one", "asset_id": "ph_fake_mat", "location": (0, 0, 0),
        })
        check("draw_import_progress.invoke returns RUNNING_MODAL and tracks instance",
              s1._invoke(bpy.context, event_obj("INVOKE_DEFAULT", 10, 10)) == {"RUNNING_MODAL"}
              and id(s1) in draw_mod._active_instances and s1.image is not None)
        img1_name = s1.image.name
        h1 = s1.handler

        r_cancel = s1.cancel(bpy.context)
        check("draw_import_progress.cancel(context) returns CANCELLED and cleans once",
              r_cancel == {"CANCELLED"}
              and removed_draw == [h1]
              and h1 not in draw_mod.handlers
              and bpy.data.images.get(img1_name) is None
              and s1.image is None and s1.texture is None
              and id(s1) not in draw_mod._active_instances
              and len(cursor_restored) == 1)
        check("_cleanup() is idempotent across repeated cancel/modal/_cleanup calls",
              s1._cleanup() is False
              and s1.cancel(bpy.context) == {"CANCELLED"}
              and s1.modal(bpy.context, event_obj("ESC")) == {"CANCELLED"}
              and removed_draw == [h1]
              and len(cursor_restored) == 1)

        # 2) region None guard in modal(), and draw callback sets done without cleanup.
        s2 = bind_stub(DrawCls, ["_invoke", "invoke", "get_task", "modal", "cancel", "finish", "_cleanup", "draw_callback_px"], {
            "task_name": "task_done_two", "asset_id": "ph_fake_mat", "location": (0, 0, 0),
        })
        s2._invoke(bpy.context, event_obj("INVOKE_DEFAULT", 10, 10))
        img2_name = s2.image.name
        s2.region = None
        check("draw_import_progress.modal guards self.region None without AttributeError",
              s2.modal(bpy.context, event_obj("MOUSEMOVE", 5, 5)) == {"PASS_THROUGH"})

        # Simulate draw reaching end-of-animation: must only set done=True, never clean.
        s2.finish_time = time.time() - 10
        fake_draw_ctx = SimpleNamespace(
            region=SimpleNamespace(),
            preferences=bpy.context.preferences,
            area=None,
            window_manager=bpy.context.window_manager,
        )
        before_removed = list(removed_draw)
        s2.draw_callback_px(fake_draw_ctx, __import__("mathutils").Vector((0, 0, 0)))
        check("draw_callback_px sets done=True without removing handler or image",
              s2.done is True
              and removed_draw == before_removed
              and bpy.data.images.get(img2_name) is not None)
        check("modal() performs cleanup after draw sets done (FINISHED)",
              s2.modal(bpy.context, event_obj("MOUSEMOVE", 0, 0)) == {"FINISHED"}
              and bpy.data.images.get(img2_name) is None
              and len(removed_draw) == len(before_removed) + 1)

        # 3) ESC handled in modal() -> cancel() -> _cleanup.
        s3 = bind_stub(DrawCls, ["_invoke", "invoke", "get_task", "modal", "cancel", "finish", "_cleanup", "draw_callback_px"], {
            "task_name": "task_esc_three", "asset_id": "ph_fake_mat", "location": (0, 0, 0),
        })
        s3._invoke(bpy.context, event_obj("INVOKE_DEFAULT", 10, 10))
        img3_name = s3.image.name
        check("draw_import_progress ESC in modal cleans and returns CANCELLED",
              s3.modal(bpy.context, event_obj("ESC", -10, -10)) == {"CANCELLED"}
              and cancel_calls == ["task_esc_three"]
              and bpy.data.images.get(img3_name) is None)

        # 4) module unregister cleans all active instances & handlers and is idempotent.
        sa = bind_stub(DrawCls, ["_invoke", "invoke", "get_task", "modal", "cancel", "finish", "_cleanup", "draw_callback_px"], {
            "task_name": "task_unreg_a", "asset_id": "ph_fake_mat", "location": (0, 0, 0),
        })
        sb = bind_stub(DrawCls, ["_invoke", "invoke", "get_task", "modal", "cancel", "finish", "_cleanup", "draw_callback_px"], {
            "task_name": "task_unreg_b", "asset_id": "ph_fake_mat", "location": (0, 0, 0),
        })
        sa._invoke(bpy.context, event_obj("INVOKE_DEFAULT", 1, 1))
        sb._invoke(bpy.context, event_obj("INVOKE_DEFAULT", 1, 1))
        imgs_ab = [sa.image.name, sb.image.name]
        before_u_removed = len(removed_draw)
        draw_mod.unregister()
        draw_mod.unregister()
        check("draw_import_progress module unregister cleans active instances once and is idempotent",
              not draw_mod._active_instances
              and draw_mod.handlers == []
              and len(removed_draw) == before_u_removed + 2
              and all(bpy.data.images.get(n) is None for n in imgs_ab))
    finally:
        for k, v in orig_draw.items():
            setattr(draw_mod, k, v)
        draw_mod.cancel_task = orig_cancel_task

    # ---------- B. view_high_res_previews --------------------------------------------
    hi_removed = []
    hi_added = []
    hi_modal_added = []
    hi_cursor = []
    hi_tex_threads = []
    download_calls = []
    worker_info = []
    hi_orig = {k: getattr(hi_mod, k) for k in (
        "_add_draw_handler", "_remove_draw_handler", "_add_modal_handler",
        "_image_texture", "_restore_cursor", "download_file", "get_ab_settings",
    )}

    try:
        hi_mod._add_draw_handler = lambda cb, args: hi_added.append(("HIH", len(hi_added) + 1)) or hi_added[-1]
        hi_mod._remove_draw_handler = lambda h: hi_removed.append(h)
        hi_mod._add_modal_handler = lambda ctx, op: hi_modal_added.append(op)
        hi_mod._image_texture = lambda img: hi_tex_threads.append(threading.current_thread().name) or object()
        hi_mod._restore_cursor = lambda ctx=None: hi_cursor.append(True)

        item = SimpleNamespace(
            ab_idname="ph_highres_test",
            get_high_res_urls=lambda: [
                "https://cdn.example.invalid/preview_a.png?height=780",
                "https://cdn.example.invalid/preview_b.png?height=780",
            ],
        )
        hi_mod.get_ab_settings = lambda ctx: SimpleNamespace(selected_asset=item)

        def slow_fake_download(url, download_dir, file_name="", **kwargs):
            download_calls.append((url, threading.current_thread().name))
            worker_info.append(threading.current_thread().daemon)
            time.sleep(0.2)
            out = Path(download_dir) / file_name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(png_bytes)
            return out

        hi_mod.download_file = slow_fake_download
        hi_methods = ["invoke", "_check_worker", "modal", "cancel", "_cleanup", "draw_callback_px"]

        # 1) poll + invoke return CANCELLED/False when list_item is None.
        hi_mod.get_ab_settings = lambda ctx: SimpleNamespace(selected_asset=None)
        s_none = bind_stub(HiCls, hi_methods)
        check("high-res poll returns False when list_item is None", HiCls.poll(bpy.context) is False)
        check("high-res invoke returns CANCELLED when list_item is None and spawns nothing",
              s_none.invoke(bpy.context, event_obj()) == {"CANCELLED"}
              and not download_calls and not hi_added)

        # 2) Non-blocking worker fetch, timer registration, then modal ESC outside region.
        hi_mod.get_ab_settings = lambda ctx: SimpleNamespace(selected_asset=item)
        assert HiCls.poll(bpy.context) == (not bpy.app.background)
        s_hi = bind_stub(HiCls, hi_methods)
        constants.set_runtime_dir(td / "hi_runtime")
        try:
            t0 = time.perf_counter()
            res = s_hi.invoke(bpy.context, event_obj("INVOKE_DEFAULT", 50, 50))
            elapsed = time.perf_counter() - t0
            timer_cb = s_hi._timer_cb
            check("high-res invoke with missing URLs returns immediately (non-blocking) with RUNNING_MODAL",
                  res == {"RUNNING_MODAL"} and elapsed < 0.15 and s_hi.images == [])
            check("high-res background fetch timer is registered and tracked",
                  timer_cb is not None and bpy.app.timers.is_registered(timer_cb)
                  and id(s_hi) in hi_mod._active_instances)

            # Empty images draw callback is safe before worker finishes (no modulo crash).
            s_hi.draw_callback_px(bpy.context, [])
            check("high-res draw_callback_px guards len(images)==0 while loading", s_hi.images == [])

            s_hi._worker_thread.join(5)
            check("high-res downloads run on background daemon threads",
                  not s_hi._worker_thread.is_alive()
                  and len(download_calls) == 2
                  and all(d is True for d in worker_info)
                  and all(name == "ABHighResPreview" for _, name in download_calls))

            check("_check_worker loads images/textures on main thread and attaches handler once",
                  s_hi._check_worker(bpy.context) is True
                  and len(s_hi.images) == 2
                  and s_hi.multiple_images is True
                  and len(hi_added) == 1
                  and all(t == "MainThread" for t in hi_tex_threads))
            s_hi._check_worker(bpy.context)
            check("repeated _check_worker never duplicates draw handler or images",
                  len(hi_added) == 1 and len(s_hi.images) == 2)

            loaded_names = [img.name for img in s_hi.images]
            h_count_before = len(hi_removed)
            cursor_before = len(hi_cursor)
            esc_out = event_obj("ESC", -5000, -5000)
            esc_out.mouse_region_x = -500
            esc_out.mouse_region_y = -500
            handle_of_s_hi = s_hi._handle
            r_esc = s_hi.modal(bpy.context, esc_out)
            check("ESC OUTSIDE region cancels high-res modal and cleans up (ESC order fix)",
                  r_esc == {"CANCELLED"}
                  and hi_removed[h_count_before:] == [handle_of_s_hi]
                  and len(hi_removed) == h_count_before + 1
                  and s_hi.textures == []
                  and s_hi.images == []
                  and all(bpy.data.images.get(n) is None for n in loaded_names)
                  and not bpy.app.timers.is_registered(timer_cb)
                  and id(s_hi) not in hi_mod._active_instances
                  and len(hi_cursor) == cursor_before + 1)
            # Repeat cancel/_cleanup/modal all remain idempotent.
            s_hi.cancel(bpy.context)
            s_hi._cleanup()
            check("high-res cancel/_cleanup idempotent after ESC cleanup",
                  len(hi_removed) == h_count_before + 1 and len(hi_cursor) == cursor_before + 1)

            # 3) RIGHTMOUSE outside region also cancels before out-of-region PASS_THROUGH.
            s_rm = bind_stub(HiCls, hi_methods)
            s_rm.invoke(bpy.context, event_obj())
            if s_rm._worker_thread is not None:
                s_rm._worker_thread.join(5)
            s_rm._check_worker(bpy.context)
            rm_out = event_obj("RIGHTMOUSE", -9000, -9000)
            rm_out.mouse_region_x = -800
            rm_out.mouse_region_y = -800
            check("RIGHTMOUSE outside region cancels high-res modal cleanly",
                  s_rm.modal(bpy.context, rm_out) == {"CANCELLED"} and s_rm._cleaned is True)

            # 4) Out-of-region non-ESC still returns PASS_THROUGH.
            s_pass = bind_stub(HiCls, hi_methods)
            # Use cached files now present on disk so invoke loads immediately.
            s_pass = bind_stub(HiCls, hi_methods)
            s_pass.invoke(bpy.context, event_obj())
            out_ev = event_obj("MOUSEMOVE", -400, -400)
            out_ev.mouse_region_x = -200
            out_ev.mouse_region_y = -200
            check("non-ESC event outside region still returns PASS_THROUGH",
                  s_pass.modal(bpy.context, out_ev) == {"PASS_THROUGH"})
            s_pass.cancel(bpy.context)

            # 5) Module unregister cancels active instances, unregisters timers and is idempotent.
            hi_mod.download_file = slow_fake_download
            # Ensure fresh non-cached URL names so worker path is exercised.
            hi_mod.get_ab_settings = lambda ctx: SimpleNamespace(
                selected_asset=SimpleNamespace(
                    ab_idname="ph_highres_uncached_unreg",
                    get_high_res_urls=lambda: ["https://cdn.example.invalid/slow_uncached.png"],
                )
            )
            s_u = bind_stub(HiCls, hi_methods)
            s_u.invoke(bpy.context, event_obj())
            u_timer = s_u._timer_cb
            check("precondition: active instance and timer registered before module unregister",
                  id(s_u) in hi_mod._active_instances and bpy.app.timers.is_registered(u_timer))
            hi_mod.unregister()
            hi_mod.unregister()
            s_u._worker_thread.join(5)
            check("high-res module unregister cleans instances, timers and is idempotent",
                  not hi_mod._active_instances
                  and hi_mod.handlers == []
                  and not bpy.app.timers.is_registered(u_timer)
                  and s_u._cancel_event.is_set())
        finally:
            constants.set_runtime_dir(None)
    finally:
        for k, v in hi_orig.items():
            setattr(hi_mod, k, v)

print(f"ALL {checks} CHECKS PASSED")
