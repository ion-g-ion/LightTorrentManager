"""Reads and checks config.toml."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ConfigError(Exception):
    """Something in the config is wrong. The message is shown to the user as it is."""


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    path: Path
    type: Literal["folder", "series"] = "folder"


class Config(BaseModel):
    # Unknown keys are refused, so that a typo is reported instead of silently ignored.
    model_config = ConfigDict(extra="forbid")

    host: str = "0.0.0.0"
    port: int = Field(8090, ge=1, le=65535)
    download_dir: Path
    data_dir: Path = Path("data")
    torrent_port: int = Field(6881, ge=0, le=65535)
    upnp: bool = True
    peer_discovery: bool = True
    max_upload_kb: int = Field(0, ge=0)
    allowed_origins: list[str] = []
    destinations: list[Destination] = []

    def destination(self, name: str | None) -> Destination | None:
        return next((d for d in self.destinations if d.name == name), None)


def load_config(file: Path) -> Config:
    try:
        raw = tomllib.loads(file.read_text("utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"There is no config file at {file.absolute()}") from None
    except OSError as error:
        raise ConfigError(f"Cannot read {file.absolute()}: {error.strerror}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{file.absolute()} is not valid TOML: {error}") from None

    try:
        config = Config.model_validate(raw)
    except ValidationError as error:
        lines = [
            f"  {'.'.join(str(part) for part in problem['loc'])}: {problem['msg']}"
            for problem in error.errors()
        ]
        raise ConfigError("\n".join([f"Problems in {file.absolute()}:", *lines])) from None

    # Relative paths count from the config file, not from wherever the app was started.
    base = file.absolute().parent
    config.download_dir = base / config.download_dir.expanduser()
    config.data_dir = base / config.data_dir.expanduser()
    for destination in config.destinations:
        destination.path = base / destination.path.expanduser()

    names = [destination.name for destination in config.destinations]
    for name in names:
        if names.count(name) > 1:
            raise ConfigError(f"Two destinations in {file.absolute()} are called “{name}”")
    return config
