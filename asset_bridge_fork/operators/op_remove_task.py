from bpy.props import StringProperty
from bpy.types import Operator

from ..settings import AssetTask, find_task, get_ab_settings


class AB_OT_remove_task(Operator):
    """Remove an Asset Bridge task"""
    bl_idname = "asset_bridge.remove_task"
    bl_label = "Remove Task"
    bl_options = {"REGISTER"}

    name: StringProperty()

    def execute(self, context):
        if not self.name:
            return {"CANCELLED"}

        ab = get_ab_settings(context)
        # find_task uses ab.tasks.get(name) (plus unique task_key match); never raises KeyError.
        task: AssetTask = find_task(ab, self.name)
        if task is None:
            return {"CANCELLED"}

        task.finish(remove=True)
        return {"FINISHED"}
