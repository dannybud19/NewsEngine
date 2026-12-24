"""O-64 differential. Run this module against main's src with --record PATH,
then against the checkout with --compare PATH. See the PR for exact commands.
The pytest cases also check delivery without requiring git history.
"""

import argparse
import asyncio
import json
import random
from datetime import timedelta
from itertools import combinations, permutations
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from newsengine.clock import FakeClock
from newsengine.config import TickerConfig
from newsengine.models import NewsItem
from newsengine.scoring.enrich import EnrichmentTrigger
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, engine_settings, make_engine
from tests.fakes.prices import et, quote
from tests.unit.cluster.helpers import make_article
from tests.unit.engine.test_digest_schedules import ACTIVE, PASSIVE, THIRD, ingest, utc
from tests.unit.engine.test_digest_schedules import EPS as REPORTED_EPS
from tests.unit.engine.test_digest_schedules import REVENUE as REPORTED_REVENUE
from tests.unit.engine.test_group_parity import poll_group
from tests.unit.engine.test_publication import durable, settings
from tests.unit.scoring.test_enrich import FakeEnricher, gnews

BUY = "Microsoft to acquire Nvidia"
SOFTBANK = "SoftBank to acquire Nvidia"
BERKSHIRE = "Berkshire Hathaway to acquire Apple"
ACTIVISION = "Microsoft to acquire Activision"
Q3 = "Nvidia Q3 earnings: "
BEAT = "Nvidia Q3 earnings beat estimates"
EPS = Q3 + "EPS $0.62"
REVENUE = BEAT + ", revenue $35 billion"
BID = "Microsoft to buy Nvidia for $40 billion"
OTHER_BID = "Apple to buy Nvidia for $70 billion"

# All ten A1 cases must still interrupt on a flat price. B4 exercises the
# same fallback with title-case terms and a descriptor on the object.
INTERRUPT = [
    (
        "NVDA",
        "SoftBank agrees to buy chipmaker Nvidia",
        "Chipmaker Nvidia to be bought by SoftBank",
    ),
    ("NVDA", SOFTBANK, "SoftBank agrees to buy chipmaker Nvidia in $1 trillion deal"),
    (
        "GOOGL",
        "Microsoft makes bid for Google parent Alphabet",
        "Microsoft bids for Google parent Alphabet in historic deal",
    ),
    ("NVDA", "Nvidia receives takeover approach", "Nvidia gets takeover approach, sources say"),
    ("NVDA", SOFTBANK, "Nvidia receives takeover approach, sources say"),
    ("NVDA", SOFTBANK, "SoftBank Group to acquire Nvidia"),
    ("NVDA", SOFTBANK, "Japan's SoftBank to buy Nvidia"),
    ("AAPL", BERKSHIRE, "Berkshire to acquire Apple"),
    ("AAPL", BERKSHIRE, "Warren Buffett to buy Apple"),
    ("AAPL", BERKSHIRE, "Buffett's Berkshire Hathaway to buy Apple for $3 trillion"),
    ("NVDA", BUY, "Microsoft To Acquire Nvidia For $40 Billion"),
    ("NVDA", BUY, "Microsoft to buy chipmaker Nvidia"),
    (
        "NVDA",
        "a consortium led by AMD to Buy Nvidia",
        "Nvidia to Be Acquired by a consortium led by AMD",
    ),
]

CHIPS = (
    "NVDA",
    "Microsoft to acquire Nvidia, AMD chips for AI servers",
    "Microsoft to buy Nvidia, Intel chips for data centers",
)
SPLIT = [
    ("MSFT", "Microsoft to buy Nvidia Chips", "Nvidia Chips to be acquired by Microsoft"),
    ("MSFT", "Microsoft to buy Intel Shares", "Intel Shares to be bought by Microsoft"),
    ("NVDA", EPS, Q3 + "insider stock sales hit $2 billion"),
    ("NVDA", EPS, Q3 + "cost of revenue was $14 billion"),
    ("NVDA", EPS, Q3 + "tax on sales was $2 billion"),
    ("NVDA", REVENUE, Q3 + "EPS $0.10 below expectations"),
    ("NVDA", "Nvidia Q3 earnings miss: EPS $0.40", REVENUE),
    (
        "MSFT",
        "Microsoft to acquire Snap",
        "Fintech startup Snap Finance to be acquired by Microsoft",
    ),
    ("NVDA", Q3 + "EPS came in at $0.81", EPS),
    ("NVDA", Q3 + "EPS reaches $0.81", EPS),
    ("NVDA", Q3 + "revenue came in at $35 billion", Q3 + "revenue $20 billion"),
    ("MSFT", ACTIVISION, "Activision Blizzard to be acquired by Microsoft"),
    ("NVDA", BID, OTHER_BID),
    ("NVDA", Q3 + "dividend $0.20 a share", REVENUE),
    ("NVDA", Q3 + "$2 billion revenue shortfall", EPS),
    ("NVDA", Q3 + "$0.05 EPS miss", REVENUE),
    ("NVDA", CHIPS[1], "Nvidia agrees to be acquired by Microsoft"),
    ("NVDA", CHIPS[2], "Nvidia agrees to be acquired by Microsoft"),
]

INTERVAL = ("NVDA", Q3 + "estimated EPS ranging from $0.72 to $0.85", Q3 + "EPS $0.72")
COMPARISONS = [
    ("NVDA", Q3 + "EPS $0.81 vs $0.62 last year", EPS),
    ("NVDA", Q3 + "EPS $0.81, revenue $35 billion", EPS + ", revenue $35 billion"),
]

# Explicit allowlist. Each value identifies the two parties or two labels.
MERGES = {
    ("NVDA", "Nvidia buys Run:ai", "Run:ai to be acquired by NVDA"): "Nvidia (NVDA) buys Run:ai",
    (
        "AMZN",
        "Amazon to buy Next for $15 a share",
        "Next to be acquired by AMZN",
    ): "Amazon (AMZN) buys Next",
    (
        "MSFT",
        ACTIVISION + " for $69 billion",
        "Activision agrees to be acquired by Microsoft",
    ): "Microsoft buys Activision",
    (
        "MSFT",
        ACTIVISION,
        "Activision agrees to be acquired by Microsoft",
    ): "Microsoft buys Activision without a published price",
    (
        "MSFT NVDA",
        BUY + " for $500 billion",
        "Nvidia agrees to be acquired by Microsoft",
    ): "Microsoft buys Nvidia",
    (
        "MSFT NVDA",
        BUY + " for $500 billion",
        "Nvidia agrees to be acquired by MSFT",
    ): "Microsoft (MSFT) buys Nvidia",
    (
        "MSFT GOOGL",
        "Microsoft to acquire Google for $2 trillion",
        "Alphabet agrees to be acquired by Microsoft",
    ): "Microsoft buys Alphabet (Google)",
    (
        "MSFT",
        "Microsoft buys Electronic Arts",
        "Electronic Arts to be bought by Microsoft",
    ): "Microsoft buys Electronic Arts, full name",
    (
        "NVDA",
        BEAT + ", EPS of $0.81, revenue tops forecasts",
        BEAT + ", revenue $35.1 billion",
    ): "EPS of $0.81 vs revenue $35.1 billion",
    ("NVDA", Q3 + "EPS $0.81", Q3 + "revenue of $35 billion"): "EPS vs revenue of",
    ("NVDA", Q3 + "$0.81 EPS", Q3 + "$35 billion in revenue"): "EPS vs in revenue",
    ("NVDA", Q3 + "EPS of $0.81", Q3 + "revenue $35 billion"): "EPS of vs revenue",
    (
        "NVDA",
        Q3 + "adjusted EPS $0.81",
        Q3 + "$35 billion revenue",
    ): "adjusted EPS $0.81 vs $35 billion revenue",
}

# Keep the original one-sided bids as ordinary-path cases. The same
# reports quoting the same figure on both sides still qualify.
ONE_SIDED = [p for p in MERGES if " for $" in p[1]]
for bid in ONE_SIDED:
    symbols, active, passive = bid
    matched = (symbols, active, passive + " for " + active.split(" for ")[1])
    MERGES[matched] = MERGES.pop(bid)

FALLBACK = (
    [
        ("MSFT", ACTIVISION, subject + " agrees to be acquired by Microsoft")
        for subject in ("Shares jump as Activision", "Videogame maker Activision", "activision")
    ]
    + [
        ("MSFT", ACTIVISION, "Sony says Activision to be acquired by Microsoft"),
        (
            "MSFT",
            "Microsoft to acquire TikTok",
            "TikTok rival Triller agrees to be acquired by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft to buy TikTok rival Triller",
            "TikTok rival Triller agrees to be acquired by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft buys Activision, the latest game studio to be acquired",
            "Activision agrees to be acquired by MSFT",
        ),
        (
            "MSFT",
            "Microsoft To Buy TikTok Rival Backed By SoftBank",
            "Microsoft To Buy Slack Rival Backed By Sequoia",
        ),
        (
            "MSFT",
            "Microsoft to acquire AI startup Perplexity",
            "AI startup Anthropic agrees to be acquired by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft to acquire AI startup Perplexity",
            "Perplexity agrees to be acquired by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft to acquire TikTok",
            "TikTok rival, Triller, to be acquired by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft to acquire Triller",
            "TikTok rival, Triller, to be acquired by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft to buy Call of Duty maker Activision",
            "Video game maker Activision to be bought by Microsoft",
        ),
        (
            "MSFT",
            "Microsoft to acquire Sony rival, Nintendo",
            "Nintendo to be acquired by Microsoft",
        ),
        ("NVDA", "Nvidia buys AMD chips", "AMD to be bought by NVDA"),
        (
            "NVDA",
            "Microsoft to acquire Nvidia chip supplier",
            "Microsoft to buy Nvidia chip supplier",
        ),
        (
            "NVDA",
            "Microsoft to acquire Nvidia, AMD shares",
            "Microsoft to buy Nvidia, Intel shares",
        ),
        (
            "NVDA",
            "Nvidia receives a $4 billion buyout offer from Microsoft for its networking division",
            "Nvidia receives $4B takeover bid from MSFT for its networking unit",
        ),
        ("MSFT", "Microsoft to acquire Snap", "Snap Finance to be acquired by Microsoft"),
        ("MSFT", ACTIVISION, "Activision to be acquired by Apple"),
        (
            "MSFT",
            ACTIVISION + " for $50 billion",
            "Activision to be acquired by Microsoft for $80 billion",
        ),
        (
            "MSFT",
            "Microsoft to buy X for $10 billion as revenue grows",
            "Microsoft to buy X for $20 billion",
        ),
        ("NVDA", BEAT + " as EPS climbs to $0.81 on sales growth", EPS),
        ("NVDA", BEAT + " as strong sales drive $0.81 EPS", EPS),
        ("NVDA", BEAT + " as revenue growth lifts earnings to $0.81 a share", EPS),
        ("NVDA", Q3 + "EPS ranges from $0.72 to $0.85", Q3 + "EPS $0.72"),
        ("NVDA", Q3 + "EPS $0.81", "Nvidia Q4 earnings: revenue $35 billion"),
        ("NVDA", Q3 + "settlement charge $1 billion", REVENUE),
        ("NVDA", Q3 + "EPS $0.81 and revenue $20 billion", REVENUE),
        ("NVDA", Q3 + "EPS $0.81", Q3 + "sales beat by $2 billion"),
        ("NVDA", Q3 + "EPS $0.81", Q3 + "revenue growth funds $2 billion buyback"),
    ]
    + [
        pair
        for terms in (
            "for as much as $2 billion",
            "in a definitive agreement",
            "in house cash reserves",
        )
        for pair in (
            ("GOOGL", "Alphabet to buy Via", f"Alphabet to acquire Uber rival Via {terms}"),
            ("MSFT", f"Microsoft to buy Uber rival Via {terms}", "Via to be acquired by Microsoft"),
        )
    ]
)

BYSTANDERS = [
    "Nvidia rival AMD agrees to be acquired by Microsoft",
    "Microsoft to buy Nvidia competitor, AMD",
    "Microsoft to acquire a rival of Nvidia",
    "Rival of Nvidia agrees to be acquired by Microsoft",
    "Microsoft to acquire AMD, a rival of Nvidia",
    "AMD, backed by Nvidia, agrees to be acquired by Microsoft",
    "Microsoft to acquire Nvidia-backed CoreWeave",
    "Microsoft to buy AI startup backed by Nvidia",
    "Microsoft to buy AMD after Nvidia retreats",
    "Microsoft to buy Nvidia chip supplier",
    "Microsoft to buy NVDA's rival",
    "Microsoft to buy Jensen Huang",
    "Nvidia receives a $40 chip offer from Microsoft",
    "Microsoft to acquire AMD from Nvidia",
    "Microsoft to acquire AMD from rival Nvidia",
    "Microsoft to acquire AMD, beating rival Nvidia",
    "AMD to be acquired by Nvidia rival Microsoft",
]
QUALIFIED = (
    [
        ("NVDA", Q3 + template.format(figure), Q3 + other)
        for figure, other in (
            ("EPS $0.72", "revenue $35 billion"),
            ("$0.72 EPS", "revenue $35 billion"),
            ("revenue $35 billion", "EPS $0.62"),
            ("$35 billion in revenue", "EPS $0.62"),
        )
        for template in (
            "Wall Street expects {}",
            "year-ago {}",
            "forecast {}",
            "analysts estimate {}",
            "expected {}",
            "{} last year",
            "{} forecast",
            "{}, according to analyst estimates",
            "{} below expectations",
            "{} in prior quarter",
        )
    ]
    + [
        ("NVDA", qualifier + " Q3 earnings: " + figure, Q3 + other)
        for qualifier in ("Year-ago", "Expected", "Forecast", "Consensus")
        for figure, other in (
            ("EPS $0.25", "revenue $35 billion"),
            ("revenue $35 billion", "EPS $0.62"),
        )
    ]
    + [
        ("NVDA", Q3 + phrase, EPS)
        for phrase in (
            "insiders disclose $2 million in sales",
            "shortfall of $2 billion in sales",
            "executives report $2 billion in share sales",
            "insiders report $2 million in stock sales",
            "$2 billion in sales below estimates",
            "shortfall of $2 billion in revenue",
            "loss on $2 billion revenue",
        )
    ]
    + [
        ("NVDA", "Nvidia Q3 earnings " + phrase + ", EPS $0.62", REVENUE)
        for phrase in ("fall short of estimates", "come in below estimates", "miss estimates")
    ]
    + [
        ("NVDA", Q3 + "year-ago EPS $0.25", Q3 + "revenue $35 billion"),
        ("NVDA", EPS, REVENUE),
        ("NVDA", BEAT + ", EPS $0.81", Q3 + "revenue $35 billion"),
        ("NVDA", BEAT + " as EPS climbs to $0.81 on sales growth", REVENUE),
        ("NVDA", BEAT + " as strong sales drive $0.81 EPS", REVENUE),
        ("NVDA", BEAT + " as revenue growth lifts earnings to $0.81 a share", REVENUE),
        ("NVDA", Q3 + "total revenue was $35 billion", EPS),
        ("NVDA", Q3 + "EPS $0.81 for the quarter", Q3 + "revenue $35 billion"),
        ("NVDA", Q3 + "EPS $0.81, revenue misses estimates", Q3 + "revenue $35 billion"),
    ]
)


SINGLE = [
    ("NVDA", "Consortium to buy Nvidia", "Nvidia to be acquired by Consortium"),
    ("NVDA", "Consortium to Buy Nvidia", "Nvidia to Be Acquired by Consortium"),
    ("MSFT", "Microsoft to buy GPUs", "GPUs to be bought by Microsoft"),
    ("MSFT", "Microsoft to Buy Shares", "Shares to Be Bought by Microsoft"),
    ("MSFT", "Microsoft to buy Chipmaker", "Chipmaker to be bought by Microsoft"),
    ("AAPL", "Apple to buy Stake", "Stake to be bought by Apple"),
    ("AMZN", "Amazon to acquire Warehouses", "Warehouses to be acquired by Amazon"),
]

AMBIGUOUS = (
    [
        ("NVDA", f"{buyer} to Buy Nvidia", f"Nvidia to Be Acquired by {buyer}")
        for buyer in ("A Consortium Led By Intel", "Intel Group")
    ]
    + [
        ("MSFT", f"Microsoft to buy {target}", f"{target} to be bought by Microsoft")
        for target in (
            "shares",
            "activision",
            *(
                f"{name} {item}"
                for name in ("AMD", "Nvidia")
                for item in ("GPUs", "Shares", "Stake", "Unit")
            ),
        )
    ]
    + [
        ("MSFT", f"Microsoft to buy AMD {item}", f"Nvidia {item} to be bought by Microsoft")
        for item in ("GPUs", "shares", "stake", "unit")
    ]
)

DEALS = [pair for pair in MERGES if "earnings" not in pair[1]] + SINGLE + ONE_SIDED
CONFLICTS = [
    (
        symbols,
        active if "$" in active else active + " for $40 billion",
        passive.split(" for $")[0] + " for $70 billion",
    )
    for symbols, active, passive in DEALS
]
OFFERS = (
    "Intel leads a $40 billion offer for Nvidia.",
    "AMD leads a $70 billion offer for Nvidia.",
)
SNIPPETS = [(pair, OFFERS) for pair in DEALS]
SNIPPETS.extend(
    (
        SINGLE[0],
        (
            f"Intel leads a {prefix}40 billion offer and holds {prefix}70 billion in cash.",
            f"AMD leads a {prefix}70 billion offer after a {prefix}40 billion bid.",
        ),
    )
    for prefix in ("$", "USD ", "")
)
SNIPPETS.extend(
    (
        ("NVDA", "Microsoft to Buy Nvidia", "Nvidia to Be Acquired by Microsoft"),
        tuple(f"The offer is {currency}{amount}." for amount in amounts),
    )
    for currency in ("USD ", "US$", "$", "EUR ", "€", "£", "")
    for amounts in (
        ("45 billion", "63 billion"),
        ("45bn", "63bn"),
        ("45B", "63B"),
        ("45.5 billion", "45.6 billion"),
        ("45 million", "45 billion"),
        ("45m", "45bn"),
        ("45B", "45T"),
        ("45 billion euros", "63 billion euros"),
        ("45 billion pounds", "63 billion pounds"),
    )
)

OFFER_PAIR = ("NVDA", "Microsoft to Buy Nvidia", "Nvidia to Be Acquired by Microsoft")
SNIPPETS.extend(
    (OFFER_PAIR, (left, right))
    for left, right in (
        ("The offer is 90% of net asset value.", "The offer is 110% of net asset value."),
        ("The offer is 90% of net asset value.", "The offer is 90% of book value."),
        ("Shares rose 5%.", "Shares rose 5 percent."),
        ("Shares rose 2.5 percent.", "Shares rose 2.6 percent."),
        ("Shares rose 5%.", "Expected to close in 2027."),
    )
)
SNIPPETS.extend(
    (
        OFFER_PAIR,
        (f"The offer went from {terms} to a higher amount.", f"The offer went to {terms}."),
    )
    for terms in (
        "$45 million of cash plus $10 million in stock",
        "$45.50 cash plus $10.25 in stock",
        "45,000 euros plus 10,000 shares",
        "90% of net asset value plus $10 million",
    )
)
for variants in (
    ("U.S. $45 billion", "U.K. $45 billion", "$45 billion"),
    ("45 dollars per share", "45 U.S. dollars per share", "45 Canadian dollars per share"),
    (
        "USD 45 billion",
        "EUR 45 billion",
        "US$45 billion",
        "$45 billion",
        "45 billion",
        "C$45 billion",
        "£45 billion",
        "€45 billion",
    ),
    (
        "$45 per share",
        "45 cents per share",
        "$45 a share",
        "$45/share",
        "$45 per unit",
        "$45",
        "$45 per ADS",
        "$45 per preferred share",
    ),
    (
        "45 dollars",
        "45 cents",
        "45 euros",
        "45 pounds",
        "45 pence",
        "45 yen",
        "45 shares",
        "45 units",
    ),
    ("$45 billion", "$45bn", "$45B", "$45.0 billion", "$45 million", "$45 trillion"),
    ("$45 a share", "$45 per share", "$45-a-share", "$45 per common share", "$45 each"),
):
    SNIPPETS.extend(
        (OFFER_PAIR, (f"The offer is {left}.", f"The offer is {right}."))
        for left, right in combinations(variants, 2)
    )
SNIPPETS.extend(
    (OFFER_PAIR, ("Expected to close in 2027.", text))
    for text in (
        "Regulators in 3 countries.",
        "Bid of 2027.",
        "Offer is $2027.",
        "Bid in 2027 dollars.",
    )
)


def conflicting_terms():
    for n in range(40, 65):
        for left, right in [
            ("USD", "EUR"),
            ("GBP", "CAD"),
            ("US$", "A$"),
            ("JPY", "CNY"),
            ("INR", "CHF"),
        ]:
            yield (f"Offer in {left}: {n} billion", f"Offer in {right}: {n} billion")
        for unit in ("ADS", "unit", "bond", "warrant", "preferred share"):
            yield (f"${n} for each share", f"${n} for each {unit}")
        for basis in ("market value", "net assets", "closing price", "NAV", "opening price"):
            yield (f"{n}% premium to book value", f"{n}% premium to {basis}")
        for suffix in ("for debt", "for cash", "for stock", "for shares", "for fees"):
            yield (f"${n} billion", f"${n} billion and ${n} billion {suffix}")


def deal_sequence(seed):
    """A separate generator using reviewer A's seed range and snippet examples."""
    rng = random.Random(seed)
    symbols, active, passive = rng.choice(
        [
            OFFER_PAIR,
            ("MSFT", ACTIVISION, "Activision agrees to be acquired by Microsoft"),
            ("NVDA", BUY, "Nvidia to be acquired by Microsoft"),
            ("NVDA", BUY, "Microsoft agrees to buy Nvidia"),
            ("NVDA", BUY, "Nvidia to be acquired by Apple"),
            ("MSFT", "Microsoft to buy AMD GPUs", "Nvidia GPUs to be bought by Microsoft"),
        ]
    )
    prices = ("", " for $69 billion", " for $69bn", " for $15 a share")
    pair = (symbols, active + rng.choice(prices), passive + rng.choice(prices))
    snippets = tuple(
        rng.choice(
            [
                None,
                "Shares rose 5%.",
                "Shares rose 2.5 percent.",
                "Expected to close in 2027.",
                "Completion by 2028.",
                "Regulators in 3 countries.",
                "The bid is USD 45 billion.",
            ]
        )
        for _ in range(2)
    )
    return pair, rng.choice([False, True]), snippets


# Generated independently of the metric parser. Only the direct forms
# with a matching direction are allowed to differ from the baseline.
EPS_FORMS = {
    **{
        text: "neutral"
        for label in ("EPS", "adjusted EPS", "diluted EPS")
        for text in (f"{label} $0.81", f"{label} of $0.81", f"$0.81 {label}")
    },
    "EPS $0.81 beats estimates": "beat",
    "EPS $0.81 misses estimates": "miss",
    "EPS $0.81 for the quarter": None,
    "earnings per share $0.81": None,
    "forecast EPS $0.81": None,
    "year-ago EPS $0.81": None,
    "EPS $0.81, revenue misses estimates": None,
}
REVENUE_FORMS = {
    "revenue $35 billion": "neutral",
    "revenue of $35 billion": "neutral",
    "$35 billion revenue": "neutral",
    "$35 billion in revenue": "neutral",
    "revenue $35 billion beats estimates": "beat",
    "revenue $35 billion misses estimates": "miss",
    "total revenue $35 billion": None,
    "net sales $35 billion": None,
    "insider sales $35 billion": None,
    "cost of revenue $35 billion": None,
    "revenue $35 billion last year": None,
    "projected revenue $35 billion": None,
    "revenue $35 billion shortfall": None,
    "revenue $35 billion vs $30 billion": None,
}
EARNINGS_GRID = {
    ("NVDA", Q3 + eps, Q3 + revenue): direction is not None and direction == other
    for eps, direction in EPS_FORMS.items()
    for revenue, other in REVENUE_FORMS.items()
}

PAIRS = [
    *ONE_SIDED,
    *AMBIGUOUS,
    *CONFLICTS,
    *QUALIFIED,
    *INTERRUPT,
    CHIPS,
    *SPLIT,
    INTERVAL,
    *COMPARISONS,
    *MERGES,
    *FALLBACK,
    *(("MSFT NVDA", BUY, title) for title in BYSTANDERS),
]


EXTRA_COMPANIES = {"EA": "Electronic Arts"}


async def outcome(
    pair,
    reverse,
    *,
    enrich=False,
    configured=True,
    triple=None,
    order=None,
    middle="local",
    gap=None,
    snippets=None,
    enrichment_count=1,
    poller=False,
    simultaneous=False,
):
    symbols, first, second = pair
    if reverse:
        first, second = second, first
    tickers = symbols.split()
    clock = FakeClock(et(2026, 12, 16, 10, 0))
    cfg = engine_settings()
    if configured and pair in [*MERGES, *CONFLICTS] and "Electronic Arts" in first:
        cfg.tickers = [
            *cfg.tickers,
            *(TickerConfig(symbol=s, company=name) for s, name in EXTRA_COMPANIES.items()),
        ]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    now = clock.now()
    close = engine.book.expected_close(engine.calendar.session_day(now)).date()
    quotes = [quote(100, now, pc=100, pc_date=close, ticker=t) for t in tickers]
    for q in quotes:
        engine.book.update(q)
    await engine.on_price_quotes(quotes, now)
    if enrich:
        headline = triple[2] if triple else second
        item = gnews("Bloomberg", "https://bloomberg.com/story", headline, now, now)
        engine.enrichment = EnrichmentTrigger(
            FakeEnricher(clock, [item]),
            8,
            clock,
            cfg=engine.settings,
            on_result=engine._on_enriched,
        )
    types = []
    reports = [(first, "reuters"), (second, "bloomberg")]
    if triple:
        reports = [(triple[i], ("reuters", middle, "bloomberg")[i]) for i in order]
    ids = {}
    for title, outlet in reports:
        if gap is not None and outlet == "reuters":
            clock.advance(60)
        if gap is not None and outlet == "bloomberg":
            clock.advance((gap - 1) * 60)
            flat = quote(100, clock.now(), pc=100, pc_date=close, ticker="NVDA")
            engine.book.update(flat)
            await engine.on_price_quotes([flat], clock.now())
        if enrich and outlet == "bloomberg":
            assert await engine.enrichment.run_once() == enrichment_count
        else:
            delay = timedelta()
            if triple and outlet == "reuters" and order[:2] == (1, 0):
                delay = clock.now() - now
            article = make_article(
                title,
                tickers,
                now if simultaneous else clock.now() - delay,
                outlet=outlet,
                seen_after=clock.now() - now if simultaneous else delay,
                snippet=snippets[pair[1:].index(title)] if snippets else None,
            )
            if poller:
                item = NewsItem(
                    provider="massive_news",
                    url=f"https://{outlet}.com/deal",
                    headline=title,
                    snippet=article.snippet,
                    published_at=now if simultaneous else clock.now(),
                    first_seen_at=clock.now(),
                    tickers=tuple(tickers),
                )
                [article] = await engine.news_poller.ingest([item])
            ids[article.id] = title
            await engine.on_news([article])
            types.append([engine.clusterer._type(article.id, ticker) for ticker in tickers])
        clock.advance(60)
    digest = await engine.build_digest("wake")
    result = {
        "types": types,
        "stories": [s.model_dump(mode="json") for s in engine.clusterer.stories()],
        "alerts": [a.model_dump(mode="json") for a in await engine.store.alerts()],
        "pushes": [e.payload for e in await bus_events(engine, "alert")],
        "deliveries": await deliveries(engine),
        "digest": [item.model_dump(mode="json") for item in digest.items],
        "stored": [
            item.model_dump(mode="json") for item in (await engine.store.latest_digest()).items
        ],
    }
    await engine.stop()
    if triple and not enrich:
        for story in result["stories"]:
            story["titles"] = sorted(ids[aid] for aid in story["article_ids"])
    return result


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("simultaneous", [False, True])
@pytest.mark.parametrize("pair,snippets", SNIPPETS)
async def test_distinct_offers(pair, snippets, reverse, simultaneous):
    result = await outcome(pair, reverse, snippets=snippets, simultaneous=simultaneous)
    assert len(result["stories"]) == 2 * len(pair[0].split())
    assert not result["pushes"]
    assert result["digest"] == result["stored"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("price", ["", " for $69 billion", " for $15 a share"])
@pytest.mark.parametrize(
    "snippets",
    [
        ("Expected to close in 2027.", "Shares rose 5%."),
        ("Closing by 2028.", "Shares rose 2.5 percent."),
        ("Closes in 2027.", "Completion in 2028."),
        ("Shares rose 7%.", "Shares fell 9%."),
    ],
)
@pytest.mark.parametrize("simultaneous", [False, True])
async def test_only_date_years_are_ignored(reverse, price, snippets, simultaneous):
    symbols, active, passive = OFFER_PAIR
    result = await outcome(
        (symbols, active + price, passive + price),
        reverse,
        snippets=snippets,
        simultaneous=simultaneous,
    )
    if any("Shares" in snippet for snippet in snippets):
        assert len(result["stories"]) == 2 and not result["pushes"]
        assert result["digest"] == result["stored"]
        return
    assert_identity_only(result)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "amount", ["USD 45 billion", "$45 per share", "45 cents per share", "$45bn"]
)
@pytest.mark.parametrize("simultaneous", [False, True])
async def test_price_in_title_matches_price_in_snippet(reverse, amount, simultaneous):
    symbols, active, passive = OFFER_PAIR
    pair = (symbols, active + f" for {amount}", passive)
    snippets = ("Shares rose 5%.", f"The offer is {amount.lower()}.")
    conflict = await outcome(pair, reverse, snippets=snippets, simultaneous=simultaneous)
    assert len(conflict["stories"]) == 2 and not conflict["pushes"]
    assert conflict["digest"] == conflict["stored"]
    result = await outcome(
        pair, reverse, snippets=("Closes in 2027.", snippets[1]), simultaneous=simultaneous
    )
    assert_identity_only(result)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("suffix", [", closes in 2027", "; shares rose 5%"])
@pytest.mark.parametrize("simultaneous", [False, True])
async def test_non_price_title_context(reverse, suffix, simultaneous):
    symbols, active, passive = OFFER_PAIR
    result = await outcome((symbols, active + suffix, passive), reverse, simultaneous=simultaneous)
    if "%" in suffix:
        assert len(result["stories"]) == 2 and not result["pushes"]
        assert result["digest"] == result["stored"]
        result = await outcome(
            (symbols, active + suffix, passive + suffix), reverse, simultaneous=simultaneous
        )
    assert_identity_only(result)


def assert_identity_only(result):
    assert not result["pushes"]
    tickers = {s["ticker"] for s in result["stories"]}
    assert len(result["stories"]) == 2 * len(tickers)
    for story in result["stories"]:
        assert story["event_type"] in result["types"][0]
        assert story["corroboration"] == "single_source"
        assert len(story["outlets"]) == story["tier1_outlets_30m"] == 1
        assert len(story["article_ids"]) == len(story["sources"]) == 1
    assert len(result["digest"]) == len(tickers)
    assert listed(result["digest"]) == listed(result["stored"])
    assert len(result["alerts"]) == len(result["stored"])
    for row in result["digest"]:
        ordinary = [r for r in result["stored"] if r["ticker"] == row["ticker"]]
        if len(ordinary) == 1:
            assert [row] == ordinary
        else:
            assert len(ordinary) == len(row["urls"]) == 2
            assert all(r["event_type"] == row["event_type"] for r in ordinary)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("pair", SINGLE)
@pytest.mark.parametrize("simultaneous", [False, True])
async def test_single_word_role_matches(pair, reverse, simultaneous):
    result = await outcome(pair, reverse, simultaneous=simultaneous)
    assert_identity_only(result)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "pair", [*INTERRUPT, *SPLIT, *QUALIFIED, INTERVAL, *MERGES, *AMBIGUOUS, *CONFLICTS, *ONE_SIDED]
)
async def test_delivery(pair, reverse):
    result = await outcome(pair, reverse)
    stories = result["stories"]
    if pair in INTERRUPT:
        [story] = stories
        assert story["event_type"] == "takeover_target"
        assert story["corroboration"] == "confirmed"
        [push] = result["pushes"]
        assert push["kind"] == "critical_news"
    elif (
        pair in SPLIT
        or pair in QUALIFIED
        or pair in AMBIGUOUS
        or pair in CONFLICTS
        or pair in ONE_SIDED
    ):
        assert len(stories) == 2 * len(pair[0].split()) and not result["pushes"]
        assert result["digest"] == result["stored"]
        if all(s["event_type"] == "earnings" for s in stories):
            assert len(result["digest"]) == 2
    elif pair == INTERVAL:
        assert len(stories) == len(result["alerts"]) == len(result["digest"]) == 1
    else:
        assert_identity_only(result)


@pytest.mark.parametrize(
    "pair",
    [
        p
        for p in [*MERGES, *ONE_SIDED]
        if any(n in p[1] for n in ("Activision", "Next", "Run:ai", "Electronic Arts"))
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("simultaneous", [False, True])
async def test_unconfigured_party_follows_ordinary_match(pair, reverse, simultaneous):
    result = await outcome(pair, reverse, configured=False, simultaneous=simultaneous)
    if "Electronic Arts" in pair[1] or pair in ONE_SIDED:
        assert len(result["stories"]) == 2
        assert result["digest"] == result["stored"]
    else:
        assert all(story["event_type"] == "ma_acquirer" for story in result["stories"])
        assert_identity_only(result)
    assert not result["pushes"]


PASSIVE_40 = "Nvidia agrees to be acquired by Microsoft for $40 billion"
PASSIVE_70 = "Nvidia to be bought by Microsoft for $70 billion"
REV = Q3 + "revenue $35 billion"
CURRENT = Q3 + "EPS $0.81"
ORDERS = list(permutations(range(3)))
# Title positions fix outlet identity (Reuters, local, Bloomberg). Each entry
# specifies the only permitted links across otherwise distinct main stories.
TRIPLES = [
    (("NVDA", BUY, PASSIVE_40), (BUY, PASSIVE_40, PASSIVE_70), [(0, 1), (0, 2)]),
    *[
        (("NVDA", BUY, PASSIVE_40), (PASSIVE_40, BUY, followup), [(0, 1)])
        for followup in (
            "Nvidia to be acquired by Microsoft in $40B deal",
            "Nvidia to be acquired by Microsoft, sources say",
        )
    ],
    (("NVDA", REV, CURRENT), (REV, CURRENT, EPS + ", revenue $35 billion"), [(0, 1)]),
    (("NVDA", REV, CURRENT), (REV, CURRENT, Q3 + "revenue $35 billion and EPS $0.62"), [(0, 1)]),
    (
        ("NVDA", REV, CURRENT),
        (
            BEAT + ", revenue $35.1 billion",
            BEAT + ", EPS of $0.81",
            BEAT + ", EPS of $0.65, revenue $35.1 billion",
        ),
        [(0, 1)],
    ),
    (
        ("NVDA", REV, CURRENT),
        (
            "Nvidia quarterly earnings: revenue $35 billion",
            CURRENT,
            "Nvidia Q4 earnings: revenue $35 billion",
        ),
        [(0, 1)],
    ),
    (
        ("NVDA", BUY, PASSIVE_40),
        (
            "Nvidia agrees to be acquired by Microsoft",
            BUY,
            "Nvidia to be bought by Microsoft for $500 billion",
        ),
        [(0, 1), (1, 2)],
    ),
    *[
        ((symbols, first, second), (first, second, third), links)
        for symbols, first, second in [*MERGES, *ONE_SIDED]
        for third, links in (
            [
                # Either EPS can arrive alongside revenue first, and vice versa.
                (Q3 + "EPS $0.42", [(0, 1), (1, 2)]),
                (Q3 + "revenue $21 billion", [(0, 1), (0, 2)]),
                ("Nvidia Q4 earnings: EPS $0.81", [(0, 1)]),
            ]
            if "earnings" in first
            else [
                ("Microsoft to buy AMD after Nvidia retreats", [(0, 1)]),
                ("Apple to acquire Nvidia for $80 billion", [(0, 1)]),
                (
                    "Microsoft to acquire Nvidia",
                    [(0, 1), (1, 2)] if "NVDA" in symbols and "MSFT" in symbols else [(0, 1)],
                ),
            ]
        )
    ],
    *[
        (
            (symbols, first, second),
            (first, second, "Nvidia supplier opens new manufacturing plant"),
            [],
        )
        for symbols, first, second in PAIRS
        if (symbols, first, second) not in MERGES
    ],
]


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("pair,titles,links", TRIPLES[:7])
async def test_third_report_preserves_ordinary_confirmation(pair, titles, links, order):
    result = await outcome(pair, False, triple=titles, order=order)
    groups = [s["titles"] for s in result["stories"]]
    if titles[2] == PASSIVE_70:
        assert not any(PASSIVE_40 in g and PASSIVE_70 in g for g in groups)
        if order[:2] == (0, 1):
            assert not result["pushes"]
    else:
        assert sorted([titles[0], titles[2]]) in groups
        assert [titles[1]] in groups
        if titles[1] == BUY and order == (1, 2, 0):
            # The passive story first appeared a minute after the local
            # report. Main discounts it as a follow-up under O-38.
            assert not result["pushes"]
        elif titles[1] == BUY:
            [push] = result["pushes"]
            assert push["kind"] == "critical_news"
        else:
            assert len(result["stored"]) == 2
            assert listed(result["digest"]) == listed(result["stored"])
            for row in result["digest"]:
                if "urls" in row:
                    assert titles[0] in row["headline"] and titles[1] in row["headline"]
                else:
                    assert row in result["stored"]


@pytest.mark.parametrize(
    "titles,order",
    [
        ((BUY, PASSIVE_40, PASSIVE_70), (0, 2, 1)),
        ((BUY, PASSIVE_40, PASSIVE_70), (2, 0, 1)),
        (
            (
                "Nvidia agrees to be acquired by Microsoft",
                BUY,
                "Nvidia to be bought by Microsoft for $500 billion",
            ),
            (1, 2, 0),
        ),
        *[
            (
                (BUY + " for $500 billion", f"Nvidia agrees to be acquired by {buyer}", BUY),
                (1, 2, 0),
            )
            for buyer in ("Microsoft", "MSFT")
        ],
    ],
)
async def test_five_previously_allowed_extra_pushes_are_silent(titles, order):
    symbols = "MSFT NVDA" if titles[2] == BUY else "NVDA"
    result = await outcome((symbols, *titles[:2]), False, triple=titles, order=order)
    assert result["deliveries"] == []


@pytest.mark.parametrize("pair,titles,links", TRIPLES[1:3])
async def test_already_pushed_takeover_keeps_one_interrupt_after_separation(pair, titles, links):
    result = await outcome(pair, False, triple=titles, order=(1, 0, 2), middle="wsj")
    [push] = result["pushes"]
    assert push["kind"] == "critical_news"
    assert sorted([titles[0], titles[2]]) in [s["titles"] for s in result["stories"]]
    assert len(result["digest"]) == 1


@pytest.mark.parametrize("local", [BUY, BID])
async def test_enriched_takeover_keeps_both_major_outlets(local):
    titles = (PASSIVE_40, local, "Nvidia to be bought by Microsoft for $40 billion")
    result = await outcome(
        ("NVDA", local, PASSIVE_40),
        False,
        triple=titles,
        order=(1, 0, 2),
        enrich=True,
        enrichment_count=2,
    )
    if local == BUY:
        # Main enriches the unpriced story first and leaves Reuters alone.
        assert not result["pushes"]
        assert sorted(
            sorted(src["headline"] for src in s["sources"]) for s in result["stories"]
        ) == sorted([[PASSIVE_40], sorted(titles[1:])])
        return
    assert not result["pushes"]
    confirmed, passive = result["stories"]
    assert passive["corroboration"] == "single_source"
    assert confirmed["corroboration"] == "multi_source"
    assert confirmed["tier1_outlets_30m"] == 1
    assert len(confirmed["article_ids"]) == 2 and len(passive["article_ids"]) == 1
    assert {s["headline"] for story in result["stories"] for s in story["sources"]} == set(titles)


DELAYED = [
    (PASSIVE_40, BUY, "Nvidia to be bought by Microsoft for $40 billion"),
    (BID, "Nvidia agrees to be acquired by Microsoft", BUY + " for $40 billion"),
    (PASSIVE_40, BID, "Nvidia to be bought by Microsoft for $40 billion"),
    (BID, PASSIVE_40, BUY + " for $40 billion"),
]
GAPS = (28, 29, 30, 31, 32)


async def delayed_outcome(titles, gap):
    return await outcome(("NVDA", BUY, PASSIVE_40), False, triple=titles, order=(1, 0, 2), gap=gap)


@pytest.mark.parametrize("titles", DELAYED)
@pytest.mark.parametrize("gap", GAPS)
async def test_delayed_majors_keep_their_confirmation_window(titles, gap):
    result = await delayed_outcome(titles, gap)
    [deal] = [s for s in result["stories"] if titles[0] in s["titles"]]
    assert deal["titles"] == sorted([titles[0], titles[2]])
    assert [titles[1]] in [s["titles"] for s in result["stories"]]
    assert deal["tier1_outlets_30m"] == (2 if gap <= 30 else 1)
    assert [p["kind"] for p in result["pushes"]] == (["critical_news"] if gap <= 30 else [])


def compare_three(before, result, titles, links):
    compare_rows(before, result)
    for item in result["digest"]:
        if "urls" not in item:
            continue
        members = [
            story["titles"]
            for story in before["stories"]
            if story["ticker"] == item["ticker"]
            and any(source["url"] in item["urls"] for source in story["sources"])
        ]
        assert len(members) == 2
        assert any(
            titles[i] in a and titles[j] in b for i, j in links for a, b in permutations(members)
        )


def compare_rows(before, result):
    # Same ordinary stories, alert IDs, gate decisions, sequences and stored digest.
    normal = dict(result)
    for field in ("alerts", "pushes"):
        normal[field] = []
        for original in result[field]:
            row = original.copy()
            assert row.pop("prev_close_price") == 100
            assert row.pop("move_prev_close_pct") == 0
            normal[field].append(row)
    normal["digest"] = result["stored"]
    assert before == normal
    assert listed(before["digest"]) == listed(result["digest"])
    for row in result["digest"]:
        if "urls" not in row:
            assert row in before["digest"]
            continue
        assert len(row["urls"]) == 2
        assert row["url"] == row["urls"][0]
        sources = [
            i for i in before["digest"] if i["ticker"] == row["ticker"] and i["url"] in row["urls"]
        ]
        assert len(sources) == 2
        assert all(i["event_type"] == row["event_type"] for i in sources)
        assert row["unconfirmed"] == any(i["unconfirmed"] for i in sources)


def compare_exact(before, result):
    compare_rows(before, result)
    assert result["digest"] == before["digest"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "snippets",
    [
        *list(conflicting_terms())[100:120:5],
        ("forty billion dollars", "seventy billion dollars"),
        ("$45 billion and $45 billion", "$45 billion and $45 billion"),
    ],
)
async def test_conflicting_offer_through_poller(snippets, reverse):
    result = await outcome(OFFER_PAIR, reverse, snippets=snippets, poller=True)
    assert not result["pushes"]
    assert all(s["corroboration"] == "single_source" for s in result["stories"])
    if any(c.isdigit() for c in snippets[0]):
        assert len(result["stories"]) == 2


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("unit", ["billion dollars", "dollars a share"])
async def test_conflicting_written_offers(unit, reverse):
    pair = ("NVDA", "Consortium to buy Nvidia", "Nvidia to be acquired by Consortium")
    snippets = (f"Offer of forty {unit}.", f"Offer of seventy {unit}.")
    result = await outcome(pair, reverse, snippets=snippets, poller=True)
    assert not result["pushes"]
    assert all(s["corroboration"] == "single_source" for s in result["stories"])


async def deliveries(engine):
    events = await bus_events(engine, "alert", "alert_deferred")
    return [
        [
            event.type,
            event.ts.isoformat(),
            row["tickers"],
            row["created_at"],
            row["kind"],
            row["priority"],
            row["tier"],
            row["deferred"],
            row["corroboration"],
            row["reason"],
            row["sources"],
        ]
        for event in events
        for row in (event.payload,)
    ]


def listed(items):
    """Preserve URL multiplicity and the exact move attached to each link."""
    shown = []
    for item in items:
        urls = item.get("urls") or [item["url"]]
        moves = item.get("moves_pct") or [item["move_pct"]]
        shown.extend([item["ticker"], url, move] for url, move in zip(urls, moves, strict=True))
    return sorted(shown, key=str)


async def scheduled(seed, path):
    """Real scheduler, poller, SQLite outbox and event log across a process boundary."""
    rng = random.Random(seed)
    clock = FakeClock(rng.choice([utc(8, 55), utc(15, 0), utc(18, 0)]))
    cfg = settings(trigger=rng.choice([3, 4]))
    fake = FakeMongo()
    titles = [ACTIVE, PASSIVE] if seed % 4 < 2 else [REPORTED_EPS, REPORTED_REVENUE]
    rng.shuffle(titles)
    if seed % 2:
        titles.append(THIRD if ACTIVE in titles else "Nvidia Q3 earnings: EPS $0.81")
    split = rng.randrange(1, len(titles))
    shown = []
    for start, end in ((0, split), (split, len(titles))):
        async with durable(path, fake, clock, cfg, sql_log=True) as engine:
            if start == 0:
                await poll_group(engine, clock, {"NVDA": 100}, 1)
                published = clock.now()
            for title in titles[start:end]:
                await ingest(
                    engine,
                    clock,
                    title,
                    rng.choice(["reuters", "local", "wsj", "bloomberg"]),
                    rng.choice([published, clock.now()]),
                )
                price = rng.choice([92.5, 97.5, 100, 102.5, 104.5, 107.5])
                await poll_group(engine, clock, {"NVDA": price}, rng.randint(1, 4))
                wake = await engine.digest_if_due(clock.now(), woke=rng.choice([True, False]))
                shown.append(
                    None if wake is None else listed(wake.model_dump(mode="json")["items"])
                )
            if end == len(titles):
                final = await engine.build_digest("wake")
                shown.append(listed(final.model_dump(mode="json")["items"]))
                events = await deliveries(engine)
    return {"deliveries": events, "lists": shown}


async def moving_deal(seed, *, wake=False, reversals=False, two_wakes=False, lists=None):
    """Tied or separate report times, held steps, early moves and quiet hours."""
    rng = random.Random(seed)
    clock = FakeClock(et(2026, 12, 16, rng.choice([10, 10, 14]), 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)

    async def poll(price):
        now = clock.now()
        close = engine.book.expected_close(engine.calendar.session_day(now)).date()
        q = quote(price, now, pc=100, pc_date=close, ticker="NVDA")
        engine.book.update(q)
        await engine.on_price_quotes([q], now)
        clock.advance(60)

    await poll(100)
    first = clock.now()
    titles = [BUY, "Nvidia agrees to be acquired by Microsoft"]
    if rng.choice([True, False]):
        titles.reverse()
    titles.append(
        rng.choice(
            [
                "Microsoft to buy Nvidia",
                "Nvidia to be bought by Microsoft",
                "Nvidia to be acquired by Microsoft, sources say",
                "Microsoft agrees to buy Nvidia for $40 billion",
            ]
        )
    )
    same_time = rng.choice([False, True])
    prices = [100, 102, 102.8, 104.5, 96, 97, 92.5] if reversals else [100, 102, 104.5]
    pre = rng.choice(prices)
    post = rng.choice([*prices, 107.5])
    for index, (title, price) in enumerate(zip(titles, (pre, post, post), strict=True)):
        if (wake and index == 2) or (two_wakes and index > 0):
            digest = await engine.build_digest("wake")
            if lists is not None:
                lists.append(listed(digest.model_dump(mode="json")["items"]))
        outlet = rng.choice(["reuters", "bloomberg", "wsj", "local", "prnewswire"])
        article = make_article(title, "NVDA", first if same_time else clock.now(), outlet=outlet)
        await engine.on_news([article])
        for _ in range(rng.randint(1, 3)):
            await poll(price)
    if lists is not None:
        digest = await engine.build_digest("wake")
        lists.append(listed(digest.model_dump(mode="json")["items"]))
    result = await deliveries(engine)
    await engine.stop()
    return result


@pytest.mark.parametrize("seed", [29, 35, 70, 240, 269, 285, 375, 410, 418])
async def test_wake_covers_both_ordinary_deal_reports(seed):
    assert await moving_deal(seed, wake=True) == []


@pytest.mark.parametrize("seed", [172981, 173042])
async def test_second_wake_preserves_later_deal_reports_step(seed):
    assert await moving_deal(seed, two_wakes=True, reversals=True) == []


async def test_wake_preserves_second_reports_seven_percent_step():
    # The first story pushed on the drop. Main digested the second at -7.5%.
    # A reversal to +7.5% has not climbed above that story's digest baseline.
    [push] = await moving_deal(173253, wake=True, reversals=True)
    assert (push[0], push[1], push[5], push[9]) == (
        "alert",
        "2026-12-16T15:02:00+00:00",
        2,
        f"Possible cause (1 outlet): {BUY}",
    )


async def test_joined_deal_preserves_two_independent_moves():
    events = await moving_deal(2)
    assert [(e[0], e[1], e[5], e[9]) for e in events] == [
        ("alert", "2026-12-16T15:05:00+00:00", 2, f"Possible cause (1 outlet): {BUY}"),
        ("alert", "2026-12-16T15:05:00+00:00", 1, "Nvidia agrees to be acquired by Microsoft"),
    ]


async def moving_result(seed, **kwargs):
    lists = []
    return {"deliveries": await moving_deal(seed, lists=lists, **kwargs), "lists": lists}


async def differential(record, compare):
    baseline = json.loads(compare.read_text()) if compare else {}
    results = {}
    failures = []
    joins = pushes = 0
    # Repeat the original sample with tied timestamps so ordinary novelty
    # permits both reports to reach the same list.
    for index in range(2400):
        simultaneous = index >= 1200
        seed = 910000 + index % 1200
        key = f"tied-{seed}" if simultaneous else f"deal-{seed}"
        pair, reverse, snippets = deal_sequence(seed)
        result = await outcome(pair, reverse, snippets=snippets, simultaneous=simultaneous)
        results[key] = result
        if compare:
            before = baseline[key]
            pushes += len(before["pushes"])
            if before["pushes"]:
                assert before["pushes"] == [
                    {
                        k: v
                        for k, v in p.items()
                        if k not in ("prev_close_price", "move_prev_close_pct")
                    }
                    for p in result["pushes"]
                ], key
            assert result["stories"] == before["stories"], key
            if len(result["digest"]) < len(before["digest"]):
                joins += 1
                assert_identity_only(result)
                # Validate the generated evidence independently of the matcher.
                _, active, passive = pair
                assert active.partition(" for ")[2] == passive.partition(" for ")[2], key
                assert (active.partition(" for ")[0], passive.partition(" for ")[0]) in (
                    OFFER_PAIR[1:],
                    (ACTIVISION, "Activision agrees to be acquired by Microsoft"),
                    (BUY, "Nvidia to be acquired by Microsoft"),
                ), key
                for snippet in snippets:
                    if snippet and not snippet.startswith(("Expected to close", "Completion by")):
                        assert snippets[0] == snippets[1], key
        if compare and index in (1199, 2399):
            print(key, joins, "joins in 1200 deal sequences,", pushes, "baseline pushes retained")
            if simultaneous:
                assert joins > 0
            joins = pushes = 0
    for pair in [*MERGES, *EARNINGS_GRID, *ONE_SIDED, *SPLIT]:
        for reverse in (False, True):
            key = json.dumps(["simultaneous", pair, reverse])
            result = await outcome(pair, reverse, simultaneous=True)
            results[key] = result
            if compare:
                if pair in MERGES or EARNINGS_GRID.get(pair):
                    assert len(baseline[key]["digest"]) == 2 * len(pair[0].split()), key
                    assert_identity_only(result)
                else:
                    compare_exact(baseline[key], result)
    for terms in conflicting_terms():
        for reverse in (False, True):
            key = json.dumps(["tied-poller", reverse, terms])
            result = await outcome(
                OFFER_PAIR, reverse, snippets=terms, simultaneous=True, poller=True
            )
            results[key] = result
            if compare:
                assert len(result["digest"]) == 2 and not result["pushes"], key
                compare_exact(baseline[key], result)
    for seed in range(500):
        results[f"move-{seed}"] = await moving_result(seed)
        results[f"wake-{seed}"] = await moving_result(seed, wake=True)
    for seed in range(172929, 174929):
        results[f"reversal-{seed}"] = await moving_result(seed, wake=bool(seed % 2), reversals=True)
        results[f"two-wakes-{seed}"] = await moving_result(seed, two_wakes=True, reversals=True)
    with TemporaryDirectory() as directory:
        for seed in range(724100, 724500):
            results[f"restart-{seed}"] = await scheduled(seed, Path(directory) / str(seed))
    for seed in range(981000, 981600):
        rng = random.Random(seed)
        pair, reverse, snippets = deal_sequence(seed)
        results[f"fresh-pair-{seed}"] = await outcome(pair, reverse, snippets=snippets)
        symbols, active, passive = rng.choice([OFFER_PAIR, SINGLE[0], ("NVDA", BID, PASSIVE_40)])
        third = rng.choice(
            [
                "Microsoft agrees to acquire Nvidia",
                "Nvidia to be bought by Microsoft",
                "Nvidia to be bought by Microsoft for $40 billion",
                "Microsoft to acquire AMD",
                "Consortium agrees to buy Nvidia",
                "Nvidia agrees to be acquired by Consortium",
            ]
        )
        results[f"fresh-triple-{seed}"] = await outcome(
            (symbols, active, passive),
            False,
            triple=(active, passive, third),
            order=rng.choice(ORDERS),
            middle=rng.choice(["wsj", "local"]),
        )
    for reverse in (False, True):
        for unit in ("billion dollars", "dollars a share"):
            terms = (f"Offer of forty {unit}.", f"Offer of seventy {unit}.")
            results[f"written-{reverse}-{unit}"] = await outcome(
                SINGLE[0], reverse, snippets=terms, poller=True
            )
    for pair in [*SINGLE, *EARNINGS_GRID]:
        for reverse in (False, True):
            key = json.dumps(["generated", pair, reverse])
            result = await outcome(pair, reverse)
            results[key] = result
            if record:
                continue
            before = baseline[key]
            if pair in SINGLE or EARNINGS_GRID[pair]:
                assert len(before["stories"]) == 2, key
                assert before["types"] == result["types"], key
                assert_identity_only(result)
            else:
                compare_exact(before, result)
    for terms in conflicting_terms():
        for reverse in (False, True):
            key = json.dumps(["poller", reverse, terms])
            result = await outcome(OFFER_PAIR, reverse, snippets=terms, poller=True)
            results[key] = result
            if compare:
                assert not result["pushes"] and len(result["stories"]) == 2
                compare_exact(baseline[key], result)
    for pair, snippets in SNIPPETS:
        for reverse in (False, True):
            key = json.dumps([pair, reverse, snippets])
            result = await outcome(pair, reverse, snippets=snippets)
            results[key] = result
            if compare:
                compare_exact(baseline[key], result)
    for pair in PAIRS:
        for reverse in (False, True):
            for enrich in [False, True] if pair[2] == OTHER_BID else [False]:
                key = json.dumps([pair, reverse, enrich])
                result = await outcome(pair, reverse, enrich=enrich)
                results[key] = result
                if record:
                    continue
                before = baseline[key]
                if pair in MERGES:
                    tickers = pair[0].split()
                    assert before["types"] == result["types"], key
                    assert len(before["stories"]) == 2 * len(tickers), key
                    roles = dict(zip(tickers, result["types"][0], strict=True))
                    for story in result["stories"]:
                        assert story["event_type"] == roles[story["ticker"]], key
                    assert_identity_only(result)
                    print(MERGES[pair], reverse)
                else:
                    compare_exact(before, result)
    for pair, titles, links in TRIPLES:
        for order in ORDERS:
            key = json.dumps([pair, titles, order])
            result = await outcome(pair, False, triple=titles, order=order)
            results[key] = result
            if compare:
                try:
                    compare_three(baseline[key], result, titles, links)
                except AssertionError as error:
                    failures.append((key, error.__traceback__.tb_next.tb_lineno))
    for titles in DELAYED:
        for gap in GAPS:
            key = json.dumps(["delayed", titles, gap])
            result = await delayed_outcome(titles, gap)
            results[key] = result
            if compare:
                before = baseline[key]
                compare_three(before, result, titles, [(0, 1), (1, 2)])
                assert len(result["pushes"]) == len(before["pushes"]), key
    if record:
        record.write_text(json.dumps(results, sort_keys=True))
    else:
        assert baseline.keys() == results.keys()
        differences = [
            key
            for key, result in results.items()
            if result["deliveries"] != baseline[key]["deliveries"]
        ]
        assert not differences, (len(differences), differences[:10])
        assert not failures, (len(failures), failures[:3])
        for key, result in results.items():
            if "lists" in result:
                assert baseline[key] == result, key
            else:
                compare_rows(baseline[key], result)
        print(
            sum(len(r["deliveries"]) for r in results.values()),
            "deliveries",
            sum(len(r.get("lists", [None])) for r in results.values()),
            "digest checks",
        )
    print(len(results), "engine cases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare))
