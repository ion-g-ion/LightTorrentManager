"""A tracker and a seeder on this machine, so the tests never touch the internet."""

from __future__ import annotations

import hashlib
import os
import socket
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import libtorrent as lt

LOCAL_ONLY = {
    "listen_interfaces": "127.0.0.1:0",
    "enable_dht": False,
    "enable_lsd": False,
    "enable_upnp": False,
    "enable_natpmp": False,
}


@dataclass(frozen=True)
class SampleTorrent:
    name: str
    data: bytes  # the .torrent file
    magnet: str
    size: int
    hashes: dict[str, str]  # relative path -> sha256


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def hash_tree(root: Path, name: str) -> dict[str, str]:
    """Hash a file, or every file in a folder, with paths relative to root."""
    top = root / name
    files = [top] if top.is_file() else sorted(p for p in top.rglob("*") if p.is_file())
    return {str(p.relative_to(root)): sha256(p) for p in files}


class Swarm:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        # After a kill -9 the old connection lingers for a while; let the new one in anyway.
        self.session = lt.session({**LOCAL_ONLY, "allow_multiple_connections_per_ip": True})
        self.handles: dict[str, lt.torrent_handle] = {}
        deadline = time.monotonic() + 10
        while not self.session.listen_port():
            assert time.monotonic() < deadline, "the seeder did not start listening"
            time.sleep(0.02)
        self.port = self.session.listen_port()

        peers = socket.inet_aton("127.0.0.1") + self.port.to_bytes(2, "big")
        reply = lt.bencode({b"interval": 5, b"min interval": 5, b"peers": peers})

        class Tracker(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args) -> None:
                pass

        class QuietServer(ThreadingHTTPServer):
            def handle_error(self, request, client_address) -> None:
                pass  # a client that hangs up early is normal here

        self.tracker = QuietServer(("127.0.0.1", 0), Tracker)
        self.tracker.daemon_threads = True
        threading.Thread(target=self.tracker.serve_forever, daemon=True).start()

    def share(
        self,
        name: str,
        files: dict[str, int | bytes] | int | bytes,
        *,
        rate: int = 0,
        online: bool = True,
    ) -> SampleTorrent:
        """Create random content and share it.

        files is a size for a single file, or {path: size} for a folder. Bytes are used as they are.
        rate limits the upload in bytes per second, so tests can act mid-download.
        """
        if isinstance(files, int | bytes):
            paths = {self.folder / name: files}
        else:
            paths = {self.folder / name / rel: size for rel, size in files.items()}
        for path, size in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(size, bytes):
                path.write_bytes(size)
                continue
            with path.open("wb") as out:
                left = size
                while left:
                    left -= out.write(os.urandom(min(left, 1 << 20)))

        storage = lt.file_storage()
        lt.add_files(storage, str(self.folder / name))
        creator = lt.create_torrent(storage)
        creator.add_tracker(f"http://127.0.0.1:{self.tracker.server_port}/announce")
        lt.set_piece_hashes(creator, str(self.folder))
        data = lt.bencode(creator.generate())

        params = lt.load_torrent_buffer(data)
        params.save_path = str(self.folder)
        params.flags |= lt.torrent_flags.seed_mode
        # The tracker always answers with this seeder, so the seeder itself must not ask it.
        params.trackers = []
        params.flags |= lt.torrent_flags.override_trackers
        params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        if online:
            handle = self.session.add_torrent(params)
            if rate:
                handle.set_upload_limit(rate)
            self.handles[name] = handle
        magnet = lt.make_magnet_uri(params.ti)
        return SampleTorrent(
            name=name,
            data=data,
            magnet=f"{magnet}&x.pe=127.0.0.1:{self.port}",
            size=sum(path.stat().st_size for path in paths),
            hashes=hash_tree(self.folder, name),
        )

    def set_rate(self, name: str, rate: int) -> None:
        self.handles[name].set_upload_limit(rate)

    def close(self) -> None:
        self.tracker.shutdown()
        self.tracker.server_close()
        del self.session
