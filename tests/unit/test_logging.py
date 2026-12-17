from __future__ import annotations

import json

import pytest

from newsengine.logging import MASK, SecretMasker, configure_logging, get_logger


def test_masker_hides_secret_keys_and_values() -> None:
    m = SecretMasker(["sk-test-123"])
    out = m(
        None,
        "info",
        {
            "event": "calling https://x?token=sk-test-123",
            "api_key": "abc",
            "headers": {"Authorization": "Bearer z", "Accept": "json"},
            "items": ["sk-test-123", 5],
        },
    )
    assert out["api_key"] == MASK
    assert "sk-test-123" not in json.dumps(out)
    assert out["headers"] == {"Authorization": MASK, "Accept": "json"}
    assert out["items"] == [MASK, 5]


def test_configure_logging_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json=True, known_secrets=["sk-live-999"])
    get_logger("t").info("hello", key="sk-live-999", finnhub_api_key="x")
    get_logger("t").debug("hidden")
    line = capsys.readouterr().err.strip().splitlines()[-1]
    rec = json.loads(line)
    assert rec["event"] == "hello" and rec["key"] == MASK and rec["finnhub_api_key"] == MASK
    configure_logging("DEBUG", json=False)
    get_logger("t").debug("visible")
    assert "visible" in capsys.readouterr().err
