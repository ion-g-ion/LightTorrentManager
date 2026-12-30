"""The queue of subtitles to translate. They are done one at a time."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from .db import Database, Translation
from .jobs import JobManager, NotFound, Refused
from .languages import NAMES
from .llm import LLMError, LLMSettings, Model, SettingsFile, same_server
from .series import guess
from .subtitles import Cue, SubtitleError, Track, find_tracks, read_cues, to_srt, write_next_to
from .translate import Translator, Work

log = logging.getLogger(__name__)

_PROBES = 4  # videos that are looked at together
_SAMPLE = [
    Cue(0, 1800, "Where were you last night?"),
    Cue(2000, 4200, "I told you, I was"),
    Cue(4300, 5600, "at my mother's."),
]


@dataclass(frozen=True)
class Order:
    video: str
    track: str
    source: str | None  # the language it is in


class TranslationManager:
    def __init__(self, data_dir: Path, db: Database, jobs: JobManager) -> None:
        self._db = db
        self._jobs = jobs
        self._settings = SettingsFile(data_dir / "translation.json")
        self._items: dict[int, Translation] = {}
        self._running: int | None = None
        self._translator: Translator | None = None
        self._task: asyncio.Task | None = None  # the one that is running
        self._worker: asyncio.Task | None = None
        self._new = asyncio.Event()
        self._changed = asyncio.Event()
        self._pace: dict[str, float] = {}  # for each model, seconds for a line
        self._usual: float | None = None  # seconds for a whole subtitle

    async def start(self) -> None:
        self._items = {item.id: item for item in await self._db.translations()}
        if waiting := sum(item.state == "waiting" for item in self._items.values()):
            log.info("Subtitles to translate: %d", waiting)
        self._worker = asyncio.create_task(self._work_forever())

    async def close(self) -> None:
        """The work is saved after every answer, so this can stop at any moment."""
        for task in (self._worker, self._task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    # Settings

    def settings(self) -> dict[str, Any]:
        """Without the key: everyone who can open the page can see this."""
        current = self._settings.current
        return current.model_dump(exclude={"api_key"}) | {"has_key": bool(current.api_key)}

    def with_saved_key(self, new: LLMSettings, *, forget: bool = False) -> LLMSettings:
        """Adds the saved key, but only for the server that it belongs to.

        Otherwise anyone could have it sent to an address of their own.
        """
        saved = self._settings.current
        if new.api_key or forget or not same_server(new.address, saved.address):
            return new
        return new.model_copy(update={"api_key": saved.api_key})

    async def save_settings(self, new: LLMSettings) -> None:
        try:
            await asyncio.to_thread(self._settings.save, new)
        except OSError as error:
            raise Refused(f"The settings cannot be saved: {error.strerror}") from None
        log.info("Settings for translating saved: %s at %s", new.model or "no model", new.address)

    async def models(self, settings: LLMSettings) -> list[str]:
        if not settings.address:
            raise Refused("Fill in the address of the server first")
        async with Model(settings) as model:
            return await model.names()

    async def try_out(self, settings: LLMSettings) -> dict[str, Any]:
        """Translate a few lines the same way as a real subtitle."""
        self._require_model(settings)
        settings = settings.model_copy(update={"study": False})
        started = time.monotonic()

        async def save(_: Work) -> None:
            pass

        async with Model(settings, patient=False) as model:
            translator = Translator(
                model, _SAMPLE, source="en", target=settings.target, work=Work(), save=save
            )
            lines = await translator.run()
        return {
            "before": [cue.text for cue in _SAMPLE],
            "after": lines,
            "seconds": round(time.monotonic() - started, 1),
        }

    @staticmethod
    def _require_model(settings: LLMSettings) -> None:
        if not settings.address or not settings.model:
            raise Refused("Choose the address and the model in the settings first")

    # What the user can do

    async def subtitles(self, job_id: int) -> list[dict[str, Any]]:
        """All the videos of a finished download, with the subtitles they have."""
        _, videos = await self._jobs.videos(job_id)
        if not videos:
            raise Refused("There are no videos of this download, or they were moved or renamed")
        return [
            {
                "video": str(video),
                "name": video.name,
                "problem": found if isinstance(found, str) else None,
                "tracks": [] if isinstance(found, str) else [asdict(track) for track in found],
            }
            for video, found in zip(videos, await self._look_at(videos), strict=True)
        ]

    async def _look_at(self, videos: list[Path]) -> list[list[Track] | str]:
        few = asyncio.Semaphore(_PROBES)

        async def look(video: Path) -> list[Track] | str:
            async with few:
                try:
                    return await find_tracks(video)
                except (SubtitleError, OSError) as error:
                    return str(error)

        return await asyncio.gather(*(look(video) for video in videos))

    async def add(self, job_id: int, target: str, orders: list[Order]) -> int:
        """Returns how many were added. The others are already in the queue."""
        self._require_model(self._settings.current)
        if target not in NAMES or any(o.source and o.source not in NAMES for o in orders):
            raise Refused("This language is not known")
        if any(order.source == target for order in orders):
            raise Refused(f"This already is {NAMES[target]}")
        title, videos = await self._jobs.videos(job_id)
        known = {str(video): video for video in videos}
        if any(order.video not in known for order in orders):
            raise Refused("This video is no longer there")
        found = await self._look_at([known[order.video] for order in orders])
        for order, tracks in zip(orders, found, strict=True):
            if isinstance(tracks, str):
                raise Refused(f"{known[order.video].name}: {tracks}")
            track = next((track for track in tracks if track.id == order.track), None)
            if not track:
                raise Refused(f"{known[order.video].name}: this subtitle is no longer there")
            if not track.is_text:
                raise Refused("This subtitle consists of pictures, which cannot be translated")
        added = 0
        for order in orders:
            if any(
                (item.video, item.target) == (order.video, target) and item.state != "done"
                for item in self._items.values()
            ):
                continue
            item = await self._db.insert_translation(
                title=title,
                video=order.video,
                track=order.track,
                source=order.source,
                target=target,
            )
            self._items[item.id] = item
            added += 1
        log.info("%s: %d subtitles to translate to %s", title, added, NAMES[target])
        self._new.set()
        self._changed.set()
        return added

    async def retry(self, item_id: int) -> None:
        item = self._find(item_id)
        if item.state != "failed":
            raise Refused("Only a failed translation can be retried")
        await self._db.update_translation(item, state="waiting", error=None)
        self._new.set()
        self._changed.set()

    async def remove(self, item_id: int) -> None:
        """Cancel it, or take it off the list. A finished file stays."""
        item = self._items.pop(item_id, None) or self._find(item_id)
        if self._running == item_id and self._task:
            self._task.cancel()
            await asyncio.wait({self._task})
        await self._db.delete_translation(item)
        self._changed.set()

    def _find(self, item_id: int) -> Translation:
        if item := self._items.get(item_id):
            return item
        raise NotFound("This translation is no longer in the list")

    # The work

    async def _work_forever(self) -> None:
        while True:
            self._new.clear()
            item = next((i for i in self._items.values() if i.state == "waiting"), None)
            if not item:
                await self._new.wait()
                continue
            self._running = item.id
            self._task = asyncio.create_task(self._run(item))
            await asyncio.wait({self._task})
            self._running = self._task = self._translator = None
            self._changed.set()

    async def _run(self, item: Translation) -> None:
        name = Path(item.video).name
        try:
            try:
                await self._translate(item, name)
            except (LLMError, SubtitleError, Refused) as error:
                await self._fail(item, name, str(error))
            except OSError as error:
                await self._fail(item, name, error.strerror or str(error))
            except Exception:
                log.exception("%s: unexpected error while translating", name)
                await self._fail(item, name, "Unexpected error, the log has the details")
        except aiosqlite.Error as error:
            log.error("%s: cannot save that it failed: %s", name, error)
            item.state, item.error = "failed", "The database cannot be written to"

    async def _fail(self, item: Translation, name: str, reason: str) -> None:
        log.error("%s: not translated: %s", name, reason)
        await self._db.update_translation(item, state="failed", error=reason)

    async def _translate(self, item: Translation, name: str) -> None:
        settings = self._settings.current
        self._require_model(settings)
        video, already, started = Path(item.video), item.seconds, time.monotonic()
        subject = _subject(video, item.target, settings.model)
        log.info("%s: translating to %s with %s", name, NAMES[item.target], settings.model)

        if saved := await self._db.saved_translation(item):
            raw = json.loads(saved)
            cues = [Cue(**cue) for cue in raw["cues"]]
            work = Work.from_dict(raw["work"])
        else:
            track = next((t for t in await find_tracks(video) if t.id == item.track), None)
            if not track:
                raise SubtitleError("This subtitle is no longer there")
            cues = await read_cues(video, track)
            work = Work(notes=await self._db.notes(subject) if subject else "")
        plain_cues = [asdict(cue) for cue in cues]

        async def save(work: Work) -> None:
            text = json.dumps({"cues": plain_cues, "work": work.to_dict()}, ensure_ascii=False)
            seconds = already + time.monotonic() - started
            await self._db.update_translation(item, saved=text, seconds=seconds)

        async with Model(settings) as model:
            self._translator = translator = Translator(
                model,
                cues,
                source=item.source,
                target=item.target,
                work=work,
                save=save,
                pace=self._pace.get(settings.model),
            )
            texts = await translator.run()
        output = await asyncio.to_thread(write_next_to, video, item.target, to_srt(cues, texts))
        if pace := translator.progress.pace:
            self._pace[settings.model] = pace
            self._usual = translator.progress.whole()
        if subject and work.notes:
            await self._db.save_notes(subject, work.notes)
        remark = None
        if left := len(work.untranslated):
            remark = f"{left} of {len(cues)} lines could not be translated and are as they were"
        await self._db.update_translation(
            item,
            state="done",
            output=str(output),
            model=settings.model,
            remark=remark,
            seconds=already + time.monotonic() - started,
            finished_at=time.time(),
            saved=None,
        )
        log.info("%s: translated, written to %s", name, output)

    # What the browsers see

    async def next_view(self, last: dict[str, Any]) -> dict[str, Any]:
        """Wait until there is something else to see than last."""
        while (view := self.view()) == last:
            try:
                await asyncio.wait_for(self._changed.wait(), 1)
            except TimeoutError:
                pass
            self._changed.clear()
        return view

    def view(self) -> dict[str, Any]:
        items, ahead = [], 0.0
        usual = self._usual
        for item in self._items.values():
            running = item.id == self._running and item.state == "waiting"
            view = {
                "id": item.id,
                "title": item.title,
                "name": Path(item.video).name,
                "source": NAMES.get(item.source),
                "target": NAMES.get(item.target, item.target),
                "state": "running" if running else item.state,
                "phase": None,
                "fraction": None,
                "seconds_left": None,
                "error": item.error,
                "output": item.output and Path(item.output).name,
                "model": item.model,
                "remark": item.remark,
                "seconds": round(item.seconds),
                "finished_at": item.finished_at,
            }
            if running:
                view["phase"] = "reading"
                if self._translator:
                    progress = self._translator.progress
                    left = progress.seconds_left
                    view |= {"phase": progress.phase, "fraction": round(progress.fraction, 4)}
                    usual = progress.whole() or usual
                    ahead = left if left is not None and ahead is not None else None
                else:
                    ahead = usual
                view["seconds_left"] = None if ahead is None else round(ahead)
            elif item.state == "waiting":
                ahead = ahead + usual if usual and ahead is not None else None
                view["seconds_left"] = None if ahead is None else round(ahead)
            items.append(view)
        return {"items": items}


def _subject(video: Path, target: str, model: str) -> str | None:
    """Episodes of the same show share their notes."""
    found = guess(video.name)
    if not found.show or not found.episodes:
        return None
    return f"{found.show.casefold()}|{target}|{model}"
