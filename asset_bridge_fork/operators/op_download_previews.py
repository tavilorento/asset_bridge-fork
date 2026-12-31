import os
from queue import Empty, Queue
from time import perf_counter
from itertools import islice
from threading import Lock, Thread

import bpy
from bpy.props import IntProperty, BoolProperty
from bpy.types import Operator

from ..helpers.button_description import ButtonDescription, button_description
from ..api import get_asset_lists
from ..settings import finish_task_by_key, get_ab_settings, task_is_running
from ..constants import DIRS, PREVIEW_DOWNLOAD_TASK_NAME
from ..helpers.general import check_internet
from ..apis.asset_types import AssetListItem
from .op_report_message import report_message
from . import op_create_dummy_assets
from ..helpers.main_thread import run_in_main_thread

MAX_REPORTED_FAILURES = 3
WORKER_THREADS = 10

_timers = set()
_module_enabled = True


def _register_timer(callback, first_interval=0.01):
    if not _module_enabled:
        return
    bpy.app.timers.register(callback, first_interval=first_interval)
    _timers.add(callback)


def _unregister_timer(callback):
    _timers.discard(callback)
    if bpy.app.timers.is_registered(callback):
        try:
            bpy.app.timers.unregister(callback)
        except (ValueError, RuntimeError):
            pass


def register():
    global _module_enabled
    _module_enabled = True


def unregister():
    global _module_enabled
    _module_enabled = False
    for callback in list(_timers):
        _unregister_timer(callback)
    _timers.clear()


class AB_OT_download_previews(ButtonDescription, Operator):
    """Download the previews for all of the assets"""
    bl_idname = "asset_bridge.download_previews"
    bl_label = "Download Previews"
    bl_options = {"REGISTER"}
    bl_description: button_description("Download the previews for all of the assets")

    reload: BoolProperty()

    test_number: IntProperty(
        description="Download a the given number of previews, used for testing without taking tons of time.",
        options={"HIDDEN", "SKIP_SAVE"},
        default=-1,
    )

    @classmethod
    def poll(cls, context):
        if DIRS.assets is None:
            return False
        try:
            ab = get_ab_settings(context)
            return not task_is_running(ab, PREVIEW_DOWNLOAD_TASK_NAME)
        except (AttributeError, RuntimeError):
            return False

    def execute(self, context):
        if DIRS.assets is None:
            self.report({"ERROR"}, "Set the library folder in Asset Bridge preferences first.")
            return {"CANCELLED"}

        ab = get_ab_settings(context)
        if task_is_running(ab, PREVIEW_DOWNLOAD_TASK_NAME):
            report_message("INFO", "Asset previews are already downloading.")
            return {"CANCELLED"}

        assets = get_asset_lists().all_assets

        if not self.reload:
            existing = os.listdir(DIRS.previews) if DIRS.previews.is_dir() else []
            previews = {p.replace(".png", "") for p in existing}
            assets = {k: v for k, v in assets.items() if k not in previews}

        if self.test_number != -1:
            assets = dict(islice(assets.items(), self.test_number))

        if not assets:
            report_message("INFO", "No new asset previews to download")
            return {"CANCELLED"}

        task = ab.new_task(name=PREVIEW_DOWNLOAD_TASK_NAME)
        task_key = task.task_key
        progress = task.new_progress(len(assets))
        progress.message = "Connecting to the server..."

        def download_all_previews():
            """Runs on a daemon thread; only plain Python data crosses threads here."""
            if not check_internet():
                report_message(
                    "ERROR",
                    "Cannot download the asset previews as there is no internet connection",
                    main_thread=True,
                )
                run_in_main_thread(finish_task_by_key, args=(ab, task_key))
                return

            names = set(assets.keys())
            names_lock = Lock()
            state = {"finished": False}
            failures = []

            def download_preview(asset: AssetListItem):
                if progress.cancelled:
                    return
                try:
                    try:
                        asset.download_preview()
                    except Exception as e:
                        with names_lock:
                            failures.append(asset.ab_idname)
                            failure_count = len(failures)
                        # A server that is down fails every preview: report only the first few.
                        if failure_count <= MAX_REPORTED_FAILURES:
                            report_message(
                                severity="ERROR",
                                message=f"Could not download the preview for {asset.ab_idname}:\n{e}",
                                main_thread=True,
                            )
                finally:
                    progress.increment()
                    with names_lock:
                        names.discard(asset.ab_idname)

            def update_message():
                if not _module_enabled or progress.cancelled:
                    _timers.discard(update_message)
                    return None
                with names_lock:
                    remaining = sorted(names)
                if state["finished"] or not remaining:
                    if state["finished"]:
                        _timers.discard(update_message)
                        return None
                    # Still waiting for the last in-flight downloads to finish.
                    return 0.05
                # Deterministic label from a locked snapshot; no global RNG seeding.
                progress.message = f"(1/2) Downloading: {remaining[0]}.png"
                return 0.05

            run_in_main_thread(_register_timer, args=(update_message, 0.01))

            start = perf_counter()
            download_queue = Queue()
            for asset_item in assets.values():
                download_queue.put(asset_item)

            def download_previews():
                """Worker loop: atomic Queue.get_nowait() avoids empty-queue pop races."""
                while True:
                    try:
                        item = download_queue.get_nowait()
                    except Empty:
                        return
                    download_preview(item)

            threads = [Thread(target=download_previews, daemon=True) for _ in range(WORKER_THREADS)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            state["finished"] = True
            with names_lock:
                failure_count = len(failures)

            if progress.cancelled:
                report_message("INFO", message="Download cancelled.", main_thread=True)
                run_in_main_thread(finish_task_by_key, args=(ab, task_key))
                return

            run_in_main_thread(finish_task_by_key, args=(ab, task_key))
            if failure_count > MAX_REPORTED_FAILURES:
                report_message(
                    "ERROR",
                    message=f"{failure_count} previews could not be downloaded. Check your connection and try again.",
                    main_thread=True,
                )
            report_message(
                "INFO",
                message=f"Downloaded {len(assets) - failure_count} asset previews in {perf_counter() - start:.2f}s",
                main_thread=True,
            )

            def chain_dummy_assets():
                op_create_dummy_assets.mark_preview_chain()
                bpy.ops.asset_bridge.create_dummy_assets("EXEC_DEFAULT")

            run_in_main_thread(chain_dummy_assets)

        # Download the previews on a daemon thread to avoid blocking Blender exit or UI
        thread = Thread(target=download_all_previews, daemon=True)
        thread.start()
        return {"FINISHED"}
