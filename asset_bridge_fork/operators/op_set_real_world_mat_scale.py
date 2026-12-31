from statistics import mean

import bpy
from bpy.props import StringProperty
from bpy.types import Object, Material, Operator

from ..api import get_asset_lists
from ..settings import get_asset_settings
from ..constants import NODES


def set_real_world_mat_scale(material: Material, object: Object):
    """Set real-world texture scale on the mapping scale node (works with or without displacement)."""
    if material is None or material.node_tree is None:
        raise ValueError("Material has no node tree")
    if object is None:
        raise ValueError("No target object provided")

    settings = get_asset_settings(material)
    asset_list_item = get_asset_lists().all_assets.get(settings.idname)
    if asset_list_item is None:
        raise ValueError(f"Asset '{settings.idname}' is not available in the catalog")

    mat_size = getattr(asset_list_item, "ab_material_size", 1.0)
    if not mat_size or mat_size <= 0:
        mat_size = 1.0  # guard zero/negative real-world material size

    size = mean(abs(d) for d in object.dimensions)
    scale_factor = size / mat_size

    nodes = material.node_tree.nodes
    scale_node = nodes.get(NODES.mapping_scale)
    if scale_node is not None:
        sock = scale_node.inputs.get("Scale")
        if sock is None and len(scale_node.inputs) > 3:
            sock = scale_node.inputs[3]
        if sock is None:
            raise ValueError(f"Mapping scale node '{NODES.mapping_scale}' has no Scale input")
        sock.default_value = scale_factor
        return

    # Fallback for legacy materials built before NODES.mapping_scale.
    legacy_value = nodes.get(NODES.scale)
    if legacy_value is not None:
        legacy_value.outputs[0].default_value = scale_factor
        return
    raise ValueError(f"Material is missing scale node '{NODES.mapping_scale}'")


class AB_OT_set_real_world_mat_scale(Operator):
    """Set the real world scale of an asset bridge material based on the dimensions of the provided object"""
    bl_idname = "asset_bridge.set_real_world_mat_scale"
    bl_label = "Set real world material scale"
    bl_options = {"REGISTER"}

    material: StringProperty(name="material")
    object: StringProperty(name="object")

    def execute(self, context):
        material = bpy.data.materials.get(self.material)
        obj = bpy.data.objects.get(self.object)
        if material is None or obj is None:
            self.report({"ERROR"}, "The material or the object no longer exists")
            return {"CANCELLED"}
        try:
            set_real_world_mat_scale(material, obj)
        except ValueError as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}
