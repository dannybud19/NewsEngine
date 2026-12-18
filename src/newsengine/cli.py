"""Command line: ``python -m newsengine serve | check-config | feed`` (ARCH 2, BUILD_PLAN P8a).

``serve`` runs the whole engine and the REST API in one process and one asyncio loop
(O-07), bound to ``api.host`` (127.0.0.1 by default, O-05). Without Mongo (P9b) it runs on the
in-memory store plus ``state/last_known.json`` and the SQLite event log.

``serve --demo`` needs no keys and no network: it replays the recorded fixture day
(``tests/fixtures/recorded/fixture-day``) through the real adapters with a clock that starts
at the fixture's first recording and runs ``--speed`` times faster than real time. Watch
``/state``, ``/alerts`` and ``/tickers/NVDA`` fill in.

``check-config`` prints the effective config with secrets masked and says which providers
are enabled. ``feed`` follows ``GET /stream`` in the terminal (P8b).

``replay`` (P9a, D-14) runs recorded days through the real engine on simulated time and
writes ``alerts.jsonl``, ``stories.jsonl``, ``report.md`` ... to ``--out``; with ``--labels``
it scores them. ``compare`` (or ``replay --compare base.toml trial.toml``) replays the same
days under two configs and prints one side-by-side table; ``--set price.trigger_pct=3``
builds the trial from the base. Neither ever calls a provider or Claude.

``db init`` (alias ``init-db``, P9b) creates the MongoDB collections, validators, indexes and
the raw-ticks time series, idempotently, and prints the Atlas vector index definition;
``--vector-index`` also creates that index. Run it once with a dbAdmin user (docs/MONGO.md).
``db replay-dead`` puts rows Mongo refused back in the outbox. ``serve`` uses Mongo behind
the SQLite outbox whenever ``MONGODB_URI`` is set (``storage.backend = "auto"``), else the
in-memory store.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

from newsengine.clock import Clock, ScaledClock, SystemClock
from newsengine.config import SECRET_FIELDS, Settings, load_settings
from newsengine.logging import configure_logging, get_logger

log = get_logger(__name__)

DEMO_DIR = Path("tests/fixtures/recorded/fixture-day")
DEMO_PLACEHOLDER = "demo-placeholder-not-a-key"
# the replayed recordings never carried real keys (O-45); the adapters only need something
DEMO_KEYS = dict.fromkeys(
    ("finnhub_api_key", "alpaca_api_key_id", "alpaca_api_secret_key"), DEMO_PLACEHOLDER
)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="newsengine", description="NewsEngine engine and API")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the engine and the local REST API")
    s.add_argument("--config", type=Path, default=None, help="config.toml (default ./config.toml)")
    s.add_argument(
        "--host",
        default=None,
        help="bind address (default api.host, 127.0.0.1); loopback only unless --unsafe-bind",
    )
    s.add_argument(
        "--unsafe-bind",
        action="store_true",
        help="allow a non-loopback address (the API has no auth; Docker only, O-29)",
    )
    s.add_argument("--port", type=int, default=None, help="port (default api.port, 8787)")
    s.add_argument("--state-dir", default=None, help="snapshot + SQLite folder (app.state_dir)")
    s.add_argument("--demo", action="store_true", help="replay the recorded fixture day")
    s.add_argument("--demo-dir", type=Path, default=DEMO_DIR, help="recordings to replay")
    s.add_argument("--speed", type=float, default=60.0, help="demo clock speed (x real time)")
    c = sub.add_parser("check-config", help="print the effective config, secrets masked")
    c.add_argument("--config", type=Path, default=None)
    r = sub.add_parser("replay", help="replay recorded days on simulated time (D-14)")
    _replay_source_args(r)
    r.add_argument("--config", type=Path, default=None, help="config.toml (default ./config.toml)")
    r.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("BASE", "TRIAL"),
        default=None,
        help="replay under two configs and compare them side by side",
    )
    cmp_ = sub.add_parser("compare", help="replay the same days under two configs (D-14)")
    _replay_source_args(cmp_)
    cmp_.add_argument("base", type=Path, nargs="?", default=None, help="base config.toml")
    cmp_.add_argument("trial", type=Path, nargs="?", default=None, help="trial config.toml")
    cmp_.add_argument(
        "--set",
        dest="overrides",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="trial = base with this change, e.g. price.trigger_pct=3 (repeatable)",
    )
    f = sub.add_parser("feed", help="follow the live stream in this terminal (P8b)")
    f.add_argument(
        "--url",
        default=None,
        help="stream URL (default http://<api.host>:<api.port>/stream from the config)",
    )
    f.add_argument("--config", type=Path, default=None)
    d = sub.add_parser("db", help="MongoDB admin (P9b)")
    dsub = d.add_subparsers(dest="db_cmd", required=True)
    for parent, name in ((dsub, "init"), (sub, "init-db")):
        i = parent.add_parser(
            name, help="create collections, validators, indexes (idempotent); needs MONGODB_URI"
        )
        i.add_argument("--config", type=Path, default=None)
        i.add_argument(
            "--vector-index",
            action="store_true",
            help="also create the Atlas Vector Search index articles_embedding",
        )
    rd = dsub.add_parser(
        "replay-dead", help="put outbox rows Mongo refused back in the queue (after a fix)"
    )
    rd.add_argument("--config", type=Path, default=None)
    rd.add_argument("--state-dir", default=None, help="folder of local.sqlite3 (app.state_dir)")
    return p


def _replay_source_args(p: argparse.ArgumentParser) -> None:
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--day", type=date.fromisoformat, help="one day: <recordings>/YYYY-MM-DD")
    src.add_argument("--days", help="range YYYY-MM-DD..YYYY-MM-DD or a comma list")
    src.add_argument("--dir", type=Path, help="one folder of recordings (e.g. the fixture day)")
    p.add_argument(
        "--recordings", type=Path, default=None, help="recordings root (app.recordings_dir)"
    )
    p.add_argument("--labels", type=Path, default=None, help="labels.yaml of what mattered")
    p.add_argument("--out", type=Path, default=None, help="output folder (default runs/<name>)")
    p.add_argument("--log-level", default="ERROR", help="engine log level during the replay")


# ---------------------------------------------------------------- check-config
def enabled_providers(settings: Settings) -> dict[str, dict[str, bool]]:
    """Which configured providers can run with the keys present (D-02: missing = off)."""
    from newsengine.providers.news.edgar import disabled_reason

    ua = settings.sec_user_agent
    has = settings.has_secret
    price = {
        "finnhub": has("finnhub_api_key"),
        "alpaca": has("alpaca_api_key_id") and has("alpaca_api_secret_key"),
        "yfinance": _yfinance_installed(),
    }
    news = {
        "edgar": disabled_reason(ua.get_secret_value() if ua else None) is None,
        "ir_rss": any(t.ir_feeds for t in settings.tickers),
        "finnhub_news": has("finnhub_api_key"),
        "massive_news": has("massive_api_key"),
        "yahoo_rss": True,
        "google_news": True,
    }
    cfg = settings.providers
    return {
        "price": {n: price.get(n, False) for n in cfg.price.chain},
        "news": {
            n: news.get(n, False)
            for n in [*cfg.news.primaries, *cfg.news.media_chain, *cfg.news.enrichers]
        },
        "summariser": {"claude": has("anthropic_api_key") and settings.summariser.enabled},
    }


def _yfinance_installed() -> bool:
    try:
        import yfinance  # noqa: F401
    except ImportError:
        return False
    return True


def check_config(config: Path | None) -> int:
    from newsengine.engine.storage import StorageConfigError, store_backend

    settings = load_settings(config)
    try:
        backend: str = store_backend(settings)
    except StorageConfigError as exc:
        backend = f"error: {exc}"
    out = {
        "config": settings.masked_dump(),
        "enabled": enabled_providers(settings),
        "store": backend,
    }
    print(json.dumps(out, indent=2, default=str))
    return 0


# ---------------------------------------------------------------- serve
def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_bind(host: str, *, unsafe: bool) -> None:
    """The API has no auth, so it binds loopback only [O-05]. Anything else needs the
    explicit ``--unsafe-bind`` (Docker publishes it on 127.0.0.1, O-29) and is logged loudly."""
    if is_loopback(host):
        return
    if not unsafe:
        raise SystemExit(
            f"refusing to bind {host!r}: the API has no auth and must stay on 127.0.0.1 "
            "(O-05). Pass --unsafe-bind only inside a container published on localhost."
        )
    msg = f"WARNING: binding {host!r}: the unauthenticated API is reachable beyond localhost"
    print(msg, file=sys.stderr)
    log.warning("api.unsafe_bind", host=host)


def demo_settings(settings: Settings, state_dir: str) -> Settings:
    data = settings.model_dump(mode="python", exclude=set(SECRET_FIELDS))
    data["app"] = {**data["app"], "record": False, "state_dir": state_dir}
    data["providers"]["price"]["chain"] = ["finnhub", "alpaca"]
    data["providers"]["news"].update(primaries=[], media_chain=["finnhub_news"], enrichers=[])
    data["clustering"] = {**data["clustering"], "embedder": "hashing"}
    data["storage"] = {**data["storage"], "backend": "memory"}  # the demo never touches Mongo
    data["summariser"] = {**data["summariser"], "enabled": False}
    data.update(DEMO_KEYS)
    return Settings(_env_file=None, **data)


def demo_start(lines: list[dict[str, Any]]) -> datetime:
    if not lines:
        raise SystemExit("demo: no recordings found")
    return min(datetime.fromisoformat(str(ln["ts"])) for ln in lines)


async def serve(args: argparse.Namespace) -> int:
    import uvicorn

    from newsengine.api.app import create_app
    from newsengine.engine.pipeline import Engine
    from newsengine.engine.storage import StorageConfigError, store_backend
    from newsengine.market.calendar import StaticCalendar, make_calendar
    from newsengine.recording.replay import ReplayTransport
    from newsengine.replay.runner import recording_lines

    settings = load_settings(args.config)
    check_bind(args.host or settings.api.host, unsafe=args.unsafe_bind)  # before anything else
    configure_logging(
        settings.app.log_level,
        json=settings.app.log_json,
        known_secrets=[
            getattr(settings, n).get_secret_value() for n in SECRET_FIELDS if settings.has_secret(n)
        ],
    )
    state_dir = args.state_dir or settings.app.state_dir
    transport = None
    clock: Clock
    if args.demo:
        lines = recording_lines(Path(args.demo_dir))
        state_dir = args.state_dir or tempfile.mkdtemp(prefix="newsengine-demo-")
        settings = demo_settings(settings, state_dir)
        clock = ScaledClock(demo_start(lines), speed=args.speed)
        transport = ReplayTransport(lines, clock)
        calendar: Any = StaticCalendar(
            pre=settings.market.pre,
            post_end=settings.market.post_end,
            early_close_post_end=settings.market.early_close_post_end,
        )
        log.info("demo.start", at=clock.now().isoformat(), speed=args.speed, state=state_dir)
    else:
        clock = SystemClock()
        today = clock.now().date()
        # pandas_market_calendars loads synchronously: keep it off the event loop (P2 note)
        calendar = await asyncio.to_thread(
            make_calendar,
            today,
            pre=settings.market.pre,
            post_end=settings.market.post_end,
            early_close_post_end=settings.market.early_close_post_end,
        )
    try:
        log.info("store.backend", backend=store_backend(settings))
    except StorageConfigError as exc:
        raise SystemExit(str(exc)) from None
    engine = Engine.build(
        settings,
        clock,
        None,  # from settings: Mongo behind the outbox when MONGODB_URI is set (P9b)
        calendar=calendar,
        state_dir=state_dir,
        transport=transport,
    )
    app = create_app(settings, engine=engine, manage_engine=True)
    host = args.host or settings.api.host
    port = args.port or settings.api.port
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=settings.app.log_level.lower(),
        lifespan="on",
    )
    log.info("api.listening", host=host, port=port)
    await uvicorn.Server(config).serve()
    return 0


# ---------------------------------------------------------------- replay / compare
def _replay_sources(
    args: argparse.Namespace, settings: Settings
) -> tuple[str, list[tuple[str, Path]]]:
    from newsengine.replay.runner import parse_days

    if args.dir is not None:
        return args.dir.name, [(args.dir.name, args.dir)]
    root = Path(args.recordings or settings.app.recordings_dir)
    days = [args.day] if args.day is not None else parse_days(args.days)
    name = days[0].isoformat() if len(days) == 1 else f"{days[0]}..{days[-1]}"
    return name, [(d.isoformat(), root / d.isoformat()) for d in days]


def _default_config() -> Settings:
    """``./config.toml`` if present, else the defaults; never the environment."""
    from newsengine.replay.runner import settings_from_toml

    default = Path("config.toml")
    return settings_from_toml(default if default.is_file() else None)


def _warn_env_overrides(cmd: str) -> None:
    import os

    from newsengine.replay.runner import env_overrides

    names = env_overrides(os.environ)
    if names:
        print(
            f"WARNING {cmd}: ignoring environment overrides {', '.join(names)}: "
            "replays use the TOML config files only",
            file=sys.stderr,
        )


def _labels(args: argparse.Namespace) -> list[Any] | None:
    from newsengine.replay.labels import load_labels

    return load_labels(args.labels) if args.labels is not None else None


async def replay_cmd(args: argparse.Namespace) -> int:
    from newsengine.replay.compare import load_config
    from newsengine.replay.runner import ReplayError, run_days

    configure_logging(args.log_level, json=False)
    if args.compare is not None:
        args.base, args.trial = args.compare
        args.overrides = []
        return await compare_cmd(args, configured=True)
    _warn_env_overrides(args.cmd)
    settings = load_config(args.config) if args.config else _default_config()
    name, sources = _replay_sources(args, settings)
    out = args.out or Path("runs") / name.replace("..", "_")
    try:
        multi = await run_days(
            sources, settings, out, labels=_labels(args), config_path=args.config
        )
    except ReplayError as exc:
        print(f"replay: {exc}", file=sys.stderr)
        return 1
    for run in multi.runs:
        print((Path(out) / run.name / "report.md").read_text(encoding="utf-8"))
    if len(multi.runs) > 1 or multi.skipped:
        print((Path(out) / "report.md").read_text(encoding="utf-8"))
    print(f"replay: wrote {out}")
    return 0


async def compare_cmd(args: argparse.Namespace, *, configured: bool = False) -> int:
    from newsengine.replay.compare import compare, load_config, with_overrides
    from newsengine.replay.runner import ReplayError

    if not configured:
        configure_logging(args.log_level, json=False)
    if not configured:
        _warn_env_overrides(args.cmd)
    base = load_config(args.base) if args.base else _default_config()
    trial: Path | Settings
    if args.trial is not None:
        trial = args.trial
    elif args.overrides:
        trial = with_overrides(base, args.overrides)
    else:
        print("compare: give a trial config or --set KEY=VALUE", file=sys.stderr)
        return 2
    name, sources = _replay_sources(args, base)
    out = args.out or Path("runs") / ("compare-" + name.replace("..", "_"))
    try:
        base_cfg: Path | Settings = args.base or base
        table = await compare(sources, base_cfg, trial, _labels(args), out_dir=out)
    except ReplayError as exc:
        print(f"compare: {exc}", file=sys.stderr)
        return 1
    print(table.markdown())
    print(f"compare: wrote {out}")
    return 0


def feed_url(settings: Settings) -> str:
    """Where the feed connects: the configured API, with 0.0.0.0 (Docker) read as loopback."""
    host = settings.api.host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{settings.api.port}/stream"


def feed(args: argparse.Namespace) -> int:
    from newsengine.feed import main as feed_main

    url = args.url or feed_url(load_settings(args.config))
    return feed_main(url)


# ---------------------------------------------------------------- db init
async def db_init(
    settings: Settings, *, vector_index: bool = False, client_factory: Any = None
) -> int:
    """Create everything ``MongoStore`` needs, idempotently, and print what was done plus
    the vector index JSON for the Atlas UI. Never prints the URI."""
    from newsengine.engine.storage import StorageConfigError, make_mongo
    from newsengine.store.mongo import VECTOR_INDEX, vector_index_definition

    try:
        store = make_mongo(settings, client_factory)
    except StorageConfigError:
        print("db init: MONGODB_URI is not set (put it in .env)", file=sys.stderr)
        return 2
    try:
        if not await store.ping():
            print("db init: cannot reach MongoDB (check the URI and network)", file=sys.stderr)
            return 1
        await store.setup()
        for action in store.setup_actions:
            print(action)
        if vector_index:
            print(f"vector index {await store.create_vector_index()} requested")
        ready = await store.vector_index_ready(refresh=True)
        print(f"vector index {VECTOR_INDEX}: {'ready' if ready else 'missing or building'}")
        if not ready:
            print("Atlas UI > Search > Create index > Vector Search JSON editor, collection")
            print(f"'{settings.storage.db}.articles', name '{VECTOR_INDEX}':")
            print(json.dumps(vector_index_definition(store.vector_dims), indent=2))
    finally:
        await store.close()
    return 0


def replay_dead(settings: Settings, state_dir: str | None = None) -> int:
    """Move ``outbox_dead`` rows back into the outbox; the running (or next) engine drains
    them. Safe while the engine runs (SQLite WAL)."""
    from newsengine.localdb import LocalDB
    from newsengine.store.durable import requeue_dead

    path = Path(state_dir or settings.app.state_dir) / "local.sqlite3"
    if not path.exists():
        print(f"db replay-dead: {path} not found", file=sys.stderr)
        return 2
    db = LocalDB(path)
    try:
        n = requeue_dead(db)
    finally:
        db.close()
    print(f"requeued {n} dead outbox rows")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "check-config":
        return check_config(args.config)
    if args.cmd == "feed":
        return feed(args)
    if args.cmd == "serve":
        return asyncio.run(serve(args))
    if args.cmd in ("replay", "compare"):
        from newsengine.replay.labels import LabelError

        run = replay_cmd if args.cmd == "replay" else compare_cmd
        try:
            return asyncio.run(run(args))
        except (LabelError, FileNotFoundError, ValueError) as exc:
            # a bad labels file, a missing config or a bad --set/--days: one line, no traceback
            print(f"{args.cmd}: {exc}", file=sys.stderr)
            return 2
    if args.cmd == "db" and args.db_cmd == "replay-dead":
        return replay_dead(load_settings(args.config), args.state_dir)
    if args.cmd in ("db", "init-db"):
        settings = load_settings(args.config)
        return asyncio.run(db_init(settings, vector_index=args.vector_index))
    return 2  # pragma: no cover (argparse enforces the choices)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
