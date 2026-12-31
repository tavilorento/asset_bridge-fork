from bpy.types import Operator
from ..settings import find_task, get_ab_settings


class AB_OT_clear_task(Operator):
    """Clear all Asset Bridge tasks"""
    bl_idname = "asset_bridge.clear_task"
    bl_label = "Clear Task"
    bl_options = {"REGISTER"}

    def execute(self, context):
        ab = get_ab_settings(context)
        # Snapshot keys from list(ab.tasks); removing one invalidates sibling wrappers,
        # so re-resolve each live task by key on every iteration.
        keys = [t.task_key or t.name for t in list(ab.tasks)]
        for key in keys:
            task = find_task(ab, key)
            if task is not None:
                task.cancel(remove=True)
        return {"FINISHED"}
