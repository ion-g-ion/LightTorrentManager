from __future__ import annotations

import json
import time

import httpx
import libtorrent as lt
import pytest
from ports import free_port, torrent_port
from swarm import LOCAL_ONLY, Swarm, hash_tree
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

MB = 1_000_000
SHOW = {"e01.mkv": 6 * MB, "e02.mkv": 3 * MB, "subs/e01.srt": 40_000, "empty.nfo": 0}


@pytest.mark.parametrize("kind", ["file", "magnet"])
def test_do_nothing_seeds_until_stopped(app, swarm, kind):
    show = swarm.share("Show", SHOW)
    app.start()
    job = app.add(show) if kind == "file" else app.add_magnet(show.magnet)
    view = app.wait_done(job)
    assert view["name"] == "Show" and view["size"] == show.size
    assert view["seeding"] and view["finished_at"]
    assert hash_tree(app.downloads, "Show") == show.hashes

    assert not app.stop_seeding(job).json()["seeding"]
    assert app.stop_seeding(job).status_code == 409
    app.stop()
    app.start()
    assert not app.jobs()[job]["seeding"]
    assert hash_tree(app.downloads, "Show") == show.hashes


@pytest.mark.parametrize("to", ["TV Shows", "Other disk"])
@pytest.mark.parametrize("action", ["move", "copy"])
def test_move_and_copy(app, swarm, library, other_disk, action, to):
    show = swarm.share("Show", SHOW)
    app.start()
    view = app.wait_done(app.add_magnet(show.magnet, action, to))
    folder = other_disk if to == "Other disk" else library / "shows"
    assert hash_tree(folder, "Show") == show.hashes
    assert [p.name for p in folder.iterdir()] == ["Show"]
    if action == "move":
        assert list(app.downloads.iterdir()) == []
        assert not view["seeding"]
    else:
        assert hash_tree(app.downloads, "Show") == show.hashes
        assert view["seeding"]


def test_finished_torrents_really_seed(app, swarm, tmp_path):
    film = swarm.share("film.mkv", 3 * MB)
    app.start()
    job = app.add(film)
    app.wait_done(job)
    app.stop()
    app.start()  # after a restart too
    app.wait(job, lambda j: j["seeding"])
    swarm.handles["film.mkv"].pause()  # now the app is the only source

    params = lt.load_torrent_buffer(film.data)
    params.trackers = []
    params.save_path = str(tmp_path / "friend")
    params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    params.flags |= lt.torrent_flags.override_trackers
    friend = lt.session(LOCAL_ONLY)
    handle = friend.add_torrent(params)
    handle.connect_peer(("127.0.0.1", torrent_port(app.process.pid, app.port)))
    deadline = time.monotonic() + 20
    while not handle.status().is_finished:
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert hash_tree(tmp_path / "friend", "film.mkv") == film.hashes
    assert app.wait(job, lambda j: j["uploaded"] >= 3 * MB)


def test_change_while_downloading(app, swarm, library):
    show = swarm.share("Show", SHOW, rate=2 * MB)
    app.start()
    job = app.add(show, "move", "Movies")
    app.wait(job, lambda j: j["phase"] == "downloading" and j["fraction"] > 0.1)
    assert app.change(job, "none").json()["action"] == "none"
    changed = app.change(job, "copy", "TV Shows").json()
    assert (changed["action"], changed["destination"]) == ("copy", "TV Shows")
    assert app.jobs()[job]["state"] == "downloading"
    swarm.set_rate("Show", 0)
    app.wait_done(job)
    assert hash_tree(library / "shows", "Show") == show.hashes
    assert list((library / "movies").iterdir()) == []
    assert app.change(job, "move", "Movies").status_code == 409


def test_missing_destination_then_retry_without_downloading_again(app, swarm, tmp_path):
    show = swarm.share("Show", SHOW)
    app.start()
    job = app.add(show, "move", "Unplugged")
    assert "does not exist" in app.wait_failed(job)
    assert not (tmp_path / "unplugged").exists()

    swarm.handles["Show"].pause()  # nobody to download from anymore
    (tmp_path / "unplugged").mkdir()
    assert app.retry(job).status_code == 200
    app.wait_done(job)
    assert hash_tree(tmp_path / "unplugged", "Show") == show.hashes
    assert app.retry(job).status_code == 409


@pytest.mark.parametrize("action", ["move", "copy"])
def test_existing_name_then_another_destination(app, swarm, library, action):
    film = swarm.share("film.mkv", MB)
    (library / "movies/film.mkv").write_text("mine")
    app.start()
    job = app.add(film, action, "Movies")
    assert "already exists" in app.wait_failed(job)
    assert (library / "movies/film.mkv").read_text() == "mine"
    assert app.change(job, action, "TV Shows").status_code == 200
    app.retry(job)
    app.wait_done(job)
    assert hash_tree(library / "shows", "film.mkv") == film.hashes
    assert (library / "movies/film.mkv").read_text() == "mine"


@pytest.mark.parametrize("first", ["move", "copy"])
def test_failed_transfer_can_become_do_nothing(app, swarm, first):
    show = swarm.share("Show", SHOW)
    app.start()
    job = app.add(show, first, "Unplugged")
    app.wait_failed(job)
    assert app.change(job, "none").status_code == 200
    app.retry(job)
    assert app.wait_done(job)["seeding"]
    assert hash_tree(app.downloads, "Show") == show.hashes


def test_five_downloads_start_at_once(app, swarm):
    films = [swarm.share(f"film{n}.mkv", 4 * MB, rate=MB) for n in range(5)]
    app.start()
    jobs = [app.add(film) for film in films]
    deadline = time.monotonic() + 15
    while True:
        views = [app.jobs()[job] for job in jobs]
        if all(v["phase"] == "downloading" and v["fraction"] > 0 for v in views):
            break
        assert time.monotonic() < deadline, views
    for film, job in zip(films, jobs, strict=True):
        swarm.set_rate(film.name, 0)
        app.wait_done(job)
        assert hash_tree(app.downloads, film.name) == film.hashes


def test_two_torrents_with_the_same_name(app, swarm, tmp_path):
    first = swarm.share("Show", SHOW, rate=MB)
    other_swarm = Swarm(tmp_path / "other-seeder")
    second = other_swarm.share("Show", {"e01.mkv": 2 * MB})
    app.start()
    a, b = app.add(first), app.add_magnet(second.magnet)
    assert "belongs to another torrent" in app.wait_failed(b)
    swarm.set_rate("Show", 0)
    app.wait_done(a)
    assert hash_tree(app.downloads, "Show") == first.hashes

    assert app.remove(b, delete_files=True).status_code == 204  # not its files, so they stay
    assert hash_tree(app.downloads, "Show") == first.hashes
    other_swarm.close()


def test_name_already_used_in_the_download_folder(app, swarm):
    film = swarm.share("film.mkv", MB)
    (app.downloads / "film.mkv").write_text("something else")
    app.start()
    job = app.add(film)
    assert "with other contents" in app.wait_failed(job)
    assert (app.downloads / "film.mkv").read_text() == "something else"
    (app.downloads / "film.mkv").unlink()
    app.retry(job)
    app.wait_done(job)
    assert hash_tree(app.downloads, "film.mkv") == film.hashes


def test_files_that_are_already_there_are_used(app, swarm):
    film = swarm.share("film.mkv", 2 * MB, online=False)  # nobody shares it
    (app.downloads / "film.mkv").write_bytes((swarm.folder / "film.mkv").read_bytes())
    app.start()
    app.wait_done(app.add(film))


def test_disk_error_while_downloading_then_retry(app, swarm):
    show = swarm.share("Show", SHOW)
    (app.downloads / "Show").mkdir(mode=0o555)
    app.start()
    job = app.add(show)
    assert "Permission denied" in app.wait_failed(job)
    (app.downloads / "Show").chmod(0o755)
    app.retry(job)
    app.wait_done(job)
    assert hash_tree(app.downloads, "Show") == show.hashes


def test_remove(app, swarm):
    kept = swarm.share("kept", SHOW, rate=MB)
    deleted = swarm.share("deleted", SHOW, rate=MB)
    finished = swarm.share("finished.mkv", MB)
    app.start()
    jobs = {t.name: app.add(t) for t in (kept, deleted, finished)}
    for name in ("kept", "deleted"):
        app.wait(jobs[name], lambda j: (j["fraction"] or 0) > 0.1)
    app.wait_done(jobs["finished.mkv"])

    assert app.remove(jobs["kept"]).status_code == 204
    assert app.remove(jobs["deleted"], delete_files=True).status_code == 204
    assert app.remove(jobs["finished.mkv"], delete_files=True).status_code == 409
    assert app.remove(jobs["finished.mkv"]).status_code == 204
    assert app.remove(jobs["finished.mkv"]).status_code == 404
    assert app.jobs() == {}
    assert (app.downloads / "kept/e01.mkv").exists()
    assert not (app.downloads / "deleted").exists()
    assert hash_tree(app.downloads, "finished.mkv") == finished.hashes

    swarm.set_rate("kept", 0)  # adding it again continues with what is there
    app.wait_done(app.add(kept))
    assert "found" in app.log()


def test_remove_when_the_files_cannot_be_deleted(app, swarm):
    show = swarm.share("Show", SHOW, rate=MB)
    app.start()
    job = app.add(show)
    app.wait(job, lambda j: (j["fraction"] or 0) > 0.1)
    (app.downloads / "Show").chmod(0o555)
    reply = app.remove(job, delete_files=True)
    assert reply.status_code == 409 and "Permission denied" in reply.json()["error"]
    assert "Permission denied" in app.wait_failed(job)
    (app.downloads / "Show").chmod(0o755)
    assert app.remove(job, delete_files=True).status_code == 204
    assert list(app.downloads.iterdir()) == []


def test_wrong_input_is_refused(app, swarm):
    film = swarm.share("film.mkv", MB, rate=1000)
    app.start()
    app.add(film)

    def upload(data=film.data, action="none", **more) -> httpx.Response:
        return app.http.post(
            "/api/torrents", files={"file": ("x", data)}, data={"action": action, **more}
        )

    assert upload().status_code == 409 and "already in the list" in upload().json()["error"]
    assert upload(b"hello").status_code == 422
    assert upload(b"").status_code == 422
    assert upload(b"x" * 10_000_001).json()["error"].startswith("This file is too big")
    assert upload(action="move", destination="Nowhere").status_code == 409
    assert upload(action="move").status_code == 409
    assert upload(action="delete-everything").status_code == 422
    for link in ("", "http://example.com/x", "magnet:?xt=nonsense"):
        reply = app.http.post("/api/magnets", json={"link": link, "action": "none"})
        assert reply.status_code == 422 and "magnet link" in reply.json()["error"], link
    assert len(app.jobs()) == 1


def test_other_websites_are_refused(app, swarm):
    film = swarm.share("film.mkv", MB)
    app.start()

    def upload(**headers) -> int:
        return app.http.post(
            "/api/torrents",
            files={"file": ("x", film.data)},
            data={"action": "none"},
            headers=headers,
        ).status_code

    assert upload(Origin="https://evil.example") == 403
    assert upload(Origin="null") == 403
    assert upload(Origin=f"http://127.0.0.1:{free_port()}") == 403
    assert app.jobs() == {}
    for path in ("ws", "ws/log"):
        with pytest.raises(InvalidStatus):
            connect(f"ws://{app.address}/{path}", origin="https://evil.example")
    assert "Refused a request from https://evil.example" in app.log()

    # Directly, and through a proxy that passes on the original host in either header.
    with connect(f"ws://{app.address}/ws", origin=f"http://{app.address}"):
        pass
    proxied = {"Origin": "https://torrents.home", "X-Forwarded-Host": "torrents.home"}
    assert upload(**proxied) == 201
    assert upload(Origin="https://torrents.home", Host="torrents.home") == 409


def test_allowed_origins(app, swarm):
    film = swarm.share("film.mkv", MB)
    text = app.config.read_text()
    app.config.write_text('allowed_origins = ["https://torrents.home"]\n' + text)
    app.start()
    reply = app.http.post(
        "/api/torrents",
        files={"file": ("x", film.data)},
        data={"action": "none"},
        headers={"Origin": "https://torrents.home"},
    )
    assert reply.status_code == 201


def test_live_updates(app, swarm):
    show = swarm.share("Show", SHOW, rate=3 * MB)
    app.start()
    with connect(f"ws://{app.address}/ws") as socket:
        first = json.loads(socket.recv())
        assert first == {
            "type": "snapshot",
            "destinations": ["Movies", "TV Shows", "Series", "Other disk", "Unplugged"],
            "jobs": [],
        }
        job = app.add(show, "copy", "Other disk")
        seen = []
        while not seen or seen[-1]["state"] != "done":
            message = json.loads(socket.recv(timeout=20))
            assert message["type"] == "jobs"
            seen += message["jobs"]
        fractions = [v["fraction"] for v in seen if v["phase"] == "downloading"]
        assert fractions == sorted(fractions) and len(set(fractions)) >= 3
        assert any(v["speed"] > MB and v["seconds_left"] is not None for v in seen)
        app.remove(job)
        while (message := json.loads(socket.recv(timeout=5)))["type"] != "removed":
            pass
        assert message == {"type": "removed", "id": job}


def test_live_log(app, swarm):
    show = swarm.share("Show", SHOW)
    app.start()
    with connect(f"ws://{app.address}/ws/log") as socket:
        history = json.loads(socket.recv())["lines"]
        assert any("Ready on" in line["text"] for line in history)
        app.wait_done(app.add(show, "copy", "Movies"))
        text = ""
        while "copied to" not in text:
            text += "\n".join(line["text"] for line in json.loads(socket.recv(timeout=5))["lines"])
        for expected in ("Show: added, afterwards: copy to Movies", "Show: download complete"):
            assert expected in text
    app.stop()
    app.start()
    with connect(f"ws://{app.address}/ws/log") as socket:  # still knows the previous run
        history = [line["text"] for line in json.loads(socket.recv())["lines"]]
        assert any("copied to" in text for text in history)
        assert "Closed" in history


def test_log_does_not_reveal_tracker_keys(app, swarm):
    film = swarm.share("film.mkv", MB)
    torrent = lt.bdecode(film.data)
    torrent[b"announce"] = f"http://127.0.0.1:{free_port()}/announce?passkey=SECRET".encode()
    app.start()
    data = lt.bencode(torrent)
    app.http.post("/api/torrents", files={"file": ("x", data)}, data={"action": "none"})
    app.wait_for_log("tracker 127.0.0.1")
    assert "SECRET" not in app.log()
