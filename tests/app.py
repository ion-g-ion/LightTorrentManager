"""Runs the real app as its own process and talks to it like a browser."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from ports import free_port
from swarm import SampleTorrent
from websockets.sync.client import connect

# A process started with this can mount things that nobody else sees, without being root.
PRIVATE_MOUNTS = ["unshare", "--user", "--map-root-user", "--mount"]


class App:
    def __init__(self, folder: Path, destinations: dict[str, Path]) -> None:
        self.downloads = folder / "downloads"
        self.data = folder / "data"
        self.downloads.mkdir()
        self.port = free_port()
        self.address = f"127.0.0.1:{self.port}"
        self.config = folder / "config.toml"
        lines = [
            'host = "127.0.0.1"',
            f"port = {self.port}",
            'download_dir = "downloads"',
            "torrent_port = 0",
            "upnp = false",
            "peer_discovery = false",
        ]
        for name, path in destinations.items():
            lines += ["[[destinations]]", f"name = {json.dumps(name)}", f"path = '{path}'"]
            if name == "Series":
                lines.append('type = "series"')
        self.config.write_text("\n".join(lines))
        self.http = httpx.Client(base_url=f"http://{self.address}", timeout=30)
        self.process: subprocess.Popen | None = None
        self.small_disk: Path | None = None

    def start(self, **faults: str) -> None:
        command = [sys.executable, Path(__file__).with_name("launch.py"), "--config", self.config]
        if self.small_disk:
            script = 'mount -t tmpfs -o size=20m tmpfs "$0" && exec "$@"'
            command = [*PRIVATE_MOUNTS, "sh", "-c", script, self.small_disk, *command]
        self.process = subprocess.Popen(
            command,
            env=os.environ | faults,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20
        while True:
            assert self.process.poll() is None, f"the app ended:\n{self.log()}"
            assert time.monotonic() < deadline, f"the app did not start:\n{self.log()}"
            try:
                self.http.get("/")
                return
            except httpx.TransportError:
                time.sleep(0.05)

    def kill(self) -> None:
        """Like a crash: no chance to save anything."""
        self.process.kill()
        self.process.wait()

    def wait_until_dead(self) -> None:
        assert self.process.wait(30) == -signal.SIGKILL

    def stop(self) -> float:
        """Like Ctrl-C. Returns how long it took."""
        started = time.monotonic()
        self.process.send_signal(signal.SIGINT)
        self.process.wait(30)
        return time.monotonic() - started

    def close(self) -> None:
        if self.process and self.process.poll() is None:
            self.kill()
        self.http.close()

    def log(self) -> str:
        file = self.data / "app.log"
        return file.read_text() if file.exists() else ""

    def in_its_mounts(self, *command) -> None:
        target = ["nsenter", "--user", "--mount", "--preserve-credentials", "-t", self.process.pid]
        subprocess.run([str(part) for part in (*target, *command)], check=True)

    # The API

    def add(self, torrent: SampleTorrent, action: str = "none", to: str | None = None) -> int:
        choice = {"action": action} | ({"destination": to} if to else {})
        reply = self.http.post(
            "/api/torrents", files={"file": ("x.torrent", torrent.data)}, data=choice
        )
        assert reply.status_code == 201, reply.text
        return reply.json()["id"]

    def add_magnet(self, link: str, action: str = "none", to: str | None = None) -> int:
        reply = self.http.post(
            "/api/magnets", json={"link": link, "action": action, "destination": to}
        )
        assert reply.status_code == 201, reply.text
        return reply.json()["id"]

    def change(self, job: int, action: str, to: str | None = None) -> httpx.Response:
        return self.http.patch(f"/api/jobs/{job}", json={"action": action, "destination": to})

    def retry(self, job: int) -> httpx.Response:
        return self.http.post(f"/api/jobs/{job}/retry")

    def stop_seeding(self, job: int) -> httpx.Response:
        return self.http.post(f"/api/jobs/{job}/stop-seeding")

    def remove(self, job: int, delete_files: bool = False) -> httpx.Response:
        return self.http.delete(f"/api/jobs/{job}", params={"delete_files": delete_files})

    def jobs(self) -> dict[int, dict]:
        with connect(f"ws://{self.address}/ws") as socket:
            return {job["id"]: job for job in json.loads(socket.recv())["jobs"]}

    def wait(self, job: int, condition: Callable[[dict], bool], seconds: float = 40) -> dict:
        deadline = time.monotonic() + seconds
        while True:
            view = self.jobs()[job]
            if condition(view):
                return view
            assert time.monotonic() < deadline, f"still waiting: {view}\n{self.log()}"
            time.sleep(0.05)

    def wait_for_log(self, text: str, seconds: float = 20) -> None:
        deadline = time.monotonic() + seconds
        while text not in self.log():
            assert time.monotonic() < deadline, f"not in the log: {text}\n{self.log()}"
            time.sleep(0.05)

    def wait_done(self, job: int) -> dict:
        view = self.wait(job, lambda j: j["state"] in ("done", "failed"))
        assert view["state"] == "done", f"{view}\n{self.log()}"
        return view

    def wait_failed(self, job: int) -> str:
        view = self.wait(job, lambda j: j["state"] in ("done", "failed"))
        assert view["state"] == "failed", view
        return view["error"]
