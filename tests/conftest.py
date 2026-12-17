from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog

from newsengine.clock import FakeClock

REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET_ENV_NAMES = (
    "FINNHUB_API_KEY",
    "ALPACA_API_KEY_ID",
    "ALPACA_API_SECRET_KEY",
    "MASSIVE_API_KEY",
    "SEC_USER_AGENT",
    "ANTHROPIC_API_KEY",
    "MONGODB_URI",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Run in an empty temp cwd with no NE_* or secret env vars, so a developer's real .env,
    config.toml or shell exports can never leak into a test [consultant P1-G]."""
    for name in list(os.environ):
        if name.startswith("NE_") or name in SECRET_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    yield tmp_path


@pytest.fixture
def t0() -> datetime:
    return datetime(2026, 12, 17, 14, 30, tzinfo=UTC)


@pytest.fixture
def fake_clock(t0: datetime) -> FakeClock:
    return FakeClock(t0)


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    """configure_logging() binds the sys.stderr of the test that called it; once pytest closes
    that capture, later log calls would hit a closed file. Reset after every test."""
    yield
    structlog.reset_defaults()
