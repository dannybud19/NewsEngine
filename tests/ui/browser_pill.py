"""The pill: grows once, leaves a mark, and never grows for anything quieter."""

from __future__ import annotations

import pytest

from newsengine.models import Cause
from tests.ui.conftest import Open, expect_state, open_alerts, pill_state
from tests.ui.fake import FakeEngine

PILL = "/ui/pill.html"
SHAPE = "document.querySelector('.shape').getBoundingClientRect().toJSON()"
OUTAGE = "Amazon Web Services outage disrupts major websites"


def test_grows_once_then_leaves_a_mark_until_read(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, "/ui/?s=NVDA")
    expect_state(page, "rest")
    page.focus("#slider")
    a = engine.alert("AMZN", -4.5, 0.1, cause="none", reason="No clear cause yet.")
    engine.push("alert", a)
    expect_state(page, "alert")
    text = page.inner_text("#pill")
    assert "AMZN" in text and "-4.5%" in text and "No clear cause yet" in text
    assert "Only AMZN is moving. The other four are under 1%." in text
    assert page.evaluate("document.activeElement.id") == "slider", "an alert never takes focus"
    assert page.text_content("#say") == "Amazon down 4.5 percent today. No clear cause yet."
    page.wait_for_timeout(6000)
    assert pill_state(page) == "alert"
    expect_state(page, "missed", 3000)
    assert "AMZN" in page.inner_text("#pill") and page.title() == "(1) NewsEngine"

    page.reload()
    expect_state(page, "missed")  # still unread, and no second growth on load
    page.click("#pill button")  # one mark leads straight to its stock, and is read there
    page.wait_for_selector("#hero >> text=AMZN")
    expect_state(page, "rest")
    page.reload()
    page.wait_for_timeout(500)
    assert pill_state(page) == "rest" and page.title() == "NewsEngine"


def test_better_cause_changes_the_text_and_never_grows(engine: FakeEngine, open_page: Open) -> None:
    notch = open_page(engine, PILL)
    page = open_page(engine, "/ui/?s=NVDA")
    a = engine.alert("AMZN", -4.5, 0.1, cause="none", reason="No clear cause yet.")
    engine.push("alert", a)
    expect_state(page, "alert")
    expect_state(notch, "alert")
    story = engine.story("AMZN", OUTAGE, -17)  # 17 minutes later on the engine's clock
    found = engine.alert(
        "AMZN", -4.5, 0.1, id=a.id, story=story, cause="possible",
        reason=f"Possible cause (1 outlet): {OUTAGE}",
    )  # fmt: skip
    engine.push("alert_updated", found)
    page.wait_for_selector("#pill >> text=Possible cause")
    notch.wait_for_selector("#pill >> text=Possible cause")
    notch.wait_for_selector("#pill >> text=found 17 min after the move")
    assert notch.inner_text("#pill").count("outlet") == 1, "counted once"
    for part in (page, notch):
        assert OUTAGE in part.inner_text("#pill")
        assert "latest headline" not in part.inner_text("#pill").lower()

    page.click("#pill button")  # an open alert goes to its stock and story
    expect_state(page, "rest")
    assert "s=AMZN" in page.url and f"story={story.id}" in page.url
    assert page.get_attribute("#news-list li.on", "data-id") == story.id

    page.keyboard.press("1")
    better = found.model_copy(update={"cause": Cause.LIKELY, "reason": f"Likely cause: {OUTAGE}"})
    engine.alerts[a.id] = better
    engine.push("alert_updated", better)
    expect_state(page, "missed")
    assert "cause found" in page.inner_text("#pill")
    open_alerts(page)
    page.wait_for_selector(".row >> text=cause found")
    page.wait_for_timeout(200)
    page.keyboard.press("d")
    expect_state(page, "rest")

    for cause in (Cause.POSSIBLE, Cause.LIKELY):  # the mark comes back one time only
        again = better.model_copy(update={"cause": cause})
        engine.alerts[a.id] = again
        engine.push("alert_updated", again)
        page.wait_for_timeout(300)
        assert pill_state(page) == "rest"


def test_quiet_things_only_count(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    story = engine.story("MSFT", "Microsoft results beat Wall Street expectations", 5)
    held = engine.alert(
        "MSFT", 5.5, 1, story=story, tier="digest_priority", kind="news_and_move", deferred=True
    )
    engine.item(held)
    engine.push("alert_deferred", held)
    page.wait_for_selector("#pill[data-waiting=true]", state="attached")
    assert pill_state(page) == "rest" and "1" in page.inner_text("#pill")
    # Delivered with the digest at the start of work: now it is named.
    engine.alerts[held.id] = held.model_copy(update={"delivered": {"digest": engine.now}})
    engine.push("digest", {"items": []})
    expect_state(page, "missed")
    assert "MSFT" in page.inner_text("#pill")


def test_held_back_in_work_hours_is_named_without_growing(
    engine: FakeEngine, open_page: Open
) -> None:
    page = open_page(engine, PILL)
    engine.item(engine.alert("NVDA", -4.2, 0.1, tier="digest_priority"))
    engine.push("alert_deferred", next(iter(engine.alerts.values())))
    expect_state(page, "missed")
    assert "NVDA" in page.inner_text("#pill")


def test_grows_first_and_marks_after(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    page.evaluate("""() => { window.seen = []; const p = document.querySelector('#pill');
      new MutationObserver(() => seen.push(p.dataset.state)).observe(p,
        { attributeFilter: ['data-state'] }); }""")
    engine.slow_once["/health"] = 0.4
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    assert page.evaluate("seen[0]") == "alert"


def test_a_late_answer_does_not_undo_a_newer_one(engine: FakeEngine, open_page: Open) -> None:
    engine.slow_once["/digest"] = 1.5
    page = open_page(engine, PILL)
    engine.item(engine.alert("NVDA", -4.2, 0.1, tier="digest_priority"))
    engine.push("alert_deferred", next(iter(engine.alerts.values())))
    expect_state(page, "missed", 1400)
    page.wait_for_timeout(1800)
    assert pill_state(page) == "missed"


def test_a_missed_alert_keeps_its_name_when_something_is_wrong(
    engine: FakeEngine, open_page: Open
) -> None:
    engine.ticker_changes = {s: {"stale": True, "freshness": "stale"} for s in engine.moves}
    page = open_page(engine, PILL, errors_expected=True)
    expect_state(page, "stale")
    engine.push("alert", engine.alert("MSFT", -6.2, 45))
    expect_state(page, "missed")
    page.wait_for_timeout(400)
    text = page.inner_text("#pill")
    assert "MSFT" in text and "6.2%" in text and "!" in text
    assert "prices old" in str(page.text_content("#pill"))
    ends = "[...document.querySelectorAll('.end')].map(e => e.scrollWidth - e.clientWidth)"
    assert page.evaluate(ends) == [0, 0], "nothing is cut"
    engine.stop()
    page.wait_for_selector("#pill >> text=offline", state="attached")
    assert pill_state(page) == "missed" and "MSFT" in page.inner_text("#pill")


def test_second_alert_while_open(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    engine.push("alert", engine.alert("AMZN", -4.5, 0.2))
    page.wait_for_selector("#pill >> text=AMZN")
    engine.push("alert", engine.alert("NVDA", 4.1, 0.1))
    page.wait_for_selector("#pill >> text=NVDA")
    assert "+1 more" in page.inner_text("#pill")
    expect_state(page, "missed", 9000)
    page.wait_for_timeout(400)
    text = " ".join(page.inner_text("#pill").split())
    assert "AMZN" in text and "-4.5% +1" in text, "the larger move leads, whichever came last"


def test_a_group_names_its_stocks(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    group = engine.alert(
        "AAPL", -4.3, 0.1, kind="market_wide", tickers=["AAPL", "GOOGL", "MSFT"], cause="none",
        members=["AAPL", "GOOGL", "MSFT"], window_start=engine.at(-5),
        reason="Market-wide: 3 of your 5 fell together",
    )  # fmt: skip
    engine.push("alert", group)
    page.wait_for_selector("#pill >> text=3 of your 5 fell together")
    text = " ".join(page.inner_text("#pill").split())
    assert "Market-wide" in text and "AAPL, GOOGL and MSFT" in text and "up to -4.3%" in text
    assert str(page.text_content("#say")).startswith("AAPL, GOOGL and MSFT down up to 4.3 percent")
    page.keyboard.press("Escape")
    expect_state(page, "missed")
    page.wait_for_timeout(400)
    assert "up to -4.3%" in " ".join(page.inner_text("#pill").split())
    assert page.get_attribute("#pill .move", "title") == "up to -4.3%"
    ends = "[...document.querySelectorAll('.end')].map(e => e.scrollWidth - e.clientWidth)"
    assert page.evaluate(ends) == [0, 0], "nothing is cut"


def test_old_alerts_never_grow(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    engine.push("alert", engine.alert("AMZN", -4.5, 45))
    expect_state(page, "missed")


def test_hover_opens_nothing_and_holds_an_open_alert(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    page.hover(".shape")
    page.wait_for_timeout(600)
    assert pill_state(page) == "rest"
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    page.wait_for_timeout(8000)
    assert pill_state(page) == "alert", "paused while the pointer is on it"
    page.mouse.move(5, 400)
    expect_state(page, "missed", 8000)


def test_focus_left_on_the_pill_does_not_hold_the_next_alert(
    engine: FakeEngine, open_page: Open
) -> None:
    page = open_page(engine, PILL)
    page.focus("#pill button")
    page.keyboard.press("Enter")
    expect_state(page, "digest")
    page.keyboard.press("Escape")
    expect_state(page, "rest")
    page.wait_for_timeout(100)
    assert page.evaluate("document.activeElement.closest('#pill') !== null")
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    expect_state(page, "missed", 9000)


def test_reduced_motion_does_not_animate_the_size(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL, reduced_motion="reduce")
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    sized = "document.querySelector('.shape').getAnimations().length"
    assert page.evaluate(sized) == 0 and page.evaluate(SHAPE)["width"] == 460
    page.wait_for_timeout(8500)
    assert pill_state(page) == "alert"
    expect_state(page, "missed", 3000)


@pytest.mark.parametrize("notch", [160, 185, 220])
def test_nothing_is_drawn_behind_the_camera(
    engine: FakeEngine, open_page: Open, notch: int
) -> None:
    page = open_page(engine, PILL)
    page.evaluate(f"document.documentElement.style.setProperty('--notch-w', '{notch}px')")
    page.evaluate("window.rects = []; addEventListener('ne:rect', e => rects.push(e.detail))")
    story = engine.story("AMZN", OUTAGE, 1)

    def clear() -> None:
        page.wait_for_timeout(400)
        hit = page.evaluate(
            """notch => { const mid = innerWidth / 2, out = [];
            const walk = document.createTreeWalker(document.querySelector('.shape'), 4);
            while (walk.nextNode()) { const r = document.createRange();
              if (walk.currentNode.parentElement.closest('.sr')) continue;
              r.selectNodeContents(walk.currentNode);
              for (const b of r.getClientRects()) if (b.top < 32 && b.right > mid - notch / 2
                && b.left < mid + notch / 2) out.push(walk.currentNode.nodeValue); }
            return out; }""",
            notch,
        )
        assert hit == []
        box = page.evaluate(SHAPE)
        assert box["top"] == 0 and box["left"] >= 0

    clear()
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1, story=story))
    expect_state(page, "alert")
    clear()
    page.keyboard.press("Escape")
    expect_state(page, "missed")
    clear()
    page.click("#pill button")
    expect_state(page, "digest")
    clear()
    rects = page.evaluate("rects")
    assert rects[-1]["height"] > 100 and rects[-1]["width"] == 480
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgba(0, 0, 0, 0)"


def test_a_native_window_can_open_the_terminal_itself(engine: FakeEngine, open_page: Open) -> None:
    page = open_page(engine, PILL)
    page.evaluate(
        "addEventListener('ne:open', e => { e.preventDefault(); window.went = e.detail })"
    )
    engine.push("alert", engine.alert("AMZN", -4.5, 0.1))
    expect_state(page, "alert")
    page.click("#pill button")
    assert page.evaluate("went.url") == "/ui/?s=AMZN"
