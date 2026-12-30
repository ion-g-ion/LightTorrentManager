"""Translates the lines of one subtitle with a language model.

    study       read everything once and note who is who and which terms come back
    translate   scene by scene, with those notes and the lines around it as context
    check       redo lines that were left untranslated or got too long to read

The model only sees numbered lines. Which text belongs to which moment is kept here, and every
answer is checked for missing lines, because small models lose some. All work is saved after
each request, so it continues there after a restart.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field

from .languages import NAMES
from .llm import LLMError, Model
from .subtitles import LINE, Cue

log = logging.getLogger(__name__)

STUDY_LINES = 150
BEFORE, AFTER = 6, 4  # lines of context
PAUSE = 3000  # milliseconds without text that the model is told about
READABLE = 21  # characters per second
MAX_NOTES = 2000  # characters
STUDY_SHARE = 0.15  # how long studying a line takes, compared to translating it


@dataclass
class Work:
    """What is done so far. Lines are numbered from 1."""

    notes: str = ""
    studied: int = 0
    lines: dict[int, str] = field(default_factory=dict)
    untranslated: list[int] = field(default_factory=list)
    checked: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> Work:
        return cls(**raw | {"lines": {int(n): text for n, text in raw["lines"].items()}})


class Progress:
    def __init__(self, total: int, study: bool, work: Work, pace: float | None) -> None:
        self.phase = "translating"
        self._total = total
        self._study = study
        self._work = work
        self._pace = pace  # seconds for each line, from an earlier translation
        self._already = len(work.lines)
        self._studied_already = work.studied
        self._started = time.monotonic()
        self._translating_since: float | None = None
        self.arriving = 0  # lines of the answer that is coming in right now

    def translating(self) -> None:
        self.phase = "translating"
        self._translating_since = time.monotonic()

    @property
    def _done(self) -> int:
        return min(self._total, len(self._work.lines) + self.arriving)

    @property
    def fraction(self) -> float:
        share = STUDY_SHARE / (1 + STUDY_SHARE) if self._study else 0
        studied = min(1, self._work.studied / self._total)
        return share * studied + (1 - share) * self._done / self._total

    @property
    def pace(self) -> float | None:
        """Seconds for each line."""
        now = time.monotonic()
        if self._translating_since and (done := self._done - self._already) > 0:
            return (now - self._translating_since) / done
        if self._pace:
            return self._pace
        if (studied := self._work.studied - self._studied_already) > 0:
            return (now - self._started) / studied / STUDY_SHARE
        return None

    @property
    def seconds_left(self) -> float | None:
        if (pace := self.pace) is None:
            return None
        left = self._total - self._done
        if self._study:
            left += STUDY_SHARE * max(0, self._total - self._work.studied)
        return pace * left

    def whole(self) -> float | None:
        """Seconds that another subtitle like this one takes."""
        pace = self.pace
        return pace and pace * self._total * (1 + STUDY_SHARE * self._study)


class Translator:
    def __init__(
        self,
        model: Model,
        cues: list[Cue],
        *,
        source: str | None,
        target: str,
        work: Work,
        save: Callable[[Work], Awaitable[None]],
        pace: float | None = None,
    ) -> None:
        self._model = model
        self._cues = dict(enumerate(cues, 1))
        self._source = NAMES[source] if source else None
        self._target = NAMES[target]
        self._save = save
        self.work = work
        self.progress = Progress(len(cues), model.settings.study, work, pace)

    async def run(self) -> list[str]:
        if self._model.settings.study:
            await self._study()
        self.progress.translating()
        for batch in split(list(self._cues.values()), self._model.settings.batch):
            await self._translate(batch)
        if not self.work.checked:
            self.progress.phase = "checking"
            await self._check()
        return [self.work.lines[number] for number in self._cues]

    # study

    async def _study(self) -> None:
        self.progress.phase = "studying"
        numbers = list(self._cues)
        while self.work.studied < len(numbers):
            part = numbers[self.work.studied : self.work.studied + STUDY_LINES]
            text = "\n".join(self._spoken(number) for number in part)
            system = (
                f"You prepare the translation of subtitles{self._from()} to {self._target}."
                " You keep short notes that help the translator to stay consistent."
            )
            user = (
                f"Notes so far:\n{self.work.notes or '(none)'}\n\n"
                f"The next part of the subtitles:\n{text}\n\n"
                "Write the complete, updated notes. At most 25 short lines, one fact on each:\n"
                "- characters: name, man or woman if it is clear, who they are\n"
                "- who speaks formally or informally to whom\n"
                f"- names, places and terms that come back, with the {self._target} word to use\n"
                "Only write what the subtitles show. No summary, no introduction."
            )
            notes = await self._model.ask(system, user, limit=2 * MAX_NOTES)
            if notes.strip():
                self.work.notes = _shorten(notes)
            self.work.studied += len(part)
            await self._save(self.work)

    # translate

    async def _translate(self, batch: list[int]) -> None:
        missing = [number for number in batch if number not in self.work.lines]
        if not missing:
            return
        got: dict[int, str] = {}
        # Whatever the model skipped is asked again: together, and in the end one by one.
        for _ in range(3):
            got |= await self._request(missing, got)
            missing = [number for number in missing if number not in got]
            if not missing:
                break
        for number in missing:
            got |= await self._request([number], got)
        if not got and len(batch) > 1:
            raise LLMError(
                "The model does not answer with usable lines. Try another model, or fewer lines"
                " at once"
            )
        self.progress.arriving = 0
        for number in batch:
            if number not in self.work.lines and number not in got:
                self.work.untranslated.append(number)
                got[number] = self._cues[number].text
        self.work.lines |= got
        await self._save(self.work)

    async def _request(self, numbers: list[int], fresh: dict[int, str]) -> dict[int, str]:
        known = self.work.lines | fresh
        first, last = numbers[0], numbers[-1]
        parts = []
        if before := range(max(1, first - BEFORE), first):
            lines = [self._spoken(n) + (f"  =>  {known[n]}" if n in known else "") for n in before]
            parts.append("Before this (context, do not translate):\n" + "\n".join(lines))
        parts.append(f"Translate these {len(numbers)} lines:\n" + self._numbered(numbers))
        if after := [n for n in range(last + 1, last + 1 + AFTER) if n in self._cues]:
            lines = [self._spoken(n) for n in after]
            parts.append("After this (context, do not translate):\n" + "\n".join(lines))
        already = len(fresh)

        def arrived(text: str) -> None:
            self.progress.arriving = already + min(len(numbers), text.count("\n"))

        size = sum(len(self._cues[n].text) for n in numbers)
        answer = await self._model.ask(
            self._rules(), "\n\n".join(parts), limit=4 * size + 40 * len(numbers) + 500,
            on_text=arrived,
        )  # fmt: skip
        return {n: self._tidy(n, text) for n, text in read_answer(answer, numbers).items()}

    def _rules(self) -> str:
        notes = (
            f"\n\nNotes about this film or series:\n{self.work.notes}" if self.work.notes else ""
        )
        return (
            f"You are a professional subtitle translator{self._from()} to {self._target}.\n"
            "You get lines like this, with how long each one is on the screen:\n"
            "41 | 1.8s | Where were you?\n"
            f"Answer with one line for each number, and nothing else:\n"
            f"41 | <{self._target} translation>\n\n"
            "Rules:\n"
            f"- Natural, spoken {self._target}, as people in this situation would say it."
            " Translate the meaning, not word by word.\n"
            "- Keep every number, and never merge or skip lines. If a sentence runs over several"
            " lines, translate it as one sentence and spread it over the same lines.\n"
            "- Keep it as short as the original, so that it can be read in time.\n"
            "- If two people speak in one line, keep the dash before each of them.\n"
            "- Use the context and the notes for who speaks to whom, for gender, and for formal or"
            " informal speech.\n"
            f"- Do not explain or censor anything.{notes}"
        )

    # check

    async def _check(self) -> None:
        problems = {n: problem for n in self._cues if (problem := self._problem(n))}
        numbers = list(problems)
        size = max(1, self._model.settings.batch // 2)
        for start in range(0, len(numbers), size):
            group = numbers[start : start + size]
            lines = []
            for n in group:
                near = " / ".join(self._cues[m].text for m in (n - 1, n + 1) if m in self._cues)
                lines.append(
                    f"{n} | {self._cues[n].seconds:.1f}s | {self._cues[n].text}\n"
                    f"   now: {self.work.lines[n]}\n   problem: {problems[n]}\n   around it: {near}"
                )
            user = (
                "These lines still have a problem. Translate only these lines again, without it."
                " Answer in the same form as always:\n\n" + "\n".join(lines)
            )
            answer = await self._model.ask(self._rules(), user, limit=400 * len(group) + 500)
            for n, text in read_answer(answer, group).items():
                text, old = self._tidy(n, text), self.work.lines[n]
                if _same(text, self._cues[n].text):
                    continue
                if len(text) < len(old) or _same(old, self._cues[n].text):
                    self.work.lines[n] = text
                    if n in self.work.untranslated:
                        self.work.untranslated.remove(n)
        self.work.checked = True
        await self._save(self.work)

    def _problem(self, number: int) -> str | None:
        cue, text = self._cues[number], self.work.lines[number]
        if number in self.work.untranslated:
            return "it is not translated"
        if len(cue.text.split()) >= 4 and _same(text, cue.text):
            return "it is not translated"
        room = max(len(cue.text), int(READABLE * cue.seconds), 15)
        if len(text) > 1.25 * room or len(text) > max(3 * LINE, len(cue.text)):
            return f"too long, it should have at most {min(room, 3 * LINE)} characters"
        return None

    # words

    def _from(self) -> str:
        return f" from {self._source}" if self._source else ""

    def _spoken(self, number: int) -> str:
        cue = self._cues[number]
        return f"{cue.speaker}: {cue.text}" if cue.speaker else cue.text

    def _numbered(self, numbers: list[int]) -> str:
        lines = []
        for number in numbers:
            cue, before = self._cues[number], self._cues.get(number - 1)
            if before and lines and (pause := cue.start - before.end) >= PAUSE:
                lines.append(f"(pause of {pause / 1000:.0f} seconds)")
            lines.append(f"{number} | {cue.seconds:.1f}s | {self._spoken(number)}")
        return "\n".join(lines)

    def _tidy(self, number: int, text: str) -> str:
        cue = self._cues[number]
        if cue.speaker:
            text = re.sub(r"^[^:]{1,30}:\s+(?=\S)", "", text)
        if cue.voices == 1 and not re.match(r"[-–—]", cue.text):
            text = re.sub(r"^[-–—]\s+(?=\S)", "", text)
        return text


_ANSWER = re.compile(r"^\W{0,3}(\d+)\**\s*(?:[|:.)\]]|\t)\s*(.*)$")


def read_answer(answer: str, numbers: list[int]) -> dict[int, str]:
    """The translations of the numbers that were asked for. Anything else is ignored."""
    found: dict[int, str] = {}
    for line in answer.splitlines():
        match = _ANSWER.match(line.strip().strip("`"))
        if not match or int(match[1]) not in numbers:
            continue
        text = re.sub(r"^\(?\d+(?:[.,]\d+)?\s*s\)?\s*\|\s*", "", match[2])  # repeats the time
        text = " ".join(re.sub(r"</?[a-z][^>]*>|\*\*", "", text, flags=re.I).strip(" |").split())
        if any(c.isalnum() for c in text) and int(match[1]) not in found:
            found[int(match[1])] = text
    return found


def split(cues: list[Cue], limit: int) -> list[list[int]]:
    """Groups of line numbers, cut where the pause is longest or a sentence ends."""
    groups, start = [], 0
    while len(cues) - start > limit:

        def quality(end: int) -> float:
            pause = min(cues[end].start - cues[end - 1].end, 20_000) / 1000
            return pause + (2 if cues[end - 1].text[-1:] in '.?!…"”' else 0)

        candidates = range(start + max(1, limit // 2), start + limit + 1)
        end = max(candidates, key=lambda end: (quality(end), end))
        groups.append(list(range(start + 1, end + 1)))
        start = end
    groups.append(list(range(start + 1, len(cues) + 1)))
    return groups


def _same(one: str, other: str) -> bool:
    return one.casefold().strip(" .!?…") == other.casefold().strip(" .!?…")


def _shorten(notes: str) -> str:
    """Whole lines, up to the limit, without the ones that say nothing new."""
    kept: list[str] = []
    for line in notes.splitlines():
        line = line.strip()
        if line and line not in kept:
            if sum(map(len, kept)) + len(line) > MAX_NOTES:
                break
            kept.append(line)
    return "\n".join(kept)
