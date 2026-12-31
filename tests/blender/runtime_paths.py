"""Runtime cache/prefs live in DATAFILES outside the package and accept overrides."""
import json
import os
import tempfile
from pathlib import Path

import bpy

MODULE = os.environ["ADDON_MODULE"]
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


if MODULE not in bpy.context.preferences.addons:
    bpy.context.preferences.addons.new().module = MODULE

constants = __import__(MODULE + ".constants", fromlist=["x"])
api_mod = __import__(MODULE + ".api", fromlist=["x"])
prefs_mod = __import__(MODULE + ".preferences", fromlist=["x"])
ph_list_mod = __import__(MODULE + ".apis.polyhaven.ph_asset_list", fromlist=["x"])

DIRS, FILES = constants.DIRS, constants.FILES

check("runtime cache is outside installed add-on package",
      DIRS.addon not in DIRS.cache.parents and DIRS.addon not in DIRS.data_dir.parents)
check("prefs/log/download_log/catalog JSON cache all under runtime cache dir",
      FILES.prefs.parent == DIRS.cache
      and FILES.log.parent == DIRS.cache
      and FILES.download_log.parent == DIRS.cache
      and ph_list_mod.PH_AssetList.data_cache_file.parent == DIRS.cache)
check("runtime cache and preview directories exist on startup",
      DIRS.cache.is_dir() and DIRS.previews.is_dir() and DIRS.high_res_previews.is_dir())

env_override = os.environ.get("ASSET_BRIDGE_RUNTIME_DIR")
bl_user_data = os.environ.get("BLENDER_USER_DATAFILES")
if env_override:
    check("default runtime data_dir honors ASSET_BRIDGE_RUNTIME_DIR override",
          DIRS.data_dir == Path(env_override))
elif bl_user_data:
    check("default runtime data_dir resolves under isolated BLENDER_USER_DATAFILES",
          DIRS.data_dir.is_relative_to(Path(bl_user_data)))
else:
    expected = Path(bpy.utils.user_resource("DATAFILES", path="asset_bridge_fork", create=True))
    check("default runtime data_dir matches user_resource DATAFILES", DIRS.data_dir == expected)

orig_storage = None
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    override_root = td / "injected_runtime"
    lib_dir = td / "library"
    lib_dir.mkdir()
    previous_storage = None

    try:
        constants.set_runtime_dir(override_root)
        check("set_runtime_dir override moves cache/prefs/log outside package and DATAFILES",
              DIRS.cache == override_root / "cache"
              and FILES.prefs == override_root / "cache" / "prefs.json"
              and FILES.log.parent == DIRS.cache
              and FILES.prefs.parent.is_dir())

        prefs = bpy.context.preferences.addons[MODULE].preferences
        previous_storage = prefs.lib_path_storage
        prefs.lib_path = str(lib_dir)
        check("real lib_path setter updates resolved storage and DIRS library paths",
              Path(prefs.lib_path) == lib_dir.resolve()
              and DIRS.library == lib_dir.resolve()
              and DIRS.assets == lib_dir.resolve() / "assets"
              and DIRS.dummy_assets == lib_dir.resolve() / "dummy_assets")
        check("lib_path setter writes atomic prefs.json under override runtime cache (not package)",
              FILES.prefs.is_file()
              and json.loads(FILES.prefs.read_text(encoding="utf-8")) == {"lib_path": str(lib_dir.resolve())}
              and not [p for p in FILES.prefs.parent.iterdir() if p.name.endswith(".tmp")]
              and not (DIRS.addon / "cache").exists())
        check("lib_info.json written for selected library", (lib_dir / "lib_info.json").is_file())
        check("restore_library_path succeeds with configured path", prefs_mod.restore_library_path(prefs) is True)

        cache_file = ph_list_mod.PH_AssetList.data_cache_file
        check("asset list catalog JSON cache file points inside runtime cache", cache_file.parent == DIRS.cache)
        constants.write_json_atomic(cache_file, {"cached": True})
        check("catalog JSON cache round-trips in runtime cache",
              json.loads(cache_file.read_text(encoding="utf-8")) == {"cached": True})

        api_mod.get_asset_lists().new_assets_available()
        check("new_assets_available works against runtime previews dir", True)

        # Empty lib_path initialization on global DIRS and restore.
        DIRS.update("")
        check("global DIRS.update('') keeps attributes initialized and runtime dirs intact",
              DIRS.library is None and DIRS.assets is None and DIRS.dummy_assets is None
              and DIRS.cache.is_dir() and DIRS.previews.is_dir())
    finally:
        if previous_storage is not None:
            try:
                bpy.context.preferences.addons[MODULE].preferences.lib_path_storage = previous_storage
            except Exception:
                pass
        constants.set_runtime_dir(None)
        # Clean any asset library entry pointing at our temp library.
        try:
            libs = bpy.context.preferences.filepaths.asset_libraries
            for lib in list(libs):
                if lib.path and str(td) in str(Path(bpy.path.abspath(lib.path)).resolve()):
                    libs.remove(lib)
        except Exception:
            pass

check("runtime cache restored outside package after override reset",
      DIRS.addon not in DIRS.cache.parents and DIRS.previews.is_dir())

print(f"ALL {checks} CHECKS PASSED")
