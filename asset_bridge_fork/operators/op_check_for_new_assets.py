import traceback
from threading import Thread

import bpy
from bpy.props import BoolProperty
from bpy.types import Operator

from ..helpers.button_description import ButtonDescription, button_description
from ..api import get_asset_lists
from ..settings import find_task, finish_task_by_key, get_ab_settings, task_is_running
from ..constants import DIRS, CHECK_NEW_ASSETS_TASK_NAME
from ..helpers.process import format_traceback
from ..helpers.general import check_internet
from .op_report_message import report_message
from ..helpers.main_thread import force_ui_update

_timers = set()
_module_enabled = True


def _register_timer(callback, first_interval=0.1):
    if not _module_enabled:
        return
    bpy.app.timers.register(callback, first_interval=first_interval)
    _timers.add(callback)


def register():
    global _module_enabled
    _module_enabled = True


def unregister():
    global _module_enabled
    _module_enabled = False
    for callback in list(_timers):
        _timers.discard(callback)
        if bpy.app.timers.is_registered(callback):
            try:
                bpy.app.timers.unregister(callback)
            except (ValueError, RuntimeError):
                pass
    _timers.clear()


class AB_OT_check_for_new_assets(ButtonDescription, Operator):
    """Re download the asset lists and check for new assets"""
    bl_idname = "asset_bridge.check_for_new_assets"
    bl_label = "Check for new assets"
    bl_options = {"REGISTER"}
    bl_description: button_description("Re download the asset lists and check for new assets")

    report_message: BoolProperty(default=True)

    auto_download: BoolProperty(default=False, description="Whether to automatically download newly found previews")

    @classmethod
    def poll(cls, context):
        if DIRS.assets is None:
            return False
        try:
            ab = get_ab_settings(context)
            return not task_is_running(ab, CHECK_NEW_ASSETS_TASK_NAME)
        except (AttributeError, RuntimeError):
            return False

    def execute(self, context):
        if DIRS.assets is None:
            self.report({"ERROR"}, "Set the library folder in Asset Bridge preferences first.")
            return {"CANCELLED"}

        ab = get_ab_settings(context)
        if task_is_running(ab, CHECK_NEW_ASSETS_TASK_NAME):
            report_message("INFO", "Already checking for new assets.")
            return {"CANCELLED"}

        lists_obj = get_asset_lists()
        task = ab.new_task(name=CHECK_NEW_ASSETS_TASK_NAME)
        task_key = task.task_key
        progress = task.new_progress(max_steps=1)
        progress.message = "Connecting to the server..."
        # Keep plain values for later timer ticks; never capture raw task RNA refs.
        show_messages = self.report_message
        auto_download = self.auto_download

        connection = {"offline": False, "error": None, "threads": None}

        def connect():
            try:
                if check_internet():
                    connection["threads"] = lists_obj.initialize_all(blocking=False)
                else:
                    connection["offline"] = True
            except Exception as error:
                connection["error"] = error

        Thread(target=connect, daemon=True).start()
        sized = False

        def finish():
            nonlocal sized
            if not _module_enabled:
                _timers.discard(finish)
                return None
            try:
                task = find_task(ab, task_key)
                if task is None or task.cancelled:
                    if task is not None:
                        task.finish(remove=True)
                    _timers.discard(finish)
                    return None

                if connection["offline"]:
                    report_message("ERROR", "Can't check for new assets, no internet connection detected")
                    task.finish(remove=True)
                    _timers.discard(finish)
                    return None

                if connection["error"] is not None:
                    error = connection["error"]
                    report_message("ERROR", f"Error checking for new assets: {format_traceback(error)}")
                    task.finish(remove=True)
                    _timers.discard(finish)
                    return None

                threads = connection["threads"]
                if threads is None:
                    return 0.1

                if not sized:
                    task.progress.max = max(len(threads), 1)
                    sized = True

                finished_count = sum(1 for thread in threads if not thread.is_alive())
                if finished_count < len(threads):
                    alive = [t for t in threads if t.is_alive()]
                    if alive:
                        entry = lists_obj.get(alive[0].name)
                        label = getattr(entry, "label", alive[0].name)
                        task.update_progress(
                            finished_count,
                            message=f"Getting asset list from {label} ({finished_count + 1}/{len(threads)})",
                        )
                    return 0.1

                task.finish(remove=True)
                _timers.discard(finish)
                new_assets = lists_obj.new_assets_available()
                if new_assets:
                    if show_messages:
                        suffix = "s" if new_assets > 1 else ""
                        are = "are" if new_assets > 1 else "is"
                        report_message("INFO", f"There {are} {new_assets} new asset{suffix} to download.")
                        if auto_download:
                            bpy.ops.asset_bridge.download_previews("EXEC_DEFAULT")
                else:
                    if show_messages:
                        report_message("INFO", "No new assets found, you're up to date!")
                    if auto_download:
                        bpy.ops.asset_bridge.create_dummy_assets("EXEC_DEFAULT")

                force_ui_update(area_types={"PREFERENCES"})
            except Exception as error:
                traceback.print_exc()
                report_message("ERROR", f"Error checking for new assets: {format_traceback(error)}")
                finish_task_by_key(ab, task_key)
                _timers.discard(finish)
            return None

        _register_timer(finish, first_interval=0.1)
        return {"FINISHED"}
