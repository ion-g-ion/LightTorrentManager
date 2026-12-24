"""Sorting episodes into the folders of their show."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from swarm import sha256
from test_transfer import KB, Crash, crash_at

from jellyfin_torrent_manager import transfer as module
from jellyfin_torrent_manager.db import Step
from jellyfin_torrent_manager.files import Contents
from jellyfin_torrent_manager.series import Plan, SeriesError, guess, make_plan, read
from jellyfin_torrent_manager.transfer import DestinationLocks, SeriesTransfer, TransferError

MB = 1_000_000


def plan(library: Path, *files: str, top: str = "T", sizes: dict | None = None, **choice) -> Plan:
    listed = tuple((f"{top}/{f}", (sizes or {}).get(f, 1000)) for f in files)
    return make_plan(read(Contents(top, listed)), library, **choice)


def targets(plan: Plan) -> list[str]:
    return [to for _, _, to in plan.files]


def have(library: Path, *files: str) -> None:
    for file in files:
        (library / file).parent.mkdir(parents=True, exist_ok=True)
        (library / file).write_text("mine")


@pytest.mark.parametrize(
    ("name", "show", "season", "episodes"),
    [
        ("Severance.S02E01.1080p.WEB.h264-ETHEL.mkv", "Severance", 2, (1,)),
        ("severance.2x05.mkv", "Severance", 2, (5,)),
        ("Show.S01E01-E03.mkv", "Show", 1, (1, 2, 3)),
        ("The.Office.US.S03E04.mkv", "The Office (US)", 3, (4,)),
        ("Battlestar.Galactica.2004.S01E01.mkv", "Battlestar Galactica (2004)", 1, (1,)),
        ("The Office (2005)/Season 3/04 - Pilot.mkv", "The Office (2005)", 3, (4,)),
        ("[Group] Frieren - 05 (1080p) [ABCD1234].mkv", "Frieren", None, (5,)),
        ("1923.S01E01.mkv", "1923", 1, (1,)),
        ("Show.S00E03.mkv", "Show", 0, (3,)),
    ],
)
def test_names(name, show, season, episodes):
    found = guess(name)
    assert (found.show, found.season, found.episodes) == (show, season, episodes)


def test_season_only_adds_what_is_missing(tmp_path):
    have(tmp_path, "Show/Season 01/Show.S01E01.720p.mkv", "Show/Season 01/show 1x02.mp4")
    result = plan(tmp_path, *(f"Show.S01E0{n}.1080p.mkv" for n in range(1, 5)), "info.nfo")
    assert targets(result) == [f"Show/Season 01/Show.S01E0{n}.1080p.mkv" for n in (3, 4)]
    assert result.summary() == "Show: 2 episodes added, 2 already there"


@pytest.mark.parametrize(
    "folder", ["the show", "The Show (2022)", "The.Show", "The Show [tmdbid-95396]"]
)
def test_uses_the_folder_the_show_already_has(tmp_path, folder):
    have(tmp_path, f"{folder}/Season 1/The.Show.S01E01.mkv")
    assert targets(plan(tmp_path, "The.Show.S01E02.mkv")) == [
        f"{folder}/Season 1/The.Show.S01E02.mkv"
    ]


def test_shows_with_the_same_name(tmp_path):
    (tmp_path / "Show (1978)").mkdir()
    assert plan(tmp_path, "Show.2004.S01E01.mkv").show == "Show (2004)"
    (tmp_path / "Show (2004)").mkdir()
    with pytest.raises(SeriesError, match="any of these"):
        plan(tmp_path, "Show.S01E01.mkv")
    assert plan(tmp_path, "Show.S01E01.mkv", show="Show (1978)").show == "Show (1978)"


def test_subtitles_go_with_their_episode(tmp_path):
    have(tmp_path, "Show/Season 01/Show.S01E02.mkv")
    result = plan(
        tmp_path,
        "Show.S01E01.x-G.mkv",
        "Show.S01E02.x-G.mkv",
        "Show.S01E01.x-G.en.srt",
        "Subs/Show.S01E01.x-G/2_French.srt",
        "Subs/Show.S01E02.x-G/2_French.srt",
    )
    assert targets(result) == [
        "Show/Season 01/Show.S01E01.x-G.mkv",
        "Show/Season 01/Show.S01E01.x-G.en.srt",
        "Show/Season 01/Show.S01E01.x-G.French.srt",
    ]


def test_samples_are_left_out_and_other_videos_are_kept(tmp_path):
    result = plan(
        tmp_path,
        "Show.S01E01.mkv",
        "Sample/show.s01e01.sample.mkv",
        "Featurettes/Making Of 2.mkv",
        sizes={"Show.S01E01.mkv": 90_000},
    )
    assert targets(result) == ["Show/Season 01/Show.S01E01.mkv", "Show/extras/Making Of 2.mkv"]


def test_filled_in_season_ends_up_in_the_file_name(tmp_path):
    with pytest.raises(SeriesError, match="Which season"):
        plan(tmp_path, "[G] Frieren - 05.mkv")
    result = plan(tmp_path, "[G] Frieren - 05.mkv", season=2, show="../Frieren: End")
    assert targets(result) == ["Frieren End/Season 02/Frieren End S02E05.mkv"]


def test_nothing_new_or_nothing_recognised(tmp_path):
    have(tmp_path, "Show/Season 01/Show.S01E01.mkv")
    with pytest.raises(SeriesError, match="already in the library"):
        plan(tmp_path, "Show.S01E01.2160p.mkv")
    with pytest.raises(SeriesError, match="No episodes"):
        plan(tmp_path, "show.rar", "sample.mkv")


def test_complete_series(tmp_path):
    result = plan(tmp_path, "S01/Show.S01E01.mkv", "S02/Show.S02E01.mkv", top="Show.S01-S02")
    assert targets(result) == [
        "Show/Season 01/Show.S01E01.mkv",
        "Show/Season 02/Show.S02E01.mkv",
    ]


# Moving and copying


class Case:
    """The same interface as in test_transfer.py, so that it can crash at every moment too."""

    def __init__(self, source: Path, library: Path, move: bool) -> None:
        self.source, self.library, self.move = source, library, move
        files = {f"Pack/Show.S01E0{n}.mkv": 100 * KB + n for n in range(1, 5)}
        files |= {"Pack/Show.S01E03.en.srt": 50, "Pack/info.nfo": 10}
        for path, size in files.items():
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            (source / path).write_bytes(os.urandom(size))
        self.everything = Contents("Pack", tuple(files.items()))
        self.contents = self.everything
        self.hashes = {Path(path).name: sha256(source / path) for path in files}
        have(library, "Show/Season 01/Show.S01E01.old.mkv")
        self.staging = library / ".partial-test"
        self.saved = (Step.RENAME if move else Step.COPY, 0, 0)
        self.plan: Plan | None = None

    def transfer(self) -> SeriesTransfer:
        step, file, offset = self.saved
        return SeriesTransfer(
            self.everything,
            plan=self.plan,
            make_plan=lambda: make_plan(read(self.everything), self.library),
            save_plan=self.save_plan,
            source=self.source,
            destination=self.library,
            staging=self.staging,
            move=self.move,
            step=step,
            file=file,
            offset=offset,
            save=self.save,
            locks=DestinationLocks(),
            closing=asyncio.Event(),
        )

    async def save(self, *position) -> None:
        self.saved = position

    async def save_plan(self, plan: Plan, step: Step) -> None:
        self.plan, self.saved = plan, (step, 0, 0)

    def check_finished(self) -> None:
        season = self.library / "Show/Season 01"
        assert (season / "Show.S01E01.old.mkv").read_text() == "mine"
        added = {p.name: sha256(p) for p in season.iterdir() if "old" not in p.name}
        wanted = [f"Show.S01E0{n}.mkv" for n in (2, 3, 4)] + ["Show.S01E03.en.srt"]
        assert added == {name: self.hashes[name] for name in wanted}
        assert [p.name for p in self.library.iterdir()] == ["Show"]
        left = [p for p in self.source.rglob("*") if p.is_file()]
        assert len(left) == (0 if self.move else 6)


@pytest.fixture
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "CHUNK", 64 * KB)
    monkeypatch.setattr(module, "SAVE_EVERY", 128 * KB)
    for name in ("downloads", "library"):
        (tmp_path / name).mkdir()
    return tmp_path / "downloads", tmp_path / "library"


@pytest.mark.parametrize("move", [True, False])
@pytest.mark.parametrize("disk", ["same", "other"])
def test_crash_at_every_moment(folders, other_disk, move, disk):
    source, library = folders
    if disk == "other":
        library = other_disk
    moment = 0
    while True:
        for folder in (source, library):
            shutil.rmtree(folder)
            folder.mkdir()
        case = Case(source, library, move)
        with pytest.MonkeyPatch.context() as patch:
            done = crash_at(patch, case, moment)
            try:
                asyncio.run(case.transfer().run())
                crashed = False
            except Crash:
                crashed = True
        if not crashed:
            break
        asyncio.run(case.transfer().run())
        try:
            case.check_finished()
        except AssertionError as error:
            raise AssertionError(f"wrong result after a crash at: {done[-1:]}") from error
        moment += 1
    case.check_finished()
    assert moment > 10


def test_disk_that_only_allows_some_renames(folders, monkeypatch):
    """As with pooled disks, where a folder can be on another disk than its neighbour."""
    case = Case(*folders, move=True)
    real = os.rename

    def rename(a, b):
        if case.source in Path(a).parents and "E03" in str(a):
            raise OSError(module.errno.EXDEV, "other disk")
        real(a, b)

    monkeypatch.setattr(module.os, "rename", rename)
    asyncio.run(case.transfer().run())
    case.check_finished()


def test_episode_that_appears_later_is_skipped_on_retry(folders):
    case = Case(*folders, move=True)
    case.plan = make_plan(read(case.everything), case.library)
    have(case.library, "Show/Season 01/Show.S01E02.mkv")
    asyncio.run(case.transfer().run())
    assert (case.library / "Show/Season 01/Show.S01E02.mkv").read_text() == "mine"
    assert (case.library / "Show/Season 01/Show.S01E04.mkv").exists()


def test_original_is_kept_if_an_episode_disappears_before_the_cleanup(folders):
    case = Case(*folders, move=True)
    transfer = case.transfer()

    async def save(step, *rest):
        if step == Step.CLEANUP:
            (case.library / "Show/Season 01/Show.S01E04.mkv").unlink()

    transfer._save = save
    with pytest.raises(TransferError, match="original was kept"):
        asyncio.run(transfer.run())
    assert (case.source / "Pack/Show.S01E01.mkv").exists()


# In the real app


def names(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


@pytest.mark.parametrize("action", ["move", "copy"])
def test_episode_first_and_then_the_season(app, swarm, library, action):
    first = swarm.share("Show.S01E01.720p.mkv", MB)
    files = {f"Show.S01E0{n}.1080p.mkv": MB for n in (1, 2, 3)}
    season = swarm.share("Show.S01.1080p", files)
    app.start()
    view = app.wait_done(app.add(first, action, "Series"))
    assert view["result"] == "Show: 1 episode added"
    view = app.wait_done(app.add_magnet(season.magnet, action, "Series"))
    assert view["result"] == "Show: 2 episodes added, 1 already there"
    assert names(library / "series") == [
        "Show/Season 01/Show.S01E01.720p.mkv",
        "Show/Season 01/Show.S01E02.1080p.mkv",
        "Show/Season 01/Show.S01E03.1080p.mkv",
    ]
    assert len(names(app.downloads)) == (0 if action == "move" else 4)
    assert view["seeding"] == (action == "copy")


def test_correct_the_show_and_season(app, swarm, library):
    film = swarm.share("[G] Wrong - 05.mkv", MB)
    app.start()
    job = app.add(film, "move", "Series")
    assert "Which season" in app.wait_failed(job)
    view = app.wait(job, lambda j: j["series"] and j["series"]["problem"])
    assert view["series"]["show"] == "Wrong"
    body = {"action": "move", "destination": "Series", "show": "Right"}
    assert app.http.patch(f"/api/jobs/{job}", json=body).status_code == 200
    body = {"action": "move", "destination": "Series", "season": 2}
    view = app.http.patch(f"/api/jobs/{job}", json=body).json()
    assert not view["series"]["problem"]  # the answer already has the new preview
    assert (view["series"]["show"], view["series"]["season"]) == ("Right", 2)
    app.retry(job)
    app.wait_done(job)
    assert names(library / "series") == ["Right/Season 02/Right S02E05.mkv"]


def test_everything_already_there_keeps_the_download(app, swarm, library):
    have(library / "series", "Show/Season 01/Show.S01E01.mkv")
    better = swarm.share("Show.S01E01.2160p.mkv", MB)
    app.start()
    job = app.add(better, "move", "Series")
    assert "already in the library" in app.wait_failed(job)
    assert names(app.downloads) == ["Show.S01E01.2160p.mkv"]


def test_two_torrents_with_the_same_episode_at_once(app, swarm, library):
    files = {f"Show.S01E0{n}.mkv": MB for n in (1, 2)}
    packs = [swarm.share(f"Show.S01.{v}", files) for v in ("A", "B")]
    app.start()
    jobs = [app.add(pack, "move", "Series") for pack in packs]
    views = [app.wait(job, lambda j: j["state"] in ("done", "failed")) for job in jobs]
    assert sorted(view["state"] for view in views) == ["done", "failed"]
    assert len(names(library / "series")) == 2


def test_database_from_before_series(app, swarm, library):
    app.start()
    job = app.add(swarm.share("film.mkv", MB), "move", "Movies")
    app.wait_done(job)
    app.stop()
    with sqlite3.connect(app.data / "jobs.sqlite3") as db:
        for column in ("show", "season", "plan", "result"):
            db.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
    app.start()
    assert app.jobs()[job]["state"] == "done"
    app.wait_done(app.add(swarm.share("Show.S01E01.mkv", MB), "move", "Series"))
