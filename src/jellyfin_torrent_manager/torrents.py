"""Everything that talks to libtorrent."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import libtorrent as lt

from .files import Contents

log = logging.getLogger(__name__)

POLL_SECONDS = 0.5
MAX_TORRENT_BYTES = 10_000_000
ANNOUNCE_SKIPPED = 180  # number of this error in libtorrent
ANSWER_SECONDS = 600  # flushing a big download to a slow disk can take minutes

_CHECKING = {
    lt.torrent_status.checking_files,
    lt.torrent_status.checking_resume_data,
    lt.torrent_status.queued_for_checking,
    lt.torrent_status.allocating,
}
_DHT_NODES = (
    "dht.libtorrent.org:25401,router.bittorrent.com:6881,"
    "dht.transmissionbt.com:6881,router.utorrent.com:6881"
)


class TorrentError(Exception):
    """Something is wrong with a torrent, in words for the user."""


@dataclass(frozen=True)
class NewTorrent:
    info_hash: str
    name: str
    size: int | None
    resume_data: bytes


@dataclass
class Progress:
    phase: str = "starting"  # then: metadata, checking, downloading, complete
    done: int = 0
    total: int = 0
    down: int = 0  # bytes per second
    up: int = 0
    peers: int = 0
    uploaded: int = 0

    @property
    def fraction(self) -> float:
        return self.done / self.total if self.total else 0.0


@dataclass
class _Torrent:
    handle: lt.torrent_handle
    progress: Progress = field(default_factory=Progress)
    checked: bool = False
    removed: bool = False
    error: str | None = None
    tracker_errors: set[tuple[str, str]] = field(default_factory=set)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    async def until(self, condition: Callable[[], bool]) -> None:
        while not condition():
            if self.removed:
                raise TorrentError("The torrent was stopped")
            if self.error:
                raise TorrentError(self.error)
            await self.changed.wait()


# The resume data of libtorrent is used to store torrents. It contains the whole torrent (or
# the magnet link), so it is all that is needed to start it again.


def read_torrent_file(data: bytes) -> NewTorrent:
    try:
        return _new_torrent(lt.load_torrent_buffer(data))
    except RuntimeError as error:
        raise TorrentError(f"This is not a valid .torrent file ({_reason(error)})") from None


def read_magnet(link: str) -> NewTorrent:
    try:
        return _new_torrent(lt.parse_magnet_uri(link.strip()))
    except RuntimeError as error:
        raise TorrentError(f"This is not a valid magnet link ({_reason(error)})") from None


def _new_torrent(params: lt.add_torrent_params) -> NewTorrent:
    params.file_priorities = []  # a magnet link can ask for only some files; always take all
    hashes = params.ti.info_hashes() if params.ti else params.info_hashes
    info_hash = str(hashes.get_best())
    contents = _contents(params.ti) if params.ti else None
    return NewTorrent(
        info_hash=info_hash,
        name=contents.top if contents else params.name or f"Magnet link {info_hash[:8]}",
        size=contents.size if contents else None,
        resume_data=lt.write_resume_data_buf(params),
    )


def contents_of(resume_data: bytes) -> Contents:
    info = lt.read_resume_data(resume_data).ti
    if info is None:
        raise TorrentError("The details of this magnet link are not known yet")
    return _contents(info)


def _contents(info: lt.torrent_info) -> Contents:
    storage = info.files()
    files = tuple(
        (storage.file_path(index), storage.file_size(index))
        for index in range(storage.num_files())
        if not storage.file_flags(index) & lt.file_flags_t.flag_pad_file
    )
    if not files:
        raise TorrentError("This torrent contains no files")
    return Contents(top=Path(files[0][0]).parts[0], files=files)


def _reason(error: RuntimeError) -> str:
    return str(error).partition(" [")[0]  # drop libtorrent's internal error number


class Engine:
    """The libtorrent session. Torrents are known by the id of their job."""

    def __init__(
        self, folder: Path, *, port: int, upnp: bool, peer_discovery: bool, max_upload_kb: int
    ) -> None:
        self._folder = folder
        self._torrents: dict[int, _Torrent] = {}
        self._ids: dict[lt.torrent_handle, int] = {}
        self._answers: dict[tuple[str, lt.torrent_handle], asyncio.Future] = {}
        categories = lt.alert_category
        self._session = lt.session(
            {
                "listen_interfaces": f"0.0.0.0:{port},[::]:{port}",
                "enable_upnp": upnp,
                "enable_natpmp": upnp,
                "enable_dht": peer_discovery,
                "enable_lsd": peer_discovery,
                "dht_bootstrap_nodes": _DHT_NODES,
                "upload_rate_limit": max_upload_kb * 1000,
                "stop_tracker_timeout": 2,  # do not keep the app from closing
                "alert_queue_size": 20_000,
                "alert_mask": categories.error
                | categories.status
                | categories.storage
                | categories.port_mapping,
            }
        )
        self._poller = asyncio.create_task(self._poll_forever())

    def __contains__(self, job_id: int) -> bool:
        return job_id in self._torrents

    def progress(self, job_id: int) -> Progress | None:
        torrent = self._torrents.get(job_id)
        return torrent.progress if torrent else None

    def start(self, job_id: int, resume_data: bytes, *, hold: bool, recheck: bool = False) -> None:
        """Add a torrent to the session.

        hold: never write anything. Used until the name of a new torrent has been checked, and
        for finished ones, which must not download again if their files are gone.
        recheck: do not trust the saved progress, look at the files instead.
        """
        params = lt.read_resume_data(resume_data)
        params.save_path = str(self._folder)
        flags = lt.torrent_flags
        # Auto-managed torrents are put in a queue: only 3 would download at the same time.
        params.flags &= ~(flags.auto_managed | flags.paused | flags.upload_mode)
        params.flags |= flags.duplicate_is_error
        if hold:
            params.flags |= flags.upload_mode
        if recheck:  # without a list of finished pieces, libtorrent checks the files itself
            params.have_pieces = []
            params.verified_pieces = []
            params.unfinished_pieces = {}
        try:
            handle = self._session.add_torrent(params)
        except RuntimeError as error:
            raise TorrentError(f"The torrent cannot be started ({_reason(error)})") from None
        self._torrents[job_id] = _Torrent(handle)
        self._ids[handle] = job_id

    def release(self, job_id: int) -> None:
        """Let a torrent that was started on hold download."""
        self._torrents[job_id].handle.unset_flags(lt.torrent_flags.upload_mode)

    async def checked(self, job_id: int) -> None:
        """Wait until the details are known and the files on disk have been looked at."""
        torrent = self._torrents[job_id]
        await torrent.until(lambda: torrent.checked)

    async def complete(self, job_id: int) -> None:
        torrent = self._torrents[job_id]
        await torrent.until(lambda: torrent.progress.phase == "complete")

    async def trouble(self, job_id: int) -> str | None:
        """Wait until a finished torrent can no longer be shared. None: it was stopped."""
        torrent = self._torrents[job_id]
        try:
            await torrent.until(lambda: torrent.checked and torrent.progress.phase == "downloading")
        except TorrentError as error:
            return None if torrent.removed else str(error)
        return "its files are no longer in the download folder"

    async def flush(self, job_id: int) -> None:
        """Have everything that was downloaded written to the files."""
        handle = self._torrents[job_id].handle
        await self._ask("flush", handle, handle.flush_cache)

    async def save(self, job_id: int) -> bytes:
        """The current resume data."""
        handle = self._torrents[job_id].handle
        flags = lt.save_resume_flags_t.save_info_dict
        return await self._ask("save", handle, lambda: handle.save_resume_data(flags))

    async def stop(self, job_id: int) -> None:
        """Take a torrent out of the session. Its files stay where they are."""
        torrent = self._torrents.pop(job_id, None)
        if not torrent:
            return
        torrent.removed = True
        torrent.notify()
        handle = torrent.handle
        try:
            await self._ask("remove", handle, lambda: self._session.remove_torrent(handle))
        finally:
            self._ids.pop(handle, None)

    def pause(self) -> None:
        """Stop all traffic."""
        self._session.pause()

    async def close(self) -> None:
        self._poller.cancel()
        await asyncio.gather(self._poller, return_exceptions=True)
        self._torrents.clear()
        self._ids.clear()
        del self._session  # says goodbye to the trackers, for at most stop_tracker_timeout

    async def _ask(self, what: str, handle: lt.torrent_handle, request: Callable[[], None]):
        """Send a request to libtorrent and wait for its answer, which arrives as an alert."""
        key = (what, handle)
        answer = self._answers.get(key)
        if answer is None:
            try:
                request()
            except RuntimeError as error:
                raise TorrentError(f"The torrent is gone ({_reason(error)})") from None
            answer = self._answers[key] = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(asyncio.shield(answer), ANSWER_SECONDS)
        except TimeoutError:
            raise TorrentError(f"libtorrent did not answer in time ({what})") from None

    def _answer(self, what: str, handle: lt.torrent_handle, result=None) -> None:
        answer = self._answers.pop((what, handle), None)
        if answer and not answer.done():
            if isinstance(result, Exception):
                answer.set_exception(result)
            else:
                answer.set_result(result)

    async def _poll_forever(self) -> None:
        while True:
            self._session.post_torrent_updates()
            # Alerts are only valid until the next pop_alerts, so nothing may keep them.
            for alert in self._session.pop_alerts():
                try:
                    self._handle(alert)
                except Exception:  # must not cost the other alerts
                    log.exception("Unexpected error in the torrent engine")
            await asyncio.sleep(POLL_SECONDS)

    def _handle(self, alert: lt.alert) -> None:
        match alert:
            case lt.state_update_alert():
                for status in alert.status:
                    self._update(status)
            case lt.torrent_checked_alert():
                if torrent := self._find(alert):
                    # The status that arrived before this may be from before the check.
                    self._update(torrent.handle.status())
                    torrent.checked = True
                    torrent.notify()
            case lt.cache_flushed_alert():
                self._answer("flush", alert.handle)
            case lt.save_resume_data_alert():
                self._answer("save", alert.handle, lt.write_resume_data_buf(alert.params))
            case lt.save_resume_data_failed_alert():
                error = TorrentError(f"The progress cannot be saved ({alert.error.message()})")
                self._answer("save", alert.handle, error)
            case lt.torrent_removed_alert():
                self._answer("remove", alert.handle)
            case lt.file_error_alert():
                self._break(alert, f"{alert.error.message()}: {alert.filename()}")
            case lt.torrent_error_alert():
                self._break(alert, alert.error.message())
            case lt.fastresume_rejected_alert():
                log.warning(
                    "%s: the saved progress does not match the files (%s), checking them",
                    alert.torrent_name,
                    alert.error.message(),
                )
            case lt.tracker_error_alert():
                self._tracker_error(alert)
            case lt.listen_failed_alert():
                log.warning("Torrent connections: %s", alert.message())
            case lt.portmap_alert():
                log.info("The router opened port %s for torrents", alert.external_port)
            case lt.portmap_error_alert():
                log.info("The router did not open a port for torrents: %s", alert.error.message())
            case lt.alerts_dropped_alert():
                log.warning("libtorrent was too busy to report everything")
                for torrent in self._torrents.values():
                    self._update(torrent.handle.status())

    def _find(self, alert: lt.torrent_alert) -> _Torrent | None:
        return self._torrents.get(self._ids.get(alert.handle, -1))

    def _update(self, status: lt.torrent_status) -> None:
        torrent = self._torrents.get(self._ids.get(status.handle, -1))
        if not torrent:
            return
        if not status.has_metadata:
            phase = "metadata"
        elif status.state in _CHECKING:
            phase = "checking"
        elif status.is_finished:
            phase = "complete"
        else:
            phase = "downloading"
        torrent.progress = Progress(
            phase=phase,
            # While checking, total_done says what was found so far and progress how far it is.
            done=int(status.progress * status.total_wanted)
            if phase == "checking"
            else status.total_wanted_done,
            total=status.total_wanted,
            down=status.download_payload_rate,
            up=status.upload_payload_rate,
            peers=status.num_peers,
            uploaded=status.all_time_upload,
        )
        torrent.notify()

    def _break(self, alert: lt.torrent_alert, reason: str) -> None:
        if torrent := self._find(alert):
            torrent.error = reason
            torrent.notify()

    def _tracker_error(self, alert: lt.tracker_error_alert) -> None:
        torrent = self._find(alert)
        # Every network card asks the tracker. Those that cannot reach it are skipped, which is
        # normal as long as another one can.
        if not torrent or alert.error.value() == ANNOUNCE_SKIPPED:
            return
        # Only the host: the full address of a private tracker contains a personal key.
        host = urlsplit(alert.tracker_url()).hostname or "?"
        reason = alert.failure_reason() or alert.error.message()
        if (host, reason) not in torrent.tracker_errors:  # it repeats on every attempt
            torrent.tracker_errors.add((host, reason))
            log.warning("%s: tracker %s: %s", alert.torrent_name, host, reason)
