"""Talks to a language model on any server with an OpenAI-compatible address.

That includes Ollama, vLLM, llama.cpp, LM Studio and most paid services.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .languages import NAMES

log = logging.getLogger(__name__)

# A model can take minutes before the first word: it may have to be loaded first.
_TIMEOUT = httpx.Timeout(30, read=900)
_QUICK = httpx.Timeout(15)
WAIT_BEFORE_RETRY = (3, 10, 30, 60)  # seconds
MAX_THINKING = 60_000  # characters
_RESERVED = {"model", "messages", "stream", "n"}


class LLMError(Exception):
    """Why the model gave no answer, in words for the user."""


class Unreachable(LLMError):
    """It may work again in a moment."""


class LLMSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str = Field("", max_length=500)
    api_key: str = Field("", max_length=1000)
    model: str = Field("", max_length=300)
    # "" sends nothing, so the server decides.
    reasoning: Literal["", "none", "minimal", "low", "medium", "high"] = "none"
    temperature: float | None = Field(0.3, ge=0, le=2)
    extra: dict[str, Any] = {}  # anything else for the server, such as {"top_p": 0.8}
    batch: int = Field(25, ge=1, le=100)  # subtitle lines in one request
    study: bool = True  # read everything first, to note the names and terms
    target: str = "en"

    @field_validator("address")
    @classmethod
    def _address(cls, value: str) -> str:
        return normalize(value) if value.strip() else ""

    @field_validator("api_key")
    @classmethod
    def _api_key(cls, value: str) -> str:
        value = value.strip()
        if not value.isascii() or not value.isprintable():
            raise ValueError("This key has characters that no key has")
        return value

    @field_validator("target")
    @classmethod
    def _target(cls, value: str) -> str:
        if value not in NAMES:
            raise ValueError("This language is not known")
        return value

    @field_validator("extra")
    @classmethod
    def _extra(cls, value: dict[str, Any]) -> dict[str, Any]:
        if wrong := _RESERVED & set(value):
            raise ValueError(f"{', '.join(sorted(wrong))} cannot be set here")
        return value


def normalize(address: str) -> str:
    """What people type, such as 192.168.1.5:11434, as the start of every request."""
    address = address.strip()
    if "://" not in address:
        address = f"http://{address}"
    try:
        parts = urlsplit(address)
        parts.port  # noqa: B018  (complains if it is not a number)
    except ValueError:
        parts = None
    if not parts or parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("This is not a valid address. Example: http://192.168.1.5:11434")
    path = re.sub(r"/(chat/completions|models)/?$", "", parts.path).rstrip("/")
    return f"{parts.scheme}://{parts.netloc}{path or '/v1'}"


def same_server(one: str, other: str) -> bool:
    return bool(one) and urlsplit(one)[:2] == urlsplit(other)[:2]


class SettingsFile:
    """Has its own file that only the owner can read, because of the key."""

    def __init__(self, file: Path) -> None:
        self._file = file
        self.current = LLMSettings()
        try:
            self.current = LLMSettings.model_validate_json(file.read_text("utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValidationError, UnicodeDecodeError):
            # Not the error itself: it can contain the key.
            log.warning("The settings for translating cannot be read, so they start empty")

    def save(self, settings: LLMSettings) -> None:
        new = self._file.with_suffix(".new")
        new.unlink(missing_ok=True)
        descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with open(descriptor, "w", encoding="utf-8") as out:
            out.write(settings.model_dump_json(indent=2))
            out.flush()
            os.fsync(out.fileno())
        os.replace(new, self._file)
        self.current = settings


class Model:
    """A connection to the model in the settings. Use it with "async with"."""

    def __init__(self, settings: LLMSettings, *, patient: bool = True) -> None:
        """patient waits and tries again if the server is busy or restarting."""
        self.settings = settings
        self._patient = patient
        headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
        self._http = httpx.AsyncClient(headers=headers, timeout=_TIMEOUT)
        self._options: dict[str, Any] = {}
        if settings.reasoning:
            # Servers differ in how thinking is switched off, so they get both ways.
            self._options["reasoning_effort"] = settings.reasoning
            self._options["chat_template_kwargs"] = {
                "enable_thinking": settings.reasoning != "none"
            }
        if settings.temperature is not None:
            self._options["temperature"] = settings.temperature

    async def __aenter__(self) -> Model:
        return self

    async def __aexit__(self, *_) -> None:
        await self._http.aclose()

    async def names(self) -> list[str]:
        """All models that the server offers."""
        try:
            reply = await self._http.get(f"{self.settings.address}/models", timeout=_QUICK)
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise Unreachable(f"The server cannot be reached: {_reason(error)}") from None
        if reply.status_code != 200:
            raise _refusal(reply.status_code, reply.text)
        try:
            names = [str(model["id"]) for model in reply.json()["data"]]
        except (ValueError, KeyError, TypeError):
            raise LLMError(
                "Something answers at this address, but it does not look like the server of a"
                " language model"
            ) from None
        return sorted(set(names), key=str.lower)

    async def ask(
        self,
        system: str,
        user: str,
        *,
        limit: int,
        on_text: Callable[[str], None] | None = None,
    ) -> str:
        """The answer, cut off after limit characters: small models sometimes never stop."""
        body = {
            "model": self.settings.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": True,
        }
        waits = iter(WAIT_BEFORE_RETRY if self._patient else ())
        while True:
            try:
                return await self._ask_with_options(body, limit, on_text)
            except Unreachable as error:
                wait = next(waits, None)
                if wait is None:
                    raise
                log.warning("Translating: %s. Trying again in %d seconds", error, wait)
                await asyncio.sleep(wait)

    async def _ask_with_options(self, body: dict, limit: int, on_text) -> str:
        """Leaves out options that the server does not know, and remembers which."""
        options = dict(self._options)
        first: _Rejected | None = None
        while True:
            try:
                text = await self._stream(body | options | self.settings.extra, limit, on_text)
            except _Rejected as error:
                first = first or error
                if not options:
                    raise LLMError(str(first)) from None
                named = [name for name in options if name in str(error)]
                options.pop(named[0] if named else list(options)[-1])
                continue
            if dropped := [name for name in self._options if name not in options]:
                log.warning("The server of the model does not accept %s", " and ".join(dropped))
                self._options = options
            return text

    async def _stream(self, body: dict, limit: int, on_text) -> str:
        text, thinking = "", 0
        try:
            async with self._http.stream(
                "POST", f"{self.settings.address}/chat/completions", json=body
            ) as reply:
                if reply.status_code != 200:
                    await reply.aread()
                    raise _refusal(reply.status_code, reply.text)
                async for line in reply.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    message = json.loads(data)
                    if error := message.get("error"):
                        raise LLMError(f"The model stopped with an error: {_message(error)}")
                    delta = (message.get("choices") or [{}])[0].get("delta") or {}
                    thought = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    thinking += len(thought)
                    text += delta.get("content") or ""
                    visible = without_thinking(text)
                    if max(thinking, len(text) - len(visible)) > MAX_THINKING:
                        raise LLMError(
                            "The model keeps thinking without an answer. Choose less reasoning"
                        )
                    if on_text:
                        on_text(visible)
                    if len(visible) > limit:
                        break
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise Unreachable(f"The connection to the model failed: {_reason(error)}") from None
        except (ValueError, AttributeError, TypeError):
            raise LLMError("The server of the model gave an answer that makes no sense") from None
        return without_thinking(text)


def without_thinking(text: str) -> str:
    """Some servers send the thoughts of the model as part of the answer."""
    start = text.lstrip()
    if start.startswith("<think>"):
        return start.partition("</think>")[2].lstrip()
    return text


class _Rejected(LLMError):
    """The server does not like the request itself, maybe one of the options."""


def _refusal(status: int, body: str) -> LLMError:
    try:
        parsed = json.loads(body)
        reason = _message(parsed.get("error", parsed))
    except (ValueError, AttributeError):
        reason = " ".join(body.split())[:200] or f"error {status}"
    if status in (401, 403):
        return LLMError(f"The server refuses the key: {reason}")
    if status in (408, 409, 425, 429) or status >= 500:
        return Unreachable(f"The server of the model is not available: {reason}")
    if status in (400, 422):
        return _Rejected(f"The server refuses the request: {reason}")
    return LLMError(f"The server answered with error {status}: {reason}")


def _message(error: Any) -> str:
    if isinstance(error, dict):
        error = error.get("message") or error.get("detail") or error
    return " ".join(str(error).split())[:300]


def _reason(error: Exception) -> str:
    return (
        "it takes too long"
        if isinstance(error, httpx.TimeoutException)
        else (str(error) or type(error).__name__)
    )
