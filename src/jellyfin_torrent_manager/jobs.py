"""The jobs: what happens to a torrent from being added until it is in its destination."""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

from .config import Config, Destination
from .db import Action, AlreadyListed, Database, Job, State, Step
from .files import holds_data
from .series import (
    Plan,
    Reading,
    SeriesError,
    clean_name,
    find_videos,
    make_plan,
    read,
    seasons_text,
)
from .torrents import (
    Engine,
    NewTorrent,
    TorrentError,
    contents_of,
    read_magnet,
    read_torrent_file,
)
from .transfer import (
    DestinationLocks,
    Interrupted,
    SeriesTransfer,
    Transfer,
    TransferError,
    files_placed,
)

log = logging.getLogger(__name__)

SAVE_ON_CLOSE_SECONDS = 60
_FIRST_STEP = {Action.NONE: None, Action.MOVE: Step.RENAME, Action.COPY: Step.COPY}


class JobError(Exception):
    """Why a job failed, in words for the user."""


class Refused(Exception):
    """A request that does not fit the state the job is in. The message is for the user."""


class NotFound(Refused):
    pass


@dataclass
class _Live:
    """The part of a job that only exists while the app runs."""

    # Held for every change of state, so that two clicks, or a click and the end of the
    # download, cannot get in each other's way.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task | None = None
    transfer: Transfer | None = None
    finishing: bool = False
    sent: dict[str, Any] | None = None  # what the browsers know
    samples: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=6))
    logged_tenth: int = 0
    reading: Reading | None = None  # what the names in the torrent say about a series
    preview: dict[str, Any] | None = None  # where the episodes would go
    previewing: asyncio.Task | None = None

    @property
    def copy_speed(self) -> int:
        """Bytes per second over the last few seconds."""
        if len(self.samples) < 2:
            return 0
        (start, before), (end, after) = self.samples[0], self.samples[-1]
        return int((after - before) / (end - start)) if end > start else 0


class JobManager:
    def __init__(self, config: Config, db: Database, engine: Engine) -> None:
        self._config = config
        self._db = db
        self._engine = engine
        self._jobs: dict[int, Job] = {}
        self._live: dict[int, _Live] = {}
        self._destinations: defaultdict[Path, DestinationLocks] = defaultdict(DestinationLocks)
        self._claiming = asyncio.Lock()
        self._closing = asyncio.Event()
        self._wake = asyncio.Event()
        self._viewers: set[asyncio.Queue] = set()
        self._publisher: asyncio.Task | None = None

    # Starting and closing

    async def start(self) -> None:
        """Continue everything that was not finished, and seed what was being seeded."""
        closed_normally = await self._db.begin_run()
        for job in await self._db.jobs():
            self._jobs[job.id] = job
            self._live[job.id] = _Live()
        unfinished = [
            job
            for job in self._jobs.values()
            if job.state in (State.DOWNLOADING, State.TRANSFERRING)
        ]
        if unfinished and not closed_normally:
            log.warning(
                "The app was not closed normally last time."
                " Unfinished downloads are checked before they continue"
            )
        for job in self._jobs.values():
            if job in unfinished:
                log.info("%s: continuing (%s)", job.name, job.step or job.state)
            if job in unfinished or self._is_shared(job):
                self._launch(job, recheck=not closed_normally)
            self._preview(job)
        self._publisher = asyncio.create_task(self._publish_forever())

    async def close(self) -> None:
        log.info("Closing: saving the progress")
        self._closing.set()
        tasks = [live.task for live in self._live.values() if live.task]
        for live in self._live.values():
            # A move or copy stops by itself at the next point where it is safe.
            if live.task and not live.transfer:
                live.task.cancel()
            if live.previewing:
                live.previewing.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        self._engine.pause()
        # Without a claimed name nothing was downloaded yet, so there is nothing to save.
        jobs = [job for job in self._jobs.values() if job.top and job.id in self._engine]
        try:
            async with asyncio.timeout(SAVE_ON_CLOSE_SECONDS):
                saved = await asyncio.gather(*(self._save_progress(job) for job in jobs))
        except TimeoutError:
            saved = [False]
        if all(saved):
            await self._db.end_run()
        else:
            log.warning("Not all progress was saved. The files are checked on the next start")
        await _cancel(self._publisher)

    async def _save_progress(self, job: Job) -> bool:
        try:
            if job.state == State.DOWNLOADING:
                await self._engine.flush(job.id)
            resume_data = await self._engine.save(job.id)
            if job.state == State.DOWNLOADING:
                # The saved progress is trusted next time, so it has to be true.
                contents = contents_of(resume_data)
                await asyncio.to_thread(contents.sync, self._config.download_dir, partial=True)
            await self._db.update(job, resume_data=resume_data)
        except (TorrentError, OSError, aiosqlite.Error) as error:
            log.warning("%s: progress not saved: %s", job.name, error)
            return False
        return True

    # What the user can do

    async def add_torrent_file(self, data: bytes, action: Action, destination: str | None) -> Job:
        return await self._add(read_torrent_file(data), action, destination)

    async def add_magnet(self, link: str, action: Action, destination: str | None) -> Job:
        return await self._add(read_magnet(link), action, destination)

    async def _add(self, new: NewTorrent, action: Action, destination: str | None) -> Job:
        destination = self._check_choice(action, destination)
        try:
            job = await self._db.insert(
                info_hash=new.info_hash,
                name=new.name,
                size=new.size,
                action=action,
                destination=destination,
                resume_data=new.resume_data,
            )
        except AlreadyListed:
            raise Refused(f"“{new.name}” is already in the list") from None
        self._jobs[job.id] = job
        self._live[job.id] = _Live()
        log.info("%s: added, afterwards: %s", job.name, _describe_choice(job))
        self._launch(job)
        self._preview(job)
        self._wake.set()
        return job

    async def change(
        self, job_id: int, action: Action, destination: str | None, **series: str | int | None
    ) -> Job:
        """Change what happens after the download. series can have a show and a season."""
        if series.get("show") is not None:
            series["show"] = clean_name(series["show"]) or None
        destination = self._check_choice(action, destination)
        async with self._locked(job_id) as (job, _):
            if not self._can_change(job):
                raise Refused("It is too late to change this")
            changes: dict[str, Any] = {"action": action, "destination": destination, **series}
            if all(getattr(job, name) == value for name, value in changes.items()):
                return job
            if job.step:  # a failed move or copy starts over with the new choice
                if await self._is_partly_placed(job):
                    raise Refused(
                        "Some of the episodes are already in the library. Press Retry to finish"
                    )
                await self._discard_partial_copy(job)
                changes |= {"step": _FIRST_STEP[action], "copy_file": 0, "copy_offset": 0}
                changes["plan"] = None
            await self._db.update(job, **changes)
        self._preview(job)
        if previewing := self._live[job.id].previewing:
            # Otherwise the page can get the new preview first and then this older answer.
            await asyncio.wait({previewing})
        log.info("%s: changed, afterwards: %s", job.name, _describe_choice(job))
        self._wake.set()
        return job

    async def retry(self, job_id: int) -> Job:
        """Continue a failed job from the step that failed."""
        async with self._locked(job_id) as (job, live):
            if job.state != State.FAILED:
                raise Refused("Only a failed job can be retried")
            await _cancel(live.task)  # it may still be seeding
            state = State.TRANSFERRING if job.step else State.DOWNLOADING
            await self._db.update(job, state=state, error=None)
            log.info("%s: retrying (%s)", job.name, job.step or "download")
            self._launch(job, recheck=True)
        self._wake.set()
        return job

    async def stop_seeding(self, job_id: int) -> Job:
        async with self._locked(job_id) as (job, _):
            if job.state == State.DOWNLOADING or job.id not in self._engine:
                raise Refused("This torrent is not being seeded")
            await self._db.update(job, seed=False)
            await self._engine.stop(job.id)
        log.info("%s: seeding stopped", job.name)
        self._wake.set()
        return job

    async def remove(self, job_id: int, *, delete_files: bool) -> None:
        """Take a job off the list. Files are only deleted if asked, and never finished ones."""
        async with self._locked(job_id) as (job, live):
            if job.state == State.TRANSFERRING:
                raise Refused("Wait until the files have been moved or copied")
            if job.state == State.DONE and delete_files:
                raise Refused("The files of a finished download are not deleted")
            await _cancel(live.task)
            await _cancel(live.previewing)
            await self._engine.stop(job.id)
            if job.step:
                await self._discard_partial_copy(job)
            delete_files = delete_files and job.top is not None  # else nothing there is ours
            if delete_files:
                contents = contents_of(await self._db.resume_data(job))
                try:
                    await asyncio.to_thread(contents.delete, self._config.download_dir)
                except OSError as error:
                    # The torrent is stopped by now, so do not leave the job half alive.
                    reason = f"The files cannot be deleted. {_describe_error(error)}"
                    await self._db.update(job, state=State.FAILED, error=reason)
                    self._wake.set()
                    raise Refused(reason) from None
            await self._db.delete(job)
            del self._jobs[job.id], self._live[job.id]
        log.info("%s: removed from the list%s", job.name, ", files deleted" if delete_files else "")
        self._send({"type": "removed", "id": job.id})

    async def videos(self, job_id: int) -> tuple[str, list[Path]]:
        """The name of a finished job, and its videos wherever they are now."""
        async with self._locked(job_id) as (job, _):
            if job.state != State.DONE:
                raise Refused("Wait until this download is completed")
            contents = contents_of(await self._db.resume_data(job))
        destination = self._config.destination(job.destination)
        if job.action != Action.NONE and not destination:
            raise Refused(f"The destination “{job.destination}” is no longer in the config")
        try:
            found = await asyncio.to_thread(
                find_videos,
                contents,
                destination.path if destination else self._config.download_dir,
                show=job.show,
                sorted_by_show=destination is not None and destination.type == "series",
            )
        except (SeriesError, OSError) as error:
            raise Refused(str(error)) from None
        return job.name, found

    # The life of a job

    def _launch(self, job: Job, *, recheck: bool = False) -> None:
        self._live[job.id].task = asyncio.create_task(self._run(job, recheck))

    async def _run(self, job: Job, recheck: bool) -> None:
        """Take a job from wherever it is to the end."""
        try:
            try:
                if job.state == State.DOWNLOADING:
                    await self._download(job, recheck)
                if job.state == State.TRANSFERRING:
                    await self._transfer(job)
            except Interrupted:
                return
            except (JobError, TorrentError, TransferError, SeriesError) as error:
                await self._fail(job, str(error))
            except OSError as error:
                await self._fail(job, _describe_error(error))
            except Exception:
                log.exception("%s: unexpected error", job.name)
                await self._fail(job, "Unexpected error, the log has the details")
            if self._is_shared(job) and not self._closing.is_set():
                await self._seed(job)
        except Exception:
            log.exception("%s: unexpected error", job.name)

    async def _fail(self, job: Job, reason: str) -> None:
        log.error("%s: failed: %s", job.name, reason)
        async with self._live[job.id].lock:
            try:
                await self._db.update(job, state=State.FAILED, error=reason)
            except aiosqlite.Error as error:  # for example because the disk is full
                log.error("%s: cannot save that it failed: %s", job.name, error)
                job.state, job.error = State.FAILED, reason
            if not job.step:
                await self._engine.stop(job.id)
        self._preview(job)
        self._wake.set()

    async def _download(self, job: Job, recheck: bool) -> None:
        live = self._live[job.id]
        if job.id not in self._engine:
            resume_data = await self._db.resume_data(job)
            self._engine.start(job.id, resume_data, hold=not job.top, recheck=recheck)
        if not job.top:
            await self._claim_name(job)
        await self._engine.complete(job.id)

        live.finishing = True
        try:
            # Everything has to be safely on the disk before the database says it is done.
            await self._engine.flush(job.id)
            resume_data = await self._engine.save(job.id)
            await asyncio.to_thread(contents_of(resume_data).sync, self._config.download_dir)
        finally:
            live.finishing = False

        async with live.lock:  # until here the action could still be changed
            log.info("%s: download complete", job.name)
            changes: dict[str, Any] = {"error": None, "resume_data": resume_data}
            if job.action == Action.NONE:
                changes |= {"state": State.DONE, "finished_at": time.time()}
            else:
                changes |= {
                    "state": State.TRANSFERRING,
                    "step": _FIRST_STEP[job.action],
                    "copy_file": 0,
                    "copy_offset": 0,
                }
            await self._db.update(job, **changes)
        self._wake.set()

    async def _claim_name(self, job: Job) -> None:
        """Let a new torrent write only once it is certain that nothing else has its name.

        Two torrents with the same folder name would overwrite each other's files.
        """
        await self._engine.checked(job.id)  # a magnet link gets its details first
        resume_data = await self._engine.save(job.id)
        contents = contents_of(resume_data)
        async with self._claiming:
            if any(
                other.top == contents.top
                for other in self._jobs.values()
                if other is not job
                and not (other.state == State.DONE and other.action == Action.MOVE)
            ):
                raise JobError(
                    f"“{contents.top}” in the download folder belongs to another torrent in the list"
                )
            found = self._engine.progress(job.id).done
            path = self._config.download_dir / contents.top
            if not found and await asyncio.to_thread(holds_data, path):
                raise JobError(
                    f"The download folder already has a “{contents.top}” with other contents"
                )
            await self._db.update(
                job,
                name=contents.top,
                size=contents.size,
                top=contents.top,
                resume_data=resume_data,
            )
        if found:
            log.info("%s: found %s in the download folder", job.name, _size(found))
        self._engine.release(job.id)
        self._preview(job)
        self._wake.set()

    async def _transfer(self, job: Job) -> None:
        live = self._live[job.id]
        destination = self._config.destination(job.destination)
        if not destination:
            raise JobError(f"The destination “{job.destination}” is no longer in the config")
        moving = job.action == Action.MOVE
        if moving:
            await self._engine.stop(job.id)  # the files are about to leave
        elif self._is_shared(job):
            try:
                await self._share(job)
            except TorrentError as error:
                log.warning("%s: cannot be seeded: %s", job.name, error)

        async def save_position(step: Step, file: int, offset: int) -> None:
            await self._db.update(job, step=step, copy_file=file, copy_offset=offset)

        live.logged_tenth = 0
        live.samples.clear()
        contents = contents_of(await self._db.resume_data(job))
        common = {
            "source": self._config.download_dir,
            "destination": destination.path,
            "staging": _staging(job, destination),
            "move": moving,
            "step": job.step,
            "file": job.copy_file,
            "offset": job.copy_offset,
            "save": save_position,
            "locks": self._destinations[destination.path],
            "closing": self._closing,
        }
        if destination.type == "series":

            async def save_plan(plan: Plan, step: Step) -> None:
                await self._db.update(
                    job, plan=plan.to_json(), step=step, copy_file=0, copy_offset=0
                )

            live.transfer = SeriesTransfer(
                contents,
                plan=Plan.from_json(job.plan) if job.plan else None,
                make_plan=lambda: make_plan(
                    read(contents), destination.path, show=job.show, season=job.season
                ),
                save_plan=save_plan,
                **common,
            )
        else:
            live.transfer = Transfer(contents, **common)
        log.info("%s: %s to %s", job.name, "moving" if moving else "copying", destination.name)
        result = None
        try:
            await live.transfer.run()
            if isinstance(live.transfer, SeriesTransfer):
                result = live.transfer.plan.summary()
        finally:
            live.transfer = None
        await self._db.update(
            job,
            state=State.DONE,
            step=None,
            error=None,
            finished_at=time.time(),
            plan=None,
            result=result,
        )
        log.info(
            "%s: %s to %s%s",
            job.name,
            "moved" if moving else "copied",
            destination.path,
            f" ({result})" if result else "",
        )
        if result:  # others may have the same episodes
            for other in self._jobs.values():
                if other.destination == job.destination:
                    self._preview(other)
        self._wake.set()

    def _is_shared(self, job: Job) -> bool:
        """Whether a job should be seeding: it is complete, stays here, and was not stopped."""
        complete = job.state in (State.DONE, State.TRANSFERRING) or job.step is not None
        return complete and job.seed and job.action != Action.MOVE

    async def _share(self, job: Job) -> None:
        if job.id not in self._engine:
            self._engine.start(job.id, await self._db.resume_data(job), hold=True)

    async def _seed(self, job: Job) -> None:
        """Seed until it is stopped or no longer possible."""
        try:
            await self._share(job)
            reason = await self._engine.trouble(job.id)
        except TorrentError as error:
            reason = str(error)
        if reason:
            async with self._live[job.id].lock:
                await self._engine.stop(job.id)
                await self._db.update(job, seed=False)
            log.warning("%s: seeding stopped: %s", job.name, reason)
            self._wake.set()

    async def _discard_partial_copy(self, job: Job) -> None:
        if destination := self._config.destination(job.destination):
            folder = _staging(job, destination)
            await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)

    # Series

    async def _is_partly_placed(self, job: Job) -> bool:
        destination = self._config.destination(job.destination)
        if not job.plan or not destination:
            return False
        return await asyncio.to_thread(
            files_placed,
            Plan.from_json(job.plan),
            job.step,
            self._config.download_dir,
            _staging(job, destination),
            destination.path,
        )

    def _preview(self, job: Job) -> None:
        """Work out in the background where the episodes would go, for the page."""
        live = self._live[job.id]
        if live.previewing:
            live.previewing.cancel()
        destination = self._config.destination(job.destination)
        if not destination or destination.type != "series":
            live.preview = None
        elif self._can_change(job):
            if live.preview:  # until the new one is ready
                live.preview = live.preview | {
                    "show": job.show or live.preview["show"],
                    "season": live.preview["season"] if job.season is None else job.season,
                }
            live.previewing = asyncio.create_task(self._work_out_preview(job, live, destination))

    async def _work_out_preview(self, job: Job, live: _Live, destination: Destination) -> None:
        preview = {"show": job.show or "", "season": job.season, "seasons": "", "problem": None}
        try:
            if not live.reading:
                contents = contents_of(await self._db.resume_data(job))
                live.reading = await asyncio.to_thread(read, contents)
            seasons = {found.season for _, _, found in live.reading.episodes} - {None}
            preview["show"] = job.show or live.reading.show or ""
            if job.season is None:
                preview["season"] = next(iter(seasons)) if len(seasons) == 1 else None
                preview["seasons"] = seasons_text(sorted(seasons))
            plan = await asyncio.to_thread(
                make_plan, live.reading, destination.path, show=job.show, season=job.season
            )
            preview |= {"show": plan.show, "added": plan.added, "skipped": plan.skipped}
        except TorrentError:
            return  # a magnet link that has no details yet
        except SeriesError as error:
            preview["problem"] = str(error)
        except OSError as error:
            preview["problem"] = _describe_error(error)
        except Exception:
            log.exception("%s: cannot work out where the episodes go", job.name)
            return
        live.preview = preview
        self._wake.set()

    # What the browsers see

    @contextmanager
    def watch(self) -> Iterator[tuple[dict[str, Any], asyncio.Queue]]:
        """Gives the whole list, and a queue with every change after it."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._viewers.add(queue)
        try:
            yield (
                {
                    "type": "snapshot",
                    "destinations": [d.name for d in self._config.destinations],
                    "jobs": [self.view(job) for job in self._jobs.values()],
                },
                queue,
            )
        finally:
            self._viewers.discard(queue)

    def _send(self, message: dict[str, Any]) -> None:
        for queue in list(self._viewers):
            if queue.full():  # this browser stopped reading; None tells it to start over
                self._viewers.discard(queue)
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(message)

    async def _publish_forever(self) -> None:
        """Once a second, or right after something happened, send what has changed."""
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1)
            except TimeoutError:
                pass
            self._wake.clear()
            try:
                changed = []
                for job in self._jobs.values():
                    live = self._live[job.id]
                    if live.transfer and live.transfer.activity == "copying":
                        live.samples.append((time.monotonic(), live.transfer.done))
                    view = self.view(job)
                    self._log_progress(view, live)
                    if view != live.sent:
                        live.sent = view
                        changed.append(view)
                if changed:
                    self._send({"type": "jobs", "jobs": changed})
            except Exception:
                log.exception("Unexpected error while updating the browsers")

    def _log_progress(self, view: dict[str, Any], live: _Live) -> None:
        if view["phase"] not in ("downloading", "copying") or view["fraction"] is None:
            return
        tenth = int(view["fraction"] * 10)
        if live.logged_tenth < tenth < 10:
            speed = f" ({_size(view['speed'])}/s)" if view["speed"] else ""
            log.info("%s: %s, %d%%%s", view["name"], view["phase"], tenth * 10, speed)
        live.logged_tenth = tenth

    def view(self, job: Job) -> dict[str, Any]:
        live = self._live[job.id]
        torrent = self._engine.progress(job.id)
        phase, fraction, speed, left = None, None, 0, 0
        if job.state == State.DOWNLOADING:
            phase = "finishing" if live.finishing else torrent.phase if torrent else "starting"
            if phase == "complete":
                phase = "finishing"
            if torrent and phase in ("checking", "downloading"):
                fraction, speed = torrent.fraction, torrent.down
                left = torrent.total - torrent.done
        elif job.state == State.TRANSFERRING:
            phase = live.transfer.activity if live.transfer else "waiting"
            if live.transfer and phase == "copying":
                fraction = live.transfer.done / (live.transfer.total or 1)
                speed = live.copy_speed
                left = live.transfer.total - live.transfer.done
        seeding = job.state != State.DOWNLOADING and torrent is not None
        return {
            "id": job.id,
            "name": job.name,
            "size": job.size,
            "action": job.action,
            "destination": job.destination,
            "state": job.state,
            "error": job.error,
            "added_at": job.added_at,
            "finished_at": job.finished_at,
            "phase": phase,
            "fraction": None if fraction is None else round(fraction, 4),
            "speed": speed,
            "seconds_left": round(left / speed) if speed else None,
            "peers": torrent.peers if torrent else 0,
            "seeding": seeding,
            "upload_speed": torrent.up if torrent else 0,
            "uploaded": torrent.uploaded if torrent else 0,
            "can_change": self._can_change(job),
            "series": live.preview if self._can_change(job) else None,
            "result": job.result,
        }

    # Small helpers

    @asynccontextmanager
    async def _locked(self, job_id: int) -> AsyncIterator[tuple[Job, _Live]]:
        """Find a job and hold its lock."""
        gone = NotFound("This job is no longer in the list")
        live = self._live.get(job_id)
        if not live:
            raise gone
        async with live.lock:
            if job_id not in self._jobs:  # removed while waiting for the lock
                raise gone
            yield self._jobs[job_id], live

    def _check_choice(self, action: Action, destination: str | None) -> str | None:
        if action == Action.NONE:
            return None
        if not self._config.destination(destination):
            raise Refused(f"There is no destination called “{destination}”")
        return destination

    def _can_change(self, job: Job) -> bool:
        # During cleanup the files already are in the destination.
        return job.state == State.DOWNLOADING or (
            job.state == State.FAILED and job.step != Step.CLEANUP
        )


def _staging(job: Job, destination: Destination) -> Path:
    return destination.path / f".partial-{job.info_hash[:16]}"


def _describe_choice(job: Job) -> str:
    return "do nothing" if job.action == Action.NONE else f"{job.action} to {job.destination}"


def _describe_error(error: OSError) -> str:
    return f"{error.strerror or error}" + (f": {error.filename}" if error.filename else "")


def _size(count: int) -> str:
    return f"{count / 1e9:.1f} GB" if count >= 1e9 else f"{count / 1e6:.1f} MB"


async def _cancel(task: asyncio.Task | None) -> None:
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
