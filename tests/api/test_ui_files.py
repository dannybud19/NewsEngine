"""The page in ``api/ui`` as files: what is served, and what may never be in it [O-89].

These need no browser and run in ``make check``. The page itself is tested in ``tests/ui``
with ``make ui-test``."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from newsengine import wording
from newsengine.api.app import UI_DIR, UI_POLICY, create_app
from newsengine.config import load_settings
from newsengine.models import Session
from newsengine.taxonomy import OUTLET_TIERS, EventType
from tests.conftest import REPO_ROOT

FILES = sorted(p for p in UI_DIR.iterdir() if p.is_file())
FONTS = sorted((UI_DIR / "fonts").glob("*.woff2"))
PAGES = [p for p in FILES if p.suffix == ".html"]
SCRIPTS = [p for p in FILES if p.suffix == ".js"]
TYPES = {".html": "text/html", ".js": "javascript", ".css": "text/css", ".svg": "image/svg+xml"}
TYPES_FONT = {".woff2": "font/woff2"}
SVG_NAMESPACE = "http://www.w3.org/2000/svg"  # a name, never fetched


def ids(paths: list[Path]) -> list[str]:
    return [p.name for p in paths]


def js(name: str) -> str:
    return (UI_DIR / name).read_text(encoding="utf-8")


def keys_of(source: str, name: str) -> set[str]:
    """The keys of one plain ``const NAME = { key: "text", ... };``."""
    found = re.search(rf"const {name} = \{{(.*?)\n\}};", source, re.S)
    assert found, name
    return set(re.findall(r"^\s*(\w+):", found.group(1), re.M))


async def test_every_file_is_served_under_the_policy() -> None:
    app = create_app(load_settings(REPO_ROOT / "config.toml", _env_file=None))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        for path in ["", *(p.name for p in FILES), *(f"fonts/{p.name}" for p in FONTS)]:
            r = await c.get(f"/ui/{path}")
            assert r.status_code == 200, path
            assert {**TYPES, **TYPES_FONT}[Path(path).suffix or ".html"] in r.headers[
                "content-type"
            ], path
            assert r.headers["content-security-policy"] == UI_POLICY
            assert r.headers["cache-control"] == "no-cache"
    assert "font-src 'self'" in UI_POLICY
    assert {p.suffix for p in FILES} == set(TYPES), "a new kind of file needs a type here"


@pytest.mark.parametrize("path", FILES, ids=ids(FILES))
def test_no_outside_address(path: Path) -> None:
    text = path.read_text(encoding="utf-8").replace(SVG_NAMESPACE, "")
    assert not re.search(r"(https?|wss?):?//|[\"'(]//\w|@import", text)


def test_fonts_are_ours_to_serve() -> None:
    """Geist and Geist Mono come with their licence, and nothing asks for another font file."""
    assert [p.name for p in FONTS] == ["geist-mono.woff2", "geist.woff2"]
    assert "SIL OPEN FONT LICENSE Version 1.1" in (UI_DIR / "fonts" / "OFL.txt").read_text("utf-8")
    assert all(p.read_bytes()[:4] == b"wOF2" and p.stat().st_size < 60_000 for p in FONTS)
    asked = set(re.findall(r'url\("([^"]+)"\)', (UI_DIR / "app.css").read_text("utf-8")))
    assert asked == {f"fonts/{p.name}" for p in FONTS}


@pytest.mark.parametrize("path", SCRIPTS, ids=ids(SCRIPTS))
def test_text_from_outside_can_only_become_text(path: Path) -> None:
    banned = (
        r"innerHTML|outerHTML|insertAdjacentHTML|createContextualFragment|DOMParser|setHTML"
        r"|srcdoc|document\.write|\beval\(|new Function|\bimport\("
    )
    assert not re.search(banned, path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", PAGES, ids=ids(PAGES))
def test_pages_have_nothing_inline(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"<style|\sstyle=|\son\w+=|javascript:", text)
    scripts = re.findall(r"<script([^>]*)>(.*?)</script>", text, re.S)
    assert scripts and all('src="' in attrs and not body.strip() for attrs, body in scripts)
    for name in re.findall(r'(?:src|href)="([^"]+)"', text):
        assert (UI_DIR / name).is_file(), name


def test_every_import_exists_and_every_script_is_used() -> None:
    used = {m for p in PAGES for m in re.findall(r'src="([^"]+)"', p.read_text("utf-8"))}
    for path in SCRIPTS:
        for name in re.findall(r'(?:from|import) "([^"]+)"', path.read_text("utf-8")):
            assert name.startswith("./") and (UI_DIR / name).is_file(), (path.name, name)
            used.add(name.removeprefix("./"))
    assert used == {p.name for p in SCRIPTS}


@pytest.mark.parametrize("path", FILES, ids=ids(FILES))
def test_no_long_dashes(path: Path) -> None:
    assert not re.search("[\u2013\u2014]", path.read_text(encoding="utf-8"))


def test_words_match_the_engine() -> None:
    """The page prints the engine's reason. These are the few words it has to know itself."""
    text = js("text.js")
    assert f'NO_CAUSE = "{wording.NO_CAUSE_YET}"' in text
    assert 'NO_STORY = "No clear news yet."' in text  # O-92
    assert f'unit: "{wording.NO_LIVE_PRICE}"' in text
    assert keys_of(text, "EVENT") == {e.value for e in EventType}
    assert keys_of(text, "SESSION") == {s.value for s in Session}
    assert set(OUTLET_TIERS) <= keys_of(text, "OUTLETS")
