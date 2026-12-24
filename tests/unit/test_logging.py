from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from newsengine.logging import (
    MASK,
    RotatingFile,
    SecretMasker,
    configure_logging,
    get_logger,
    route_stdlib_logging,
)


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


def test_rotating_file_keeps_three_private_files(tmp_path: Path) -> None:
    f = RotatingFile(tmp_path / "logs" / "engine.log", max_bytes=100, keep=3)
    for i in range(30):
        f.write(f"line {i:02d} {'x' * 20}\n")
    f.close()
    names = ["engine.log", "engine.log.1", "engine.log.2"]
    assert sorted(p.name for p in (tmp_path / "logs").iterdir()) == names
    text = "".join((tmp_path / "logs" / n).read_text() for n in reversed(names))
    assert [int(x.split()[1]) for x in text.splitlines()] == list(range(21, 30))
    for n in names:
        path = tmp_path / "logs" / n
        assert path.stat().st_size <= 100 and path.stat().st_mode & 0o777 == 0o600


def test_rotating_file_never_raises(tmp_path: Path) -> None:
    (tmp_path / "file").touch()
    f = RotatingFile(tmp_path / "file" / "engine.log")  # not a folder
    assert f.write("lost\n") == 5


def test_log_file_is_dated_and_masked(tmp_path: Path) -> None:
    sink = RotatingFile(tmp_path / "engine.log")
    configure_logging("INFO", json=False, known_secrets=["sk-live-999"], sink=sink)
    route_stdlib_logging("INFO", json=False, sink=sink)
    get_logger("t").warning("hello", url="https://x/?token=sk-live-999")
    logging.getLogger("uvicorn.error").warning("from uvicorn sk-live-999")
    text = (tmp_path / "engine.log").read_text()
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[warning", text)
    assert "from uvicorn" in text and "sk-live" not in text
