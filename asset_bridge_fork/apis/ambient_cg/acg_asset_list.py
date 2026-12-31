import csv
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from collections import OrderedDict

from ...helpers import http
from ..asset_types import AssetList
from ..asset_utils import register_asset_list
from .acg_asset_list_item import ACG_AssetListItem

MAX_ACG_WORKERS = 8
MAX_PAGE_SIZE = 500


class ACG_AssetList(AssetList):

    item_class = ACG_AssetListItem
    name = "ambient_cg"
    label = "Ambient CG"
    assets: OrderedDict[str, ACG_AssetListItem] = OrderedDict()

    url = "https://ambientcg.com/"
    support_url = "https://www.patreon.com/ambientCG"
    description = """A massive repository of CC0 assets created by Lennart Demmes""".replace("\n    ", "")

    @staticmethod
    def get_data() -> dict:
        """The Ambient CG api only allows us to get the data for 100 assets at a time,
        so this sends enough requests to cover all of the assets, each in their own thread.
        Idk if this undermines the point of the 100 limit in the first place,
        but it's necessary to get all of the info needed for the addon to work"""

        # All of the parameters that can be passed, the more that are passed, the slower the request
        params = [
            "statisticsData",  # Yes, it is the fastest to get, and also good to be able to see downloads etc.
            "tagData",  # Yes
            # "displayData",  # Maybe, depends if we want to display info on how the asset is created
            "dimensionsData",  # Yes, it hase very little impact on the speed
            # "relationshipData",  # Not needed, it's for getting the SBSAR used to create the material
            # "neighbourData",  # Not needed, gets the id of the previous and next assets in the list
            # "downloadData",  # Not needed, gets various file paths for the file downloads, csv is probably faster
            # "previewData",  # Maybe, used to open the interactive material preview
            # "mapData",  # Probably not, used to get a list of the different maps available, but very little performance cost
            # "usdData",  # No, Just shows whether the asset has Usd available
            # "imageData",  # No, needed to be able to get the previews, but I think I can get them automatically
        ]

        base_url = "https://ambientcg.com/api/v2/full_json"
        url = f"{base_url}?include={','.join(params)}"

        # Get total number of assets with a tiny count probe (limit=1).
        initial_url = f"{base_url}?limit=1"
        result = http.get_json(initial_url, timeout=60)
        total = int(result["numberOfResults"])
        page_size = int(result["searchQuery"]["limit"])
        if not (1 <= page_size <= MAX_PAGE_SIZE):
            raise ValueError(f"Invalid ambientCG page size: {page_size} (expected 1..{MAX_PAGE_SIZE})")
        if total < 0:
            raise ValueError(f"Invalid ambientCG asset count: {total}")

        quality_data = {}
        all_data = {}
        data_lock = Lock()
        errors = []

        def get_csv_data():
            csv_url = "https://ambientcg.com/api/v2/downloads_csv"
            first = True
            for row in csv.reader(http.iter_lines(csv_url, timeout=60)):
                if first:
                    first = False
                    continue
                if len(row) < 4:
                    continue
                try:
                    size = int(row[3])
                except (ValueError, TypeError):
                    continue
                with data_lock:
                    levels = quality_data.get(row[0], {})
                    levels[row[1]] = {"size": size, "file_type": row[2]}
                    quality_data[row[0]] = levels

        def get_asset_data(offset):
            """Fetch one page of assets at offset."""
            page_url = f"{url}&offset={offset}&limit={page_size}"
            retval = http.get_json(page_url, timeout=60)
            assets = {a["assetId"]: a for a in retval["foundAssets"]}
            with data_lock:
                all_data.update(assets)

        # Bounded pool: CSV fetch shares the same max_workers=8 pool as page downloads.
        with ThreadPoolExecutor(max_workers=MAX_ACG_WORKERS, thread_name_prefix="ACGCatalog") as pool:
            futures = [pool.submit(get_csv_data)]
            futures += [pool.submit(get_asset_data, offset) for offset in range(0, total, page_size)]
            for future in futures:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)

        # An incomplete catalog would silently hide assets, so fail instead
        if errors:
            raise errors[0]

        for name, data in quality_data.items():
            if name in all_data:
                all_data[name]["quality_levels"] = data

        return all_data

    def __init__(self, data: dict):
        self.assets = OrderedDict()
        # Only load assets that are supported
        for name, asset_info in data.items():
            if asset_info["dataType"] in {"Material", "HDRI", "3DModel"}:
                item = ACG_AssetListItem(name, asset_info)
                self.assets[item.ab_idname] = item


def register():
    register_asset_list(ACG_AssetList)