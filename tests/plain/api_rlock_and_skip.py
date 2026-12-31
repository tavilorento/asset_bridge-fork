"""AllAssetLists RLock thread-safety, per-item skip and resilient cache writes (plain Python).

    python tests/plain/api_rlock_and_skip.py
"""
import importlib.util
import json
import sys
import tempfile
import threading
import time
import types
from collections import OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = "ab_api_test_pkg"
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


tmp_root = tempfile.TemporaryDirectory()
tmp = Path(tmp_root.name)

with tmp_root:
    constants_stub = types.ModuleType(f"{PKG}.constants")
    constants_stub.DIRS = types.SimpleNamespace(
        cache=tmp / "cache",
        previews=tmp / "previews",
    )
    constants_stub.DIRS.cache.mkdir(parents=True, exist_ok=True)
    constants_stub.DIRS.previews.mkdir(parents=True, exist_ok=True)

    def plain_json_write(path, data):
        Path(path).write_text(json.dumps(data), encoding="utf-8")
        return Path(path)

    constants_stub.write_json_atomic = plain_json_write

    proc_stub = types.ModuleType(f"{PKG}.helpers.process")
    proc_stub.format_traceback = lambda obj: repr(obj)

    types_stub = types.ModuleType(f"{PKG}.apis.asset_types")

    class AssetList:
        pass

    types_stub.AssetList = AssetList
    types_stub.AssetListItem = type("AssetListItem", (), {})

    report_calls = []
    report_stub = types.ModuleType(f"{PKG}.operators.op_report_message")
    report_stub.report_message = lambda *args, **kwargs: report_calls.append((args, kwargs))

    mods = {
        PKG: types.ModuleType(PKG),
        f"{PKG}.constants": constants_stub,
        f"{PKG}.helpers": types.ModuleType(f"{PKG}.helpers"),
        f"{PKG}.helpers.process": proc_stub,
        f"{PKG}.apis": types.ModuleType(f"{PKG}.apis"),
        f"{PKG}.apis.asset_types": types_stub,
        f"{PKG}.operators": types.ModuleType(f"{PKG}.operators"),
        f"{PKG}.operators.op_report_message": report_stub,
    }
    mods[PKG].__path__ = []
    mods[f"{PKG}.helpers"].__path__ = []
    mods[f"{PKG}.apis"].__path__ = []
    mods[f"{PKG}.operators"].__path__ = []

    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    try:
        spec = importlib.util.spec_from_file_location(f"{PKG}.api", ROOT / "asset_bridge_fork" / "api.py")
        api = importlib.util.module_from_spec(spec)
        sys.modules[f"{PKG}.api"] = api
        spec.loader.exec_module(api)

        class FakeItem:
            def __init__(self, key, info):
                if not isinstance(info, dict):
                    raise TypeError("item info must be dict")
                if info.get("explode"):
                    raise KeyError("missing_field")
                self.ab_name = key
                self.ab_idname = f"item_{key}"
                self.ab_is_valid = info.get("valid", True)

        class FakeList(AssetList):
            item_class = FakeItem
            name = "fake_list"
            label = "Fake List"
            payload = {"a": {"size": 1}, "b": {"size": 2}}

            @staticmethod
            def get_data():
                time.sleep(0.03)
                return dict(FakeList.payload)

            def __init__(self, data):
                self.assets = OrderedDict()

        lists = api.AllAssetLists()
        lists["fake_list"] = FakeList

        constructed = lists.initialize_asset_list(
            "fake_list",
            data={
                "one": {"ok": 1},
                "explosive": {"explode": True},
                "not_a_dict": "broken",
                "disabled_item": {"valid": False},
                "two": {"ok": 2},
            },
        )
        check("one malformed/disabled item never aborts whole list construction",
              constructed is not None and sorted(constructed.assets.keys()) == ["item_one", "item_two"])
        check("valid items get ab_asset_list back-reference and list replaces placeholder atomically",
              constructed.assets["item_one"].ab_asset_list is constructed
              and lists.is_initialized("fake_list") is True and lists.all_initialized is True)

        check("non-dict root data returns None without raising",
              lists.initialize_asset_list("fake_list", data=["not", "a", "dict"]) is None)
        check("list with bad data still present (not clobbered by failed refresh)",
              lists.is_initialized("fake_list") is True)
        check("fetch exception returns None without raising",
              lists.initialize_asset_list("unknown_list") is None)

        # Cache write failure must not fail an initialized catalog.
        class FetchedList(FakeList):
            name = "fetched_list"

        lists["fetched_list"] = FetchedList
        orig_write = api.write_json_atomic
        try:
            api.write_json_atomic = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
            fetched = lists.initialize_asset_list("fetched_list", data=None)
        finally:
            api.write_json_atomic = orig_write
        check("cache write OSError is caught and initialized list still returned",
              fetched is not None and lists.is_initialized("fetched_list") is True)

        # RLock concurrency stress: concurrent writers and readers hammer containers.
        errors = []
        stop_at = time.time() + 0.6

        def writer(idx):
            try:
                counter = 0
                while time.time() < stop_at:
                    counter += 1
                    lists.initialize_asset_list("fake_list", data={f"w{idx}_{counter % 7}": {"v": 1}})
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                while time.time() < stop_at:
                    snapshot = lists.all_assets
                    for _k, _v in snapshot.items():
                        pass
                    for fn in (lists.keys, lists.values, lists.items):
                        for entry in fn():
                            _ = entry
                    _ = lists.all_initialized
                    _ = len(lists)
                    _ = lists.get("fake_list")
                    _ = lists.is_initialized("fake_list")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(3)]
        threads += [threading.Thread(target=reader, daemon=True) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        check("RLock protects asset_lists under concurrent mutation & iteration (0 errors)",
              not errors)

        # initialize_all: daemon threads and concurrent fleet deduplication.
        threads_list = []
        orig_init = lists.initialize_asset_list

        class SlowList(FakeList):
            name = "slow_list"

            @staticmethod
            def get_data():
                time.sleep(0.08)
                return {"slow1": {"v": 1}}

        lists["slow_list"] = SlowList
        fleet1 = lists.initialize_all(blocking=False)
        fleet2 = lists.initialize_all(blocking=False)
        threads_list = fleet1 + [t for t in fleet2 if t not in fleet1]
        for t in threads_list:
            t.join(5)
        check("initialize_all spawns daemon threads only", all(t.daemon for t in fleet1) and len(fleet1) >= 2)
        check("second initialize_all while fleet running reuses threads (no concurrent fleet)",
              fleet2 == fleet1 and all(not t.is_alive() for t in fleet1))
        lists.initialize_all(blocking=True)
        check("all_initialized True after blocking initialize_all joins threads",
              lists.all_initialized and all(not t.is_alive() for t in lists._active_init_threads))
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

print(f"ALL {checks} CHECKS PASSED")
