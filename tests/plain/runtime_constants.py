"""Runtime cache/prefs live outside the add-on package and survive corrupt prefs.json.

Uses a small fake `bpy` module so tests never touch ~/.config or Blender user resources.

    python tests/plain/runtime_constants.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONSTANTS_PATH = ROOT / "asset_bridge_fork" / "constants.py"
PACKAGE_CACHE = ROOT / "asset_bridge_fork" / "cache"

checks = 0
_counter = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


def load_constants(datafiles_root, use_env=None, forbid_user_resource=False):
    """Exec a fresh copy of constants.py with a fake bpy bound to datafiles_root."""
    global _counter
    _counter += 1
    calls = []
    block_flag = [forbid_user_resource]

    def user_resource(kind, path="", create=False):
        calls.append((kind, path, create))
        assert not block_flag[0], "user_resource must not be called when runtime dir overridden"
        assert kind == "DATAFILES" and path == "asset_bridge_fork", (kind, path)
        target = Path(datafiles_root) / path
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return str(target)

    fake_bpy = types.ModuleType("bpy")
    fake_bpy.utils = types.SimpleNamespace(user_resource=user_resource)
    saved_bpy = sys.modules.get("bpy")
    saved_env = os.environ.pop("ASSET_BRIDGE_RUNTIME_DIR", None)
    if use_env is not None:
        os.environ["ASSET_BRIDGE_RUNTIME_DIR"] = str(use_env)
    sys.modules["bpy"] = fake_bpy
    try:
        spec = importlib.util.spec_from_file_location(f"ab_constants_case{_counter}", CONSTANTS_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._test_allow_user_resource_reset = lambda: block_flag.__setitem__(0, False)
        return mod, calls
    finally:
        os.environ.pop("ASSET_BRIDGE_RUNTIME_DIR", None)
        if saved_env is not None:
            os.environ["ASSET_BRIDGE_RUNTIME_DIR"] = saved_env
        if saved_bpy is not None:
            sys.modules["bpy"] = saved_bpy
        else:
            sys.modules.pop("bpy", None)


saved_outer_env = os.environ.get("ASSET_BRIDGE_RUNTIME_DIR")
try:
    check("package cache dir absent before tests", not PACKAGE_CACHE.exists())

    corrupt_payloads = [
        b"{}",
        b"null",
        b"[]",
        b'"just a string"',
        b'{"lib_path": 123}',
        b'{"lib_path": null}',
        b'{"lib_path": ["list"]}',
        b'{"lib_path": true}',
        b"{not valid json",
        b"\xff\xfe\x00invalid-utf8",
    ]
    for idx, payload in enumerate(corrupt_payloads):
        with tempfile.TemporaryDirectory() as td:
            datafiles = Path(td) / "datafiles"
            cache_dir = datafiles / "asset_bridge_fork" / "cache"
            cache_dir.mkdir(parents=True)
            (cache_dir / "prefs.json").write_bytes(payload)
            mod, _ = load_constants(datafiles)
            check(f"corrupt prefs.json #{idx} handled at module startup without crashing",
                  mod.DIRS.library is None and mod.DIRS.assets is None and mod.DIRS.dummy_assets is None)

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        datafiles = td / "datafiles"
        lib_dir = td / "my_library"
        lib_dir.mkdir()
        cache_dir = datafiles / "asset_bridge_fork" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "prefs.json").write_text(json.dumps({"lib_path": str(lib_dir)}), encoding="utf-8")

        mod, calls = load_constants(datafiles)
        check("public constants preserved",
              mod.__IS_DEV__ is False
              and mod.ASSET_LIB_VERSION == (1, 0, 0)
              and mod.ASSET_LIB_NAME == "Asset Bridge"
              and mod.PREVIEW_DOWNLOAD_TASK_NAME == "preview_download"
              and mod.CHECK_NEW_ASSETS_TASK_NAME == "check_new_assets"
              and mod.AB_COLLECTION_NAME == "Asset Bridge assets")
        check("valid prefs.json restores library path and creates library asset dirs",
              mod.DIRS.library == lib_dir.resolve()
              and mod.DIRS.assets.is_dir()
              and mod.DIRS.dummy_assets.is_dir())
        check("runtime cache/prefs/previews are under user_resource DATAFILES and outside package",
              mod.DIRS.cache.is_relative_to(datafiles / "asset_bridge_fork")
              and mod.FILES.prefs.is_relative_to(datafiles / "asset_bridge_fork")
              and mod.FILES.log.is_relative_to(datafiles / "asset_bridge_fork")
              and mod.FILES.download_log.is_relative_to(datafiles / "asset_bridge_fork")
              and mod.DIRS.previews.is_relative_to(datafiles / "asset_bridge_fork")
              and mod.DIRS.high_res_previews.is_relative_to(datafiles / "asset_bridge_fork")
              and mod.DIRS.addon not in mod.DIRS.cache.parents)
        check("user_resource called with DATAFILES / asset_bridge_fork / create=True",
              any(kind == "DATAFILES" and path == "asset_bridge_fork" and create for kind, path, create in calls))

        # Atomic prefs write leaves valid JSON and zero temp leftovers after repeated updates.
        for _ in range(5):
            mod.DIRS.update(str(lib_dir))
        leftovers = [p for p in cache_dir.iterdir() if p.name.endswith(".tmp")]
        check("prefs.json atomic writes leave valid JSON and no temp files",
              json.loads(mod.FILES.prefs.read_text(encoding="utf-8")) == {"lib_path": str(lib_dir.resolve())}
              and not leftovers)

        # Empty lib_path always initializes all attributes and creates only runtime dirs.
        empty_mod, _ = load_constants(Path(td) / "empty_datafiles")
        empty_mod.DIRS.update("")
        attrs = ("cache", "previews", "high_res_previews", "library", "assets", "dummy_assets")
        check("empty lib_path initializes all DIRS attributes",
              all(hasattr(empty_mod.DIRS, a) for a in attrs)
              and empty_mod.DIRS.library is None and empty_mod.DIRS.assets is None)
        check("empty lib_path creates runtime dirs but not prefs or package cache",
              empty_mod.DIRS.cache.is_dir()
              and empty_mod.DIRS.previews.is_dir()
              and empty_mod.DIRS.high_res_previews.is_dir()
              and not empty_mod.FILES.prefs.exists()
              and not PACKAGE_CACHE.exists())

    # Injectable override via set_runtime_dir and env var skips user_resource entirely.
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        forbidden_datafiles = td / "must_not_touch_datafiles"
        mod, calls = load_constants(forbidden_datafiles, use_env=td / "env_dir", forbid_user_resource=True)
        check("ASSET_BRIDGE_RUNTIME_DIR override bypasses bpy.utils.user_resource completely",
              not calls and mod.DIRS.data_dir == td / "env_dir" and mod.DIRS.cache.is_dir())

        target_override = td / "injected_dir"
        before_env = os.environ.get("ASSET_BRIDGE_RUNTIME_DIR")
        try:
            mod.set_runtime_dir(target_override)
            check("set_runtime_dir override repoints DIRS and FILES coherently",
                  mod.DIRS.cache == target_override / "cache"
                  and mod.FILES.prefs == target_override / "cache" / "prefs.json"
                  and mod.FILES.log.parent == mod.DIRS.cache
                  and mod.DIRS.previews.is_dir())
            mod.DIRS.update(str(td))
            check("prefs written under injected override",
                  json.loads(mod.FILES.prefs.read_text(encoding="utf-8")) == {"lib_path": str(td.resolve())})
        finally:
            mod._test_allow_user_resource_reset()
            mod.set_runtime_dir(None)
            if before_env is None:
                os.environ.pop("ASSET_BRIDGE_RUNTIME_DIR", None)
            else:
                os.environ["ASSET_BRIDGE_RUNTIME_DIR"] = before_env

    check("package cache dir still absent after all tests", not PACKAGE_CACHE.exists())
finally:
    if saved_outer_env is None:
        os.environ.pop("ASSET_BRIDGE_RUNTIME_DIR", None)
    else:
        os.environ["ASSET_BRIDGE_RUNTIME_DIR"] = saved_outer_env

print(f"ALL {checks} CHECKS PASSED")
