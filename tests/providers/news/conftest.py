from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from newsengine.clock import FakeClock
from newsengine.providers.http import make_client
from tests.conftest import REPO_ROOT

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "recorded"
NOW = datetime(2026, 12, 17, 21, 30, tzinfo=UTC)  # 16:30 ET, after the close


def fixture_path(provider: str, name: str) -> Path:
    return FIXTURES / provider / name


def fixture_bytes(provider: str, name: str) -> bytes:
    return fixture_path(provider, name).read_bytes()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    c = make_client("test")
    yield c
    await c.aclose()
