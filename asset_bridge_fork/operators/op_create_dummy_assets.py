import traceback
from pathlib import Path
from time import perf_counter

import bpy
from bpy.types import Operator

from ..api import get_asset_lists
from ..settings import find_task, finish_task_by_key, get_ab_settings, task_is_running
from ..constants import DIRS, FILES, PREVIEW_DOWNLOAD_TASK_NAME
from ..helpers.catalog import AssetCatalogFile
from ..helpers.button_description import ButtonDescription, button_description
from ..helpers.library import ensure_bl_asset_library_exists
from ..helpers.process import new_blender_process
from .op_report_message import report_message
from ..helpers.main_thread import force_ui_update

PROCESS_TIMEOUT = 100.0
UPDATE_INTERVAL = 0.05

_active_jobs = set()
_timers = set()
_module_enabled = True
_chain_pending = False


def mark_preview_chain():
    """Hint from the preview downloader that create_dummy_assets continues step 2 of 2."""
    global _chain_pending
    _chain_pending = True


def register():
    global _module_enabled
    _module_enabled = True


def unregister():
    global _module_enabled
    _module_enabled = False
    for job in list(_active_jobs):
        try:
            job.shutdown(finish_task=False)
        except Exception:
            traceback.print_exc()
    _active_jobs.clear()
    for callback in list(_timers):
        _timers.discard(callback)
        if bpy.app.timers.is_registered(callback):
            try:
                bpy.app.timers.unregister(callback)
            except (ValueError, RuntimeError):
                pass
    _timers.clear()


def _tracked_timer_callback(job):
    def run():
        if not _module_enabled or job.done:
            _timers.discard(run)
            return None
        result = job.tick()
        if result is None:
            _timers.discard(run)
            if job._timer_cb is not None:
                job._timer_cb = None
        return result
    return run


class DummyAssetJob:
    """Tracks dummy-asset child Blender processes, log handles and task progress.

    tick() returns the next timer interval or None when finished. Cancel, timeout and
    module shutdown always kill() + wait() processes and finish the task without merging
    partial catalogs.
    """

    def __init__(self, ab, task_key, asset_list_names, dummy_assets_dir, progress, *,
                 proc_factory=None, timeout=PROCESS_TIMEOUT, interval=UPDATE_INTERVAL,
                 continuing=False):
        self.ab = ab
        self.task_key = task_key
        self.asset_list_names = list(asset_list_names)
        self.dummy_dir = Path(dummy_assets_dir)
        self.progress = progress
        self.proc_factory = proc_factory or new_blender_process
        self.timeout = timeout
        self.interval = interval
        self.continuing = continuing
        self.processes = {}
        self.logs = {}
        self._logs_closed = False
        self.start_time = perf_counter()
        self.done = False
        self._timer_cb = None
        _active_jobs.add(self)

    def _finish_task(self):
        finish_task_by_key(self.ab, self.task_key, remove=True)

    def _close_logs(self):
        if self._logs_closed:
            return
        for handle in self.logs.values():
            try:
                if handle is not None and not handle.closed:
                    handle.close()
            except OSError:
                pass
        self._logs_closed = True

    def _read_log(self, name):
        path = self.dummy_dir / f"{name}_log.txt"
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError as error:
            return f"<Could not read log {path}: {error}>"

    def _kill_and_wait(self):
        for process in self.processes.values():
            try:
                process.kill()
            except (OSError, ProcessLookupError):
                pass
            try:
                process.wait()
            except Exception:
                pass
        self._close_logs()

    def start_processes(self):
        try:
            for name in self.asset_list_names:
                log_path = self.dummy_dir / f"{name}_log.txt"
                log_file = open(log_path, "w", encoding="utf-8")
                self.logs[name] = log_file
                try:
                    process = self.proc_factory(
                        FILES.script_create_dummy_assets,
                        script_args=["--asset_list_name", name],
                        log_file=log_file,
                    )
                except Exception:
                    log_file.close()
                    raise
                self.processes[name] = process
        except Exception:
            self.shutdown()
            raise
        return self

    def start_timer(self):
        if self.done or self._timer_cb is not None:
            return self
        cb = _tracked_timer_callback(self)
        self._timer_cb = cb
        if _module_enabled:
            bpy.app.timers.register(cb, first_interval=self.interval)
            _timers.add(cb)
        return self

    def shutdown(self, *, finish_task=True):
        """Stop tracking/cancel everything (used on add-on disable); never merges catalogs.

        finish_task=False is used from module unregister() after AssetTask classes are gone.
        """
        if self.done:
            return
        self._kill_and_wait()
        if finish_task:
            self._finish_task()
        self.done = True
        _active_jobs.discard(self)
        if self._timer_cb is not None:
            cb = self._timer_cb
            self._timer_cb = None
            _timers.discard(cb)
            if bpy.app.timers.is_registered(cb):
                try:
                    bpy.app.timers.unregister(cb)
                except (ValueError, RuntimeError):
                    pass

    def _merge_catalogs(self):
        catalog = AssetCatalogFile(self.dummy_dir)
        catalog.reset()
        for name in self.processes:
            file = self.dummy_dir / f"{name}.cats.txt"
            if not file.is_file():
                raise FileNotFoundError(f"Cannot open catalog file {file}")
            other_catalog = AssetCatalogFile(self.dummy_dir, f"{name}.cats.txt")
            catalog.merge(other_catalog)
        catalog.write()

    def _update_progress_from_files(self):
        total = 0
        for name in self.processes:
            file = self.dummy_dir / f"{name}_progress.txt"
            try:
                with open(file, "r", encoding="utf-8") as f:
                    total += int(f.read().strip())
            except (OSError, ValueError):
                continue
        self.progress.progress = total

    def tick(self):
        if self.done:
            return None
        try:
            task = find_task(self.ab, self.task_key)
            if self.progress.cancelled or task is None:
                self._kill_and_wait()
                report_message("INFO", "Setup cancelled.")
                self._finish_task()
                self.done = True
                _active_jobs.discard(self)
                return None

            # Handle a time out if processes run for more than timeout seconds.
            if perf_counter() - self.start_time > self.timeout:
                self._kill_and_wait()
                logs_out = "\n".join(self._read_log(name) for name in self.processes)
                report_message("ERROR", f"Process timed out, please try again.\n{logs_out[-2000:]}")
                self._finish_task()
                self.done = True
                _active_jobs.discard(self)
                # Return early: never merge partial catalogs or write progress resets.
                return None

            if any(p.poll() is None for p in self.processes.values()):
                self._update_progress_from_files()
                return self.interval

            # All processes exited: close/flush log handles before reading logs.
            self._close_logs()
            failed = [
                name for name, process in self.processes.items()
                if process.returncode
            ]
            if failed:
                logs_out = "\n".join(self._read_log(name) for name in failed)
                report_message("ERROR", f"Error creating assets:\n{logs_out[-2000:]}")
                self._finish_task()
                self.done = True
                _active_jobs.discard(self)
                return None

            self._merge_catalogs()

            for name in self.processes:
                file = self.dummy_dir / f"{name}_progress.txt"
                with open(file, "w", encoding="utf-8") as f:
                    f.write("0")

            prefix = "Downloaded and setup" if self.continuing else "Setup"
            report_message(
                "INFO",
                f"{prefix} {self.progress.max} assets in {perf_counter() - self.start_time:.2f}s",
            )
            self._finish_task()
            force_ui_update(area_types={"PREFERENCES"})
            self.done = True
            _active_jobs.discard(self)
            return None
        except Exception as error:
            traceback.print_exc()
            report_message("ERROR", f"Error setting up dummy assets: {error}")
            self._close_logs()
            self._finish_task()
            self.done = True
            _active_jobs.discard(self)
            return None


class AB_OT_create_dummy_assets(ButtonDescription, Operator):
    """Create the dummy assets representing each online asset"""
    bl_idname = "asset_bridge.create_dummy_assets"
    bl_label = "Create Dummy Assets"
    bl_options = {"REGISTER"}
    bl_description: button_description("Create the dummy assets representing each online asset")

    @classmethod
    def poll(cls, context):
        if DIRS.assets is None or DIRS.dummy_assets is None:
            return False
        try:
            ab = get_ab_settings(context)
            return not task_is_running(ab, PREVIEW_DOWNLOAD_TASK_NAME)
        except (AttributeError, RuntimeError):
            return False

    def execute(self, context):
        global _chain_pending
        if DIRS.assets is None or DIRS.dummy_assets is None:
            self.report({"ERROR"}, "Set the library folder in Asset Bridge preferences first.")
            return {"CANCELLED"}

        ab = get_ab_settings(context)
        if task_is_running(ab, PREVIEW_DOWNLOAD_TASK_NAME):
            report_message("INFO", "Preview or library task is already running.")
            return {"CANCELLED"}

        continuing = _chain_pending
        _chain_pending = False

        asset_lists = get_asset_lists()
        ensure_bl_asset_library_exists()

        # Update/create the progress bar
        task = ab.new_task(PREVIEW_DOWNLOAD_TASK_NAME)
        progress = task.new_progress(max_steps=len(asset_lists.all_assets))
        progress.progress = 0
        if context.area is not None:
            force_ui_update(context.area)

        prefix = "(2/2)" if continuing else ""
        progress.message = f"{prefix} Setting up asset library:"

        job = DummyAssetJob(
            ab,
            task.task_key,
            list(asset_lists.keys()),
            DIRS.dummy_assets,
            progress,
            continuing=continuing,
        ).start_processes().start_timer()
        return {"FINISHED"}
