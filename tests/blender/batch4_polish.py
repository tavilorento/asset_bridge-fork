"""Batch 4 cleanup checks: zero use_nodes warnings, named sockets, explicit progress props,
instance defaults, dead files/entries gone, scripts __no_reg__ and main() import guard.
"""
import importlib
import importlib.util
import os
import sys
import warnings
from pathlib import Path
from types import MethodType, SimpleNamespace

import bpy

MODULE = os.environ["ADDON_MODULE"]
ADDON_ROOT = Path(os.environ["ADDON_ROOT"])
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


if MODULE not in bpy.context.preferences.addons:
    bpy.context.preferences.addons.new().module = MODULE

constants = __import__(MODULE + ".constants", fromlist=["x"])
NODES = constants.NODES
asset_utils = __import__(MODULE + ".apis.asset_utils", fromlist=["x"])
settings_mod = __import__(MODULE + ".settings", fromlist=["x"])
previews_mod = __import__(MODULE + ".previews", fromlist=["x"])
prefs_mod = __import__(MODULE + ".preferences", fromlist=["x"])
ph_item_mod = __import__(MODULE + ".apis.polyhaven.ph_asset_list_item", fromlist=["x"])


def make_png(path):
    im = bpy.data.images.new("B4Gen", 4, 4, alpha=True)
    im.filepath_raw = str(path)
    im.file_format = "PNG"
    im.save()
    bpy.data.images.remove(im)


import tempfile

imgs_before_tests = {im.name for im in bpy.data.images}
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    maps = {
        "diffuse": td / "diff.png",
        "ao": td / "ao.png",
        "roughness": td / "rough.png",
        "normal": td / "nor.png",
        "displacement": td / "disp.png",
    }
    for p in maps.values():
        make_png(p)

    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        mat = asset_utils.import_material(dict(maps), "B4FullMat", link_method="APPEND")
        exr = td / "hdri.exr"
        im = bpy.data.images.new("HGen", 4, 4, float_buffer=True)
        im.filepath_raw = str(exr)
        im.file_format = "OPEN_EXR"
        im.save()
        bpy.data.images.remove(im)
        world = asset_utils.import_hdri(exr, "B4HDRI", link_method="APPEND")
        use_nodes_warns = [w for w in rec if "use_nodes" in str(w.message)]
    check("import_material and import_hdri emit ZERO use_nodes DeprecationWarnings", not use_nodes_warns)

    # Named/type-resolved AO Mix sockets (A RGBA, B RGBA, Result RGBA) and VectorMath Scale input.
    nodes = mat.node_tree.nodes
    ao_mix = nodes[NODES.ao_mix]
    ao_a = next(s for s in ao_mix.inputs if s.name == "A" and s.type == "RGBA")
    ao_b = next(s for s in ao_mix.inputs if s.name == "B" and s.type == "RGBA")
    ao_res = next(s for s in ao_mix.outputs if s.name == "Result" and s.type == "RGBA")
    bsdf = nodes[NODES.principled_bsdf]
    bsdf_color_from = bsdf.inputs["Base Color"].links[0].from_node
    scale_node = nodes[NODES.mapping_scale]
    scale_input = next(s for s in scale_node.inputs if s.name == "Scale" and s.type == "VALUE")
    check("AO Mix RGBA A/B sockets wired and Result RGBA linked to Principled Base Color",
          ao_a.links and ao_a.links[0].from_node.name == NODES.hsv
          and ao_b.links and ao_b.links[0].from_node.type == "TEX_IMAGE"
          and bsdf_color_from == ao_mix and ao_res.is_linked)
    check("VectorMath Scale float input linked from value node by name/type",
          scale_input.is_linked and scale_input.links[0].from_node.name == NODES.scale)
    rough_node = nodes[NODES.roughness]
    check("roughness group Image socket linked by name", rough_node.inputs.get("Image") is not None and rough_node.inputs.get("Image").is_linked)

    # Cleanup shader test datablocks/images created by this test.
    bpy.data.worlds.remove(world)
    for m in (mat,):
        bpy.data.materials.remove(m)

# Explicit progress RNA properties (no __annotations__ mutation via add_progress).
check("add_progress helper removed and progress RNA properties declared on AssetTask",
      not hasattr(settings_mod, "add_progress")
      and all(p in settings_mod.AssetTask.bl_rna.properties for p in ("progress_prop", "ui_progress_prop", "progress_prop_active")))
ab = bpy.context.window_manager.asset_bridge
t = ab.new_task("b4_prop_check")
t.progress_prop = 37.0
ui_before = t.ui_progress_prop
t.ui_progress_prop = 99.0  # setter is a no-op (read-only mirror)
check("ui_progress_prop getter mirrors progress_prop and setter is read-only",
      ui_before == 37.0 and t.progress_prop == 37.0 and t.ui_progress_prop == 37.0)
t.progress_prop = 12.0
t.progress_prop_active = True
progress_obj = t.new_progress(10)  # recreates progress; end via task.finish(remove=False) below
t.finish(remove=False)
from importlib import import_module
mt_mod = import_module(MODULE + ".helpers.main_thread")
mt_mod.main_thread_timer()
check("finish() resets progress_prop_active to False on task", t.progress_prop_active is False and t.finished is True)
t.finish(remove=True)

# Instance-only defaults for ab_tags / ab_metadata.
i1 = object.__new__(ph_item_mod.PH_AssetListItem)
i2 = object.__new__(ph_item_mod.PH_AssetListItem)
i1.ab_tags.append("only-one")
i1.ab_metadata.append("m")
check("ab_tags and ab_metadata are instance-only lists (not shared mutable class defaults)",
      i2.ab_tags == [] and i2.ab_metadata == [] and i1.ab_tags == ["only-one"] and i1.ab_tags is not i2.ab_tags)
base_types = __import__(MODULE + ".apis.asset_types", fromlist=["x"])
check("get_high_res_urls default returns empty list [] not None",
      base_types.AssetListItem.get_high_res_urls(i1) == [])
check("no dead ab_catalog_path / progress_file / lib_progress / ICONS attributes remain",
      not hasattr(i1, "ab_catalog_path") and not hasattr(i1, "progress_file")
      and not hasattr(constants.FILES, "lib_progress") and not hasattr(previews_mod, "ICONS"))

# Deleted files & dummy operator absent from package/namespace.
check("unused timer.py and op_dummy.py deleted and dummy operator not registered",
      not (ADDON_ROOT / "helpers" / "timer.py").exists()
      and not (ADDON_ROOT / "operators" / "op_dummy.py").exists()
      and "dummy" not in dir(bpy.ops.asset_bridge))

# UI labels & dev-only menu items.
check("menu label is 'Download Options' and preferences labels aligned",
      prefs_mod.AB_MT_download_previews_menu.bl_label == "Download Options"
      and prefs_mod.ABAddonPreferences.bl_rna.properties["lib_path"].name == "Library Folder"
      and prefs_mod.ABAddonPreferences.bl_rna.properties["show_updates"].name == "Updates"
      and prefs_mod.ABAddonPreferences.bl_rna.properties["show_updates"].description == "Show update settings")


class RecordingLayout:
    def __init__(self):
        self.scale_y = 1.0
        self.texts = []

    def operator(self, idname, icon=None, text=None, **kwargs):
        self.texts.append(text or idname)
        return SimpleNamespace(bl_description="", reload=False, test_number=0)


orig_dev = prefs_mod.__IS_DEV__
try:
    prefs_mod.__IS_DEV__ = False
    lay_prod = RecordingLayout()
    MethodType(prefs_mod.AB_MT_download_previews_menu.draw, SimpleNamespace(layout=lay_prod))(None)
    prefs_mod.__IS_DEV__ = True
    lay_dev = RecordingLayout()
    MethodType(prefs_mod.AB_MT_download_previews_menu.draw, SimpleNamespace(layout=lay_dev))(None)
finally:
    prefs_mod.__IS_DEV__ = orig_dev
check("Debug menu items hidden when __IS_DEV__ False and shown when True",
      "Debug download" not in lay_prod.texts and "Debug set-up library" not in lay_prod.texts
      and "Reload all assets" in lay_prod.texts
      and "Debug download" in lay_dev.texts and "Debug set-up library" in lay_dev.texts)

# scripts package __no_reg__ respected by auto_load, and importing script has zero side effects.
scripts_pkg = importlib.import_module(MODULE + ".scripts")
check("scripts package has __no_reg__ = True", getattr(scripts_pkg, "__no_reg__", False) is True)
pkg_auto = getattr(sys.modules[MODULE], "auto_load", None)
loaded_module_names = [m.__name__ for m in pkg_auto.modules] if pkg_auto and pkg_auto.modules else []
check("auto_load never imports scripts package or sc_create_dummy_assets module",
      f"{MODULE}.scripts" not in loaded_module_names
      and f"{MODULE}.scripts.sc_create_dummy_assets" not in loaded_module_names)

script_path = Path(__import__(MODULE, fromlist=["x"]).__file__).parent / "scripts" / "sc_create_dummy_assets.py"
objects_before = len(bpy.data.objects)
worlds_before = len(bpy.data.worlds)
spec = importlib.util.spec_from_file_location("b4_script_import_probe", script_path)
script_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script_mod)
check("importing sc_create_dummy_assets.py does NOT run main(), parse args or create data",
      callable(script_mod.main) and len(bpy.data.objects) == objects_before and len(bpy.data.worlds) == worlds_before)

# Clean up images created by this test (zero-user ones only, never Render Result).
for im in list(bpy.data.images):
    if im.name not in imgs_before_tests and im.users == 0:
        try:
            bpy.data.images.remove(im)
        except RuntimeError:
            pass

print(f"ALL {checks} CHECKS PASSED")
