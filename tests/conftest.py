from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import structlog

from newsengine.clock import FakeClock
from tests.fakes.threads import WorkerJobs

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
    that capture, later log calls would hit a closed file. Reset after every test, with the
    root logger that ``serve`` takes over."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    structlog.reset_defaults()
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture(autouse=True)
def _no_snapshot_fsync(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Snapshots are saved thousands of times per run and no test cuts the power, so the
    disk flush only adds wall time (a lot on a slow disk). The atomic replace stays.
    A test marked ``real_fsync`` keeps the real flush."""
    if request.node.get_closest_marker("real_fsync") is not None:
        return
    monkeypatch.setattr("newsengine.store.snapshot.os.fsync", lambda fd: None)


@pytest.fixture(autouse=True)
def worker_jobs(monkeypatch: pytest.MonkeyPatch) -> WorkerJobs:
    """Fake time never runs ahead of a worker thread. See ``tests/fakes/threads.py``."""
    jobs = WorkerJobs()
    jobs.install(monkeypatch)
    return jobs


@pytest.fixture
def stuck_thread(worker_jobs: WorkerJobs) -> None:
    """For a test that blocks a worker on purpose while fake time runs: give up on it soon."""
    worker_jobs.patience_s = 0.5


@pytest.fixture(autouse=True)
def _never_call_yahoo(monkeypatch: pytest.MonkeyPatch) -> None:
    """``make install`` brings yfinance, which uses its own C network stack: pytest-socket and
    respx cannot see it. To the suite it is not installed, so no test can reach Yahoo; a test
    that wants the adapter injects a ``fetch_fn``."""
    monkeypatch.setitem(sys.modules, "yfinance", None)


def inside_repo_data(root: Path, cwd: Path | None = None) -> bool:
    """True for a path inside the checkout that is not test data."""
    full = ((cwd or Path.cwd()) / root).resolve()
    return full.is_relative_to(REPO_ROOT) and not full.is_relative_to(REPO_ROOT / "tests")


@pytest.fixture(autouse=True)
def _never_prune_repo_recordings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test may prune the owner's recordings, wherever it runs from. An engine whose
    recordings root is inside the repository (outside tests/) skips the prune and fails."""
    from newsengine.engine.pipeline import Engine

    real = Engine._prune_recordings
    refused: list[Path] = []

    def guarded(self: Engine, today: date) -> None:
        root = Path(self.settings.app.recordings_dir)
        if inside_repo_data(root):
            refused.append(root.resolve())
            return
        real(self, today)

    monkeypatch.setattr(Engine, "_prune_recordings", guarded)
    yield
    if refused:
        pytest.fail(f"a test tried to prune repository recordings: {sorted(set(refused))}")


EMBEDDING_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "embeddings" / "minilm_merge_cases.json"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """``needs_model`` tests are skipped offline (D-23): they run once the MiniLM fixture
    vectors exist (scripts/gen_embedding_fixtures.py) or with ``NE_RUN_MODEL_TESTS=1``."""
    if os.environ.get("NE_RUN_MODEL_TESTS") == "1" or EMBEDDING_FIXTURE.exists():
        return
    skip = pytest.mark.skip(
        reason="needs_model: no embedding fixtures yet (run scripts/gen_embedding_fixtures.py)"
    )
    for item in items:
        if "needs_model" in item.keywords:
            item.add_marker(skip)
