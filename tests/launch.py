"""Starts the real app, with the faults that a test asks for through the environment.

SLOW_COPY=seconds    wait this long after every copied chunk, and save the position often
DIE_AFTER=method     kill the process right after this method of Transfer, like a power cut
"""

import os
import signal
import time

from jellyfin_torrent_manager import transfer
from jellyfin_torrent_manager.__main__ import main


def after(name: str, action) -> None:
    real = getattr(transfer.Transfer, name)

    def wrapped(*args):
        result = real(*args)
        action()
        return result

    setattr(transfer.Transfer, name, wrapped)


if delay := os.environ.get("SLOW_COPY"):
    transfer.CHUNK = 1024 * 1024
    transfer.SAVE_EVERY = 4 * 1024 * 1024
    after("_copy_chunk", lambda: time.sleep(float(delay)))
if method := os.environ.get("DIE_AFTER"):
    after(method, lambda: os.kill(os.getpid(), signal.SIGKILL))

main()
