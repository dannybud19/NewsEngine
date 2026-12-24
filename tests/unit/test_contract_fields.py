"""New fields of the council's contract step load from rows stored before them."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from newsengine.api.schemas import StoryView
from newsengine.config import DEFAULT_TICKERS, Settings, TickerConfig
from newsengine.models import Alert, BreakerState, Cause, ProviderStatus
from tests.conftest import REPO_ROOT
from tests.unit.store.test_durable import alert

T = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def test_alert_stored_before_the_fields_still_loads() -> None:
    row = json.loads(alert(1).model_dump_json())
    del row["cause"], row["price_stale"]
    old = Alert.model_validate(row)
    assert old.cause is None and old.price_stale is False
    assert old.dedupe_key == alert(1).dedupe_key


def test_alert_fields_round_trip_and_stay_out_of_the_dedupe_key() -> None:
    a = alert(1, cause="possible", price_stale=True)
    again = Alert.model_validate_json(a.model_dump_json())
    assert again.cause is Cause.POSSIBLE and again.price_stale
    assert a.dedupe_key == alert(1).dedupe_key


def test_other_new_fields_have_defaults() -> None:
    p = ProviderStatus(name="finnhub", kind="price", breaker=BreakerState.OPEN)
    assert p.last_error is None
    assert TickerConfig(symbol="x", company="X").executives == []
    view = StoryView(
        id="st_1",
        ticker="NVDA",
        event_type="earnings",
        status="open",
        headline="h",
        one_line="h",
        first_seen=T,
        last_seen=T,
        corroboration="confirmed",
    )
    assert view.sources == []


def test_config_toml_names_the_executives_like_the_defaults() -> None:
    import tomllib

    rows = tomllib.loads((REPO_ROOT / "config.toml").read_text())["tickers"]
    named = {r["symbol"]: r["executives"] for r in rows}
    assert named == {t.symbol: t.executives for t in DEFAULT_TICKERS}
    assert all(len(names) >= 2 for names in named.values())
    # people only: a product here would turn "Azure exits preview" into a CEO exit
    assert not {"Azure", "AWS", "YouTube", "iPhone"} & {n for v in named.values() for n in v}
    assert Settings.model_fields["tickers"].default_factory is not None
