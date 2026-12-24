"""Replay runner: drive the real engine over a recorded day on simulated time (ARCH 17)
[D-14, O-06, O-44].

```
 data/recordings/<day>/<provider>.jsonl[.gz]       (or any folder of recordings)
        |
        v
 FakeClock(first recording) --run_until(last recording + pad)--> Engine.build(...)
        fresh InMemoryStore, MemoryEventLog, no snapshot, no recording
        providers: the HTTP adapters found in the recordings, each over ReplayTransport
        summariser: CachedSummariser (recorded results from summaries.jsonl, else the
                    headline template); it has no client, so Claude is never called
        |
        v
 out_dir/ alerts.jsonl  stories.jsonl  events.jsonl  report.md  report.json
          config.json (effective, secrets masked)  config_hash  [config.toml copy]
```

Same recordings + same config -> byte-identical ``alerts.jsonl`` (the golden test): inputs
come in clock order, the clock is a discrete-event FakeClock with a tie counter, jitter is
seeded (``app.seed``), the store is fresh every run and the files are written sorted with
sorted keys.

Provider set: only adapters that replay through ``ReplayTransport`` and appear in the
recordings are built, in config order (a configured provider with no recordings would just
fail over every poll). ``yfinance`` is never built in replay: it is not an httpx adapter,
so it could reach the network. Keys are placeholders; recordings never held real ones (O-45).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.config import SECRET_FIELDS, Settings
from newsengine.engine.pipeline import Engine
from newsengine.logging import get_logger
from newsengine.market.calendar import NY, make_calendar
from newsengine.models import Alert, AlertKind, BusEvent, Story, Tier
from newsengine.recording.replay import ReplayTransport, load_lines
from newsengine.replay.labels import Label
from newsengine.replay.metrics import Metrics, compute, render_markdown
from newsengine.store.memory import InMemoryStore
from newsengine.summarise.base import SummaryRequest, SummaryResult
from newsengine.summarise.cache import CachedSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser

log = get_logger(__name__)

PLACEHOLDER = "replay-placeholder-not-a-key"
SUMMARIES_FILE = "summaries.jsonl"
END_PAD = timedelta(minutes=1)
QUIET_ROUNDS = 32
# adapters that talk httpx and so replay through ReplayTransport, with the secrets they need
REPLAYABLE: dict[str, tuple[str, ...]] = {
    "finnhub": ("finnhub_api_key",),
    "alpaca": ("alpaca_api_key_id", "alpaca_api_secret_key"),
    "finnhub_news": ("finnhub_api_key",),
    "massive_news": ("massive_api_key",),
    "yahoo_rss": (),
    "edgar": ("sec_user_agent",),
    "ir_rss": (),
    "google_news": (),
}


class ReplayError(RuntimeError):
    """Nothing to replay (no folder, no recordings)."""


class ReplaySettings(Settings):
    """Settings from init values only: no environment, no ``.env``, no implicit TOML. A
    replay's config is exactly what its TOML file says, so a stray ``NE_PRICE__TRIGGER_PCT``
    or an exported key can never change a run or make base and trial identical. ``.env``
    is not even opened (``env_file=None``)."""

    model_config = SettingsConfigDict(env_file=None)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def settings_from_toml(path: Path | None) -> Settings:
    """Defaults < ``path`` and nothing else. ``None`` or a missing ``./config.toml`` default
    gives the built-in defaults."""
    if path is None:
        return ReplaySettings()
    with Path(path).open("rb") as f:
        return ReplaySettings(**tomllib.load(f))


def env_overrides(environ: Mapping[str, str]) -> list[str]:
    """``NE_*`` variables a live run would apply but a replay ignores (for a warning)."""
    return sorted(k for k in environ if k.upper().startswith("NE_"))


# ------------------------------------------------------------------ inputs
def day_dir(recordings_dir: Path, day: date | None) -> Path:
    """``recordings_dir/<YYYY-MM-DD>`` for a day, or ``recordings_dir`` itself for None."""
    path = Path(recordings_dir) if day is None else Path(recordings_dir) / day.isoformat()
    if not path.is_dir():
        raise ReplayError(f"no recordings folder {path}")
    return path


def parse_days(spec: str) -> list[date]:
    """``2026-12-10..2026-12-17`` (inclusive) or ``2026-12-10,2026-12-12`` or one day."""
    if ".." in spec:
        a, b = (date.fromisoformat(s.strip()) for s in spec.split("..", 1))
        if b < a:
            raise ValueError(f"day range runs backwards: {spec}")
        return [a + timedelta(days=i) for i in range((b - a).days + 1)]
    return [date.fromisoformat(s.strip()) for s in spec.split(",") if s.strip()]


def recording_lines(path: Path) -> list[dict[str, Any]]:
    """Provider lines only (``summaries.jsonl`` lives in the same folder but is not HTTP)."""
    return [ln for ln in load_lines(path) if "req" in ln and "provider" in ln]


def load_recorded_summaries(path: Path) -> dict[tuple[str, str], SummaryResult]:
    """``summaries.jsonl[.gz]`` in the day folder: one ``{"story_id", "story_version",
    "result"}`` per line. Missing file = no recorded summaries (templates only)."""
    out: dict[tuple[str, str], SummaryResult] = {}
    for name in (SUMMARIES_FILE, SUMMARIES_FILE + ".gz"):
        f = path / name
        if not f.is_file():
            continue
        raw = gzip.decompress(f.read_bytes()) if f.suffix == ".gz" else f.read_bytes()
        for line in raw.decode("utf-8").splitlines():
            if line.strip():
                d = json.loads(line)
                key = (str(d["story_id"]), str(d["story_version"]))
                out[key] = SummaryResult.model_validate(d["result"])
    return out


def replay_settings(settings: Settings, present: Iterable[str]) -> Settings:
    """``settings`` with recording off and the provider chains cut down to the replayable
    adapters found in the recordings (config order kept), placeholder keys for them."""
    have = set(present) & set(REPLAYABLE)
    data = settings.model_dump(mode="python", exclude=set(SECRET_FIELDS))
    data["app"] = {**data["app"], "record": False}
    data["second_opinion"] = {**data["second_opinion"], "enabled": False}  # never calls Claude
    prov = data["providers"]
    prov["price"]["chain"] = [p for p in prov["price"]["chain"] if p in have]
    news = prov["news"]
    for k in ("primaries", "media_chain", "enrichers"):
        news[k] = [p for p in news[k] if p in have]
    for name in sorted(have):
        for secret in REPLAYABLE[name]:
            data[secret] = PLACEHOLDER
    return ReplaySettings(**data)


def effective_config(settings: Settings) -> str:
    """Canonical JSON of the effective config values, secrets left out entirely (not even
    "set"/"unset"): what ``config_hash`` hashes, so exported keys never change it."""
    data = settings.model_dump(mode="json", exclude=set(SECRET_FIELDS))
    return json.dumps(data, sort_keys=True, indent=2, default=str) + "\n"


def config_hash(settings: Settings) -> str:
    return hashlib.sha256(effective_config(settings).encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------ summariser
class ReplaySummariser:
    """CachedSummariser plus a count of the distinct story versions it was asked about: the
    Claude calls the live engine would have made (one per story version, cached after)."""

    def __init__(self, recorded: dict[tuple[str, str], SummaryResult], max_words: int) -> None:
        self.inner = CachedSummariser(recorded, HeadlineFallbackSummariser(max_words=max_words))
        self.asked: set[tuple[str, str]] = set()

    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        self.asked.add((req.story_id, req.story_version))
        return await self.inner.summarise(req)

    @property
    def calls(self) -> int:
        return len(self.asked)


# ------------------------------------------------------------------ result
@dataclass
class RunResult:
    name: str
    source: Path
    start: datetime
    end: datetime
    alerts: list[Alert]
    stories: list[Story]
    events: list[BusEvent]
    claude_calls: int
    summary_hits: int
    misses: int
    config_hash: str
    providers: list[str]
    settings: Settings
    metrics: Metrics | None = None
    out_dir: Path | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def window(self) -> tuple[datetime, datetime]:
        return self.start, self.end


def _jsonl(rows: Iterable[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows)


def alerts_jsonl(alerts: Sequence[Alert]) -> str:
    ordered = sorted(alerts, key=lambda a: (a.created_at, a.id))
    return _jsonl(a.model_dump(mode="json") for a in ordered)


def stories_jsonl(stories: Sequence[Story]) -> str:
    ordered = sorted(stories, key=lambda s: (s.first_seen, s.id))
    return _jsonl(s.model_dump(mode="json", exclude={"centroid"}) for s in ordered)


def events_jsonl(events: Sequence[BusEvent]) -> str:
    return _jsonl(e.model_dump(mode="json") for e in sorted(events, key=lambda e: e.seq))


def _report_json(result: RunResult) -> dict[str, Any]:
    return {
        "name": result.name,
        "source": str(result.source),
        "start": result.start.isoformat(),
        "end": result.end.isoformat(),
        "providers": result.providers,
        "config_hash": result.config_hash,
        "replay_misses": result.misses,
        "claude_calls": result.claude_calls,
        "recorded_summary_hits": result.summary_hits,
        "alerts_stored": len(result.alerts),
        "stories": len(result.stories),
        "metrics": result.metrics.as_dict() if result.metrics is not None else None,
    }


def write_outputs(result: RunResult, out_dir: Path, config_path: Path | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "alerts.jsonl").write_text(alerts_jsonl(result.alerts), encoding="utf-8")
    (out_dir / "stories.jsonl").write_text(stories_jsonl(result.stories), encoding="utf-8")
    (out_dir / "events.jsonl").write_text(events_jsonl(result.events), encoding="utf-8")
    (out_dir / "config.json").write_text(effective_config(result.settings), encoding="utf-8")
    (out_dir / "config_hash").write_text(result.config_hash + "\n", encoding="utf-8")
    if config_path is not None and Path(config_path).is_file():
        shutil.copyfile(config_path, out_dir / "config.toml")
    report = _report_json(result)
    (out_dir / "report.json").write_text(
        json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(_report_md(result), encoding="utf-8")
    result.out_dir = out_dir


def _report_md(result: RunResult) -> str:
    head = [
        f"Source: `{result.source}`  ",
        f"Window: {result.start.isoformat()} to {result.end.isoformat()}  ",
        f"Providers: {', '.join(result.providers) or 'none'}  ",
        f"Config hash: `{result.config_hash}`  ",
        f"Replay misses (requests with no recording yet): {result.misses}  ",
        f"Recorded summary hits: {result.summary_hits}",
        "",
    ]
    if result.metrics is None:
        return "\n".join([f"# Replay {result.name}", "", *head])
    body = render_markdown(result.metrics, title=f"Replay {result.name}")
    first, _, rest = body.partition("\n")
    return "\n".join([first, "", *head, rest.lstrip("\n")])


# ------------------------------------------------------------------ run
async def replay_dir(
    source: Path,
    settings: Settings,
    *,
    name: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    labels: Sequence[Label] | None = None,
    quiet_rounds: int = QUIET_ROUNDS,
) -> RunResult:
    """Replay one folder of recordings. Never touches the network or Claude."""
    lines = recording_lines(source)
    if not lines:
        raise ReplayError(f"no recordings in {source}")
    times = [datetime.fromisoformat(str(ln["ts"])) for ln in lines]
    t0 = start or min(times)
    t1 = end or (max(times) + END_PAD)
    if t1 <= t0:
        raise ReplayError(f"empty replay window {t0.isoformat()} .. {t1.isoformat()}")
    cfg = replay_settings(settings, {str(ln["provider"]) for ln in lines})
    clock = FakeClock(t0)
    transport = ReplayTransport(lines, clock)
    summariser = ReplaySummariser(load_recorded_summaries(source), cfg.summariser.max_words)
    market = cfg.market
    calendar = make_calendar(
        t0.astimezone(NY).date(),
        pre=market.pre,
        post_end=market.post_end,
        early_close_post_end=market.early_close_post_end,
    )
    event_log = MemoryEventLog()
    engine = Engine.build(
        cfg,
        clock,
        InMemoryStore(),
        transport=transport,
        summariser=summariser,
        event_log=event_log,
        calendar=calendar,
        record=False,
    )
    providers = [p.name for p in engine.providers.all()]
    log.info("replay.start", source=str(source), start=t0.isoformat(), end=t1.isoformat())
    await engine.start()
    try:
        await clock.run_until(t1, quiet_rounds=quiet_rounds)
    finally:
        await engine.stop()
    alerts = await engine.store.alerts(limit=1_000_000)
    stories = await engine.store.stories(t0 - timedelta(days=3), limit=1_000_000)
    events = await event_log.since(0) or []
    # Score the delivered group, not its full internal cooldown membership.
    # Later re-arms can change which pushes cover a peer. Use what the
    # owner actually received, retaining the stored delivery stamps.
    groups = {
        ev.payload["id"]: ev.payload
        for ev in events
        if ev.type in ("alert", "alert_updated")
        and ev.payload.get("kind") == AlertKind.MARKET_WIDE.value
        and ev.payload.get("tier") == Tier.INTERRUPT.value
    }
    for i, row in enumerate(alerts):
        if row.id in groups:
            pushed = groups[row.id]
            fields = {key: pushed[key] for key in ("members", "tickers", "reason")}
            alerts[i] = row.model_copy(update=fields)
    result = RunResult(
        name=name or source.name,
        source=source,
        start=t0,
        end=t1,
        alerts=sorted(alerts, key=lambda a: (a.created_at, a.id)),
        stories=sorted(stories, key=lambda s: (s.first_seen, s.id)),
        events=list(events),
        claude_calls=summariser.calls,
        summary_hits=summariser.inner.hits,
        misses=transport.misses,
        config_hash=config_hash(cfg),
        providers=providers,
        settings=cfg,
    )
    result.metrics = compute(
        result.alerts,
        labels,
        days=1,
        claude_calls=result.claude_calls,
        windows=[result.window],
    )
    log.info("replay.done", source=str(source), alerts=len(alerts), misses=transport.misses)
    return result


async def run_replay(
    day: date | None,
    recordings_dir: Path,
    settings: Settings,
    out_dir: Path | None,
    *,
    labels: Sequence[Label] | None = None,
    config_path: Path | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> RunResult:
    """Replay ``recordings_dir/<day>`` (or ``recordings_dir`` itself when ``day`` is None)
    and write the run folder when ``out_dir`` is given."""
    source = day_dir(recordings_dir, day)
    name = day.isoformat() if day is not None else source.name
    result = await replay_dir(source, settings, name=name, start=start, end=end, labels=labels)
    if out_dir is not None:
        write_outputs(result, Path(out_dir), config_path)
    return result


@dataclass
class MultiRun:
    runs: list[RunResult]
    skipped: list[str]
    metrics: Metrics


async def run_days(
    sources: Sequence[tuple[str, Path]],
    settings: Settings,
    out_dir: Path | None,
    *,
    labels: Sequence[Label] | None = None,
    config_path: Path | None = None,
) -> MultiRun:
    """Replay several day folders (each on a fresh engine), one sub-folder per day, plus a
    combined ``report.md`` / ``report.json``. Days with no folder are skipped and listed."""
    runs: list[RunResult] = []
    skipped: list[str] = []
    for name, path in sources:
        if not path.is_dir() or not recording_lines(path):
            skipped.append(name)
            continue
        res = await replay_dir(path, settings, name=name, labels=labels)
        if out_dir is not None:
            write_outputs(res, Path(out_dir) / name, config_path)
        runs.append(res)
    if not runs:
        raise ReplayError("no recorded days found: " + ", ".join(skipped))
    metrics = compute(
        [a for r in runs for a in r.alerts],
        labels,
        days=len(runs),
        claude_calls=sum(r.claude_calls for r in runs),
        windows=[r.window for r in runs],
    )
    multi = MultiRun(runs, skipped, metrics)
    if out_dir is not None and len(sources) > 1:
        _write_combined(multi, Path(out_dir))
    return multi


def _write_combined(multi: MultiRun, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "days": [r.name for r in multi.runs],
        "skipped": multi.skipped,
        "runs": [_report_json(r) for r in multi.runs],
        "metrics": multi.metrics.as_dict(),
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    lines = [f"# Replay {multi.runs[0].name} .. {multi.runs[-1].name}", ""]
    if multi.skipped:
        lines += [f"Skipped (no recordings): {', '.join(multi.skipped)}", ""]
    lines.append(render_markdown(multi.metrics, title="All days").partition("\n")[2])
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
