"""Research 04 section 11.2 headline pairs, shared by the merge tests and
``scripts/gen_embedding_fixtures.py`` (which embeds exactly these texts with MiniLM)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Pair:
    no: int
    tickers: tuple[str, ...]
    a: str
    b: str
    path: str  # expected layer, or the blocking reason for NOT-merge pairs


SHOULD_MERGE: tuple[Pair, ...] = (
    Pair(
        1,
        ("NVDA",),
        "Nvidia beats estimates as data center revenue jumps 94%",
        "Nvidia beats estimates as data center revenue jumps 94% (Reuters)",
        "layer2",
    ),
    Pair(
        2,
        ("NVDA",),
        "UPDATE 1-Nvidia forecasts fourth-quarter revenue above estimates",
        "Nvidia forecasts fourth-quarter revenue above estimates",
        "layer2",
    ),
    Pair(
        3,
        ("NVDA",),
        "Nvidia beats estimates as data center revenue jumps 94%",
        "NVIDIA Q3 earnings top Wall Street forecasts on AI chip demand",
        "3a",
    ),
    Pair(
        4,
        ("AAPL",),
        "Apple to pay $490 million to settle shareholder lawsuit over China sales",
        "Apple agrees to $490M settlement in investor suit tied to iPhone demand in China",
        "3b",
    ),
    Pair(
        5,
        ("MSFT",),
        "Microsoft CEO Satya Nadella to step down, company says",
        "Satya Nadella stepping down as Microsoft chief executive",
        "3a",
    ),
    Pair(
        6,
        ("AMZN",),
        "EXCLUSIVE: Amazon in talks to acquire Peloton",
        "Amazon is in talks to buy Peloton, sources say",
        "3a",
    ),
    Pair(
        7,
        ("GOOGL",),
        "Alphabet shares fall after DOJ wins Chrome divestiture ruling",
        "Google ordered to sell Chrome in antitrust case; Alphabet stock drops",
        "3b",
    ),
    Pair(
        8,
        ("AAPL",),
        "China bans iPhone use by government officials",
        "Beijing widens ban on Apple devices at state agencies",
        "3a",
    ),
    Pair(
        9,
        ("NVDA",),
        "CORRECTED-Nvidia to invest $5 billion in Intel",
        "Nvidia to invest $5 billion in Intel",
        "layer2",
    ),
    Pair(
        10,
        ("MSFT",),
        "Microsoft raises quarterly dividend by 10%",
        "Microsoft hikes dividend 10%, boosts buyback to $60 billion",
        "3a",
    ),
)

SHOULD_NOT_MERGE: tuple[Pair, ...] = (
    Pair(
        1,
        ("NVDA",),
        "Nvidia beats estimates as data center revenue jumps 94%",
        "Nvidia shares fall as China export ban widens",
        "type",
    ),
    Pair(
        2,
        ("GOOGL",),
        "Alphabet Q3 earnings beat estimates",
        "Alphabet Q2 earnings beat estimates",
        "period",
    ),
    Pair(
        3,
        ("NVDA",),
        "Nvidia stock rises 3% in premarket trading",
        "Nvidia stock falls 3% in premarket trading",
        "direction",
    ),
    Pair(
        4,
        ("MSFT",),
        "Microsoft to buy gaming studio for $2 billion",
        "Microsoft to cut 2,000 jobs in gaming division",
        "low similarity",
    ),
    Pair(
        5,
        ("AMZN",),
        "Amazon Web Services outage hits major websites",
        "Amazon Prime Day sales hit record",
        "low similarity",
    ),
    Pair(
        6,
        ("AMZN",),
        "Amazon in talks to buy Peloton",
        "Amazon in talks to buy iRobot",
        "counterparty",
    ),
    Pair(
        7,
        ("AAPL",),
        "Apple unveils new iPad Pro with M5 chip",
        "Apple faces EU fine over App Store rules",
        "type",
    ),
    Pair(
        8,
        ("NVDA",),
        "Nvidia CFO Colette Kress to retire",
        "Nvidia beats estimates as data center revenue jumps 94%",
        "type",
    ),
    Pair(
        9,
        ("AAPL",),
        "Apple reports record Q1 revenue",
        "Apple reports record Q1 revenue",
        "window (4 days apart)",
    ),
    Pair(
        10,
        ("MSFT", "NVDA"),
        "5 stocks to watch this week: Nvidia, Microsoft, Apple and more",
        "Nvidia beats estimates as data center revenue jumps 94%",
        "roundup",
    ),
)


def all_texts() -> list[str]:
    """Every headline in the tables (deduplicated, in order)."""
    out: list[str] = []
    for p in (*SHOULD_MERGE, *SHOULD_NOT_MERGE):
        for t in (p.a, p.b):
            if t not in out:
                out.append(t)
    return out
