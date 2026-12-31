from __future__ import annotations

import os
import tempfile
import unicodedata
from contextlib import suppress
from pathlib import Path
from typing import Dict
from uuid import uuid4

"""A module for working with blender_assets.cats.txt files, and the asset catalogs that they contain"""


CATALOG_HEADER = """\
# This is an Asset Catalog Definition file for Blender.
#
# Empty lines and lines starting with `#` will be ignored.
# The first non-ignored line should be the version indicator.
# Other lines are of the format "UUID:catalog/path/for/assets:simple catalog name"

VERSION 1

"""


def write_text_atomic(path, text: str):
    """Atomically write UTF-8 text (unique temp file in same directory + os.replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        delete=False,
    )
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(text)
        os.replace(tmp_path, path)
    finally:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
    return path


def _strip_control_chars(text: str) -> str:
    return "".join(ch for ch in str(text) if not unicodedata.category(ch).startswith("C"))


def sanitize_segment(value, default="General") -> str:
    """Sanitize one catalog hierarchy segment (removes /, \\, :, control chars and ..)."""
    text = _strip_control_chars(value or "").replace("/", "-").replace("\\", "-").replace(":", ";")
    text = text.strip().strip(".").strip()
    if len(text) > 120:
        text = text[:120].rstrip(". ")
    if not text or text in {".", ".."}:
        return default
    return text


def sanitize_catalog_name(value) -> str:
    """Sanitize a catalog display name or UUID so it cannot break colon-delimited lines."""
    text = _strip_control_chars(value or "").replace(":", ";")
    return " ".join(text.split()).strip() or "Unnamed"


class AssetCatalog:

    def __init__(self, uuid, path, name):
        self.uuid = sanitize_catalog_name(uuid)
        raw_path = str(path or name or "General")
        parts = [sanitize_segment(part) for part in raw_path.split("/") if part.strip()]
        self.path = "/".join(parts) if parts else "General"
        self.name = sanitize_catalog_name(name)

    def __str__(self):
        return ":".join([self.uuid, self.path, self.name])


class AssetCatalogFile:
    """Represents a file containing the catalog info for a blender asset library."""

    def __init__(self, catalog_dir, filename="", load_from_file=True):
        # By default, use the normal catalog file name, but can also use a custom one
        self.catalog_file = Path(catalog_dir) / (filename or "blender_assets.cats.txt")
        self.catalogs = {}
        self.ensure_exists()
        if load_from_file:
            self.validate_file()
            self.update_catalog_from_file()

    def __getitem__(self, name) -> AssetCatalog:
        return self.catalogs[name]

    def _is_ignored_line(self, line: str) -> bool:
        stripped = line.strip()
        return not stripped or stripped.startswith("#") or stripped.startswith("VERSION")

    def get_catalog_lines(self) -> list[str]:
        with open(self.catalog_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        return [line for line in lines if not self._is_ignored_line(line)]

    def _read_existing_text(self) -> str:
        try:
            with open(self.catalog_file, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def validate_file(self):
        """Ensure the file is valid UTF-8 catalog format (atomic write only when changed)."""
        new_lines = []
        for line in self.get_catalog_lines():
            parts = line.strip().split(":", 2)
            if len(parts) != 3:
                continue  # skip malformed partial lines instead of crashing load
            cat = AssetCatalog(parts[0], parts[1], parts[2])
            new_lines.append(f"{cat}\n")

        content = CATALOG_HEADER + "".join(new_lines)
        if content != self._read_existing_text():
            write_text_atomic(self.catalog_file, content)

    def write(self):
        """Update the catalog file on the disk atomically."""
        out_string = CATALOG_HEADER
        for catalog in self.catalogs.values():
            clean = AssetCatalog(catalog.uuid, catalog.path, catalog.name)
            out_string += f"{clean.uuid}:{clean.path}:{clean.name}\n"
        write_text_atomic(self.catalog_file, out_string)
        return out_string

    def merge(self, other_catalog: AssetCatalogFile):
        """Combine two AssetCatalogFile objects, merging all entries"""
        self.catalogs.update(other_catalog.catalogs)

    def ensure_exists(self):
        """Ensure that this catalog file exists"""
        if not self.catalog_file.is_file():
            write_text_atomic(self.catalog_file, CATALOG_HEADER)

    def update_catalog_from_file(self):
        """Read and set the catalogs from the file"""
        self.catalogs = self.get_catalogs_from_file()

    def get_catalogs_from_file(self) -> Dict[str, AssetCatalog]:
        """Read the catalogs from the file (UTF-8, skips blank/whitespace lines)."""
        catalogs = {}
        with open(self.catalog_file, "r", encoding="utf-8") as f:
            for line in f.readlines():
                if self._is_ignored_line(line):
                    continue
                parts = line.rstrip("\r\n").split(":", 2)
                if len(parts) != 3:
                    raise ValueError(f"Error parsing line: {line!r}\n")
                catalog = AssetCatalog(*parts)
                catalogs[catalog.path] = catalog
        return catalogs

    def reset(self):
        """Remove all catalogs"""
        self.catalogs = {}

    def add_catalog(self, name, path: str = "", uuid: str = ""):
        """Add a catalog"""
        cat = AssetCatalog(uuid or str(uuid4()), path or name, name)
        self.catalogs[cat.path] = cat

    def remove_catalog(self, path):
        """Remove a catalog"""
        del self.catalogs[path]

    def ensure_catalog_exists(self, name, path=""):
        """Ensure that a catalog exists, and if it doesn't, create one."""
        target_path = path or name
        clean_path = AssetCatalog("", target_path, name).path
        if clean_path not in self.catalogs:
            self.add_catalog(name, clean_path)
