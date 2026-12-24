"""CLI: ``check-config`` and ``serve`` wiring, including the keyless demo (P8a)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from newsengine import cli
from newsengine.config import Settings
from newsengine.recording.replay import load_lines
from tests.fakes import fixture_day


def test_check_config_masks_secrets(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", "real-looking-secret-value-123")
    assert cli.main(["check-config"]) == 0
    out = capsys.readouterr().out
    assert "real-looking-secret-value-123" not in out
    data = json.loads(out)
    assert data["config"]["finnhub_api_key"] == "***"
    assert data["config"]["api"]["host"] == "127.0.0.1"  # O-05: localhost only
    assert data["enabled"]["price"]["finnhub"] is True
    assert data["enabled"]["price"]["alpaca"] is False
    assert data["enabled"]["news"]["finnhub_news"] is True


def test_demo_settings_use_placeholders_and_fixture_start() -> None:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    demo = cli.demo_settings(base, "/tmp/demo-state")
    assert demo.app.record is False and demo.app.state_dir == "/tmp/demo-state"
    assert demo.providers.price.chain == ["finnhub", "alpaca"]
    assert demo.providers.news.media_chain == ["finnhub_news"]
    assert demo.summariser.enabled is False and demo.clustering.embedder == "hashing"
    assert demo.has_secret("finnhub_api_key") and not demo.has_secret("anthropic_api_key")
    lines = load_lines(fixture_day.FIXTURE_DIR)
    assert cli.demo_start(lines) >= fixture_day.START
    with pytest.raises(SystemExit):
        cli.demo_start([])


def test_serve_demo_wires_engine_and_binds_localhost(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    seen: dict[str, Any] = {}

    async def fake_serve(self: uvicorn.Server) -> None:
        seen["host"], seen["port"] = self.config.host, self.config.port
        seen["app"] = self.config.app

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    # sockets are blocked here; tests/integration/test_serve_process.py takes the real port
    monkeypatch.setattr("newsengine.api.server.bind_sockets", lambda host, port: [])
    rc = cli.main(
        [
            "serve",
            "--demo",
            "--demo-dir",
            str(fixture_day.FIXTURE_DIR),
            "--state-dir",
            str(clean_env / "state"),
            "--port",
            "8899",
        ]
    )
    assert rc == 0
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8899
    engine = seen["app"].state.engine
    assert [p.name for p in engine.providers.price] == ["finnhub", "alpaca"]
    assert engine.snapshot is not None
    engine.localdb.close()


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "example.com"])
def test_serve_refuses_non_loopback_without_unsafe_bind(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    import uvicorn

    async def never(self: uvicorn.Server) -> None:  # pragma: no cover - must not be reached
        raise AssertionError("server started")

    monkeypatch.setattr(uvicorn.Server, "serve", never)
    with pytest.raises(SystemExit, match="refusing to bind"):
        cli.main(["serve", "--host", host, "--state-dir", str(clean_env / "s")])
    monkeypatch.setenv("NE_API__HOST", host)  # the config path is checked the same way
    with pytest.raises(SystemExit, match="refusing to bind"):
        cli.main(["serve", "--state-dir", str(clean_env / "s")])


def test_unsafe_bind_is_allowed_loudly(capsys: pytest.CaptureFixture[str]) -> None:
    for ok in ("127.0.0.1", "::1", "localhost", "127.0.0.2"):
        cli.check_bind(ok, unsafe=False)
    cli.check_bind("0.0.0.0", unsafe=True)
    assert "WARNING" in capsys.readouterr().err


def test_feed_command_uses_configured_api(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import newsengine.feed as feed_mod
    from newsengine.cli import feed_url

    got: list[str] = []
    monkeypatch.setattr(feed_mod, "main", lambda url: got.append(url) or 0)
    assert cli.main(["feed"]) == 0
    assert cli.main(["feed", "--url", "http://127.0.0.1:9999/stream"]) == 0
    assert got == ["http://127.0.0.1:8787/stream", "http://127.0.0.1:9999/stream"]

    docker = Settings(_env_file=None, api={"host": "0.0.0.0", "port": 8787})
    assert feed_url(docker) == "http://127.0.0.1:8787/stream"  # never the wildcard
    v6 = Settings(_env_file=None, api={"host": "::1", "port": 1})
    assert feed_url(v6) == "http://[::1]:1/stream"
