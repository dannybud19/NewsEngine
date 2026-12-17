"""Normalise provider news into stored articles (ARCH 9.1) [O-17 layer 1, O-32, research 04 s3].

- ``canonical_url``: lower-case host, drop ``www.``/``m.``/``amp.``, force https, drop the
  fragment, tracking params and AMP forms, sort params, strip the trailing slash.
  ``url_key = sha1(canonical_url)``.
- ``normalise_title``: NFKC, strip wire prefixes, datelines, outlet suffixes and ticker tags,
  lower-case; returns flags (update, correction, exclusive).
- ``parse_ts``: every provider time format to UTC.
- ``to_article``: one ``NewsItem`` to an ``Article``. Timestamps more than 5 min in the future
  are rejected and logged, never clamped [O-32]. Only headline, snippet (<= 400 chars), URL,
  outlet and timestamps are kept: no article body is ever stored [O-32].
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import Article, NewsItem, provider_key, sha1_hex, title_key_for, url_key_for
from newsengine.taxonomy import PRIMARY_CONFIDENCE, EventType

log = get_logger(__name__)

SNIPPET_MAX = 400
ONE_LINE_MAX = 200
MAX_FUTURE = timedelta(minutes=5)  # O-32
MAX_FIRST_SIGHT_AGE = timedelta(hours=72)  # research 04 s8: older on first sight -> seen_at

# research 04 section 3.1, step 5 (kept here as the default list)
TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "guccounter",
        "guce_referrer",
        "guce_referrer_sig",
        ".tsrc",
        "ncid",
        "cmpid",
        "cmp",
        "ref",
        "ref_src",
        "src",
        "soc_src",
        "soc_trk",
        "yptr",
        "taid",
        "smid",
        "sr_share",
        "ito",
        "__twitter_impression",
        "ocid",
        "partner",
        "siteid",
        "feedname",
        "feedtype",
        "rss",
        "amp",
    }
)
_HOST_PREFIXES = ("www.", "m.", "amp.")


def _is_tracking(name: str) -> bool:
    low = name.lower()
    return low.startswith("utm_") or low in TRACKING_PARAMS


def canonical_url(url: str) -> str:
    """Canonical form used for exact dedupe. Pure string work, no network."""
    raw = url.strip()
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    changed = True
    while changed:
        changed = False
        for prefix in _HOST_PREFIXES:
            if host.startswith(prefix) and host.count(".") >= 2:
                host = host[len(prefix) :]
                changed = True
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    path = quote(unquote(parts.path), safe="/:@!$&'()*+,;=-._~%")
    # AMP path forms: trailing /amp or /amp/
    path = re.sub(r"/amp/?$", "", path, flags=re.IGNORECASE)
    path = path.rstrip("/")
    params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if v != "" and not _is_tracking(k)
    ]
    params = [(k, v) for k, v in params if not (k == "outputType" and v.lower() == "amp")]
    params.sort()
    query = urlencode(params)
    return urlunsplit(("https", host, path, query, ""))


def url_key(url: str) -> str:
    return url_key_for(canonical_url(url))


def url_host(url: str) -> str:
    """Host of the canonical URL (``www.``/``m.``/``amp.`` removed)."""
    return urlsplit(canonical_url(url)).hostname or ""


# ------------------------------------------------------------------ titles


@dataclass(frozen=True)
class TitleFlags:
    is_update: bool = False
    is_correction: bool = False
    is_exclusive: bool = False

    def as_list(self) -> list[str]:
        out = []
        if self.is_update:
            out.append("update")
        if self.is_correction:
            out.append("correction")
        if self.is_exclusive:
            out.append("exclusive")
        return out


_PREFIX = re.compile(
    r"^\s*(?P<tag>UPDATE|CORRECTED|CORRECTION|REFILE|EXCLUSIVE|BREAKINGVIEWS|WRAPUP|BRIEF|RPT"
    r"|INSIGHT|ANALYSIS|FACTBOX|EXPLAINER|BUZZ)(?:\s*\d+)?\s*[-:]\s*",
    re.IGNORECASE,
)
# "SAN FRANCISCO (Reuters) -", "SANTA CLARA, Calif. (AP) --": an upper-case city, an
# optional state abbreviation, then the wire in brackets.
_DATELINE_CITY = r"^\s*(?:[A-Z][A-Z.' ]{1,30}(?:,\s*[A-Z][A-Za-z.]{1,10})?\s)?"
_DATELINE = re.compile(_DATELINE_CITY + r"\((?:Reuters|AP|Bloomberg|AFP)\)\s*[-\u2013\u2014]+\s*")
_TICKER_TAG = re.compile(
    r"\(\s*(?:NASDAQ|NYSE|NYSEARCA|NYSEAMERICAN|AMEX|OTC|TSX|LSE)\s*:\s*[A-Z.]{1,6}\s*\)",
    re.IGNORECASE,
)
_CASHTAG = re.compile(r"(?<![\w$])\$[A-Za-z]{1,5}(?:\.[A-Za-z])?\b")
# Outlet suffixes like " - Yahoo Finance" or " | Reuters". Only known outlet names are
# stripped, so a title such as "Nvidia - the chip that ate the world" keeps its tail.
_SUFFIX_NAMES = (
    "yahoo finance",
    "yahoo news",
    "yahoo",
    "reuters",
    "bloomberg",
    "bloomberg.com",
    "cnbc",
    "marketwatch",
    "barron's",
    "the wall street journal",
    "wsj",
    "financial times",
    "ft.com",
    "the motley fool",
    "motley fool",
    "seeking alpha",
    "investing.com",
    "investopedia",
    "business insider",
    "fortune",
    "techcrunch",
    "the verge",
    "ap news",
    "associated press",
    "benzinga",
    "zacks",
    "zacks.com",
    "nasdaq",
    "msn",
    "tipranks",
    "investorplace",
)
_SUFFIX = re.compile(
    r"\s+[-|\u2013\u2014]\s+(?:" + "|".join(re.escape(n) for n in _SUFFIX_NAMES) + r")\s*$",
    re.IGNORECASE,
)
_WS = re.compile(r"\s+")


def clean_title(title: str) -> str:
    """Display form: NFKC and collapsed whitespace only."""
    return _WS.sub(" ", unicodedata.normalize("NFKC", title)).strip()


def normalise_title(title: str) -> tuple[str, TitleFlags]:
    """``(title_norm, flags)``; title_norm is the key and similarity form (research 04 s3.2)."""
    t = clean_title(title)
    is_update = is_correction = is_exclusive = False
    while True:
        m = _PREFIX.match(t)
        if m is None:
            break
        tag = m.group("tag").upper()
        is_update |= tag in ("UPDATE", "WRAPUP")
        is_correction |= tag in ("CORRECTED", "CORRECTION")
        is_exclusive |= tag == "EXCLUSIVE"
        t = t[m.end() :]
    t = _DATELINE.sub("", t)
    while True:
        stripped = _SUFFIX.sub("", t)
        if stripped == t:
            break
        t = stripped
    t = _TICKER_TAG.sub(" ", t)
    t = _CASHTAG.sub(" ", t)
    t = _WS.sub(" ", t).strip().lower()
    return t, TitleFlags(is_update, is_correction, is_exclusive)


def title_key(outlet_id: str, title_norm: str, d: date) -> str:
    return title_key_for(outlet_id, title_norm, d)


# Wire credit at the start of a snippet ("WASHINGTON (AP) -- ...") marks a syndicated copy
# whose original publisher is the wire, not the local site carrying it.
_CREDIT = re.compile(_DATELINE_CITY + r"\((AP|Reuters)\)\s*[-\u2013\u2014]+")
_CREDIT_OUTLET = {"ap": "ap", "reuters": "reuters"}


def wire_credit(text: str | None) -> str | None:
    """Outlet id of a wire credited at the start of ``text`` (dateline), else None."""
    if not text:
        return None
    m = _CREDIT.match(text)
    return _CREDIT_OUTLET.get(m.group(1).lower()) if m else None


def trim_snippet(text: str | None, limit: int = SNIPPET_MAX) -> str | None:
    """Plain text, whitespace collapsed, at most ``limit`` chars (cut on a word boundary)."""
    if not text:
        return None
    t = re.sub(r"<[^>]+>", " ", text)
    t = _WS.sub(" ", unicodedata.normalize("NFKC", t)).strip()
    if not t:
        return None
    if len(t) <= limit:
        return t
    cut = t[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip() + "\u2026"


# ------------------------------------------------------------------ timestamps

_AV = re.compile(r"^\d{8}T\d{4}(\d{2})?$")


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_ts(value: str | int | float | datetime, fmt_hint: str | None = None) -> datetime:
    """Parse a provider timestamp to tz-aware UTC.

    Hints: ``unix`` (seconds, ms detected), ``rfc3339``, ``rfc822``, ``av`` (Alpha Vantage
    ``YYYYMMDDTHHMMSS``, UTC). Without a hint the format is detected. Naive values are taken
    as UTC (every provider we use documents UTC). Raises ``ValueError`` when unparseable.
    """
    if isinstance(value, datetime):
        return _aware(value)
    if fmt_hint == "unix" or isinstance(value, int | float):
        n = float(value)
        if n > 1e11:  # milliseconds
            n /= 1000.0
        return datetime.fromtimestamp(n, tz=UTC)
    text = str(value).strip()
    if not text:
        raise ValueError("empty timestamp")
    if fmt_hint == "av" or _AV.match(text):
        fmt = "%Y%m%dT%H%M%S" if len(text) == 15 else "%Y%m%dT%H%M"
        return datetime.strptime(text, fmt).replace(tzinfo=UTC)
    if text.isdigit():
        return parse_ts(int(text), "unix")
    if fmt_hint == "rfc822" or (text[:3].isalpha() and "," in text[:5]):
        try:
            return _aware(parsedate_to_datetime(text))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"bad RFC 822 timestamp {text!r}") from exc
    try:
        return _aware(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        try:
            return _aware(parsedate_to_datetime(text))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unparseable timestamp {text!r}") from exc


# ------------------------------------------------------------------ article


def _provider_id(item: NewsItem, key: str) -> str:
    pid = item.provider_id if item.provider_id else key[:16]
    return provider_key(item.provider, pid)


def to_article(item: NewsItem, clock: Clock, outlet_id: str | None = None) -> Article | None:
    """Normalise one provider item. Returns None (and logs) when the item must be rejected.

    ``outlet_id`` defaults to :func:`news.outlets.outlet_id_for` (imported lazily to keep the
    module graph flat).
    """
    now = clock.now()
    if item.published_at > now + MAX_FUTURE:
        log.warning(
            "news.future_timestamp",
            provider=item.provider,
            url=item.url,
            published_at=item.published_at.isoformat(),
            now=now.isoformat(),
        )
        return None
    if not item.headline.strip() or not item.url.strip():
        log.info("news.rejected", provider=item.provider, reason="empty headline or url")
        return None
    seen_at = item.first_seen_at
    published_at = item.published_at
    if seen_at - published_at > MAX_FIRST_SIGHT_AGE:
        published_at = seen_at  # research 04 s8: implausibly old on first sight
    canon = canonical_url(item.url)
    key = url_key_for(canon)
    if outlet_id is None:
        from newsengine.news.outlets import outlet_id_for

        outlet_id = outlet_id_for(item)
    title = clean_title(item.headline)
    title_norm, flags = normalise_title(title)
    snippet = trim_snippet(item.snippet)
    flag_list = flags.as_list()
    credit = wire_credit(item.snippet) or wire_credit(item.headline)
    if credit is not None and credit != outlet_id:
        flag_list.append(f"credit:{credit}")
    event_type = item.extra.get("event_type")
    return Article(
        id=key,
        canonical_url=canon,
        provider_ids=[_provider_id(item, key)],
        outlet_id=outlet_id,
        source_kind=item.source_kind,
        title=title,
        title_norm=title_norm,
        flags=flag_list,
        snippet=snippet,
        one_line=title if len(title) <= ONE_LINE_MAX else title[: ONE_LINE_MAX - 1] + "\u2026",
        published_at=published_at,
        seen_at=seen_at,
        tickers=sorted({t.upper() for t in item.tickers}),
        event_type=EventType(event_type) if event_type else None,
        type_confidence=PRIMARY_CONFIDENCE if event_type else None,
        content_hash=sha1_hex(f"{title}\n{snippet or ''}"),
        raw=None,  # no article text, ever [O-32]
    )
