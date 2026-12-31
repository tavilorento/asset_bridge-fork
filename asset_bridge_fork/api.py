import os
from pathlib import Path
from time import monotonic
from threading import RLock, Lock, Thread
from collections import OrderedDict

from .constants import DIRS, write_json_atomic
from .helpers.process import format_traceback
from .apis.asset_types import AssetList, AssetListItem
from .operators.op_report_message import report_message
"""
The asset lists data structure works like this:

AllAssetLists -> [AssetList, ...] -> [AssetListItem, ...] -> Asset
"""


_DIR_LIST_CACHE = {}
_DIR_LIST_LOCK = Lock()


def cached_dir_names(directory, ttl=1.0) -> set:
    """Cached set of filenames in a directory with TTL so Panel.draw never scans disk per frame."""
    directory = directory
    if directory is None:
        return set()
    key = str(directory)
    now = monotonic()
    with _DIR_LIST_LOCK:
        entry = _DIR_LIST_CACHE.get(key)
        if entry is not None and entry[0] > now:
            return set(entry[1])
    try:
        path = Path(directory)
        names = set(os.listdir(path)) if path.is_dir() else set()
    except OSError:
        names = set()
    with _DIR_LIST_LOCK:
        _DIR_LIST_CACHE[key] = (monotonic() + ttl, set(names))
    return names


class AllAssetLists():
    """Container of all asset lists, with an RLock guarding shared container access."""

    asset_lists: OrderedDict[str, AssetList]

    def __init__(self):
        self.asset_lists = OrderedDict()
        self._lock = RLock()
        self._active_init_threads: list[Thread] = []

    def is_initialized(self, name: str):
        """Check whether an asset list has been initialized with data yet."""
        with self._lock:
            return isinstance(self.asset_lists.get(name), AssetList)

    @property
    def all_initialized(self):
        """Check whether all asset lists have been initialized"""
        with self._lock:
            return all(isinstance(v, AssetList) for v in self.asset_lists.values())

    @staticmethod
    def _construct_asset_list(list_cls, asset_list_data):
        """Build a list instance with per-item try/skip so one bad item never drops a catalog."""
        if not isinstance(asset_list_data, dict):
            raise ValueError(f"Expected asset list dict, got {type(asset_list_data).__name__}")

        item_cls = getattr(list_cls, "item_class", None)
        if item_cls is not None:
            new_list = object.__new__(list_cls)
            new_list.assets = OrderedDict()
            skipped = 0
            for key, item_data in asset_list_data.items():
                try:
                    item = item_cls(key, item_data)
                    if not getattr(item, "ab_is_valid", True):
                        skipped += 1
                        continue
                    item.ab_asset_list = new_list
                    new_list.assets[item.ab_idname] = item
                except Exception:
                    skipped += 1
            if skipped:
                print(f"Skipped {skipped} invalid asset entries while initializing {list_cls.__name__}")
            return new_list

        new_list = list_cls(asset_list_data)
        for key, item in list(getattr(new_list, "assets", {}).items()):
            try:
                if not item.ab_is_valid:
                    del new_list.assets[key]
                    continue
                item.ab_asset_list = new_list
            except Exception:
                new_list.assets.pop(key, None)
        return new_list

    def initialize_asset_list(self, name, data=None):
        """Initialize one asset list (safe to call from worker threads).

        Never raises out on bad provider data or cache I/O errors: reports and returns None
        (or returns the initialized list when only the optional cache write fails).
        """
        with self._lock:
            entry = self.asset_lists.get(name)
        if entry is None:
            return None

        list_cls = entry if isinstance(entry, type) else entry.__class__
        list_name = getattr(entry, "name", name)

        try:
            asset_list_data = data if data is not None else list_cls.get_data()
            new_list = self._construct_asset_list(list_cls, asset_list_data)
        except Exception as e:
            try:
                report_message(
                    severity="ERROR",
                    message=f"Could not initialize asset list '{list_name}' due to error:\n{format_traceback(e)}",
                    main_thread=True,
                )
            except Exception:
                pass
            print(f"Failed to initialize asset list {list_name}: {e}")
            return None

        # Publish atomically as a fully-built instance; existing instances are never mutated in place.
        with self._lock:
            self.asset_lists[new_list.name] = new_list

        # Write the cached catalog atomically; cache failure must not fail initialization.
        if data is None:
            try:
                list_file = DIRS.cache / (new_list.name + ".json")
                write_json_atomic(list_file, asset_list_data)
            except (OSError, ValueError, TypeError) as e:
                print(f"Could not write asset list cache for {new_list.name}: {e}")

        return new_list

    def initialize_all(self, blocking: bool = True) -> list[Thread]:
        """Initialize all current asset lists on daemon threads, without duplicate fleets.

        If an initialization fleet is already running, returns its threads instead of
        spawning a second concurrent fleet.
        """
        threads = []
        with self._lock:
            self._active_init_threads = [t for t in self._active_init_threads if t.is_alive()]
            if self._active_init_threads:
                threads = list(self._active_init_threads)
            else:
                names = list(self.asset_lists.keys())
                threads = [
                    Thread(
                        target=self.initialize_asset_list,
                        args=[name],
                        name=str(name),
                        daemon=True,
                    )
                    for name in names
                ]
                self._active_init_threads = list(threads)
                for thread in threads:
                    thread.start()

        if blocking:
            for thread in threads:
                thread.join()
        return threads

    def preview_file_stems(self) -> set:
        """Cached preview stems (TTL cached listing, no per-redraw disk scans)."""
        return {os.path.splitext(name)[0] for name in cached_dir_names(DIRS.previews)}

    def new_assets_available(self):
        """Return the number of assets that still need previews downloaded."""
        preview_names = self.preview_file_stems()
        asset_names = set(self.all_assets.keys())
        difference = asset_names - preview_names
        return len(difference)

    def __len__(self) -> int:
        with self._lock:
            return len(self.asset_lists)

    def __getitem__(self, key) -> AssetList:
        with self._lock:
            return self.asset_lists[key]

    def get(self, key, default=None):
        with self._lock:
            return self.asset_lists.get(key, default)

    def __setitem__(self, key, value):
        with self._lock:
            self.asset_lists[key] = value

    def keys(self):
        with self._lock:
            return list(self.asset_lists.keys())

    def values(self):
        with self._lock:
            return list(self.asset_lists.values())

    def items(self):
        with self._lock:
            return list(self.asset_lists.items())

    @property
    def all_assets(self) -> OrderedDict[str, AssetListItem]:
        with self._lock:
            lists = [v for v in self.asset_lists.values() if isinstance(v, AssetList)]
        # Published AssetList instances are immutable once swapped into asset_lists.
        all_assets = OrderedDict()
        for asset_list in lists:
            all_assets.update(asset_list.assets)
        return all_assets


asset_lists: AllAssetLists = AllAssetLists()


def get_asset_lists() -> AllAssetLists:
    return asset_lists
