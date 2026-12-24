"""AlertComposer: numbers from code, reason from the summariser (ARCH 11) [O-02, O-15, O-38, D-16].

``compose(candidate, story, articles)`` turns a gated alert candidate into an :class:`Alert`:

- every number (move %, price, reference close and its date) comes from the price state or the
  candidate, never from model text
- the session label follows D-16: "regular", "pre-market (extended)", "after-hours (extended)";
  extended-hours alerts are low confidence (O-21)
- a ``single_source`` story is printed as "unconfirmed" (O-38); it is never blocked
- the reason slot: a price-only alert with no news gets the template "No clear news yet."
  without calling the summariser (O-15); otherwise the :class:`SummaryService` answers within
  its clock-driven deadline (O-38) or ships the headline fallback, and ``late_patch`` swaps in
  the late Claude reason (the engine then publishes ``alert_updated``)

P3 (``PriceState``) and P6a (``AlertCandidate``) are not merged yet, so the composer codes
against the read-only protocols below, which name the fields BUILD_PLAN lists for them.
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Protocol

from newsengine.alerts.presentation import lead_text
from newsengine.clock import Clock
from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    Cause,
    Confidence,
    Corroboration,
    Direction,
    ReasonStatus,
    ReferenceType,
    Session,
    SourceRef,
    Story,
    Tier,
    ny_date,
    sha1_hex,
)
from newsengine.scoring.cause import grade, quotable
from newsengine.store.base import Store
from newsengine.summarise.base import (
    MAX_ARTICLES,
    SummaryArticle,
    SummaryRequest,
    SummaryResult,
    story_version,
)
from newsengine.summarise.fallback import HeadlineFallbackSummariser
from newsengine.summarise.service import SummaryService
from newsengine.wording import cause_text

NO_CLEAR_NEWS_TEXT = "No clear news yet."
SESSION_SHORT: dict[Session, str] = {
    Session.REGULAR: "regular",
    Session.PRE: "pre-market (extended)",
    Session.POST: "after-hours (extended)",
    Session.CLOSED: "market closed",
}


class PriceStateLike(Protocol):
    """The fields of P3's ``PriceState`` the composer reads."""

    @property
    def price(self) -> float: ...
    @property
    def ref_price(self) -> float: ...
    @property
    def ref_time(self) -> datetime | None: ...
    @property
    def move_day(self) -> float | None: ...
    @property
    def session(self) -> Session: ...
    @property
    def confidence(self) -> Confidence: ...


class PriceBookLike(Protocol):
    def state(self, ticker: str) -> PriceStateLike | None: ...


class CandidateLike(Protocol):
    """The fields of P6a's ``AlertCandidate`` the composer reads."""

    @property
    def tier(self) -> Tier: ...
    @property
    def priority(self) -> int: ...
    @property
    def kind(self) -> AlertKind: ...
    @property
    def ticker(self) -> str: ...
    @property
    def story_id(self) -> str | None: ...
    @property
    def session_day(self) -> date: ...
    @property
    def move_day(self) -> float | None: ...
    @property
    def ref_price(self) -> float: ...
    @property
    def ref_time(self) -> datetime | None: ...
    @property
    def move_since_news(self) -> float | None: ...
    @property
    def news_ref_price(self) -> float | None: ...
    @property
    def news_ref_time(self) -> datetime | None: ...
    @property
    def ladder_level(self) -> int | None: ...
    @property
    def confidence(self) -> Confidence: ...
    @property
    def corroboration(self) -> Corroboration | None: ...
    @property
    def needs_summary(self) -> bool: ...
    @property
    def score(self) -> float | None: ...


def _outlet_counts(articles: Sequence[Article]) -> dict[str, int]:
    """1 + the syndicated copies pointing at each article (wire copies count as pickup)."""
    counts = {a.id: 1 for a in articles}
    for a in articles:
        if a.syndicated_of in counts:
            counts[a.syndicated_of] += 1
    return counts


def to_summary_articles(
    articles: Sequence[Article], limit: int = MAX_ARTICLES
) -> tuple[SummaryArticle, ...]:
    """Originals first (copies only restate them), then most picked-up, then most recent."""
    counts = _outlet_counts(articles)
    ranked = sorted(
        articles,
        key=lambda a: (a.syndicated_of is None, counts[a.id], a.published_at),
        reverse=True,
    )
    return tuple(
        SummaryArticle(
            id=a.id,
            source=a.outlet_id,
            published_at=a.published_at,
            title=a.title,
            snippet=a.snippet,
            url=a.canonical_url,
            outlets=counts[a.id],
        )
        for a in ranked[:limit]
    )


def name_cause(alert: Alert, story: Story, now: datetime) -> None:
    """Grade the story of a price step and put the grade in front of the reason [O-80].

    Call it once after the reason slot was filled with a headline or a Claude sentence. Only
    rows of the price ladder are about a move that needs a cause; in a news row the news is
    the event itself and keeps its own words. The story stays attached whatever its grade."""
    if alert.ladder_level is None:
        return
    text: str | None = alert.reason
    alert.cause = grade(story)
    if alert.reason_status is ReasonStatus.NO_CATALYST:  # Claude read it and found nothing
        alert.cause, text = Cause.NONE, None
    elif not quotable(story):
        text = None
    if text is None:  # no links either: beside a move a link reads like a cause
        alert.url, alert.sources = None, []
    age = now - alert.created_at
    alert.reason = cause_text(alert.cause, text, outlets=len(story.outlets), age=age)


class AlertComposer:
    def __init__(
        self,
        summary_service: SummaryService,
        book: PriceBookLike | None,
        store: Store | None,
        clock: Clock,
        *,
        companies: dict[str, str] | None = None,
        max_articles: int = MAX_ARTICLES,
        patch_window_s: float = 120.0,
    ) -> None:
        self.summaries = summary_service
        self.book = book
        self.store = store
        self.clock = clock
        self.companies = companies or {}
        self.max_articles = max_articles
        self.template = HeadlineFallbackSummariser(clock=clock)
        # alert id -> (request, when the alert was composed); entries expire after
        # ``patch_window_s`` (longer than the service's hard timeout), so nothing leaks
        self.patch_window_s = patch_window_s
        self._requests: dict[str, tuple[SummaryRequest, datetime]] = {}

    # ------------------------------------------------------------ compose
    def build_request(
        self,
        candidate: CandidateLike,
        story: Story | None,
        articles: Sequence[Article],
        state: PriceStateLike | None,
    ) -> SummaryRequest:
        picked = to_summary_articles(articles, self.max_articles)
        story_id = candidate.story_id or (story.id if story else f"price:{candidate.ticker}")
        # a dead price: no move, so Claude cannot write about one [O-84]
        stale = bool(getattr(candidate, "price_stale", False))
        move = state.move_day if state and state.move_day is not None else candidate.move_day
        ids = list(story.article_ids) if story and story.article_ids else [a.id for a in picked]
        return SummaryRequest(
            ticker=candidate.ticker,
            company=self.companies.get(candidate.ticker, candidate.ticker),
            move_pct=None if stale else move,
            from_price=state.ref_price if state else candidate.ref_price,
            to_price=state.price if state and not stale else None,
            window="today",
            session=state.session if state else Session.REGULAR,
            as_of=self.clock.now(),
            story_id=story_id,
            story_version=story_version(ids),
            articles=picked,
        )

    async def compose(
        self, candidate: CandidateLike, story: Story | None, articles: Sequence[Article]
    ) -> Alert:
        now = self.clock.now()
        self._expire(now)
        state = self.book.state(candidate.ticker) if self.book is not None else None
        req = self.build_request(candidate, story, articles, state)

        # ---- the reason slot
        result: SummaryResult
        if not req.articles:
            # price-only (or a story with no stored articles): template, no summariser call
            result = self.template.build(req, now=now)
            if candidate.kind is AlertKind.PRICE_ONLY or story is None:
                result = result.model_copy(update={"reason": NO_CLEAR_NEWS_TEXT})
        elif candidate.needs_summary:
            result = await self.summaries.summarise(req)
        else:
            result = self.template.build(req, now=now)

        # ---- the numbers, from code
        move = state.move_day if state and state.move_day is not None else candidate.move_day
        session = state.session if state else getattr(candidate, "session", Session.REGULAR)
        extended = session in (Session.PRE, Session.POST)
        confidence = Confidence.LOW if extended else candidate.confidence
        if state is not None and state.confidence is Confidence.LOW:
            confidence = Confidence.LOW
        direction = getattr(candidate, "direction", None)
        if move is not None and move != 0:
            direction = Direction.UP if move > 0 else Direction.DOWN
        corroboration = candidate.corroboration
        if corroboration is None and story is not None:
            corroboration = story.corroboration
        if candidate.kind is AlertKind.PRICE_ONLY and story is None:
            corroboration = None
        has_news_ref = candidate.news_ref_price is not None and candidate.news_ref_time is not None
        tickers = list(getattr(candidate, "tickers", None) or [candidate.ticker])
        sources = [
            SourceRef(url=a.url or "", headline=a.title, outlet=a.source) for a in req.articles
        ]

        alert = Alert(
            id="pending",
            tier=candidate.tier,
            kind=candidate.kind,
            priority=candidate.priority,
            tickers=tickers,
            story_id=candidate.story_id or (story.id if story else None),
            session_day=candidate.session_day,
            move_pct=move,
            ref_price=state.ref_price if state else candidate.ref_price,
            reference_type=getattr(
                state, "reference_type", getattr(candidate, "reference_type", None)
            )
            or ReferenceType.PREV_REGULAR_CLOSE,
            prev_close_price=getattr(candidate, "prev_close_price", None),
            move_prev_close_pct=getattr(candidate, "move_prev_close", None),
            ref_time=state.ref_time if state and state.ref_time else candidate.ref_time,
            move_since_news_pct=candidate.move_since_news,
            news_ref_price=candidate.news_ref_price if has_news_ref else None,
            news_ref_time=candidate.news_ref_time if has_news_ref else None,
            price=state.price if state else None,
            session=session,
            extended=extended,
            price_stale=bool(getattr(candidate, "price_stale", False)),
            direction=direction,
            window_start=getattr(candidate, "window_start", None),
            confidence=confidence,
            corroboration=corroboration,
            reason=result.reason,
            reason_status=result.status,
            url=req.articles[0].url if req.articles else None,
            sources=sources,
            score=candidate.score,
            ladder_level=candidate.ladder_level,
            arm=getattr(candidate, "arm", 0),
            gate_trace=list(getattr(candidate, "trace", None) or []),
            created_at=now,
            updated_at=now,
            is_backfill=bool(getattr(candidate, "is_backfill", False)),
        )
        alert.id = "al_" + sha1_hex(alert.dedupe_key)[:20]
        if req.articles and candidate.needs_summary and not result.is_model_output:
            self._requests[alert.id] = (req, now)  # a late Claude result may still patch it
        return alert

    # ------------------------------------------------------------ patch
    async def patch(self, alert: Alert, result: SummaryResult) -> Alert:
        """Swap in a model reason (late summary). Fallback results never overwrite."""
        if not result.is_model_output:
            return alert
        alert.reason = result.reason
        alert.reason_status = result.status
        alert.updated_at = self.clock.now()
        self._requests.pop(alert.id, None)
        if self.store is not None:
            # KeyError: not stored yet (the caller stores the patched alert)
            with contextlib.suppress(KeyError):
                await self.store.update_alert(alert)
        return alert

    async def late_patch(self, alert: Alert) -> Alert | None:
        """Wait for the summary that missed the deadline and patch ``alert`` with it. ``None``
        when there is nothing to patch (no pending call, or it failed)."""
        self._expire(self.clock.now())
        pending = self._requests.get(alert.id)
        if pending is None:
            return None
        req = pending[0]
        result = await self.summaries.late_result(req)
        if result is None:
            self._requests.pop(alert.id, None)
            return None
        return await self.patch(alert, result)

    def _expire(self, now: datetime) -> None:
        cutoff = now - timedelta(seconds=self.patch_window_s)
        for alert_id in [k for k, (_, at) in self._requests.items() if at < cutoff]:
            del self._requests[alert_id]

    @property
    def pending_patches(self) -> int:
        self._expire(self.clock.now())
        return len(self._requests)

    # ------------------------------------------------------------ text
    @staticmethod
    def message(alert: Alert) -> str:
        """One line, numbers from the alert fields only, e.g.
        ``NVDA -5.2% (regular, vs 24 Dec close 136.10): <reason>``."""
        tickers = "+".join(alert.tickers)
        day = "n/a" if alert.move_pct is None else f"{alert.move_pct:+.1f}%"
        move = lead_text(alert) or day
        ref_day = ny_date(alert.ref_time) if alert.ref_time else alert.session_day
        label = SESSION_SHORT[alert.session]
        head = (
            f"{tickers} {move} ({label}, vs {ref_day.day} {ref_day:%b} close {alert.ref_price:.2f})"
        )
        if alert.price_stale:
            head = f"{tickers} {move} ({label})"
        if alert.kind is AlertKind.MARKET_WIDE:
            head = f"Market-wide: {head}"
        if alert.unconfirmed:
            head += " [unconfirmed]"
        return f"{head}: {alert.reason}"
