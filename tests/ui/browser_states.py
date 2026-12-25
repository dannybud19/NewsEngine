"""When something is wrong the page says so and keeps the last data on screen."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.api.schemas import PriceHistory
from newsengine.models import Session
from tests.ui.conftest import Open, expect_state, pill_state
from tests.ui.fake import FakeEngine


def test_engine_killed_and_started_again(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN", errors_expected=True)
    page.wait_for_selector("#plot svg")
    engine.stop()
    expect_state(page, "offline", 10_000)
    assert "Engine not running since 16:21. Retrying." in page.inner_text("#notice")
    assert "219.65" in page.inner_text("#hero") and page.is_visible("#plot svg")
    engine.moves["AMZN"] = -2.0
    engine.start()
    page.wait_for_selector("#hero >> text=225.40", timeout=10_000)
    expect_state(page, "rest")
    assert page.is_hidden("#notice") and page.text_content("#say") == "Reconnected."


def test_a_restart_at_an_earlier_hour_draws_the_new_day(
    engine: FakeEngine, open_page: Open
) -> None:
    page = open_page(engine, "/ui/?s=AMZN", errors_expected=True)
    page.wait_for_selector("#plot svg")
    engine.stop()
    expect_state(page, "offline", 10_000)
    engine.now -= timedelta(hours=1)
    engine.start()
    page.wait_for_selector("body[data-conn=live]", timeout=10_000)
    page.wait_for_timeout(400)
    page.focus("#slider")
    page.keyboard.press("End")
    assert str(page.get_attribute("#slider", "aria-valuetext")).startswith("15:20")


def test_connected_but_frozen(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, errors_expected=True)
    engine.frozen = True
    # The check runs every 30 s: move the page's timers instead of waiting.
    page.evaluate("""async () => { const m = await import('/ui/store.js'); m.clock.rate = 100 }""")
    expect_state(page, "offline", 40_000)
    engine.frozen = False
    expect_state(page, "rest", 10_000)


@pytest.mark.parametrize(
    ("changes", "health", "state", "says"),
    [
        ({"stale": True}, {}, "stale", "All prices are old."),
        ({"ref_provisional": True}, {}, "rest", "previous close not confirmed yet"),
        (
            {},
            {"price_alerts": {"on_hold": True, "why": "Price alerts on hold: the engine's words."}},
            "rest",
            "Price alerts on hold: the engine's words.",
        ),
        ({}, {"held_moves": {"NVDA": -4}}, "rest", "News alerts still work."),
        ({}, {"network": {"offline": True, "offline_since": "2026-12-16T14:39:00Z"}}, "nonet",
         "No internet since"),
    ],
    ids=["all-stale", "ref-provisional", "engine-says-hold", "held-moves", "no-internet"],
)  # fmt: skip
def test_conditions(
    engine: FakeEngine,
    open_page: Open,
    changes: dict[str, object],
    health: dict[str, object],
    state: str,
    says: str,
) -> None:
    engine.ticker_changes = {s: changes for s in engine.moves}
    engine.health_changes = health
    page = open_page(engine, "/ui/?s=NVDA")
    expect_state(page, state)
    page.wait_for_selector(f"#notice >> text={says}")
    if state == "rest":
        assert "on hold" in page.inner_text("#pill")
    # Unread alerts stay visible whatever else is wrong.
    engine.push("alert", engine.alert("AMZN", -4.5, 30))
    page.wait_for_selector("#pill .dot.unread")


def test_never_priced_and_one_old_price(engine: FakeEngine, open_page: Open) -> None:
    none = {"price": None, "as_of": None, "stale": True, "freshness": "none", "move_day_pct": None}
    engine.ticker_changes = {
        "NVDA": {**none, "ref_price": None},
        "AAPL": {"stale": True, "freshness": "stale", "as_of": engine.at(-102)},
    }
    page = open_page(engine, "/ui/?s=NVDA")
    page.wait_for_selector("#plot >> text=No price yet")
    assert "--" in page.inner_text("#hero") and "no price yet" in page.inner_text("#hero")
    assert "old, 14:39" in page.inner_text("#watchlist")
    assert pill_state(page) == "rest"


def test_market_closed_is_not_old(engine: FakeEngine, open_page: Open) -> None:
    engine.ticker_changes = {
        s: {"session": "closed", "session_label": "closed", "as_of": engine.at(-300)}
        for s in engine.moves
    }
    page = open_page(engine)
    assert "Market closed" in page.inner_text("#top")
    assert "Market closed · last price 11:21 UK" in page.inner_text("#hero")
    assert "old" not in page.inner_text("#watchlist") and page.is_hidden("#notice")


@pytest.mark.parametrize("claude", [False, True])
def test_reasons_with_and_without_claude(engine: FakeEngine, open_page: Open, claude: bool) -> None:
    engine.health_changes = {"summariser": {"enabled": claude}}
    story = engine.story("AMZN", "Amazon Web Services outage", 1)
    if claude:
        engine.alert("AMZN", -4.5, 20, story=story, reason_status="summarised", cause="possible",
                     reason="Possible cause (1 outlet): An outage hit its cloud unit.")  # fmt: skip
    else:
        engine.alert("AMZN", -4.5, 20, story=story, reason_status="pending")
    page = open_page(engine, "/ui/?s=AMZN")
    why = page.inner_text("#why")
    if claude:
        assert (
            "Possible cause" in why
            and "written by Claude" in why
            and "An outage hit its cloud unit." in why
        )
    else:
        assert "Checking" in why and "Looking for the cause." in why
    page.keyboard.press("?")
    page.wait_for_selector("#help[open]")
    assert ("Add a Claude key" in page.inner_text("#help")) is not claude
    assert "429 too many requests" in page.inner_text("#help")


def test_page_opened_before_the_engine_answers(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, errors_expected=True)
    page.route("**/health", lambda r: r.abort())
    page.route("**/tickers", lambda r: r.abort())
    page.route("**/stream*", lambda r: r.abort())
    page.goto(engine.url + "/ui/")
    page.wait_for_selector("text=Starting. Waiting for the engine.", timeout=5000)
    assert "--" in page.inner_text("#hero")


def test_the_small_lines_have_no_hole_when_the_digest_opens_again(
    engine: FakeEngine, open_page: Open
) -> None:
    """The pill reads whole lines only when it opens. The few prices the stream brought in
    between must not stand in for the hours it did not read."""
    engine.quiet_day()
    whole = engine.prices("AMZN").points
    seen = 120
    engine.prices = lambda sym: PriceHistory(symbol=sym, points=whole[:seen])  # type: ignore[method-assign]
    page = open_page(engine, "/ui/pill.html")
    count = "import('/ui/store.js').then(s => s.state.prices.AMZN.length)"
    page.click("#pill button")
    page.wait_for_selector(".calm .spark .line >> nth=4", state="attached")
    assert page.evaluate(count) == 120
    page.keyboard.press("Escape")
    seen = len(whole)
    last = whole[-1]
    tick = engine.ticker("AMZN").model_copy(update={"as_of": last.t, "price": last.p})
    engine.push("ticker", tick)
    page.wait_for_timeout(300)
    page.click("#pill button")
    page.wait_for_timeout(500)
    assert page.evaluate(count) == len(whole)


def test_the_first_price_of_a_day_starts_a_new_line(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot .line")
    tick = engine.ticker("AMZN").model_copy(
        update={"as_of": engine.at(17 * 60), "session": Session.PRE}
    )
    engine.push("ticker", tick)
    page.wait_for_timeout(300)
    count = "import('/ui/store.js').then(s => s.state.prices.AMZN.length)"
    assert page.evaluate(count) == 1, "never two days in one line"


def test_an_alert_after_the_last_price_keeps_its_time(engine: FakeEngine, open_page: Open) -> None:
    """The chart of a closed market ends at the last price, so its time cannot stand there."""
    closed = {"session": "closed", "as_of": engine.at(-60)}
    engine.ticker_changes = {s: closed for s in engine.moves}
    line = {s: engine.prices(s) for s in engine.moves}
    for one in line.values():
        one.points = one.points[:140]
    engine.prices = line.__getitem__  # type: ignore[method-assign]
    story = engine.story("AMZN", "Amazon to buy a chip maker", 6)
    engine.alert("AMZN", -4.5, 5, story=story, kind="critical_news")
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#why .grade")
    assert page.locator("#plot .alert-line").count() == 0
    assert "alert 16:16" in " ".join(page.inner_text("#why .grade").split())


def test_a_stopped_engine_has_no_move_of_now(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    engine.moves["AMZN"] = -1.0
    page = open_page(engine, "/ui/pill.html", errors_expected=True)
    assert "-1.0%" in page.inner_text("#pill")
    engine.stop()
    page.wait_for_selector("#pill .bang", timeout=20000)
    bar = " ".join(page.inner_text("#pill").split())
    assert "-4.5% 16:04" in bar and "-1.0%" not in bar


def test_a_page_left_open_for_days(engine: FakeEngine, open_page: Open) -> None:
    """The engine stopped on Friday, the page is still there on Monday."""
    page = open_page(engine, "/ui/", errors_expected=True)
    assert "until 21:00" in page.inner_text("#market")
    engine.stop()
    page.wait_for_selector("body[data-conn=offline]", timeout=20000)
    page.evaluate(
        """async () => { const now = Date.now, real = performance.now.bind(performance);
        Date.now = () => now() + 3 * 864e5; performance.now = () => real() + 3 * 864e5;
        (await import('/ui/store.js')).changed(); }"""
    )
    page.wait_for_timeout(200)
    head = page.inner_text("#market")
    assert "Replay" not in head and "until" not in head


def test_the_chart_of_an_earlier_day_ends_with_it(engine: FakeEngine, open_page: Open) -> None:
    """09:20 in London, before the first trade: the axis does not run on into the night, and the
    close it is measured from is not called the last one."""
    line = {s: engine.prices(s) for s in engine.moves}
    old = {"session": "pre", "stale": True, "freshness": "dead", "as_of": engine.at(-1)}
    engine.ticker_changes = {s: old for s in engine.moves}
    engine.now += timedelta(hours=17)
    engine.prices = line.__getitem__  # type: ignore[method-assign]
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot .day", state="attached")
    gap = page.evaluate(
        """() => document.querySelector('#plot .floor').getBoundingClientRect().right -
        document.querySelector('#plot .last-dot').getBoundingClientRect().right"""
    )
    assert gap < 10
    text = str(page.text_content("#plot"))
    assert "last close" not in text and "prev. close" in text
