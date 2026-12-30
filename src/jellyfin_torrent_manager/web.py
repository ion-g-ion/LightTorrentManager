"""The web server: the page, the API behind its buttons, and the live updates."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Config
from .db import Action, Database
from .jobs import JobManager, NotFound, Refused
from .languages import NAMES
from .llm import LLMError, LLMSettings
from .logs import LiveLog
from .torrents import MAX_TORRENT_BYTES, Engine, TorrentError
from .translations import Order, TranslationManager

log = logging.getLogger(__name__)


class Choice(BaseModel):
    action: Action
    destination: str | None = None


class Change(Choice):
    """show and season only change if they are sent. null goes back to what the names say."""

    show: str | None = Field(None, max_length=150)
    season: int | None = Field(None, ge=0, le=9999)


class MagnetLink(Choice):
    link: str


class NewTranslations(BaseModel):
    job_id: int
    target: str
    orders: list[Order] = Field(min_length=1, max_length=1000)


def create_app(config: Config, live_log: LiveLog) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        log.info("Starting. Downloads go to %s", config.download_dir)
        for destination in config.destinations:
            if not destination.path.is_dir():
                log.warning(
                    "The destination %s does not exist right now: %s",
                    destination.name,
                    destination.path,
                )
        async with Database.open(config.data_dir / "jobs.sqlite3") as db:
            engine = Engine(
                config.download_dir,
                port=config.torrent_port,
                upnp=config.upnp,
                peer_discovery=config.peer_discovery,
                max_upload_kb=config.max_upload_kb,
            )
            try:
                app.state.jobs = JobManager(config, db, engine)
                await app.state.jobs.start()
                app.state.translations = TranslationManager(config.data_dir, db, app.state.jobs)
                await app.state.translations.start()
                yield
                await app.state.translations.close()
                await app.state.jobs.close()
            finally:
                await engine.close()
        log.info("Closed")

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SameSiteOnly, allowed_origins=config.allowed_origins)

    def jobs() -> JobManager:
        return app.state.jobs

    def translations() -> TranslationManager:
        return app.state.translations

    def llm_settings(form: dict[str, Any]) -> LLMSettings:
        """What is filled in on the page. Without a key in it, the saved one is used."""
        form = {name: value for name, value in form.items() if name != "has_key"}
        forget = form.pop("forget_key", False) is True
        try:
            new = LLMSettings.model_validate(form)
        except ValidationError as error:
            problem = error.errors()[0]
            where = ".".join(str(part) for part in problem["loc"])
            reason = problem["msg"].removeprefix("Value error, ")
            raise Refused(f"{where}: {reason}") from None
        return translations().with_saved_key(new, forget=forget)

    @app.exception_handler(LLMError)
    async def no_answer(_: Request, error: LLMError) -> JSONResponse:
        return JSONResponse({"error": str(error)}, 502)

    @app.exception_handler(Refused)
    async def refused(_: Request, error: Refused) -> JSONResponse:
        return JSONResponse({"error": str(error)}, 404 if isinstance(error, NotFound) else 409)

    @app.exception_handler(TorrentError)
    async def bad_torrent(_: Request, error: TorrentError) -> JSONResponse:
        return JSONResponse({"error": str(error)}, 422)

    @app.post("/api/torrents", status_code=201)
    async def add_torrent(
        file: UploadFile,
        action: Annotated[Action, Form()],
        destination: Annotated[str | None, Form()] = None,
    ) -> dict:
        data = await file.read(MAX_TORRENT_BYTES + 1)
        if len(data) > MAX_TORRENT_BYTES:
            raise TorrentError("This file is too big to be a .torrent file")
        job = await jobs().add_torrent_file(data, action, destination)
        return jobs().view(job)

    @app.post("/api/magnets", status_code=201)
    async def add_magnet(new: MagnetLink) -> dict:
        job = await jobs().add_magnet(new.link, new.action, new.destination)
        return jobs().view(job)

    @app.patch("/api/jobs/{job_id}")
    async def change(job_id: int, choice: Change) -> dict:
        series = choice.model_dump(include=choice.model_fields_set & {"show", "season"})
        job = await jobs().change(job_id, choice.action, choice.destination, **series)
        return jobs().view(job)

    @app.post("/api/jobs/{job_id}/retry")
    async def retry(job_id: int) -> dict:
        return jobs().view(await jobs().retry(job_id))

    @app.post("/api/jobs/{job_id}/stop-seeding")
    async def stop_seeding(job_id: int) -> dict:
        return jobs().view(await jobs().stop_seeding(job_id))

    @app.delete("/api/jobs/{job_id}", status_code=204)
    async def remove(job_id: int, delete_files: bool = False) -> None:
        await jobs().remove(job_id, delete_files=delete_files)

    @app.get("/api/jobs/{job_id}/subtitles")
    async def subtitles(job_id: int) -> list[dict]:
        return await translations().subtitles(job_id)

    @app.post("/api/translations", status_code=201)
    async def translate(new: NewTranslations) -> dict:
        return {"added": await translations().add(new.job_id, new.target, new.orders)}

    @app.post("/api/translations/{item_id}/retry", status_code=204)
    async def retry_translation(item_id: int) -> None:
        await translations().retry(item_id)

    @app.delete("/api/translations/{item_id}", status_code=204)
    async def remove_translation(item_id: int) -> None:
        await translations().remove(item_id)

    @app.get("/api/llm")
    async def get_llm() -> dict:
        return translations().settings() | {"languages": NAMES}

    @app.put("/api/llm")
    async def save_llm(form: dict[str, Any]) -> dict:
        await translations().save_settings(llm_settings(form))
        return translations().settings()

    @app.post("/api/llm/models")
    async def list_models(form: dict[str, Any]) -> dict:
        settings = llm_settings(form)
        models = await translations().models(settings)
        return {"address": settings.address, "models": models}

    @app.post("/api/llm/test")
    async def test_llm(form: dict[str, Any]) -> dict:
        return await translations().try_out(llm_settings(form))

    @app.websocket("/ws/translations")
    async def translation_updates(socket: WebSocket) -> None:
        await socket.accept()
        last = translations().view()

        async def next_view() -> dict:
            nonlocal last
            last = await translations().next_view(last)
            return last

        await _stream(socket, last, next_view)

    @app.websocket("/ws")
    async def updates(socket: WebSocket) -> None:
        await socket.accept()
        with jobs().watch() as (snapshot, changes):
            await _stream(socket, snapshot, changes.get)

    @app.websocket("/ws/log")
    async def log_updates(socket: WebSocket) -> None:
        await socket.accept()
        with live_log.watch() as (history, lines):

            async def next_lines() -> dict:
                entries = [await lines.get()]
                while not lines.empty():
                    entries.append(lines.get_nowait())
                return {"lines": entries}

            await _stream(socket, {"lines": history}, next_lines)

    app.mount("/", _Page(directory=Path(__file__).parent / "static", html=True))
    return app


async def _stream(socket: WebSocket, first: dict, following: Callable[[], Awaitable]) -> None:
    """Send messages until the browser goes away."""

    async def send() -> None:
        message = first
        while message is not None:
            await socket.send_json(message)
            message = await following()
        await socket.close(1013)  # too slow: the page connects again and gets a fresh list

    sender = asyncio.create_task(send())
    try:
        async for _ in socket.iter_text():  # nothing is expected; this ends on a disconnect
            pass
    finally:
        sender.cancel()
        for result in await asyncio.gather(sender, return_exceptions=True):
            if isinstance(result, Exception) and not isinstance(
                result, WebSocketDisconnect | RuntimeError
            ):
                raise result


class _Page(StaticFiles):
    """Has browsers check for a newer version of the page, so an update is never half old."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


class SameSiteOnly:
    """Refuses requests that another website makes through the user's browser.

    There is no login, so without this any page on the internet could add torrents.
    """

    def __init__(self, app: ASGIApp, allowed_origins: list[str]) -> None:
        self._app = app
        self._allowed = {_host(origin) for origin in allowed_origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket" or (
            scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS")
        ):
            headers = Headers(scope=scope)
            origin = headers.get("origin")  # browsers always send it with such requests
            if origin is not None and not self._is_ours(origin, headers):
                log.warning(
                    "Refused a request from %s, because this page is at %s."
                    " If that is the address of your proxy, add it to allowed_origins",
                    origin,
                    headers.get("host"),
                )
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    refusal = JSONResponse({"error": "Requests from other sites are refused"}, 403)
                    await refusal(scope, receive, send)
                return
        await self._app(scope, receive, send)

    def _is_ours(self, origin: str, headers: Headers) -> bool:
        # Another site cannot fake X-Forwarded-Host: browsers ask for permission first.
        forwarded = headers.get("x-forwarded-host", "").split(",")[0].strip()
        ours = {_host(f"//{host}") for host in (headers.get("host"), forwarded) if host}
        return _host(origin) in ours | self._allowed


def _host(address: str) -> str:
    """Host and port, without the port if it is the usual one."""
    host = urlsplit(address if "//" in address else f"//{address}").netloc.lower()
    return host.removesuffix(":443").removesuffix(":80")
