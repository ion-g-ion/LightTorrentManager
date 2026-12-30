"""Works out where the episodes of a torrent belong in a library of series.

    <show>/Season 02/<episode>      with its subtitles next to it
    <show>/extras/<other video>     videos that are not an episode, such as a "making of"

Nothing is moved here. The result is a plan, which transfer.py carries out.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from string import capwords

from guessit import guessit

from .files import Contents

VIDEO = {
    ".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".webm",
    ".flv", ".ogm", ".ogv", ".divx",
}  # fmt: skip
COMPANION = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt", ".mka"}

_EXTRAS = re.compile(
    r"extras?|featurettes?|bonus|behind the scenes|deleted scenes|interviews?|trailers?", re.I
)
_SAMPLE = re.compile(r"(?<![a-z])sample(?![a-z])", re.I)
_SEASON_FOLDER = re.compile(
    r"(?:season|series|staffel|saison|temporada|sezonul|s)[ ._-]*(\d{1,4})", re.I
)
_YEAR = re.compile(r"(?<=.)[ ._]*[(\[]?\b((?:19|20)\d\d)\b[)\]]?\s*$")
_TAGS = re.compile(r"\[[^\]]*id[-=][^\]]*\]|\{[^}]*\}")  # Jellyfin allows [tmdbid-1234]
_FORBIDDEN = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')  # some of these only on network drives


class SeriesError(Exception):
    """Why the episodes cannot be sorted, in words for the user."""


@dataclass(frozen=True)
class Guess:
    """What the name of one file says."""

    show: str | None
    season: int | None
    episodes: tuple[int, ...]


@dataclass(frozen=True)
class Reading:
    """What the names in a torrent say. Does not depend on the library."""

    show: str | None
    episodes: tuple[tuple[str, int, Guess], ...]  # path, size
    extras: tuple[tuple[str, int], ...]
    companions: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class Plan:
    show: str
    seasons: tuple[int, ...]
    files: tuple[tuple[str, int, str], ...]  # path in the torrent, size, path in the library
    added: int  # episodes
    skipped: int  # episodes that are already in the library

    def to_json(self) -> str:
        return json.dumps(vars(self))

    @classmethod
    def from_json(cls, text: str) -> Plan:
        raw = json.loads(text)
        raw["seasons"] = tuple(raw["seasons"])
        raw["files"] = tuple(tuple(file) for file in raw["files"])
        return cls(**raw)

    def summary(self) -> str:
        added = f"{self.added} episode{'' if self.added == 1 else 's'} added"
        return f"{self.show}: {added}" + (f", {self.skipped} already there" if self.skipped else "")


# Reading names


@lru_cache(maxsize=20_000)  # it takes about 10 ms, and a library is looked at again and again
def guess(path: str) -> Guess:
    found = guessit(path, {"type": "episode"})
    title = found.get("title")
    title = str(title[0] if isinstance(title, list) else title) if title else None
    if title:
        if title.islower():
            title = capwords(title)
        if country := found.get("country"):
            title += f" ({str(country).replace('GB', 'UK')})"
        if year := found.get("year"):
            title += f" ({year})"
    season = found.get("season")
    if isinstance(season, list):  # only the folder name, such as "S01-S03"
        season = None
    episodes = found.get("episode")
    if episodes is None:
        # "04 - Pilot.mkv", which is common inside a season folder
        number = re.match(r"(\d{1,3})(?=[ ._-])", PurePosixPath(path).name)
        episodes = int(number[1]) if number else []
    return Guess(title, season, tuple(episodes if isinstance(episodes, list) else [episodes]))


def read(contents: Contents) -> Reading:
    videos, companions = [], []
    for path, size in contents.files:
        parts = PurePosixPath(path)
        if {"BDMV", "VIDEO_TS"} & {part.upper() for part in parts.parts}:
            raise SeriesError("This is a copy of a disc, without a file for each episode")
        if parts.suffix.lower() in VIDEO:
            videos.append((path, size))
        elif parts.suffix.lower() in COMPANION:
            companions.append((path, size))

    biggest = max((size for _, size in videos), default=0)
    episodes, extras = [], []
    for path, size in videos:
        parts = PurePosixPath(path)
        if size * 5 < biggest or len(videos) == 1:
            if any(_SAMPLE.search(name) for name in (parts.stem, parts.parent.name)):
                continue
        found = guess(path)
        if found.episodes and not _is_extra(parts):
            episodes.append((path, size, found))
        else:
            extras.append((path, size))
    names = Counter(found.show for _, _, found in episodes if found.show)
    show = names.most_common(1)[0][0] if names else guess(contents.top).show
    return Reading(show, tuple(episodes), tuple(extras), tuple(companions))


def _is_extra(path: PurePosixPath) -> bool:
    return any(_EXTRAS.fullmatch(folder.replace(".", " ")) for folder in path.parent.parts[1:])


def clean_name(name: str) -> str:
    """A name that can be a folder, also on a network drive."""
    return re.sub(r"\s+", " ", _FORBIDDEN.sub(" ", name)).strip(" .")


# Looking at the library


def _key(name: str) -> tuple[str, str | None]:
    """The part of a show's name that counts when comparing, and its year if it has one."""
    name = _TAGS.sub("", name).strip()
    year = _YEAR.search(name)
    if year:
        name = name[: year.start()]
    name = unicodedata.normalize("NFKD", name.replace("&", " and ")).casefold()
    return "".join(c for c in name if c.isalnum()), year[1] if year else None


def _folders(path: Path) -> list[str]:
    try:
        with os.scandir(path) as entries:
            return sorted(e.name for e in entries if e.is_dir() and not e.name.startswith("."))
    except FileNotFoundError:
        return []


def find_show(library: Path, wanted: str) -> str:
    """The folder a show already has, whatever its exact spelling, or the name for a new one."""
    folders = _folders(library)
    if wanted in folders:
        return wanted
    key, year = _key(wanted)
    same = {name: _key(name)[1] for name in folders if key and _key(name)[0] == key}
    exact = [name for name, other in same.items() if other == year]
    possible = exact or [name for name, other in same.items() if not other or not year]
    if len(possible) > 1:
        raise SeriesError(
            f"“{wanted}” can be any of these folders: {', '.join(possible)}."
            " Fill in the right one as the show"
        )
    return possible[0] if possible else wanted


def _season_of_folder(name: str) -> int | None:
    if name.casefold() == "specials":
        return 0
    match = _SEASON_FOLDER.fullmatch(name)
    return int(match[1]) if match else None


def _present(folder: Path) -> set[tuple[int, int]]:
    """Season and number of all the episodes in the folder of a show."""
    found = set()
    for place, _, names in os.walk(folder):
        inside = PurePosixPath(folder.name, Path(place).relative_to(folder).as_posix())
        if _is_extra(inside / "x"):
            continue
        for name in names:
            if PurePosixPath(name).suffix.lower() not in VIDEO or name.startswith("."):
                continue
            by_name = guess(str(inside / name))
            season = _season_of_folder(inside.name) if by_name.season is None else by_name.season
            if season is not None:
                found |= {(season, episode) for episode in by_name.episodes}
    return found


def find_videos(
    contents: Contents, root: Path, *, show: str | None, sorted_by_show: bool
) -> list[Path]:
    """The videos of a finished torrent that are still there, without samples."""
    videos = [
        (PurePosixPath(path), size)
        for path, size in contents.files
        if PurePosixPath(path).suffix.lower() in VIDEO
    ]
    biggest = max((size for _, size in videos), default=0)
    videos = [
        (path, size)
        for path, size in videos
        if size * 5 >= biggest or not _SAMPLE.search(f"{path.parent.name}/{path.stem}")
    ]
    if not sorted_by_show:
        return [root / path for path, _ in videos if (root / path).is_file()]
    # The names can have changed, but each file still has its exact size.
    name = clean_name(show or read(contents).show or "")
    wanted = {(size, path.suffix) for path, size in videos}
    found = [
        Path(folder, name)
        for folder, _, names in os.walk(root / find_show(root, name))
        for name in names
        if not name.startswith(".") and Path(name).suffix.lower() in VIDEO
    ]
    return sorted(path for path in found if (path.stat().st_size, path.suffix) in wanted)


# Putting it together


def make_plan(
    reading: Reading, library: Path, *, show: str | None = None, season: int | None = None
) -> Plan:
    """show and season are what the user filled in, and win over what the names say."""
    if not reading.episodes:
        raise SeriesError(
            "No episodes were recognised in this torrent."
            " Choose “Do nothing” or a destination that is not for series"
        )
    show = clean_name(show or reading.show or "")
    if not show:
        raise SeriesError("Which show is this? Fill in its name")
    if season is None and any(found.season is None for _, _, found in reading.episodes):
        raise SeriesError("Which season is this? Fill in its number")
    show = find_show(library, show)
    folder = library / show
    season_folders = {}
    for name in _folders(folder):
        season_folders.setdefault(_season_of_folder(name), name)
    present = _present(folder)

    files: list[tuple[str, int, str]] = []
    taken: set[str] = set()

    def place(path: str, size: int, *target: str) -> None:
        wanted = PurePosixPath(show, *target)
        free, number = wanted, 2
        while str(free) in taken or (os.path.lexists(library / free)):
            free = wanted.with_name(f"{wanted.stem} {number}{wanted.suffix}")
            number += 1
        taken.add(str(free))
        files.append((path, size, str(free)))

    numbers: set[tuple[int, int]] = set()
    skipped: set[tuple[int, int]] = set()
    seasons: set[int] = set()
    placed: dict[str, tuple[str, str]] = {}  # episode in the torrent -> season folder, new name
    for path, size, found in reading.episodes:
        number = found.season if season is None else season
        seasons.add(number)
        these = {(number, episode) for episode in found.episodes}
        if these <= present:
            skipped |= these
            continue
        original = PurePosixPath(path)
        name = original.name
        if found.season != number:
            # Jellyfin reads the season from the file name, so it has to be right in there.
            which = f"S{number:02}" + "".join(f"E{episode:02}" for episode in found.episodes)
            name = f"{_TAGS.sub('', show).strip()} {which}{original.suffix}"
        into = season_folders.get(number, f"Season {number:02}")
        place(path, size, into, name)
        placed[path] = into, PurePosixPath(files[-1][2]).stem
        numbers |= these
    if not placed:
        raise SeriesError(f"All these episodes of {show} are already in the library")

    for path, size in reading.companions:
        if video := _video_for(path, reading):
            if video in placed:
                into, stem = placed[video]
                place(path, size, into, _companion_name(path, video, stem))
    for path, size in reading.extras:
        name = PurePosixPath(path).name
        there = folder / "extras" / name
        if not (there.is_file() and there.stat().st_size == size):
            place(path, size, "extras", name)
    return Plan(show, tuple(sorted(seasons)), tuple(files), len(numbers), len(skipped - numbers))


def _video_for(path: str, reading: Reading) -> str | None:
    """The episode that a subtitle belongs to."""
    subtitle = PurePosixPath(path)
    stems = {PurePosixPath(video).stem: video for video, _, _ in reading.episodes}
    # Either "<episode>.en.srt", or "Subs/<episode>/2_English.srt".
    for name in (subtitle.name, subtitle.parent.name):
        fitting = [s for s in stems if name == s or name.startswith(f"{s}.")]
        if fitting:
            return stems[max(fitting, key=len)]
    if len(stems) == 1:
        return next(iter(stems.values()))
    for name in (subtitle.name, subtitle.parent.name):
        found = guess(name)
        if found.season is not None and found.episodes:
            for video, _, other in reading.episodes:
                if (other.season, other.episodes) == (found.season, found.episodes):
                    return video
    return None


def _companion_name(path: str, video: str, stem: str) -> str:
    """Jellyfin shows a subtitle if it is called "<episode>.<language>.srt"."""
    name, old = PurePosixPath(path).name, PurePosixPath(video).stem
    if name.startswith(f"{old}."):
        return stem + name[len(old) :]
    rest = PurePosixPath(name)
    words = re.sub(r"^\d+[_. -]+", "", rest.stem)  # "2_English" -> "English"
    if guess(rest.name).season is not None:  # another spelling of the episode, not a language
        language = re.search(r"\.([a-z]{2,3}|[A-Z][a-z]+)$", rest.stem)
        words = language[1] if language else ""
    return f"{stem}.{words}{rest.suffix}" if words else f"{stem}{rest.suffix}"


def seasons_text(seasons: Iterable[int]) -> str:
    return ", ".join("specials" if number == 0 else str(number) for number in seasons)
