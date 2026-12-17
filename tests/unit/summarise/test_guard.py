"""Guardrails on every summariser response (research 07 section 5, ARCH 11)."""

from __future__ import annotations

import json

import pytest

from newsengine.models import ReasonStatus
from newsengine.summarise.base import NO_CATALYST_TEXT, GuardFailure, SummaryConfidence, Usage
from newsengine.summarise.guard import number_values, truncate_words, validate_and_build
from tests.unit.summarise.helpers import article, request


def raw(reason: str, cited: list[str], found: bool = True, confidence: str = "medium") -> str:
    return json.dumps(
        {"reason": reason, "cited_ids": cited, "catalyst_found": found, "confidence": confidence}
    )


REQ = request(
    article(1, "Nvidia faces $4 billion export charge", "Commerce rules cost $4 billion."),
    article(2, "US widens chip curbs on China", "New rules cover 1200 products."),
)


def test_happy_path_maps_short_ids_to_real_ids() -> None:
    res = validate_and_build(REQ, raw("US export curbs bring a $4 billion charge.", ["a1", "a2"]))
    assert res.status is ReasonStatus.SUMMARISED
    assert res.cited_ids == ("art1", "art2")
    assert res.catalyst_found
    assert res.errors == ()


def test_real_ids_are_accepted_too() -> None:
    res = validate_and_build(REQ, raw("US widens chip curbs on China.", ["art2"]))
    assert res.cited_ids == ("art2",)


def test_unknown_cited_id_dropped_then_fallback() -> None:
    with pytest.raises(GuardFailure) as exc:
        validate_and_build(REQ, raw("Export curbs hit chips.", ["a9"]))
    assert exc.value.reason == "unknown_cited_id"


def test_unknown_id_dropped_when_a_valid_one_remains() -> None:
    res = validate_and_build(REQ, raw("Export curbs hit chips.", ["a9", "a2"]))
    assert res.cited_ids == ("art2",)
    assert "unknown_cited_id:a9" in res.errors


def test_catalyst_without_citation_rejected() -> None:
    with pytest.raises(GuardFailure) as exc:
        validate_and_build(REQ, raw("Export curbs hit chips.", []))
    assert exc.value.reason == "no_citation"


def test_number_not_in_sources_rejected() -> None:
    with pytest.raises(GuardFailure) as exc:
        validate_and_build(REQ, raw("Nvidia flags a $5 billion export charge.", ["a1"]))
    assert exc.value.reason == "numbers_mismatch"


def test_number_must_come_from_a_cited_article() -> None:
    # 1200 is only in a2; citing a1 alone is not enough
    with pytest.raises(GuardFailure):
        validate_and_build(REQ, raw("New rules cover 1,200 products.", ["a1"]))


def test_number_normalisation() -> None:
    res = validate_and_build(REQ, raw("New rules cover 1,200 products.", ["a2"]))
    assert res.status is ReasonStatus.SUMMARISED
    res = validate_and_build(REQ, raw("Nvidia books a $4.0B export charge.", ["a1"]))
    assert res.status is ReasonStatus.SUMMARISED
    assert number_values("$4.0B") == number_values("$4 billion") == [4e9]
    assert number_values("1,200 and 1200") == [1200.0, 1200.0]
    assert number_values("up 5% or 5 percent") == [5.0, 5.0]
    assert number_values("Q3 results") == []


def test_word_limit_truncates() -> None:
    words28 = " ".join(["word"] * 27) + " curbs."
    res = validate_and_build(REQ, raw(words28, ["a1"]))
    assert res.trimmed
    assert res.reason == words28  # 26..30 words are allowed, but flagged
    words40 = " ".join(["word"] * 40)
    res = validate_and_build(REQ, raw(words40, ["a1"]))
    assert res.trimmed
    assert res.reason.endswith("...")
    assert len(res.reason.split()) <= 30


def test_truncate_prefers_sentence_end() -> None:
    text = " ".join(["a"] * 11) + " end. " + " ".join(["b"] * 30)
    assert truncate_words(text, 30) == " ".join(["a"] * 11) + " end."


def test_no_catalyst_normalised() -> None:
    res = validate_and_build(REQ, raw("Shares fell for unclear reasons.", ["a1"], found=False))
    assert res.reason == NO_CATALYST_TEXT
    assert res.cited_ids == ()
    assert res.status is ReasonStatus.NO_CATALYST
    assert "no_catalyst_normalised" in res.errors


def test_direction_mismatch_lowers_confidence() -> None:
    up = request(article(1, "Nvidia wins record order"), move_pct=4.5)
    res = validate_and_build(
        up, raw("Nvidia shares plunge on order news.", ["a1"], confidence="high")
    )
    assert res.confidence is SummaryConfidence.LOW
    assert "direction_mismatch" in res.errors
    down = request(article(1, "Nvidia wins record order"), move_pct=-4.5)
    res = validate_and_build(down, raw("Nvidia wins a record order.", ["a1"], confidence="high"))
    assert res.confidence is SummaryConfidence.HIGH


def test_malformed_json_rejected() -> None:
    for bad in ("not json", '{"reason": "x"}', raw("x", ["a1"])[:-1]):
        with pytest.raises(GuardFailure) as exc:
            validate_and_build(REQ, bad)
        assert exc.value.reason == "malformed"


def test_usage_carried_on_result_and_failure() -> None:
    usage = Usage(input_tokens=1000, output_tokens=100, cost_usd=0.003)
    res = validate_and_build(REQ, raw("US widens chip curbs on China.", ["a2"]), usage, model="m")
    assert (res.input_tokens, res.output_tokens, res.cost_usd, res.model) == (1000, 100, 0.003, "m")
    with pytest.raises(GuardFailure) as exc:
        validate_and_build(REQ, "nope", usage)
    assert exc.value.usage == usage
