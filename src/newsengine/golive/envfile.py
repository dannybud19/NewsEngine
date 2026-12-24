"""Change ``.env`` without ever leaving half a file, or one that others can read [O-90].

The new text goes to a file beside it with mode 600, is read back the way the engine reads it,
and only then takes the place of the old one. Comments, other lines and their order stay.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values
from dotenv.parser import parse_stream

_PLAIN = re.compile(r"[A-Za-z0-9_\-./:@+=,%?&]+")


class EnvFileError(Exception):
    """One line for the person at the keyboard. Never holds a value."""


def read_env(path: Path) -> dict[str, str]:
    """The filled-in values, as the engine sees them."""
    if not path.is_file():
        return {}
    return {k: v for k, v in dotenv_values(path, encoding="utf-8").items() if v}


def _quote(value: str) -> str:
    if not value or _PLAIN.fullmatch(value):
        return value
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def updated_text(text: str, changes: Mapping[str, str]) -> str:
    left = dict(changes)
    out: list[str] = []
    for b in parse_stream(io.StringIO(text)):
        line = b.original.string
        if b.key in changes:
            if b.key not in left:
                continue  # a second line for the same key would win over the new one
            gap = line[: len(line) - len(line.lstrip())]  # blank lines belong to the next key
            line = f"{gap}{b.key}={_quote(left.pop(b.key))}\n"
        out.append(line)
    body = "".join(out)
    if left and body and not body.endswith("\n"):
        body += "\n"
    return body + "".join(f"{k}={_quote(v)}\n" for k, v in left.items())


def write_env(path: Path, changes: Mapping[str, str], *, template: str = "") -> None:
    """Apply ``changes`` to ``path``. A new file starts from ``template``."""
    path = path.resolve()  # a link stays a link
    text = path.read_text("utf-8") if path.is_file() else template
    before = dotenv_values(stream=io.StringIO(text))
    new = updated_text(text, changes)
    after = dotenv_values(stream=io.StringIO(new))
    if after != {**before, **changes}:
        raise EnvFileError("this value cannot be stored in .env as it is")
    # ``.env.*`` is in .gitignore, so a file left by a power cut cannot be committed either
    fd, name = tempfile.mkstemp(prefix=".env.", dir=path.parent)  # mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
