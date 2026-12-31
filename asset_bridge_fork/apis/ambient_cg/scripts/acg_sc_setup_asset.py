import argparse
import json
import os
import sys
from pathlib import Path

import bpy

asset_utils = Path(__file__).parents[2]
sys.path.append(str(asset_utils))

parser = argparse.ArgumentParser()
parser.add_argument("--name")
parser.add_argument("--output_file")
parser.add_argument("--obj_files", default="")
args = sys.argv[sys.argv.index("--") + 1 :]
args = parser.parse_args(args)

objs = [obj for obj in bpy.data.objects]
for obj in objs:
    bpy.data.objects.remove(obj, do_unlink=True)

name = args.name
collection = bpy.data.collections.new(name)
bpy.context.scene.collection.children.link(collection)

folder = Path(args.output_file).parent


def is_safe_obj_name(filename):
    return (
        isinstance(filename, str)
        and filename
        and filename == Path(filename).name
        and "/" not in filename
        and "\\" not in filename
        and ".." not in filename
        and not filename.startswith(".")
        and filename.lower().endswith(".obj")
    )


if args.obj_files:
    expected_names = json.loads(args.obj_files)
    obj_paths = []
    seen = set()
    for fname in expected_names:
        if not is_safe_obj_name(fname) or fname.lower() in seen:
            continue
        seen.add(fname.lower())
        candidate = folder / fname
        if candidate.is_file():
            obj_paths.append(candidate)
    obj_paths.sort(key=lambda p: p.name.lower())
else:
    # Fallback when invoked manually without an explicit list: top-level non-hidden .obj only.
    obj_paths = sorted(
        (p for p in folder.iterdir() if p.is_file() and is_safe_obj_name(p.name)),
        key=lambda p: p.name.lower(),
    )

if not obj_paths:
    raise RuntimeError(f"No expected .obj model files found to import in {folder}")

before_ptrs = {o.as_pointer() for o in bpy.data.objects}
for path in obj_paths:
    bpy.ops.wm.obj_import(filepath=str(path))

new_objects = [o for o in bpy.data.objects if o.as_pointer() not in before_ptrs]
for obj in new_objects:
    obj.select_set(True)
    if obj.name not in collection.objects:
        collection.objects.link(obj)

for image in bpy.data.images:
    name_parts = image.name.split("_")
    if "Color" not in name_parts[-1]:
        image.colorspace_settings.is_data = True

# Smooth imported mesh polygons via data API (no active-object/mode context requirement).
for obj in new_objects:
    if obj.type == "MESH" and obj.data is not None:
        for poly in obj.data.polygons:
            poly.use_smooth = True

bpy.ops.wm.save_mainfile(filepath=args.output_file)

# Remove blend1 file
blend1_file = Path(bpy.data.filepath + "1")
if blend1_file.exists():
    os.remove(blend1_file)

bpy.ops.wm.quit_blender()
