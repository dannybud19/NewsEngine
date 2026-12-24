"""The checks behind ``doctor`` and ``setup`` [O-90].

Each network check makes one cheap call, through the engine's own adapter for all but Claude
(a summary costs money, so it only asks about the model). Recording is off and nothing is
retried. A check returns one plain sentence; when something is wrong, it says what to do.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx

from newsengine.clock import Clock, SystemClock
from newsengine.config import SECRET_FIELDS, Settings
from newsengine.golive.envfile import read_env
from newsengine.market.calendar import StaticCalendar
from newsengine.market.quiet import QuietHours
from newsengine.providers.http import DEFAULT_USER_AGENT, fetch
from newsengine.reliability.errors import (
    AuthError,
    BadData,
    ProviderError,
    RateLimited,
    StaleData,
    TransientError,
)

Level = Literal["ok", "note", "warn", "FAIL"]

ALPACA_SITE = "https://app.alpaca.markets"
FINNHUB_SITE = "https://finnhub.io"
CLAUDE_SITE = "https://platform.claude.com"
MASSIVE_SITE = "https://massive.com"
CLAUDE_API = "https://api.anthropic.com/v1/models"
LOW_DISK, NO_DISK = 1_000_000_000, 200_000_000
# macOS keeps background programs out of these
GUARDED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents")


@dataclass(frozen=True)
class Check:
    name: str
    level: Level
    text: str
    refused: bool = False  # the service answered, and it does not accept this value
    then: str = ""  # the command to run next; ``setup`` leaves it out


@dataclass
class Net:
    """How the checks reach the outside. Tests replace ``transport`` and ``mongo_client``."""

    clock: Clock = field(default_factory=SystemClock)
    transport: httpx.AsyncBaseTransport | None = None
    timeout_s: float = 10.0
    mongo_client: Callable[..., Any] | None = None

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout_s,
            headers={"User-Agent": DEFAULT_USER_AGENT},
            transport=self.transport,
            follow_redirects=True,
        )


# ---------------------------------------------------------------- what went wrong
def _status(exc: BaseException) -> str:
    """``HTTP 403`` out of the engine's own error text, and nothing else from it."""
    found = re.match(r"HTTP \d{3}", str(exc))
    return found.group() if found else ""


def problem(
    name: str, service: str, exc: BaseException, *, refused: str, required: bool = False
) -> Check:
    """The sentence for a failed call. ``refused`` says what to do about a 401 or 403."""
    bad: Level = "FAIL" if required else "warn"
    if isinstance(exc, AuthError):
        why = f" ({_status(exc)})" if _status(exc) else ""
        text = f"{service} refused this{why}. {refused}"
        return Check(name, bad, text, refused=True, then="Then run `make setup`.")
    if isinstance(exc, RateLimited):
        text = f"{service} says there were too many requests. Wait a minute, then check again."
        return Check(name, "warn", text)
    if isinstance(exc, TransientError) and exc.is_connect:
        text = f"Could not reach {service}. Check the internet connection, then check again."
        return Check(name, bad, text)
    if isinstance(exc, (TransientError, TimeoutError)):
        said = f" ({_status(exc)})" if _status(exc) else ""
        text = f"{service} gave no usable answer{said}. Check again in a few minutes."
        return Check(name, bad, text)
    said = f" ({_status(exc)})" if _status(exc) else ""
    return Check(name, bad, f"{service} sent an answer NewsEngine does not understand{said}.")


async def guarded(name: str, net: Net, check: Awaitable[list[Check]]) -> list[Check]:
    """A check never takes the others down, and never hangs. An untested Alpaca key is not a
    pass: it is the one that price alerts need."""
    level: Level = "FAIL" if name == "Alpaca" else "warn"
    try:
        return await net.clock.wait_for(check, net.timeout_s * 2)
    except TimeoutError:
        return [Check(name, level, "No answer in time. Check again in a few minutes.")]
    except Exception as exc:
        text = f"This check stopped on an error of its own ({type(exc).__name__})."
        return [Check(name, level, text)]


def _secret(settings: Settings, name: str) -> str:
    value = getattr(settings, name)
    return "" if value is None else str(value.get_secret_value())


# ---------------------------------------------------------------- one call per key
async def check_alpaca(settings: Settings, net: Net) -> list[Check]:
    from newsengine.providers.price.alpaca import AlpacaPrice

    name = "Alpaca"
    key, secret = _secret(settings, "alpaca_api_key_id"), _secret(settings, "alpaca_api_secret_key")
    if not key and not secret:
        text = (
            "No key yet, so price moves without news stay on hold. Make a free key pair at "
            f"{ALPACA_SITE}, then run `make setup`."
        )
        return [Check(name, "FAIL", text)]
    if not key or not secret:
        missing = "ALPACA_API_SECRET_KEY" if key else "ALPACA_API_KEY_ID"
        text = f"Alpaca needs two values and {missing} is empty. Run `make setup`."
        return [Check(name, "FAIL", text)]
    async with net.client() as client:
        adapter = AlpacaPrice(client, key, secret, clock=net.clock, calendar=StaticCalendar())
        try:
            quotes = await adapter.get_quotes(settings.symbols)
        except StaleData as exc:  # an old trade: the key works
            quotes = list(exc.data or [])
        except ProviderError as exc:
            again = f"Make a new key pair at {ALPACA_SITE} and copy both parts."
            return [problem(name, "Alpaca", exc, refused=again, required=True)]
    absent = [s for s in settings.symbols if s not in {q.ticker for q in quotes}]
    dated = [q for q in quotes if q.prev_close_date is not None]
    if absent or not dated:
        what = f"nothing for {', '.join(absent)}" if absent else "no date on the previous close"
        text = f"The key works, but Alpaca sent {what}. Alerts on hold can be the result."
        return [Check(name, "warn", text)]
    day = max(q.prev_close_date for q in dated if q.prev_close_date is not None)
    text = f"Key works. Prices for {len(quotes)} stocks, previous close from {_day(day)}."
    return [Check(name, "ok", text)]


async def check_finnhub(settings: Settings, net: Net) -> list[Check]:
    from newsengine.providers.price.finnhub import FinnhubPrice

    name = "Finnhub"
    key = _secret(settings, "finnhub_api_key")
    if not key:
        text = (
            "No key. It is the first source for prices and news, and it is free: "
            f"{FINNHUB_SITE}, then `make setup`."
        )
        return [Check(name, "warn", text)]
    async with net.client() as client:
        adapter = FinnhubPrice(client, key, clock=net.clock, calendar=StaticCalendar())
        try:
            await adapter.get_quotes(settings.symbols[:1])
        except StaleData:
            pass
        except ProviderError as exc:
            again = f"Copy the key again from {FINNHUB_SITE}."
            return [problem(name, "Finnhub", exc, refused=again)]
    return [Check(name, "ok", "Key works.")]


async def check_massive(settings: Settings, net: Net) -> list[Check]:
    from newsengine.providers.news.massive import MassiveNews

    name = "Massive"
    key = _secret(settings, "massive_api_key")
    if not key:
        return [Check(name, "note", "No key. Optional: one more news source.")]
    async with net.client() as client:
        adapter = MassiveNews(client, key, clock=net.clock, limit=1)
        since = net.clock.now() - timedelta(days=2)
        try:
            await adapter.get_news(settings.symbols[:1], since)
        except ProviderError as exc:
            again = f"Copy the key again from {MASSIVE_SITE}."
            return [problem(name, "Massive", exc, refused=again)]
    return [Check(name, "ok", "Key works.")]


async def check_sec(settings: Settings, net: Net) -> list[Check]:
    from newsengine.providers.news.edgar import EdgarFilings, disabled_reason

    name = "SEC filings"
    contact = _secret(settings, "sec_user_agent")
    if disabled_reason(contact):
        text = (
            "Off. The SEC wants a name and an email with each request (no sign-up). "
            "Run `make setup`."
        )
        return [Check(name, "warn", text)]
    if not contact.isascii():
        text = "The SEC line has an accented letter, which cannot be sent. Use plain letters."
        return [Check(name, "warn", text, refused=True)]
    cik = next((t.cik for t in settings.tickers if t.cik), None)
    if cik is None:
        return [Check(name, "note", "No watched stock has an SEC number in config.toml.")]
    async with net.client() as client:
        try:
            await EdgarFilings(client, contact, {}, clock=net.clock).submissions(cik)
        except ProviderError as exc:
            again = "It wants a real name and email."
            return [problem(name, "The SEC", exc, refused=again)]
    return [Check(name, "ok", "The SEC accepts your name and email.")]


async def check_claude(settings: Settings, net: Net) -> list[Check]:
    """Asks about the model, which checks key and model name and writes no text."""
    name = "Claude"
    key = _secret(settings, "anthropic_api_key")
    if not key:
        text = f"No key. Reasons will be headlines. For written reasons: {CLAUDE_SITE}."
        return [Check(name, "note", text)]
    if not settings.summariser.enabled:
        return [Check(name, "note", "There is a key, but config.toml turns the summariser off.")]
    model = settings.summariser.model
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    async with net.client() as client:
        try:
            await fetch(client, f"{CLAUDE_API}/{quote(model, safe='')}", headers=headers)
        except ProviderError as exc:
            if _status(exc) == "HTTP 404":
                text = f"The key works, but it cannot use {model}. Change `model` in config.toml."
                return [Check(name, "warn", text)]
            refused = f"Make a new key at {CLAUDE_SITE}."
            return [problem(name, "Claude", exc, refused=refused)]
    text = f"Key works for {model}. This does not show whether it has credit."
    return [Check(name, "ok", text)]


async def check_mongo(settings: Settings, net: Net) -> list[Check]:
    from newsengine.engine.storage import StorageConfigError, make_mongo, store_backend

    name = "MongoDB"
    try:
        backend = store_backend(settings)
    except StorageConfigError:
        text = "config.toml asks for MongoDB but MONGODB_URI is empty. Set `backend` to auto."
        return [Check(name, "FAIL", text)]
    if backend != "mongo":
        return [Check(name, "note", "Not used. Everything stays on this computer.")]
    store = make_mongo(settings, net.mongo_client, net.clock)
    try:
        if not await store.ping():
            text = (
                "MongoDB does not answer. Check the address and password in MONGODB_URI, and "
                "on Atlas allow this computer's IP address."
            )
            return [Check(name, "warn", text)]
        await store.init()
        if store.missing:
            text = "Connected, but not prepared. Run `.venv/bin/newsengine db init` once."
            return [Check(name, "warn", text)]
    finally:
        await store.close()
    return [Check(name, "ok", "Connected and prepared.")]


async def check_feeds(settings: Settings, net: Net) -> list[Check]:
    from newsengine.providers.news._feeds import parse_feed

    name = "Company feeds"
    bad: list[Check] = []
    count = 0
    async with net.client() as client:
        for t in settings.tickers:
            for url in t.ir_feeds:
                count += 1
                try:
                    resp = await fetch(client, url, now=net.clock.now())
                    if next(parse_feed(resp.content), None) is None:
                        raise BadData("empty")
                except (TransientError, RateLimited):
                    text = f"No answer from the {t.symbol} feed at {_host(url)}. Check again later."
                    bad.append(Check(name, "warn", text))
                except ProviderError as exc:
                    said = _status(exc) or "no news in it"
                    text = (
                        f"The {t.symbol} feed address does not work ({said}). Look for the new "
                        f"one on the company's news page and change it in config.toml: {url}"
                    )
                    bad.append(Check(name, "warn", text))
    if not count:
        return [Check(name, "note", "None in config.toml.")]
    return bad or [Check(name, "ok", f"All {count} addresses in config.toml work.")]


def _host(url: str) -> str:
    return urlsplit(url).hostname or url


NET_CHECKS: tuple[tuple[str, Callable[[Settings, Net], Awaitable[list[Check]]]], ...] = (
    ("Alpaca", check_alpaca),
    ("Finnhub", check_finnhub),
    ("SEC filings", check_sec),
    ("Claude", check_claude),
    ("Massive", check_massive),
    ("MongoDB", check_mongo),
    ("Company feeds", check_feeds),
)


# ---------------------------------------------------------------- this computer
def guarded_folder(root: Path, home: Path) -> str | None:
    """The folder macOS keeps background programs out of, when ``root`` is inside one."""
    root = root.resolve()
    return next((g for g in GUARDED if root.is_relative_to((home / g).resolve())), None)


def check_folder(root: Path, *, home: Path, mac: bool) -> Check:
    name = "Folder"
    if not (root / "config.toml").is_file():
        text = "There is no config.toml here. Go to the NewsEngine folder first (`cd`)."
        return Check(name, "FAIL", text)
    inside = guarded_folder(root, home)
    if mac and inside:
        text = (
            f"NewsEngine is inside {inside}, which macOS closes to background programs. Move "
            "the folder to your home folder, then run `make install` again."
        )
        return Check(name, "warn", text)
    return Check(name, "ok", str(root))


def check_env_file(root: Path, environ: Mapping[str, str]) -> list[Check]:
    name = ".env"
    path = root / ".env"
    if not path.is_file():
        return [Check(name, "FAIL", "There is no .env yet. Run `make setup`.")]
    out: list[Check] = []
    if path.stat().st_mode & 0o077:
        text = "Other users of this computer can read your keys. Run `chmod 600 .env`."
        out.append(Check(name, "warn", text))
    saved = read_env(path)
    names = [f.upper() for f in SECRET_FIELDS]
    only_here = [n for n in names if environ.get(n) and environ[n].strip() != saved.get(n)]
    if only_here:
        text = (
            f"{', '.join(only_here)} is set in this terminal and is used instead of .env. The "
            "background service cannot see it: put it in .env with `make setup`."
        )
        out.append(Check(name, "warn", text))
    return out or [Check(name, "ok", "Found, and only you can read it.")]


def check_extras() -> Check:
    name = "Extras"
    if find_spec("yfinance") is None:
        text = "yfinance is missing, so there is one price source less. Run `make install`."
        return Check(name, "warn", text)
    python = f"Python {sys.version_info.major}.{sys.version_info.minor}"
    return Check(name, "ok", f"{python}, yfinance installed.")


def check_disk(state_dir: Path) -> Check:
    name = "Disk"
    there = state_dir.resolve()
    while not there.exists():
        there = there.parent
    if not os.access(there, os.W_OK):
        return Check(name, "FAIL", f"NewsEngine may not write in {there}. Change its owner.")
    free = shutil.disk_usage(there).free
    size = f"{free / 1e9:.1f} GB free"
    if free < NO_DISK:
        return Check(name, "FAIL", f"Only {size}. Make room first: a full disk stops alerts.")
    if free < LOW_DISK:
        return Check(name, "warn", f"Only {size}. Make some room soon.")
    return Check(name, "ok", f"{size}.")


def port_state(host: str, port: int) -> Literal["free", "ours", "taken", "bad"]:
    from newsengine.api.server import bind_sockets
    from newsengine.lock import StartError

    try:
        for s in bind_sockets(host, port):
            s.close()
    except StartError as exc:
        if getattr(exc.__cause__, "errno", None) != errno.EADDRINUSE:
            return "bad"
        return "ours" if answers(host, port) else "taken"
    return "free"


def answers(host: str, port: int) -> bool:
    """True when a NewsEngine answers here."""
    where = f"[{host}]" if ":" in host else host
    try:
        r = httpx.get(f"http://{where}:{port}/healthz", timeout=3, trust_env=False)
        return isinstance(r.json(), dict) and "ok" in r.json()
    except (httpx.HTTPError, ValueError):
        return False


def check_port(settings: Settings) -> Check:
    name, port = "Port", settings.api.port
    state = port_state(settings.api.host, port)
    if state == "ours":
        return Check(name, "ok", f"NewsEngine is running now: http://127.0.0.1:{port}/ui/")
    if state == "free":
        return Check(name, "ok", f"{port} is free.")
    if state == "bad":
        text = "The address in config.toml cannot be used. Set `host` to 127.0.0.1 again."
        return Check(name, "FAIL", text)
    text = (
        f"Another program uses port {port}. Stop it, or add the line NE_API__PORT={port + 1} "
        "to .env."
    )
    return Check(name, "FAIL", text)


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def _days(days: list[int]) -> str:
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    days = sorted(set(days))
    if len(days) > 2 and days == list(range(days[0], days[-1] + 1)):
        return f"{names[days[0] - 1]} to {names[days[-1] - 1]}"
    return ", ".join(names[d - 1] for d in days)


def check_hours(settings: Settings, now: datetime, local: tzinfo | None = None) -> Check:
    """The interrupt window in both zones [D-17, D-25]. Changes nothing."""
    name = "Hours"
    cfg = settings.quiet_hours
    try:
        quiet = QuietHours(cfg)
    except ValueError:
        text = "In config.toml, `end` must be later than `start` under [quiet_hours]."
        return Check(name, "FAIL", text)
    start = quiet.window_start(now.astimezone(quiet.tz).date())
    first, last = start.astimezone(quiet.tz), start.astimezone(quiet.tz)
    hours, minutes = (int(x) for x in cfg.end.split(":"))
    last = last.replace(hour=hours, minute=minutes)
    here = [t.astimezone(local) for t in (first, last)]
    text = f"Alerts may interrupt {_days(cfg.work_days)}, {cfg.start} to {cfg.end} {cfg.tz}. "
    if here[0].utcoffset() == first.utcoffset():
        return Check(name, "ok", text + "This computer is on the same time.")
    zone = here[0].tzname() or "local time"
    text += f"On this computer's clock ({zone}) that is {here[0]:%H:%M} to {here[1]:%H:%M}."
    return Check(name, "note", text)
