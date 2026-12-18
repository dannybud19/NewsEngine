"""Replay runner (P9a, ARCH 17) [D-14, O-06, O-38, O-45]."""

from __future__ import annotations

import gzip
import json
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from newsengine.config import Settings
from newsengine.recording.replay import load_lines
from newsengine.replay import runner
from newsengine.replay.runner import (
    PLACEHOLDER,
    ReplayError,
    config_hash,
    day_dir,
    parse_days,
    replay_dir,
    replay_settings,
    run_days,
)
from newsengine.summarise.base import ReasonStatus, SummaryResult, story_version
from tests.fakes import fixture_day
from tests.replay.shared import CONFIG_TOML, FIXTURE_DIR, fixture_run


async def _stories_of_fixture() -> list[Any]:
    return (await fixture_run()).result.stories


@pytest.mark.slow
async def test_replay_never_calls_network_or_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``make test`` runs with sockets disabled; on top of that the real httpx transport and
    the Claude client are booby-trapped and a key is in the settings: the replay still runs,
    from recordings and recorded summaries only."""

    async def no_network(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("replay tried the network")

    def no_claude(*_a: Any, **_k: Any) -> None:
        raise AssertionError("replay built a Claude client")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    monkeypatch.setattr("newsengine.summarise.service.ClaudeSummariser.__init__", no_claude)

    # recorded summaries for every story of the day (final article set): hits come back
    day = tmp_path / "day"
    shutil.copytree(FIXTURE_DIR, day)
    lines = []
    for s in await _stories_of_fixture():
        res = SummaryResult(
            reason=f"Recorded reason for {s.ticker}.",
            status=ReasonStatus.SUMMARISED,
            created_at=s.first_seen,
            cited_ids=(),
            catalyst_found=True,
        )
        version = story_version(s.article_ids)
        rec = {"story_id": s.id, "story_version": version, "result": res.model_dump(mode="json")}
        lines.append(json.dumps(rec))
    (day / "summaries.jsonl.gz").write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))

    cfg = fixture_day.settings(anthropic_api_key="placeholder", summariser={"enabled": True})
    result = await replay_dir(day, cfg, labels=[])
    assert result.misses == 0  # every request answered from the recordings
    assert result.claude_calls >= 3  # what live would have asked Claude for
    assert result.summary_hits >= 1
    reasons = {a.reason for a in result.alerts}
    assert any(r.startswith("Recorded reason for") for r in reasons)
    assert not result.settings.has_secret("anthropic_api_key")


@pytest.mark.slow
async def test_replay_runs_on_fake_time_only() -> None:
    run = await fixture_run()
    r = run.result
    # 14:25 UTC to 09:15 UTC next day: ~19 h of market time ...
    assert r.end - r.start > timedelta(hours=16)
    # ... in seconds of real time: limiter pass-through, retries, the composer deadline and
    # every sleep run on the FakeClock [O-38]
    assert run.seconds < 90
    assert r.misses == 0
    assert r.providers == ["finnhub", "alpaca", "finnhub_news"]


@pytest.mark.slow
async def test_outputs_written() -> None:
    run = await fixture_run()
    out = run.out
    for name in (
        "alerts.jsonl",
        "stories.jsonl",
        "events.jsonl",
        "report.md",
        "report.json",
        "config.json",
        "config_hash",
        "config.toml",
    ):
        assert (out / name).is_file(), name
    assert (out / "config.toml").read_text() == CONFIG_TOML
    h = (out / "config_hash").read_text().strip()
    assert h == run.result.config_hash == config_hash(run.result.settings) and len(h) == 16
    report = json.loads((out / "report.json").read_text())
    assert report["metrics"]["recall"] == 1.0 and report["metrics"]["precision"] == 1.0
    assert report["replay_misses"] == 0 and report["claude_calls"] == run.result.claude_calls
    md = (out / "report.md").read_text()
    assert "must-alert recall | 1.00 (4/4)" in md and "fixture-day" in md
    alerts = [json.loads(x) for x in (out / "alerts.jsonl").read_text().splitlines()]
    assert [a["created_at"] for a in alerts] == sorted(a["created_at"] for a in alerts)
    stories = (out / "stories.jsonl").read_text()
    assert '"centroid"' not in stories  # vectors stay out of the run folder
    # the effective config never carries a secret (O-45)
    cfg = (out / "config.json").read_text()
    assert PLACEHOLDER not in cfg and "fake" not in cfg.lower()


def test_replay_settings_keeps_only_recorded_http_providers() -> None:
    base = Settings(_env_file=None)
    cfg = replay_settings(base, {"finnhub", "yfinance", "yahoo_rss", "edgar"})
    assert cfg.providers.price.chain == ["finnhub"]  # yfinance is never replayed
    assert cfg.providers.news.primaries == ["edgar"]
    assert cfg.providers.news.media_chain == ["yahoo_rss"]
    assert cfg.providers.news.enrichers == []
    assert cfg.app.record is False
    assert cfg.has_secret("finnhub_api_key") and cfg.has_secret("sec_user_agent")
    assert not cfg.has_secret("alpaca_api_key_id") and not cfg.has_secret("anthropic_api_key")


def test_parse_days_and_day_dir(tmp_path: Path) -> None:
    assert parse_days("2026-12-15..2026-12-17") == [
        date(2026, 12, 15),
        date(2026, 12, 16),
        date(2026, 12, 17),
    ]
    assert parse_days("2026-12-15,2026-12-17") == [date(2026, 12, 15), date(2026, 12, 17)]
    with pytest.raises(ValueError, match="backwards"):
        parse_days("2026-12-17..2026-12-15")
    (tmp_path / "2026-12-16").mkdir()
    assert day_dir(tmp_path, date(2026, 12, 16)) == tmp_path / "2026-12-16"
    assert day_dir(tmp_path, None) == tmp_path
    with pytest.raises(ReplayError, match="no recordings folder"):
        day_dir(tmp_path, date(2026, 12, 17))


async def test_empty_folder_and_missing_days(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(ReplayError, match="no recordings"):
        await replay_dir(tmp_path / "empty", fixture_day.settings())
    with pytest.raises(ReplayError, match="no recorded days"):
        await run_days([("2026-12-01", tmp_path / "nope")], fixture_day.settings(), None)


@pytest.mark.slow
async def test_multi_day_run_combines_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several days: one folder per day, a combined report, missing days listed as skipped.
    The engine run itself is stubbed here (the real one is covered above)."""
    single = (await fixture_run()).result

    async def fake_replay_dir(path: Path, settings: Settings, **kw: Any) -> Any:
        return runner.RunResult(
            **{**single.__dict__, "name": kw["name"], "metrics": None, "out_dir": None}
        )

    monkeypatch.setattr(runner, "replay_dir", fake_replay_dir)
    root = tmp_path / "rec"
    for d in ("2026-12-15", "2026-12-16"):
        (root / d).mkdir(parents=True)
        shutil.copyfile(FIXTURE_DIR / "alpaca.jsonl.gz", root / d / "alpaca.jsonl.gz")
    from newsengine.replay.labels import load_labels
    from tests.replay.shared import LABELS

    sources = [(d.isoformat(), root / d.isoformat()) for d in parse_days("2026-12-14..2026-12-16")]
    multi = await run_days(
        sources, fixture_day.settings(), tmp_path / "out", labels=load_labels(LABELS)
    )
    assert [r.name for r in multi.runs] == ["2026-12-15", "2026-12-16"]
    assert multi.skipped == ["2026-12-14"]
    assert multi.metrics is not None and multi.metrics.days == 2
    assert (tmp_path / "out" / "2026-12-15" / "alerts.jsonl").is_file()
    combined = json.loads((tmp_path / "out" / "report.json").read_text())
    assert combined["days"] == ["2026-12-15", "2026-12-16"] and combined["skipped"] == [
        "2026-12-14"
    ]
    assert "Skipped (no recordings): 2026-12-14" in (tmp_path / "out" / "report.md").read_text()


def test_recording_lines_skip_summaries(tmp_path: Path) -> None:
    shutil.copyfile(FIXTURE_DIR / "alpaca.jsonl.gz", tmp_path / "alpaca.jsonl.gz")
    (tmp_path / "summaries.jsonl").write_text('{"story_id": "s", "story_version": "v"}\n')
    assert len(runner.recording_lines(tmp_path)) == len(load_lines(tmp_path)) - 1


async def test_first_alert_in_short_replay() -> None:
    result = await replay_dir(
        FIXTURE_DIR, fixture_day.settings(), end=fixture_day.START + timedelta(minutes=30)
    )
    assert result.misses == 0
    assert [
        (a.kind.value, list(a.tickers)) for a in result.alerts if a.tier.value == "interrupt"
    ] == [("early_move", ["NVDA"])]


async def test_live_recordings_supply_the_replay_summariser(tmp_path: Path) -> None:
    from newsengine.clock import FakeClock

    clock = FakeClock(fixture_day.START)
    market = fixture_day.market(clock)
    cfg = fixture_day.settings(app={"recordings_dir": str(tmp_path), "record": True})
    eng = fixture_day.build_engine(clock, market.transport, cfg=cfg, record=True)
    await eng.start()
    await clock.run_until(fixture_day.START + timedelta(minutes=30))
    await eng.stop()
    day = tmp_path / fixture_day.START.date().isoformat()
    recorded = runner.load_recorded_summaries(day)
    assert recorded and all(r.is_model_output for r in recorded.values())
    replay = await replay_dir(day, cfg)
    assert replay.summary_hits > 0
    reasons = {r.reason for r in recorded.values()}
    assert any(a.reason in reasons for a in replay.alerts)


async def test_late_summary_redacted_and_recording_failure_nonfatal(tmp_path: Path) -> None:
    import asyncio

    from newsengine.clock import FakeClock
    from newsengine.summarise import FakeSummariser
    from tests.unit.summarise.helpers import T0, article, request

    example_contact = "sample-contact@example.com"
    clock = FakeClock(T0)
    market = fixture_day.market(clock)
    cfg = fixture_day.settings(
        app={"recordings_dir": str(tmp_path)}, sec_user_agent=example_contact
    )
    fake = FakeSummariser(delay_s=12, clock=clock)
    eng = fixture_day.build_engine(clock, market.transport, cfg=cfg, record=True, summariser=fake)
    req = request(article(1, f"Company names {example_contact} as CEO"))
    task = asyncio.create_task(eng.summary_service.summarise(req))
    await clock.run_until(T0 + timedelta(seconds=15))
    assert (await task).status == ReasonStatus.UNSUMMARISED
    day = tmp_path / T0.date().isoformat()
    result = runner.load_recorded_summaries(day)[req.story_id, req.story_version]
    assert result.is_model_output and "<redacted>" in result.reason
    path = day / "summaries.jsonl"
    assert example_contact not in path.read_text()
    # Repeated hits reuse the late result. Each day's replay still needs its own copy.
    assert (await eng.summary_service.summarise(req)).is_model_output
    assert len(path.read_text().splitlines()) == 1
    tomorrow = T0 + timedelta(days=1)
    next_req = req.model_copy(update={"as_of": tomorrow})
    assert (await eng.summary_service.summarise(next_req)).is_model_output
    assert runner.load_recorded_summaries(tmp_path / tomorrow.date().isoformat()) == {
        (req.story_id, req.story_version): result
    }
    assert (await eng.summary_service.summarise(req)).is_model_output
    assert len(path.read_text().splitlines()) == 1
    path.unlink()
    path.mkdir()
    fake.delay_s = 0
    other = req.model_copy(update={"story_id": "other"})
    assert (await eng.summary_service.summarise(other)).is_model_output
    await eng.stop()
