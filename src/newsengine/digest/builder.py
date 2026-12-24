"""The "while you were away" digest, built only from stored Alert rows (ARCH 3.3)
[D-10, D-17, O-01, O-16, O-32, O-38, O-41, O-47, O-63].

What goes in: every DIGEST_PRIORITY and DIGEST Alert row created in ``[since, until]`` that no
earlier digest delivered. AMBIENT stories never have an Alert row, so they never appear.
Stories that were pushed as an INTERRUPT in the same window are left out (Danny already saw
them). Several rows of one story (a DIGEST row upgraded to a deferred DIGEST_PRIORITY row, or
rows on both sides of the 04:00 ET reset) become one item: the highest tier, then the latest.

Order [O-01]: earnings on top of the whole digest (no halt event type exists in the MVP
taxonomy), DIGEST_PRIORITY before DIGEST, then by score (price-only rows, which have no
score, after the scored ones, largest move first). Rows of stories already pushed are stamped
``delivered["superseded"]`` so they never count as pending again.
``headline_items(n=5)`` is the slice the summariser writes the digest headline from.

After building, every included row is stamped ``delivered["digest"] = now`` (so it is never
delivered twice and the gate state can be rebuilt after a restart) and each story is passed to
``AlertGates.mark_digested`` with the ladder step the digest showed: from then on the story can
only interrupt one ladder step higher [O-41, O-63].

Delivery timing (``due``) [O-32, O-47, D-10]: at the first tick inside the UK work window when
items were deferred since the last digest (any digest-tier row made outside the work window
is deferred, flat-price overnight earnings included), or when any row at all is undelivered:
one held back by a cap, or made at a quiet moment of the working day [O-82]; on wake and on
restart when anything was deferred or backfilled.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta

from newsengine.alerts.presentation import group_label, lead_text, present_group
from newsengine.config import Settings
from newsengine.digest.pairs import pair_items
from newsengine.logging import get_logger
from newsengine.market.quiet import QuietHours
from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    Cause,
    Digest,
    DigestItem,
    DigestReason,
    PairedDigestItem,
    ReasonStatus,
    Session,
    Story,
    Tier,
    sha1_hex,
)
from newsengine.scoring.cause import grade, quotable
from newsengine.scoring.gates import DIGEST_DELIVERED, TIER_RANK, AlertGates
from newsengine.store.base import Store
from newsengine.taxonomy import CRITICAL_TYPES, EventType
from newsengine.wording import NO_CAUSE_YET, no_cause_text

log = get_logger(__name__)

DIGEST_TIERS = (Tier.DIGEST_PRIORITY, Tier.DIGEST)
SUPERSEDED = "superseded"  # Alert.delivered key: the story was pushed, nothing to deliver
TOP_TYPES = frozenset({EventType.EARNINGS})  # earnings (and halts, none in the MVP) on top
DIGEST_RETENTION = timedelta(days=365)  # ARCH 14.4: digests kept 12 months
ROW_LIMIT = 10_000
FIRST_RUN_LOOKBACK = timedelta(days=7)
SESSION_WORD = {
    Session.PRE: "pre-market",
    Session.POST: "after-hours",
    Session.REGULAR: "regular",
    Session.CLOSED: "closed",
}


def _shown(a: Alert) -> float | None:
    """The move the digest shows: none for a row made on a dead price [O-84]."""
    return None if a.price_stale else a.move_pct


def _told(pushes: Iterable[Alert]) -> Callable[[Alert], bool]:
    """Whether a push already told him what a digest row says: it named the same story. Not for
    a price step made after the last such push, whose fall he was never shown [O-82]. A
    market-wide push never shows the story it holds [O-85]."""
    last: dict[str, datetime] = {}
    for a in pushes:
        if a.story_id is not None and a.kind is not AlertKind.MARKET_WIDE:
            last[a.story_id] = max(a.created_at, last.get(a.story_id, a.created_at))

    def told(row: Alert) -> bool:
        if row.story_id is None or row.story_id not in last:
            return False
        return row.ladder_level is None or row.created_at <= last[row.story_id]

    return told


def _pct(move: float | None) -> str:
    return "" if move is None else f"{move:+.1f}%"


def headline_items(digest: Digest, n: int = 5) -> list[DigestItem]:
    """The top ``n`` items: what the summariser turns into the digest headline [O-28]."""
    return list(digest.items[: max(n, 0)])


class DigestBuilder:
    def __init__(
        self,
        store: Store,
        quiet: QuietHours,
        cfg: Settings,
        *,
        gates: AlertGates | None = None,
        article_for_url: Callable[[str], Article | None] | None = None,
    ) -> None:
        self.store = store
        self.quiet = quiet
        self.cfg = cfg
        self.gates = gates
        self.article_for_url = article_for_url

    # ------------------------------------------------------------ timing
    def due(
        self,
        now: datetime,
        last_digest_at: datetime | None,
        deferred_count: int,
        woke: bool = False,
        restarted: bool = False,
    ) -> str | None:
        """The digest reason if one is due now, else None.

        ``deferred_count`` is the number of undelivered rows that were deferred or backfilled
        since the last digest (``pending_count``)."""
        if deferred_count <= 0:
            return None
        if woke:
            return DigestReason.WAKE.value
        if restarted:
            return DigestReason.RESTART.value
        if self.quiet.is_quiet(now):
            return None
        prev = last_digest_at or (now - FIRST_RUN_LOOKBACK)
        if self.quiet.work_start_crossed(prev, now):
            return DigestReason.WORK_START.value
        return None

    async def _collect(
        self, since: datetime | None, until: datetime
    ) -> tuple[list[Alert], list[Alert]]:
        """Undelivered digest-tier rows in the window, split into (to deliver, superseded):
        a row is superseded when its story was pushed as an INTERRUPT (Danny saw it)."""
        rows = [
            r
            for r in await self.store.alerts(since=since, tiers=DIGEST_TIERS, limit=ROW_LIMIT)
            if r.created_at <= until
            and DIGEST_DELIVERED not in r.delivered
            and SUPERSEDED not in r.delivered
        ]
        if not rows:
            return [], []
        start = min([r.created_at for r in rows] + ([since] if since else []))
        pushes = await self.store.alerts(since=start, tiers=[Tier.INTERRUPT], limit=ROW_LIMIT)
        told = _told(a for a in pushes if a.created_at <= until)
        return [r for r in rows if not told(r)], [r for r in rows if told(r)]

    async def pending_count(
        self, since: datetime | None, until: datetime, *, every: bool = False
    ) -> int:
        """Undelivered digest rows that were deferred (made outside the work window) or
        backfilled, leaving out stories already pushed (the ``due`` input). ``every`` counts
        all undelivered rows: the question at the start of a work window [O-82]."""
        rows, _ = await self._collect(since, until)
        return sum(1 for r in rows if every or r.deferred or r.is_backfill)

    # ------------------------------------------------------------ build
    async def build(
        self, reason: str | DigestReason, since: datetime | None, until: datetime, now: datetime
    ) -> Digest:
        why = DigestReason(reason)
        rows, superseded = await self._collect(since, until)
        for a in superseded:  # stamped so it never counts as pending again (review #19)
            a.delivered = {**a.delivered, SUPERSEDED: now}
            if self.gates is not None:
                self.gates.note_delivered(a.id, SUPERSEDED, now)
            a.updated_at = now
            try:
                await self.store.update_alert(a)
            except KeyError:
                log.warning("digest.row_missing", alert_id=a.id)
        picked = await self._pick(rows)
        items = self._items(picked, now)
        tickers = sorted({t for a, _, _ in picked for t in a.tickers})
        digest = Digest(
            id="dg_" + sha1_hex(f"{why.value}|{now.isoformat()}")[:16],
            created_at=now,
            window_from=since or (min((a.created_at for a, _, _ in picked), default=now)),
            window_to=until,
            reason=why,
            alert_ids=[a.id for a, _, _ in picked],
            items=items,
            tickers=tickers,
            expire_at=now + DIGEST_RETENTION,
        )
        await self.store.add_digest(digest)
        for best, members, _ in picked:
            for a in members:
                a.delivered = {**a.delivered, DIGEST_DELIVERED: now}
                if self.gates is not None:
                    self.gates.note_delivered(a.id, DIGEST_DELIVERED, now)
                    self.gates.mark_told(a, now)
                a.updated_at = now
                try:
                    await self.store.update_alert(a)
                except KeyError:
                    log.warning("digest.row_missing", alert_id=a.id)
            if best.story_id is not None and self.gates is not None:
                level = max(
                    (max(a.ladder_level or 0, self.gates.rung_of(_shown(a))) for a in members),
                    default=0,
                )
                self.gates.mark_digested(best.story_id, level, now)
        log.info("digest.built", reason=why.value, items=len(items), id=digest.id)
        return self.render(digest)

    def render(self, digest: Digest) -> Digest:
        """Leave the outbox, persisted list, delivery stamps and alert IDs untouched."""
        items = pair_items(digest.items, self.cfg, self.article_for_url)
        return digest.model_copy(update={"items": items})

    async def _pick(
        self, rows: Sequence[Alert], *, by_day: bool = False
    ) -> list[tuple[Alert, list[Alert], Story | None]]:
        """One entry per story (or market-wide alert, or price-only ticker), in digest order.
        ``by_day``: one price-only entry per ticker and trading day."""
        groups: dict[str, list[Alert]] = {}
        for r in rows:
            if r.story_id is not None:
                key = f"story:{r.story_id}"
            elif r.kind is AlertKind.MARKET_WIDE:
                key = f"mw:{r.id}"
            else:
                key = f"price:{'+'.join(r.tickers)}"
                if by_day:
                    key += f":{r.session_day}"
            groups.setdefault(key, []).append(r)
        picked: list[tuple[Alert, list[Alert], Story | None]] = []
        for members in groups.values():
            best = max(
                members,
                key=lambda a: (TIER_RANK[a.tier], abs(_shown(a) or 0.0), a.updated_at),
            )
            story = await self.store.get_story(best.story_id) if best.story_id else None
            picked.append((best, members, story))
        picked.sort(key=lambda p: self._order(p[0], p[2]))
        return picked

    async def preview(self, since: datetime | None, until: datetime) -> Digest:
        """Read-only digest of the digest-tier rows created in ``[since, until]``, delivered or
        not (``GET /digest?since=``, used by clients after a stream resync). It never stamps a
        row, never stores the digest and never calls the summariser [D-04, BUILD_PLAN P8a].
        Rows of stories that were pushed as an interrupt are left out, as in :meth:`build`."""
        rows = [
            r
            for r in await self.store.alerts(since=since, tiers=DIGEST_TIERS, limit=ROW_LIMIT)
            if r.created_at <= until and SUPERSEDED not in r.delivered
        ]
        if rows:
            start = min(r.created_at for r in rows)
            pushes = await self.store.alerts(since=start, tiers=[Tier.INTERRUPT], limit=ROW_LIMIT)
            told = _told(a for a in pushes if a.created_at <= until)
            rows = [r for r in rows if not told(r)]
        # an old move must not stand in for a new one: clients ask for several days at once
        picked = await self._pick(rows, by_day=True)
        return self.render(
            Digest(
                id="dg_preview_" + sha1_hex(f"{since}|{until.isoformat()}")[:12],
                created_at=until,
                window_from=since or min((a.created_at for a, _, _ in picked), default=until),
                window_to=until,
                reason=DigestReason.ON_DEMAND,
                alert_ids=[a.id for a, _, _ in picked],
                items=self._items(picked, until),
                tickers=sorted({t for a, _, _ in picked for t in a.tickers}),
            )
        )

    @staticmethod
    def _order(a: Alert, story: Story | None) -> tuple[int, int, int, float, float]:
        """Earnings on top of the whole digest [O-01], then DIGEST_PRIORITY, then DIGEST;
        inside each by score, unscored (price-only) rows last by move."""
        top = 0 if story is not None and story.event_type in TOP_TYPES else 1
        priority = 0 if a.tier is Tier.DIGEST_PRIORITY else 1
        scored = 0 if a.score is not None else 1
        return (top, priority, scored, -(a.score or 0.0), -abs(a.move_pct or 0.0))

    def _items(
        self, picked: list[tuple[Alert, list[Alert], Story | None]], now: datetime
    ) -> list[DigestItem]:
        selected = [row for row, _, _ in picked]
        return [
            self._item(present_group(row, selected, self.cfg), story, now, len(row.members))
            for row, _, story in picked
        ]

    @staticmethod
    def _item(a: Alert, story: Story | None, now: datetime, total: int = 0) -> DigestItem:
        ticker = a.tickers[0]
        url = a.url
        move_line = f"{ticker} {_pct(a.move_pct)} ({SESSION_WORD[a.session]})"
        if a.cause is not None and story is not None and not quotable(story):
            # a price step with a listicle attached: only the move is news [O-80]
            headline, one_line = move_line, a.reason
        elif story is not None:
            headline = story.headline
            graded = a.cause is not None
            if a.reason and (graded or a.reason_status is ReasonStatus.SUMMARISED):
                one_line = a.reason
            else:
                one_line = story.one_line or story.headline
            if url is None:
                src = next((r for r in story.sources if r.headline == story.headline), None)
                src = src or (story.sources[0] if story.sources else None)
                url = src.url if src is not None else None
        else:
            move = _pct(a.move_pct)
            if a.kind is AlertKind.MARKET_WIDE:
                members = a.members or a.tickers
                label = group_label(total or len(members), len(members))
                headline = f"{label}: {', '.join(members)} {move}".strip()
            else:
                headline = move_line
            one_line = a.reason
        if a.cause is Cause.NONE:
            one_line = one_line.replace(NO_CAUSE_YET, no_cause_text(now - a.created_at), 1)
        if url is None and a.sources:
            url = a.sources[0].url
        return DigestItem(
            ticker=ticker,
            headline=headline,
            one_line=one_line,
            url=url,
            unconfirmed=a.unconfirmed,
            score=a.score,
            deferred=a.deferred,
            story_id=a.story_id,
            alert_id=a.id,
            # a group is about the market, whatever story hangs on it
            event_type=None
            if story is None or a.kind is AlertKind.MARKET_WIDE
            else story.event_type,
            tier=a.tier,
            move_pct=_shown(a),
            priority=a.priority,
            move_text=lead_text(a),
            critical=a.tier is Tier.DIGEST_PRIORITY
            and story is not None
            and story.event_type in CRITICAL_TYPES
            and grade(story) is Cause.LIKELY,
        )

    @staticmethod
    def as_lines(digest: Digest) -> Sequence[str]:
        """Plain text lines (terminal feed and logs)."""
        out = []
        for it in digest.items:
            flag = " (unconfirmed)" if it.unconfirmed else ""
            links = ""
            if isinstance(it, PairedDigestItem):
                links = "".join(
                    f" {url} {_pct(move)}".rstrip()
                    for url, move in zip(it.urls, it.moves_pct, strict=True)
                )
            out.append(f"{it.ticker}: {it.headline}{flag} - {it.one_line}{links}")
        return out
