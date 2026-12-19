from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.container import Container, Transport, build_container
from app.ports import RateLimiter
from app.security.audit import MemoryAuditSink

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    shutil.copytree(REPO / "data" / "kb", tmp_path / "kb")
    return tmp_path


def make_settings(data_dir: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {"env": "test", "data_dir": data_dir, "_env_file": None}
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    return make_settings(data_dir)


@pytest.fixture
def audit() -> MemoryAuditSink:
    return MemoryAuditSink()


async def started_container(
    settings: Settings,
    transport: Transport = "inproc",
    audit: MemoryAuditSink | None = None,
    limiter: RateLimiter | None = None,
) -> Container:
    container = build_container(settings, transport, audit=audit or MemoryAuditSink(), limiter=limiter)
    await container.start()
    return container


@pytest.fixture
async def container(settings: Settings, audit: MemoryAuditSink) -> Container:
    return await started_container(settings, audit=audit)
