"""Moves or copies a finished download into its destination.

Every step is saved before it is carried out. After a crash the same step can simply be run
again, because each one first looks at how far it got:

    rename   (move) rename the download straight into the destination, if it is the same disk
    copy     copy everything into a hidden folder in the destination
    publish  rename the finished copy to its real name
    cleanup  (move) delete the original

The hidden folder means Jellyfin never sees half a film: it skips names starting with a dot.
Rename and publish are separate steps so that, after a crash, "our file is already there" can
be told apart from "somebody else's file has that name".
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

from .db import Step
from .files import Contents, sync_file, sync_folder
from .series import Plan

log = logging.getLogger(__name__)

CHUNK = 8 * 1024 * 1024
SAVE_EVERY = 128 * 1024 * 1024


class TransferError(Exception):
    """Why a move or copy failed, in words for the user."""


class Interrupted(Exception):
    """The app is closing. The position is saved and the copy continues on the next start."""


class DestinationLocks:
    """One pair per destination folder."""

    def __init__(self) -> None:
        self.copying = asyncio.Lock()  # held for a whole copy: one at a time is fastest
        self.naming = asyncio.Lock()  # held while checking that a name is free and taking it


class Transfer:
    def __init__(
        self,
        contents: Contents,
        *,
        source: Path,
        destination: Path,
        staging: Path,
        move: bool,
        step: Step,
        file: int,
        offset: int,
        save: Callable[[Step, int, int], Awaitable[None]],
        locks: DestinationLocks,
        closing: asyncio.Event,
    ) -> None:
        self.contents = contents
        self.source = source
        self.destination = destination
        self.staging = staging
        self.move = move
        self.step: Step | None = step
        self.file = file
        self.offset = offset
        self.activity = "waiting"  # shown in the page
        self.done = 0
        self.total = contents.size
        self._save = save
        self._locks = locks
        self._closing = closing
        self._not_synced: list[Path] = []
        self._not_saved = 0
        self._buffer = bytearray(CHUNK)

    async def run(self) -> None:
        steps = {
            Step.RENAME: self._rename,
            Step.COPY: self._copy,
            Step.PUBLISH: self._publish,
            Step.CLEANUP: self._cleanup,
        }
        while self.step:
            if self._closing.is_set():
                raise Interrupted
            await self._require_destination()
            await steps[self.step]()

    async def _require_destination(self) -> None:
        if not await asyncio.to_thread(self.destination.is_dir):
            raise TransferError(
                f"The folder {self.destination} does not exist. Is the disk mounted?"
            )

    async def _go_to(self, step: Step) -> None:
        self.file = self.offset = 0
        await self._save(step, 0, 0)
        self.step = step

    # rename

    async def _rename(self) -> None:
        self.activity = "finishing"
        async with self._locks.naming:
            renamed = await asyncio.to_thread(self._try_rename)
        if renamed:
            self.step = None
        else:
            await self._go_to(Step.COPY)

    def _try_rename(self) -> bool:
        original = self.source / self.contents.top
        target = self.destination / self.contents.top
        if not os.path.lexists(original):
            if not self.contents.first_missing(self.destination):
                return True  # done just before the app was stopped
            raise TransferError("The downloaded files are gone")
        self._require_free_name(target)
        try:
            os.rename(original, target)
        except OSError as error:
            if error.errno == errno.EXDEV:
                return False  # another disk, so it has to be copied
            raise
        sync_folder(self.destination)
        sync_folder(self.source)
        return True

    # copy

    async def _copy(self) -> None:
        self.activity = "waiting"
        async with self._locks.copying:
            if self._closing.is_set():
                raise Interrupted
            await asyncio.to_thread(self._prepare_copy)
            self.activity = "copying"
            for index in range(self.file, len(self.contents.files)):
                await self._copy_file(index, self.offset if index == self.file else 0)
            # From here on the copy counts as complete, and a move will delete the original.
            await asyncio.to_thread(self._sync_copy)
        await self._go_to(Step.PUBLISH)

    def _sync_copy(self) -> None:
        self.contents.sync(self.staging)

    def _check_before_copy(self) -> str | None:
        """Returns the first file that cannot be copied because it is not there."""
        self._require_free_name(self.destination / self.contents.top)
        return self.contents.first_missing(self.source)

    def _prepare_copy(self) -> None:
        if missing := self._check_before_copy():
            raise TransferError(f"The downloaded file {missing} is missing or incomplete")
        self.file, self.offset = self._usable_position()
        self.done = sum(size for _, size in self.contents.files[: self.file]) + self.offset
        needed, free = self.total - self.done, shutil.disk_usage(self.destination).free
        if needed > free:
            raise TransferError(
                f"Not enough space in {self.destination}:"
                f" {_gigabytes(needed)} needed, {_gigabytes(free)} free"
            )
        if self.done:
            log.info(
                "%s: %d%% was already copied", self.contents.top, 100 * self.done // self.total
            )
        self.staging.mkdir(exist_ok=True)

    def _usable_position(self) -> tuple[int, int]:
        """The saved position, or an earlier one if part of the copy is no longer there."""
        for index, (path, size) in enumerate(self.contents.files[: self.file + 1]):
            try:
                copied = (self.staging / path).stat().st_size
            except OSError:
                return index, 0
            if index == self.file:
                return index, self.offset if copied >= self.offset else 0
            if copied != size:
                return index, 0
        return self.file, 0

    async def _copy_file(self, index: int, offset: int) -> None:
        path, size = self.contents.files[index]
        original, copy = self.source / path, self.staging / path
        reader, writer = await asyncio.to_thread(_open_both, original, copy, offset)
        try:
            while offset < size:
                count = await asyncio.to_thread(self._copy_chunk, reader, writer)
                if not count:
                    raise TransferError(f"The downloaded file {path} is incomplete")
                offset += count
                self.done += count
                self._not_saved += count
                if self._closing.is_set() or self._not_saved >= SAVE_EVERY:
                    await asyncio.to_thread(writer.flush)
                    self._not_synced.append(copy)
                    await self._save_position(index, offset)
                    if self._closing.is_set():
                        raise Interrupted
        finally:
            await asyncio.to_thread(_close_both, reader, writer)
        self._not_synced.append(copy)
        await asyncio.to_thread(_keep_date, original, copy)

    def _copy_chunk(self, reader: BinaryIO, writer: BinaryIO) -> int:
        count = reader.readinto(self._buffer)
        writer.write(memoryview(self._buffer)[:count])
        return count

    async def _save_position(self, file: int, offset: int) -> None:
        """Save how far the copy is, after making sure that all of it is really on the disk."""
        for path in self._not_synced:
            await asyncio.to_thread(sync_file, path)
        self._not_synced.clear()
        self._not_saved = 0
        await self._save(Step.COPY, file, offset)

    # publish

    async def _publish(self) -> None:
        self.activity = "finishing"
        async with self._locks.naming:
            published = await asyncio.to_thread(self._try_publish)
        if not published:
            await self._go_to(Step.COPY)
        elif self.move:
            await self._go_to(Step.CLEANUP)
        else:
            self.step = None

    def _try_publish(self) -> bool:
        copy = self.staging / self.contents.top
        target = self.destination / self.contents.top
        if os.path.lexists(copy):
            self._require_free_name(target)
            os.rename(copy, target)
            sync_folder(self.destination)
        elif self.contents.first_missing(self.destination):
            return False  # somebody deleted the copy
        shutil.rmtree(self.staging, ignore_errors=True)
        return True

    # cleanup

    async def _cleanup(self) -> None:
        self.activity = "finishing"
        await asyncio.to_thread(self._delete_original)
        self.step = None

    def _delete_original(self) -> None:
        # A last look before anything is deleted.
        if missing := self.contents.first_missing(self.destination):
            raise TransferError(
                f"The original was kept, because {missing} in {self.destination}"
                " is missing or incomplete"
            )
        self.contents.delete(self.source)

    def _require_free_name(self, target: Path) -> None:
        if os.path.lexists(target):
            raise TransferError(f"“{target.name}” already exists in {target.parent}")


class SeriesTransfer(Transfer):
    """Sorts episodes into the folders of their show, one file at a time.

    The steps are the same, but each of them can be interrupted halfway through the files. The
    plan is saved before the first file is touched. From then on, a file that is complete in the
    library and gone from where it came from was placed by us.
    """

    def __init__(
        self,
        contents: Contents,
        *,
        plan: Plan | None,
        make_plan: Callable[[], Plan],
        save_plan: Callable[[Plan, Step], Awaitable[None]],
        locks: DestinationLocks,
        **rest,
    ) -> None:
        super().__init__(contents, locks=DestinationLocks(), **rest)
        self.plan = plan
        self._everything = contents
        self._make_plan = make_plan
        self._save_plan = save_plan
        # Held from planning to the end: two torrents can contain the same episode.
        self._turn = locks.copying

    async def run(self) -> None:
        async with self._turn:
            if self._closing.is_set():
                raise Interrupted
            await self._require_destination()
            if not await asyncio.to_thread(self._is_under_way):
                await self._plan_again()
            self.contents = Contents(
                self._everything.top, tuple((path, size) for path, size, _ in self.plan.files)
            )
            self.total = self.contents.size
            self._targets = {path: self.destination / to for path, _, to in self.plan.files}
            await super().run()

    def _is_under_way(self) -> bool:
        return self.plan is not None and (
            self.step == Step.CLEANUP
            or files_placed(self.plan, self.step, self.source, self.staging, self.destination)
        )

    async def _plan_again(self) -> None:
        """The library may have changed since the last attempt."""
        plan = await asyncio.to_thread(self._make_plan)
        if plan != self.plan:
            self.plan = plan
            self.step = Step.RENAME if self.move else Step.COPY
            self.file = self.offset = 0
            await self._save_plan(plan, self.step)

    def _is_placed(self, path: str, size: int) -> bool:
        return _is_complete(self._targets[path], size)

    def _put(self, original: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(original, target)

    def _sync_library(self) -> None:
        for folder in {folder for t in self._targets.values() for folder in t.parents[:2]}:
            sync_folder(folder)
        sync_folder(self.destination)

    async def _rename(self) -> None:
        self.activity = "finishing"
        renamed = await asyncio.to_thread(self._try_rename)
        await self._go_to(Step.CLEANUP if renamed else Step.COPY)

    def _try_rename(self) -> bool:
        waiting = []
        for path, size in self.contents.files:
            if os.path.lexists(self.source / path):
                self._require_free_name(self._targets[path])
                waiting.append(path)
            elif not self._is_placed(path, size):
                raise TransferError(f"The downloaded file {path} is gone")
        for path in waiting:
            try:
                self._put(self.source / path, self._targets[path])
            except OSError as error:
                if error.errno == errno.EXDEV:
                    return False
                raise
        self._sync_library()
        return True

    def _check_before_copy(self) -> str | None:
        for path, size in self.contents.files:
            if self._is_placed(path, size):
                continue
            self._require_free_name(self._targets[path])
            if not _is_complete(self.source / path, size):
                return path
        return None

    async def _copy_file(self, index: int, offset: int) -> None:
        path, size = self.contents.files[index]
        if await asyncio.to_thread(self._is_placed, path, size):
            self.done += size - offset
        else:
            await super()._copy_file(index, offset)

    def _sync_copy(self) -> None:
        self.contents.sync(self.staging, partial=True)  # publishing notices if one is missing

    def _try_publish(self) -> bool:
        waiting = []
        for path, size in self.contents.files:
            if os.path.lexists(self.staging / path):
                self._require_free_name(self._targets[path])
                waiting.append(path)
            elif not self._is_placed(path, size):
                return False  # somebody deleted the copy
        for path in waiting:
            self._put(self.staging / path, self._targets[path])
        self._sync_library()
        shutil.rmtree(self.staging, ignore_errors=True)
        return True

    def _delete_original(self) -> None:
        for path, size in self.contents.files:
            if not self._is_placed(path, size):
                raise TransferError(
                    f"The original was kept, because {self._targets[path]} is missing or incomplete"
                )
        moved = {path for path, _ in self.contents.files}
        for path, _ in self._everything.files:
            if path not in moved and os.path.lexists(self.source / path):
                log.info("%s: not needed, deleted from the downloads: %s", self.plan.show, path)
        self._everything.delete(self.source)


def files_placed(plan: Plan, step: Step, source: Path, staging: Path, destination: Path) -> bool:
    """Whether an earlier attempt already put some of the files in the library."""
    origin = staging if step == Step.PUBLISH else source
    return any(
        not os.path.lexists(origin / path) and _is_complete(destination / target, size)
        for path, size, target in plan.files
    )


def _is_complete(path: Path, size: int) -> bool:
    try:
        return path.stat().st_size == size
    except OSError:
        return False


def _open_both(original: Path, copy: Path, offset: int) -> tuple[BinaryIO, BinaryIO]:
    copy.parent.mkdir(parents=True, exist_ok=True)
    reader = original.open("rb", buffering=0)
    try:
        writer = copy.open("r+b" if offset else "wb")
        reader.seek(offset)
        writer.truncate(offset)
        writer.seek(offset)
    except BaseException:
        reader.close()
        raise
    return reader, writer


def _close_both(reader: BinaryIO, writer: BinaryIO) -> None:
    reader.close()
    writer.close()


def _keep_date(original: Path, copy: Path) -> None:
    with suppress(OSError):  # not every network drive allows it, and it does not matter much
        status = original.stat()
        os.utime(copy, ns=(status.st_atime_ns, status.st_mtime_ns))


def _gigabytes(size: int) -> str:
    return f"{size / 1e9:.1f} GB"
