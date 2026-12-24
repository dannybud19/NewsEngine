"""``newsengine setup``: ask for each key, test it, save it [O-90].

Keys are typed without echo and never shown again, not even in part. Each answer is saved as
soon as it is given, so stopping halfway keeps what is done. Enter keeps what is there.
"""

from __future__ import annotations

import getpass
import sys
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from newsengine.config import SECRET_FIELDS, Settings, load_settings
from newsengine.golive import checks, doctor, service
from newsengine.golive.checks import Check, Net
from newsengine.golive.envfile import EnvFileError, read_env, write_env

Ask = Callable[[str], str]


@dataclass(frozen=True)
class Step:
    title: str
    about: str
    where: str
    keys: tuple[tuple[str, str], ...]  # (name in .env, what to call it)
    check: Callable[[Settings, Net], Awaitable[list[Check]]]


STEPS: tuple[Step, ...] = (
    Step(
        "Alpaca (required, free)",
        "Prices, and the dated closing price that price alerts wait for.",
        f"{checks.ALPACA_SITE}: sign up, a paper account is enough, then create an API key.",
        (("ALPACA_API_KEY_ID", "Key ID"), ("ALPACA_API_SECRET_KEY", "Secret key")),
        checks.check_alpaca,
    ),
    Step(
        "SEC filings (advised, free, no sign-up)",
        "The SEC wants a name and an email with each request. They go to the SEC only.",
        "",
        (("SEC_USER_AGENT", ""),),
        checks.check_sec,
    ),
    Step(
        "Finnhub (advised, free)",
        "The first source for prices and company news.",
        f"{checks.FINNHUB_SITE}: sign up, the key is on the dashboard.",
        (("FINNHUB_API_KEY", "API key"),),
        checks.check_finnhub,
    ),
    Step(
        "Claude (advised, paid, stops at the monthly budget in config.toml)",
        "Writes the one-line reason. Without it you see the headline.",
        f"{checks.CLAUDE_SITE}: add some credit, then create an API key.",
        (("ANTHROPIC_API_KEY", "API key"),),
        checks.check_claude,
    ),
    Step(
        "Massive (optional, free)",
        "One more news source.",
        f"{checks.MASSIVE_SITE}: sign up, then copy the key from the dashboard.",
        (("MASSIVE_API_KEY", "API key"),),
        checks.check_massive,
    ),
    Step(
        "MongoDB (optional)",
        "Only for a database of your own. Without it everything stays on this computer.",
        "docs/MONGO.md explains how to get an address.",
        (("MONGODB_URI", "Address"),),
        checks.check_mongo,
    ),
)


def hidden(prompt: str) -> str:
    """Read without echo, or not at all: ``getpass`` alone would fall back to showing it."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


@dataclass
class Setup:
    env: Path
    net: Net
    offline: bool = False
    ask: Ask = field(kw_only=True)
    ask_hidden: Ask = field(kw_only=True)
    say: Callable[[str], None] = print
    broken: dict[str, None] = field(default_factory=dict)

    # ------------------------------------------------------------ settings
    def settings(self, extra: dict[str, str]) -> Settings:
        """The settings as they would be with ``extra`` in ``.env``. A saved value that the
        engine cannot read counts as empty, so it can be replaced here."""
        values: dict[str, Any] = {**self.broken, **{k.lower(): v for k, v in extra.items()}}
        while True:
            try:
                return load_settings(_env_file=self.env, **values)
            except ValidationError as exc:
                bad = {str(e["loc"][0]).lower() for e in exc.errors(include_input=False)}
                old = bad & set(SECRET_FIELDS) - {k.lower() for k in extra} - set(self.broken)
                if not old:
                    raise
                self.broken.update(dict.fromkeys(old))
                values.update(dict.fromkeys(old))

    def save(self, given: dict[str, str]) -> bool:
        example = self.env.with_name(".env.example")
        template = example.read_text("utf-8") if example.is_file() else ""
        blank = {}
        if not self.env.is_file() and "SEC_USER_AGENT" in template:
            blank = {"SEC_USER_AGENT": ""}  # the example's made-up name and email
        try:
            write_env(self.env, {**blank, **given}, template=template)
        except (EnvFileError, OSError) as exc:
            why = str(exc) if isinstance(exc, EnvFileError) else str(exc.strerror)
            self.say(f"  Not saved: {why}.")
            return False
        for k in given:
            self.broken.pop(k.lower(), None)
        return True

    # ------------------------------------------------------------ questions
    def _sec_line(self, have: bool) -> dict[str, str]:
        keep = " (Enter keeps what is saved)" if have else " (Enter skips)"
        while True:
            name = " ".join(self.ask(f"  Your name{keep}: ").split())
            if not name:
                return {}
            email = self.ask("  Your email: ").strip()
            user, _, host = email.partition("@")
            line = f"NewsEngine {name} {email}"
            if user and "." in host and " " not in email and line.isascii() and line.isprintable():
                return {"SEC_USER_AGENT": line}
            self.say("  That does not look right. Use plain letters and a full email address.")

    def _keys(self, step: Step, saved: dict[str, str]) -> dict[str, str]:
        """New values for one step, or nothing."""
        names = [n for n, _ in step.keys]
        have = all(saved.get(n) and n.lower() not in self.broken for n in names)
        if names == ["SEC_USER_AGENT"]:
            return self._sec_line(have and "your-name" not in saved["SEC_USER_AGENT"])
        if have:
            self.say("  Already saved. Enter keeps it.")
        given: dict[str, str] = {}
        for n, label in step.keys:
            value = self.ask_hidden(f"  {label} (hidden, Enter {'keeps' if have else 'skips'}): ")
            if value.strip():
                given[n] = value.strip()
            elif not given:
                return {}  # nothing for the first part: leave the whole step alone
        missing = [n for n in names if n not in given and not saved.get(n)]
        if missing:
            self.say("  Both parts are needed. Nothing was changed.")
            return {}
        return given

    async def step(self, step: Step) -> None:
        self.say(f"\n{step.title}\n  {step.about}")
        if step.where:
            self.say(f"  {step.where}")
        while given := self._keys(step, read_env(self.env)):
            try:
                candidate = self.settings(given)
            except ValidationError as exc:
                bad = {str(e["loc"][0]).upper() for e in exc.errors(include_input=False)}
                if not bad & set(given):
                    raise
                self.say("  There is a space, line break or odd character inside. Paste it again.")
                continue
            if self.offline:
                self._saved(given, "Saved, not tested.")
                return
            found = (await checks.guarded(step.title, self.net, step.check(candidate, self.net)))[0]
            if found.refused:
                self.say(f"  {found.text}")
                answer = self.ask("  Try again (Enter), or type keep to save it anyway: ")
                if answer.strip().lower() != "keep":
                    continue
            self._saved(given, f"{'Saved.' if not found.refused else 'Saved anyway.'}")
            if not found.refused:
                self.say(f"  {found.text}")
            return

    def _saved(self, given: dict[str, str], text: str) -> None:
        if self.save(given):
            self.say(f"  {text}")


async def main(*, offline: bool = False, net: Net | None = None) -> int:
    from newsengine.cli import read_settings

    root = Path.cwd()
    if not (root / "config.toml").is_file():
        print("There is no config.toml here. Go to the NewsEngine folder first (`cd`).")
        return 1
    if not sys.stdin.isatty():
        print("Run this in a terminal: it asks for keys and does not show them.")
        return 1
    net = net or Net()
    doctor.quiet_logs()
    s = Setup(root / ".env", net, offline, ask=input, ask_hidden=hidden)
    print("NewsEngine setup. Keys are not shown while you paste them. They are saved only in")
    print(f"{s.env}. Ctrl-C stops; what is saved stays.")
    try:
        s.settings({})
        for step in STEPS:
            await s.step(step)
    except (EOFError, getpass.GetPassWarning) as exc:
        why = "" if isinstance(exc, EOFError) else " This terminal cannot hide what you type."
        print(f"\nStopped.{why} What was saved stays.")
        return 1
    except (ValueError, OSError):
        read_settings(None)  # a bad line that is not a key: says which, and stops
        raise
    if s.env.is_file():
        s.env.chmod(0o600)
    print("\nChecking everything.\n")
    code = await doctor.main(offline=offline, net=net)
    if code:
        print("Run `make setup` again to change a key. Enter keeps the others.")
        return code
    mac = service.Mac()
    if mac.system != "darwin":
        print("\nStart it with `make run`, then open http://127.0.0.1:8787/ui/")
        return 0
    print("\nNewsEngine can now start by itself, and again at every login.")
    print("This part has not been tried on a real Mac yet.")
    if input("Start it now? (Enter for yes, n for no): ").strip().lower() in ("", "y", "yes"):
        return await service.install(read_settings(None), mac, root)
    print("Later: `make service`. For now, `make run` runs it in this window.")
    return 0
