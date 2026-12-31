from pathlib import Path
from typing import Dict
from bpy.types import ImagePreview as P
from bpy.utils import previews
from .constants import DIRS

preview_collections: Dict[str, Dict[str, P]] = {}

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def get_icon(name: str) -> P:
    return preview_collections["icons"][name].icon_id


class Icons():

    # Add icons as properties here (the preview collection is only filled at register time):
    # name: int = property(lambda _: get_icon("name"))
    pass


ICONS = Icons()


def load_icon(path: Path):
    path = Path(path)
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        return None
    if not path.is_file():
        raise FileNotFoundError(f"Could not load file '{path}' as it doesn't exist")
    coll = preview_collections.get("icons")
    if not coll:
        coll = previews.new()
    coll.load(path.stem, str(path), "IMAGE")
    preview_collections["icons"] = coll
    return coll


def register():
    if DIRS.icons.is_dir():
        for f in sorted(DIRS.icons.iterdir()):
            if f.is_file() and f.suffix.lower() in IMAGE_SUFFIXES:
                load_icon(f)


def unregister():
    for coll in list(preview_collections.values()):
        try:
            coll.close()
        except (KeyError, RuntimeError, ValueError):
            pass
    preview_collections.clear()
