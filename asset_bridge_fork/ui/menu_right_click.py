import bpy
from bpy.types import UILayout
from ..settings import get_ab_settings
from ..operators.op_view_high_res_previews import AB_OT_view_high_res_previews
from .panel_asset_browser import AB_PT_asset_info


def draw_context_options(self, context):
    layout: UILayout = self.layout
    if not AB_PT_asset_info.poll(context):
        return

    selected = get_ab_settings(context).selected_asset
    urls = selected.get_high_res_urls() if selected else []
    if not urls:
        return
    layout.separator()
    row = layout.row(align=True)
    row.enabled = bool(urls)
    text = f"Show High Res Preview{'s' if len(urls) > 1 else ''}"
    row.operator_context = "INVOKE_DEFAULT"
    row.operator(AB_OT_view_high_res_previews.bl_idname, text=text)


_registered = False


def register():
    global _registered
    if not _registered:
        try:
            bpy.types.ASSETBROWSER_MT_context_menu.append(draw_context_options)
            _registered = True
        except (RuntimeError, TypeError):
            pass


def unregister():
    global _registered
    try:
        bpy.types.ASSETBROWSER_MT_context_menu.remove(draw_context_options)
    except (RuntimeError, ValueError, TypeError):
        # Already removed or not registered.
        pass
    _registered = False
