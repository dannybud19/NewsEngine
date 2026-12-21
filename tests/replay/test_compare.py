"""Two-config compare: "change 4% to 3%, replay, compare" (P9a) [D-14, O-46]."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from newsengine import cli
from newsengine.config import Settings
from newsengine.replay import compare as compare_mod
from newsengine.replay.compare import (
    CompareTable,
    compare,
    config_diff,
    load_config,
    with_overrides,
)
from newsengine.replay.labels import load_labels
from newsengine.replay.runner import config_hash
from tests.fakes import fixture_day
from tests.replay.shared import FIXTURE_DIR, LABELS


@pytest.mark.slow
async def test_trigger_4_vs_3(tmp_path: Path) -> None:
    base = fixture_day.settings()
    trial = with_overrides(base, ["price.trigger_pct=3"])
    table = await compare(
        [("fixture-day", FIXTURE_DIR)], base, trial, load_labels(LABELS), out_dir=tmp_path
    )
    assert [r.name for r in table.rows] == ["base", "trial"]
    b, t = table.rows[0].metrics, table.rows[1].metrics
    assert t.interrupts >= b.interrupts
    assert b.recall == 1.0 and b.precision == 1.0 and b.duplicate_rate == 0.0
    # O-71(f): keep both interrupts at 3%, listing AAPL only once.
    assert t.duplicate_rate == 0.0 and t.interrupts == b.interrupts + 1
    trial_rows = tmp_path / "trial" / "fixture-day" / "alerts.jsonl"
    rows = [json.loads(line) for line in trial_rows.read_text().splitlines()]
    [group] = [a for a in rows if a["kind"] == "market_wide"]
    [apple] = [a for a in rows if a["tickers"] == ["AAPL"]]
    assert group["tier"] == apple["tier"] == "interrupt"
    assert group["members"] == ["MSFT", "GOOGL"] and apple["ladder_level"] == 4
    assert table.changed == {"price.trigger_pct": (4.0, 3.0)}
    text = table.render()
    for col in ("recall", "precision", "alerts/day", "dup rate", "Claude calls", "replay misses"):
        assert col in text
    assert all(line.endswith("| 0 |") for line in text.splitlines()[2:])  # no misses
    lines = text.splitlines()
    assert (
        len(lines) == 4
        and lines[2].startswith("| base | 4.00")
        and lines[3].startswith("| trial | 3.00")
    )
    assert table.rows[0].config_hash != table.rows[1].config_hash
    md = (tmp_path / "compare.md").read_text()
    assert "## What changed" in md and "| price.trigger_pct | 4.00 | 3.00 |" in md
    data = json.loads((tmp_path / "compare.json").read_text())
    assert [r["name"] for r in data["rows"]] == ["base", "trial"]
    assert (tmp_path / "base" / "fixture-day" / "alerts.jsonl").is_file()
    assert (tmp_path / "trial" / "fixture-day" / "report.md").is_file()


def test_with_overrides_and_diff() -> None:
    base = Settings(_env_file=None)
    trial = with_overrides(base, {"price.trigger_pct": 3.0, "alerts.max_interrupts_per_day": 4})
    assert trial.price.trigger_pct == 3.0
    assert set(config_diff(base, trial)) == {"price.trigger_pct", "alerts.max_interrupts_per_day"}
    assert with_overrides(base, ["price.ladder=[3, 6, 9]"]).price.ladder == [3.0, 6.0, 9.0]
    assert with_overrides(base, ["app.log_json=false"]).app.log_json is False
    with pytest.raises(ValueError, match="unknown config key"):
        with_overrides(base, ["price.nope=1"])
    with pytest.raises(ValueError, match="unknown config section"):
        with_overrides(base, ["nope.trigger_pct=1"])
    with pytest.raises(ValueError, match=r"section\.key=value"):
        with_overrides(base, ["price.trigger_pct"])


def test_load_config_reads_toml_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dotenv_line = "=".join(("FINNHUB_API_KEY", "x"))  # a .env a replay must not read
    (tmp_path / ".env").write_text(dotenv_line + "\n")
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "trial.toml"
    p.write_text("[price]\ntrigger_pct = 3.0\n")
    cfg = load_config(p)
    assert cfg.price.trigger_pct == 3.0 and not cfg.has_secret("finnhub_api_key")
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "missing.toml")


# ------------------------------------------------------------------ CLI wiring
def _fake_table() -> CompareTable:
    return CompareTable(rows=[], changed={})


def test_cli_compare_with_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    async def fake_compare(days: Any, base: Any, trial: Any, labels: Any, **kw: Any) -> Any:
        seen.update(days=days, base=base, trial=trial, labels=labels, out=kw["out_dir"])
        return _fake_table()

    monkeypatch.setattr(compare_mod, "compare", fake_compare)
    monkeypatch.chdir(tmp_path)
    code = cli.main(
        [
            "compare",
            "--dir",
            str(FIXTURE_DIR),
            "--labels",
            str(LABELS),
            "--set",
            "price.trigger_pct=3",
            "--out",
            str(tmp_path / "o"),
        ]
    )
    assert code == 0
    assert seen["days"] == [("fixture-day", FIXTURE_DIR)]
    assert isinstance(seen["trial"], Settings) and seen["trial"].price.trigger_pct == 3.0
    assert len(seen["labels"]) == 6 and seen["out"] == tmp_path / "o"
    assert "Config compare" in capsys.readouterr().out


def test_cli_replay_compare_alias_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    async def fake_compare(days: Any, base: Any, trial: Any, labels: Any, **kw: Any) -> Any:
        seen.update(days=days, base=base, trial=trial, labels=labels)
        return _fake_table()

    monkeypatch.setattr(compare_mod, "compare", fake_compare)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "base.toml").write_text("[price]\ntrigger_pct = 4.0\n")
    (tmp_path / "trial.toml").write_text("[price]\ntrigger_pct = 3.0\n")
    argv = ["replay", "--days", "2026-12-15..2026-12-16", "--recordings", str(tmp_path)]
    code = cli.main([*argv, "--compare", "base.toml", "trial.toml"])
    assert code == 0
    assert seen["base"] == Path("base.toml") and seen["trial"] == Path("trial.toml")
    assert [d for d, _ in seen["days"]] == ["2026-12-15", "2026-12-16"]
    assert seen["labels"] is None
    # no trial at all
    assert cli.main(["compare", "--dir", str(FIXTURE_DIR)]) == 2
    assert "give a trial config" in capsys.readouterr().err


def test_cli_replay_missing_day_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    code = cli.main(["replay", "--day", "2026-12-01", "--recordings", str(tmp_path)])
    assert code == 1
    assert "no recorded days" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        (["--labels", "missing.yaml"], "missing.yaml"),
        (["--labels", "bad.yaml"], "bad.yaml line 2: must_alert must be true or false"),
        (["--config", "nope.toml"], "config not found"),
    ],
)
def test_cli_bad_inputs_one_line_no_traceback(
    clean_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    needle: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bad.yaml").write_text(
        '- symbol: NVDA\n  must_alert: ture\n  start: "2026-12-16T15:00:00Z"\n'
    )
    code = cli.main(["replay", "--dir", str(FIXTURE_DIR), *extra])
    err = capsys.readouterr().err
    assert code == 2 and needle in err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1


def test_cli_compare_bad_set_is_one_line(
    clean_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    code = cli.main(["compare", "--dir", str(FIXTURE_DIR), "--set", "price.nope=3"])
    err = capsys.readouterr().err
    assert code == 2 and "unknown config key" in err and len(err.strip().splitlines()) == 1


def test_env_never_changes_a_replay_config_or_its_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "base.toml"
    p.write_text("[price]\ntrigger_pct = 4.0\n")
    before = load_config(p)
    h_before = config_hash(before)
    monkeypatch.setenv("NE_PRICE__TRIGGER_PCT", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("MONGODB_URI", "x")
    after = load_config(p)
    assert after.price.trigger_pct == 4.0
    assert not after.has_secret("anthropic_api_key") and not after.has_secret("mongodb_uri")
    assert config_hash(after) == h_before
    trial = with_overrides(after, ["price.trigger_pct=3"])
    assert trial.price.trigger_pct == 3.0 and not trial.has_secret("anthropic_api_key")
    # a secret set directly still never reaches the hash
    keyed = after.model_copy(update={"anthropic_api_key": SecretStr("x")})
    assert config_hash(keyed) == h_before


def test_cli_warns_about_ignored_env_overrides(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    async def fake_compare(days: Any, base: Any, trial: Any, labels: Any, **kw: Any) -> Any:
        seen.update(base=base, trial=trial)
        return _fake_table()

    monkeypatch.setattr(compare_mod, "compare", fake_compare)
    monkeypatch.setenv("NE_PRICE__TRIGGER_PCT", "1")
    code = cli.main(["compare", "--dir", str(FIXTURE_DIR), "--set", "price.trigger_pct=3"])
    assert code == 0
    err = capsys.readouterr().err
    assert "ignoring environment overrides NE_PRICE__TRIGGER_PCT" in err
    assert seen["base"].price.trigger_pct == 4.0 and seen["trial"].price.trigger_pct == 3.0


def test_compare_markdown_warns_on_misses() -> None:
    from newsengine.replay.compare import CompareRow
    from newsengine.replay.metrics import compute

    m = compute([], None)
    table = CompareTable(
        rows=[CompareRow("base", "h1", m, ["d"], 0), CompareRow("trial", "h2", m, ["d"], 7)]
    )
    md = table.markdown()
    assert "replay misses" in md and "trial=7" in md and "WARNING" in md
    assert "| n/a |" in table.render()  # no labels: recall/precision n/a


def test_replay_configs_never_open_dotenv(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins
    import io

    (clean_env / ".env").write_text("x\n")
    (clean_env / "base.toml").write_text("[price]\ntrigger_pct = 4.0\n")
    real_open = builtins.open
    opened: list[str] = []

    def spy(file: Any, *a: Any, **k: Any) -> Any:
        if str(file).endswith(".env"):
            opened.append(str(file))
        return real_open(file, *a, **k)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    cfg = load_config(clean_env / "base.toml")
    with_overrides(cfg, ["price.trigger_pct=3"])
    from newsengine.replay.runner import replay_settings, settings_from_toml

    replay_settings(cfg, {"finnhub"})
    settings_from_toml(None)
    assert opened == []
