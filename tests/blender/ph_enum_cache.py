"""PH_AssetListItem enum single-flight daemon prefetch, non-mutation and caching, is_downloaded TTL cache."""
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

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
ph_item_mod = __import__(MODULE + ".apis.polyhaven.ph_asset_list_item", fromlist=["x"])
asset_types = __import__(MODULE + ".apis.asset_types", fromlist=["x"])

PH_AssetListItem = ph_item_mod.PH_AssetListItem

DATA = {
    "name": "Rusty Rock",
    "type": 1,  # MATERIAL
    "authors": {"someone": ""},
    "categories": ["rock"],
    "tags": ["rock"],
    "download_count": 10,
    "date_published": 1_600_000_000,
}


def make_item(name="rusty_rock"):
    return PH_AssetListItem(name, dict(DATA))


# ---- 1. Single-flight daemon prefetch & non-mutating cached enum items -------------------
init_calls = []
init_lock = threading.Lock()
daemon_args = []
real_thread = threading.Thread


class SlowFakePHAsset:
    def __init__(self, list_item):
        with init_lock:
            init_calls.append(1)
        self.list_item = list_item
        self.quality_level = ""

    def prepare(self):
        time.sleep(0.15)

    def get_quality_data(self):
        return {"4k": {}, "1k": {}, "2k": {}}

    def get_files_to_download(self, level):
        assert self.quality_level == "", f"quality_level mutated to {self.quality_level!r}"
        return [{"size": {"1k": 2048, "2k": 4096, "4k": 8192}[level]}]


def recording_thread(*args, **kwargs):
    daemon_args.append(kwargs.get("daemon", False))
    return real_thread(*args, **kwargs)


orig_ph_asset = ph_item_mod.PH_Asset
orig_thread = ph_item_mod.Thread
try:
    ph_item_mod.PH_Asset = SlowFakePHAsset
    ph_item_mod.Thread = recording_thread

    item = make_item("single_flight_rock")
    first_placeholder = item.ab_quality_levels  # starts background prefetch
    check("first read returns placeholder while prefetch runs in background",
          item.loading_asset is True and first_placeholder == [("1k", "1k (00MB)", "1k")])

    # Hammer property concurrently while the single prefetch thread is still sleeping.
    results_seen = []
    readers = [real_thread(target=lambda: results_seen.extend([item.ab_quality_levels] * 10), daemon=True) for _ in range(8)]
    for t in readers:
        t.start()
    for t in readers:
        t.join(5)

    item._prefetch_thread.join(5)
    check("single-flight lock ensures only ONE prefetch asset instance built across concurrent readers",
          len(init_calls) == 1)
    check("prefetch thread created with daemon=True",
          len(daemon_args) == 1 and daemon_args == [True])
    check("prefetch thread finished and exposed asset", not item._prefetch_thread.is_alive() and item.asset is not None)

    levels1 = item.ab_quality_levels
    check("computed enum levels sorted and labelled with human-readable sizes without mutating quality_level",
          [lv[0] for lv in levels1] == ["1k", "2k", "4k"]
          and "2KB" in levels1[0][1]
          and item.asset.quality_level == "")

    # Cached enum items: even if underlying fetcher breaks, subsequent reads return cache without recomputing.
    def must_not_recompute(_level):
        raise AssertionError("get_files_to_download called despite cached enum items")

    item.asset.get_files_to_download = must_not_recompute
    levels2 = item.ab_quality_levels
    levels3 = item.ab_quality_levels
    check("computed enum items are cached (no recomputation on subsequent reads)",
          levels2 == levels1 and levels3 == levels1 and levels2 is not levels1)
finally:
    ph_item_mod.PH_Asset = orig_ph_asset
    ph_item_mod.Thread = orig_thread


# ---- 2. is_downloaded TTL cache avoids os.listdir on every redraw ------------------------
orig_library = constants.DIRS.library
with tempfile.TemporaryDirectory() as td:
    lib = Path(td) / "lib"
    lib.mkdir()
    try:
        constants.DIRS.update(str(lib))
        item_d = make_item("download_state_item")
        qdir = item_d.downloads_dir / "1k"
        qdir.mkdir(parents=True)
        (qdir / "tex.png").write_bytes(b"data")

        with mock.patch("os.listdir", wraps=os.listdir) as m_ls:
            vals = [item_d.is_downloaded("1k") for _ in range(12)]
            listdir_calls = m_ls.call_count
        check("is_downloaded returns True and caches result (1 os.listdir for 12 reads)",
              all(vals) and listdir_calls == 1)

        # Marker added within TTL: cached value served without another os.listdir; invalidation refreshes.
        (qdir / asset_types.INCOMPLETE_MARKER).touch()
        check("within TTL cached is_downloaded value served",
              item_d.is_downloaded("1k") is True)
        item_d.invalidate_downloaded_cache("1k")
        check("invalidate_downloaded_cache forces fresh filesystem check",
              item_d.is_downloaded("1k") is False)

        item_d.invalidate_downloaded_cache()
        check("invalidate_downloaded_cache() clears whole cache cleanly",
              item_d._downloaded_cache == {})
    finally:
        constants.DIRS.update(str(orig_library) if orig_library else "")

print(f"ALL {checks} CHECKS PASSED")
