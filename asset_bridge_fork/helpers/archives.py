# SPDX-License-Identifier: GPL-3.0-or-later
"""Safe ZIP member validation and extraction (pure standard library, no Blender imports)."""

import ntpath
import stat
import zipfile
from pathlib import Path

MAX_ZIP_MEMBERS = 10_000
MAX_ZIP_MEMBER_BYTES = 2 * 1024 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 8 * 1024 * 1024 * 1024
EXTRACT_CHUNK_BYTES = 1024 * 1024

_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
_WINDOWS_RESERVED.update(f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789")


class ArchiveSafetyError(ValueError):
    """A ZIP archive member or size limit is unsafe."""


def _member_rel_path(info: zipfile.ZipInfo) -> tuple[Path | None, bool]:
    """Return (relative path, is_dir). Raises ArchiveSafetyError for unsafe names/types."""
    name = info.orig_filename
    stripped = name.rstrip("/")
    is_dir = info.is_dir() or name.endswith("/")

    if (
        not stripped
        or "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or ntpath.splitdrive(name)[0]
    ):
        raise ArchiveSafetyError(f"Unsafe ZIP member path: {name!r}")

    parts = stripped.split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or ":" in part
            or part.endswith((".", " "))
            or part.split(".", 1)[0].upper() in _WINDOWS_RESERVED
        ):
            raise ArchiveSafetyError(f"Unsafe ZIP member component: {name!r}")

    if info.flag_bits & 0x1:
        raise ArchiveSafetyError(f"Encrypted ZIP members are not supported: {name!r}")

    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ArchiveSafetyError(f"Unsupported ZIP member type (symlink/special file): {name!r}")
    if is_dir and kind == stat.S_IFREG:
        raise ArchiveSafetyError(f"Conflicting ZIP directory member type: {name!r}")
    if not is_dir and kind == stat.S_IFDIR:
        raise ArchiveSafetyError(f"Conflicting ZIP file member type: {name!r}")

    return Path(*parts), is_dir


def validate_zip_members(
    archive: zipfile.ZipFile,
    root_dir,
    *,
    max_members=None,
    max_member_bytes=None,
    max_total_bytes=None,
):
    """Validate every member before anything is extracted.

    Returns a list of (ZipInfo, relative Path) for regular file members only (directory
    entries are validated for safety but never extracted as explicit entries)."""
    limit_members = MAX_ZIP_MEMBERS if max_members is None else max_members
    limit_member = MAX_ZIP_MEMBER_BYTES if max_member_bytes is None else max_member_bytes
    limit_total = MAX_ZIP_TOTAL_BYTES if max_total_bytes is None else max_total_bytes

    infos = archive.infolist()
    if len(infos) > limit_members:
        raise ArchiveSafetyError(f"ZIP has too many members ({len(infos)} > {limit_members})")

    root = Path(root_dir).resolve()
    members = []
    seen = {}
    total_size = 0

    for info in infos:
        rel, is_dir = _member_rel_path(info)
        target = (root / rel).resolve()
        if target == root or root not in target.parents:
            raise ArchiveSafetyError(f"ZIP member escapes destination: {info.orig_filename!r}")

        key = str(target).lower()
        if key in seen:
            raise ArchiveSafetyError(f"Duplicate ZIP destination path: {info.orig_filename!r}")
        seen[key] = is_dir

        if not is_dir:
            size = info.file_size
            if size < 0 or size > limit_member:
                raise ArchiveSafetyError(
                    f"ZIP member exceeds size limit ({size} > {limit_member}): {info.orig_filename}"
                )
            total_size += size
            if total_size > limit_total:
                raise ArchiveSafetyError(f"ZIP uncompressed total exceeds limit of {limit_total} bytes")
            members.append((info, rel, target))

    file_targets = {target for _, _, target in members}
    for _, _, target in members:
        if any(parent in file_targets for parent in target.parents):
            raise ArchiveSafetyError(f"ZIP file used as a directory prefix: {target}")

    return [(info, rel, target) for (info, rel, target) in members]


def extract_zip_safely(
    archive,
    destination,
    *,
    max_members=None,
    max_member_bytes=None,
    max_total_bytes=None,
) -> list[Path]:
    """Validate all members first, then extract regular files into `destination` safely.

    `archive` may be a path to a .zip file or an open zipfile.ZipFile. Returns extracted paths.
    """
    close_archive = not isinstance(archive, zipfile.ZipFile)
    zf = zipfile.ZipFile(archive, "r") if close_archive else archive
    try:
        validated = validate_zip_members(
            zf,
            destination,
            max_members=max_members,
            max_member_bytes=max_member_bytes,
            max_total_bytes=max_total_bytes,
        )
        limit_member = MAX_ZIP_MEMBER_BYTES if max_member_bytes is None else max_member_bytes
        limit_total = MAX_ZIP_TOTAL_BYTES if max_total_bytes is None else max_total_bytes
        extracted = []
        running_total = 0

        for info, rel, target in validated:
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with zf.open(info, "r") as src, open(target, "xb") as dst:
                while True:
                    chunk = src.read(EXTRACT_CHUNK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    running_total += len(chunk)
                    if written > limit_member or running_total > limit_total:
                        raise ArchiveSafetyError(
                            f"ZIP stream exceeds allowed size while reading {rel.as_posix()}"
                        )
                    dst.write(chunk)
            extracted.append(target)
        return extracted
    finally:
        if close_archive:
            zf.close()
