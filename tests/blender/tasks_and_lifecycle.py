"""Task unique keys, instance progress stores, clear_import_timers task resolution,
failed-task cleanup, preview queue races, and idempotent non-kit unregister hooks.
"""
import os
import random
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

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

pkg = sys.modules[MODULE]
constants = __import__(MODULE + ".constants", fromlist=["x"])
settings_mod = __import__(MODULE + ".settings", fromlist=["x"])
assets_mod = __import__(MODULE + ".helpers.assets", fromlist=["x"])
previews_mod = __import__(MODULE + ".previews", fromlist=["x"])
menu_right_mod = __import__(MODULE + ".ui.menu_right_click", fromlist=["x"])
op_dl = __import__(MODULE + ".operators.op_download_previews", fromlist=["x"])
op_check = __import__(MODULE + ".operators.op_check_for_new_assets", fromlist=["x"])
op_dummy = __import__(MODULE + ".operators.op_create_dummy_assets", fromlist=["x"])
mt_mod = __import__(MODULE + ".helpers.main_thread", fromlist=["x"])
asset_utils = __import__(MODULE + ".apis.asset_utils", fromlist=["x"])

DIRS = constants.DIRS
orig_library = DIRS.library
ab = bpy.context.window_manager.asset_bridge

# ---- 1. Unique task_key and instance-level tasks_progress ------------------------------
t1 = ab.new_task("duplicate_display_name")
t2 = ab.new_task("duplicate_display_name")
check("new_task assigns unique internal task_key separate from display name",
      t1.name == t2.name == "duplicate_display_name"
      and bool(t1.task_key) and bool(t2.task_key) and t1.task_key != t2.task_key)

t1_key, t2_key = t1.task_key, t2.task_key
p1 = t1.new_progress(10)
p2 = t2.new_progress(20)
check("duplicate display names never share Progress objects",
      t1.progress is p1 and t2.progress is p2 and t1.progress is not t2.progress and p1.max == 10 and p2.max == 20)
check("tasks_progress dict is instance-level (not shared class dict)",
      settings_mod.AssetBridgeWmSettings.__dict__["tasks_progress"] is not None
      and not isinstance(settings_mod.AssetBridgeWmSettings.__dict__["tasks_progress"], dict))

t1.cancel(remove=True)
t2_live = settings_mod.find_task(ab, t2_key)  # Blender invalidates sibling wrappers on removal
check("cancelling one duplicate-name task removes only it and pops its progress",
      settings_mod.find_task(ab, t1_key) is None
      and t1_key not in ab.tasks_progress
      and t2_live is not None
      and t2_live.progress is p2 and not t2_live.progress.cancelled)

t2_live.finish(remove=True)
check("finish(remove=True) pops progress and removes task from collection",
      settings_mod.find_task(ab, t2_key) is None and t2_key not in ab.tasks_progress and p2.data is None)

# Cancel operator resolves by task_key via its `name` field (exact task among duplicates).
d1 = ab.new_task("same_for_op")
d2 = ab.new_task("same_for_op")
d1_key, d2_key = d1.task_key, d2.task_key
d1.new_progress(4)
d2.new_progress(4)
res_cancel_op = bpy.ops.asset_bridge.cancel_task("EXEC_DEFAULT", name=d2_key)
check("cancel_task operator with task_key cancels exact task without touching duplicate",
      "FINISHED" in res_cancel_op
      and settings_mod.find_task(ab, d2_key) is None
      and settings_mod.find_task(ab, d1_key) is not None)
d1_live = settings_mod.find_task(ab, d1_key)
if d1_live is not None:
    d1_live.finish(remove=True)

# max=0 progress never raises.
tz = ab.new_task("zero_max_task")
tz_key = tz.task_key
pz = tz.new_progress(0)
check("AssetTask.new_progress(0) succeeds and read() == 0.0", pz.read() == 0.0 and pz.progress == 0)
tz.finish(remove=True)
check("progress dict popped on finish(remove=True)", tz_key not in ab.tasks_progress)

# ---- 2. clear_import_timers resolves/finishes matching ab.tasks ------------------------
ta = ab.new_task("tracked_a")
ta.new_progress(5)
tb = ab.new_task("tracked_b")
tb.new_progress(5)
keys_before = {ta.task_key, tb.task_key}
assets_mod.clear_import_timers()
check("clear_import_timers (load_pre path) finishes/removes matching ab.tasks and pops progress",
      all(settings_mod.find_task(ab, k) is None for k in keys_before)
      and keys_before.isdisjoint(ab.tasks_progress.keys())
      and not assets_mod._import_timers)

# Failed download_asset (poll rejection) removes task (remove=True) after reporting.
reports = []
orig_report_assets = assets_mod.report_message
assets_mod.report_message = lambda severity, message, **kw: reports.append((severity, message))
tasks_before_count = len(ab.tasks)
with tempfile.TemporaryDirectory() as td:
    bad_item = SimpleNamespace(ab_idname="fake_bad", poll=lambda: "unsupported quality")
    fake_asset = SimpleNamespace(
        list_item=bad_item,
        download_dir=Path(td) / "dl",
        is_downloaded=False,
        is_ready=lambda: True,
        get_download_size=lambda: 10,
        download_asset=lambda: None,
        get_files=lambda: [],
    )
    try:
        assets_mod.download_asset(bpy.context, fake_asset, draw=False, reload=True)
    finally:
        assets_mod.report_message = orig_report_assets
check("download_asset validation failure reports error and cancels/removes task (remove=True)",
      len(reports) == 1 and reports[0][0] == "ERROR" and len(ab.tasks) == tasks_before_count)

# Worker download error in check_progress removes task after reporting (using captured timer cb).
timer_cbs = []
orig_start_timer = assets_mod._start_timer
orig_report_assets = assets_mod.report_message
reports2 = []
assets_mod._start_timer = lambda cb, interval=0.1: timer_cbs.append(cb)
assets_mod.report_message = lambda severity, message, **kw: reports2.append((severity, message))
with tempfile.TemporaryDirectory() as td:
    err_item = SimpleNamespace(ab_idname="fake_err_dl", poll=lambda: "")
    fake_err_asset = SimpleNamespace(
        list_item=err_item,
        download_dir=Path(td) / "err_dl",
        is_downloaded=False,
        is_ready=lambda: True,
        get_download_size=lambda: 10,
        download_asset=lambda: (_ for _ in ()).throw(RuntimeError("simulated_network_failure")),
        get_files=lambda: [],
    )
    try:
        name_ret = assets_mod.download_asset(bpy.context, fake_err_asset, draw=False, reload=True)
        deadline = time.time() + 5
        done_cb = None
        while time.time() < deadline and timer_cbs:
            res = timer_cbs[0]()
            if res is None:
                done_cb = res
                break
            time.sleep(0.02)
        task_after = ab.tasks.get(name_ret)
        check("download job worker failure reports via report_message then removes failed task",
              done_cb is None
              and len(reports2) == 1
              and "simulated_network_failure" in reports2[0][1]
              and task_after is None
              and name_ret not in assets_mod.DOWNLOADING.values())
    finally:
        assets_mod._start_timer = orig_start_timer
        assets_mod.report_message = orig_report_assets
        assets_mod.clear_import_timers()

# ---- 3. Preview download queue race / locks / daemon / poll guards ---------------------
orig_lib_valid = str(orig_library) if orig_library is not None else ""
with tempfile.TemporaryDirectory() as td:
    tmp_lib = Path(td) / "lib"
    tmp_lib.mkdir()
    DIRS.update(str(tmp_lib))
    try:
        # poll guards require DIRS.assets is not None.
        DIRS.update("")
        check("download_previews/check_new_assets/create_dummy poll False when DIRS.assets is None",
              not op_dl.AB_OT_download_previews.poll(bpy.context)
              and not op_check.AB_OT_check_for_new_assets.poll(bpy.context)
              and not op_dummy.AB_OT_create_dummy_assets.poll(bpy.context))
        DIRS.update(str(tmp_lib))
        check("operator polls True with configured DIRS.assets and idle tasks",
              op_dl.AB_OT_download_previews.poll(bpy.context)
              and op_check.AB_OT_check_for_new_assets.poll(bpy.context)
              and op_dummy.AB_OT_create_dummy_assets.poll(bpy.context))

        # Running fixed-name tasks block polls (duplicate-task guards).
        rt = ab.new_task(constants.CHECK_NEW_ASSETS_TASK_NAME)
        rt.new_progress(1)
        check("check_for_new_assets poll False while check task already running",
              not op_check.AB_OT_check_for_new_assets.poll(bpy.context))
        rt.finish(remove=True)

        N = 200
        fail_ids = {"asset_007", "asset_131"}
        attempted = []
        attempt_lock = threading.Lock()
        fake_assets = {}

        def make_preview_fn(aid):
            def _dl():
                with attempt_lock:
                    attempted.append(aid)
                if aid in fail_ids:
                    raise OSError("simulated preview 503")
                time.sleep(0.0002)
            return _dl

        for i in range(N):
            aid = f"asset_{i:03d}"
            fake_assets[aid] = SimpleNamespace(ab_idname=aid, download_preview=make_preview_fn(aid))

        daemon_flags = []
        real_thread_cls = threading.Thread

        def rec_thread(*args, **kwargs):
            daemon_flags.append(kwargs.get("daemon", False))
            return real_thread_cls(*args, **kwargs)

        fake_timer_cbs = []
        dl_reports = []
        orig_dl_attrs = {k: getattr(op_dl, k) for k in (
            "Thread", "_register_timer", "get_asset_lists", "check_internet", "report_message", "run_in_main_thread",
        )}
        real_rmit = op_dl.run_in_main_thread

        def safe_rmit(fn, args=(), kwargs=None):
            # Prevent chain into real child-Blender dummy builder during test.
            if getattr(fn, "__name__", "") == "chain_dummy_assets":
                return None
            return real_rmit(fn, args, kwargs)

        try:
            op_dl.Thread = rec_thread
            op_dl._register_timer = lambda cb, first_interval=0.01: fake_timer_cbs.append(cb)
            op_dl.get_asset_lists = lambda: SimpleNamespace(all_assets=fake_assets)
            op_dl.check_internet = lambda: True
            op_dl.report_message = lambda *args, **kwargs: dl_reports.append((args, kwargs))
            op_dl.run_in_main_thread = safe_rmit

            # Patch random.seed to explode if global RNG is touched.
            orig_seed = random.seed
            def forbidden_seed(*a, **k):
                raise AssertionError("random.seed must not be called by preview downloads")
            random.seed = forbidden_seed

            try:
                r_first = bpy.ops.asset_bridge.download_previews("EXEC_DEFAULT", reload=True)
                poll_while_running = op_dl.AB_OT_download_previews.poll(bpy.context)
                try:
                    bpy.ops.asset_bridge.download_previews("EXEC_DEFAULT", reload=True)
                    second_rejected = False
                except RuntimeError as exc:
                    second_rejected = "poll() failed" in str(exc)
            finally:
                random.seed = orig_seed

            check("download_previews poll/running guard rejects concurrent duplicate invocation",
                  "FINISHED" in r_first and poll_while_running is False and second_rejected)

            deadline = time.time() + 20
            while time.time() < deadline:
                mt_mod.main_thread_timer()
                for cb in list(fake_timer_cbs):
                    out = cb()
                    if out is None and cb in fake_timer_cbs:
                        fake_timer_cbs.remove(cb)
                if constants.PREVIEW_DOWNLOAD_TASK_NAME not in ab.tasks.keys():
                    break
                time.sleep(0.005)
            # One final pump for queued finish callbacks.
            for _ in range(5):
                mt_mod.main_thread_timer()

            check("preview download queue: every item attempted exactly once (no pop race/duplicates/loss)",
                  len(attempted) == N and set(attempted) == set(fake_assets.keys()))
            check("all download_previews threads (outer + pool workers) are daemon=True",
                  len(daemon_flags) == 11 and all(daemon_flags))
            check("failed previews reported as errors, no queue/IndexError crashes reported",
                  len(dl_reports) >= 2
                  and not any("IndexError" in str(x) or "empty deque" in str(x) for x in dl_reports))
            check("preview task cleaned up after completion",
                  constants.PREVIEW_DOWNLOAD_TASK_NAME not in ab.tasks.keys())
        finally:
            for k, v in orig_dl_attrs.items():
                setattr(op_dl, k, v)
            assets_mod.clear_import_timers()
    finally:
        DIRS.update(orig_lib_valid)
        assets_mod.clear_import_timers()

# Tracked timers cleaned by module unregister for preview/check operators.
op_dl.register()
op_check.register()
def noop_timer():
    return 60.0

op_dl._register_timer(noop_timer, 60.0)
op_check._register_timer(noop_timer, 60.0)
check("tracked timers registered in modules", noop_timer in op_dl._timers and noop_timer in op_check._timers)
op_dl.unregister()
op_check.unregister()
check("module unregister unregisters tracked timers in Blender and clears sets",
      not op_dl._timers and not op_check._timers and not bpy.app.timers.is_registered(noop_timer))
op_dl.register()
op_check.register()

# ---- 4. Non-kit idempotent unregister hooks --------------------------------------------
# previews.unregister() double-call and .gitkeep exclusion.
previews_mod.register()
previews_mod.unregister()
previews_mod.unregister()
check("previews double unregister is safe and clears preview_collections",
      previews_mod.preview_collections == {})
previews_mod.register()
icons_coll = previews_mod.preview_collections.get("icons")
check(".gitkeep in resources/icons is never loaded by previews.register()",
      not icons_coll or (".gitkeep" not in icons_coll and all(not k.endswith("gitkeep") for k in icons_coll.keys())))
previews_mod.unregister()

# Verify real logo png loads then double unregister closes and clears cleanly.
logo_path = constants.DIRS.icons.parent.parent / "apis" / "polyhaven" / "ph_logo.png"
previews_mod.load_icon(logo_path)
check("load_icon loads real png logo into preview collection", "icons" in previews_mod.preview_collections)
previews_mod.unregister()
previews_mod.unregister()
check("previews double unregister after real icon load is clean", previews_mod.preview_collections == {})

# menu_right_click.unregister twice is guarded, then restore via register.
menu_right_mod.register()
menu_right_mod.unregister()
menu_right_mod.unregister()
check("menu_right_click double unregister does not raise and removes handler",
      menu_right_mod._registered is False)
menu_right_mod.register()
check("menu_right_click register restores handler once cleanly", menu_right_mod._registered is True)

# __init__.unregister() runs updater unregister in finally even if auto_load.unregister raises.
updater_calls = []
auto_calls = []
orig_pkg_auto_unreg = pkg.auto_load.unregister
orig_pkg_updater_unreg = pkg.addon_updater_ops.unregister
try:
    pkg.auto_load.unregister = lambda: auto_calls.append(1)
    pkg.addon_updater_ops.unregister = lambda: updater_calls.append(1)
    pkg.unregister()
    check("__init__.unregister calls auto_load.unregister then updater unregister once",
          auto_calls == [1] and updater_calls == [1])

    def failing_auto_unreg():
        auto_calls.append(2)
        raise RuntimeError("simulated auto_load teardown error")

    pkg.auto_load.unregister = failing_auto_unreg
    raised_finally = False
    try:
        pkg.unregister()
    except RuntimeError as e:
        raised_finally = "simulated auto_load teardown error" in str(e)
    check("__init__.unregister try/finally still runs addon_updater_ops.unregister on error",
          raised_finally and updater_calls == [1, 1] and auto_calls == [1, 2])
finally:
    pkg.auto_load.unregister = orig_pkg_auto_unreg
    pkg.addon_updater_ops.unregister = orig_pkg_updater_unreg

# settings.unregister() twice is guarded and re-registerable (at end of lifecycle checks).
settings_mod.unregister()
settings_mod.unregister()
check("settings.unregister() twice in a row is safe and removes PointerProperties",
      not hasattr(bpy.types.WindowManager, "asset_bridge")
      and not hasattr(bpy.types.Material, "asset_bridge")
      and not hasattr(bpy.types.ID, "asset_bridge")
      and not hasattr(bpy.types.Scene, "asset_bridge"))
settings_mod.register()
check("settings.register() restores PointerProperties after double unregister",
      hasattr(bpy.types.WindowManager, "asset_bridge") and hasattr(bpy.types.Material, "asset_bridge"))

print(f"ALL {checks} CHECKS PASSED")
