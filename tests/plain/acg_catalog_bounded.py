"""Bounded ACG ThreadPoolExecutor fetch, page_size validation and CSV guards (plain Python).

    python tests/plain/acg_catalog_bounded.py
"""
import importlib.util
import sys
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = "ab_acg_test_pkg"
checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


base = types.ModuleType(PKG)
base.__path__ = []
apis_pkg = types.ModuleType(f"{PKG}.apis")
apis_pkg.__path__ = []
acg_pkg = types.ModuleType(f"{PKG}.apis.ambient_cg")
acg_pkg.__path__ = []
helpers_pkg = types.ModuleType(f"{PKG}.helpers")
helpers_pkg.__path__ = []

http_stub = types.ModuleType(f"{PKG}.helpers.http")
types_stub = types.ModuleType(f"{PKG}.apis.asset_types")


class DummyAssetList:
    pass


types_stub.AssetList = DummyAssetList
asset_utils_stub = types.ModuleType(f"{PKG}.apis.asset_utils")
asset_utils_stub.register_asset_list = lambda *a, **k: None
item_stub = types.ModuleType(f"{PKG}.apis.ambient_cg.acg_asset_list_item")
item_stub.ACG_AssetListItem = type("ACG_AssetListItem", (), {})

mods = {
    PKG: base,
    f"{PKG}.apis": apis_pkg,
    f"{PKG}.apis.ambient_cg": acg_pkg,
    f"{PKG}.helpers": helpers_pkg,
    f"{PKG}.helpers.http": http_stub,
    f"{PKG}.apis.asset_types": types_stub,
    f"{PKG}.apis.asset_utils": asset_utils_stub,
    f"{PKG}.apis.ambient_cg.acg_asset_list_item": item_stub,
}
saved = {k: sys.modules.get(k) for k in mods}
sys.modules.update(mods)
try:
    spec = importlib.util.spec_from_file_location(
        f"{PKG}.apis.ambient_cg.acg_asset_list",
        ROOT / "asset_bridge_fork" / "apis" / "ambient_cg" / "acg_asset_list.py",
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{PKG}.apis.ambient_cg.acg_asset_list"] = mod
    spec.loader.exec_module(mod)

    # --- Case 1: bounded pool, limit=1 probe, CSV guards, GHOST id guard -----------
    state_lock = threading.Lock()
    active = {"now": 0, "max": 0}
    requested_urls = []
    total_results = 120
    page_limit = 4

    csv_lines = [
        "assetId,quality,type,size\n",
        "shortrow\n",
        "\n",
        "A0,1K-JPG,zip,123\n",
        "A0,badK,zip,not-an-int\n",
        "GHOST_ID,1K,zip,50\n",
    ]

    def fake_get_json(url, timeout=60):
        requested_urls.append(url)
        if "offset=" not in url:
            return {"numberOfResults": total_results, "searchQuery": {"limit": page_limit}}
        offset = int(url.split("offset=")[1].split("&")[0])
        with state_lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        try:
            time.sleep(0.015)
            assets = [
                {"assetId": f"A{offset + j}"}
                for j in range(page_limit)
                if offset + j < total_results
            ]
            return {"foundAssets": assets}
        finally:
            with state_lock:
                active["now"] -= 1

    fake_http = types.SimpleNamespace(
        get_json=fake_get_json,
        iter_lines=lambda url, timeout=60: iter(csv_lines),
    )
    mod.http = fake_http
    data = mod.ACG_AssetList.get_data()

    check("count probe uses limit=1 (never limit=5000)",
          requested_urls[0].endswith("?limit=1") and not any("limit=5000" in u for u in requested_urls))
    check("bounded pool runs pages in parallel but never more than 8 at once",
          1 < active["max"] <= 8)
    check("all pages collected", len(data) == total_results and "A0" in data and "A119" in data)
    check("valid CSV row attached to matching asset",
          data["A0"].get("quality_levels", {}).get("1K-JPG") == {"size": 123, "file_type": "zip"})
    check("short/empty/bad-size CSV rows skipped without aborting fetch",
          "badK" not in data["A0"].get("quality_levels", {}))
    check("CSV assetId absent from JSON (GHOST_ID) guarded via name in all_data",
          "GHOST_ID" not in data)

    # --- Case 2: invalid page_size values raise ValueError before spawning pages -----
    for bad_limit in (0, -1, 501):
        calls = []

        def probe_only(url, timeout=60):
            calls.append(url)
            return {"numberOfResults": 10, "searchQuery": {"limit": bad_limit}}

        mod.http = types.SimpleNamespace(get_json=probe_only, iter_lines=lambda *a, **k: iter([]))
        try:
            mod.ACG_AssetList.get_data()
            raised = False
        except ValueError:
            raised = True
        check(f"page_size={bad_limit} raises ValueError before page downloads", raised and len(calls) == 1)

    # --- Case 3: worker/page/CSV errors propagate (not swallowed) ---------------------
    def failing_page(url, timeout=60):
        if "offset=4" in url:
            raise OSError("page boom")
        if "offset=" in url:
            return {"foundAssets": [{"assetId": "Z0"}]}
        return {"numberOfResults": 8, "searchQuery": {"limit": 4}}

    mod.http = types.SimpleNamespace(
        get_json=failing_page,
        iter_lines=lambda *a, **k: iter(["id,q,t,s\n", "Z0,1K,zip,5\n"]),
    )
    try:
        mod.ACG_AssetList.get_data()
        raised = False
    except OSError as e:
        raised = "page boom" in str(e)
    check("page fetch error propagates out of get_data", raised)

    def failing_csv(url, timeout=60):
        raise OSError("csv boom")

    mod.http = types.SimpleNamespace(
        get_json=lambda u, timeout=60: (
            {"numberOfResults": 2, "searchQuery": {"limit": 4}} if "offset=" not in u
            else {"foundAssets": [{"assetId": "Z0"}, {"assetId": "Z1"}]}
        ),
        iter_lines=lambda *a, **k: (_ for _ in ()).throw(OSError("csv boom")),
    )
    try:
        mod.ACG_AssetList.get_data()
        raised_csv = False
    except OSError as e:
        raised_csv = "csv boom" in str(e)
    check("CSV fetch error propagates out of get_data", raised_csv)
finally:
    for name, value in saved.items():
        if value is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = value

print(f"ALL {checks} CHECKS PASSED")
