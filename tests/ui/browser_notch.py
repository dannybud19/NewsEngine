"""The page inside the notch window: ``mac/notch/bridge.js`` with a stand-in for the native side.

This proves the page's half of the contract. WebKit, the window and the mouse are not here."""

from __future__ import annotations

from typing import Any

import pytest
from playwright.sync_api import Page

from tests.conftest import REPO_ROOT
from tests.ui.conftest import Open, expect_state, pill_state
from tests.ui.fake import FakeEngine

BRIDGE = (REPO_ROOT / "mac" / "notch" / "bridge.js").read_text()
WINDOW = (560, 982)  # Geometry.swift: 560 wide, as high as the screen
NATIVE = """window.told = [];
window.webkit = { messageHandlers: { ne: { postMessage: (m) => told.push(m) } } };"""
SHAPE = """(() => { const r = document.querySelector(".shape").getBoundingClientRect();
return [r.x, r.y, r.width, r.height]; })()"""


@pytest.fixture
def notch(engine: FakeEngine, open_page: Open, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Opens the page as the window does: the bridge runs before the page's own scripts."""
    goto = Page.goto

    def with_bridge(page: Page, url: str, **options: Any) -> Any:
        page.add_init_script(NATIVE + BRIDGE)
        return goto(page, url, **options)

    monkeypatch.setattr(Page, "goto", with_bridge)

    def run(query: str = "") -> Page:
        page = open_page(engine, f"/ui/pill.html{query}", WINDOW)
        if not query:
            page.evaluate("neNotch.size(200, 37)")
        settle(page)
        return page

    return run


def settle(page: Page) -> None:
    page.wait_for_timeout(500)  # the growth takes 300 ms


def rect(page: Page) -> list[float]:
    """The last rectangle the window was told. It must be what is on screen."""
    told: list[float] = page.evaluate("told.filter((m) => m.rect).at(-1).rect")
    assert told == pytest.approx(page.evaluate(SHAPE), abs=0.6)
    x, y, width, height = told
    assert x >= 24 and x + width <= WINDOW[0] - 24, "room for the shadow"
    assert x + width / 2 == pytest.approx(WINDOW[0] / 2, abs=0.6), "centred on the camera"
    assert y + height <= WINDOW[1]
    return told


def test_the_window_always_knows_the_visible_shape(engine: FakeEngine, notch: Any) -> None:
    page = notch()
    closed = rect(page)
    assert closed[1] == 0 and closed[3] == pytest.approx(37, abs=0.6) and closed[2] > 200
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    settle(page)
    assert rect(page)[3] > 80
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgba(0, 0, 0, 0)"

    page.evaluate("neNotch.outside()")  # a click elsewhere never hides an alert early
    page.wait_for_timeout(100)
    assert pill_state(page) == "alert"


def test_the_window_says_where_the_pointer_is(engine: FakeEngine, notch: Any) -> None:
    """WebKit ignores mouse moves in a window without the keyboard, so `:hover` stays as the last
    click left it. Here the real pointer stays on the pill to imitate that."""
    page = notch()
    page.mouse.move(WINDOW[0] / 2, 10)
    page.evaluate("neNotch.hover(false)")
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    page.evaluate("neNotch.hover(true)")
    page.wait_for_timeout(8000)
    assert pill_state(page) == "alert", "held while the pointer is on it"
    page.evaluate("neNotch.hover(false)")
    expect_state(page, "missed", 8000)

    engine.push("alert", engine.alert("NVDA", -5, 0.1))
    expect_state(page, "alert")
    expect_state(page, "missed", 9000)  # a stuck `:hover` does not hold the next one


def test_the_terminal_opens_in_the_browser_not_here(engine: FakeEngine, notch: Any) -> None:
    page = notch()
    story = engine.story("AMZN", "Amazon Web Services outage", 1)
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, story=story))
    expect_state(page, "alert")
    page.click("#pill button")
    opened = page.evaluate("told.filter((m) => m.open).map((m) => m.open)")
    assert len(opened) == 1 and opened[0].startswith("/ui/?s=AMZN&story=")
    assert len(page.context.pages) == 1


def test_a_click_elsewhere_closes_the_digest(engine: FakeEngine, notch: Any) -> None:
    page = notch()
    page.click("#pill button")
    expect_state(page, "digest")
    settle(page)
    assert rect(page)[3] <= 0.7 * WINDOW[1] + 1
    page.evaluate("neNotch.outside()")
    expect_state(page, "rest")
    settle(page)
    assert rect(page)[3] < 40
    page.evaluate("neNotch.outside()")  # nothing open: nothing happens
    page.wait_for_timeout(100)
    assert pill_state(page) == "rest"


def test_floating_pill(notch: Any) -> None:
    page = notch("?notch=0")
    _, y, _, height = rect(page)
    assert y > 0 and height < 40
    assert page.locator("#pill.float").count() == 1
