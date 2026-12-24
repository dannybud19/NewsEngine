"""structlog setup with secret masking (ARCH 2, principle P8). Setup only, no log shipping.

``configure_logging()`` is called once by the entry point. ``mask_secrets`` is a structlog
processor that replaces values of secret-looking keys, and any known secret value found inside
other strings, with ``***``. ``mask_text`` does the same for error text that is stored or
served instead of logged.

``RotatingFile`` is the log of the background service: launchd appends to one file for ever,
so the engine writes its own and keeps the last few.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from collections.abc import Iterable, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

import structlog

MASK = "***"
_SECRET_KEY = re.compile(r"(api[_-]?key|secret|token|password|authorization|mongodb_uri)", re.I)

# ``...?token=abc`` in an HTTP error, whatever the key is
_URL_SECRET = re.compile(r"([?&](?:token|key|api_?key|secret|password)=)[^&\s'\"]+", re.I)


class SecretMasker:
    """structlog processor: hides secret-named keys and known secret values."""

    def __init__(self, known_secrets: Iterable[str] = ()) -> None:
        known = {s for s in known_secrets if s and len(s) >= 4}
        known |= {quote(s, safe="") for s in known}  # as it appears inside a URL
        self._known = sorted(known, key=len, reverse=True)

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._known:
                value = value.replace(secret, MASK)
            return _URL_SECRET.sub(rf"\1{MASK}", value)
        if isinstance(value, dict):
            return {
                k: MASK if _SECRET_KEY.search(str(k)) else self._scrub(v) for k, v in value.items()
            }
        if isinstance(value, list | tuple):
            return type(value)(self._scrub(v) for v in value)
        return value

    def __call__(
        self, logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        for key in list(event_dict):
            if _SECRET_KEY.search(key):
                event_dict[key] = MASK
            else:
                event_dict[key] = self._scrub(event_dict[key])
        return event_dict


_masker = SecretMasker()


def mask_text(text: str) -> str:
    """``text`` without the secrets given to ``configure_logging``. Mask before cutting text
    short: half a key is no longer recognised."""
    masked: str = _masker._scrub(text)
    return masked


class RotatingFile:
    """A text stream that keeps ``path`` and ``keep - 1`` older files of ``max_bytes`` each,
    readable by the owner only. A disk that cannot take a line drops it: a log must never
    stop the engine."""

    def __init__(self, path: Path, *, max_bytes: int = 5_000_000, keep: int = 3) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.keep = keep
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._size = 0

    def _open(self) -> int:
        if self._fd is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self._size = os.fstat(self._fd).st_size
        return self._fd

    def _rotate(self) -> None:
        self.close()
        for n in range(self.keep - 1, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{n}")
            newer = self.path if n == 1 else self.path.with_name(f"{self.path.name}.{n - 1}")
            if newer.exists():
                os.replace(newer, older)

    def write(self, text: str) -> int:
        data = text.encode("utf-8", "replace")
        with self._lock:
            try:
                fd = self._open()
                if self._size and self._size + len(data) > self.max_bytes:
                    self._rotate()
                    fd = self._open()
                self._size += os.write(fd, data)
            except OSError:
                self.close()
        return len(text)

    def flush(self) -> None:
        """Every write goes straight to the file."""

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def _processors(json: bool, *, dated: bool = False) -> tuple[list[Any], Any]:
    """(shared processors, renderer). Tracebacks become text first, so they are masked too.
    ``dated``: plain lines carry the day, for a file that is read later."""
    if json:
        stamp = structlog.processors.TimeStamper(fmt="iso", utc=True)
        renderer: Any = structlog.processors.JSONRenderer()
    else:
        fmt = "%Y-%m-%d %H:%M:%S" if dated else "%H:%M:%S"
        stamp = structlog.processors.TimeStamper(fmt=fmt, utc=False)
        renderer = structlog.dev.ConsoleRenderer(
            colors=False, exception_formatter=structlog.dev.plain_traceback
        )
    level = structlog.processors.add_log_level
    return [level, stamp, structlog.processors.format_exc_info, _masker], renderer


class _StderrHandler(logging.StreamHandler[Any]):
    """Writes to ``sink``, or to the current ``sys.stderr`` like structlog's print logger."""

    def __init__(self, sink: Any = None) -> None:
        logging.Handler.__init__(self)
        self._sink = sink

    @property
    def stream(self) -> Any:
        return self._sink or sys.stderr

    @stream.setter
    def stream(self, value: Any) -> None:  # pragma: no cover (required by the base class)
        pass


def route_stdlib_logging(level: str, *, json: bool, sink: Any = None) -> None:
    """Send uvicorn's lines, and other libraries' warnings, through the same format and the
    same masking. Call after ``configure_logging``. Libraries stay at WARNING: httpx logs
    every URL at INFO."""
    shared, renderer = _processors(json, dated=sink is not None)
    handler = _StderrHandler(sink)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.WARNING)
    logging.getLogger("uvicorn").setLevel(level.upper())


def configure_logging(
    level: str = "INFO",
    *,
    json: bool = True,
    known_secrets: Iterable[str] = (),
    sink: Any = None,
) -> None:
    """Configure structlog once. JSON lines for the service, console rendering for humans.
    ``sink`` (a ``RotatingFile``) replaces stderr."""
    global _masker
    _masker = SecretMasker(known_secrets)
    shared, renderer = _processors(json, dated=sink is not None)
    structlog.configure(
        processors=[structlog.contextvars.merge_contextvars, *shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sink or sys.stderr),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None, **bound: Any) -> Any:
    return structlog.get_logger(name, **bound)
