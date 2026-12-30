"""The jobs table in SQLite. It holds everything needed to continue after a restart."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields
from enum import StrEnum
from pathlib import Path

import aiosqlite


class Action(StrEnum):
    NONE = "none"
    MOVE = "move"
    COPY = "copy"


class State(StrEnum):
    DOWNLOADING = "downloading"
    TRANSFERRING = "transferring"  # being moved or copied
    DONE = "done"
    FAILED = "failed"


class Step(StrEnum):
    """Where a move or copy is. See transfer.py."""

    RENAME = "rename"
    COPY = "copy"
    PUBLISH = "publish"
    CLEANUP = "cleanup"


@dataclass
class Job:
    id: int
    info_hash: str
    name: str
    size: int | None  # unknown until a magnet link has its details
    top: str | None  # the file or folder in the download folder; None until it is claimed
    action: Action
    destination: str | None  # a name from the config
    state: State
    step: Step | None  # set once a move or copy has started, and kept if it fails
    copy_file: int  # files before this one are safely copied ...
    copy_offset: int  # ... and so many bytes of this one
    seed: bool  # false once seeding was stopped
    error: str | None
    added_at: float
    finished_at: float | None
    show: str | None  # for a destination with series: only set if the user corrected it
    season: int | None  # the same
    plan: str | None  # where each file goes, from the moment the first one can be moved
    result: str | None  # what was done, in words

    def __post_init__(self) -> None:
        self.action = Action(self.action)
        self.state = State(self.state)
        self.step = Step(self.step) if self.step else None
        self.seed = bool(self.seed)


@dataclass
class Translation:
    """One subtitle to translate. The queue goes by id."""

    id: int
    title: str  # the torrent it came from
    video: str
    track: str  # see subtitles.Track
    source: str | None  # languages; None if it is not known
    target: str
    state: str  # waiting, done or failed. That it is running is only known in memory
    error: str | None
    output: str | None  # the finished file
    model: str | None
    remark: str | None
    seconds: float  # spent on it so far
    finished_at: float | None


_TRANSLATION = ", ".join(field.name for field in fields(Translation))
_COLUMNS = ", ".join(field.name for field in fields(Job))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    info_hash   TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    size        INTEGER,
    top         TEXT,
    action      TEXT NOT NULL,
    destination TEXT,
    state       TEXT NOT NULL,
    step        TEXT,
    copy_file   INTEGER NOT NULL DEFAULT 0,
    copy_offset INTEGER NOT NULL DEFAULT 0,
    seed        INTEGER NOT NULL DEFAULT 1,
    error       TEXT,
    added_at    REAL NOT NULL,
    finished_at REAL,
    resume_data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS run (
    id     INTEGER PRIMARY KEY CHECK (id = 1),
    closed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS translations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    video       TEXT NOT NULL,
    track       TEXT NOT NULL,
    source      TEXT,
    target      TEXT NOT NULL,
    state       TEXT NOT NULL,
    error       TEXT,
    output      TEXT,
    model       TEXT,
    remark      TEXT,
    seconds     REAL NOT NULL DEFAULT 0,
    finished_at REAL,
    saved       TEXT
);
CREATE TABLE IF NOT EXISTS notes (
    subject TEXT PRIMARY KEY,
    text    TEXT NOT NULL
);
INSERT OR IGNORE INTO run (id, closed) VALUES (1, 1);
"""

_ADDED_LATER = {"show": "TEXT", "season": "INTEGER", "plan": "TEXT", "result": "TEXT"}


class AlreadyListed(Exception):
    """The torrent is already in the table."""


class Database:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    @classmethod
    @asynccontextmanager
    async def open(cls, file: Path) -> AsyncIterator[Database]:
        # The connection has its own thread, and the app cannot end before that is closed.
        # isolation_level=None: every statement is its own transaction.
        async with aiosqlite.connect(file, isolation_level=None) as connection:
            await connection.execute("PRAGMA journal_mode = WAL")
            # The steps of a move rely on being on disk before the files are touched.
            await connection.execute("PRAGMA synchronous = FULL")
            await connection.executescript(_SCHEMA)
            async with connection.execute("SELECT name FROM pragma_table_info('jobs')") as rows:
                existing = {name async for (name,) in rows}
            for column, kind in _ADDED_LATER.items():
                if column not in existing:
                    await connection.execute(f"ALTER TABLE jobs ADD COLUMN {column} {kind}")
            yield cls(connection)

    async def jobs(self) -> list[Job]:
        async with self._connection.execute(f"SELECT {_COLUMNS} FROM jobs ORDER BY id") as rows:
            return [Job(*row) async for row in rows]

    async def insert(
        self,
        *,
        info_hash: str,
        name: str,
        size: int | None,
        action: Action,
        destination: str | None,
        resume_data: bytes,
    ) -> Job:
        values = (
            info_hash, name, size, action, destination, State.DOWNLOADING, time.time(), resume_data,
        )  # fmt: skip
        try:
            async with self._connection.execute(
                "INSERT INTO jobs"
                " (info_hash, name, size, action, destination, state, added_at, resume_data)"
                f" VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING {_COLUMNS}",
                values,
            ) as rows:
                return Job(*await rows.fetchone())
        except aiosqlite.IntegrityError:
            raise AlreadyListed from None

    async def update(self, job: Job, **changes) -> None:
        """Save the changes and only then apply them to the job in memory."""
        assignments = ", ".join(f"{column} = ?" for column in changes)
        await self._connection.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?", (*changes.values(), job.id)
        )
        for column, value in changes.items():
            if column != "resume_data":  # big, and rarely needed: it stays in the database
                setattr(job, column, value)

    async def resume_data(self, job: Job) -> bytes:
        async with self._connection.execute(
            "SELECT resume_data FROM jobs WHERE id = ?", (job.id,)
        ) as rows:
            return (await rows.fetchone())[0]

    async def delete(self, job: Job) -> None:
        await self._connection.execute("DELETE FROM jobs WHERE id = ?", (job.id,))

    # Translations. "saved" is the unfinished work, which is big and stays in the database.

    async def translations(self) -> list[Translation]:
        async with self._connection.execute(
            f"SELECT {_TRANSLATION} FROM translations ORDER BY id"
        ) as rows:
            return [Translation(*row) async for row in rows]

    async def insert_translation(
        self, *, title: str, video: str, track: str, source: str | None, target: str
    ) -> Translation:
        async with self._connection.execute(
            "INSERT INTO translations (title, video, track, source, target, state)"
            f" VALUES (?, ?, ?, ?, ?, 'waiting') RETURNING {_TRANSLATION}",
            (title, video, track, source, target),
        ) as rows:
            return Translation(*await rows.fetchone())

    async def update_translation(self, item: Translation, **changes) -> None:
        assignments = ", ".join(f"{column} = ?" for column in changes)
        await self._connection.execute(
            f"UPDATE translations SET {assignments} WHERE id = ?", (*changes.values(), item.id)
        )
        for column, value in changes.items():
            if column != "saved":
                setattr(item, column, value)

    async def saved_translation(self, item: Translation) -> str | None:
        async with self._connection.execute(
            "SELECT saved FROM translations WHERE id = ?", (item.id,)
        ) as rows:
            return (await rows.fetchone())[0]

    async def delete_translation(self, item: Translation) -> None:
        await self._connection.execute("DELETE FROM translations WHERE id = ?", (item.id,))

    async def notes(self, subject: str) -> str:
        async with self._connection.execute(
            "SELECT text FROM notes WHERE subject = ?", (subject,)
        ) as rows:
            row = await rows.fetchone()
            return row[0] if row else ""

    async def save_notes(self, subject: str, text: str) -> None:
        await self._connection.execute(
            "INSERT INTO notes VALUES (?, ?) ON CONFLICT DO UPDATE SET text = excluded.text",
            (subject, text),
        )

    async def begin_run(self) -> bool:
        """Returns whether the previous run was closed normally, and marks this one as open."""
        async with self._connection.execute("SELECT closed FROM run") as rows:
            closed = bool((await rows.fetchone())[0])
        await self._connection.execute("UPDATE run SET closed = 0")
        return closed

    async def end_run(self) -> None:
        await self._connection.execute("UPDATE run SET closed = 1")
