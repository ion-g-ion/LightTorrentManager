from __future__ import annotations

import itertools
import os
import socket
from pathlib import Path

# Every test process has its own ports, so two tests never start their app on the same one.
# They are below the ports that Linux hands out to other programs.
_process = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
_ports = itertools.count(20_000 + 100 * _process)


def free_port() -> int:
    for port in _ports:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)):  # nobody answers there
                return port


def torrent_port(pid: int, web_port: int) -> int:
    """The port on 127.0.0.1 where the app with this process id accepts other peers."""
    sockets = set()
    for descriptor in Path(f"/proc/{pid}/fd").iterdir():
        try:
            sockets.add(os.readlink(descriptor))
        except OSError:
            pass  # closed in the meantime
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        columns = line.split()
        address, port = columns[1].split(":")
        listening = columns[3] == "0A" and f"socket:[{columns[9]}]" in sockets
        # libtorrent opens one socket for each address of this computer.
        if listening and address in ("0100007F", "00000000") and int(port, 16) != web_port:
            return int(port, 16)
    raise AssertionError("the app does not listen for peers")
