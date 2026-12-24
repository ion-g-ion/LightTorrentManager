from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest
from app import App
from swarm import Swarm


@pytest.fixture
def other_disk(tmp_path: Path):
    """A folder on another file system, where a rename from tmp_path is impossible."""
    shm = Path("/dev/shm")
    if not shm.is_dir() or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("needs /dev/shm on its own file system")
    folder = Path(tempfile.mkdtemp(prefix="jtm-test-", dir=shm))
    assert os.stat(folder).st_dev != os.stat(tmp_path).st_dev
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def swarm(tmp_path: Path):
    swarm = Swarm(tmp_path / "seeder")
    yield swarm
    swarm.close()


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """Destination folders on the same disk as the downloads."""
    for name in ("movies", "shows", "series"):
        (tmp_path / "library" / name).mkdir(parents=True)
    return tmp_path / "library"


@pytest.fixture
def app(tmp_path: Path, library: Path, other_disk: Path):
    app = App(
        tmp_path,
        {
            "Movies": library / "movies",
            "TV Shows": library / "shows",
            "Series": library / "series",
            "Other disk": other_disk,
            "Unplugged": tmp_path / "unplugged",
        },
    )
    yield app
    app.close()
