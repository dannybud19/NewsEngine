"""``newsengine doctor``: one line per check, and a verdict [O-90].

Exit code 1 when something marked FAIL stops alerts from being reliable. A key that is only
useful, not required, is a warning even when it is refused: the engine runs without it.
"""

from __future__ import annotations

import asyncio
import os
import sys
import textwrap
from collections.abc import Sequence
from pathlib import Path

from newsengine.config import Settings
from newsengine.golive import checks
from newsengine.golive.checks import Check, Net


def local_checks(settings: Settings, root: Path, net: Net) -> list[Check]:
    return [
        checks.check_folder(root, home=Path.home(), mac=sys.platform == "darwin"),
        *checks.check_env_file(root, os.environ),
        checks.check_extras(),
        checks.check_disk(root / settings.app.state_dir),
        checks.check_port(settings),
        checks.check_hours(settings, net.clock.now()),
    ]


async def run(settings: Settings, root: Path, net: Net, *, offline: bool = False) -> list[Check]:
    found = local_checks(settings, root, net)
    if offline:
        return found
    jobs = [checks.guarded(name, net, check(settings, net)) for name, check in checks.NET_CHECKS]
    for group in await asyncio.gather(*jobs):
        found += group
    return found


def ready(found: Sequence[Check]) -> bool:
    return not any(c.level == "FAIL" for c in found)


def verdict(found: Sequence[Check], *, offline: bool) -> str:
    fails = list(dict.fromkeys(c.name for c in found if c.level == "FAIL"))
    warns = list(dict.fromkeys(c.name for c in found if c.level == "warn"))
    if fails:
        return f"Not ready. Fix first: {', '.join(fails)}."
    if offline:
        return "This computer is ready. Keys and feeds were not tested (--offline)."
    if warns:
        return f"Ready. Worth a look: {', '.join(warns)}."
    return "Ready."


def show(found: Sequence[Check], *, offline: bool) -> None:
    for c in found:
        head = f"  {c.level:<5} {c.name:<14} "
        print(
            textwrap.fill(
                f"{c.text} {c.then}".strip(),
                width=96,
                initial_indent=head,
                subsequent_indent=" " * len(head),
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
    print()
    print(verdict(found, offline=offline))


def quiet_logs(settings: Settings | None = None) -> None:
    """The adapters log to the terminal by default. Here only the checks speak."""
    from newsengine.cli import known_secrets
    from newsengine.logging import configure_logging, route_stdlib_logging

    secrets = known_secrets(settings) if settings is not None else []
    configure_logging("CRITICAL", json=False, known_secrets=secrets)
    route_stdlib_logging("CRITICAL", json=False)


async def main(config: Path | None = None, *, offline: bool = False, net: Net | None = None) -> int:
    from newsengine.cli import read_settings

    try:
        settings = read_settings(config)
    except SystemExit as exc:  # names the bad setting, never its value
        print(f"  FAIL  Settings       {exc}\n")
        print("Not ready. Fix the settings first. `make setup` can replace a key.")
        return 1
    quiet_logs(settings)
    found = await run(settings, Path.cwd(), net or Net(), offline=offline)
    show(found, offline=offline)
    return 0 if ready(found) else 1
