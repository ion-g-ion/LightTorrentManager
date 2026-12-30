"""Translating subtitles, with a server that behaves like a small language model."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from websockets.sync.client import connect

from jellyfin_torrent_manager.llm import normalize
from jellyfin_torrent_manager.subtitles import Cue, parse, to_srt, write_next_to
from jellyfin_torrent_manager.translate import read_answer, split

ENGLISH = [f"This is sentence number {n}." for n in range(1, 61)]


def srt(lines: list[str]) -> str:
    def stamp(seconds: int) -> str:
        return f"00:{seconds // 60:02}:{seconds % 60:02}"

    return "\n".join(
        f"{n}\n{stamp(3 * n)},000 --> {stamp(3 * n + 2)},000\n{line}\n"
        for n, line in enumerate(lines, 1)
    )


@pytest.fixture(scope="session")
def film(tmp_path_factory) -> bytes:
    """A short video with subtitles in two languages, and one of only signs."""
    folder = tmp_path_factory.mktemp("film")
    (folder / "en.srt").write_text(srt(ENGLISH))
    (folder / "fr.srt").write_text(srt(["Bonjour"]))
    (folder / "signs.srt").write_text(srt(["EXIT"]))
    subprocess.run(
        "ffmpeg -v error -f lavfi -i color=s=64x64:r=1:d=5 -i signs.srt -i en.srt -i fr.srt"
        " -map 0 -map 1 -map 2 -map 3 -c:v mpeg4 -c:s srt -disposition:s:0 forced"
        " -metadata:s:s:0 language=eng -metadata:s:s:1 language=eng -metadata:s:s:2 language=fre"
        " film.mkv".split(),
        cwd=folder,
        check=True,
    )
    return (folder / "film.mkv").read_bytes()


class FakeModel:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.keys: list[str | None] = []
        self.skip: set[int] = set()  # lines that are lost if there are more in the request
        self.unknown_options: tuple[str, ...] = ()
        self.status = 200
        self.delay = 0.0
        self.thoughts = ""
        model = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                model.keys.append(self.headers["Authorization"])
                if self.path == "/v1/models":
                    self.reply(200, {"data": [{"id": "small"}, {"id": "Big"}]})
                else:
                    self.reply(404, {"error": {"message": "not here"}})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.keys.append(self.headers["Authorization"])
                if model.status != 200:
                    return self.reply(model.status, {"error": {"message": "out of order"}})
                for name in model.unknown_options:
                    if name in body:
                        return self.reply(400, {"error": {"message": f"what is {name}?"}})
                model.requests.append(body)
                time.sleep(model.delay)
                text = model.thoughts + model.answer(body["messages"][-1]["content"])
                self.send_response(200)
                self.end_headers()
                for start in range(0, len(text), 50):
                    delta = {"choices": [{"delta": {"content": text[start : start + 50]}}]}
                    self.wfile.write(f"data: {json.dumps(delta)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

            def reply(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args) -> None:
                pass

        class QuietServer(ThreadingHTTPServer):
            def handle_error(self, request, client_address) -> None:
                pass  # the app was killed

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.address = f"127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, prompt: str) -> str:
        if "Notes so far" in prompt:
            return "- Ana: a woman"
        lines = self.asked(prompt)
        kept = {n: text for n, text in lines.items() if len(lines) == 1 or n not in self.skip}
        return "Sure!\n" + "\n".join(f"{n} | {translated(text)}" for n, text in kept.items())

    @staticmethod
    def asked(prompt: str) -> dict[int, str]:
        return {int(n): t for n, t in re.findall(r"^(\d+) \| [\d.]+s \| (.*)$", prompt, re.M)}

    def translations(self) -> list[dict[int, str]]:
        prompts = [request["messages"][-1]["content"] for request in self.requests]
        return [self.asked(prompt) for prompt in prompts if "Translate these" in prompt]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def translated(text: str) -> str:
    return text.replace("This is sentence number", "Aceasta e fraza")


@pytest.fixture
def model():
    model = FakeModel()
    yield model
    model.close()


def set_up(app, model: FakeModel, **changes) -> dict:
    settings = {"address": model.address, "model": "small", "target": "ro", "study": False}
    reply = app.http.put("/api/llm", json=settings | changes)
    assert reply.status_code == 200, reply.text
    return reply.json()


def order(app, job: int, language: str = "en", target: str = "ro", choose=None) -> dict:
    """Ask for a translation of every video, like the page does."""
    orders = []
    for video in app.http.get(f"/api/jobs/{job}/subtitles").json():
        track = next(t for t in video["tracks"] if t["language"] == language and not t["forced"])
        orders.append({"video": video["video"], "track": track["id"], "source": language})
    reply = app.http.post(
        "/api/translations", json={"job_id": job, "target": target, "orders": orders}
    )
    assert reply.status_code == 201, reply.text
    return reply.json()


def queue(app) -> list[dict]:
    with connect(f"ws://{app.address}/ws/translations") as socket:
        return json.loads(socket.recv())["items"]


def wait(app, condition, seconds: float = 20) -> list[dict]:
    deadline = time.monotonic() + seconds
    while not condition(items := queue(app)):
        assert time.monotonic() < deadline, f"{items}\n{app.log()}"
        time.sleep(0.05)
    return items


def wait_over(app) -> list[dict]:
    return wait(app, lambda items: all(i["state"] in ("done", "failed") for i in items))


def texts(file: Path) -> list[str]:
    return [cue.text for cue in parse(file.read_text())]


# Parts


def test_reading_and_writing():
    cues = parse(
        "1\n00:00:01,000 --> 00:00:02,000\n<i>Hello\nthere</i>\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n- Hi. [door]\n- Hello.\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\n[music]\n\n"
        "4\n00:00:07,000 --> 00:00:08,000\n{\\an8}JOHN: In\n1984\n\n"
        "5\n00:00:08,000 --> 00:00:09,000\n♪ ♪\n"
    )
    assert [cue.text for cue in cues] == ["Hello there", "- Hi. - Hello.", "In 1984"]
    assert cues[2].speaker == "JOHN" and cues[1].voices == 2
    written = to_srt(cues, ["Salut", "- Bună. - Salut.", "În 1984"])
    assert "00:00:01,000 --> 00:00:02,000\n<i>Salut</i>\n" in written
    assert "- Bună.\n- Salut.\n" in written
    assert "{\\an8}În 1984" in written


def test_long_lines_are_broken_in_two():
    text = "Aceasta este o propoziție destul de lungă, care nu încape pe un rând."
    lines = to_srt([Cue(0, 3000, text)], [text]).splitlines()[2:]
    assert len(lines) == 2 and all(len(line) <= 45 for line in lines)


@pytest.mark.parametrize(
    "answer",
    [
        "7 | Da.\n8 | Nu.",
        "Sure:\n```\n7: Da.\n8: Nu.\n```",
        "**7** | Da.\n**8** | Nu.",
        "7 | 1.8s | Da.\n8 | 2s | Nu.\n9 | Extra",
    ],
)
def test_answers_of_small_models(answer):
    assert read_answer(answer, [7, 8]) == {7: "Da.", 8: "Nu."}


def test_split_at_the_longest_pause():
    starts = [n * 2000 + (n >= 14) * 9000 for n in range(30)]
    cues = [Cue(start, start + 1500, "Yes,") for start in starts]
    groups = split(cues, 20)
    assert groups[0] == list(range(1, 15))
    assert sum(groups, []) == list(range(1, 31))
    assert split(cues[:1], 1) == [[1]] and len(split(cues, 1)) == 30


def test_addresses():
    assert normalize("10.0.0.5:11434") == "http://10.0.0.5:11434/v1"
    assert normalize("https://a.com/api/v1/chat/completions") == "https://a.com/api/v1"
    for wrong in ("ftp://a", "http://", "a:port"):
        with pytest.raises(ValueError):
            normalize(wrong)


def test_existing_subtitles_are_never_overwritten(tmp_path):
    video = tmp_path / "Film.mkv"
    video.touch()
    names = [write_next_to(video, "ro", "x").name for _ in range(3)]
    assert names == ["Film.ro.srt", "Film.AI.ro.srt", "Film.AI 2.ro.srt"]
    assert len(list(tmp_path.iterdir())) == 4


# With the app


def test_translate_a_film(app, swarm, model, film):
    model.unknown_options = ("chat_template_kwargs",)
    model.thoughts = "<think>1 | wrong</think>"
    model.skip = {5, 30}
    job_files = {"film.mkv": film, "film.de.srt": srt(["Hallo Welt"]).encode()}
    torrent = swarm.share("Film", job_files)
    app.start()
    set_up(app, model, study=True, extra={"top_p": 0.8})
    job = app.add(torrent)
    app.wait_done(job)

    (video,) = app.http.get(f"/api/jobs/{job}/subtitles").json()
    found = [(t["language"], t["forced"], t["is_text"]) for t in video["tracks"]]
    assert found == [
        ("en", True, True),
        ("en", False, True),
        ("fr", False, True),
        ("de", False, True),
    ]

    assert order(app, job) == {"added": 1}
    (item,) = wait_over(app)
    assert item["state"] == "done" and item["remark"] is None, item
    result = app.downloads / "Film" / item["output"]
    assert result.name == "film.ro.srt"
    assert texts(result) == [translated(line) for line in ENGLISH]
    assert [c.start for c in parse(result.read_text())] == [3000 * n for n in range(1, 61)]

    last = model.requests[-1]
    assert last["reasoning_effort"] == "none" and last["top_p"] == 0.8 and last["model"] == "small"
    assert "- Ana: a woman" in last["messages"][0]["content"]
    assert len([asked for asked in model.translations() if 5 in asked]) == 2  # and then alone
    assert not any(1 in asked for asked in model.translations()[1:])


def test_series_in_the_library_share_their_notes(app, swarm, model, film, library):
    files = {f"Show.S01E0{n}.mkv": film + bytes(n) for n in (1, 2)}
    app.start()
    set_up(app, model, study=True)
    job = app.add(swarm.share("Show.S01", files), "move", "Series")
    app.wait_done(job)
    assert order(app, job) == {"added": 2}
    assert [item["state"] for item in wait_over(app)] == ["done", "done"], app.log()
    names = sorted(path.name for path in (library / "series/Show/Season 01").glob("*.srt"))
    assert names == ["Show.S01E01.ro.srt", "Show.S01E02.ro.srt"]
    studies = [
        r["messages"][-1]["content"]
        for r in model.requests
        if "Notes so far" in r["messages"][-1]["content"]
    ]
    assert "(none)" in studies[0] and "- Ana: a woman" in studies[1]


@pytest.mark.parametrize("how", ["kill", "stop"])
def test_continues_after_a_restart(app, swarm, model, film, how):
    model.delay = 0.5
    app.start()
    set_up(app, model, batch=10)
    job = app.add(swarm.share("film.mkv", film))
    app.wait_done(job)
    order(app, job)
    running = wait(app, lambda items: (items[0]["fraction"] or 0) > 0.3)[0]
    assert running["state"] == "running" and running["seconds_left"] is not None
    if how == "kill":
        app.kill()
    else:
        assert app.stop() < 5
    before = len(model.requests)
    model.delay = 0
    app.start()
    wait_over(app)
    assert not any(1 in asked for asked in model.translations()[before:])
    assert texts(app.downloads / "film.ro.srt") == [translated(line) for line in ENGLISH]


def test_server_away_then_retry_and_cancel(app, swarm, model, film):
    app.start(GIVE_UP_FAST="1")
    job = app.add(swarm.share("film.mkv", film))
    app.wait_done(job)
    orders = [{"video": "x", "track": "stream:1", "source": "en"}]
    refused = app.http.post(
        "/api/translations", json={"job_id": job, "target": "ro", "orders": orders}
    )
    assert refused.status_code == 409 and "settings" in refused.json()["error"]

    set_up(app, model)
    refused = app.http.post(
        "/api/translations", json={"job_id": job, "target": "ro", "orders": orders}
    )
    assert "no longer there" in refused.json()["error"]

    model.status = 503
    order(app, job)
    (item,) = wait_over(app)
    assert "out of order" in item["error"]
    model.status = 200
    model.delay = 30
    assert app.http.post(f"/api/translations/{item['id']}/retry").status_code == 204
    wait(app, lambda items: items[0]["phase"] == "translating")
    assert order(app, job) == {"added": 0}
    started = time.monotonic()
    assert app.http.delete(f"/api/translations/{item['id']}").status_code == 204
    assert time.monotonic() - started < 5 and queue(app) == []
    assert not list(app.downloads.glob("*.srt"))
    model.delay = 0
    order(app, job, language="fr")
    assert wait_over(app)[0]["state"] == "done"


def test_settings_and_the_key(app, model):
    app.start()
    form = {"address": model.address, "target": "ro", "api_key": "s3cret"}
    found = app.http.post("/api/llm/models", json=form).json()
    assert found == {"address": f"http://{model.address}/v1", "models": ["Big", "small"]}
    assert "s3cret" not in json.dumps(set_up(app, model, api_key="s3cret"))
    assert "s3cret" not in app.http.get("/api/llm").text and "s3cret" not in app.log()
    assert (app.data / "translation.json").stat().st_mode & 0o777 == 0o600
    app.stop()
    app.start()
    assert app.http.get("/api/llm").json()["has_key"]
    set_up(app, model)  # without the key: the saved one is kept

    tried = app.http.post("/api/llm/test", json=form | {"api_key": "", "model": "small"})
    assert tried.status_code == 200 and len(tried.json()["after"]) == 3
    assert model.keys[-1] == "Bearer s3cret"

    other = FakeModel()  # nobody can have the saved key sent to a server of their own
    app.http.post("/api/llm/models", json={"address": other.address})
    assert other.keys == [None]
    assert not set_up(app, other)["has_key"]
    other.close()

    for wrong in (
        {"extra": {"model": "x"}},
        {"batch": 0},
        {"address": "ftp://x"},
        {"target": "xx"},
    ):
        assert app.http.put("/api/llm", json=form | wrong).status_code == 409
    away = app.http.post("/api/llm/models", json={"address": "127.0.0.1:1"})
    assert away.status_code == 502 and "cannot be reached" in away.json()["error"]
