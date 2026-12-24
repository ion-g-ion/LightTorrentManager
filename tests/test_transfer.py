from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest
from swarm import hash_tree

from jellyfin_torrent_manager import transfer as module
from jellyfin_torrent_manager.db import Step
from jellyfin_torrent_manager.files import Contents
from jellyfin_torrent_manager.transfer import (
    DestinationLocks,
    Interrupted,
    Transfer,
    TransferError,
)

KB = 1024


class Case:
    """A finished download, a destination, and the position a real app would keep in SQLite."""

    def __init__(self, source: Path, destination: Path, move: bool) -> None:
        self.source, self.destination, self.move = source, destination, move
        files = {"Show/a.mkv": 700 * KB, "Show/empty.nfo": 0, "Show/subs/b.srt": 90 * KB}
        for path, size in files.items():
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            (source / path).write_bytes(os.urandom(size))
        self.contents = Contents("Show", tuple(files.items()))
        self.hashes = hash_tree(source, "Show")
        self.staging = destination / ".partial-test"
        self.saved = (Step.RENAME if move else Step.COPY, 0, 0)
        self.history: list[tuple[Step, int, int]] = []
        self.closing = asyncio.Event()

    def transfer(self) -> Transfer:
        step, file, offset = self.saved
        return Transfer(
            self.contents,
            source=self.source,
            destination=self.destination,
            staging=self.staging,
            move=self.move,
            step=step,
            file=file,
            offset=offset,
            save=self.save,
            locks=DestinationLocks(),
            closing=self.closing,
        )

    async def save(self, *position) -> None:
        self.saved = position
        self.history.append(position)

    def check_finished(self) -> None:
        assert hash_tree(self.destination, "Show") == self.hashes
        assert not self.staging.exists()
        assert (self.source / "Show").exists() != self.move
        if not self.move:
            assert hash_tree(self.source, "Show") == self.hashes


@pytest.fixture(autouse=True)
def small_steps(monkeypatch):
    monkeypatch.setattr(module, "CHUNK", 64 * KB)
    monkeypatch.setattr(module, "SAVE_EVERY", 256 * KB)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    (tmp_path / "downloads").mkdir()
    return tmp_path / "downloads"


@pytest.fixture
def same_disk(tmp_path: Path) -> Path:
    (tmp_path / "library").mkdir()
    return tmp_path / "library"


@pytest.mark.parametrize("move", [True, False])
def test_other_disk(source, other_disk, move):
    case = Case(source, other_disk, move)
    asyncio.run(case.transfer().run())
    case.check_finished()


def test_move_on_the_same_disk_is_a_rename(source, same_disk):
    case = Case(source, same_disk, move=True)
    before = (source / "Show/a.mkv").stat().st_ino
    asyncio.run(case.transfer().run())
    case.check_finished()
    assert (same_disk / "Show/a.mkv").stat().st_ino == before
    assert case.history == []


def test_copy_on_the_same_disk(source, same_disk):
    case = Case(source, same_disk, move=False)
    asyncio.run(case.transfer().run())
    case.check_finished()


@pytest.mark.parametrize("move", [True, False])
def test_never_overwrites(source, same_disk, move):
    case = Case(source, same_disk, move)
    (same_disk / "Show").mkdir()
    (same_disk / "Show/mine.txt").write_text("keep me")
    with pytest.raises(TransferError, match="already exists"):
        asyncio.run(case.transfer().run())
    assert [p.name for p in (same_disk / "Show").iterdir()] == ["mine.txt"]
    assert hash_tree(source, "Show") == case.hashes


def test_the_same_name_is_not_enough_to_call_it_moved(source, same_disk):
    case = Case(source, same_disk, move=True)
    shutil.rmtree(source / "Show")  # by hand, while something else has its name over there
    (same_disk / "Show").mkdir()
    with pytest.raises(TransferError, match="are gone"):
        asyncio.run(case.transfer().run())


@pytest.mark.parametrize("move", [True, False])
def test_the_same_name_is_not_enough_to_call_it_copied(source, same_disk, move):
    case = Case(source, same_disk, move)
    case.saved = (Step.PUBLISH, 0, 0)  # but the finished copy was deleted by hand
    (same_disk / "Show").mkdir()
    with pytest.raises(TransferError, match="already exists"):
        asyncio.run(case.transfer().run())
    assert hash_tree(source, "Show") == case.hashes


def test_missing_destination(source, tmp_path):
    case = Case(source, tmp_path / "not-mounted", move=True)
    with pytest.raises(TransferError, match="does not exist"):
        asyncio.run(case.transfer().run())
    assert not (tmp_path / "not-mounted").exists()
    assert hash_tree(source, "Show") == case.hashes


def test_not_enough_space(source, other_disk, monkeypatch):
    case = Case(source, other_disk, move=True)
    usage = shutil.disk_usage(other_disk)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _: usage._replace(free=1000))
    with pytest.raises(TransferError, match="Not enough space"):
        asyncio.run(case.transfer().run())
    assert hash_tree(source, "Show") == case.hashes
    assert not case.staging.exists()


def test_other_files_in_the_folder_are_not_deleted(source, other_disk):
    case = Case(source, other_disk, move=True)
    (source / "Show/notes.txt").write_text("mine")
    asyncio.run(case.transfer().run())
    assert hash_tree(other_disk, "Show") == case.hashes
    assert [str(p.relative_to(source)) for p in source.rglob("*") if p.is_file()] == [
        "Show/notes.txt"
    ]


def test_original_is_kept_if_the_copy_is_damaged_before_the_cleanup(source, other_disk):
    case = Case(source, other_disk, move=True)

    async def save(*position):
        await case.save(*position)
        if position[0] == Step.CLEANUP:
            (other_disk / "Show/a.mkv").write_bytes(b"short")

    broken = case.transfer()
    broken._save = save
    with pytest.raises(TransferError, match="original was kept"):
        asyncio.run(broken.run())
    assert hash_tree(source, "Show") == case.hashes


def test_closing_saves_the_position_and_continues_there(source, other_disk, monkeypatch):
    case = Case(source, other_disk, move=False)
    chunks = []
    real = Transfer._copy_chunk

    def count(self, reader, writer):
        chunks.append(1)
        if len(chunks) == 3:
            case.closing.set()
        return real(self, reader, writer)

    monkeypatch.setattr(Transfer, "_copy_chunk", count)

    async def first_run():
        with pytest.raises(Interrupted):
            await case.transfer().run()

    asyncio.run(first_run())
    assert case.saved == (Step.COPY, 0, 3 * 64 * KB)
    assert not (other_disk / "Show").exists()

    case.closing = asyncio.Event()
    asyncio.run(case.transfer().run())
    case.check_finished()
    whole = 11 + 2  # 700 KB and 90 KB in chunks of 64 KB: nothing was copied twice
    assert len(chunks) == whole


@pytest.mark.parametrize("damage", ["gone", "short"])
def test_continues_when_part_of_the_copy_was_removed(source, other_disk, damage):
    case = Case(source, other_disk, move=True)
    case.saved = (Step.COPY, 2, 64 * KB)  # inside the last file, the first two are done
    shutil.copytree(source / "Show", case.staging / "Show")
    if damage == "gone":
        (case.staging / "Show/a.mkv").unlink()
    else:
        os.truncate(case.staging / "Show/a.mkv", 10)
    asyncio.run(case.transfer().run())
    case.check_finished()


class Crash(BaseException):
    """Stands in for a power cut."""


def crash_at(monkeypatch, case: Case, moment: int) -> list[str]:
    """Make the given operation the last one that happens. Returns the operations so far."""
    done: list[str] = []

    def step(name: str) -> None:
        if len(done) >= moment:
            raise Crash
        done.append(name)

    def wrap(owner, name: str) -> None:
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            step(f"before {name}")
            result = real(*args, **kwargs)
            step(f"after {name}")
            return result

        monkeypatch.setattr(owner, name, wrapped)

    wrap(module.os, "rename")
    wrap(module.shutil, "rmtree")
    wrap(Path, "unlink")
    wrap(Path, "rmdir")
    wrap(Transfer, "_copy_chunk")

    async def save(*position):
        step("before save")
        await case.save(*position)
        step(f"after save {position}")

    case_transfer = case.transfer
    monkeypatch.setattr(case, "transfer", lambda: _with_save(case_transfer(), save))
    return done


def _with_save(transfer: Transfer, save) -> Transfer:
    transfer._save = save
    return transfer


def lose_unsaved_writes(case: Case) -> None:
    """After a power cut, whatever was written since the last saved position is garbage."""
    step, file, offset = case.saved
    if step != Step.COPY:
        return
    for index, (path, size) in enumerate(case.contents.files):
        copy = case.staging / path
        if index < file or not copy.exists():
            continue
        safe = copy.read_bytes()[:offset] if index == file else b""
        copy.write_bytes(safe + b"\0" * (size - len(safe)))


@pytest.mark.parametrize("move", [True, False])
@pytest.mark.parametrize("disk", ["same_disk", "other_disk"])
def test_crash_at_every_moment(tmp_path, source, request, move, disk):
    destination = request.getfixturevalue(disk)
    moment = 0
    while True:
        for folder in (source, destination):
            shutil.rmtree(folder)
            folder.mkdir()
        case = Case(source, destination, move)
        with pytest.MonkeyPatch.context() as patch:
            done = crash_at(patch, case, moment)
            try:
                asyncio.run(case.transfer().run())
                crashed = False
            except Crash:
                crashed = True
        if not crashed:
            break
        lose_unsaved_writes(case)
        asyncio.run(case.transfer().run())
        try:
            case.check_finished()
        except AssertionError as error:
            raise AssertionError(f"wrong result after a crash at: {done[-1:]}") from error
        moment += 1
    case.check_finished()
    if move and disk == "same_disk":
        assert done == ["before rename", "after rename"]
    else:
        assert moment > 30
