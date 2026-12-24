"""The files of a torrent on disk."""

from __future__ import annotations

import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Contents:
    """What a torrent contains. Paths are relative to the folder it is stored in."""

    top: str  # the single file, or the folder that holds everything
    files: tuple[tuple[str, int], ...]  # path and size

    @property
    def size(self) -> int:
        return sum(size for _, size in self.files)

    def first_missing(self, root: Path) -> str | None:
        """The first file that is not there or does not have its full size."""
        for path, size in self.files:
            try:
                if (root / path).stat().st_size != size:
                    return path
            except OSError:
                return path
        return None

    def sync(self, root: Path, *, partial: bool = False) -> None:
        """Return once every file is really on the disk and would survive a power cut.

        partial is for an unfinished download, where some files may not exist yet.
        """
        for path, _ in self.files:
            try:
                sync_file(root / path)
            except FileNotFoundError:
                if not partial:
                    raise
        for folder in self._folders(root):
            sync_folder(folder)
        sync_folder(root)

    def delete(self, root: Path) -> None:
        """Delete the files of the torrent, and its folders if nothing else is in them."""
        for path, _ in self.files:
            (root / path).unlink(missing_ok=True)
        for folder in self._folders(root):
            with suppress(OSError):  # something else is in there, so it stays
                folder.rmdir()

    def _folders(self, root: Path) -> list[Path]:
        """All folders of the torrent, the deepest first."""
        folders = {parent for path, _ in self.files for parent in Path(path).parents}
        folders.discard(Path("."))
        return [root / f for f in sorted(folders, key=lambda f: len(f.parts), reverse=True)]


def holds_data(path: Path) -> bool:
    """Whether path is a file, or a folder with a file in it, that is not empty.

    libtorrent creates a torrent's empty files right away, so just existing means nothing.
    """
    if path.is_dir():
        return any(
            os.path.getsize(os.path.join(folder, name)) > 0
            for folder, _, names in os.walk(path)
            for name in names
            if os.path.exists(os.path.join(folder, name))
        )
    return path.exists() and path.stat().st_size > 0


def sync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sync_folder(path: Path) -> None:
    """Make renames and new names in a folder permanent. Not every network drive can do it."""
    with suppress(OSError):
        sync_file(path)
