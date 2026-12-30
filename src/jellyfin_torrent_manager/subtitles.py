"""Finds the subtitles of a video, reads them with ffmpeg, and writes new ones next to it."""

from __future__ import annotations

import asyncio
import json
import os
import re
import textwrap
from dataclasses import dataclass, replace
from pathlib import Path

from .files import sync_file, sync_folder
from .languages import find_language

_TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ass", ".vtt": "webvtt"}
_FOLDERS = {"subs", "sub", "subtitles", "subtitle"}
_OLD_ENCODINGS = {
    **dict.fromkeys(("ro", "pl", "cs", "sk", "hu", "sl", "hr", "bs", "sq"), "cp1250"),
    **dict.fromkeys(("ru", "uk", "bg", "sr", "mk"), "cp1251"),
    **{"el": "cp1253", "tr": "cp1254", "he": "cp1255", "ar": "cp1256"},
}
PROBE_SECONDS = 60
LINE = 42  # characters that are comfortable to read on one line


class SubtitleError(Exception):
    """Why subtitles cannot be read or written, in words for the user."""


@dataclass(frozen=True)
class Track:
    id: str  # "stream:3" inside the video, or "file:Subs/2_English.srt" next to it
    language: str | None
    title: str
    codec: str
    is_text: bool  # the others are pictures, which cannot be translated
    forced: bool  # only signs and foreign speech
    sdh: bool  # for the hard of hearing: also describes sounds


@dataclass(frozen=True)
class Cue:
    start: int  # milliseconds
    end: int
    text: str  # on one line, without formatting
    speaker: str = ""  # "JOHN", if the subtitle says so
    voices: int = 1  # how many people speak, each after a dash
    italic: bool = False
    position: str = ""  # such as {\an8} for the top of the picture

    @property
    def seconds(self) -> float:
        return (self.end - self.start) / 1000


# Finding


async def find_tracks(video: Path) -> list[Track]:
    raw = await _run(
        "ffprobe", "-v", "error", "-of", "json", "-show_entries",
        "stream=index,codec_name:stream_tags=language,title"
        ":stream_disposition=forced,hearing_impaired",
        "-select_streams", "s", f"file:{video}", timeout=PROBE_SECONDS,
    )  # fmt: skip
    tracks = []
    for stream in json.loads(raw).get("streams", []):
        tags = {key.lower(): value for key, value in stream.get("tags", {}).items()}
        flags = stream.get("disposition", {})
        title = tags.get("title", "")
        codec = stream.get("codec_name", "unknown")
        tracks.append(
            Track(
                id=f"stream:{stream['index']}",
                language=find_language(tags.get("language")) or find_language(title),
                title=title,
                codec=codec,
                is_text=codec in _TEXT_CODECS,
                forced=bool(flags.get("forced")) or _says(title, "forced"),
                sdh=bool(flags.get("hearing_impaired")) or _says(title, "sdh|cc"),
            )
        )
    return tracks + await asyncio.to_thread(_files_next_to, video)


def _says(text: str, words: str) -> bool:
    return bool(re.search(rf"(?<![a-z])(?:{words})(?![a-z])", text, re.I))


def _files_next_to(video: Path) -> list[Track]:
    folder, found = video.parent, {}
    names = sorted(entry.name for entry in os.scandir(folder) if not entry.name.startswith("."))
    for name in names:
        if name.startswith(f"{video.stem}."):
            found[name] = name[len(video.stem) + 1 :]
    alone = sum(Path(name).suffix.lower() == video.suffix.lower() for name in names) == 1
    for name in names:
        if name.lower() in _FOLDERS and (folder / name).is_dir():
            for place in (folder / name / video.stem, folder / name):
                if not place.is_dir():
                    continue
                for file in sorted(place.iterdir()):
                    # Without the name of the video it can only be ours if there is no other.
                    if place.name == video.stem or alone or file.name.startswith(video.stem):
                        label = file.name.removeprefix(f"{video.stem}.")
                        found[str(file.relative_to(folder))] = label
        elif alone and name not in found:
            found[name] = name
    tracks = []
    for path, label in found.items():
        if Path(path).suffix.lower() not in _FORMATS:
            continue
        words = [word for word in re.split(r"[._ ]+", Path(label).stem) if word]
        languages = [code for word in reversed(words) if (code := find_language(word))]
        tracks.append(
            Track(
                id=f"file:{path}",
                language=languages[0] if languages else None,
                title=Path(path).name,
                codec=Path(path).suffix[1:].lower(),
                is_text=True,
                forced=_says(label, "forced"),
                sdh=_says(label, "sdh|cc|hi") and languages[:1] != ["hi"],
            )
        )
    return tracks


# Reading


async def read_cues(video: Path, track: Track) -> list[Cue]:
    kind, _, where = track.id.partition(":")
    to_srt = ("-c:s", "srt", "-f", "srt", "pipe:1")
    if kind == "stream":
        # This goes through the whole video, which takes a while on a slow disk.
        text = await _run(
            "ffmpeg", "-v", "error", "-nostdin", "-i", f"file:{video}", "-map", f"0:{where}",
            *to_srt,
        )  # fmt: skip
    else:
        file = video.parent / where
        raw = _to_utf8(await asyncio.to_thread(file.read_bytes), track.language)
        form = _FORMATS[file.suffix.lower()]
        text = await _run("ffmpeg", "-v", "error", "-f", form, "-i", "pipe:0", *to_srt, stdin=raw)
    cues = parse(text.decode("utf-8", errors="replace"))
    if not cues:
        raise SubtitleError("This subtitle has no text in it")
    return cues


def _to_utf8(raw: bytes, language: str | None) -> bytes:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace").encode()
    try:
        return raw.decode("utf-8-sig").encode()
    except UnicodeDecodeError:
        return raw.decode(_OLD_ENCODINGS.get(language, "cp1252"), errors="replace").encode()


async def _run(
    program: str, *arguments: str, stdin: bytes | None = None, timeout: float | None = None
) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            program,
            *arguments,
            stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise SubtitleError(
            f"{program} is not installed on the server. It comes with the package ffmpeg"
        ) from None
    try:
        async with asyncio.timeout(timeout):
            output, errors = await process.communicate(stdin)
    except TimeoutError:
        raise SubtitleError("The file cannot be read: it takes too long") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        lines = errors.decode(errors="replace").strip().splitlines() or ["unknown error"]
        raise SubtitleError(f"The file cannot be read: {lines[-1]}")
    return output


_TIMES = re.compile(
    r"^(\d+):(\d\d):(\d\d)[,.](\d{3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{3})[^\n]*\n", re.M
)
_SOUND = re.compile(r"[-–—‐]?\s*(\([^)]*\)|[-–—‐♪♫#\s]*)")
_LABEL = re.compile(r"^([^\W\d_a-z][^a-z:!?.,]{1,24}):\s+(?=\S)")


def parse(srt: str) -> list[Cue]:
    """Read what ffmpeg wrote. Sounds such as [door slams] are left out."""
    srt = srt.replace("\r\n", "\n")
    cues: list[Cue] = []
    times = list(_TIMES.finditer(srt))
    for match, following in zip(times, [*times[1:], None], strict=True):
        body = srt[match.end() : following.start() if following else len(srt)]
        if following:
            body = re.sub(r"\n\s*\d+\s*$", "", "\n" + body)  # the number of the next one
        numbers = [int(number) for number in match.groups()]
        start, end = (
            ((h * 60 + m) * 60 + s) * 1000 + ms for h, m, s, ms in (numbers[:4], numbers[4:])
        )
        if cue := _cue(start, max(end, start), body.strip()):
            cues.append(cue)
    cues.sort(key=lambda cue: (cue.start, cue.end))
    merged: list[Cue] = []
    for cue in cues:  # effects in .ass files repeat the same text for every step
        last = merged[-1] if merged else None
        if last and last.text == cue.text and cue.start - last.end < 100:
            merged[-1] = replace(last, end=max(last.end, cue.end))
        else:
            merged.append(cue)
    return merged


def _cue(start: int, end: int, body: str) -> Cue | None:
    italic = bool(re.fullmatch(r"(?:\{[^}]*\}|<font[^>]*>)*<i>.*", body, re.S | re.I))
    position = re.search(r"\{\\an?\d+\}", body)
    body = re.sub(r"\{\\[^}]*\}|</?[a-z][^>]*>", "", body, flags=re.I)
    body = re.sub(r"\[[^\]]*\]", " ", body)
    lines = [" ".join(line.split()) for line in body.replace("\\h", " ").split("\n")]
    lines = [line for line in lines if not _SOUND.fullmatch(line)]
    if not any(character.isalnum() for line in lines for character in line):
        return None
    voices = sum(bool(re.match(r"[-–—‐]\s*\S", line)) for line in lines)
    speaker = ""
    if voices < 2:
        lines[0] = re.sub(r"^[-–—‐]\s*(?=\S)", "", lines[0]) if voices else lines[0]
        voices = 1
        if label := _LABEL.match(lines[0]):
            speaker = label[1]
            lines[0] = lines[0][label.end() :]
    return Cue(
        start, end, " ".join(lines), speaker, voices, italic, position[0] if position else ""
    )


# Writing


def to_srt(cues: list[Cue], texts: list[str]) -> str:
    blocks = []
    for number, (cue, text) in enumerate(zip(cues, texts, strict=True), 1):
        text = "\n".join(_lines(text, cue.voices))
        if cue.italic:
            text = f"<i>{text}</i>"
        times = f"{_time(cue.start)} --> {_time(cue.end)}"
        blocks.append(f"{number}\n{times}\n{cue.position}{text}\n")
    return "\n".join(blocks)


def _time(ms: int) -> str:
    seconds, ms = divmod(ms, 1000)
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02},{ms:03}"


def _lines(text: str, voices: int) -> list[str]:
    if voices > 1:
        parts = re.split(r"\s+(?=[-–—‐]\s*[^\s\d])", text)
        if len(parts) == voices:
            return parts
    if len(text) <= LINE:
        return [text]
    if len(text) > 2 * LINE:
        return textwrap.wrap(text, LINE, break_long_words=False, break_on_hyphens=False)
    spaces = [match.start() for match in re.finditer(" ", text)]
    if not spaces:
        return [text]
    # Near the middle, and rather after a comma or full stop.
    middle = len(text) / 2
    best = min(spaces, key=lambda i: abs(i - middle) - (8 if text[i - 1] in ",.;:!?…" else 0))
    return [text[:best], text[best + 1 :]]


def write_next_to(video: Path, language: str, text: str) -> Path:
    """Write "<video>.<language>.srt", or a name close to that if it is taken."""
    if not video.is_file():
        raise SubtitleError(f"{video} is no longer there")
    target, number = video.with_name(f"{video.stem}.{language}.srt"), 1
    while os.path.lexists(target):  # nothing is ever overwritten
        label = "AI" if number == 1 else f"AI {number}"
        target = video.with_name(f"{video.stem}.{label}.{language}.srt")
        number += 1
    unfinished = target.with_name(f".partial-{os.getpid()}-{language}.srt")  # Jellyfin skips it
    try:
        unfinished.write_text(text, "utf-8")
        sync_file(unfinished)
        os.rename(unfinished, target)
    finally:
        unfinished.unlink(missing_ok=True)
    sync_folder(target.parent)
    return target
