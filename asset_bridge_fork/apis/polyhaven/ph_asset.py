import subprocess
from typing import TYPE_CHECKING
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from bpy.types import Context

from ..asset_types import Asset, validate_quality_level, validate_path_segment
from ..asset_types import AssetListItem as PH_AssetListItem
from ..asset_utils import (HDRI, MODEL, MATERIAL, import_hdri, import_model, download_file, import_material,
                           file_name_from_url, validate_file_name)
from ...helpers.process import MODEL_SETUP_TIMEOUT, new_blender_process

if TYPE_CHECKING:
    from .ph_asset_list_item import PH_AssetListItem  # noqa F811


class PH_Asset(Asset):
    """The Poly Haven asset is a bit different because it sometimes needs to be created in order to
    get information about the available quality levels of the asset. As such, the quality_level and link_method
    arguments are optional here, as opposed to the others where they are required."""

    def __init__(self, asset_list_item: PH_AssetListItem, quality_level: str = "", link_method: str = ""):
        self.list_item = asset_list_item
        self.name = validate_path_segment(asset_list_item.ab_name)
        self.idname = asset_list_item.ab_idname
        self.type = asset_list_item.ab_type

        # Default "" is allowed only for internal prefetch of files metadata, never download.
        self.quality_level = validate_quality_level(quality_level) if quality_level else ""
        # if quality_level:
        if link_method:
            self.link_method = link_method

    @property
    def raw_data(self) -> dict:
        """The file list of this asset, from https://api.polyhaven.com/files/<name>.
        It is fetched once per asset and shared by every PH_Asset of the same list item.
        The first access waits for the network: call prepare() from a worker thread first."""
        return self.list_item.get_files_data()

    def is_ready(self) -> bool:
        return self.list_item.has_files_data

    def prepare(self):
        self.list_item.get_files_data()

    @property
    def downloads_path(self):
        return self.download_dir

    def get_quality_data(self) -> dict[str, dict]:
        data = self.raw_data
        if self.type == HDRI:
            return data["hdri"]
        elif self.type in {MATERIAL, MODEL}:
            return data["blend"]

    def get_files_to_download(self, quality_level: str) -> list[dict]:
        data = self.get_quality_data()[quality_level]
        if self.type == HDRI:
            return [data["exr"]]
        else:
            files = []
            files = list(data["blend"]["include"].values())
            if self.type == MODEL:
                files.append(data["blend"])
            return files

    def get_download_size(self):
        return sum([f["size"] for f in self.get_files_to_download(self.quality_level)])

    def download_asset(self):
        if not self.quality_level:
            raise ValueError(f"Cannot download {self.name} without providing a quality level")

        urls = self.get_files_to_download(self.quality_level)
        urls = [f["url"] for f in urls]

        # Plan unique destination filenames up front so parallel downloads never overwrite
        # each other, and validate every name before starting any download.
        plan = []
        used_names = set()
        for url in urls:
            is_blend = file_name_from_url(url).lower().endswith(".blend")
            folder = self.download_dir if (self.type != MODEL or is_blend) else self.download_dir / "textures"
            base_name = f"{self.name}.blend" if is_blend else file_name_from_url(url)
            name = validate_file_name(base_name)
            counter = 1
            while name.lower() in used_names:
                stem = Path(base_name).stem
                suffix = Path(base_name).suffix
                name = validate_file_name(f"{stem}_{counter}{suffix}")
                counter += 1
            used_names.add(name.lower())
            plan.append((folder, url, name))

        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="AssetBridgeFile") as pool:
            futures = []
            for folder, url, name in plan:
                folder.mkdir(parents=True, exist_ok=True)
                futures.append(pool.submit(download_file, url, folder, name))
            for future in futures:
                future.result()

        # Process the downloaded blend file if needed
        if self.type == MODEL:

            blend_file = [f for f in self.get_files() if f.suffix == ".blend"][0]
            print(self.idname)
            process = new_blender_process(
                script=Path(__file__).parent / "scripts" / "ph_sc_setup_asset.py",
                script_args=("--name", self.name, "--import_name", self.import_name),
                file=blend_file,
                use_stdout=True,
            )

            try:
                stdout, _ = process.communicate(timeout=MODEL_SETUP_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, _ = process.communicate()
                out = stdout.decode(errors="replace") if isinstance(stdout, (bytes, bytearray)) else ""
                raise TimeoutError(
                    f"Timed out preparing Poly Haven model {self.idname}:\n{out}"
                ) from None
            out = stdout.decode(errors="replace") if isinstance(stdout, (bytes, bytearray)) else str(stdout or "")
            if process.returncode:
                raise RuntimeError(f"Error setting up Poly Haven asset blend file:\n{out}")

        if hasattr(self.list_item, "invalidate_downloaded_cache"):
            self.list_item.invalidate_downloaded_cache(self.quality_level)

    def import_asset(self, context: Context):
        files = self.get_files()

        if self.type == HDRI:
            image_file = files[0]
            world = import_hdri(image_file, name=self.import_name, link_method=self.link_method)
            context.scene.world = world
            return world

        elif self.type == MATERIAL:
            # Find the files and add them to the dictionary with the correct keys for importing
            texture_files = {}
            files = {f.stem: f for f in files}
            associations = {
                "diffuse": {"diff", "col_1", "coll1", "col", "col_01"},
                "displacement": {"disp"},
                "normal": {"nor_gl"},
                "roughness": {"rough"},
            }

            for name, ph_names in associations.items():
                for ph_name in ph_names:
                    file = files.get(f"{self.name}_{ph_name}_{self.quality_level}")
                    if file:
                        texture_files[name] = file

            mat = import_material(texture_files, self.import_name, link_method=self.link_method)
            return mat

        elif self.type == MODEL:
            blend_file = [f for f in files if str(f).endswith(".blend")][0]
            imported = import_model(context, blend_file, name=self.import_name, link_method=self.link_method)
            return imported
