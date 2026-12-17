"""Property tests for the news rows (hypothesis) [D-07, D-08, O-14, O-33, O-35]."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from newsengine.models import AlertKind, Tier
from newsengine.scoring.decide import Decider
from newsengine.scoring.score import judge
from newsengine.taxonomy import SPEC, EventType
from tests.fakes.prices import et
from tests.fakes.scenarios import CAL, bare_gates, price_state
from tests.fakes.scenarios import settings as make_settings
from tests.fakes.stories import story

T0 = et(2026, 12, 17, 9, 45)  # 14:45 London: regular session inside the work window
OUTLETS = ("reuters", "bloomberg", "cnbc", "wsj", "marketwatch", "fool", "unknown.example")

story_args = st.fixed_dictionaries(
    {
        "event_type": st.sampled_from(list(EventType)),
        "outlets": st.lists(st.sampled_from(OUTLETS), max_size=5, unique=True).map(tuple),
        "primary": st.booleans(),
        "confidence": st.sampled_from([0.36, 0.42, 0.595, 0.6, 0.85, 0.95]),
        "offset_min": st.integers(min_value=-30, max_value=60),
        "base": st.floats(min_value=97.0, max_value=103.0).map(lambda x: round(x, 2)),
    }
)
# each poll: (move_since_news %, move_day %) both strictly under the bars
under = st.tuples(
    st.floats(min_value=-1.49, max_value=1.49, allow_nan=False),
    st.floats(min_value=-3.99, max_value=3.99, allow_nan=False),
)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    stories=st.lists(story_args, min_size=1, max_size=4),
    polls=st.lists(under, min_size=1, max_size=30),
    critical_on=st.booleans(),
)
def test_no_interrupt_below_early_bar(
    stories: list[dict[str, object]],
    polls: list[tuple[float, float]],
    critical_on: bool,
) -> None:
    """No INTERRUPT when abs(move_since_news) < 1.5% and abs(move_day) < 4% unless the story
    is critical (and ``critical_news_interrupts`` is on)."""
    cfg = make_settings(alerts={"critical_news_interrupts": critical_on})
    decider = Decider(cfg, CAL)
    gates = bare_gates(cfg)
    # every story shares one first-seen price, so one price keeps every move_since_news under
    # the bar; the day reference is then chosen per poll to set move_day
    base = float(stories[0]["base"])  # type: ignore[arg-type]
    made = [
        story(
            a["event_type"],  # type: ignore[arg-type]
            story_id=f"s{i}",
            outlets=a["outlets"],  # type: ignore[arg-type]
            primary=bool(a["primary"]),
            confidence=a["confidence"],  # type: ignore[arg-type]
            first_seen=T0 + timedelta(minutes=int(a["offset_min"])),  # type: ignore[call-overload]
            first_seen_price=base,
        )
        for i, a in enumerate(stories)
    ]
    critical_ids = {s.id for s in made if judge(s, cfg, made).critical}
    for i, (msn, day) in enumerate(polls):
        t = T0 + timedelta(minutes=61 + i)  # after every story's first_seen
        price = base * (1 + msn / 100)
        ref = price / (1 + day / 100)
        ps = price_state("NVDA", day, t, ref=ref)
        ps = dataclasses.replace(ps, price=price)
        gates.observe("NVDA", ps, t)
        for c in decider.evaluate("NVDA", t, ps, made):
            if c.tier is Tier.INTERRUPT:
                assert c.kind is AlertKind.CRITICAL_NEWS, c.trace
                assert critical_on and c.story_id in critical_ids
                assert SPEC[EventType(c.event_type or "other")].critical
            res = gates.apply(c, t)
            a = res.alert
            if res.action == "new" and a is not None and a.tier is Tier.INTERRUPT:
                assert a.kind is AlertKind.CRITICAL_NEWS


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    args=story_args,
    msn=st.floats(min_value=1.6, max_value=3.5),
)
def test_heavy_story_with_confirmed_early_move_always_interrupts(
    args: dict[str, object], msn: float
) -> None:
    """The converse (D-07 strongest alert): a heavy story with a confirmed early move inside
    the window and a small day move always yields a P1 candidate."""
    cfg = make_settings()
    base = 100.0
    s = story(
        args["event_type"],  # type: ignore[arg-type]
        outlets=args["outlets"],  # type: ignore[arg-type]
        primary=bool(args["primary"]),
        confidence=args["confidence"],  # type: ignore[arg-type]
        first_seen=T0,
        first_seen_price=base,
    )
    if not judge(s, cfg).heavy:
        return
    decider = Decider(cfg, CAL)
    price = base * (1 + msn / 100)
    kinds = []
    for m in (5, 6):
        t = T0 + timedelta(minutes=m)
        ps = dataclasses.replace(price_state("NVDA", 0.5, t, ref=price / 1.005), price=price)
        kinds = [c.kind for c in decider.evaluate("NVDA", t, ps, [s]) if c.priority == 1]
    assert kinds == [AlertKind.EARLY_MOVE]


spike = st.lists(st.floats(min_value=-3.5, max_value=3.5, allow_nan=False), min_size=1, max_size=10)


@settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    event_type=st.sampled_from(list(EventType)),
    outlets=st.lists(st.sampled_from(OUTLETS), min_size=1, max_size=5, unique=True).map(tuple),
    primary=st.booleans(),
    spikes=spike,
    after=st.lists(under, min_size=1, max_size=15),
    heavy_at=st.integers(min_value=0, max_value=50),
)
def test_no_interrupt_below_early_bar_after_reverted_spike(
    event_type: EventType,
    outlets: tuple[str, ...],
    primary: bool,
    spikes: list[float],
    after: list[tuple[float, float]],
    heavy_at: int,
) -> None:
    """The bar is judged on the current move: a spike (any size) while the story is not heavy,
    reverted under 1.5% before it turns heavy, never interrupts unless the story is critical."""
    cfg = make_settings()
    decider = Decider(cfg, CAL)
    gates = bare_gates(cfg)
    base = 100.0
    light = story(event_type, story_id="s", confidence=0.42, first_seen=T0, first_seen_price=base)
    heavy = story(
        event_type,
        story_id="s",
        outlets=outlets,
        primary=primary,
        confidence=0.85,
        first_seen=T0,
        first_seen_price=base,
    )
    assert not judge(light, cfg).heavy
    critical = judge(heavy, cfg).critical

    def run(t: object, msn: float, day: float, s: object) -> None:
        price = base * (1 + msn / 100)
        ps = price_state("NVDA", day, t, ref=price / (1 + day / 100))  # type: ignore[arg-type]
        ps = dataclasses.replace(ps, price=price)
        gates.observe("NVDA", ps, t)  # type: ignore[arg-type]
        for c in decider.evaluate("NVDA", t, ps, [s]):  # type: ignore[arg-type,list-item]
            if c.tier is Tier.INTERRUPT:
                assert s is heavy and critical and c.kind is AlertKind.CRITICAL_NEWS, c.trace
            gates.apply(c, t)  # type: ignore[arg-type]

    t = T0 + timedelta(minutes=1)
    for msn in spikes:  # day move kept small: only the news bar is under test
        run(t, msn, 0.5, light)
        t += timedelta(minutes=1)
    t = max(t, T0 + timedelta(minutes=heavy_at))
    for msn, day in after:
        run(t, msn, day, heavy)
        t += timedelta(minutes=1)
