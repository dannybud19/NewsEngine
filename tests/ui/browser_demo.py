"""One whole demo day against the real engine, at 60 times the speed (about 12 minutes). The
page stays open all day, then the engine is stopped with Ctrl-C, killed and started again.
Run it with ``make ui-demo``."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import REPO_ROOT
from tests.integration.test_serve_process import free_port
from tests.ui.conftest import Open, expect_state, open_alerts, pill_state


class Demo:
    def __init__(self, state: Path) -> None:
        self.port = int(os.environ.get("NEWSENGINE_UI_PORT") or free_port())
        self.url = f"http://127.0.0.1:{self.port}"
        self.state = state
        self.start()

    def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
        argv = [sys.executable, "-m", "newsengine", "serve", "--demo", "--speed", "60"]
        argv += ["--port", str(self.port), "--state-dir", str(self.state)]
        out = subprocess.DEVNULL
        self.proc = subprocess.Popen(argv, cwd=REPO_ROOT, env=env, stdout=out, stderr=out)
        for _ in range(300):
            try:
                if httpx.get(f"{self.url}/healthz", timeout=2).status_code == 200:
                    return
            except httpx.TransportError:
                time.sleep(0.1)
        raise AssertionError("the demo did not start")

    def now(self) -> datetime:
        return datetime.fromisoformat(httpx.get(f"{self.url}/health", timeout=10).json()["now"])

    def wait(self, clock: str, day: int = 16) -> None:
        hour, minute = map(int, clock.split(":"))
        while (now := self.now()) < now.replace(day=day, hour=hour, minute=minute, second=0):
            time.sleep(0.5)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[Demo]:
    found = Demo(tmp_path)
    yield found
    found.stop()


WATCH = """() => { window.log = []; const pill = document.querySelector('#pill');
  const note = () => { const s = pill.dataset.state, last = log[log.length - 1];
    if (!last || last.state !== s) log.push({ state: s, at: performance.now(), text: '' });
    log[log.length - 1].text = pill.innerText; };
  new MutationObserver(note).observe(pill, { subtree: true, childList: true, characterData: true,
    attributes: true, attributeFilter: ['data-state'] }); note(); }"""


def test_one_day(demo: Demo, open_page: Open) -> None:
    page = open_page(demo, "/ui/?s=AAPL", errors_expected=True)
    page.evaluate(WATCH)
    cdp = page.context.new_cdp_session(page)
    shots = Path(os.environ["NEWSENGINE_UI_SHOTS"]) if "NEWSENGINE_UI_SHOTS" in os.environ else None

    def shot(name: str) -> None:
        if shots:
            page.screenshot(path=shots / f"{name}.png")

    def grown() -> list[dict[str, Any]]:
        return [x for x in page.evaluate("log") if x["state"] == "alert"]

    def memory() -> tuple[int, int]:
        cdp.send("HeapProfiler.collectGarbage")
        nodes = page.evaluate("document.querySelectorAll('*').length")
        return cdp.send("Runtime.getHeapUsage")["usedSize"], nodes

    assert "Replay 16 Dec" in page.inner_text("#top")
    expect_state(page, "alert", 60_000)
    page.wait_for_timeout(400)
    shot("demo-1452-nvda-alert")
    text = page.inner_text("#pill")
    assert "NVDA" in text and "since the news" in text
    expect_state(page, "missed", 10_000)
    first = page.evaluate("log").copy()
    opened = next(i for i, x in enumerate(first) if x["state"] == "alert")
    assert 6500 < first[opened + 1]["at"] - first[opened]["at"] < 8500

    demo.wait("15:25")
    page.wait_for_selector("#news-list li .headline", timeout=10_000)  # "could double"
    page.wait_for_selector("#why >> text=Minor stories are in the news list.", timeout=10_000)
    assert "cause" not in page.inner_text("#why") and len(grown()) == 1
    before = memory()

    page.wait_for_selector("#pill[data-state=alert] >> text=AMZN", timeout=60_000)
    demo.wait("16:27")
    page.keyboard.press("5")
    page.wait_for_selector("#why >> text=found 17 min after the move", timeout=10_000)
    assert page.inner_text("#why").count("1 outlet") == 1
    assert len(grown()) == 2, "the later story changed the text and did not grow the pill"
    shot("demo-1627-amzn-terminal")

    expect_state(page, "alert", 90_000)
    shot("demo-1717-market-wide-alert")
    demo.wait("17:40")
    open_alerts(page)
    page.wait_for_timeout(500)
    shot("demo-1740-digest")
    rows = page.locator(".row").all_inner_texts()
    assert any("AAPL" in r and "GOOGL" in r and "MSFT" in r for r in rows)
    assert any("NVDA" in r for r in rows) and any("AMZN" in r for r in rows)
    assert len(rows) == 3, "no separate GOOGL or MSFT price row"
    page.keyboard.press("d")
    expect_state(page, "rest")

    demo.wait("22:35")
    page.wait_for_timeout(3000)
    assert len(grown()) == 3, "results after hours never grow the pill"
    assert pill_state(page) == "rest" and "in digest" in page.inner_text("#pill")
    page.keyboard.press("3")
    page.keyboard.press("d")
    page.wait_for_selector(".row >> text=since today's close")
    page.wait_for_timeout(400)
    shot("demo-2235-digest-held-back")
    page.keyboard.press("d")

    # Delivering a digest touches its rows. The reason must stay with the newest alert.
    demo.wait("00:15", day=17)
    page.wait_for_timeout(3000)
    for key, words in (("1", "since the news"), ("3", "+5.5%"), ("4", "Market-wide")):
        page.keyboard.press(key)
        page.wait_for_selector(f"#why >> text={words}", timeout=5000)
    # GOOGL's own move when the group fell, not the -4.3% of the one that fell most.
    assert "GOOGL" in page.inner_text("#why .facts") and "-4.3%" not in page.inner_text("#why")

    demo.wait("01:10", day=17)
    page.wait_for_timeout(3000)
    assert "Market closed" in page.inner_text("#top")
    assert "old" not in page.inner_text("#watchlist") and page.is_hidden("#notice")
    shot("demo-0110-market-closed")
    after = memory()
    print(json.dumps({"heap": [before[0], after[0]], "elements": [before[1], after[1]]}))
    assert after[0] < before[0] * 1.5 + 1_000_000 and after[1] < before[1] * 1.5

    # Ctrl-C with the page open, then a kill, and each time the page finds the engine again.
    for sig in (signal.SIGINT, signal.SIGKILL):
        began = time.monotonic()
        demo.proc.send_signal(sig)
        demo.proc.wait(timeout=60)
        took = time.monotonic() - began
        print(f"{sig.name}: stopped after {took:.1f} s, load {os.getloadavg()[0]:.1f}")
        assert took < 5, "a very busy machine can cause this too: see the load above"
        # An alert of the replayed day may be unread again: its name stays, with a "!" beside it.
        page.wait_for_selector("body[data-conn=offline]", timeout=10_000)
        page.wait_for_function(
            "() => document.querySelector('#pill').textContent.includes('offline')", timeout=5000
        )
        page.wait_for_timeout(400)
        assert page.is_visible("#plot svg") and page.is_visible("#notice")
        shot(f"demo-offline-{sig.name.lower()}")
        demo.start()
        page.wait_for_selector("body[data-conn=live]", timeout=10_000)
        print(f"after the restart: {page.inner_text('#notice')!r}")
        # A fresh start may say for a moment that price alerts are on hold. That is true then.
        page.wait_for_function("() => document.querySelector('#notice').hidden", timeout=20_000)
