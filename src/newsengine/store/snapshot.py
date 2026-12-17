"""Atomic JSON snapshot of the last-known state (ARCH 14.3) [O-25, D-02].

``state/last_known.json`` holds what the API needs before the first poll (latest prices with
the pinned reference, gate state, watermarks, last digest time). It is written atomically:
the JSON goes to a temp file in the same folder, is flushed and fsynced, then ``os.replace``
swaps it in. A crash mid-write leaves the previous good file (and at worst a stray temp
file, which :meth:`Snapshot.load` ignores and removes). The snapshot never reads the clock
for anything but its ``saved_at`` stamp.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from newsengine.clock import Clock
from newsengine.logging import get_logger

log = get_logger(__name__)

SNAPSHOT_FILE = "last_known.json"
FORMAT_VERSION = 1


class Snapshot:
    def __init__(self, path: str | Path, clock: Clock) -> None:
        self.path = Path(path)
        self.clock = clock
        self.saves = 0

    def _tmp_prefix(self) -> str:
        return f".{self.path.name}."

    async def save(self, state: dict[str, Any]) -> None:
        """Write ``state`` atomically (temp file + fsync + ``os.replace``).

        The write is small (a few KB) and synchronous on purpose: no worker thread, so a
        FakeClock-driven test sees it complete before time moves on."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "format": FORMAT_VERSION,
            "saved_at": self.clock.now().isoformat(),
            "state": state,
        }
        text = json.dumps(doc, sort_keys=True, default=str)
        fd, tmp = tempfile.mkstemp(prefix=self._tmp_prefix(), dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        self.saves += 1

    def load(self) -> dict[str, Any] | None:
        """The last good state, or None (no file, unreadable or wrong format). Leftover temp
        files from a crash mid-write are removed and never read."""
        for stray in self.path.parent.glob(self._tmp_prefix() + "*"):
            with contextlib.suppress(OSError):
                stray.unlink()
        if not self.path.exists():
            return None
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("snapshot.unreadable", path=str(self.path), error=type(exc).__name__)
            return None
        if not isinstance(doc, dict) or doc.get("format") != FORMAT_VERSION:
            log.warning("snapshot.wrong_format", path=str(self.path))
            return None
        state = doc.get("state")
        if not isinstance(state, dict):
            return None
        state.setdefault("saved_at", doc.get("saved_at"))
        return state
