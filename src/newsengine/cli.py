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

Before the engine is built, ``serve`` locks the state folder and takes the port, so a second
copy ends with one line and touches nothing. Ctrl-C, a bad config and a folder it cannot write
to end with one line too. The log is plain text on a terminal and JSON everywhere else;
``app.log_json`` in config.toml (or ``NE_APP__LOG_JSON``) forces one of them.

``score-news`` runs the labelled headlines in ``tests/fixtures/news_judgement`` through the
rules, and with ``--with-claude`` through the second opinion too: is it worth switching on? [O-96]

``setup``, ``doctor`` and ``service`` (``newsengine.golive``, O-90) are the way to go live: ask
for the keys and test them, say in plain words what is wrong, and keep the engine running on a
Mac. ``notch`` builds the small Mac app that shows the pill at the notch.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import sqlite3
import sys
import tempfile
import tomllib
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import ValidationError
from pydantic_settings import SettingsError

from newsengine.clock import Clock, ScaledClock, SystemClock
from newsengine.config import DEFAULT_CONFIG_PATH, SECRET_FIELDS, Settings, load_settings
from newsengine.logging import (
    RotatingFile,
    configure_logging,
    get_logger,
    route_stdlib_logging,
)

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
    s.add_argument(
        "--log-file", type=Path, default=None, help="log here instead (3 files of 5 MB are kept)"
    )
    s.add_argument("--demo", action="store_true", help="replay the recorded fixture day")
    s.add_argument("--demo-dir", type=Path, default=DEMO_DIR, help="recordings to replay")
    s.add_argument("--speed", type=float, default=60.0, help="demo clock speed (x real time)")
    c = sub.add_parser("check-config", help="print the effective config, secrets masked")
    c.add_argument("--config", type=Path, default=None)
    _golive_args(sub)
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
    n = sub.add_parser("score-news", help="how well the news rules judge headlines, and Claude")
    n.add_argument("--with-claude", action="store_true", help="also ask Claude; asks before paying")
    n.add_argument("--config", type=Path, default=None)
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


def _golive_args(sub: Any) -> None:
    dr = sub.add_parser("doctor", help="check keys, folders and feeds, and say what to do")
    dr.add_argument("--config", type=Path, default=None)
    dr.add_argument("--offline", action="store_true", help="only what needs no internet")
    st = sub.add_parser("setup", help="ask for the keys, test each one and save them in .env")
    st.add_argument("--offline", action="store_true", help="save the keys without testing them")
    sv = sub.add_parser("service", help="run in the background on a Mac (not yet tried on a Mac)")
    ssub = sv.add_subparsers(dest="service_cmd", required=True)
    ssub.add_parser("install", help="start now and at every login; also restarts it")
    ssub.add_parser("uninstall", help="stop it and take it out of login")
    ssub.add_parser("status", help="is it running, and its last warnings")
    lg = ssub.add_parser("logs", help="the end of the log")
    lg.add_argument("-n", "--lines", type=int, default=50)
    lg.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")
    nt = sub.add_parser("notch", help="the pill at the MacBook notch (never run on a Mac yet)")
    nsub = nt.add_subparsers(dest="notch_cmd", required=True)
    nsub.add_parser("install", help="build it, start it now and at every login")
    nsub.add_parser("uninstall", help="stop it and remove it")
    rn = ssub.add_parser("run", help="what macOS starts; not for the terminal")
    rn.add_argument("--log-file", type=Path, required=True)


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


class NotNow(SystemExit):
    """``serve`` could not start, but nothing is wrong with the settings: the port or the
    folder is taken, or the disk is full. The background service tries again."""


# ---------------------------------------------------------------- settings
def read_settings(config: Path | None) -> Settings:
    """Settings, or a one-line exit: a config file named on the command line must exist, and
    a bad value is named without printing it (it may be a key)."""
    if config is not None and not config.is_file():
        raise SystemExit(f"config file not found: {config}")
    name = config or DEFAULT_CONFIG_PATH
    try:
        return load_settings(config)
    except ValidationError as exc:
        lines = []
        for e in exc.errors(include_url=False, include_input=False, include_context=False):
            where = ".".join(str(x) for x in e["loc"]) or "settings"
            lines.append(f"  {where}: {e['msg'].removeprefix('Value error, ')}")
        raise SystemExit(
            f"bad setting in {name}, .env or the environment:\n" + "\n".join(lines)
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"{name} is not valid TOML: {exc}") from None
    except (SettingsError, UnicodeDecodeError, OSError) as exc:
        raise SystemExit(f"cannot read the settings: {exc}") from None


def known_secrets(settings: Settings) -> list[str]:
    """What the log masks: every key, and the password inside the Mongo address."""
    found = [
        getattr(settings, n).get_secret_value() for n in SECRET_FIELDS if settings.has_secret(n)
    ]
    if settings.mongodb_uri is not None:
        try:
            password = urlsplit(settings.mongodb_uri.get_secret_value()).password
        except ValueError:  # a malformed address: masked whole above
            password = None
        if password:
            found += [password, unquote(password)]
    return found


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

    settings = read_settings(config)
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
    data["second_opinion"] = {**data["second_opinion"], "enabled": False}
    data.update(DEMO_KEYS)
    return Settings(_env_file=None, **data)


def demo_start(lines: list[dict[str, Any]]) -> datetime:
    if not lines:
        raise SystemExit("demo: no recordings found")
    return min(datetime.fromisoformat(str(ln["ts"])) for ln in lines)


async def serve(args: argparse.Namespace) -> int:
    import uvicorn

    from newsengine.api.app import create_app
    from newsengine.api.server import (
        GRACEFUL_SHUTDOWN_S,
        EngineServer,
        bind_sockets,
    )
    from newsengine.engine.pipeline import Engine
    from newsengine.engine.storage import StorageConfigError, store_backend
    from newsengine.lock import BusyError, StartError, claim_state_dir
    from newsengine.market.calendar import StaticCalendar, make_calendar
    from newsengine.recording.replay import ReplayTransport
    from newsengine.replay.runner import recording_lines

    settings = read_settings(args.config)
    host = args.host or settings.api.host
    port = settings.api.port if args.port is None else args.port
    check_bind(host, unsafe=args.unsafe_bind)  # before anything else
    sink = RotatingFile(args.log_file) if args.log_file is not None else None
    asked = "log_json" in settings.app.model_fields_set
    as_json = settings.app.log_json if asked else sink is None and not sys.stderr.isatty()
    configure_logging(
        settings.app.log_level, json=as_json, known_secrets=known_secrets(settings), sink=sink
    )
    route_stdlib_logging(settings.app.log_level, json=as_json, sink=sink)
    if args.demo:
        state_dir = args.state_dir or tempfile.mkdtemp(prefix="newsengine-demo-")
    else:
        state_dir = args.state_dir or settings.app.state_dir
    try:  # before the engine opens a database or calls a provider
        lock = claim_state_dir(Path(state_dir))
        sockets = bind_sockets(host, port)
    except BusyError as exc:
        raise NotNow(str(exc)) from None
    except StartError as exc:
        raise SystemExit(str(exc)) from None
    log_paths(args.config, settings, state_dir)
    transport = None
    clock: Clock
    if args.demo:
        if not Path(args.demo_dir).is_dir():
            raise SystemExit(f"demo recordings not found: {args.demo_dir} (run it from the repo)")
        lines = recording_lines(Path(args.demo_dir))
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
    try:
        engine = Engine.build(
            settings,
            clock,
            None,  # from settings: Mongo behind the outbox when MONGODB_URI is set (P9b)
            calendar=calendar,
            state_dir=state_dir,
            transport=transport,
        )
    except (sqlite3.Error, OSError) as exc:
        raise NotNow(f"cannot use the state folder {state_dir}: {exc}") from None
    app = create_app(settings, engine=engine, manage_engine=True)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_config=None,  # route_stdlib_logging formats and masks these lines
        access_log=settings.app.log_level.upper() == "DEBUG",  # an open page polls all day
        lifespan="on",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
    )
    server = EngineServer(config, sockets, engine.bus.close_subscribers)
    await server.serve()
    os.close(lock)
    return 1 if server.failed else 0


def log_paths(config: Path | None, settings: Settings, state_dir: str) -> None:
    """Which files this run uses: started from the wrong folder, it would quietly run on the
    built-in defaults and a new, empty state folder."""
    file = config or DEFAULT_CONFIG_PATH
    found = file.is_file()
    log.info(
        "serve.paths",
        config=str(file.resolve()) if found else "built-in defaults",
        env=str(Path(".env").resolve()) if Path(".env").is_file() else "none",
        state=str(Path(state_dir).resolve()),
        recordings=str(Path(settings.app.recordings_dir).resolve()),
    )
    if not found:
        log.warning("serve.no_config_file", folder=str(Path.cwd()), using="built-in defaults")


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

    url = args.url or feed_url(read_settings(args.config))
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
    try:
        return _run(_parser().parse_args(argv))
    except KeyboardInterrupt:  # Ctrl-C before the server is up, or in any other command
        print("stopped", file=sys.stderr)
        return 130


def _run(args: argparse.Namespace) -> int:
    if args.cmd == "check-config":
        return check_config(args.config)
    if args.cmd == "feed":
        return feed(args)
    if args.cmd == "serve":
        return asyncio.run(serve(args))
    if args.cmd == "score-news":
        from newsengine.replay.score_news import score_news

        configure_logging("ERROR", json=False)
        return asyncio.run(score_news(read_settings(args.config), with_claude=args.with_claude))
    if args.cmd == "doctor":
        from newsengine.golive import doctor

        return asyncio.run(doctor.main(args.config, offline=args.offline))
    if args.cmd == "setup":
        from newsengine.golive import setup

        return asyncio.run(setup.main(offline=args.offline))
    if args.cmd == "notch":
        from newsengine.golive import notch

        return notch.main(args)
    if args.cmd == "service":
        from newsengine.golive import service

        return service.main(args)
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
        return replay_dead(read_settings(args.config), args.state_dir)
    if args.cmd in ("db", "init-db"):
        settings = read_settings(args.config)
        return asyncio.run(db_init(settings, vector_index=args.vector_index))
    return 2  # pragma: no cover (argparse enforces the choices)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
