"""Swap cleanup never deletes unrelated worlds or shared materials/textures, removes old
objects cleanly, handles LINK instance empties, and reports on_completion exceptions.
"""
import os
from types import SimpleNamespace

import bpy
from mathutils import Vector as V

MODULE = os.environ["ADDON_MODULE"]
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


if MODULE not in bpy.context.preferences.addons:
    bpy.context.preferences.addons.new().module = MODULE

swap_mod = __import__(MODULE + ".operators.op_swap_asset", fromlist=["x"])
assets_mod = __import__(MODULE + ".helpers.assets", fromlist=["x"])
asset_utils = __import__(MODULE + ".apis.asset_utils", fromlist=["x"])

HDRI, MATERIAL, MODEL = asset_utils.HDRI, asset_utils.MATERIAL, asset_utils.MODEL


def make_material_with_image(name, image_name, idname=None):
    img = bpy.data.images.new(image_name, 4, 4)
    mat = bpy.data.materials.new(name)
    node = mat.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = img
    if idname:
        mat.asset_bridge.is_asset_bridge = True
        mat.asset_bridge.idname = idname
    return mat, img


# ---- HDRI swap -----------------------------------------------------------------------
old_scene_world = bpy.context.scene.world
unrelated_world = bpy.data.worlds.new("UnrelatedUnusedWorld")  # users == 0
unrel_tex = unrelated_world.node_tree.nodes.new("ShaderNodeTexImage")
unrel_img = bpy.data.images.new("UnrelatedUnusedImage", 4, 4)
unrel_tex.image = unrel_img

other_scene = bpy.data.scenes.new("SwapOtherScene")
still_used_world = bpy.data.worlds.new("StillUsedMatchingWorld")
still_used_world.asset_bridge.is_asset_bridge = True
still_used_world.asset_bridge.idname = "ph_swap_sky"
other_scene.world = still_used_world  # users == 1 even after main scene switches

old_world = bpy.data.worlds.new("OldMatchingWorld")
old_world.asset_bridge.is_asset_bridge = True
old_world.asset_bridge.idname = "ph_swap_sky"
old_tex = old_world.node_tree.nodes.new("ShaderNodeTexImage")
old_img = bpy.data.images.new("OldMatchingImage", 4, 4)
old_tex.image = old_img

imported_world = bpy.data.worlds.new("NewImportedWorld")
imported_world.asset_bridge.is_asset_bridge = True
imported_world.asset_bridge.idname = "ph_swap_sky"
bpy.context.scene.world = imported_world
check("precondition: unrelated and old matching worlds both have users == 0 or isolated users",
      unrelated_world.users == 0 and old_world.users == 0 and still_used_world.users > 0)

swap_mod.complete_hdri_swap(
    imported_world,
    SimpleNamespace(ab_idname="ph_swap_sky", ab_type=HDRI),
    SimpleNamespace(import_name="ph_swap_sky_2k"),
)
check("HDRI swap leaves unrelated unused world intact", bpy.data.worlds.get("UnrelatedUnusedWorld") is not None)
check("HDRI swap leaves unrelated world's image intact",
      bpy.data.images.get("UnrelatedUnusedImage") is not None and unrel_tex.image == unrel_img)
check("HDRI swap removes replaced unused matching world and its orphan image",
      bpy.data.worlds.get("OldMatchingWorld") is None and bpy.data.images.get("OldMatchingImage") is None)
check("HDRI swap never force-removes matching world still used by another scene",
      bpy.data.worlds.get("StillUsedMatchingWorld") is not None)
check("HDRI swap names imported world", imported_world.name == "ph_swap_sky_2k")

# Cleanup HDRI fixtures.
bpy.context.scene.world = old_scene_world
bpy.data.scenes.remove(other_scene)
for wname in ("UnrelatedUnusedWorld", "StillUsedMatchingWorld", "NewImportedWorld", "ph_swap_sky_2k"):
    w = bpy.data.worlds.get(wname)
    if w is not None:
        bpy.data.worlds.remove(w)
for iname in ("UnrelatedUnusedImage",):
    im = bpy.data.images.get(iname)
    if im is not None:
        bpy.data.images.remove(im)

# ---- Material swap -------------------------------------------------------------------
old_mat, shared_img = make_material_with_image("SharedOldSwapMat", "SharedMatImage", "ph_swap_mat")
orphan_mat, orphan_img = make_material_with_image("OrphanOldSwapMat", "OrphanMatImage", "ph_swap_mat")

me_a = bpy.data.meshes.new("SwapObjAMesh")
me_b = bpy.data.meshes.new("SwapObjBMesh")
me_a.materials.append(old_mat)
me_b.materials.append(old_mat)
obj_a = bpy.data.objects.new("SwapObjA", me_a)
obj_b = bpy.data.objects.new("SwapObjB", me_b)
bpy.context.scene.collection.objects.link(obj_a)
bpy.context.scene.collection.objects.link(obj_b)

imported_mat, imported_img = make_material_with_image("ImportedNewSwapMat", "ImportedMatImage", "ph_swap_mat")
# Simulate helpers/assets.import_asset replacing only the target object's slot.
obj_a.material_slots[0].material = imported_mat
check("precondition: old material still used by other object", old_mat.users == 1)

item_mat = SimpleNamespace(ab_idname="ph_swap_mat", ab_type=MATERIAL)
asset_mat = SimpleNamespace(import_name="ph_swap_mat_2k")
swap_mod.complete_material_swap(imported_mat, item_mat, asset_mat)
check("material swap preserves material still used by another object", bpy.data.materials.get(old_mat.name) is not None)
check("material swap preserves shared texture and its link on other object's material",
      bpy.data.images.get("SharedMatImage") is not None
      and any(getattr(n, "image", None) == shared_img for n in old_mat.node_tree.nodes))
check("material swap names imported material", imported_mat.name == "ph_swap_mat_2k")

# Now also clean up the orphan material explicitly via a second pass with orphan_mat already 0 users.
# orphan_mat had users == 0 all along; previous pass should already have removed it.
check("material swap removes genuinely unused material and its orphan image",
      bpy.data.materials.get("OrphanOldSwapMat") is None and bpy.data.images.get("OrphanMatImage") is None)

# Clean up material fixtures (also verifies clean_up_material on now-unused old_mat).
for o in (obj_a, obj_b):
    bpy.data.objects.remove(o, do_unlink=True)
for m in (me_a, me_b):
    if m.users == 0:
        bpy.data.meshes.remove(m)
swap_mod.clean_up_material(bpy.data.materials.get(old_mat.name))
check("clean_up_material removes material and image only once users reach 0",
      bpy.data.materials.get("SharedOldSwapMat") is None and bpy.data.images.get("SharedMatImage") is None)
for m in list(bpy.data.materials):
    if m.name in {"ph_swap_mat_2k"} or m == imported_mat:
        bpy.data.materials.remove(m)
im = bpy.data.images.get("ImportedMatImage")
if im is not None:
    bpy.data.images.remove(im)

# ---- Model swap (Collection import): remove old objects, preserve shared data ---------
shared_mat, shared_tex_img = make_material_with_image("SharedModelMat", "SharedModelTexImg")
own_mat, own_tex_img = make_material_with_image("ExclusiveModelMat", "ExclusiveModelTexImg")

shared_mesh = bpy.data.meshes.new("SharedModelMesh")
shared_mesh.materials.append(shared_mat)
own_mesh = bpy.data.meshes.new("ExclusiveModelMesh")
own_mesh.materials.append(own_mat)

other_model_obj = bpy.data.objects.new("UnrelatedObjectUsingSharedMesh", shared_mesh)
bpy.context.scene.collection.objects.link(other_model_obj)

old_coll = bpy.data.collections.new("OldModelCollection")
old_coll.asset_bridge.is_asset_bridge = True
old_coll.asset_bridge.idname = "ph_swap_model"
bpy.context.scene.collection.children.link(old_coll)

old0 = bpy.data.objects.new("OldModelObj_0", own_mesh)
old1 = bpy.data.objects.new("OldModelObj_1", shared_mesh)
old_coll.objects.link(old0)
old_coll.objects.link(old1)
old0.location = V((3, 4, 5))
old1.location = V((7, 8, 9))
for idx, o in enumerate((old0, old1)):
    o.asset_bridge.is_asset_bridge = True
    o.asset_bridge.idname = "ph_swap_model"
    o.asset_bridge.uuid = "uuid-old-instance"
    o.asset_bridge.index = idx

new_coll = bpy.data.collections.new("NewModelCollection")
new_coll.asset_bridge.is_asset_bridge = True
new_coll.asset_bridge.idname = "ph_swap_model"
bpy.context.scene.collection.children.link(new_coll)
new0 = bpy.data.objects.new("NewModelObj_0", bpy.data.meshes.new("NewMesh0"))
new1 = bpy.data.objects.new("NewModelObj_1", bpy.data.meshes.new("NewMesh1"))
new_coll.objects.link(new0)
new_coll.objects.link(new1)
for idx, o in enumerate((new0, new1)):
    o.asset_bridge.is_asset_bridge = True
    o.asset_bridge.idname = "ph_swap_model"
    o.asset_bridge.uuid = "uuid-new-instance"
    o.asset_bridge.index = idx

old0_name, old1_name, old_coll_name = old0.name, old1.name, old_coll.name
swap_mod.complete_model_swap(
    new_coll,
    SimpleNamespace(ab_idname="ph_swap_model", ab_type=MODEL),
    SimpleNamespace(import_name="ph_swap_model_2k"),
    {"uuid": "uuid-old-instance", "name": old0_name},
)
check("model swap removes old mesh objects completely (no empty shells left)",
      bpy.data.objects.get(old0_name) is None and bpy.data.objects.get(old1_name) is None)
check("model swap keeps unrelated object using shared mesh intact",
      bpy.data.objects.get("UnrelatedObjectUsingSharedMesh") is not None and shared_mesh.users == 1)
check("model swap preserves shared mesh data still used elsewhere",
      bpy.data.meshes.get("SharedModelMesh") is not None)
check("model swap removes exclusive orphaned mesh data", bpy.data.meshes.get("ExclusiveModelMesh") is None)
check("model swap preserves shared material AND its texture while still used",
      bpy.data.materials.get("SharedModelMat") is not None and bpy.data.images.get("SharedModelTexImg") is not None)
check("model swap removes exclusive orphaned material and its texture",
      bpy.data.materials.get("ExclusiveModelMat") is None and bpy.data.images.get("ExclusiveModelTexImg") is None)
check("model swap copies old transforms onto new objects by index",
      tuple(new0.location) == (3, 4, 5) and tuple(new1.location) == (7, 8, 9))
check("model swap removes emptied old collection", bpy.data.collections.get(old_coll_name) is None)

# Cleanup model fixtures.
bpy.data.objects.remove(other_model_obj, do_unlink=True)
for o in (new0, new1):
    me = o.data
    bpy.data.objects.remove(o, do_unlink=True)
    if me.users == 0:
        bpy.data.meshes.remove(me)
bpy.data.collections.remove(new_coll)
if shared_mesh.users == 0:
    bpy.data.meshes.remove(shared_mesh)
swap_mod.clean_up_material(bpy.data.materials.get("SharedModelMat"))
im = bpy.data.images.get("SharedModelTexImg")
if im is not None:
    bpy.data.images.remove(im)

# ---- LINK mode instance-collection Empty ---------------------------------------------
linked_coll = bpy.data.collections.new("LinkedModelContents")
child_mesh = bpy.data.meshes.new("LinkedChildMesh")
child_obj = bpy.data.objects.new("LinkedChildObj", child_mesh)
linked_coll.objects.link(child_obj)  # intentionally NOT linked directly to scene

link_empty = bpy.data.objects.new("ImportedLinkInstanceEmpty", None)
link_empty.instance_type = "COLLECTION"
link_empty.instance_collection = linked_coll
bpy.context.scene.collection.objects.link(link_empty)
link_empty.asset_bridge.is_asset_bridge = True
link_empty.asset_bridge.idname = "ph_link_model"
link_empty.asset_bridge.uuid = "uuid-link-new"
link_empty.location = (0, 0, 0)

old_link = bpy.data.objects.new("OldLinkInstanceObject", None)
bpy.context.scene.collection.objects.link(old_link)
old_link.asset_bridge.is_asset_bridge = True
old_link.asset_bridge.idname = "ph_link_model"
old_link.asset_bridge.uuid = "uuid-link-old"
old_link.asset_bridge.index = 0
old_link.location = V((11, 12, 13))
old_link_name = old_link.name

check("precondition: LINK result is an Object (no .objects collection attribute)",
      isinstance(link_empty, bpy.types.Object) and not hasattr(link_empty, "objects"))
swap_mod.complete_model_swap(
    link_empty,
    SimpleNamespace(ab_idname="ph_link_model", ab_type=MODEL),
    SimpleNamespace(import_name="ph_link_model_4k"),
    {"uuid": "uuid-link-old", "name": old_link_name},
)
check("LINK instance swap succeeds without .objects AttributeError and removes old object",
      bpy.data.objects.get(link_empty.name) is not None and bpy.data.objects.get(old_link_name) is None)
check("LINK instance swap copies placement onto instance Empty", tuple(link_empty.location) == (11, 12, 13))
check("LINK instance collection and children left untouched",
      link_empty.instance_collection == linked_coll and child_obj.name in linked_coll.objects)

# Also verify helpers/assets.import_asset handles LINK instance placement/settings cleanly.
link_for_place = bpy.data.objects.new("LinkPlaceHelperEmpty", None)
link_for_place.instance_type = "COLLECTION"
link_for_place.instance_collection = linked_coll
bpy.context.scene.collection.objects.link(link_for_place)
fake_asset = SimpleNamespace(
    list_item=SimpleNamespace(ab_type=MODEL, ab_idname="ph_link_helper"),
    quality_level="2k",
    import_asset=lambda context: link_for_place,
)
result_obj = assets_mod.import_asset(bpy.context, fake_asset, location=V((2, 3, 4)))
check("helpers/assets.import_asset places LINK instance at location and tags settings",
      result_obj == link_for_place and tuple(link_for_place.location) == (2, 3, 4)
      and link_for_place.asset_bridge.is_asset_bridge and link_for_place.asset_bridge.idname == "ph_link_helper")

for o in (link_empty, link_for_place):
    bpy.data.objects.remove(o, do_unlink=True)
bpy.data.objects.remove(child_obj, do_unlink=True)
bpy.data.meshes.remove(child_mesh)
bpy.data.collections.remove(linked_coll)

# ---- run_on_completion reports errors through report_message ---------------------------
captured_reports = []
original_report = assets_mod.report_message


def fake_report(severity, message, **kwargs):
    captured_reports.append((severity, message))


def failing_callback(_imported):
    raise RuntimeError("boom-in-swap-cleanup")


try:
    assets_mod.report_message = fake_report
    cb_asset = SimpleNamespace(list_item=SimpleNamespace(ab_idname="ph_cb_test"))
    assets_mod.run_on_completion(cb_asset, object(), failing_callback)
    seen_ids = []
    assets_mod.run_on_completion(cb_asset, "sentinel", lambda value: seen_ids.append(value))
finally:
    assets_mod.report_message = original_report

check("run_on_completion catches callback errors and reports via report_message",
      len(captured_reports) == 1
      and captured_reports[0][0] == "ERROR"
      and "boom-in-swap-cleanup" in captured_reports[0][1]
      and "ph_cb_test" in captured_reports[0][1])
check("run_on_completion passes imported datablock on success", seen_ids == ["sentinel"])

print(f"ALL {checks} CHECKS PASSED")
