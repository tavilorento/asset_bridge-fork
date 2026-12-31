from uuid import uuid4

from bpy.props import IntProperty, BoolProperty, EnumProperty, StringProperty
from bpy.types import Operator

from ..ui.ui_helpers import wrap_text
from ..helpers.main_thread import run_in_main_thread

# Token -> confirm callback. `confirm_op` property carries the token (no class attrs or re-registration).
_CONFIRM_CALLBACKS = {}


def clear_pending_popups():
    _CONFIRM_CALLBACKS.clear()


def _invoke_show_popup(kwargs):
    import bpy
    return bpy.ops.asset_bridge.show_popup("INVOKE_DEFAULT", **kwargs)


class AB_OT_show_popup(Operator):
    """Show a popup with the given message to the user"""
    bl_idname = "asset_bridge.show_popup"
    bl_label = "Show Popup"
    bl_options = {"REGISTER"}

    severity: EnumProperty(
        items=[
            ("INFO", "Info", "Normal text"),
            ("WARNING", "Warning", "Red text"),
        ],
        default="INFO",
    )

    message: StringProperty(default="")

    title: StringProperty(default="")

    width: IntProperty(default=300)

    centered: BoolProperty(default=True)

    confirm: BoolProperty(default=False, description="Show a confirm button at the bottom of the popup")

    confirm_op: StringProperty(default="")

    def invoke(self, context, event):
        try:
            if self.confirm:
                return context.window_manager.invoke_props_dialog(self, width=self.width)
            return context.window_manager.invoke_popup(self, width=self.width)
        except Exception:
            if self.confirm_op:
                _CONFIRM_CALLBACKS.pop(self.confirm_op, None)
            raise

    def draw(self, context):
        layout = self.layout
        layout.alert = self.severity != "INFO"

        col = layout.column(align=True)
        box = col.box().column(align=True)
        if self.title:
            row = box.row(align=True)
            row.alignment = "CENTER"
            row.label(text=self.title)
            box = col.box().column(align=True)

        box.scale_y = 0.8
        wrap_text(context, self.message, box, centered=self.centered, width=self.width + 100)

    def execute(self, context):
        token = self.confirm_op
        cb = _CONFIRM_CALLBACKS.pop(token, None) if token else None
        if cb is not None:
            cb()
        return {"FINISHED"}

    def cancel(self, context):
        # Dismissed/Esc popup: drop its confirm callback without running it.
        if self.confirm_op:
            _CONFIRM_CALLBACKS.pop(self.confirm_op, None)
        return {"CANCELLED"}


def unregister():
    clear_pending_popups()


def show_popup(
    message="Message!",
    severity="INFO",
    title="",
    width=300,
    centered=True,
    confirm=False,
    confirm_op="",
    confirm_func=None,
    main_thread=False,
):
    if main_thread:
        run_in_main_thread(
            show_popup,
            args=(),
            kwargs={
                "message": message,
                "severity": severity,
                "title": title,
                "width": width,
                "centered": centered,
                "confirm": confirm,
                "confirm_op": confirm_op,
                "confirm_func": confirm_func,
                "main_thread": False,
            },
        )
        return None

    token = ""
    if confirm_func is not None:
        token = uuid4().hex
        _CONFIRM_CALLBACKS[token] = confirm_func

    kwargs = {
        "message": message,
        "severity": severity,
        "title": title,
        "width": width,
        "centered": centered,
        "confirm": confirm,
        # Reuse existing string property to carry the callback token.
        "confirm_op": token or confirm_op,
    }
    try:
        return _invoke_show_popup(kwargs)
    except Exception:
        if token:
            _CONFIRM_CALLBACKS.pop(token, None)
        raise
