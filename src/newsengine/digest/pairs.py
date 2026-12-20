"""O-64(c,d) pairs only within a list already selected for display."""

from collections.abc import Callable

from newsengine.cluster.deals import company_ids, deal_numbers, deal_side
from newsengine.cluster.guards import fiscal_periods
from newsengine.config import Settings
from newsengine.digest.metrics import complementary, reported_metric
from newsengine.models import Article, DigestItem, PairedDigestItem
from newsengine.taxonomy import EventType


def _pair_key(
    item: DigestItem, names: dict[str, str], article_for_url: Callable[[str], Article | None] | None
) -> tuple[tuple[str, ...], bool] | None:
    """Return the subject and side (EPS vs revenue or passive vs active)."""
    role = item.event_type
    if not item.url or isinstance(item, PairedDigestItem) or not item.story_id:
        return None
    if role is EventType.EARNINGS:
        metric, direction, issuer = reported_metric(item.headline)
        if not metric or (issuer and names.get(issuer) != item.ticker):
            return None
        periods = sorted(fiscal_periods(item.headline))
        return (item.ticker, role, direction, *periods), metric == "eps"
    if role not in (EventType.MA_ACQUIRER, EventType.TAKEOVER_TARGET) or not article_for_url:
        return None
    side = deal_side(item.headline, item.ticker, role, names)
    if side is None:
        return None
    # Never fetch a missing snippet or infer price agreement from a different article.
    article = article_for_url(item.url)
    if article is None or article.title != item.headline:
        return None
    terms = deal_numbers(item.headline, article.snippet)
    if terms is None:
        return None
    other, passive = side
    return (item.ticker, role, other, *terms), passive


def _compatible(first: DigestItem, second: DigestItem, tolerance: float) -> bool:
    if first.event_type is not EventType.EARNINGS:
        return True
    return complementary(first.headline, second.headline, tolerance)


def pair_items(
    items: list[DigestItem], cfg: Settings, article_for_url: Callable[[str], Article | None] | None
) -> list[DigestItem]:
    """Keep the first row's position and primary link. Ambiguous groups stay separate."""
    if len(items) < 2:
        return items
    names = company_ids({t.symbol: [t.company, *t.aliases] for t in cfg.tickers})
    groups: dict[tuple[str, ...], list[tuple[int, bool]]] = {}
    for index, item in enumerate(items):
        key = _pair_key(item, names, article_for_url)
        if key is not None:
            subject, side = key
            groups.setdefault(subject, []).append((index, side))
    result = list(items)
    paired = set()
    for candidates in groups.values():
        if len(candidates) != 2:
            continue
        (i, left), (j, right) = candidates
        first, second = items[i], items[j]
        if left == right or not _compatible(first, second, cfg.clustering.money_tolerance):
            continue
        headline = first.headline
        if first.event_type is EventType.EARNINGS:
            headline = f"{headline} / {second.headline}"
        result[i] = PairedDigestItem.model_validate(
            {
                **first.model_dump(),
                "urls": (first.url, second.url),
                "moves_pct": (first.move_pct, second.move_pct),
                "headline": headline,
                "one_line": f"{first.one_line} / {second.one_line}",
                "unconfirmed": first.unconfirmed or second.unconfirmed,
            }
        )
        paired.add(j)
    return [row for i, row in enumerate(result) if i not in paired]
