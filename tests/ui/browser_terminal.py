"""The terminal page: keys, news and markers, the digest, safety, and the layout."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from newsengine import wording
from newsengine.models import Cause, Direction
from tests.ui.conftest import Open, expect_state, open_alerts, pill_state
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

    open_alerts(page)
    assert page.evaluate("document.activeElement.id") == "tab-alerts"
    assert pill_state(page) == "rest", "the list is a tab here and covers nothing"
    page.keyboard.press("?")
    page.wait_for_selector("#help[open]")
    page.keyboard.press("Escape")
    page.wait_for_selector("#help:not([open])", state="attached")
    page.wait_for_selector("#news-list:not([hidden])")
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
    page.keyboard.press("1")
    page.wait_for_timeout(100)
    assert page.is_hidden("#alerts-list") and "AMZN" in page.inner_text("#hero")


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
        engine.story("AMZN", f"Story {i + 1} about Amazon", 2 + i * 2 if i < 20 else 100 + i * 9)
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
    assert "before the open" in page.inner_text("#markers")
    assert "+" not in page.inner_text("#markers"), "a number of stories never looks like a move"
    page.keyboard.press("4")
    page.wait_for_selector("text=No news in the last 24 hours. >> nth=0")
    assert page.locator(".marker").count() == 0


def test_hostile_text_and_links(engine: FakeEngine, open_page: Open) -> None:
    bad = engine.story("AMZN", HOSTILE, 1, url="javascript:alert(1)")
    engine.item(engine.alert("AMZN", -3, 5, story=bad, tier="digest"))
    page = open_page(engine, "/ui/?s=NVDA")
    page.on("dialog", lambda d: pytest.fail("a headline ran as code"))
    reason = f"Possible cause (1 outlet): {bad.headline}"
    pushed = engine.alert("AMZN", -4.5, 0.1, story=bad, cause="possible", reason=reason)
    engine.push("alert", pushed)
    expect_state(page, "alert")
    shown = "<img src=x onerror=alert(1)><b>bold</b> gnp.exe &amp; bell"
    assert shown in page.inner_text("#pill")
    page.keyboard.press("5")
    page.wait_for_selector("#news-list .headline")
    page.wait_for_timeout(100)
    assert shown in page.inner_text("#news-list") and shown in page.inner_text("#why")
    page.evaluate("void (window.open = () => { window.opened = true })")
    page.keyboard.press("n")
    page.keyboard.press("o")
    open_alerts(page)
    page.click(".row .open")
    page.wait_for_selector(".row .more")
    assert shown in page.inner_text("#alerts-list")
    assert page.locator("#app img, #app .headline b, #app a").count() == 0
    assert page.evaluate("window.opened") is None


@pytest.mark.parametrize("size", SIZES, ids=lambda s: f"{s[0]}x{s[1]}")
def test_nothing_overflows(engine: FakeEngine, open_page: Open, size: tuple[int, int]) -> None:
    engine.story("AMZN", LONG, 1)
    engine.story("AMZN", "x" * 200, 30)
    word = engine.story("NVDA", "x" * 200, 1)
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
    engine.push("alert", engine.alert("NVDA", -4.5, 0.1, story=word))
    expect_state(page, "alert")
    page.wait_for_timeout(350)
    assert page.evaluate(wide) == [0]
    page.keyboard.press("d")
    page.wait_for_selector(".row .open")
    page.wait_for_timeout(350)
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
    page = open_page(engine, "/ui/?s=NVDA")
    lead = " ".join(page.inner_text("#pill").split())
    assert "AAPL +2" in lead and "up to -4.3% 15:21 +1 more" in lead, "pushed before held back"
    open_alerts(page)
    text = " ".join(page.inner_text("#alerts-list").split())
    order = ["Market-wide", "3 of your 5 fell together", "+5.5%", "Possible cause",
             "Microsoft results beat", "since today's close", "kept for the digest",
             "AMZN"]  # fmt: skip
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
    page.wait_for_selector("#alerts-list >> text=No alerts")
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
    open_alerts(page)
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
    assert "No clear cause yet" in why
    assert "Latest headline Amazon Web Services outage" in " ".join(why.split())
    assert "found 17 min after the move" in why and "was -4.5% at the alert" in why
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
    page.wait_for_selector("#why >> text=News")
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
    page = open_page(engine, "/ui/?s=NVDA")
    engine.push("alert", a)
    expect_state(page, "alert")
    first = page.inner_text("#pill")
    page.keyboard.press("5")
    page.wait_for_selector("#news-list >> text=Motley Fool")
    for text in (first, page.inner_text("#why")):
        assert "No clear cause yet" in text and "Fool" not in text and "outlet" not in text


def test_the_line_under_a_stock_is_the_newest_company_news(
    engine: FakeEngine, open_page: Open
) -> None:
    engine.story("AAPL", "Apple small update", 10, event_type="product", score=10.0)
    engine.story("AAPL", "Apple big story", 300, event_type="big_deal", score=80.0)
    engine.story("AAPL", "Why Apple could double", 1, event_type="opinion")
    page = open_page(engine, "/ui/?s=NVDA")
    note = page.locator(".stock[data-sym=AAPL] .note")
    page.wait_for_selector(".note >> text=Apple small update")
    assert note.inner_text().split() == ["16:11", "Apple", "small", "update"]
    page.keyboard.press("2")
    page.wait_for_selector("#news-list >> text=Apple small update")
    assert "Apple small update" not in page.inner_text("#main"), "said once, in the list"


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
    page.wait_for_selector("#plot .day", state="attached")
    day = f"{then:%a} {then.day} {then:%b}"
    assert page.text_content("#plot .day") == day
    hero, why = page.inner_text("#hero"), page.inner_text("#why")
    assert f"on {day}" in hero and f"alert {then:%a} 16:21" in " ".join(why.split())
    assert f"{then:%a} 16:20" in page.inner_text("#pill"), "prices old carries its day"
    page.keyboard.press("d")
    page.wait_for_selector(".row >> text=since that day's close")
    assert f"{then:%a} 16:21" in " ".join(page.inner_text(".row >> nth=0").split())
    assert "today" not in page.inner_text("#alerts-list") + hero + why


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
        open_alerts(page)
        page.wait_for_timeout(300)
        return page.inner_text("#alerts-list")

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
    text = page.inner_text("#alerts-list")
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
    line.points = line.points[:120] + line.points[160:]
    engine.prices = lambda sym: line  # type: ignore[method-assign]
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#watchlist .spark .line", state="attached")
    for one in ("#watchlist .spark .line", "#plot .line"):
        d = str(page.get_attribute(one, "d"))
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
    assert "up to -4.3%" in " ".join(page.inner_text(".row .head").split())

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
    page = open_page(engine, "/ui/pill.html")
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
    assert str(page.get_attribute("#slider", "aria-valuetext")).startswith("14:30"), "the open"
    page.keyboard.press("p")
    page.wait_for_selector("#plot >> text=Pre-market")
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
    assert {"tab", "face", "stock", "slider", "marker", "headline", "outlet"} <= seen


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


# ------------------------------------------------------------------ the page of docs/DESIGN.md
OUTAGE = "Amazon Web Services outage disrupts major websites and payment providers"


def test_every_headline_has_its_grade(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    page = open_page(engine, "/ui/?s=AMZN")
    why = page.inner_text("#why")
    assert why.index("Possible cause") < why.index(OUTAGE) and "(1 outlet):" not in why
    app = page.inner_text("#app")
    assert app.count(OUTAGE) <= 2, "the reason and the list, and nowhere else"
    assert "cause, above" in page.inner_text("#news-list li >> nth=0")
    open_alerts(page)
    for row in page.locator("#alerts-list .row").all_inner_texts():
        assert "cause" in row.split("Amazon Web")[0]
    for grade in page.locator("#watchlist .note:has(.told)").all_inner_texts():
        assert "cause" in grade

    notch = open_page(engine, "/ui/pill.html")
    engine.push(
        "alert",
        engine.alert("AMZN", -4.6, 0.1, id="again", story=engine.stories["AMZN"][0],
                     cause="possible", reason=f"Possible cause (1 outlet): {OUTAGE}"),
    )  # fmt: skip
    expect_state(notch, "alert")
    notch.wait_for_timeout(400)
    say = notch.locator("#pill .say")
    assert len(OUTAGE) >= 70 and say.inner_text() == OUTAGE
    assert say.evaluate("e => e.scrollHeight <= e.clientHeight"), "nothing is cut"


@pytest.mark.parametrize(("size", "chart", "rows"), [((1512, 982), 1150, 9), ((1280, 800), 980, 7)])
def test_the_room_goes_to_the_chart(
    engine: FakeEngine, open_page: Open, size: tuple[int, int], chart: int, rows: int
) -> None:
    engine.busy_day()
    page = open_page(engine, "/ui/", size)
    page.wait_for_selector("#news-list li >> nth=17")
    box = page.locator("#chart").bounding_box()
    assert box and box["width"] >= chart
    whole = """() => { const l = document.querySelector('#news-list').getBoundingClientRect();
      return [...document.querySelectorAll('#news-list li')].filter(e =>
        e.getBoundingClientRect().bottom <= l.bottom + 0.5).length }"""
    assert page.evaluate(whole) == rows
    last = page.locator(".stock >> nth=4").bounding_box()
    assert last and 0 <= size[1] - last["y"] - last["height"] <= 24


def test_the_chart_is_the_trading_day(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot svg")
    assert page.locator("#plot .band").count() == 0
    page.keyboard.press("p")
    page.wait_for_selector("#plot .band", state="attached")
    page.reload()
    page.wait_for_selector("#plot .band", state="attached")
    page.keyboard.press("p")
    page.wait_for_function("() => !document.querySelector('#plot .band')")
    texts = page.evaluate("[...document.querySelectorAll('#plot text')].map(e => e.textContent)")
    assert texts and not [x for x in texts if x.startswith("+")]
    floor, top = page.evaluate(
        """() => [document.querySelector('#plot .floor').getBoundingClientRect().bottom,
        Math.min(...[...document.querySelectorAll('.marker')].map(e =>
          e.getBoundingClientRect().top))]"""
    )
    assert top >= floor, "the numbers have their own lane"


def test_the_crosshair_goes_away(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot svg")
    page.click("#chart", position={"x": 400, "y": 150})
    assert page.is_visible("#cross-text")
    page.mouse.move(100, 500)
    page.wait_for_timeout(50)
    assert page.is_hidden("#cross-text"), "a click leaves nothing behind"
    page.hover("#chart", position={"x": 300, "y": 150})
    page.wait_for_timeout(3300)
    assert page.is_hidden("#cross-text"), "nor does a mouse at rest"
    page.focus("#slider")
    page.keyboard.press("ArrowLeft")
    page.wait_for_timeout(3300)
    assert page.is_visible("#cross-text"), "the keyboard keeps it"


def test_a_quiet_day_is_full_and_calm(engine: FakeEngine, open_page: Open) -> None:
    engine.quiet_day()
    page = open_page(engine)
    page.wait_for_selector("#news-list >> text=Other stocks")
    assert "NVDA" in page.inner_text("#hero"), "no alert: the biggest mover"
    right = page.inner_text("#main") + page.inner_text("#news")
    assert "No alerts today." in right and "All five are under 1%" in right
    page.click("#news-list >> text=Apple said to test")
    page.wait_for_selector("#hero >> text=AAPL")
    assert "Apple said to test" in page.inner_text("#news-list li.on")
    page.keyboard.press("3")
    page.wait_for_selector("#hero >> text=MSFT")
    page.wait_for_timeout(100)
    right = page.inner_text("#main") + page.inner_text("#news")
    assert right.count("No news") == 1

    notch = open_page(engine, "/ui/pill.html")
    notch.click("#pill button")
    notch.wait_for_selector(".calm .spark .line >> nth=4", state="attached")
    rows = [" ".join(r.split()) for r in notch.locator(".calm").all_inner_texts()]
    assert len(rows) == 5 and rows[0].startswith("NVDA") and rows[0].endswith("+0.6% 1 story")
    assert rows[1].endswith("2 stories") and rows[2].endswith("no news")
    text = notch.inner_text(".digest")
    assert "No alerts" in text and "Market closes 21:00" in text


def test_opens_on_the_unread_alert(engine: FakeEngine, open_page: Open) -> None:
    engine.alert("MSFT", 1.4, 30)
    page = open_page(engine)
    page.wait_for_selector("#hero >> text=MSFT")  # and not AMZN, which moved more


def test_an_alert_on_the_stock_in_front_of_him(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN")
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, id="seen"))
    page.wait_for_selector("#plot .alert-line", state="attached")
    page.wait_for_timeout(300)
    assert pill_state(page) == "rest", "it changed in place"

    page.evaluate("document.hasFocus = () => false")
    engine.push("alert", engine.alert("AMZN", -7.5, 0.1, id="away", ladder_level=7))
    expect_state(page, "alert")
    page.wait_for_timeout(400)
    box = page.locator(".shape").bounding_box()
    assert box and box["y"] + box["height"] <= 48, "one line in the header, over nothing"
    page.keyboard.press("Escape")
    expect_state(page, "missed")
    page.evaluate("document.hasFocus = () => true")
    page.mouse.move(300, 300)
    page.mouse.move(310, 300)
    expect_state(page, "rest")


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("day", ["busy", "quiet"])
def test_sizes_targets_and_contrast(
    engine: FakeEngine, open_page: Open, day: str, scheme: str
) -> None:
    getattr(engine, f"{day}_day")()
    page = open_page(engine, "/ui/", color_scheme=scheme)
    page.wait_for_selector("#news-list li")
    page.wait_for_timeout(300)
    check = """() => { const out = [];
      const cv = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
      const rgba = c => { cv.clearRect(0, 0, 1, 1); cv.fillStyle = c; cv.fillRect(0, 0, 1, 1);
        return [...cv.getImageData(0, 0, 1, 1).data]; };
      const lum = c => { const [r, g, b] = c.map(v => (v /= 255) <= .03928 ? v / 12.92
        : ((v + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b; };
      const sizes = new Set();
      const walk = document.createTreeWalker(document.querySelector('#app'), 4);
      while (walk.nextNode()) { const e = walk.currentNode.parentElement;
        if (!walk.currentNode.nodeValue.trim() || e.closest('.sr') || !e.getClientRects().length)
          continue;
        const s = getComputedStyle(e); sizes.add(parseFloat(s.fontSize));
        let bg = e;
        while (rgba(getComputedStyle(bg).backgroundColor)[3] < 250) bg = bg.parentElement;
        const a = lum(rgba(e.closest('svg') ? s.fill : s.color).slice(0, 3));
        const b = lum(rgba(getComputedStyle(bg).backgroundColor).slice(0, 3));
        const ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
        if (ratio < 4.5) out.push(walk.currentNode.nodeValue + ' ' + ratio.toFixed(2)); }
      for (const e of document.querySelectorAll('#app button, #app a')) {
        const r = e.getBoundingClientRect(); const row = e.closest('.item');
        if (r.width && r.height < 24 && !row) out.push(e.textContent + ' is ' + r.height); }
      return [out, [...sizes].sort((a, b) => a - b)]; }"""
    faults, sizes = page.evaluate(check)
    assert faults == []
    assert min(sizes) == 12 and len(sizes) <= 6, sizes


def test_a_new_price_moves_nothing(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#why .grade")
    where = """() => ['.price', '#why', '#chart', '.stock .px', '.stock .mv', '#tabs'].map(q => {
      const r = document.querySelector(q).getBoundingClientRect();
      return [q, r.x, r.y, r.width, r.height] })"""
    before = page.evaluate(where)
    engine.moves["AMZN"], engine.moves["NVDA"] = -4.8, -0.9
    for sym in ("AMZN", "NVDA"):
        engine.push("ticker", engine.ticker(sym))
    page.wait_for_selector("#hero >> text=218.96")
    assert page.evaluate(where) == before


def test_the_parts_of_a_reason_lose_nothing(engine: FakeEngine, open_page: Open) -> None:
    """Grade and headline on two lines say what ``wording.py`` says on one."""
    page = open_page(engine)
    head = "Amazon Web Services outage"
    cases = [
        (wording.cause_text(Cause.LIKELY, head), "likely", ["Likely cause", head, ""]),
        (wording.cause_text(Cause.POSSIBLE, head, outlets=2), "possible",
         ["Possible cause", head, ""]),
        (wording.cause_text(Cause.NONE, head), "none", ["No clear cause yet", "", head]),
        (wording.no_cause_text(timedelta(hours=2)), "none", ["No clear cause found", "", ""]),
        ("No clear news yet.", None, ["No clear news yet", "", ""]),
        ("Possible cause (1 outlet): Likely cause: a study", "possible",
         ["Possible cause", "Likely cause: a study", ""]),
    ]  # fmt: skip
    got = page.evaluate(
        """async cases => { const t = await import('/ui/text.js');
          return cases.map(([reason, cause]) => { const w = t.told({ reason, cause,
            kind: 'price_only', story_id: 'st', reason_status: 'unsummarised', ladder_level: 4,
            tickers: ['AMZN'] }); return [w.grade, w.text, w.latest] }) }""",
        [c[:2] for c in cases],
    )
    assert got == [c[2] for c in cases]


def sizes_of_gaps(page: Any) -> list[list[float]]:
    found: list[list[float]] = page.evaluate(
        """() => [...document.querySelectorAll('.stock')].map(s => {
        const b = q => s.querySelector(q).getBoundingClientRect(); const line = b('.line');
        const base = b('.close'); return [Math.min(line.top, base.top) - b('.mv').bottom,
          b('.note').top - Math.max(line.bottom, base.bottom)] })"""
    )
    return found


@pytest.mark.parametrize("size", [(1512, 982), (1280, 800)])
def test_a_day_has_one_colour(engine: FakeEngine, open_page: Open, size: tuple[int, int]) -> None:
    engine.busy_day()
    page = open_page(engine, "/ui/?s=GOOGL", size)  # -0.1%, back and forth over the close
    page.wait_for_selector("#plot .line")
    assert page.get_attribute("#plot .line", "class") == "line down"
    assert set(page.evaluate("[...document.querySelectorAll('#plot stop')].map(s => s.className.baseVal)")) == {"down"}  # noqa: E501  # fmt: skip
    small = page.evaluate(
        """() => [...document.querySelectorAll('.stock')].map(s => [
        s.querySelector('.line').className.baseVal, Boolean(s.querySelector('.area'))])"""
    )
    flat, down, up = ["line flat", False], ["line down", True], ["line up", True]
    assert small == [down, flat, up, flat, down], "under 1% it is grey and has no fill"
    assert all(gap >= 12 for pair in sizes_of_gaps(page) for gap in pair)
    # The price on the axis stands beside its dot, and the close is named inside the chart.
    dot, label = page.evaluate(
        """['.last-dot', '.last-box'].map(q => { const r = document.querySelector('#plot ' + q)
        .getBoundingClientRect(); return r.top + r.height / 2 })"""
    )
    assert abs(dot - label) < 1
    assert "last close 300.00" in str(page.text_content("#plot .ref-in"))
    page.keyboard.press("5")
    page.wait_for_selector("#plot .ref-name", state="attached")
    assert page.locator("#plot .ref-in").count() == 0


def test_the_news_panel_is_as_high_as_the_day_needs(engine: FakeEngine, open_page: Open) -> None:
    engine.quiet_day()
    page = open_page(engine)
    page.wait_for_selector("#news-list li >> nth=2")
    high = "document.querySelector('#news').offsetHeight"
    first = page.evaluate(high)
    assert 180 <= first < 300
    for key in "234":
        page.keyboard.press(key)
        page.wait_for_timeout(120)
        assert page.evaluate(high) == first, "no jump between stocks"
        over = "e => e.scrollHeight - e.clientHeight"
        assert page.locator("#news-list").evaluate(over) <= 0
    page.click("#tab-alerts")
    page.wait_for_timeout(100)
    assert page.evaluate(high) == first


def test_a_missed_alert_shows_the_move_of_now(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    engine.moves["AMZN"] = -1.0  # recovered since the alert of 16:04
    notch = open_page(engine, "/ui/pill.html")
    bar = " ".join(notch.inner_text("#pill").split())
    assert "AMZN" in bar and "-1.0%" in bar and "-4.5%" not in bar
    notch.click("#pill button")
    page = open_page(engine, "/ui/?s=MSFT")
    open_alerts(page)
    for one in (notch, page):
        one.wait_for_selector(".row .now")
        row = " ".join(one.inner_text(".row >> nth=0").split())
        assert "-4.5%" in row and "16:04" in row and "now down -1.0%" in row
        assert one.locator(".row .now").count() == 1, "only where the two differ"

    # Without a live price only the alert's own number is known, so its time stands beside it.
    engine.ticker_changes = {"AMZN": {"stale": True, "freshness": "stale"}}
    old = open_page(engine, "/ui/pill.html")
    bar = " ".join(old.inner_text("#pill").split())
    assert "-4.5% 16:04" in bar and "-1.0%" not in bar


def test_away_since_he_last_read(engine: FakeEngine, open_page: Open) -> None:
    engine.health_changes = {"started_at": "2026-12-17T08:00:00Z"}  # always the same replay
    engine.now = datetime(2026, 12, 18, 16, 21, tzinfo=UTC)
    engine.item(engine.alert("AMZN", -2.6, 30, tier="digest"))
    page = open_page(engine, "/ui/pill.html")
    page.click("#pill button")
    page.wait_for_selector(".row")
    page.wait_for_timeout(300)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    engine.now = datetime(2026, 12, 18, 18, 21, tzinfo=UTC)
    engine.item(engine.alert("NVDA", -2.7, 40, tier="digest"))
    page.reload()
    page.wait_for_selector("#pill[data-waiting=true]", state="attached")
    page.click("#pill button")
    page.wait_for_selector(".row.unread")
    assert page.inner_text(".since") == "since 16:21"


def test_on_hold_is_said_beside_a_missed_alert(engine: FakeEngine, open_page: Open) -> None:
    engine.alert("AMZN", -4.5, 30)
    engine.health_changes = {"price_alerts": {"on_hold": True, "why": "On hold."}}
    page = open_page(engine, "/ui/pill.html")
    expect_state(page, "missed")
    assert page.inner_text("#pill .bang") == "!"
    assert page.get_attribute("#pill .bang", "title") == "price alerts on hold"
    assert "price alerts on hold" in str(page.text_content("#pill .sr >> nth=-1"))


def test_only_one_tab_looks_selected(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    page = open_page(engine)
    ring = "getComputedStyle(document.activeElement).outlineStyle"
    open_alerts(page)
    assert page.evaluate(ring) == "none", "the page moved the focus, not he"
    page.keyboard.press("d")
    page.wait_for_timeout(80)
    assert page.evaluate("document.activeElement.id") == "tab-news"
    assert page.evaluate(ring) == "none"
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "tab-alerts"
    assert page.evaluate(ring) == "solid"


# ------------------------------------------------------------------ a day without a market
def saturday(engine: FakeEngine, day: str) -> None:
    engine.weekend()
    getattr(engine, f"{day}_day")()
    engine.to_saturday()


@pytest.mark.parametrize("size", [(1512, 982), (1280, 800)])
def test_on_saturday_fridays_prices_keep_their_reason(
    engine: FakeEngine, open_page: Open, size: tuple[int, int]
) -> None:
    saturday(engine, "busy")
    # The engine names an alert for 24 hours: on Sunday it no longer does.
    detail = engine.detail
    engine.detail = lambda sym: detail(sym).model_copy(  # type: ignore[method-assign]
        update={"last_alert": None, "why": None, "why_source": None}
    )
    engine.now += timedelta(days=1)
    page = open_page(engine, "/ui/?s=AMZN", size)
    page.wait_for_selector("#why .reason >> text=Amazon Web Services outage")
    why = " ".join(page.inner_text("#why").split())
    assert "Possible cause" in why
    once = " ".join(str(page.text_content("#main")).split())
    assert once.count("16:04") == 1 and "alert Fri 16:04" in once, "said once"
    assert "Sun 11:20" in " ".join(page.inner_text("#market").split())
    assert str(page.text_content("#plot .day")).startswith("Fri ")
    assert "Thu close" in str(page.text_content("#plot"))
    assert "last close" not in str(page.text_content("#plot"))
    note = " ".join(page.inner_text(".stock[data-sym=NVDA] .note").split())
    assert note.startswith("Possible cause") and "supplier" in note
    assert "today" not in page.inner_text("#app")
    assert page.evaluate("document.querySelector('#plot .line').getBBox().width") > 500


def test_a_quiet_friday_seen_on_saturday(engine: FakeEngine, open_page: Open) -> None:
    saturday(engine, "quiet")
    page = open_page(engine, "/ui/?s=NVDA")
    page.wait_for_selector("#why >> text=No alerts on Friday.")
    assert "All five were under 1% on Friday" in page.inner_text("#why")
    # Longer ago than the page asks alerts for: then it does not say there were none.
    engine.now += timedelta(days=3)
    page = open_page(engine, "/ui/?s=NVDA")
    page.wait_for_selector("#why >> text=Market closed.")


def test_the_mark_of_friday_says_friday(engine: FakeEngine, open_page: Open) -> None:
    saturday(engine, "busy")
    engine.ticker_changes["AMZN"] = {**engine.ticker_changes["AMZN"], "move_day_pct": -1.0}
    page = open_page(engine, "/ui/pill.html")
    bar = " ".join(page.inner_text("#pill").split())
    assert "-1.0% Fri" in bar and "-4.5%" not in bar
    page.click("#pill button")
    page.wait_for_selector(".row .now")
    row = " ".join(page.inner_text(".row >> nth=0").split())
    assert "-4.5%" in row and "Fri 16:04" in row and "last down -1.0%" in row
    page.wait_for_selector(".row .spark .line >> nth=2", state="attached")  # read after opening
    assert page.locator(".row .spark .line").count() == 3


def test_the_name_of_the_close_keeps_clear_of_the_line(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    for sym in ("AAPL", "GOOGL"):
        page = open_page(engine, f"/ui/?s={sym}")
        page.wait_for_selector("#plot .ref-in", state="attached")
        touched = page.evaluate(
            """() => { const r = document.querySelector('.ref-in').getBBox();
            const l = document.querySelector('#plot .line'); let n = 0;
            for (let d = 0; d < 400; d++) { const p = l.getPointAtLength(d);
              if (p.x > r.x && p.x < r.x + r.width && p.y > r.y && p.y < r.y + r.height) n++; }
            return n }"""
        )
        assert touched == 0, sym


def test_the_ring_comes_back_with_the_focus(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    page = open_page(engine)
    ring = "getComputedStyle(document.activeElement).outlineStyle"
    for _ in range(3):  # "?", the pill, the first stock
        page.keyboard.press("Tab")
    was = page.evaluate("document.activeElement.dataset.sym")
    assert was and page.evaluate(ring) == "solid"
    page.keyboard.press("?")
    page.wait_for_selector("#help[open]")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    assert page.evaluate("document.activeElement.dataset.sym") == was
    assert page.evaluate(ring) == "solid"


def test_the_headline_has_room_in_the_alerts_tab(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    page = open_page(engine, "/ui/", (1280, 800))
    open_alerts(page)
    cut = "[...document.querySelectorAll('.row .say')].map(e => e.scrollHeight - e.clientHeight)"
    assert page.evaluate(cut) == [0, 0, 0], "two lines before a word is lost"
    part = page.locator(".part")
    assert part.count() == 1 and not part.is_visible()
    page.click("#alerts-list .open >> nth=1")
    assert part.is_visible(), "the opened row says it"


def test_a_long_list_of_quiet_stocks_fits_the_footer(engine: FakeEngine, open_page: Open) -> None:
    engine.item(engine.alert("AMZN", -2.6, 30, tier="digest"))
    page = open_page(engine, "/ui/pill.html")
    page.click("#pill button")
    page.wait_for_selector("text=Nothing from the other four")
    assert page.evaluate("document.querySelector('.digest footer').offsetHeight") <= 50


def test_the_sources_can_be_reached_on_a_phone(engine: FakeEngine, open_page: Open) -> None:
    engine.busy_day()
    page = open_page(engine, "/ui/", (390, 844))
    page.click("#keys")
    page.wait_for_selector("#help[open] >> text=Finnhub")


# ------------------------------------------------------------------ read only what was shown
RUN = {"started_at": "2026-12-17T08:00:00Z"}  # the marks belong to one run of the engine


@pytest.mark.parametrize(
    ("days", "hour", "minute"),
    [(2, 8, 20), (2, 10, 30), (3, 10, 30)],
    ids=["monday-early", "monday", "tuesday"],
)
def test_fridays_alert_is_shown_before_it_is_read(
    engine: FakeEngine, open_page: Open, days: int, hour: int, minute: int
) -> None:
    engine.now -= timedelta(days=14)  # always the same replay for the page
    saturday(engine, "busy")
    engine.health_changes.update(RUN)
    notch = open_page(engine, "/ui/pill.html")
    assert "AMZN" in notch.inner_text("#pill")  # seen on Saturday as a mark, and never opened
    engine.next_week(days, hour, minute)
    notch.reload()
    expect_state(notch, "missed")
    bar = " ".join(notch.inner_text("#pill").split())
    assert "AMZN" in bar and "-4.5% Fri 16:04 +1" in bar

    page = notch.context.new_page()  # the same browser, so the same marks
    page.route("**/tickers/AMZN", lambda r: None)  # its answer is still on the way
    page.goto(f"{engine.url}/ui/?s=GOOGL")
    page.wait_for_selector("#why .reason")
    page.mouse.move(300, 300)
    page.wait_for_timeout(300)
    assert "AMZN" in notch.inner_text("#pill"), "another stock is on screen"
    page.keyboard.press("?")
    page.keyboard.press("Escape")
    page.goto(f"{engine.url}/ui/")
    page.wait_for_selector("#why .reason >> text=Amazon Web Services outage")
    page.mouse.move(310, 300)
    page.wait_for_timeout(300)
    hero = " ".join((page.inner_text("#why") + str(page.text_content("#plot"))).split())
    assert "Possible cause" in hero and "alert Fri 16:04" in hero and "No alert" not in hero
    if hour > 9:
        assert "-4.5% that day" in hero
    # Read now, and it stays until he picks another stock.
    page.wait_for_function("() => !document.querySelector('.stock[data-sym=AMZN] .dot.unread')")
    notch.wait_for_selector("#pill >> text=MSFT", state="attached")
    assert "AMZN" not in notch.inner_text("#pill")
    page.wait_for_timeout(300)
    assert "Amazon Web Services outage" in page.inner_text("#why")
    page.keyboard.press("4")
    page.wait_for_selector("#hero >> text=GOOGL")
    assert "Amazon Web Services outage" not in page.inner_text("#why")


def test_two_unread_alerts_of_one_stock_are_shown_one_by_one(
    engine: FakeEngine, open_page: Open
) -> None:
    engine.alert("AMZN", -4.5, 90, id="four", cause="likely", reason="Likely cause: Outage")
    engine.alert("AMZN", -7.5, 30, id="seven", cause="likely", reason="Likely cause: Lawsuit")
    page = open_page(engine)
    page.wait_for_selector("#why >> text=Lawsuit")  # the larger one, which the pill leads with
    page.wait_for_timeout(300)
    assert page.locator(".stock[data-sym=AMZN] .dot.unread").count() == 1, "one still waits"
    page.click("#pill button")
    page.wait_for_selector("#why >> text=Outage")
    page.wait_for_function("() => !document.querySelector('.dot.unread')")
    fresh = engine.alert("AMZN", -9, 0, id="nine", cause="likely", reason="Likely cause: Recall")
    engine.push("alert", fresh)
    page.wait_for_selector("#why >> text=Recall")  # newer than the one he came for


def test_a_covered_or_unattended_page_reads_nothing(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=AMZN")
    page.keyboard.press("?")
    page.wait_for_selector("#help[open]")
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, id="covered"))
    page.wait_for_selector(".stock[data-sym=AMZN] .dot.unread")
    page.wait_for_timeout(300)
    assert page.locator(".stock[data-sym=AMZN] .dot.unread").count() == 1
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.querySelector('.dot.unread')")

    open_alerts(page)
    page.evaluate("document.hasFocus = () => false")
    engine.push("alert", engine.alert("NVDA", -4.5, 0.1, id="away"))
    page.wait_for_selector("#alerts-list .row.unread")
    page.wait_for_timeout(300)
    page.evaluate("document.querySelector('#tab-news').click()")
    page.wait_for_timeout(300)
    assert page.locator(".stock[data-sym=NVDA] .dot.unread").count() == 1, "nobody was there"


def test_a_first_visit_on_sunday_reaches_friday(engine: FakeEngine, open_page: Open) -> None:
    saturday(engine, "busy")
    engine.now += timedelta(days=1)
    page = open_page(engine, "/ui/pill.html")
    assert "AMZN" in page.inner_text("#pill")


def test_a_flat_evening_is_narrow_and_true(engine: FakeEngine, open_page: Open) -> None:
    saturday(engine, "busy")
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot .break", state="attached")
    places = """() => { const p = document.querySelector('#plot').getBoundingClientRect();
      const mid = e => { const r = e.getBoundingClientRect(); return r.x + r.width / 2 - p.x };
      return { w: document.querySelector('#plot .floor').getBoundingClientRect().width,
        band: document.querySelector('#plot .band').getBoundingClientRect().width,
        cut: mid(document.querySelector('#plot .break')), times: Object.fromEntries(
          [...document.querySelectorAll('#plot .axis')].filter(e => /^\\d\\d:/.test(e.textContent))
          .map(e => [e.textContent, mid(e)])) } }"""
    at = page.evaluate(places)
    assert 0.13 < at["band"] / at["w"] < 0.16
    t = at["times"]
    assert abs(t["21:00"] - at["cut"]) < 2, "the break stands at the close"
    assert abs((t["18:00"] - t["17:00"]) - (t["20:00"] - t["19:00"])) < 1.5
    late = next(x for x in t if x > "21:00")
    want = at["cut"] + at["band"] * (int(late[:2]) - 21) * 60 / 235  # 21:00 to 00:55
    assert abs(t[late] - want) < 2
    page.mouse.move(*[page.locator("#chart").bounding_box()[k] for k in ("x", "y")])  # type: ignore[index]
    page.hover("#chart", position={"x": t["18:00"], "y": 150})
    assert page.inner_text("#cross-text").startswith(("17:59", "18:0"))
    page.hover("#chart", position={"x": t[late], "y": 150})
    assert page.inner_text("#cross-text")[:2] in (late[:2], f"{int(late[:2]) - 1}")

    # Results after the bell: then the evening is the news, at its full width.
    line = engine.prices("AMZN")
    for p in line.points[-30:]:
        p.p = round(p.p * 1.03, 2)
    page = open_page(engine, "/ui/?s=AMZN")
    page.wait_for_selector("#plot .band", state="attached")
    at = page.evaluate(places.replace("mid(document.querySelector('#plot .break'))", "0"))
    assert at["band"] / at["w"] > 0.3 and page.locator("#plot .break").count() == 0
