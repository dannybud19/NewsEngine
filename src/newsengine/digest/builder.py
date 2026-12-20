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
is deferred, flat-price overnight earnings included); on wake and on restart when anything was
deferred or backfilled.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from newsengine.alerts.presentation import group_label, present_group
from newsengine.config import Settings
from newsengine.logging import get_logger
from newsengine.market.quiet import QuietHours
from newsengine.models import (
    Alert,
    AlertKind,
    Digest,
    DigestItem,
    DigestReason,
    ReasonStatus,
    Session,
    Story,
    Tier,
    sha1_hex,
    story_id_for,
)
from newsengine.scoring.gates import (
    DEAL_DELIVERED,
    DIGEST_DELIVERED,
    SUPERSEDED,
    TIER_RANK,
    AlertGates,
)
from newsengine.store.base import Store
from newsengine.taxonomy import EventType

log = get_logger(__name__)

DIGEST_TIERS = (Tier.DIGEST_PRIORITY, Tier.DIGEST)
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
    ) -> None:
        self.store = store
        self.quiet = quiet
        self.cfg = cfg
        self.gates = gates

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

    async def _display_id(self, row: Alert) -> str | None:
        """An ordinary story becomes available again when its optional deal splits."""
        if row.deal_peer_id and row.story_id:
            # Read the stored deal, since its peer has no row until a split.
            deal = await self.store.get_story(row.story_id)
            if deal is None or not any(
                story_id_for(deal.ticker, mid) == row.deal_peer_id for mid in deal.article_ids
            ):
                return row.deal_peer_id
        return row.story_id

    async def _collect(
        self, since: datetime | None, until: datetime
    ) -> tuple[list[Alert], list[Alert], set[str]]:
        """Return visible rows, rows needing only a stamp and ordinary interrupt IDs.
        A delivered deal may still have an undigested second report for O-41."""
        rows = [
            r
            for r in await self.store.alerts(since=since, tiers=DIGEST_TIERS, limit=ROW_LIMIT)
            if r.created_at <= until
            and (
                (DIGEST_DELIVERED not in r.delivered and SUPERSEDED not in r.delivered)
                or (r.deal_digest is not None and DEAL_DELIVERED not in r.delivered)
            )
        ]
        if not rows:
            return [], [], set()
        start = min([r.created_at for r in rows] + ([since] if since else []))
        interrupts = [
            a
            for a in await self.store.alerts(since=start, tiers=[Tier.INTERRUPT], limit=ROW_LIMIT)
            if a.story_id is not None and a.created_at <= until
        ]
        pushed = {await self._display_id(a) for a in interrupts}
        keep, gone = [], []
        for row in rows:
            if (row.story_id is not None and await self._display_id(row) in pushed) or (
                DIGEST_DELIVERED in row.delivered or SUPERSEDED in row.delivered
            ):
                gone.append(row)
            else:
                keep.append(row)
        return keep, gone, {a.gate_story_id for a in interrupts if a.gate_story_id}

    async def pending_count(self, since: datetime | None, until: datetime) -> int:
        """Undelivered digest rows that were deferred (made outside the work window) or
        backfilled, leaving out stories already pushed (the ``due`` input)."""
        rows, hidden, pushed = await self._collect(since, until)
        # A deferred peer can arrive after the first report's digest. Run the
        # scheduled wake to stamp its baseline even if there is no new text.
        pending = {r.id for r in rows if r.deferred or r.is_backfill}
        for row in [*rows, *hidden]:
            shared = row.deal_digest
            if shared and shared.deferred and shared.story_id not in pushed:
                pending.add(row.id)
        return len(pending)

    # ------------------------------------------------------------ build
    async def build(
        self, reason: str | DigestReason, since: datetime | None, until: datetime, now: datetime
    ) -> Digest:
        why = DigestReason(reason)
        rows, superseded, pushed = await self._collect(since, until)
        # A wake just for a shared deal's baseline sends nothing. Keep
        # the last delivered digest available through /digests/latest.
        stamp_only = not rows and any(row.deal_digest for row in superseded)
        levels = {}
        if self.gates is not None:
            levels = self.gates.digest_levels(rows, superseded, pushed)
        for a in superseded:
            await self._stamp(a, SUPERSEDED, now)
        picked = await self._pick(rows)
        items = self._items(picked)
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
        if not stamp_only:
            await self.store.add_digest(digest)
        for _, members, _ in picked:
            for a in members:
                await self._stamp(a, DIGEST_DELIVERED, now)
        if self.gates is not None:
            for sid, level in levels.items():
                self.gates.mark_digested(sid, level, now)
        log.info("digest.built", reason=why.value, items=len(items), id=digest.id)
        return digest

    async def _stamp(self, row: Alert, key: str, now: datetime) -> None:
        """Stamp both ordinary histories in one store write, even on different wakes."""
        if DIGEST_DELIVERED not in row.delivered and SUPERSEDED not in row.delivered:
            row.delivered[key] = now
        if row.deal_digest:
            row.delivered[DEAL_DELIVERED] = now
        if self.gates is not None:
            self.gates.note_delivered(row)
        row.updated_at = now
        try:
            await self.store.update_alert(row)
        except KeyError:
            log.warning("digest.row_missing", alert_id=row.id)

    async def _pick(self, rows: Sequence[Alert]) -> list[tuple[Alert, list[Alert], Story | None]]:
        """One entry per story (or market-wide alert, or price-only ticker), in digest order."""
        groups: dict[str, list[Alert]] = {}
        for r in rows:
            if r.story_id is not None:
                key = f"story:{await self._display_id(r)}"
            elif r.kind is AlertKind.MARKET_WIDE:
                key = f"mw:{r.id}"
            else:
                key = f"price:{'+'.join(r.tickers)}"
            groups.setdefault(key, []).append(r)
        picked: list[tuple[Alert, list[Alert], Story | None]] = []
        for members in groups.values():
            best = max(
                members,
                key=lambda a: (TIER_RANK[a.tier], abs(a.move_pct or 0.0), a.updated_at),
            )
            display_id = await self._display_id(best)
            story = await self.store.get_story(display_id) if display_id else None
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
            pushed = {
                await self._display_id(a)
                for a in await self.store.alerts(
                    since=start, tiers=[Tier.INTERRUPT], limit=ROW_LIMIT
                )
                if a.story_id is not None and a.created_at <= until
            }
            rows = [
                r for r in rows if r.story_id is None or await self._display_id(r) not in pushed
            ]
        picked = await self._pick(rows)
        return Digest(
            id="dg_preview_" + sha1_hex(f"{since}|{until.isoformat()}")[:12],
            created_at=until,
            window_from=since or min((a.created_at for a, _, _ in picked), default=until),
            window_to=until,
            reason=DigestReason.ON_DEMAND,
            alert_ids=[a.id for a, _, _ in picked],
            items=self._items(picked),
            tickers=sorted({t for a, _, _ in picked for t in a.tickers}),
        )

    @staticmethod
    def _order(a: Alert, story: Story | None) -> tuple[int, int, int, float, float]:
        """Earnings on top of the whole digest [O-01], then DIGEST_PRIORITY, then DIGEST;
        inside each by score, unscored (price-only) rows last by move."""
        top = 0 if story is not None and story.event_type in TOP_TYPES else 1
        priority = 0 if a.tier is Tier.DIGEST_PRIORITY else 1
        scored = 0 if a.score is not None else 1
        return (top, priority, scored, -(a.score or 0.0), -abs(a.move_pct or 0.0))

    def _items(self, picked: list[tuple[Alert, list[Alert], Story | None]]) -> list[DigestItem]:
        selected = [row for row, _, _ in picked]
        return [
            self._item(present_group(row, selected, self.cfg), story, len(row.members))
            for row, _, story in picked
        ]

    @staticmethod
    def _item(a: Alert, story: Story | None, total: int = 0) -> DigestItem:
        ticker = a.tickers[0]
        url = a.url
        if story is not None:
            headline = story.headline
            if a.reason_status is ReasonStatus.SUMMARISED and a.reason:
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
                headline = f"{ticker} {move} ({SESSION_WORD[a.session]})"
            one_line = a.reason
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
            story_id=story.id if story else a.story_id,
            alert_id=a.id,
            event_type=story.event_type if story is not None else None,
            tier=a.tier,
            move_pct=a.move_pct,
            priority=a.priority,
        )

    @staticmethod
    def as_lines(digest: Digest) -> Sequence[str]:
        """Plain text lines (terminal feed and logs)."""
        out = []
        for it in digest.items:
            flag = " (unconfirmed)" if it.unconfirmed else ""
            out.append(f"{it.ticker}: {it.headline}{flag} - {it.one_line}")
        return out
