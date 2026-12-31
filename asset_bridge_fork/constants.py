import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path

import bpy

# Settings for the auto updater (addon_updater_ops).
ADDON_ID = "asset_bridge_fork"
GITHUB_USER = "tavilorento"
GITHUB_REPO = "asset_bridge-fork"
GITHUB_BRANCH = "main"

# This should be changed during the build process in build.py
__IS_DEV__ = False
ASSET_LIB_VERSION = (1, 0, 0)
ASSET_LIB_NAME = "Asset Bridge"
PREVIEW_DOWNLOAD_TASK_NAME = "preview_download"
CHECK_NEW_ASSETS_TASK_NAME = "check_new_assets"
AB_COLLECTION_NAME = "Asset Bridge assets"

# Runtime data (caches, previews, prefs.json and logs) lives outside the installed add-on
# package, so add-on updates never wipe it and read-only installs work. Tests can inject a
# directory via ASSET_BRIDGE_RUNTIME_DIR or set_runtime_dir() to avoid touching user config.
RUNTIME_DIR_ENV = "ASSET_BRIDGE_RUNTIME_DIR"
_ADDON_DIR = Path(__file__).resolve().parent
_RUNTIME_DIR_OVERRIDE = None


def _default_data_dir() -> Path:
    if _RUNTIME_DIR_OVERRIDE is not None:
        return Path(_RUNTIME_DIR_OVERRIDE)
    env_dir = os.environ.get(RUNTIME_DIR_ENV)
    if env_dir:
        return Path(env_dir)
    return Path(bpy.utils.user_resource("DATAFILES", path=ADDON_ID, create=True))


def write_json_atomic(path, data):
    """Write JSON to path atomically (unique temp file in same directory + os.replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        delete=False,
    )
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            json.dump(data, tmp, indent=2)
        os.replace(tmp_path, path)
    finally:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
    return path


def read_cached_lib_path(path) -> str:
    """Read the cached library path from prefs.json; return "" on missing/corrupt data."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return ""
        lib_path = data.get("lib_path", "")
        if not isinstance(lib_path, str):
            return ""
        return lib_path
    except (OSError, ValueError, KeyError, TypeError):
        return ""


# Custom web response errors
class ServerError503(Exception):
    """Returned when a server is temporarily down, potentially for maintenance or because of capacity issues."""

    def __init__(self, url, message=""):
        if not message:
            message = f"The server couldn't fulfill the request for {url}"
        super().__init__(message)


class AssetVersions:
    """The import version of an asset, used for versioning.
    The order is (Breaking, Important, Minor)."""

    material = (1, 0, 0)
    model = (1, 0, 0)
    hdri = (1, 0, 0)


ASSET_VERSIONS = AssetVersions()


# The names of useful node groups.
# I'm now realising that these should probably be enums, but I don't care enough to change it.
class NodeGroups:
    anti_tiling = "AB-anti_tiling"
    roughness_map = "AB-roughness_map"
    hdri_coords = "AB-hdri_coords"
    hdri_color = "AB-hdri_color"
    normal_map = "AB-normal_map"


class NodeNames:
    anti_tiling = "AB-anti_tiling"
    principled_bsdf = "AB-principled_bsdf"
    mapping = "AB-mapping"
    mapping_scale = "AB-mapping_scale"
    ao_mix = "AB-ao_mix"
    hsv = "AB-hsv"
    roughness = "AB-roughness"
    normal_map = "AB-normal_map"
    displacement = "AB-displacement"
    displacement_strength = "AB-displacement_strength"
    scale = "AB-scale"
    opacity = "AB-opacity"
    temp_output = "AB-temp_output"


NODE_GROUPS = NodeGroups()
NODES = NodeNames()


class Dirs:
    """Package paths (read-only) and runtime/library paths (created only where appropriate)."""

    def __init__(self, data_dir=None):
        self.addon = _ADDON_DIR
        self.scripts = self.addon / "scripts"
        self.resources = self.addon / "resources"
        self.icons = self.resources / "icons"
        self.library = None
        self.assets = None
        self.dummy_assets = None
        self._set_data_dir(Path(data_dir) if data_dir is not None else _default_data_dir())

    def _set_data_dir(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.cache = self.data_dir / "cache"
        self.previews = self.cache / "previews"
        self.high_res_previews = self.cache / "high_res_previews"

    def set_data_dir(self, data_dir):
        """Repoint runtime cache/preview directories without touching package dirs."""
        self._set_data_dir(Path(data_dir))
        FILES.set_cache_dir(self.cache)
        self.update(lib_path=self.library, save_prefs=False)
        return self.data_dir

    def update(self, lib_path=None, *, save_prefs=True):
        """Update library-dependent paths and create runtime directories.

        All DIRS path attributes are always set (library ones are None when lib_path is
        empty). Only runtime dirs (and assets/dummy_assets inside a chosen library) are
        created — never directories inside the installed add-on package.
        """
        has_lib = lib_path is not None and str(lib_path) not in {"", "."}
        self.library = Path(lib_path).expanduser().resolve() if has_lib else None
        self.assets = self.library / "assets" if self.library is not None else None
        self.dummy_assets = self.library / "dummy_assets" if self.library is not None else None

        FILES.update(self.library)

        runtime_dirs = [self.data_dir, self.cache, self.previews, self.high_res_previews]
        for path in runtime_dirs:
            path.mkdir(parents=True, exist_ok=True)

        if self.library is not None:
            self.assets.mkdir(parents=True, exist_ok=True)
            self.dummy_assets.mkdir(parents=True, exist_ok=True)
            if save_prefs:
                write_json_atomic(FILES.prefs, {"lib_path": str(self.library)})
        return self


class Files:
    # Package resource paths are static and also available on the class for compatibility.
    script_create_dummy_assets = _ADDON_DIR / "scripts" / "sc_create_dummy_assets.py"
    resources_blend = _ADDON_DIR / "resources" / "resources.blend"

    def __init__(self, cache_dir=None):
        self.script_create_dummy_assets = _ADDON_DIR / "scripts" / "sc_create_dummy_assets.py"
        self.resources_blend = _ADDON_DIR / "resources" / "resources.blend"
        self.set_cache_dir(cache_dir if cache_dir is not None else _default_data_dir() / "cache")
        self.lib_info = None
        self.lib_progress = None
        self.asset_catalog = None

    def set_cache_dir(self, cache_dir):
        cache_dir = Path(cache_dir)
        self.prefs = cache_dir / "prefs.json"
        self.log = cache_dir / "log.txt"
        self.download_log = cache_dir / "download_log.txt"

    def update(self, lib_path=None):
        lib = Path(lib_path) if lib_path is not None and str(lib_path) not in {"", "."} else DIRS.library
        if lib is None:
            self.lib_info = None
            self.lib_progress = None
            self.asset_catalog = None
        else:
            self.lib_info = lib / "lib_info.json"
            dummy_dir = lib / "dummy_assets"
            self.lib_progress = dummy_dir / "progress.json"
            self.asset_catalog = dummy_dir / "blender_assets.cats.txt"
        return self


def set_runtime_dir(path=None):
    """Inject (or reset with None) the runtime data directory for tests/embedders.

    Also sets ASSET_BRIDGE_RUNTIME_DIR in os.environ so child Blender processes use the
    same runtime cache. Never touches ~/.config when path is supplied.
    """
    global _RUNTIME_DIR_OVERRIDE
    _RUNTIME_DIR_OVERRIDE = Path(path) if path is not None else None
    if path is None:
        os.environ.pop(RUNTIME_DIR_ENV, None)
    else:
        os.environ[RUNTIME_DIR_ENV] = str(path)
    return DIRS.set_data_dir(_default_data_dir())


DIRS = Dirs()
FILES = Files(cache_dir=DIRS.cache)

# Initial load from cached runtime prefs (we don't have addon preferences at import time).
DIRS.update(lib_path=read_cached_lib_path(FILES.prefs), save_prefs=False)
