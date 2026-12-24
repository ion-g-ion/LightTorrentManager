"""Closing, killing and restarting the real app at inconvenient moments."""

from __future__ import annotations

import json
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from swarm import hash_tree
from websockets.sync.client import connect

MB = 1_000_000
SHOW = {"e01.mkv": 14 * MB, "e02.mkv": 6 * MB, "empty.nfo": 0}
CRASHED = "The app was not closed normally"


def try_to_start(config: Path) -> subprocess.CompletedProcess:
    """For when the app is expected to refuse, and to end by itself."""
    return subprocess.run(
        [sys.executable, "-m", "jellyfin_torrent_manager", "--config", config],
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.mark.parametrize("how", ["kill", "stop"])
def test_download_continues(app, swarm, library, how):
    show = swarm.share("Show", SHOW, rate=5 * MB)
    app.start()
    job = app.add(show, "move", "Movies")
    before = app.wait(job, lambda j: j["phase"] == "downloading" and j["fraction"] > 0.4)
    if how == "kill":
        app.kill()
    else:
        app.stop()
    swarm.handles["Show"].pause()  # whatever is there after the start comes from the disk

    app.start()
    after = app.wait(job, lambda j: j["phase"] == "downloading")
    assert (CRASHED in app.log()) == (how == "kill")
    # Blocks of pieces that were not finished may be lost in a crash, but not more.
    assert after["fraction"] >= before["fraction"] - 0.1
    assert (after["action"], after["destination"]) == ("move", "Movies")

    swarm.handles["Show"].resume()
    swarm.set_rate("Show", 0)
    app.wait_done(job)
    assert hash_tree(library / "movies", "Show") == show.hashes
    assert list(app.downloads.iterdir()) == []


@pytest.mark.parametrize("how", ["kill", "stop"])
@pytest.mark.parametrize("action", ["move", "copy"])
def test_copy_continues(app, swarm, other_disk, action, how):
    show = swarm.share("Show", SHOW)
    app.start(SLOW_COPY="0.1")  # 20 chunks of 1 MB, saved every 4 MB
    job = app.add(show, action, "Other disk")
    app.wait(job, lambda j: j["phase"] == "copying" and j["fraction"] > 0.5)
    if how == "kill":
        app.kill()
    else:
        app.stop()
    assert not (other_disk / "Show").exists()  # Jellyfin must not see half of it
    assert [p.name[:9] for p in other_disk.iterdir()] == [".partial-"]

    app.start()
    view = app.wait_done(job)
    assert "% was already copied" in app.log()
    assert hash_tree(other_disk, "Show") == show.hashes
    assert [p.name for p in other_disk.iterdir()] == ["Show"]
    assert (app.downloads / "Show").exists() == (action == "copy")
    assert view["seeding"] == (action == "copy")


@pytest.mark.parametrize(
    ("moment", "action", "to"),
    [
        ("_try_rename", "move", "Movies"),
        ("_try_rename", "move", "Other disk"),
        ("_prepare_copy", "copy", "Movies"),
        ("_try_publish", "copy", "Movies"),
        ("_try_publish", "move", "Other disk"),
        ("_delete_original", "move", "Other disk"),
    ],
)
def test_killed_between_a_step_and_the_database(
    app, swarm, library, other_disk, moment, action, to
):
    show = swarm.share("Show", SHOW)
    app.start(DIE_AFTER=moment)
    job = app.add(show, action, to)
    app.wait_until_dead()

    app.start()
    app.wait_done(job)
    folder = other_disk if to == "Other disk" else library / "movies"
    assert hash_tree(folder, "Show") == show.hashes
    assert [p.name for p in folder.iterdir()] == ["Show"]
    assert (app.downloads / "Show").exists() == (action == "copy")


@pytest.mark.parametrize("how", [signal.SIGINT, signal.SIGTERM])
def test_closes_quickly_with_the_page_open(app, swarm, how):
    show = swarm.share("Show", SHOW, rate=2 * MB)
    app.start()
    job = app.add(show)
    app.wait(job, lambda j: j["phase"] == "downloading")
    with (
        connect(f"ws://{app.address}/ws") as page,
        connect(f"ws://{app.address}/ws/log") as log,
    ):
        json.loads(page.recv())
        json.loads(log.recv())
        app.process.send_signal(how)
        app.process.wait(10)
    assert "Closed" in app.log()
    assert "Traceback" not in app.log()


def test_ctrl_c_twice_still_saves_the_progress(app, swarm):
    show = swarm.share("Show", SHOW, rate=2 * MB)
    app.start()
    job = app.add(show)
    app.wait(job, lambda j: j["phase"] == "downloading" and j["fraction"] > 0.1)
    with socket.create_connection(("127.0.0.1", app.port)) as sleeping_phone:
        sleeping_phone.sendall(
            f"GET /ws HTTP/1.1\r\nHost: {app.address}\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
        )
        assert b"101 Switching" in sleeping_phone.recv(100)
        # It never answers from here on, so the server waits a moment before it gives up.
        for _ in range(3):
            app.process.send_signal(signal.SIGINT)
            time.sleep(0.05)
        app.process.wait(10)
    assert "Closed" in app.log()
    app.start()
    assert CRASHED not in app.log()


@pytest.mark.parametrize("how", ["kill", "stop"])
def test_magnet_without_peers_survives_a_restart(app, swarm, how):
    film = swarm.share("film.mkv", MB)
    swarm.handles["film.mkv"].pause()
    app.start()
    job = app.add_magnet(film.magnet)
    app.wait(job, lambda j: j["phase"] == "metadata")
    if how == "kill":
        app.kill()
    else:
        assert app.stop() < 6
    app.start()
    app.wait(job, lambda j: j["phase"] == "metadata")
    swarm.handles["film.mkv"].resume()
    app.wait_done(job)
    assert hash_tree(app.downloads, "film.mkv") == film.hashes


@pytest.mark.parametrize("how", ["kill", "stop"])
def test_deleted_files_are_not_downloaded_again(app, swarm, how):
    show = swarm.share("Show", SHOW)
    app.start()
    job = app.add(show)
    app.wait_done(job)
    if how == "kill":
        app.kill()
    else:
        app.stop()
    shutil.rmtree(app.downloads / "Show")
    app.start()
    app.wait_for_log("seeding stopped: its files are no longer in the download folder")
    time.sleep(1.5)  # long enough for a download to start, if there was one
    view = app.jobs()[job]
    assert view["state"] == "done" and not view["seeding"]
    assert not any(p.stat().st_size for p in app.downloads.rglob("*") if p.is_file())


def test_failed_jobs_wait_for_retry_after_a_restart(app, swarm, tmp_path):
    show = swarm.share("Show", SHOW)
    app.start()
    job = app.add(show, "copy", "Unplugged")
    reason = app.wait_failed(job)
    app.stop()
    app.start()
    view = app.jobs()[job]
    assert (view["state"], view["error"]) == ("failed", reason)
    (tmp_path / "unplugged").mkdir()
    app.retry(job)
    app.wait_done(job)
    assert hash_tree(tmp_path / "unplugged", "Show") == show.hashes


def test_second_copy_of_the_app_refuses_to_start(app):
    app.start()
    second = try_to_start(app.config)
    assert second.returncode == 1
    assert "already running" in second.stderr
    app.kill()
    app.start()  # the lock does not outlive a crash


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ('download_dir = "nowhere"', "does not exist"),
        ("", "download_dir: Field required"),
        ('download_dir = "downloads"\ndestinatons = []', "destinatons"),
        ('download_dir = "downloads', "not valid TOML"),
        (
            'download_dir = "downloads"\n' + '[[destinations]]\nname = "A"\npath = "a"\n' * 2,
            "Two destinations",
        ),
    ],
)
def test_wrong_config(tmp_path, config, message):
    (tmp_path / "downloads").mkdir()
    (tmp_path / "config.toml").write_text(config)
    result = try_to_start(tmp_path / "config.toml")
    assert result.returncode == 1
    assert message in result.stderr
    assert "Traceback" not in result.stderr


def test_ends_if_the_web_port_is_taken(app):
    with socket.create_server(("127.0.0.1", app.port)):
        result = try_to_start(app.config)
    assert result.returncode != 0
    assert "address already in use" in result.stderr
    assert "Ready" not in result.stderr
    assert "Traceback" not in result.stderr


def test_ends_if_the_database_is_damaged(app):
    app.data.mkdir()
    (app.data / "jobs.sqlite3").write_text("something else" * 100)
    result = try_to_start(app.config)
    assert result.returncode != 0
    assert "\nsqlite3.DatabaseError: file is not a database" in result.stderr
