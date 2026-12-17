"""structlog setup with secret masking (ARCH 2, principle P8). Setup only, no log shipping.

``configure_logging()`` is called once by the entry point. ``mask_secrets`` is a structlog
processor that replaces values of secret-looking keys, and any known secret value found inside
other strings, with ``***``.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable, MutableMapping
from typing import Any

import structlog

MASK = "***"
_SECRET_KEY = re.compile(r"(api[_-]?key|secret|token|password|authorization|mongodb_uri)", re.I)


class SecretMasker:
    """structlog processor: hides secret-named keys and known secret values."""

    def __init__(self, known_secrets: Iterable[str] = ()) -> None:
        self._known = sorted({s for s in known_secrets if s and len(s) >= 4}, key=len, reverse=True)

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._known:
                value = value.replace(secret, MASK)
            return value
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


def configure_logging(
    level: str = "INFO", *, json: bool = True, known_secrets: Iterable[str] = ()
) -> None:
    """Configure structlog once. JSON lines for the service, console rendering for humans."""
    renderer: Any = (
        structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            SecretMasker(known_secrets),
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None, **bound: Any) -> Any:
    return structlog.get_logger(name, **bound)
