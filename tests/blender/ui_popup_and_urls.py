"""Batch 3 UI/mouse/GPU/popup/task/URL tests."""
import json
import math
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import bpy
from mathutils import Vector as V

MODULE = os.environ["ADDON_MODULE"]
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


if MODULE not in bpy.context.preferences.addons:
    bpy.context.preferences.addons.new().module = MODULE

drawing = __import__(MODULE + ".helpers.drawing", fromlist=["x"])
mt_mod = __import__(MODULE + ".helpers.main_thread", fromlist=["x"])
draw_mod = __import__(MODULE + ".operators.op_draw_import_progress", fromlist=["x"])
hi_mod = __import__(MODULE + ".operators.op_view_high_res_previews", fromlist=["x"])
menu_swap = __import__(MODULE + ".ui.menu_swap_asset", fromlist=["x"])
panel_vp = __import__(MODULE + ".ui.panel_3d_viewport", fromlist=["x"])
popup_mod = __import__(MODULE + ".operators.op_show_popup", fromlist=["x"])
prefs_mod = __import__(MODULE + ".preferences", fromlist=["x"])
ph_url_mod = __import__(MODULE + ".apis.polyhaven.ph_op_open_author_website", fromlist=["x"])
ph_list_mod = __import__(MODULE + ".apis.polyhaven.ph_asset_list", fromlist=["x"])
report_mod = __import__(MODULE + ".operators.op_report_message", fromlist=["x"])

# ---- 1. point_under_mouse None / origin hit / horizontal ray ----------------------------
orig_reg_fn = drawing.get_active_window_region
orig_vec2d = drawing.region_2d_to_vector_3d
orig_orig2d = drawing.region_2d_to_origin_3d

try:
    drawing.get_active_window_region = lambda *a, **k: None
    ctx_none = SimpleNamespace(region=None)
    try:
        drawing.point_under_mouse(ctx_none, V((0, 0)), V((0, 0)))
        raised_none = False
    except ValueError:
        raised_none = True
    check("point_under_mouse raises ValueError when no region found (not AttributeError on None.x)", raised_none)

    # Origin hit: ray_cast returns hit=True at exact (0,0,0).
    drawing.region_2d_to_origin_3d = lambda r, d, p: V((0, 10, 5))
    drawing.region_2d_to_vector_3d = lambda r, d, p: V((0, -10, -5))

    class FakeSceneHitOrigin:
        def ray_cast(self, depsgraph, origin, direction):
            return (True, V((0, 0, 0)), V((0, 0, 1)), 0, None, None)

    fake_region = SimpleNamespace(data=object(), x=0, y=0)
    ctx_origin = SimpleNamespace(
        region=None, scene=FakeSceneHitOrigin(),
        evaluated_depsgraph_get=lambda: object(),
    )
    loc_origin = drawing.point_under_mouse(ctx_origin, V((10, 10)), V((10, 10)), region=fake_region)
    check("point_under_mouse keeps exact hit at world origin (0,0,0) using hit flag", loc_origin == V((0, 0, 0)))

    # Horizontal ray with hit=False: abs(view_vector.z) < 1e-6 must not divide by zero.
    drawing.region_2d_to_origin_3d = lambda r, d, p: V((0, 0, 5))
    drawing.region_2d_to_vector_3d = lambda r, d, p: V((1.0, 0.0, 0.0))

    class FakeSceneMiss:
        def ray_cast(self, depsgraph, origin, direction):
            return (False, V((0, 0, 0)), None, 0, None, None)

    ctx_horiz = SimpleNamespace(region=None, scene=FakeSceneMiss(), evaluated_depsgraph_get=lambda: object())
    loc_h = drawing.point_under_mouse(ctx_horiz, V((0, 0)), region=fake_region)
    check("point_under_mouse horizontal miss ray returns finite location without ZeroDivisionError",
          all(math.isfinite(c) for c in loc_h) and loc_h != V((0, 0, 0)))
finally:
    drawing.get_active_window_region = orig_reg_fn
    drawing.region_2d_to_vector_3d = orig_vec2d
    drawing.region_2d_to_origin_3d = orig_orig2d

# ---- 2. Menu & Panel pure polls ----------------------------------------------------------
obj_empty_slot = bpy.data.objects.new("EmptySlotMenuObj", bpy.data.meshes.new("EmptySlotMesh"))
obj_empty_slot.data.materials.append(None)
bpy.context.scene.collection.objects.link(obj_empty_slot)
obj_empty_slot.active_material_index = 0
check("AB_MT_swap_material_asset.poll returns False cleanly for empty active slot (active_material None)",
      menu_swap.AB_MT_swap_material_asset.poll(SimpleNamespace(object=obj_empty_slot)) is False
      and menu_swap.AB_MT_swap_material_asset.poll(SimpleNamespace(object=None)) is False)

ab_mat = bpy.data.materials.new("ABTaggedMenuMat")
ab_mat.asset_bridge.is_asset_bridge = True
_ab_mapping_node = ab_mat.node_tree.nodes.new("ShaderNodeMapping")
from importlib import import_module as _imp
_n = _imp(MODULE + ".constants").NODES
_ab_mapping_node.name = _n.mapping
obj_empty_slot.material_slots[0].material = ab_mat
check("AB_MT_swap_material_asset.poll returns True for non-null AB material",
      menu_swap.AB_MT_swap_material_asset.poll(SimpleNamespace(object=obj_empty_slot)) is True)

# Pure panel poll: never calls draw(), never mutates class attributes.
cls = panel_vp.AB_PT_asset_props_viewport
orig_draw_method = cls.draw
class_keys_before = set(cls.__dict__.keys())

def forbidden_draw(*a, **k):
    raise AssertionError("poll must not call draw()")

cls.draw = forbidden_draw
try:
    res_p1 = cls.poll(SimpleNamespace(scene=SimpleNamespace(world=None), object=obj_empty_slot))
    res_p2 = cls.poll(SimpleNamespace(scene=SimpleNamespace(world=None), object=None))
finally:
    cls.draw = orig_draw_method
check("AB_PT_asset_props_viewport.poll is pure (never calls draw, no class mutation)",
      res_p1 is True and res_p2 is False and set(cls.__dict__.keys()) == class_keys_before and "can_draw" not in cls.__dict__)

# Swap operator poll present and classmethod context guard works.
swap_mod = __import__(MODULE + ".operators.op_swap_asset", fromlist=["x"])
check("AB_OT_swap_asset poll guards context.scene",
      swap_mod.AB_OT_swap_asset.poll(SimpleNamespace(scene=None)) is False
      and swap_mod.AB_OT_swap_asset.poll(SimpleNamespace(scene=bpy.context.scene)) is True)

# ---- 3. main_thread.ui_update_timer never touches status text & guards screen=None -------
orig_bpy_mt = mt_mod.bpy
status_calls = []
redraw_calls = []
fake_region_win = SimpleNamespace(type="WINDOW", tag_redraw=lambda: redraw_calls.append(1))
fake_area = SimpleNamespace(type="VIEW_3D", regions=[fake_region_win])
fake_bpy_mt = SimpleNamespace(
    context=SimpleNamespace(
        window_manager=SimpleNamespace(
            windows=[SimpleNamespace(screen=None), SimpleNamespace(screen=SimpleNamespace(areas=[fake_area]))]
        ),
        workspace=SimpleNamespace(status_text_set_internal=lambda *a: status_calls.append(a)),
    )
)
mt_mod.bpy = fake_bpy_mt
try:
    mt_mod.ui_update_timer(None, {"VIEW_3D"}, {"WINDOW"})
finally:
    mt_mod.bpy = orig_bpy_mt
check("ui_update_timer skips window.screen None, tags redraws and never calls status_text_set_internal",
      redraw_calls == [1] and status_calls == [])

# ---- 4. GPU blend and line width restored in finally in both draw callbacks -------------
gpu_state = __import__("gpu").state
batch_orig = draw_mod.batch_for_shader
gpu_calls = []
orig_bset, orig_lw = gpu_state.blend_set, gpu_state.line_width_set
orig_loc2d_draw = draw_mod.location_3d_to_region_2d
hi_batch_orig = hi_mod.batch_for_shader


class FakeBatch:
    def draw(self, shader):
        pass


class FakeShader:
    def bind(self):
        pass

    def uniform_float(self, *a):
        pass

    def uniform_sampler(self, *a):
        pass


class FakeMatrixObj:
    pass


try:
    gpu_state.blend_set = lambda mode: gpu_calls.append(("blend", mode))
    gpu_state.line_width_set = lambda w: gpu_calls.append(("lw", w))
    fake_batch_factory = lambda *a, **k: FakeBatch()
    draw_mod.batch_for_shader = fake_batch_factory
    hi_mod.batch_for_shader = fake_batch_factory
    draw_mod.location_3d_to_region_2d = lambda *a: V((10, 10))

    # Run draw_import_progress draw body directly with stubbed GPU primitives.
    dp = SimpleNamespace(
        _cleaned=False, done=False, region=None, finish_time=0, start_time=__import__("time").time(),
        factor=0.5, shader=FakeShader(), image_shader=FakeShader(), image=SimpleNamespace(size=(4, 4)),
        texture=object(), aspect=1.0, cancel_box=draw_mod.Rectangle(),
        get_task=lambda ctx: None,
    )
    dp.get_task = lambda ctx: None
    # Avoid prefs lookup issues by using real bpy.context.preferences (already registered).
    fake_ctx = SimpleNamespace(
        region=SimpleNamespace(data=FakeMatrixObj()), preferences=bpy.context.preferences,
        area=None, window_manager=bpy.context.window_manager,
    )
    dp_self = SimpleNamespace(**dp.__dict__)
    # Bind method
    from types import MethodType
    bound_dp = MethodType(draw_mod.AB_OT_draw_import_progress.draw_callback_px, dp_self)
    gpu_calls.clear()
    try:
        bound_dp(fake_ctx, V((0, 0, 0)))
    except Exception:
        # Even if fake region math in batch fails, finally must still restore GPU state.
        pass
    blends = [v for k, v in gpu_calls if k == "blend"]
    lws = [v for k, v in gpu_calls if k == "lw"]
    check("draw_import_progress restores blend NONE and line width 1.0 in finally",
          "ALPHA" in blends and blends[-1] == "NONE" and lws and lws[-1] == 1.0)

    hi_stub = SimpleNamespace(
        _cleaned=False, images=[SimpleNamespace(size=(4, 4))], textures=[object()],
        shader=FakeShader(), image_shader=FakeShader(), index=0, multiple_images=False,
        region_size=V((100, 100)),
    )
    bound_hi = MethodType(hi_mod.AB_OT_view_high_res_previews.draw_callback_px, hi_stub)
    gpu_calls.clear()
    bound_hi(bpy.context, [])
    blends_hi = [v for k, v in gpu_calls if k == "blend"]
    lws_hi = [v for k, v in gpu_calls if k == "lw"]
    check("view_high_res_previews restores blend NONE and line width 1.0 in finally",
          blends_hi and blends_hi[-1] == "NONE" and lws_hi and lws_hi[-1] == 1.0)
finally:
    gpu_state.blend_set = orig_bset
    gpu_state.line_width_set = orig_lw
    draw_mod.batch_for_shader = batch_orig
    hi_mod.batch_for_shader = hi_batch_orig
    draw_mod.location_3d_to_region_2d = orig_loc2d_draw

# ---- 5. show_popup kwargs forwarding, token dict & cancel -------------------------------
rmit_calls = []
invoked_op_kwargs = []
orig_popup_rmit = popup_mod.run_in_main_thread
orig_popup_invoke = popup_mod._invoke_show_popup
popup_mod.run_in_main_thread = lambda fn, args=(), kwargs=None: rmit_calls.append((fn, args, kwargs))
popup_mod._invoke_show_popup = lambda kwargs: invoked_op_kwargs.append(dict(kwargs)) or {"FINISHED"}
popup_mod.clear_pending_popups()

try:
    cb_calls = []
    my_cb = lambda: cb_calls.append("ran")

    popup_mod.show_popup(
        message="Hello", severity="WARNING", title="My Title", width=444, centered=False,
        confirm=True, confirm_op="unused", confirm_func=my_cb, main_thread=True,
    )
    check("show_popup(main_thread=True) forwards function and all kwargs cleanly (no False title)",
          len(rmit_calls) == 1 and rmit_calls[0][0] is popup_mod.show_popup
          and rmit_calls[0][2]["title"] == "My Title" and rmit_calls[0][2]["width"] == 444
          and rmit_calls[0][2]["confirm_func"] is my_cb and rmit_calls[0][2]["main_thread"] is False
          and rmit_calls[0][2]["confirm_op"] == "unused")

    # Execute the queued call on main thread (still via our stubbed _invoke_show_popup).
    fn_q, args_q, kwargs_q = rmit_calls[0]
    res_main_call = fn_q(*args_q, **kwargs_q)
    token_sent = invoked_op_kwargs[-1]["confirm_op"]
    check("main-thread queued show_popup runs on main thread and registers token in callback dict",
          res_main_call == {"FINISHED"} and token_sent in popup_mod._CONFIRM_CALLBACKS
          and token_sent != "unused" and token_sent != "")

    # No class unregistration/re-registration happened: bl_label untouched and operator still registered.
    check("show_popup never unregisters/re-registers operator class or mutates bl_label",
          popup_mod.AB_OT_show_popup.bl_label == "Show Popup"
          and not hasattr(popup_mod, "unregister_class"))

    # Direct execute of bound-like stub consumes token and calls callback once.
    inst_stub = SimpleNamespace(confirm_op=token_sent)
    from types import MethodType
    exec_fn = MethodType(popup_mod.AB_OT_show_popup.execute, inst_stub)
    check("popup execute runs token callback once and removes from dict",
          exec_fn(None) == {"FINISHED"} and cb_calls == ["ran"] and token_sent not in popup_mod._CONFIRM_CALLBACKS)
    exec_fn(None)
    check("popup second execute does not run callback again", cb_calls == ["ran"])

    # cancel() drops callback without executing it.
    popup_mod.show_popup(message="X", confirm=True, confirm_func=my_cb)
    tok2 = invoked_op_kwargs[-1]["confirm_op"]
    cancel_fn = MethodType(popup_mod.AB_OT_show_popup.cancel, SimpleNamespace(confirm_op=tok2))
    check("popup cancel() discards pending confirm callback without running it",
          cancel_fn(None) == {"CANCELLED"} and tok2 not in popup_mod._CONFIRM_CALLBACKS and cb_calls == ["ran"])
finally:
    popup_mod.run_in_main_thread = orig_popup_rmit
    popup_mod._invoke_show_popup = orig_popup_invoke
    popup_mod.clear_pending_popups()

# ---- 6. preferences.lib_path_set confirm popup scheduled via one-shot timer ------------
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    lib_major = td / "lib_major"
    lib_major.mkdir()
    (lib_major / "lib_info.json").write_text(json.dumps({"version": [1, 5, 0]}), encoding="utf-8")

    prefs = bpy.context.preferences.addons[MODULE].preferences
    orig_prefs_show_popup = prefs_mod.show_popup
    popup_records = []
    prefs_mod.show_popup = lambda **kwargs: popup_records.append(kwargs)
    before_timers = set(prefs_mod._popup_timers)
    orig_storage = prefs.lib_path_storage
    orig_lib_dir = prefs_mod.DIRS.library
    try:
        prefs.lib_path = str(lib_major)
        scheduled = [cb for cb in prefs_mod._popup_timers if cb not in before_timers]
        check("lib_path_set major-version branch schedules popup via one-shot timer (not synchronous call)",
              len(scheduled) == 1 and not popup_records)
        # Run the scheduled timer callback manually (simulates timer firing on main thread).
        for cb in scheduled:
            cb()
        check("scheduled one-shot callback launches confirm popup with confirm_func and removes itself from set",
              len(popup_records) == 1 and popup_records[0].get("confirm") is True
              and callable(popup_records[0].get("confirm_func")) and not scheduled[0] in prefs_mod._popup_timers)
    finally:
        prefs_mod.show_popup = orig_prefs_show_popup
        prefs.lib_path_storage = orig_storage
        prefs_mod.DIRS.update(str(orig_lib_dir) if orig_lib_dir else "")

# ---- 7. op_clear_tasks, op_remove_task, op_cancel_task with missing/no-progress tasks ----
ab = bpy.context.window_manager.asset_bridge
# Clear existing leftover tasks first.
bpy.ops.asset_bridge.clear_task("EXEC_DEFAULT")
assert len(ab.tasks) == 0

t_keys = []
for i in range(6):
    t = ab.new_task(f"bulk_{i}")
    t_keys.append(t.task_key)
    if i % 2 == 0:
        t.new_progress(5)  # half have progress, half have NO Progress object
# Add 2 finished (not removed) tasks.
for i in range(2):
    t = ab.new_task(f"bulk_fin_{i}")
    t.new_progress(5)
    t.finish(remove=False)

check("precondition: 8 tasks present including ones without Progress", len(ab.tasks) == 8)
check("clear_task removes ALL tasks (cancelling cleanly, no skipped siblings)",
      "FINISHED" in bpy.ops.asset_bridge.clear_task("EXEC_DEFAULT") and len(ab.tasks) == 0)

t_nop = ab.new_task("no_progress_cancel_me")
key_nop = t_nop.task_key
settings_for_test = __import__(MODULE + ".settings", fromlist=["x"])
check("cancel_task allows task without Progress (no ValueError) and removes it",
      "FINISHED" in bpy.ops.asset_bridge.cancel_task("EXEC_DEFAULT", name=key_nop)
      and settings_for_test.find_task(ab, key_nop) is None)
check("op_remove_task returns CANCELLED on missing task name via .get instead of KeyError",
      "CANCELLED" in bpy.ops.asset_bridge.remove_task("EXEC_DEFAULT", name="does_not_exist_xyz"))

# ---- 8. ph_op_open_author_website URL/scheme filtering & URL quote ----------------------
ph_reports = []
orig_ph_http = ph_url_mod.http
orig_ph_rmit = ph_url_mod.run_in_main_thread
orig_report_mod = report_mod.report_message

url_open_calls = []

try:
    report_mod.report_message = lambda *args, **kwargs: ph_reports.append((args, kwargs))
    ph_url_mod.run_in_main_thread = lambda fn, args=(), kwargs=None: url_open_calls.append(kwargs)

    # Pure link validation table.
    check("author_link_from_data allows https:// with host and validated mailto:",
          ph_url_mod.validate_author_link("https://example.com/u") == "https://example.com/u"
          and ph_url_mod.validate_author_link("mailto:a@b.com") == "mailto:a@b.com")
    for unsafe in ("http://insecure.com/x", "javascript:alert(1)", "file:///etc/passwd", "ftp://host/a", "mailto:not-email", "data:text/html,hi"):
        check(f"validate_author_link rejects {unsafe}", ph_url_mod.validate_author_link(unsafe) == "")

    # Quoted author + https link scheduling.
    seen_urls = []
    ph_url_mod.http = SimpleNamespace(get_json=lambda url, timeout=15: seen_urls.append(url) or {"link": "https://example.com/author"})
    link1 = ph_url_mod.lookup_author_website("Jane Doe & Co")
    check("lookup_author_website URL-quotes author (safe='') and queues https link only",
          seen_urls[-1].endswith("/Jane%20Doe%20%26%20Co") and link1 == "https://example.com/author"
          and url_open_calls[-1] == {"url": "https://example.com/author"})

    # Unsafe link blocked, mailto fallback accepted.
    before_open_count = len(url_open_calls)
    ph_url_mod.http = SimpleNamespace(get_json=lambda url, timeout=15: {"link": "javascript:evil()"})
    res_unsafe = ph_url_mod.lookup_author_website("BadLink")
    ph_url_mod.http = SimpleNamespace(get_json=lambda url, timeout=15: {"link": "http://bad", "email": "valid@example.org"})
    res_mail = ph_url_mod.lookup_author_website("FallbackMail")
    check("unsafe link blocked (no url_open) and validated mailto fallback allowed",
          res_unsafe is None and len(url_open_calls) == before_open_count + 1
          and url_open_calls[-1] == {"url": "mailto:valid@example.org"} and res_mail == "mailto:valid@example.org")

    # ValueError (JSONDecodeError) caught without raising out of worker body.
    import json as json_mod
    ph_url_mod.http = SimpleNamespace(get_json=lambda *a, **k: (_ for _ in ()).throw(json_mod.JSONDecodeError("bad json", "x", 0)))
    res_v_err = ph_url_mod.lookup_author_website("JsonBoom")
    check("lookup_author_website catches (OSError, ValueError) including JSONDecodeError and reports ERROR",
          res_v_err is None and any(args and args[0] == "ERROR" for args, _ in ph_reports))

    check("PH_AssetList.url uses https", ph_list_mod.PH_AssetList.url == "https://polyhaven.com")
finally:
    ph_url_mod.http = orig_ph_http
    ph_url_mod.run_in_main_thread = orig_ph_rmit
    report_mod.report_message = orig_report_mod

# Clean the slot-test object and mesh.
bpy.data.objects.remove(obj_empty_slot, do_unlink=True)
for m in list(bpy.data.materials):
    if m.name in {"ABTaggedMenuMat"}:
        bpy.data.materials.remove(m)

print(f"ALL {checks} CHECKS PASSED")
