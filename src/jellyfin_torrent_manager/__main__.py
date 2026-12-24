"""Starts the app."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path
from types import FrameType
from typing import IO

import uvicorn

from .config import Config, ConfigError, load_config
from .logs import set_up_logging
from .web import create_app

log = logging.getLogger(__name__)


class _Server(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)  # ends the app if the port is taken
        log.info("Ready on port %s", self.config.port)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # uvicorn takes a second Ctrl-C as "do not wait for the app", which would lose progress.
        if not self.should_exit:
            super().handle_exit(sig, frame)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="jellyfin-torrent-manager",
        description="Downloads torrents and then moves or copies them to preset folders.",
    )
    parser.add_argument(
        "--config", type=Path, default=Path("config.toml"), help="default: config.toml"
    )
    try:
        config = load_config(parser.parse_args().config)
        lock = _prepare_folders(config)
    except ConfigError as error:
        sys.exit(str(error))

    with lock:  # held until the app ends
        live_log = set_up_logging(config.data_dir)
        server = _Server(
            uvicorn.Config(
                create_app(config, live_log),
                host=config.host,
                port=config.port,
                log_config=None,  # everything goes to our own log
                access_log=False,
                # Open pages keep a connection. Do not wait long for them when closing.
                timeout_graceful_shutdown=3,
            )
        )
        with suppress(KeyboardInterrupt):  # Ctrl-C comes back here once everything is closed
            server.run()


def _prepare_folders(config: Config) -> IO[str]:
    # Never create the download folder: if it is missing, a disk is probably not mounted.
    if not os.access(config.download_dir, os.W_OK | os.X_OK) or not config.download_dir.is_dir():
        raise ConfigError(
            f"The download_dir {config.download_dir} does not exist or cannot be written to."
            " Create it, or change it in the config"
        )
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
        lock = (config.data_dir / "app.lock").open("w")
    except OSError as error:
        raise ConfigError(f"Cannot use the data_dir {config.data_dir}: {error.strerror}") from None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ConfigError(f"The app is already running with {config.data_dir}") from None
    return lock


if __name__ == "__main__":
    main()
