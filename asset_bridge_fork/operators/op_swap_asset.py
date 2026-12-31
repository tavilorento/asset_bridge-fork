import bpy
from bpy.props import StringProperty
from bpy.types import Collection, ID, Object, NodeTree, Operator
from mathutils import Vector as V

from ..helpers.button_description import ButtonDescription, button_description
from ..api import get_asset_lists
from ..settings import get_asset_settings
from ..helpers.assets import download_and_import_asset
from ..helpers.drawing import point_under_mouse
from ..apis.asset_utils import HDRI, MODEL, MATERIAL


def copy_nodes_settings(from_node_tree: NodeTree, to_node_tree: NodeTree):
    """Copy the input values and link mutings of every node from one tree to another"""
    nodes = from_node_tree.nodes
    for from_node in nodes:
        to_node = to_node_tree.nodes.get(from_node.name)
        if not to_node:
            continue
        if to_node.type == "VALUE":
            to_node.outputs[0].default_value = from_node.outputs[0].default_value
        for from_input, to_input in zip(from_node.inputs, to_node.inputs):
            if hasattr(to_input, "default_value") and hasattr(from_input, "default_value"):
                to_input.default_value = from_input.default_value

            for from_link, to_link in zip(from_input.links, to_input.links):
                to_link.is_muted = from_link.is_muted


def clean_up_material(material):
    """Remove an unused material and only its now-unreferenced images.

    Never removes a material with users > 0, and never removes an image while it is
    still referenced (image.users != 0). Returns True if the material was removed.
    """
    if material is None or material.users > 0:
        return False

    node_tree = getattr(material, "node_tree", None)
    image_names = set()
    if node_tree is not None:
        for node in node_tree.nodes:
            image = getattr(node, "image", None)
            if image is not None:
                try:
                    image_names.add(image.name)
                except ReferenceError:
                    pass

    bpy.data.materials.remove(material)

    for image_name in image_names:
        image = bpy.data.images.get(image_name)
        if image is not None and image.users == 0:
            bpy.data.images.remove(image)
    return True


def _node_images_by_name(node_tree):
    names = set()
    if node_tree is None:
        return names
    for node in node_tree.nodes:
        image = getattr(node, "image", None)
        if image is not None:
            try:
                names.add(image.name)
            except ReferenceError:
                pass
    return names


def complete_hdri_swap(imported, asset_list_item, asset):
    """Replace settings of matching old HDRI worlds; never touch unrelated worlds/images."""
    for world in list(bpy.data.worlds):
        if world == imported:
            continue
        settings = get_asset_settings(world)
        if settings.idname != asset_list_item.ab_idname:
            continue

        if world.node_tree and imported.node_tree:
            copy_nodes_settings(world.node_tree, imported.node_tree)
        if world.users > 0:
            continue

        image_names = _node_images_by_name(world.node_tree)
        bpy.data.worlds.remove(world)
        for image_name in image_names:
            image = bpy.data.images.get(image_name)
            if image is not None and image.users == 0:
                bpy.data.images.remove(image)
    imported.name = asset.import_name


def complete_material_swap(imported, asset_list_item, asset):
    """Copy shader settings from same-asset materials; remove only unused ones."""
    for material in list(bpy.data.materials):
        if material == imported:
            continue
        settings = get_asset_settings(material)
        if settings.idname != asset_list_item.ab_idname:
            continue
        if material.node_tree and imported.node_tree:
            copy_nodes_settings(material.node_tree, imported.node_tree)
        clean_up_material(material)
    imported.name = asset.import_name


def _copy_transform(source, target):
    target.location = source[0]
    target.rotation_euler = source[1]
    target.scale = source[2]


def complete_model_swap(imported, asset_list_item, asset, initial_info=None):
    """Swap an imported model, handling both Collection imports and LINK instance empties.

    Old swapped objects are unlinked and removed via bpy.data.objects.remove(...,
    do_unlink=True). Orphaned meshes, curves, materials, images and collections are removed
    only once their user count reaches 0, so shared data and other instances survive.
    """
    initial_info = initial_info or {}
    old_uuid = initial_info.get("uuid") or ""

    if isinstance(imported, Collection):
        new_object_names = {obj.name for obj in imported.objects}
    elif isinstance(imported, Object):
        # LINK mode returns an instance-collection Empty (an Object, no .objects).
        new_object_names = {imported.name}
    else:
        raise TypeError(f"Unsupported imported model type: {type(imported).__name__}")

    old_objs = []
    old_by_index = {}
    old_by_name = {}
    old_data = {"MESH": set(), "CURVE": set()}
    old_material_names = set()
    old_collection_names = set()

    for obj in list(bpy.data.objects):
        if obj.name in new_object_names:
            continue
        settings = get_asset_settings(obj)
        if not settings.is_asset_bridge or not old_uuid or settings.uuid != old_uuid:
            continue
        old_objs.append(obj)

    for obj in old_objs:
        settings = get_asset_settings(obj)
        snapshot = (obj.location.copy(), obj.rotation_euler.copy(), obj.scale.copy())
        old_by_index.setdefault(settings.index, snapshot)
        old_by_name[obj.name] = snapshot

        if obj.type in old_data and obj.data is not None:
            old_data[obj.type].add(obj.data.name)
        for slot in obj.material_slots:
            if slot.material is not None:
                old_material_names.add(slot.material.name)
        for collection in obj.users_collection:
            if get_asset_settings(collection).idname == asset_list_item.ab_idname:
                old_collection_names.add(collection.name)

    # Copy transforms before removing the old objects.
    if isinstance(imported, Collection):
        for i, new_obj in enumerate(imported.objects):
            new_settings = get_asset_settings(new_obj)
            index = new_settings.index if new_settings.is_asset_bridge else i
            snapshot = old_by_index.get(index, old_by_index.get(i))
            if snapshot is not None:
                _copy_transform(snapshot, new_obj)
    else:
        # Instance-collection Empty: place the Empty itself, never touch linked children.
        snapshot = (
            old_by_name.get(initial_info.get("name"))
            or old_by_index.get(0)
            or (
                (initial_info["location"].copy(), initial_info["rotation"].copy(), initial_info["scale"].copy())
                if all(k in initial_info for k in ("location", "rotation", "scale"))
                else None
            )
        )
        if snapshot is not None:
            _copy_transform(snapshot, imported)

    # Remove the old objects themselves (do_unlink removes every scene/collection link).
    for obj in old_objs:
        live_obj = bpy.data.objects.get(obj.name)
        if live_obj is not None:
            bpy.data.objects.remove(live_obj, do_unlink=True)

    # Remove only genuinely orphaned mesh/curve datablocks.
    for mesh_name in old_data["MESH"]:
        mesh = bpy.data.meshes.get(mesh_name)
        if mesh is not None and mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    for curve_name in old_data["CURVE"]:
        curve = bpy.data.curves.get(curve_name)
        if curve is not None and curve.users == 0:
            bpy.data.curves.remove(curve)

    # Materials are removed only when nothing uses them anymore (e.g. shared with another
    # object -> users > 0 -> material and all of its textures stay intact).
    for material_name in old_material_names:
        clean_up_material(bpy.data.materials.get(material_name))

    # Clean up empty collections that belonged to the removed instance.
    for collection_name in old_collection_names:
        collection = bpy.data.collections.get(collection_name)
        if collection is None or collection.objects or collection == imported:
            continue
        for scene in list(bpy.data.scenes):
            if collection_name in scene.collection.children:
                scene.collection.children.unlink(collection)
        for parent in list(bpy.data.collections):
            if parent != collection and collection_name in parent.children:
                parent.children.unlink(collection)
        if collection.users == 0:
            bpy.data.collections.remove(collection)


def complete_swap(imported, asset_list_item, asset, initial_info=None):
    if asset_list_item.ab_type == HDRI:
        complete_hdri_swap(imported, asset_list_item, asset)
    elif asset_list_item.ab_type == MATERIAL:
        complete_material_swap(imported, asset_list_item, asset)
    elif asset_list_item.ab_type == MODEL:
        complete_model_swap(imported, asset_list_item, asset, initial_info)


class AB_OT_swap_asset(ButtonDescription, Operator):
    """Swap Asset"""
    bl_idname = "asset_bridge.swap_asset"
    bl_label = "Swap Asset"
    bl_options = {"REGISTER"}
    bl_description: button_description("Swap Asset")

    to_quality: StringProperty()

    asset_id: StringProperty(description="The identifier of the asset to be swapped")

    @classmethod
    def poll(cls, context):
        return context is not None and getattr(context, "scene", None) is not None

    def execute(self, context):
        asset_list_item = get_asset_lists().all_assets.get(self.asset_id)
        if asset_list_item is None:
            self.report({"ERROR"}, f"Asset is unavailable: {self.asset_id}")
            return {"CANCELLED"}
        try:
            asset = asset_list_item.to_asset(self.to_quality, "APPEND_REUSE")
        except Exception as error:
            self.report({"ERROR"}, f"Cannot prepare swap quality {self.to_quality!r}: {error}")
            return {"CANCELLED"}
        initial_obj: Object = context.object

        # Find 3D coordinates of the point under the mouse cursor
        if asset_list_item.ab_type == HDRI:
            location = V((0, 0, 0))
            region = context.region
            if region is not None and context.area is not None:
                npanel_width = 0
                for r in context.area.regions:
                    if r.type == "UI":
                        npanel_width = r.width
                center = V(((region.width - npanel_width) / 2, region.height / 2))
                try:
                    found = point_under_mouse(context, center, region=region)
                    if found is not None:
                        location = found
                except (ValueError, ZeroDivisionError):
                    pass
            initial_info = None
        else:
            if initial_obj is None:
                self.report({"ERROR"}, "Select an object whose quality you want to swap.")
                return {"CANCELLED"}
            location = initial_obj.location.copy()
            initial_info = {
                "uuid": get_asset_settings(initial_obj).uuid,
                "name": initial_obj.name,
            }

        target_name = ""
        slot_idx = -1
        if asset_list_item.ab_type == MATERIAL:
            active_idx = initial_obj.active_material_index
            if not (0 <= active_idx < len(initial_obj.material_slots)):
                self.report({"ERROR"}, "Active object has no valid material slot to swap.")
                return {"CANCELLED"}
            target_name = initial_obj.name
            slot_idx = active_idx

        def on_completion(imported: ID):
            """Called once the new quality has been imported"""
            complete_swap(imported, asset_list_item, asset, initial_info)

        download_and_import_asset(
            context,
            asset,
            None,
            draw=True,
            location=location,
            on_completion=on_completion,
            target_object_name=target_name,
            material_slot_index=slot_idx,
            scene_name=context.scene.name if context.scene else None,
        )
        return {"FINISHED"}
