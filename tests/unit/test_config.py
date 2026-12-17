from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from newsengine.config import MASK, SECRET_FIELDS, Settings, load_settings
from tests.conftest import REPO_ROOT

REPO_TOML = REPO_ROOT / "config.toml"


def _assert_decision_defaults(s: Settings) -> None:
    assert s.symbols == ["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"]  # D-01
    assert s.price.trigger_pct == 4.0  # D-06
    assert s.price.early_bar_pct == 1.5  # D-08, O-35
    assert s.price.ladder == [4.0, 7.0, 10.0]  # O-13
    assert s.price.rearm_below_pct == 3.0  # O-13
    assert s.price.market_wide_min_tickers == 3  # O-24
    assert s.price.market_wide_window_min == 10  # O-24
    assert s.price.split_guard_pct == 40.0  # O-32
    assert s.price.market_wide_peer_frac == 0.75  # O-50
    assert s.price.price_only_hold_polls == 1  # O-40
    assert s.alerts.hourly_cap_exempt_ladder_pct == 7.0  # O-40, O-49
    assert s.price.disagreement_pp == 0.5  # O-26
    assert s.scoring.heavy_news == 55.0  # O-13
    assert s.scoring.roundup_min_tickers == 3  # O-23
    assert s.scoring.velocity_window_min == 30  # O-23
    assert s.summariser.model == "claude-sonnet-5-5"  # O-02
    assert s.summariser.max_calls_per_day == 30  # O-28
    assert s.summariser.daily_budget_usd == 0.50  # O-03
    assert s.summariser.monthly_budget_usd == 8.0  # O-03
    assert s.alerts.critical_news_interrupts is True  # O-33
    assert s.alerts.quiet_hours_breakthrough == []  # O-01
    assert s.alerts.ticker_cooldown_min == 60
    assert (s.alerts.max_interrupts_per_hour, s.alerts.max_interrupts_per_day) == (2, 6)
    assert s.quiet_hours.tz == "Europe/London"  # D-17
    assert (s.quiet_hours.start, s.quiet_hours.end) == ("09:00", "18:00")
    assert s.api.host == "127.0.0.1"  # O-05
    assert s.storage.backend == "auto"  # O-12, D-23: memory unless MONGODB_URI is set (P9b)
    assert s.providers.price.sticky_s == 300  # O-26
    assert s.providers.news.fan_in == 2  # O-26


def test_defaults_match_decisions(clean_env: Path) -> None:
    # Built-in defaults (no config.toml in the temp cwd, no .env)
    _assert_decision_defaults(load_settings(_env_file=None))


def test_repo_config_toml_matches_decisions(clean_env: Path) -> None:
    _assert_decision_defaults(load_settings(REPO_TOML, _env_file=None))


def test_cut_providers_not_in_defaults(clean_env: Path) -> None:
    for s in (load_settings(_env_file=None), load_settings(REPO_TOML, _env_file=None)):
        assert "twelvedata" not in s.providers.price.chain
        assert "gdelt" not in s.providers.news.enrichers
        assert "potion" not in s.clustering.thresholds


def test_env_overrides_toml(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toml = clean_env / "c.toml"
    toml.write_text("[price]\ntrigger_pct = 3.0\n")
    assert load_settings(toml, _env_file=None).price.trigger_pct == 3.0
    monkeypatch.setenv("NE_PRICE__TRIGGER_PCT", "5")
    assert load_settings(toml, _env_file=None).price.trigger_pct == 5.0
    # init kwargs beat everything
    assert load_settings(toml, _env_file=None, price={"trigger_pct": 6}).price.trigger_pct == 6.0


def test_default_toml_is_cwd_config(clean_env: Path) -> None:
    (clean_env / "config.toml").write_text("[api]\nport = 9999\n")
    assert load_settings(_env_file=None).api.port == 9999


def test_missing_secrets_do_not_crash(clean_env: Path) -> None:
    s = load_settings(_env_file=None)
    assert s.finnhub_api_key is None
    assert s.anthropic_api_key is None
    assert s.mongodb_uri is None
    assert not s.has_secret("finnhub_api_key")


def test_blank_secret_is_none(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", "   ")
    assert load_settings(_env_file=None).finnhub_api_key is None


def test_masked_dump_hides_secrets(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", "sk-test-123")
    s = load_settings(_env_file=None)
    assert s.finnhub_api_key is not None
    assert s.finnhub_api_key.get_secret_value() == "sk-test-123"
    dumped = s.masked_dump()
    assert "sk-test-123" not in repr(dumped)
    assert "sk-test-123" not in repr(s)
    assert "sk-test-123" not in str(s)
    assert dumped["finnhub_api_key"] == MASK
    assert dumped["anthropic_api_key"] is None
    assert set(SECRET_FIELDS) <= set(dumped)


def test_dotenv_secrets_and_stray_key_load(clean_env: Path) -> None:
    """A .env with unprefixed secrets plus a key for some other tool loads under extra=forbid."""
    env = clean_env / ".env"
    env.write_text(
        "FINNHUB_API_KEY=from-dotenv\n"
        'SEC_USER_AGENT="NewsEngine someone someone@example.com"\n'
        "SOME_OTHER_TOOL_TOKEN=whatever\n"
        "NE_PRICE__TRIGGER_PCT=4.5\n"
    )
    s = load_settings()
    assert s.finnhub_api_key is not None
    assert s.finnhub_api_key.get_secret_value() == "from-dotenv"
    assert s.price.trigger_pct == 4.5
    assert "someone@example.com" not in repr(s.masked_dump())


def test_unknown_section_rejected(clean_env: Path) -> None:
    toml = clean_env / "bad.toml"
    toml.write_text("[price]\ntrigger_pctt = 3.0\n")
    with pytest.raises(ValidationError):
        load_settings(toml, _env_file=None)


def test_googl_aliases_present(clean_env: Path) -> None:
    for s in (load_settings(_env_file=None), load_settings(REPO_TOML, _env_file=None)):
        googl = s.ticker("googl")
        assert googl is not None
        assert {"GOOG", "Alphabet", "Google"} <= set(googl.aliases)
        assert s.ticker("TSLA") is None
