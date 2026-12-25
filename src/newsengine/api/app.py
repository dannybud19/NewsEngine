"""FastAPI application factory (ARCH 13, 16) [D-15, O-05, O-07, O-29].

``create_app(settings, engine=None, clock=None, store=None)``:

- with no engine, the lifespan builds one (``Engine.build`` with the in-memory store, the
  snapshot and the SQLite event log under ``app.state_dir``) and starts and stops it;
- with an injected engine the lifespan leaves it alone unless ``manage_engine=True`` (the
  CLI builds the engine itself, then hands it over).

The server binds ``api.host`` (127.0.0.1 on the laptop, O-05); only Docker sets 0.0.0.0 inside
the container, published on 127.0.0.1 by compose (O-29, P8b). No auth on localhost (D-09).

A page on the internet can point its own host name at 127.0.0.1 and read an API that has no
auth, so only the three loopback names are answered; the port does not matter. ``/ui`` serves
the files in ``api/ui`` under a policy that lets the page load and call nothing but this
server (O-89).
"""

from __future__ import annotations

import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from anyio import BrokenResourceError
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from newsengine import __version__
from newsengine.api.routes import router
from newsengine.api.stream import router as stream_router
from newsengine.api.views import Views
from newsengine.clock import Clock, SystemClock
from newsengine.config import Settings
from newsengine.engine.pipeline import Engine
from newsengine.store.base import Store
from newsengine.store.memory import InMemoryStore

UI_DIR = Path(__file__).parent / "ui"
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]")  # any port; never add test names here
UI_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


mimetypes.add_type("font/woff2", ".woff2")  # not in the table of every Python and system


class StreamDisconnectMiddleware:
    """FastAPI's SSE producer can outlive its AnyIO receiver during disconnect."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/stream":
            await self.app(scope, receive, send)
            return
        disconnected = False

        async def observe_disconnect() -> Message:
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        try:
            await self.app(scope, observe_disconnect, send)
        except* BrokenResourceError:
            if not disconnected:
                raise


class ResponseHeadersMiddleware:
    """Browser safety headers. Data is never cached; UI files are checked on each load, so an
    update shows after a reload."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ui = scope["path"] == "/ui" or scope["path"].startswith("/ui/")

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers.setdefault("Cache-Control", "no-cache" if ui else "no-store")
                if ui:
                    headers["Content-Security-Policy"] = UI_POLICY
                    headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        await self.app(scope, receive, with_headers)


def create_app(
    settings: Settings,
    *,
    engine: Engine | None = None,
    clock: Clock | None = None,
    store: Store | None = None,
    manage_engine: bool | None = None,
    test_mode: bool = False,
) -> FastAPI:
    manage = engine is None if manage_engine is None else manage_engine

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        eng = app.state.engine
        if eng is None:
            eng = Engine.build(
                settings,
                clock or SystemClock(),
                store or InMemoryStore(),
                state_dir=settings.app.state_dir,
            )
            app.state.engine = eng
            app.state.views = Views(eng)
        if manage:
            await eng.start()
        try:
            yield
        finally:
            if manage:
                await eng.stop()

    app = FastAPI(
        title="NewsEngine",
        version=__version__,
        lifespan=lifespan,
        # No /docs or /redoc: they load a script from a public site. Nothing reads the schema.
        openapi_url=None,
    )
    app.add_middleware(StreamDisconnectMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(ALLOWED_HOSTS), www_redirect=False)
    app.add_middleware(ResponseHeadersMiddleware)
    app.state.test_mode = test_mode
    app.state.engine = engine
    app.state.views = Views(engine) if engine is not None else None
    app.state.settings = settings
    app.include_router(router)
    app.include_router(stream_router)  # GET /stream (P8b)

    @app.get("/", include_in_schema=False)
    async def home() -> RedirectResponse:
        return RedirectResponse("/ui/")

    app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")
    return app
