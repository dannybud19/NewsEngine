"""One engine per state folder [O-90].

``claim_state_dir`` holds ``<state>/engine.lock`` with ``flock`` for the life of the process.
The system drops the lock when the process ends, however it ends, so a crash never leaves a
stale one behind. It is taken in ``cli.serve``, not in ``Engine.build``: one process may open
a folder twice, as the restart tests do.
"""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path

from newsengine.logging import get_logger

log = get_logger(__name__)

LOCK_FILE = "engine.lock"
_BUSY = (errno.EACCES, errno.EAGAIN)


class StartError(RuntimeError):
    """The engine cannot start. The message is one line for the person at the keyboard."""


class BusyError(StartError):
    """The folder or the port is taken: trying again later can work."""


def claim_state_dir(state_dir: Path) -> int:
    """Create the folder and lock it. Returns the open lock file: keep it until exit."""
    path = state_dir / LOCK_FILE
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise StartError(f"cannot write to the state folder {state_dir}: {exc.strerror}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _BUSY:
            pid = os.read(fd, 32).decode("ascii", "replace").strip()
            os.close(fd)
            who = f" (process {pid})" if pid else ""
            raise BusyError(
                f"NewsEngine is already running{who} on the state folder {state_dir}. "
                "Stop it first, or use another folder with --state-dir."
            ) from exc
        # a disk without file locks (some network shares): run as before, but say so
        log.warning("state.lock_unavailable", path=str(path), error=exc.strerror)
        return fd
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError as exc:  # a full disk: the lock itself holds
        log.warning("state.lock_pid_failed", error=exc.strerror)
    return fd
