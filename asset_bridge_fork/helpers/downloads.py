# SPDX-License-Identifier: GPL-3.0-or-later
"""File-only download jobs. No Blender context, tasks, operators or timers here."""

from pathlib import Path
import shutil
from threading import Event, Thread
from time import sleep
import traceback


INCOMPLETE_MARKER = ".asset_bridge-incomplete"
# Old files wait here, next to the download folder, while a reload runs.
BACKUP_SUFFIX = ".asset_bridge-old"


def validate_file_name(file_name) -> str:
    """Return file_name if it is a single safe filename (no paths, traversal, NUL or ADS)."""
    name = "" if file_name is None else str(file_name)
    if (
        not name
        or name in {".", ".."}
        or ".." in name
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or ":" in name
    ):
        raise ValueError(f"Unsafe file name: {file_name!r}")
    return name


def _retry(action, *args):
    """Renderers can briefly keep a texture file open during reload, so retry a locked file."""
    for attempt in range(10):
        try:
            return action(*args)
        except PermissionError:
            if attempt == 9:
                raise
            sleep(0.05)


class DownloadJob:
    """Publish completion through an Event; Blender polls it on the main thread.

    Cancellation in the UI suppresses importing. It does not terminate a provider's
    HTTP request or subprocess. Keep the directory busy until the worker exits.
    """

    def __init__(self, directory, download, old_files=(), *, root_dir=None):
        self.directory = Path(directory)
        if root_dir is not None:
            root_resolved = Path(root_dir).resolve()
            dir_resolved = self.directory.resolve()
            if dir_resolved == root_resolved or not dir_resolved.is_relative_to(root_resolved):
                raise ValueError(
                    f"Download directory {dir_resolved} escapes library root {root_resolved}"
                )
        self.download = download
        self.old_files = tuple(Path(file) for file in old_files)
        self.done = Event()
        self.error = None
        self.traceback = ""
        self.thread = None
        # Total bytes to download. The download function sets it as soon as it is known.
        self.size = None

    def start(self):
        self.thread = Thread(target=self._run, name="AssetBridgeDownload", daemon=True)
        self.thread.start()
        return self

    def _run(self):
        marker = self.directory / INCOMPLETE_MARKER
        backup_dir = self.directory.with_name(self.directory.name + BACKUP_SUFFIX)
        moved = []
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            # Snapshot pre-download paths so failed reload rollback also removes new extras.
            before_files = {p.resolve() for p in self.directory.rglob("*") if p.is_file()}
            before_dirs = {p.resolve() for p in self.directory.rglob("*") if p.is_dir()}
            marker.touch()
            # Keep the previous files until the new download has worked.
            for file in self.old_files:
                if not file.exists():
                    continue
                backup = backup_dir / file.relative_to(self.directory)
                backup.parent.mkdir(parents=True, exist_ok=True)
                _retry(file.replace, backup)
                moved.append((file, backup))
            self.download()
            marker.unlink(missing_ok=True)
            shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception as error:
            self.error = error
            self.traceback = traceback.format_exc()
            # The previous version is complete again once old files are back and new extras removed.
            if moved and self._restore(moved, backup_dir):
                self._remove_new_extras(before_files, before_dirs, marker)
                marker.unlink(missing_ok=True)
        finally:
            self.done.set()

    def _remove_new_extras(self, before_files, before_dirs, marker):
        """Delete files/dirs created by a failed reload that were not present before."""
        try:
            entries = list(self.directory.rglob("*"))
        except OSError:
            return
        for path in entries:
            try:
                if path.is_file() and not path.is_symlink() and path != marker:
                    if path.resolve() not in before_files:
                        path.unlink(missing_ok=True)
            except OSError:
                pass
        # Prune newly created directories that are now empty, deepest first.
        dirs = [d for d in self.directory.rglob("*") if d.is_dir()]
        for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
            try:
                if d.resolve() not in before_dirs:
                    d.rmdir()
            except OSError:
                pass

    @staticmethod
    def _restore(moved, backup_dir):
        """Put the old files back, replacing partial new ones. Return whether all came back."""
        restored = True
        for file, backup in reversed(moved):
            try:
                file.parent.mkdir(parents=True, exist_ok=True)
                _retry(backup.replace, file)
            except OSError:
                restored = False
        if restored:
            shutil.rmtree(backup_dir, ignore_errors=True)
        return restored
