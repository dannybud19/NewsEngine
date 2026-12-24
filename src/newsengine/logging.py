"""structlog setup with secret masking (ARCH 2, principle P8). Setup only, no log shipping.

``configure_logging()`` is called once by the entry point. ``mask_secrets`` is a structlog
processor that replaces values of secret-looking keys, and any known secret value found inside
other strings, with ``***``. ``mask_text`` does the same for error text that is stored or
served instead of logged.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable, MutableMapping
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


def _processors(json: bool) -> tuple[list[Any], Any]:
    """(shared processors, renderer). Tracebacks become text first, so they are masked too."""
    if json:
        stamp = structlog.processors.TimeStamper(fmt="iso", utc=True)
        renderer: Any = structlog.processors.JSONRenderer()
    else:
        stamp = structlog.processors.TimeStamper(fmt="%H:%M:%S", utc=False)
        renderer = structlog.dev.ConsoleRenderer(
            colors=False, exception_formatter=structlog.dev.plain_traceback
        )
    level = structlog.processors.add_log_level
    return [level, stamp, structlog.processors.format_exc_info, _masker], renderer


class _StderrHandler(logging.StreamHandler[Any]):
    """Writes to the current ``sys.stderr``, like structlog's print logger."""

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, value: Any) -> None:  # pragma: no cover (required by the base class)
        pass


def route_stdlib_logging(level: str, *, json: bool) -> None:
    """Send uvicorn's lines, and other libraries' warnings, through the same format and the
    same masking. Call after ``configure_logging``. Libraries stay at WARNING: httpx logs
    every URL at INFO."""
    shared, renderer = _processors(json)
    handler = _StderrHandler()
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
    level: str = "INFO", *, json: bool = True, known_secrets: Iterable[str] = ()
) -> None:
    """Configure structlog once. JSON lines for the service, console rendering for humans."""
    global _masker
    _masker = SecretMasker(known_secrets)
    shared, renderer = _processors(json)
    structlog.configure(
        processors=[structlog.contextvars.merge_contextvars, *shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None, **bound: Any) -> Any:
    return structlog.get_logger(name, **bound)
