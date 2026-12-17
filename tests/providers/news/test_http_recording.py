"""News adapters through make_client + Recorder: no secret reaches disk [O-32, O-45]."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.config import DEFAULT_TICKERS
from newsengine.providers.http import DEFAULT_TIMEOUT, make_client
from newsengine.providers.news import EdgarFilings, FinnhubNews
from newsengine.providers.news.edgar import GETCURRENT_URL
from newsengine.recording.recorder import Recorder
from newsengine.reliability.errors import TransientError
from tests.providers.news.conftest import fixture_bytes

UA = "NewsEngine Danny-Test danny.test@example.com"
KEY = "fh-secret-key-123456"


def _all_lines(root: Path) -> str:
    return "\n".join(p.read_text() for p in root.rglob("*.jsonl"))


@respx.mock
async def test_recorded_lines_hold_no_secrets(tmp_path: Path, clock: FakeClock) -> None:
    respx.get(GETCURRENT_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("edgar", "getcurrent_4.atom"))
    )
    respx.get("https://finnhub.io/api/v1/company-news").mock(
        return_value=httpx.Response(200, json=[])
    )
    edgar_rec = Recorder(tmp_path, clock, "edgar", secrets=[UA, KEY])
    fh_rec = Recorder(tmp_path, clock, "finnhub_news", secrets=[UA, KEY])
    edgar_client = make_client("edgar", recorder=edgar_rec)
    fh_client = make_client("finnhub_news", recorder=fh_rec)
    ciks = {t.symbol: t.cik for t in DEFAULT_TICKERS if t.cik}
    since = clock.now() - timedelta(hours=2)
    await EdgarFilings(edgar_client, UA, ciks, clock=clock, forms=("4",)).get_news(["NVDA"], since)
    await FinnhubNews(fh_client, KEY, clock=clock, market_categories=()).get_news(["NVDA"], since)
    text = _all_lines(tmp_path)
    assert text.count("\n") >= 1
    assert UA not in text and "danny.test@example.com" not in text
    assert KEY not in text
    assert "NewsEngine <redacted>" in text  # the SEC User-Agent is scrubbed, not dropped
    await edgar_client.aclose()
    await fh_client.aclose()


@respx.mock
async def test_transport_errors_are_recorded_and_mapped(tmp_path: Path, clock: FakeClock) -> None:
    respx.get("https://finnhub.io/api/v1/company-news").mock(
        side_effect=httpx.ConnectTimeout("slow")
    )
    rec = Recorder(tmp_path, clock, "finnhub_news", secrets=[KEY])
    client = make_client("finnhub_news", recorder=rec)
    assert client.timeout == DEFAULT_TIMEOUT
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())
    with pytest.raises(TransientError) as exc:
        await fh.get_news(["NVDA"], clock.now() - timedelta(hours=1))
    assert exc.value.is_connect
    text = _all_lines(tmp_path)
    assert '"error": "ConnectTimeout"' in text and KEY not in text
    await client.aclose()
