"""The terminal page: keys, news and markers, the digest, safety, and the layout."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from newsengine import wording
from newsengine.models import Cause, Direction
from tests.ui.conftest import Open, expect_state, pill_state
from tests.ui.fake import FakeEngine

LONG = (
    "Amazon Web Services outage disrupts major websites and payment providers across Europe. " * 4
)
HOSTILE = "<img src=x onerror=alert(1)><b>bold</b> \u202egnp.exe\u202c &amp; \x07bell"
FEATURES = "noopener,noreferrer"
SIZES = [(1512, 982), (1512, 820), (1280, 800), (390, 844)]


def fill(engine: FakeEngine) -> None:
    engine.story("AMZN", "Amazon Web Services outage disrupts major websites", 1)
    engine.story("AMZN", "Amazon signs a cloud agreement", 62, outlets=["reuters", "cnbc"])
    engine.story("AMZN", "Why Amazon could double", 90, outlets=["fool"], event_type="opinion")


def test_keys(engine: FakeEngine, open_page: Open) -> None:
    fill(engine)
    page = open_page(engine)
    for i, sym in enumerate(["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"], 1):
        page.keyboard.press(str(i))
        page.wait_for_selector(f"#hero >> text={sym}")
    on = "document.querySelector('#news-list li.on .key')?.textContent ?? null"
    page.wait_for_selector("#news-list li >> nth=2")
    page.keyboard.press("n")
    page.wait_for_selector("#news-list li.on")
    page.wait_for_timeout(50)
    assert page.evaluate(on) == "1"
    assert page.evaluate("document.activeElement.className") == "headline"
    page.keyboard.press("j")
    page.wait_for_timeout(50)
    assert page.evaluate(on) == "2"
    page.keyboard.press("ArrowDown")
    page.keyboard.press("j")
    page.wait_for_timeout(50)
    assert page.evaluate(on) == "3", "stops at the last story"
    page.keyboard.press("k")
    page.wait_for_timeout(50)
    assert page.evaluate(on) == "2"
    assert page.inner_text(".marker[aria-pressed=true]") == "2"

    for held in ("Meta", "Control", "Alt"):
        page.keyboard.press(f"{held}+1")
        page.keyboard.press(f"{held}+d")
    page.wait_for_timeout(100)
    assert "AMZN" in page.inner_text("#hero") and pill_state(page) == "rest"

    page.evaluate("void (window.open = (...a) => { window.opened = a })")
    page.keyboard.press("o")
    assert page.evaluate("opened") == ["https://news.test/st_AMZN_1", "_blank", FEATURES]

    page.keyboard.press("d")
    expect_state(page, "digest")
    page.wait_for_timeout(50)
    assert page.evaluate("document.activeElement.id") == "digest-title"
    page.keyboard.press("?")
    page.wait_for_selector("#help[open]")
    page.keyboard.press("Escape")
    page.wait_for_selector("#help:not([open])", state="attached")
    expect_state(page, "rest")
    page.wait_for_timeout(50)
    assert page.evaluate("document.activeElement.className") == "headline", "focus goes back"
    page.keyboard.press("Escape")
    page.wait_for_timeout(50)
    assert page.evaluate(on) is None


def test_letter_keys_can_be_turned_off(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine)
    page.keyboard.press("?")
    page.click("text=Single letter keys")
    page.keyboard.press("Escape")
    page.reload()
    page.wait_for_selector("#watchlist .stock")
    page.keyboard.press("d")
    page.keyboard.press("5")
    page.wait_for_timeout(100)
    assert pill_state(page) == "rest" and "NVDA" in page.inner_text("#hero")


def test_marker_and_row_follow_each_other(engine: FakeEngine, open_page: Open) -> None:
    fill(engine)
    page = open_page(engine, "/ui/?s=AMZN")
    page.click(".marker >> nth=0")  # left to right is old to new, so this is number 3
    page.wait_for_selector("#news-list li.on")
    assert page.inner_text("#news-list li.on .key") == "3"
    assert page.get_attribute("#news-list li.on .headline", "aria-current") == "true"
    page.click("#news-list li >> nth=1")
    page.wait_for_selector(".marker[aria-pressed=true] >> text=2")
    page.focus(".marker >> nth=2")
    page.keyboard.press("Enter")
    page.wait_for_selector("#news-list li.on >> text=Amazon Web Services outage")
    label = page.get_attribute(".marker >> nth=2", "aria-label")
    assert label == "News 1: Amazon Web Services outage disrupts major websites, 16:20"
    assert "story=st_AMZN_0" in page.url


def test_thirty_stories_merge_and_scroll(engine: FakeEngine, open_page: Open) -> None:
    for i in range(30):
        engine.story("AMZN", f"Story {i + 1} about Amazon", 2 + i * 9)
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#news-list li >> nth=29")
    boxes = page.evaluate(
        "[...document.querySelectorAll('.marker')].map(e => e.getBoundingClientRect().x)"
    )
    assert len(boxes) < 30 and all(b - a >= 20 for a, b in pairwise(boxes))
    many = page.locator(".marker.many").first
    seen = set()
    for _ in range(3):
        many.click()
        page.wait_for_timeout(60)
        seen.add(page.get_attribute("#news-list li.on", "data-id"))
        box = page.locator("#news-list li.on").bounding_box()
        assert box and box["y"] >= 48 and box["y"] + box["height"] <= 982
    assert len(seen) >= 2, "pressing again steps through the stories"
    # Before the first price of the day: counted at the edge.
    assert "earlier" in page.inner_text("#markers")
    page.keyboard.press("4")
    page.wait_for_selector("text=No news in the last 24 hours. >> nth=0")
    assert page.locator(".marker").count() == 0


def test_hostile_text_and_links(engine: FakeEngine, open_page: Open) -> None:
    bad = engine.story("AMZN", HOSTILE, 1, url="javascript:alert(1)")
    engine.item(engine.alert("AMZN", -3, 5, story=bad, tier="digest"))
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, story=bad))
    page = open_page(engine, "/ui/?s=AMZN")
    page.on("dialog", lambda d: pytest.fail("a headline ran as code"))
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, story=bad))
    expect_state(page, "alert")
    shown = "<img src=x onerror=alert(1)><b>bold</b> gnp.exe &amp; bell"
    assert shown in page.inner_text("#news-list") and shown in page.inner_text("#why")
    page.evaluate("void (window.open = () => { window.opened = true })")
    page.keyboard.press("n")
    page.keyboard.press("o")
    page.keyboard.press("d")
    page.wait_for_selector(".row .open")
    page.click(".row .open")
    page.wait_for_selector(".row .more")
    assert shown in page.inner_text(".digest")
    assert page.locator("#app img, #app .headline b, #app a").count() == 0
    assert page.evaluate("window.opened") is None


@pytest.mark.parametrize("size", SIZES, ids=lambda s: f"{s[0]}x{s[1]}")
def test_nothing_overflows(engine: FakeEngine, open_page: Open, size: tuple[int, int]) -> None:
    engine.story("AMZN", LONG, 1)
    word = engine.story("AMZN", "x" * 200, 30)
    for i in range(30):
        engine.story(
            "AMZN", LONG, 40 + i * 5, outlets=["reuters", "cnbc", "wsj", "businessinsider"]
        )
    page = open_page(engine, "/ui/?s=AMZN", size)
    wide = """() => [document.documentElement.scrollWidth - innerWidth,
      ...[...document.querySelectorAll('#app *, #help *')].filter(e => !e.closest('svg, .sr')
        && e.clientWidth && e.scrollWidth > e.clientWidth + 1
        && !['ellipsis'].includes(getComputedStyle(e).textOverflow)
        && getComputedStyle(e).display !== 'inline').map(e => e.id + '.' + e.className)]"""
    page.wait_for_selector("#news-list li >> nth=20")
    assert page.evaluate(wide) == [0]
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, story=word))
    expect_state(page, "alert")
    page.wait_for_timeout(350)
    assert page.evaluate(wide) == [0]
    page.keyboard.press("d")
    expect_state(page, "digest")
    page.click(".row .open")
    page.wait_for_timeout(350)
    assert page.evaluate(wide) == [0]
    box = page.locator(".shape").bounding_box()
    assert box and box["x"] >= 0 and box["height"] <= size[1]
    page.keyboard.press("Escape")
    page.keyboard.press("?")
    page.wait_for_selector("#help[open]")
    assert page.evaluate(wide) == [0]


def test_digest_shows_what_was_pushed_and_held_back(engine: FakeEngine, open_page: Open) -> None:
    group = engine.alert(
        "AAPL", -4.3, 60, kind="market_wide", tickers=["AAPL", "GOOGL", "MSFT"],
        members=["AAPL", "GOOGL", "MSFT"], window_start=engine.at(-65), cause="none",
        reason="Market-wide: 3 of your 5 fell together",
    )  # fmt: skip
    engine.item(engine.alert("GOOGL", -3.4, 62, tier="digest"))  # told by the group already
    engine.item(engine.alert("AMZN", -2.6, 100, tier="digest"))
    results = engine.story("MSFT", "Microsoft results beat Wall Street expectations", 9)
    engine.item(
        engine.alert(
            "MSFT", 5.5, 8, story=results, tier="digest_priority", kind="news_and_move",
            reference_type="session_close", move_prev_close_pct=5.0, session="post",
            cause="possible", reason="Possible cause (1 outlet): Microsoft results beat",
        ),
        event_type="earnings",
    )  # fmt: skip
    pair = engine.alert(
        "AAPL", 2.7, 120, tier="digest", story=engine.story("AAPL", "Apple buys", 121)
    )
    engine.item(
        pair,
        one_line="Apple profit beats estimates / Apple revenue misses estimates",
        urls=("https://news.test/a", "https://news.test/b"),
        moves_pct=(2.7, 2.6),
    )
    page = open_page(engine)
    assert "2 alerts" in page.inner_text("#pill")
    page.keyboard.press("d")
    expect_state(page, "digest")
    text = page.inner_text(".digest").replace("\n", " ")
    order = ["ALERTS", "Market-wide: 3 of your 5 fell together", "HELD BACK", "+5.5%",
             "since today's close", "Possible cause (1 outlet)", "QUIETER", "AMZN"]  # fmt: skip
    at = [text.index(part) for part in order]
    assert at == sorted(at), text
    rows = page.evaluate("[...document.querySelectorAll('.row')].map(r => r.dataset.id)")
    assert group.id in rows and "al_1" not in rows, "GOOGL is not told twice"
    page.click(f".row[data-id={pair.id}] .open")
    links = page.locator(f".row[data-id={pair.id}] a")
    links.nth(1).wait_for()
    assert links.all_inner_texts() == ["First story", "Second story"]
    assert "beats estimates / Apple revenue" in page.inner_text(f".row[data-id={pair.id}]")
    page.click("text=Mark all read")
    page.wait_for_selector("text=You have not missed anything.")
    page.keyboard.press("Escape")
    expect_state(page, "rest")
    page.keyboard.press("2")
    page.wait_for_selector("#plot >> text=alert 15:21")  # read, and still on the chart


def test_long_digest_marks_only_what_was_seen(engine: FakeEngine, open_page: Open) -> None:
    for i in range(25):
        story = engine.story("NVDA", LONG, 10 + i)
        engine.item(engine.alert("NVDA", 2.6, 10 + i, story=story, tier="digest"))
    page = open_page(engine)
    page.wait_for_selector("#pill >> text=25 in digest")
    page.keyboard.press("d")
    page.wait_for_selector(".row >> nth=4")
    assert page.locator(".row").count() == 5
    page.click("text=and 20 more")
    page.wait_for_selector(".row >> nth=24")
    page.wait_for_timeout(200)
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    left = int(page.inner_text("#pill").split()[0])
    assert 0 < left < 25


def test_story_later_than_the_move_and_a_changed_move(engine: FakeEngine, open_page: Open) -> None:
    engine.moves["AMZN"] = -1.0
    story = engine.story("AMZN", "Amazon Web Services outage", 1)
    engine.alert("AMZN", -4.5, 18, story=story)  # no grade: a row from before the grades
    page = open_page(engine, "/ui/?s=AMZN")
    why = page.inner_text("#why")
    assert "No clear cause yet. Latest headline: Amazon Web Services outage" in why
    assert "found 17 min after the move" in why and "was -4.5% at 16:03" in why
    assert "1 outlet, unconfirmed" in why


def test_opinion_on_a_quiet_stock_is_never_the_reason(engine: FakeEngine, open_page: Open) -> None:
    engine.story("AAPL", "Why Apple could double", 60, outlets=["fool"], event_type="opinion")
    page = open_page(engine, "/ui/?s=AAPL")
    page.wait_for_selector("#why >> text=Minor stories are in the news list.")
    assert "WHY" not in page.inner_text("#why") and "double" not in page.inner_text("#why")
    assert pill_state(page) == "rest"


def test_news_that_is_not_a_price_step_keeps_its_own_words(
    engine: FakeEngine, open_page: Open
) -> None:
    story = engine.story("MSFT", "Microsoft results beat expectations", 9, event_type="earnings")
    row = engine.alert("MSFT", 0.3, 8, story=story, tier="digest_priority", kind="news_and_move")
    engine.item(row)
    engine.item_changes = {"critical": True}  # added to the digest by the alert decisions
    page = open_page(engine, "/ui/?s=MSFT")
    page.wait_for_selector("#why >> text=NEWS")
    assert "cause" not in page.inner_text("#why")
    page.keyboard.press("d")
    page.wait_for_selector(".row >> text=critical")
    assert "cause" not in page.inner_text(".row")


def test_only_minor_stories_is_not_no_news(engine: FakeEngine, open_page: Open) -> None:
    engine.story("AAPL", "Why Apple could double", 60, outlets=["fool"], event_type="opinion")
    page = open_page(engine)
    page.route(
        "**/tickers/AAPL",
        lambda r: r.fulfill(
            json={
                **engine.detail("AAPL").model_dump(mode="json"),
                "why": None,
                "why_source": None,
            }
        ),
    )
    page.keyboard.press("2")
    page.wait_for_selector("#why >> text=Minor stories are in the news list.", timeout=5000)


def test_an_opinion_piece_leaves_no_trace_beside_a_move(
    engine: FakeEngine, open_page: Open
) -> None:
    story = engine.story("AMZN", "Why Amazon could double", 25, outlets=["fool"])
    a = engine.alert("AMZN", -4.5, 0.1, story=story, cause="none", sources=[], url=None,
                     reason="No clear cause yet.")  # fmt: skip
    page = open_page(engine, "/ui/?s=AMZN")
    engine.push("alert", a)
    expect_state(page, "alert")
    page.wait_for_selector("#news-list >> text=Motley Fool")
    for part in ("#pill", "#why"):
        text = page.inner_text(part)
        assert "No clear cause yet." in text and "Fool" not in text and "outlet" not in text


def test_latest_headline_is_the_newest_and_never_a_listicle(
    engine: FakeEngine, open_page: Open
) -> None:
    engine.story("AAPL", "Apple small update", 10, event_type="product", score=10.0)
    engine.story("AAPL", "Apple big story", 300, event_type="big_deal", score=80.0)
    page = open_page(engine, "/ui/?s=AAPL")
    page.wait_for_selector("#why >> text=LATEST HEADLINE")
    assert "Apple small update" in page.inner_text("#why") and "16:11" in page.inner_text("#why")
    engine.stories["AAPL"].insert(
        0, engine.story("AAPL", "Why Apple could double", 1, event_type="opinion", id="op")
    )
    engine.stories["AAPL"].pop()
    page.keyboard.press("2")
    page.wait_for_selector("#why >> text=LATEST COMPANY NEWS")
    assert "Apple small update" in page.inner_text("#why")


def test_yesterday_is_never_called_today(engine: FakeEngine, open_page: Open) -> None:
    engine.alert("AMZN", -4.5, 0)
    engine.item(
        engine.alert("MSFT", 5.5, -300, tier="digest_priority", kind="news_and_move",
                     story=engine.story("MSFT", "Microsoft results", -290),
                     reference_type="session_close", move_prev_close_pct=5.0)
    )  # fmt: skip
    old = {"as_of": engine.at(-1), "session": "pre", "stale": True, "freshness": "stale"}
    engine.ticker_changes = {s: old for s in engine.moves}
    then = engine.now
    line = {s: engine.prices(s) for s in engine.moves}
    engine.now += timedelta(hours=16)  # 08:21 the next morning
    engine.prices = line.__getitem__  # type: ignore[method-assign]
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot >> text=Prices from")
    day = f"{then:%a} {then.day} {then:%b}"
    assert f"Prices from {day}" in str(page.text_content("#plot"))
    hero, why = page.inner_text("#hero"), page.inner_text("#why")
    assert f"on {day}" in hero and "that day" in why
    assert f"{then:%a} 16:20" in page.inner_text("#pill"), "prices old carries its day"
    page.keyboard.press("d")
    page.wait_for_selector(".row >> text=since that day's close")
    assert "that day" in page.inner_text(".row >> nth=0")
    assert "today" not in page.inner_text(".digest") + hero + why


def test_news_of_a_long_sleep_is_shown_until_read(engine: FakeEngine, open_page: Open) -> None:
    """Lid shut Thu 18:20, chip ban Fri 10:00, lid open Sat 12:00. The week before, so
    that the page always takes it for one and the same replay."""
    engine.health_changes = {"started_at": "2026-12-17T08:00:00Z"}
    ban = "U.S. blocks Nvidia chip sales"
    engine.now = datetime(2026, 12, 17, 18, 15, tzinfo=UTC)
    first = engine.alert(
        "AAPL", 2.6, 60, tier="digest", cause="none", reason="Apple recalls power bank"
    )
    engine.item(first)
    page = open_page(engine)
    page.keyboard.press("d")
    page.wait_for_selector(".row >> text=Apple recalls")
    page.click("text=Mark all read")
    page.keyboard.press("Escape")

    def reopen(at: datetime) -> str:
        engine.now = at
        page.reload()
        page.wait_for_selector("#watchlist .stock")
        page.wait_for_timeout(500)
        page.keyboard.press("d")
        page.wait_for_selector(".digest")
        page.wait_for_timeout(300)
        return page.inner_text(".digest")

    engine.now = datetime(2026, 12, 18, 10, tzinfo=UTC)
    held = engine.alert(
        "NVDA", -4.4, 0, tier="digest_priority", deferred=True, cause="none", reason=ban
    )
    saturday = datetime(2026, 12, 19, 12, 1, tzinfo=UTC)
    engine.alerts[held.id] = held.model_copy(update={"delivered": {"digest": saturday}})
    engine.item(held)
    text = reopen(saturday)
    assert ban in text and "Apple recalls" not in text
    page.keyboard.press("Escape")  # what was on screen is read now
    page.wait_for_timeout(300)
    assert ban in reopen(saturday + timedelta(minutes=5))  # still listed the same day
    page.keyboard.press("Escape")
    assert ban not in reopen(datetime(2026, 12, 21, 9, 1, tzinfo=UTC))


def test_first_visit_lists_a_day_not_the_history(engine: FakeEngine, open_page: Open) -> None:
    engine.now = datetime(2026, 12, 19, 12, 1, tzinfo=UTC)
    for name, ago, brought in (("old", 50, 49), ("late", 50, 0.1), ("new", 2, None)):
        a = engine.alert(
            "NVDA", -3, ago * 60, id=name, tier="digest", cause="none", reason=f"The {name} one"
        )
        done = {} if brought is None else {"digest": engine.at(-brought * 60)}
        engine.alerts[a.id] = a.model_copy(update={"delivered": done})
        engine.item(a)
    page = open_page(engine)
    page.keyboard.press("d")
    page.wait_for_selector(".row >> text=The new one")
    text = page.inner_text(".digest")
    assert "The late one" in text and "The old one" not in text


def test_alert_names_on_the_chart_do_not_touch(engine: FakeEngine, open_page: Open) -> None:
    engine.alert("AMZN", -4.5, 100)
    engine.alert("AMZN", -7.5, 95, ladder_level=7)
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot .alert-name >> nth=1", state="attached")
    boxes = page.evaluate(
        "[...document.querySelectorAll('.alert-name')].map(e => e.getBoundingClientRect().toJSON())"
    )
    a, b = boxes
    assert a["right"] <= b["left"] or b["right"] <= a["left"] or abs(a["y"] - b["y"]) >= 14


def test_a_hole_in_the_prices_is_a_hole_in_both_charts(engine: FakeEngine, open_page: Open) -> None:
    line = engine.prices("AMZN")
    line.points = line.points[:60] + line.points[120:]
    engine.prices = lambda sym: line  # type: ignore[method-assign]
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#watchlist .spark path")
    d = str(page.get_attribute("#watchlist .spark path", "d"))
    assert d.count("M") == 2, "two pieces, not one flat line across"


def test_a_group_move_is_never_shown_as_one_stocks_own(engine: FakeEngine, open_page: Open) -> None:
    engine.moves.update({"AAPL": -4.3, "GOOGL": -3.4, "MSFT": -0.5})
    group: dict[str, Any] = {
        "kind": "market_wide", "tickers": ["AAPL", "GOOGL", "MSFT"], "cause": "none",
        "members": ["AAPL", "GOOGL", "MSFT"], "window_start": engine.at(-20),
        "reason": "Market-wide: 3 of your 5 fell together",
    }  # fmt: skip
    engine.alert("AAPL", -4.3, 1.5, **group)
    page = open_page(engine, "/ui/?s=GOOGL")
    page.wait_for_selector("#why .facts >> text=GOOGL")
    why = " ".join(page.inner_text("#why").split())
    then = [p for p in engine.prices("GOOGL").points if p.t <= engine.at(-1.5)][-1]
    own = wording.pct((then.p / 300.0 - 1) * 100)
    assert f"GOOGL down {own} at 16:19" in why, why
    assert "-4.3%" not in why and "was" not in why
    page.keyboard.press("3")  # MSFT has recovered since: still no "was -4.3%"
    page.wait_for_selector("#why .facts >> text=MSFT")
    assert "-4.3%" not in page.inner_text("#why")
    page.keyboard.press("d")
    page.wait_for_selector(".row .head")
    assert "up to -4.3% today" in " ".join(page.inner_text(".row .head").split())

    # Without a price from that time there is nothing to say about this stock.
    line = engine.prices("GOOGL")
    line.points = line.points[-1:]
    engine.prices = lambda sym: line  # type: ignore[method-assign]
    again = open_page(engine, "/ui/?s=GOOGL")
    again.wait_for_selector("#why >> text=Market-wide")
    assert "%" not in again.inner_text("#why")


@pytest.mark.parametrize("outlets", [["bloomberg"], ["fool", "zacks"]])
def test_outlets_are_counted_once(engine: FakeEngine, open_page: Open, outlets: list[str]) -> None:
    story = engine.story("AMZN", "Amazon Web Services outage", 20, outlets=outlets)
    said = wording.cause_text(Cause.POSSIBLE, story.headline, outlets=len(outlets))
    a = engine.alert("AMZN", -4.5, 15, story=story, cause="possible", reason=said, tier="digest")
    engine.item(a)
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#why .outlet")
    page.keyboard.press("d")
    page.wait_for_selector(".row")
    for part in ("#why", ".row"):
        assert page.inner_text(part).count("outlet") == 1, part


def test_no_live_price_shows_no_percentage(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine)
    story = engine.story("NVDA", "Nvidia chief executive resigns", 1, event_type="exec_exit")
    a = engine.alert(
        "NVDA", -1.2, 0.1, story=story, kind="critical_news", price_stale=True, cause="likely",
        reason="Likely cause: Nvidia chief executive resigns",
    )  # fmt: skip
    engine.push("alert", a)
    expect_state(page, "alert")
    text = page.inner_text("#pill")
    assert "no live price" in text and "last 177.84" in text and "%" not in text
    expect_state(page, "missed", 9000)
    assert "%" not in page.inner_text("#pill")


def test_chart_by_keyboard_and_as_a_table(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot svg")
    page.focus("#slider")
    page.keyboard.press("Home")
    assert page.get_attribute("#slider", "aria-valuetext") == "13:01, 230.00"
    page.keyboard.press("PageDown")
    page.keyboard.press("ArrowLeft")
    assert str(page.get_attribute("#slider", "aria-valuetext")).startswith("13:30")
    page.hover("#chart", position={"x": 400, "y": 200})
    assert page.is_visible("#cross-text")
    page.keyboard.press("?")
    page.click("text=Show the chart as a table")
    page.keyboard.press("Escape")
    page.wait_for_selector("#plot td >> text=219.65")
    assert page.locator("#plot tbody tr").count() == 7


def test_tab_reaches_everything_and_focus_shows(engine: FakeEngine, open_page: Open) -> None:
    fill(engine)
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector(".marker >> nth=2")
    seen, ring = (
        set(),
        """() => { const e = document.activeElement;
      if (e === document.body) return null;
      const l = e.closest('li:has(.headline:focus-visible)') ?? e; const s = getComputedStyle(l);
      return [e.className || e.id,
        s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0]; }""",
    )
    for _ in range(40):
        page.keyboard.press("Tab")
        found = page.evaluate(ring)
        if found:
            seen.add(found[0])
            assert found[1], f"no focus ring on {found[0]}"
    assert {"btn", "face", "stock", "slider", "marker", "headline", "outlet"} <= seen


def test_moves_read_like_the_engine(engine: FakeEngine, open_page: Open) -> None:
    """The page shows the same numbers and words as ``wording.py``."""
    page = open_page(engine)
    values = [None, 0.0, 0.04, -0.04, 0.05, 0.15, 0.25, -0.25, 0.75, 1.25, -2.35, 4.45, -4.5, 12.75]
    cases = [(d, n, e) for d in values for n in values for e in (True, False)]
    got: list[Any] = page.evaluate(
        """async cases => { const t = await import('/ui/text.js');
          return cases.map(([d, n, e]) => { const m = t.moveParts(d, n, e);
            return [m.value === null ? 'n/a'
              : [t.pct(m.value), m.unit, m.rest].filter(Boolean).join(' '),
              t.arrow(m.value)] }) }""",
        cases,
    )
    for (d, n, e), (text, arrow) in zip(cases, got, strict=True):
        assert text == wording.move_text(d, n, early_move=e), (d, n, e)
        side = wording.shown_direction(d, n, early_move=e)
        assert arrow == {Direction.UP: "up", Direction.DOWN: "down", None: "flat"}[side], (d, n, e)


@pytest.mark.parametrize("graded", [True, False])
def test_the_engines_reason_is_printed_as_it_is(
    engine: FakeEngine, open_page: Open, graded: bool
) -> None:
    headline = "Amazon Web Services outage"
    reasons = [
        wording.cause_text(Cause.LIKELY, headline),
        wording.cause_text(Cause.POSSIBLE, headline, outlets=2),
        wording.cause_text(Cause.NONE, headline),
        wording.no_cause_text(timedelta(hours=2)),
        "No clear news yet.",
        f"Market-wide: {wording.market_wide_text(3, 5, Direction.DOWN)}",
        "Market-wide move: AAPL, GOOGL, MSFT down together.",
    ]
    page = open_page(engine)
    got = page.evaluate(
        """async ([reasons, cause]) => { const t = await import('/ui/text.js');
          return reasons.map(reason => t.why({ reason, cause, kind: 'price_only', story_id: 'st',
            reason_status: 'unsummarised', tickers: ['AMZN'] }).text) }""",
        [reasons, "none" if graded else None],
    )
    assert got == reasons


def test_a_redraw_keeps_focus_scroll_and_place(engine: FakeEngine, open_page: Open) -> None:
    for i in range(30):
        engine.story("AMZN", f"Story {i} about Amazon", 5 + i)
    page = open_page(engine, "/ui/?s=AMZN")
    page.focus("#news-list li:nth-child(20) .headline")
    before = page.evaluate(
        "[document.querySelector('#news-list').scrollTop, document.activeElement.dataset.id]"
    )
    fresh = engine.story("AMZN", "Brand new story", 0)
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, story=fresh))
    page.wait_for_selector("#news-list li:first-child >> text=Brand new story")
    assert page.evaluate("document.activeElement.dataset.id") == before[1] and before[0] > 0
    assert engine.now - timedelta(minutes=1) < fresh.first_seen
