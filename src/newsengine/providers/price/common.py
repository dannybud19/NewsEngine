"""Rules every price adapter shares (ARCH 7.2) [O-26, O-32].

:func:`check_quotes`: a provider timestamp more than 5 min in the future is bad data [O-32];
one older than the session's stale limit while the market is open is :class:`StaleData`
(carrying the quotes), so the failover chain moves on to the next provider [O-26]. When the
market is closed the last close is the right answer, so nothing is stale.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from newsengine.market.calendar import MarketCalendar
from newsengine.models import PriceQuote, Session
from newsengine.reliability.errors import BadData, StaleData

MAX_FUTURE = timedelta(minutes=5)  # O-32: reject, never clamp


def stale_limit_s(session: Session, stale_after_s: float, extended_stale_after_s: float) -> float:
    return extended_stale_after_s if session in (Session.PRE, Session.POST) else stale_after_s


def check_quotes(
    quotes: Sequence[PriceQuote],
    *,
    now: datetime,
    calendar: MarketCalendar,
    stale_after_s: float,
    extended_stale_after_s: float,
    provider: str,
) -> list[PriceQuote]:
    if not quotes:
        raise BadData(f"{provider}: no quotes in the response", provider=provider)
    for q in quotes:
        if q.observed_at - now > MAX_FUTURE:
            raise BadData(
                f"{provider}: {q.ticker} timestamp {q.observed_at.isoformat()} is in the future",
                provider=provider,
            )
    session = calendar.session_at(now)
    if session is Session.CLOSED:
        return list(quotes)
    limit = stale_limit_s(session, stale_after_s, extended_stale_after_s)
    old = [q.ticker for q in quotes if (now - q.observed_at).total_seconds() > limit]
    if old:
        raise StaleData(
            f"{provider}: quotes older than {limit:.0f} s for {','.join(old)}",
            data=list(quotes),
            provider=provider,
        )
    return list(quotes)
