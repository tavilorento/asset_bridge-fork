"""Standalone child-process script that builds dummy assets for the Blender asset browser.

Marked non-registerable via scripts/__no_reg__ and guarded by `if __name__ == "__main__"`
so importing this module never executes argparse, enables add-ons or creates data.
"""
import argparse
import importlib
import json
import sys
from pathlib import Path
from time import perf_counter
from typing import Dict

import bpy

MAX_CATALOG_DEPTH = 3  # Maximum number of child catalogs under the main type catalogs


def parse_args(argv=None):
    if argv is None:
        argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser()
    parser.add_argument("--asset_list_name")
    return parser.parse_args(argv)


def _resolve_lib_path(constants_mod) -> str:
    FILES, DIRS = constants_mod.FILES, constants_mod.DIRS
    lib_path = ""
    if FILES.prefs.is_file():
        try:
            with open(FILES.prefs, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            raise SystemExit(f"Cannot read Asset Bridge prefs.json cleanly: {e}")
        if isinstance(data, dict) and isinstance(data.get("lib_path"), str):
            lib_path = data["lib_path"]
    if not lib_path and getattr(DIRS, "library", None) is not None:
        lib_path = str(DIRS.library)
    if not lib_path or not Path(lib_path).is_dir():
        raise SystemExit(f"Asset Bridge library folder is missing or not configured: {lib_path!r}")
    return lib_path


def main(argv=None):
    args = parse_args(argv)

    # Package-relative bootstrapping using the containing package folder's name.
    package_dir = Path(__file__).resolve().parents[1]
    pkg_name = package_dir.name
    parent_dir = str(package_dir.parent)
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)

    # Import constants and validate library prefs BEFORE enabling the add-on so a missing
    # library path exits cleanly without enabling the add-on or creating updater state.
    constants_mod = importlib.import_module(f"{pkg_name}.constants")
    lib_path = _resolve_lib_path(constants_mod)

    import addon_utils
    if not addon_utils.check(pkg_name)[1]:
        addon_utils.enable(pkg_name, default_set=False)

    api_mod = importlib.import_module(f"{pkg_name}.api")
    asset_utils = importlib.import_module(f"{pkg_name}.apis.asset_utils")
    catalog_mod = importlib.import_module(f"{pkg_name}.helpers.catalog")
    settings_mod = importlib.import_module(f"{pkg_name}.settings")

    get_asset_lists = api_mod.get_asset_lists
    HDRI, MATERIAL, MODEL = asset_utils.HDRI, asset_utils.MATERIAL, asset_utils.MODEL
    DIRS = constants_mod.DIRS
    AssetCatalogFile = catalog_mod.AssetCatalogFile
    sanitize_segment = catalog_mod.sanitize_segment
    write_text_atomic = catalog_mod.write_text_atomic
    get_asset_settings = settings_mod.get_asset_settings

    DIRS.update(lib_path)

    lists_obj = get_asset_lists()
    if not args.asset_list_name or not lists_obj.is_initialized(args.asset_list_name):
        raise SystemExit(f"Asset list {args.asset_list_name!r} is not initialized (no cached catalog data).")
    asset_list = lists_obj[args.asset_list_name]
    if not hasattr(asset_list, "values"):
        raise SystemExit(f"Asset list {args.asset_list_name!r} has invalid data.")

    progress_file = DIRS.dummy_assets / f"{asset_list.name}_progress.txt"

    def update_progress_file(value):
        write_text_atomic(progress_file, str(value))

    update_progress_file(0)

    # Setup catalog file
    catalog = AssetCatalogFile(DIRS.dummy_assets, f"{asset_list.name}.cats.txt", load_from_file=False)

    paths: set[str] = set()

    # Popularity of each asset category per type
    all_categories: Dict[str, Dict[str, int]] = {}
    for asset_item in asset_list.values():
        for category in asset_item.ab_categories:
            categories = all_categories.get(asset_item.ab_type, {})
            categories[category] = categories.get(category, 0) + 1
            all_categories[asset_item.ab_type] = categories

    ui_names = {HDRI: "HDRIs", MATERIAL: "Materials", MODEL: "Models"}

    # Choose up to MAX_CATALOG_DEPTH popular categories per asset.
    for asset_item in asset_list.values():
        categories = all_categories[asset_item.ab_type]
        cats = sorted(asset_item.ab_categories, key=lambda k: categories[k], reverse=True)[:MAX_CATALOG_DEPTH]

        for i in range(len(cats) - 1):
            if categories[cats[i]] <= 1:
                cats = cats[: i + 1]
                break

        safe_cats = [sanitize_segment(c) for c in cats]
        path = f"{ui_names[asset_item.ab_type]}/{'/'.join(safe_cats)}" if safe_cats else ui_names[asset_item.ab_type]
        asset_item._catalog_path = path
        paths.add(path)

    # Intermediate catalog paths
    intermediate_paths = set()
    for path in paths:
        parts = path.split("/")
        catalog.ensure_catalog_exists(parts[-1], path)
        for i in range(len(parts) - 1):
            intermediate_paths.add("/".join(parts[: i + 1]))

    for path in intermediate_paths:
        catalog.ensure_catalog_exists(path.split("/")[-1], path)

    catalog.write()

    Material, Object, World = bpy.types.Material, bpy.types.Object, bpy.types.World
    types_to_data = {World: bpy.data.worlds, Object: bpy.data.objects, Material: bpy.data.materials}

    progress = 0
    progress_update_interval = 0.01
    last_update = perf_counter()
    start = last_update

    for asset_item in asset_list.values():
        params = {}
        if asset_item.ab_bl_type == Object:
            params["object_data"] = None
        asset = types_to_data[asset_item.ab_bl_type].new(asset_item.ab_label, **params)

        data = get_asset_settings(asset)
        data.is_dummy = True
        data.idname = asset_item.ab_idname

        asset.asset_mark()
        asset.asset_data.author = asset_item.ab_authors[0]
        asset.asset_data.description = asset_item.ab_idname
        for tag in asset_item.ab_tags:
            asset.asset_data.tags.new(sanitize_segment(tag, default="tag")[:63])

        tags = set(asset_item.ab_tags)
        if asset_item.ab_type not in tags:
            asset.asset_data.tags.new(asset_item.ab_type)
        asset.asset_data.tags.new(data.idname)
        asset.asset_data.tags.new(asset_list.label)

        # Load previews only when the PNG exists.
        preview_file = DIRS.previews / f"{asset_item.ab_idname}.png"
        if preview_file.is_file():
            with bpy.context.temp_override(id=asset):
                bpy.ops.ed.lib_id_load_custom_preview(filepath=str(preview_file))

        asset.asset_data.catalog_id = catalog[asset_item._catalog_path].uuid

        progress += 1
        if perf_counter() - last_update > progress_update_interval:
            update_progress_file(progress)
            last_update = perf_counter()

    print(f"created assets in {perf_counter() - start:.3f}s")
    update_progress_file(progress)

    blend_file = DIRS.dummy_assets / (asset_list.name + ".blend")
    bpy.ops.wm.save_mainfile(filepath=str(blend_file), check_existing=False)

    # Remove blend1 backup file
    blend1_file = DIRS.dummy_assets / (asset_list.name + ".blend1")
    if blend1_file.exists():
        blend1_file.unlink()

    return 0


if __name__ == "__main__":
    main()
