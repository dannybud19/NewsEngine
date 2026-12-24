"""SEC EDGAR filings: 8-K and Form 4 for the watched CIKs (primary, always polled) [O-34, O-45].

- ``GET https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&...&output=atom``
  and the same with ``type=4``: one call each covers every company; entries are filtered
  locally to the watched CIKs. 8-K item codes come from the entry summary
  (``Item 2.02: Results of Operations ...``); when the summary has none they are looked up in
  ``https://data.sec.gov/submissions/CIK##########.json`` (``filings.recent.items``).
- After a gap (``get_gap``) every watched company's own submissions JSON is read instead: the
  market-wide feed holds only the newest 100 filings, so a busy evening pushes a 16:05 ET 8-K
  out of it. The two paths give the same filing different links; the accession number is the
  ``provider_id`` in both, and exact dedupe matches on it [O-87].
- SEC has served ``acceptanceDateTime`` hours late for whole companies (edgartools GH #1501).
  A filing we can already read cannot be from the future, so such a time becomes "now"
  instead of being rejected.
- 8-K items map through ``taxonomy.EIGHT_K_ITEM_MAP`` (the most severe item wins) into
  ``NewsItem.extra["event_type"]``; Form 4 is ``INSIDER``. ``source_kind="filing"``.
- SEC requires a declared ``User-Agent`` (name and email) and asks for
  ``Accept-Encoding: gzip, deflate``; the limit is 10 requests/s. The adapter acquires its
  limiter (``providers.news.limits.edgar``, set well under that) once per HTTP request: one
  poll is two ``getcurrent`` calls plus a ``submissions`` call per filing without item codes,
  so counting per poll would undercount [O-60(b)]. Amendments (8-K/A, 4/A) are kept with
  their base form's event type and ``extra["amendment"] = True``. Without ``SEC_USER_AGENT``
  the adapter is disabled (logged once) and never sends a request. The recorder scrubs the
  header [O-45].
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import NewsItem
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.news._feeds import FeedEntry, parse_feed
from newsengine.providers.parsing import parse_ts
from newsengine.reliability.errors import BadData
from newsengine.taxonomy import (
    EIGHT_K_ITEM_MAP,
    FORM_TYPE_MAP,
    SPEC,
    EventType,
    SourceKind,
    event_type_for_8k_item,
)
from newsengine.wording import eight_k_headline

log = get_logger(__name__)

GETCURRENT_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FORMS = ("8-K", "4")
MAX_REQ_PER_S = 10  # SEC fair-access limit

_TITLE = re.compile(r"^(?P<form>[^ ]+) - (?P<name>.+?) \((?P<cik>\d{1,10})\) \((?P<role>[^)]+)\)")
_ITEM = re.compile(r"Item\s+(\d{1,2}\.\d{2})", re.IGNORECASE)
_ACCESSION = re.compile(r"accession-number=([\d-]+)|(\d{10}-\d{2}-\d{6})")


def pad_cik(cik: str | int) -> str:
    return str(int(str(cik))).zfill(10)


def base_form(form: str) -> tuple[str, bool]:
    """``"4/A"`` -> ``("4", True)``; amendments keep their base form's mapping [review #15]."""
    f = form.strip().upper()
    return (f[:-2], True) if f.endswith("/A") else (f, False)


def event_type_for_items(items: Sequence[str]) -> EventType:
    """The most severe mapped item wins (2.02 + 9.01 -> EARNINGS)."""
    mapped = [EIGHT_K_ITEM_MAP[i] for i in items if i in EIGHT_K_ITEM_MAP]
    if not mapped:
        return event_type_for_8k_item(items[0]) if items else EventType.OTHER
    return max(mapped, key=lambda t: SPEC[t].severity)


def _headline(company: str, form: str, items: Sequence[str]) -> str:
    base, amendment = base_form(form)
    if base == "8-K":
        return eight_k_headline(company, items, amendment=amendment)
    return f"{company} Form {form}: insider transaction{' amendment' if amendment else ''} filed"


def disabled_reason(user_agent: str | None) -> str | None:
    contact = (user_agent or "").strip().lower()
    if not contact:
        return "SEC_USER_AGENT is not set. Supply a name and email."
    if "your-email@example.com" in contact or "your-name" in contact.split():
        return "Replace the SEC_USER_AGENT placeholder with a name and email."
    return None


class EdgarFilings:
    name = "edgar"

    def __init__(
        self,
        client: httpx.AsyncClient,
        user_agent: str | None,
        ciks: Mapping[str, str],
        *,
        clock: Clock,
        forms: Sequence[str] = FORMS,
        limiter: AbstractAsyncContextManager[Any] | None = None,
    ) -> None:
        self._client = client
        # One token per outbound HTTP request, never per poll [O-60(b)]. A request hook, not
        # a wrapper around fetch(): httpx runs it for every hop of a redirect as well.
        self.limiter = limiter
        if limiter is not None:
            client.event_hooks["request"] = [*client.event_hooks["request"], self._take_token]
        self.disabled_reason = disabled_reason(user_agent)
        self._ua = None if self.disabled_reason else (user_agent or "").strip()
        self._clock = clock
        self.forms = tuple(forms)
        self._ticker_by_cik = {pad_cik(c): t.upper() for t, c in ciks.items() if c}
        self._items_cache: dict[str, list[str]] = {}
        if self._ua is None:
            log.warning(
                "edgar.disabled",
                reason=self.disabled_reason,
            )
            self.capabilities: frozenset[Capability] = frozenset()
        else:
            self.capabilities = frozenset({Capability.NEWS, Capability.FILINGS})

    @property
    def enabled(self) -> bool:
        return self._ua is not None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _take_token(self, request: httpx.Request) -> None:
        del request
        assert self.limiter is not None
        async with self.limiter:
            pass

    def _headers(self) -> dict[str, str]:
        assert self._ua is not None
        return {"User-Agent": self._ua, "Accept-Encoding": "gzip, deflate"}

    # ------------------------------------------------------------ requests
    async def _getcurrent(self, form: str) -> list[FeedEntry]:
        resp = await fetch(
            self._client,
            GETCURRENT_URL,
            params={
                "action": "getcurrent",
                "type": form,
                "company": "",
                "dateb": "",
                "owner": "include",
                "start": "0",
                "count": "100",
                "output": "atom",
            },
            headers=self._headers(),
            now=self._clock.now(),
        )
        return list(parse_feed(resp.content))

    async def submissions(self, cik: str) -> dict[str, Any]:
        resp = await fetch(
            self._client,
            SUBMISSIONS_URL.format(cik=pad_cik(cik)),
            headers=self._headers(),
            now=self._clock.now(),
        )
        try:
            data = resp.json()
        except ValueError as exc:
            raise BadData(f"edgar submissions: bad JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise BadData("edgar submissions: expected an object")
        return data

    async def _items_for(self, cik: str, accession: str) -> list[str]:
        if accession in self._items_cache:
            return self._items_cache[accession]
        data = await self.submissions(cik)
        recent = (data.get("filings") or {}).get("recent") or {}
        accs = recent.get("accessionNumber") or []
        items = recent.get("items") or []
        for acc, its in zip(accs, items, strict=False):
            codes = [c.strip() for c in str(its or "").split(",") if c.strip()]
            self._items_cache[acc] = codes
        return self._items_cache.get(accession, [])

    # ------------------------------------------------------------ parsing
    async def _to_item(self, entry: FeedEntry, form_query: str) -> NewsItem | None:
        m = _TITLE.match(entry.title)
        if m is None:
            return None
        cik = pad_cik(m.group("cik"))
        ticker = self._ticker_by_cik.get(cik)
        if ticker is None:
            return None  # another company (or the reporting insider's own entry)
        form = m.group("form").upper()
        base, amendment = base_form(form)
        if base != base_form(form_query)[0]:
            return None
        acc_match = _ACCESSION.search(entry.guid or "") or _ACCESSION.search(entry.link)
        accession = next((g for g in acc_match.groups() if g), None) if acc_match else None
        now = self._clock.now()
        published = min(entry.published or now, now)
        name = m.group("name")
        extra: dict[str, Any] = {"form": form, "cik": cik, "amendment": amendment}
        items: list[str] = []
        if accession:
            extra["accession"] = accession
        if base == "8-K":
            items = _ITEM.findall(entry.summary or "")
            if not items and accession:
                items = await self._items_for(cik, accession)
            event = event_type_for_items(items)
            extra["items"] = items
        else:
            event = FORM_TYPE_MAP.get(base, EventType.OTHER)
        extra["event_type"] = event.value
        return NewsItem(
            provider=self.name,
            provider_id=accession or entry.guid or entry.link,
            url=entry.link,
            headline=_headline(name, form, items),
            snippet=None,
            outlet_label="SEC",
            published_at=published,
            first_seen_at=now,
            tickers=(ticker,),
            source_kind=SourceKind.FILING,
            extra=extra,
        )

    # ------------------------------------------------------------ API
    async def get_news(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        if self._ua is None:
            log.warning("edgar.skipped", reason=self.disabled_reason)
            return []
        wanted = {t.upper() for t in tickers}
        out: list[NewsItem] = []
        seen: set[str] = set()
        for form in self.forms:
            for entry in await self._getcurrent(form):
                item = await self._to_item(entry, form)
                if item is None or item.tickers[0] not in wanted:
                    continue
                if item.published_at < since or (until and item.published_at > until):
                    continue
                key = item.provider_id or item.url
                if key in seen:
                    continue
                seen.add(key)
                out.append(item)
        return out

    async def get_gap(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        """Everything the watched companies filed in the window, one request per company."""
        out: list[NewsItem] = []
        for ticker in tickers:
            out.extend(await self.filings_since(ticker, since, until))
        return out

    async def filings_since(
        self, ticker: str, since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        """8-K and Form 4 of one company from its submissions JSON."""
        if self._ua is None:
            return []
        cik = next((c for c, t in self._ticker_by_cik.items() if t == ticker.upper()), None)
        if cik is None:
            return []
        data = await self.submissions(cik)
        recent = (data.get("filings") or {}).get("recent") or {}
        name = str(data.get("name") or ticker)
        cols = ("accessionNumber", "acceptanceDateTime", "form", "items", "primaryDocument")
        rows = zip(*(recent.get(c) or [] for c in cols), strict=False)
        now = self._clock.now()
        out: list[NewsItem] = []
        for acc, accepted, form, items, doc in rows:
            base, amendment = base_form(str(form))
            if base not in self.forms:
                continue
            try:
                published = parse_ts(str(accepted))
            except ValueError:
                continue
            if published > now:
                published = until or now  # SEC's clock error, see the module docstring
            if published < since or (until is not None and published > until):
                continue
            codes = [c.strip() for c in str(items or "").split(",") if c.strip()]
            event = event_type_for_items(codes) if base == "8-K" else FORM_TYPE_MAP["4"]
            folder = acc.replace("-", "")
            url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{folder}/{doc}"
            out.append(
                NewsItem(
                    provider=self.name,
                    provider_id=acc,
                    url=url,
                    headline=_headline(name, str(form), codes),
                    outlet_label="SEC",
                    published_at=published,
                    first_seen_at=now,
                    tickers=(ticker.upper(),),
                    source_kind=SourceKind.FILING,
                    extra={
                        "form": form,
                        "amendment": amendment,
                        "cik": cik,
                        "accession": acc,
                        "items": codes,
                        "event_type": event.value,
                    },
                )
            )
        return out
