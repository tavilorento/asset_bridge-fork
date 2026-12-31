import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from bpy.types import Context

from ...helpers.archives import ArchiveSafetyError, extract_zip_safely
from ...helpers.process import MODEL_SETUP_TIMEOUT, new_blender_process
from ..asset_types import Asset, validate_quality_level, validate_path_segment
from ..asset_types import AssetListItem as ACG_AssetListItem
from ..asset_utils import (
    HDRI,
    MATERIAL,
    MODEL,
    download_file,
    import_hdri,
    import_material,
    import_model,
)

if TYPE_CHECKING:
    from .acg_asset_list_item import ACG_AssetListItem  # noqa F811

ALLOWED_FILE_TYPES = {"zip", "exr", "hdr"}
HDRI_SUFFIXES = {".exr", ".hdr"}


def _keep_archive_file(name: str) -> bool:
    """Match the old cleanup filters for individual files, never directories."""
    suffix = Path(name).suffix.lower()
    if name.startswith("._"):
        return False
    if suffix in {".zip", ".usda", ".usdc", ".mtlx"}:
        return False
    if "_PREVIEW" in name or "NormalDX" in name:
        return False
    if "_" not in name and suffix not in {".exr", ".hdr", ".obj"}:
        return False
    return True


def extract_acg_archive(zip_path, download_dir) -> list[Path]:
    """Extract an ambientCG ZIP via a fresh temp dir on the same filesystem.

    Only validated asset files are moved into download_dir; directory entries (e.g.
    subdir/, __MACOSX/) are never removed or treated as files, and pre-existing files
    in download_dir are left untouched.
    """
    zip_path = Path(zip_path)
    download_dir = Path(download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    extract_dir = Path(tempfile.mkdtemp(prefix=".ab-extract-", dir=download_dir))

    try:
        extracted = extract_zip_safely(zip_path, extract_dir)
        kept = []
        seen_names = set()
        for src in sorted(extracted, key=lambda p: p.as_posix().lower()):
            rel = src.relative_to(extract_dir)
            posix_parts = PurePosixPath(rel.as_posix()).parts
            if any(part.upper() == "__MACOSX" for part in posix_parts):
                continue
            if not _keep_archive_file(rel.name):
                continue
            key = src.name.lower()
            if key in seen_names:
                raise ArchiveSafetyError(f"Duplicate asset filename in ZIP: {src.name}")
            seen_names.add(key)
            kept.append(src)

        if not kept:
            raise ArchiveSafetyError(f"ZIP archive contained no usable asset files: {zip_path.name}")

        moved = []
        root_resolved = download_dir.resolve()
        for src in kept:
            dest = download_dir / src.name
            resolved_dest = dest.resolve()
            if resolved_dest == root_resolved or root_resolved not in resolved_dest.parents:
                raise ArchiveSafetyError(f"Asset destination escapes download directory: {src.name}")
            if dest.is_dir():
                raise ArchiveSafetyError(f"Asset destination collides with a directory: {dest.name}")
            os.replace(src, dest)
            moved.append(dest)

        # Remove the downloaded ZIP itself only after all asset files moved cleanly.
        if zip_path.is_file() and not zip_path.is_symlink():
            zip_path.unlink(missing_ok=True)
        return moved
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)


class ACG_Asset(Asset):
    def __init__(self, asset_list_item: ACG_AssetListItem, quality_level: str, link_method: str):
        self.list_item = asset_list_item
        self.name = validate_path_segment(asset_list_item.ab_name)
        self.idname = asset_list_item.ab_idname
        self.type = asset_list_item.ab_type
        self.all_quality_data = asset_list_item.quality_data
        self.quality_level = validate_quality_level(quality_level)
        self.quality_data = self.all_quality_data[quality_level]
        self.link_method = link_method

        self.file_name = f"{self.name}_{self.quality_level}"
        self.blend_file = self.download_dir / f"{self.file_name}.blend"

        self.file_type = str(self.quality_data["file_type"]).lower()
        if self.file_type not in ALLOWED_FILE_TYPES:
            raise ValueError(f"Unsupported ambientCG file type: {self.quality_data['file_type']!r}")

    def get_download_size(self):
        return self.all_quality_data[self.quality_level]["size"]

    def download_asset(self):
        file_name = f"{self.file_name}.{self.file_type}"
        url = f"https://ambientcg.com/get?file={file_name}"
        file = download_file(url, self.download_dir, file_name)

        # Unzip into an isolated temp dir, then move only validated asset files.
        moved_files = []
        if self.file_type == "zip":
            moved_files = extract_acg_archive(file, self.download_dir)

        # Set up a blend file for this asset
        if self.type == MODEL:
            obj_names = sorted({p.name for p in moved_files if p.suffix.lower() == ".obj"})
            if not obj_names:
                obj_names = sorted({p.name for p in self.get_files() if p.suffix.lower() == ".obj"})
            process = new_blender_process(
                script=Path(__file__).parent / "scripts" / "acg_sc_setup_asset.py",
                script_args=(
                    "--name", self.import_name,
                    "--output_file", str(self.blend_file),
                    "--obj_files", json.dumps(obj_names),
                ),
                use_stdout=False,
            )
            try:
                rc = process.wait(timeout=MODEL_SETUP_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise TimeoutError(f"Timed out preparing ambientCG model {self.idname}") from None
            if rc:
                raise RuntimeError(f"Could not prepare ambientCG model {self.idname}")

    def import_asset(self, context: Context):
        if self.type == HDRI:
            hdri_files = sorted(
                (
                    f
                    for f in self.get_files()
                    if f.is_file() and f.suffix.lower() in HDRI_SUFFIXES
                ),
                key=lambda f: (0 if f.suffix.lower() == ".exr" else 1, f.as_posix().lower()),
            )
            if not hdri_files:
                raise ValueError(f"No .exr or .hdr HDRI file found for {self.idname} in {self.download_dir}")
            world = import_hdri(hdri_files[0], self.import_name, self.link_method)
            context.scene.world = world
            return world

        elif self.type == MATERIAL:
            # Create a dict with the correct keys for each file
            files = self.get_files()
            texture_types = {
                "Color": "diffuse",
                "AmbientOcclusion": "ao",
                "Displacement": "displacement",
                "NormalGL": "normal",
                "Normal": "normal",
                "Roughness": "roughness",
                "Metalness": "metalness",
                "Metallness": "metalness",
                "Emission": "emission",
                "Opacity": "opacity",
            }
            texture_files = {}

            for file in sorted(files):
                # Ignore cached .blend files, licenses and other non-image files.
                if file.suffix.lower() not in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".exr", ".hdr", ".bmp", ".tga", ".webp"}:
                    continue
                parts = file.stem.split("_")
                if "NormalDX" in parts:
                    continue
                texture_type = next((part for part in reversed(parts) if part in texture_types), None)
                if texture_type is not None:
                    texture_files[texture_types[texture_type]] = file
            if not texture_files:
                raise ValueError(f"No recognized texture maps found for {self.idname} in {self.download_dir}")

            mat = import_material(texture_files=texture_files, name=self.import_name, link_method=self.link_method)
            return mat

        elif self.type == MODEL:
            obj = import_model(context, self.blend_file, self.import_name, self.link_method)
            return obj
