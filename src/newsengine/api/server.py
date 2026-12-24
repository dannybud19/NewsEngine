"""What ``newsengine serve`` needs around uvicorn: the port taken before the engine starts,
and a stop that does not wait for open pages [O-05, O-07].

``bind_sockets`` takes the port up front: another program on it is reported before any
provider is called or any database is opened.

``EngineServer`` ends the live streams itself on Ctrl-C and SIGTERM (an open ``/stream`` would
otherwise keep uvicorn waiting for ever), and returns normally, so the process ends with exit
code 0 and no traceback.
"""

from __future__ import annotations

import contextlib
import errno
import socket
from collections.abc import Callable, Iterator

import uvicorn

from newsengine.lock import BusyError, StartError
from newsengine.logging import get_logger

log = get_logger(__name__)

GRACEFUL_SHUTDOWN_S = 2  # for a slow request; streams are ended at once


# ---------------------------------------------------------------- port
def bind_sockets(host: str, port: int) -> list[socket.socket]:
    """Take ``port`` on every address ``host`` stands for (``localhost`` is two)."""
    if not 1 <= port <= 65535:
        raise StartError(f"port {port} is not valid: use a number from 1 to 65535")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    except OSError as exc:
        raise StartError(f"cannot listen on {host!r}: {exc.strerror}") from exc
    socks: list[socket.socket] = []
    skipped: OSError | None = None
    for family, kind, proto, _, addr in dict.fromkeys(infos):
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind(addr)
        except OSError as exc:
            if sock is not None:
                sock.close()
            if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                skipped = exc  # localhost names ::1 on a machine without IPv6
                continue
            for s in socks:
                s.close()
            if exc.errno == errno.EADDRINUSE:
                raise BusyError(
                    f"port {port} on {host} is already in use, by another NewsEngine or "
                    "another program. Stop it, or use another port with --port."
                ) from exc
            raise StartError(f"port {port} on {host} cannot be used: {exc.strerror}") from exc
        socks.append(sock)
    if not socks:
        raise StartError(f"cannot listen on {host!r}: {skipped.strerror if skipped else 'unknown'}")
    return socks


# ---------------------------------------------------------------- server
class EngineServer(uvicorn.Server):
    """uvicorn on sockets that are already bound, with a stop that always finishes."""

    def __init__(
        self,
        config: uvicorn.Config,
        sockets: list[socket.socket],
        end_streams: Callable[[], None],
    ) -> None:
        super().__init__(config)
        self._bound = sockets
        self._end_streams = end_streams

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(self._bound)
        host = f"[{self.config.host}]" if ":" in self.config.host else self.config.host
        log.info("api.listening", url=f"http://{host}:{self.config.port}/ui/")

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._end_streams()  # uvicorn closes the port before it next yields: nobody rejoins
        await super().shutdown(self._bound)

    @property
    def failed(self) -> bool:
        """The engine did not start (or did not stop) cleanly. uvicorn only logs that."""
        lifespan = getattr(self, "lifespan", None)
        return lifespan is not None and bool(lifespan.should_exit)

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """uvicorn raises the signal again once it has stopped, which ends a clean stop in a
        KeyboardInterrupt traceback or a kill. The stop is already done: do not repeat it."""
        with super().capture_signals():
            try:
                yield
            finally:
                self._captured_signals.clear()
