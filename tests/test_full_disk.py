"""The app with a disk of 20 MB, as a folder or as a destination."""

from __future__ import annotations

import subprocess

import pytest
from app import PRIVATE_MOUNTS
from swarm import hash_tree

MB = 1_000_000
pytestmark = pytest.mark.skipif(
    subprocess.run([*PRIVATE_MOUNTS, "mount", "-t", "tmpfs", "tmpfs", "/mnt"]).returncode != 0,
    reason="this system does not allow private mounts",
)


def test_download_folder_is_full(app, swarm, library):
    show = swarm.share("Show", {"e01.mkv": 30 * MB, "e02.mkv": 10 * MB})
    small = swarm.share("small.mkv", MB, rate=MB // 4)
    app.small_disk = app.downloads
    app.start()
    other = app.add(small)
    job = app.add(show, "move", "Movies")
    assert "No space left on device" in app.wait_failed(job)
    assert app.process.poll() is None

    app.in_its_mounts("mount", "-o", "remount,size=100m", "tmpfs", app.downloads)
    app.retry(job)
    app.wait_done(job)
    assert hash_tree(library / "movies", "Show") == show.hashes
    swarm.set_rate("small.mkv", 0)
    app.wait(other, lambda j: j["state"] in ("done", "failed"))


def test_destination_is_too_small(app, swarm, library, tmp_path):
    show = swarm.share("Show", {"e01.mkv": 30 * MB})
    app.small_disk = library / "movies"
    app.start()
    job = app.add(show, "move", "Movies")
    assert "Not enough space" in app.wait_failed(job)
    assert hash_tree(app.downloads, "Show") == show.hashes
    app.in_its_mounts("mount", "-o", "remount,size=100m", "tmpfs", library / "movies")
    app.retry(job)
    app.wait_done(job)
    assert list(app.downloads.iterdir()) == []


def test_destination_fills_up_during_the_copy(app, swarm, library):
    show = swarm.share("Show", {"e01.mkv": 15 * MB})
    app.small_disk = library / "movies"
    app.start(SLOW_COPY="0.1")
    job = app.add(show, "move", "Movies")
    app.wait(job, lambda j: j["phase"] == "copying" and j["fraction"] > 0.2)
    filler = library / "movies/filler"
    app.in_its_mounts("sh", "-c", f"head -c 30M /dev/zero > '{filler}' || true")
    assert "No space left on device" in app.wait_failed(job)
    assert hash_tree(app.downloads, "Show") == show.hashes
    app.in_its_mounts("rm", filler)
    app.retry(job)
    app.wait_done(job)
    assert "% was already copied" in app.log()
    app.in_its_mounts("cp", "-r", library / "movies/Show", library / "shows/copy")
    assert list(hash_tree(library / "shows/copy", "e01.mkv").values()) == list(show.hashes.values())
