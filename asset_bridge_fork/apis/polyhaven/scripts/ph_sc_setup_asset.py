import os
import sys
import argparse
from pathlib import Path

import bpy

parser = argparse.ArgumentParser()
parser.add_argument("--name")
parser.add_argument("--import_name")
args = sys.argv[sys.argv.index("--") + 1:]
args = parser.parse_args(args)

if (
    not args.name
    or args.name != Path(args.name).name
    or "/" in args.name
    or "\\" in args.name
    or ".." in args.name
    or "\x00" in args.name
):
    raise ValueError(f"Unsafe model output name: {args.name!r}")
if not args.import_name:
    raise ValueError("--import_name is required")

import_name = args.import_name
collection = bpy.data.collections.new(import_name)

for obj in bpy.context.scene.objects:
    collection.objects.link(obj)

bpy.context.scene.collection.children.link(collection)
bpy.ops.wm.save_mainfile(filepath=str(Path(bpy.data.filepath).parent / f"{args.name}.blend"))

# Remove blend1 file
blend1_file = Path(bpy.data.filepath + "1")
if blend1_file.exists():
    os.remove(blend1_file)

bpy.ops.wm.quit_blender()