"""One Chromium for the run, a page per test, and rules every page must keep: no script error,
no refused style or script, and not one request to anywhere but its own server."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright", reason="no Playwright: run `make ui-install` first")

from playwright.sync_api import Browser, ConsoleMessage, Error, Page, sync_playwright

from tests.ui.fake import FakeEngine

Open = Callable[..., Page]
LAPTOP = (1512, 982)


def _chromium() -> str | None:
    """``NEWSENGINE_CHROMIUM``, or a browser in the usual shared folder, or Playwright's own."""
    if named := os.environ.get("NEWSENGINE_CHROMIUM"):
        return named
    shared = sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))
    return str(shared[-1]) if shared else None


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        try:
            found = p.chromium.launch(executable_path=_chromium())
        except Error as exc:
            pytest.skip(f"no Chromium for the page tests: {str(exc).splitlines()[0]}")
        yield found
        found.close()


@pytest.fixture
def engine() -> Iterator[FakeEngine]:
    fake = FakeEngine()
    yield fake
    fake.stop()


@pytest.fixture
def open_page(browser: Browser) -> Iterator[Open]:
    problems: list[str] = []
    contexts = []

    def run(
        engine: Any,
        path: str = "/ui/",
        size: tuple[int, int] = LAPTOP,
        *,
        errors_expected: bool = False,
        **options: Any,
    ) -> Page:
        width, height = size
        options.setdefault("color_scheme", "dark")
        context = browser.new_context(viewport={"width": width, "height": height}, **options)
        contexts.append(context)
        page = context.new_page()

        def console(m: ConsoleMessage) -> None:
            # A stopped engine makes the browser itself log failed requests.
            if m.type == "error" and not (errors_expected and "Failed to load" in m.text):
                problems.append(m.text)

        page.on("console", console)
        page.on("pageerror", lambda e: problems.append(f"script error: {e}"))
        context.on(
            "request",
            lambda r: (
                None
                if r.url.startswith((f"{engine.url}/", "data:", "blob:"))
                else problems.append(f"outside request: {r.url}")
            ),
        )
        page.goto(engine.url + path)
        page.wait_for_selector(".pill .face")
        # An event sent before the stream is open is lost, and one sent while the first answers
        # are on their way can arrive with them.
        until = time.monotonic() + 3
        while not getattr(engine, "streams", True) and time.monotonic() < until:
            page.wait_for_timeout(20)
        page.wait_for_timeout(250)
        if not path.startswith("/ui/pill"):
            page.wait_for_selector("#watchlist .stock")
        return page

    yield run
    for c in contexts:
        c.close()
    assert not problems, problems


def open_alerts(page: Page) -> None:
    """``D``: the tab beside the news on a wide page."""
    page.keyboard.press("d")
    page.wait_for_selector("#alerts-list:not([hidden]) li")
    page.wait_for_timeout(50)


def pill_state(page: Page) -> str:
    return str(page.get_attribute("#pill", "data-state"))


def expect_state(page: Page, state: str, timeout: float = 5000) -> None:
    page.wait_for_selector(f"#pill[data-state={state}]", state="attached", timeout=timeout)
