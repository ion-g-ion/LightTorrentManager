"""Logging to the console, to a file, and live to the web page."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

HISTORY = 500  # lines kept for a page that opens the log
MAX_FILE_BYTES = 5_000_000
OLD_FILES = 3

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_LINE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ([A-Z]+) +(.*)")


class _Formatter(logging.Formatter):
    """Keeps each message on one line, so a torrent's name cannot fake log entries."""

    def __init__(self, layout: str) -> None:
        super().__init__(layout, datefmt="%Y-%m-%d %H:%M:%S")

    def formatMessage(self, record: logging.LogRecord) -> str:
        if not record.name.startswith("uvicorn."):  # its error reports have many lines
            record.message = _CONTROL.sub(" ", record.message)
        return super().formatMessage(record)


class LiveLog(logging.Handler):
    """Remembers the last lines and passes new ones on to every open log view."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(_Formatter("%(message)s"))
        self._time = logging.Formatter(datefmt="%Y-%m-%d %H:%M:%S")
        self._history: deque[dict[str, str]] = deque(maxlen=HISTORY)
        self._viewers: dict[asyncio.Queue, asyncio.AbstractEventLoop] = {}

    def load(self, file: Path) -> None:
        """Start with the end of the log file, so the view also covers earlier runs."""
        try:
            lines = file.read_text("utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return
        for line in lines[-HISTORY:]:
            if match := _LINE.fullmatch(line):
                time, level, text = match.groups()
                self._history.append({"time": time, "level": level, "text": text})
            elif self._history:  # the rest of an error report
                self._history[-1]["text"] += "\n" + line

    def emit(self, record: logging.LogRecord) -> None:
        # Log calls come from any thread. The base class holds the handler's lock around emit.
        try:
            entry = {
                "time": self._time.formatTime(record, self._time.datefmt),
                "level": record.levelname,
                "text": self.format(record),
            }
            self._history.append(entry)
            for queue, loop in self._viewers.items():
                loop.call_soon_threadsafe(_offer, queue, entry)
        except Exception:
            self.handleError(record)

    @contextmanager
    def watch(self) -> Iterator[tuple[list[dict[str, str]], asyncio.Queue]]:
        """Gives the lines so far and a queue with the ones that follow, without a gap."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        with self.lock:
            history = list(self._history)
            self._viewers[queue] = asyncio.get_running_loop()
        try:
            yield history, queue
        finally:
            with self.lock:
                del self._viewers[queue]


def _offer(queue: asyncio.Queue, entry: dict[str, str]) -> None:
    if not queue.full():  # a browser that stopped reading misses lines, nobody else is held up
        queue.put_nowait(entry)


def set_up_logging(folder: Path) -> LiveLog:
    file = folder / "app.log"
    live = LiveLog()
    live.load(file)

    layout = _Formatter("%(asctime)s %(levelname)-7s %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(layout)
    on_disk = RotatingFileHandler(
        file, maxBytes=MAX_FILE_BYTES, backupCount=OLD_FILES, encoding="utf-8"
    )
    on_disk.setFormatter(layout)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers = [console, on_disk, live]
    # Opened and closed connections are noise here, real problems are not.
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
    return live
