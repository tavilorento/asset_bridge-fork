"""DummyAssetJob cancel/timeout/unregister kill+wait, log closing, task finish and catalog guards.

Uses fake Popen doubles — never spawns real child Blender processes.
"""
import os
import tempfile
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

settings_mod = __import__(MODULE + ".settings", fromlist=["x"])
op_dummy = __import__(MODULE + ".operators.op_create_dummy_assets", fromlist=["x"])
catalog_mod = __import__(MODULE + ".helpers.catalog", fromlist=["x"])


class FakeProc:
    def __init__(self, running=True, returncode=0):
        self._running = running
        self.returncode = None if running else returncode
        self._exit_code = returncode
        self.kill_calls = 0
        self.wait_calls = 0
        self.poll_calls = 0

    def poll(self):
        self.poll_calls += 1
        if self._running:
            return None
        return self.returncode

    def kill(self):
        self.kill_calls += 1
        self._running = False
        self.returncode = -9

    def wait(self, timeout=None):
        self.wait_calls += 1
        self._running = False
        if self.returncode is None:
            self.returncode = self._exit_code if self._exit_code is not None else 0
        return self.returncode


def make_log_writer(proc, text="fake subprocess output"):
    def factory(script, script_args=None, log_file=None):
        if log_file is not None:
            log_file.write(text + "\n")
        return proc
    return factory


def fresh_job(ab, tmp, procs, timeout=100.0):
    task = ab.new_task("dummy_task_under_test")
    progress = task.new_progress(max_steps=10)
    names = list(procs.keys())
    logs_sent = {}

    def factory(script, script_args=None, log_file=None):
        name = script_args[1] if script_args and len(script_args) > 1 else names[0]
        # Find matching key by script_args ordering from names list.
        if log_file is not None:
            log_file.write(f"output for {name}\n")
        return procs[name]

    job = op_dummy.DummyAssetJob(
        ab,
        task.task_key,
        names,
        tmp,
        progress,
        proc_factory=factory,
        timeout=timeout,
        interval=0.25,
        continuing=True,
    ).start_processes()
    return job, task, progress


ab = bpy.context.window_manager.asset_bridge
reports = []
orig_report = op_dummy.report_message
op_dummy.report_message = lambda severity, message, **kw: reports.append((severity, message))

try:
    op_dummy.register()
    sentinel_catalog = "# Existing Catalog Keep Intact\n"

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)

        # ---- 1. Cancel: kill + wait on all, logs closed, task finished/removed, no merge ----
        (td / "blender_assets.cats.txt").write_text(sentinel_catalog, encoding="utf-8")
        procs_c = {"listA": FakeProc(running=True), "listB": FakeProc(running=True)}
        job_c, task_c, progress_c = fresh_job(ab, td, procs_c)
        task_c_key = task_c.task_key
        progress_c.cancel()  # user cancel sets progress.cancelled
        r_c = job_c.tick()
        check("cancel tick returns None and marks job done", r_c is None and job_c.done is True)
        check("cancel calls kill() AND wait() on every child process",
              all(p.kill_calls >= 1 and p.wait_calls >= 1 for p in procs_c.values()))
        check("cancel closes all child log handles", all(h.closed for h in job_c.logs.values()))
        check("cancel finishes and removes task and pops progress store",
              settings_mod.find_task(ab, task_c_key) is None and task_c_key not in ab.tasks_progress)
        check("cancel never merges partial catalogs", (td / "blender_assets.cats.txt").read_text(encoding="utf-8") == sentinel_catalog)

        # ---- 2. Timeout: early progress works, then kill+wait, finish task, no catalog merge/progress reset ----
        for f in td.glob("*_progress.txt"):
            f.unlink()
        procs_t = {"listA": FakeProc(running=True), "listB": FakeProc(running=True)}
        job_t, task_t, progress_t = fresh_job(ab, td, procs_t, timeout=0.05)
        task_t_key = task_t.task_key
        # Write progress file so normal tick exercises progress update.
        with open(td / "listA_progress.txt", "w", encoding="utf-8") as f:
            f.write("4")
        reports.clear()
        r_normal = job_t.tick()
        check("running job normal tick returns interval and updates progress",
              r_normal == 0.25 and progress_t.progress == 4)

        job_t.start_time -= 10.0  # simulate elapsed beyond timeout
        r_to = job_t.tick()
        check("timeout tick returns None and finishes job", r_to is None and job_t.done is True)
        check("timeout calls kill() AND wait() on every child process and closes logs",
              all(p.kill_calls >= 1 and p.wait_calls >= 1 for p in procs_t.values())
              and all(h.closed for h in job_t.logs.values()))
        check("timeout finishes and removes task",
              settings_mod.find_task(ab, task_t_key) is None and task_t_key not in ab.tasks_progress)
        check("timeout returns early without merging catalogs or resetting progress files",
              (td / "blender_assets.cats.txt").read_text(encoding="utf-8") == sentinel_catalog
              and (td / "listA_progress.txt").read_text(encoding="utf-8") == "4"
              and any("timed out" in msg.lower() and sev == "ERROR" for sev, msg in reports))

        # ---- 3. Missing .cats.txt raises FileNotFoundError (not FileExistsError) and tick finishes task ----
        procs_m = {"listA": FakeProc(running=False, returncode=0)}
        job_m, task_m, _ = fresh_job(ab, td, procs_m)
        task_m_key = task_m.task_key
        # Remove any existing per-list cats file so it is genuinely missing.
        cat_file = td / "listA.cats.txt"
        cat_file.unlink(missing_ok=True)
        missing_err = None
        try:
            job_m._merge_catalogs()
        except FileNotFoundError as e:
            missing_err = e
        except Exception as e:
            missing_err = e
        check("_merge_catalogs raises FileNotFoundError for missing .cats.txt", type(missing_err) is FileNotFoundError)
        check("cancel/timeout tests never touched unrelated listA.cats.txt path when absent", not cat_file.exists())

        reports.clear()
        r_m = job_m.tick()  # catches internally, reports, finishes task, closes logs
        check("missing .cats.txt inside tick reports error, finishes task and closes logs without sticking timer",
              r_m is None and job_m.done is True
              and settings_mod.find_task(ab, task_m_key) is None
              and all(h.closed for h in job_m.logs.values())
              and any("Cannot open catalog file" in msg for _, msg in reports))

        # ---- 4. Task externally removed/cancelled while job running ----------------------------------
        procs_x = {"listX": FakeProc(running=True)}
        job_x, task_x, _ = fresh_job(ab, td, procs_x)
        task_x.cancel(remove=True)  # external cancel removes task (no other task wrappers needed below)
        check("externally removed task makes tick abort cleanly with kill+wait and no merge",
              job_x.tick() is None and job_x.done is True
              and procs_x["listX"].kill_calls >= 1 and procs_x["listX"].wait_calls >= 1)

        # ---- 5. Happy path merges catalogs, resets progress and finishes task ---------------------------
        (td / "blender_assets.cats.txt").unlink(missing_ok=True)
        procs_ok = {"okList": FakeProc(running=False, returncode=0)}
        job_ok, task_ok, progress_ok = fresh_job(ab, td, procs_ok)
        task_ok_key = task_ok.task_key
        # Write a valid per-list catalog file.
        ok_cat = catalog_mod.AssetCatalogFile(td, "okList.cats.txt", load_from_file=False)
        ok_cat.add_catalog("Materials", "Materials")
        ok_cat.write()
        with open(td / "okList_progress.txt", "w", encoding="utf-8") as f:
            f.write("1")
        r_ok = job_ok.tick()
        check("successful run merges catalogs, resets progress file, closes logs and removes task",
              r_ok is None and job_ok.done is True
              and (td / "blender_assets.cats.txt").is_file()
              and (td / "blender_assets.cats.txt").stat().st_size > 0
              and (td / "okList_progress.txt").read_text(encoding="utf-8") == "0"
              and all(h.closed for h in job_ok.logs.values())
              and settings_mod.find_task(ab, task_ok_key) is None)

        # ---- 6. Module unregister() cleans tracked jobs, processes and timers -----------------------------
        procs_u = {"uList": FakeProc(running=True)}
        job_u, task_u, _ = fresh_job(ab, td, procs_u)
        # start_timer registers a real Blender timer tracked by module.
        job_u.start_timer()
        t_cb = job_u._timer_cb
        check("job.start_timer registers tracked Blender timer", t_cb is not None and bpy.app.timers.is_registered(t_cb) and t_cb in op_dummy._timers)
        op_dummy.unregister()
        check("module unregister kills+waits child processes, unregisters timers, clears tracking",
              job_u.done is True
              and procs_u["uList"].kill_calls >= 1 and procs_u["uList"].wait_calls >= 1
              and not bpy.app.timers.is_registered(t_cb)
              and not op_dummy._timers and not op_dummy._active_jobs)
        op_dummy.register()
        # Clean leftover task created for job_u since module unregister skips RNA on class teardown.
        task_u.finish(remove=True)
finally:
    op_dummy.report_message = orig_report
    op_dummy.register()

print(f"ALL {checks} CHECKS PASSED")
