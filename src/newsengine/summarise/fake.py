"""Deterministic summariser for tests and offline runs (ARCH 11, research 07 section 3).

Every mode goes through the same guard as the real client, so each fallback branch is
reachable in unit tests without a key:

| mode | behaviour |
|---|---|
| ``ok`` | first article's headline, <= 25 words, cites ``a1``; no articles -> no catalyst |
| ``no_catalyst`` | ``catalyst_found=false`` |
| ``overloaded`` | raises :class:`SummariserTransient` (529) |
| ``timeout`` | raises :class:`SummariserTransient` (timeout) |
| ``spend_cap`` | raises :class:`SpendCapReached` |
| ``auth`` | raises :class:`SummariserAuthError` |
| ``refusal`` | raises :class:`SummariserRefused` |
| ``malformed`` | returns text that is not JSON -> ``GuardFailure("malformed")`` |
| ``hallucinated_number`` | reason carries a number no article has -> ``numbers_mismatch`` |
| ``unknown_id`` | cites ``a9`` -> ``unknown_cited_id`` |

``delay_s`` waits on the injected clock (chunks of <= 5 s, O-30) before answering, so the
composer deadline can be tested on a :class:`FakeClock` with no real waiting.
"""

from __future__ import annotations

import json

from newsengine.clock import Clock
from newsengine.summarise.base import (
    NO_CATALYST_TEXT,
    SpendCapReached,
    SummariserAuthError,
    SummariserRefused,
    SummariserTransient,
    SummaryRequest,
    SummaryResult,
    Usage,
)
from newsengine.summarise.guard import truncate_words, validate_and_build
from newsengine.summarise.prompt import clean_text

MODES = (
    "ok",
    "no_catalyst",
    "overloaded",
    "timeout",
    "spend_cap",
    "auth",
    "refusal",
    "malformed",
    "hallucinated_number",
    "unknown_id",
)
FAKE_MODEL = "fake-summariser"


class FakeSummariser:
    def __init__(
        self,
        mode: str = "ok",
        delay_s: float = 0.0,
        clock: Clock | None = None,
        *,
        usage: Usage | None = None,
        max_words: int = 25,
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown FakeSummariser mode {mode!r}")
        if delay_s > 0 and clock is None:
            raise ValueError("a delayed FakeSummariser needs a clock")
        self.mode = mode
        self.delay_s = delay_s
        self._clock = clock
        self.usage = usage or Usage(input_tokens=1750, output_tokens=120, cost_usd=0.0047)
        self.max_words = max_words
        self.calls = 0
        self.requests: list[SummaryRequest] = []

    async def _wait(self) -> None:
        remaining = self.delay_s
        while remaining > 0 and self._clock is not None:
            step = min(remaining, 5.0)
            await self._clock.sleep(step)
            remaining -= step

    def raw_json(self, req: SummaryRequest) -> str:
        """What a well-behaved (or deliberately bad) model would return for ``req``."""
        if self.mode == "malformed":
            return '{"reason": "cut off mid'
        if self.mode == "no_catalyst" or not req.articles:
            body = {
                "reason": NO_CATALYST_TEXT,
                "cited_ids": [],
                "catalyst_found": False,
                "confidence": "low",
            }
            return json.dumps(body)
        reason = truncate_words(clean_text(req.articles[0].title), self.max_words)
        cited = ["a1"]
        if self.mode == "hallucinated_number":
            reason = f"{reason} after a 987,654 unit order"
        if self.mode == "unknown_id":
            cited = ["a9"]
        body = {
            "reason": reason,
            "cited_ids": cited,
            "catalyst_found": True,
            "confidence": "medium",
        }
        return json.dumps(body)

    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        self.calls += 1
        self.requests.append(req)
        await self._wait()
        if self.mode == "overloaded":
            raise SummariserTransient("overloaded (529)")
        if self.mode == "timeout":
            raise SummariserTransient("timeout")
        if self.mode == "spend_cap":
            raise SpendCapReached("enforced_spend_limit_reached")
        if self.mode == "auth":
            raise SummariserAuthError("authentication_error")
        if self.mode == "refusal":
            raise SummariserRefused("refusal")
        created = self._clock.now() if self._clock else req.as_of
        return validate_and_build(
            req,
            self.raw_json(req),
            self.usage,
            model=FAKE_MODEL,
            created_at=created,
            max_words=self.max_words,
        )
