"""Session helpers on top of a :class:`MarketCalendar` (ARCH 5) [D-16].

Sessions on a trading day, New York time: CLOSED before 04:00, PRE 04:00 to the open, REGULAR
open to close, POST close to 20:00 (17:00 on early-close days), CLOSED after. Weekends and
holidays are CLOSED all day.
"""

from __future__ import annotations

from datetime import datetime

from newsengine.market.calendar import MarketCalendar
from newsengine.models import Session

EXTENDED_SESSIONS = frozenset({Session.PRE, Session.POST})


def session_at(cal: MarketCalendar, t: datetime) -> Session:
    return cal.session_at(t)


def is_extended(session: Session) -> bool:
    """Pre-market and after-hours are labelled "extended" on prices and alerts [D-16]."""
    return session in EXTENDED_SESSIONS


def is_polling_session(session: Session) -> bool:
    """Price polling runs 04:00 to 20:00 ET on trading days [O-20]."""
    return session is not Session.CLOSED
