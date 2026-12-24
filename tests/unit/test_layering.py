"""Imports only point down the layer table in ARCH 2.1 (retention lives in engine/, P1-E)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

SRC = REPO_ROOT / "src" / "newsengine"

LAYERS: dict[str, int] = {
    # 0 foundation (no I/O)
    "": 0,  # the package root, newsengine/__init__.py
    "models": 0,
    "taxonomy": 0,
    "config": 0,
    "clock": 0,
    "logging": 0,
    "wording": 0,  # the user-facing sentences; the SEC adapter needs them too
    # 1 persistence
    "store": 1,
    "localdb": 1,
    "lock": 1,  # planned: one engine per state folder (council B13)
    # 2 ingestion kit
    "providers": 2,
    "recording": 2,
    "reliability": 2,
    "scheduling": 2,
    "market": 2,
    # 3 understanding
    "cluster": 3,
    "classify": 3,
    "news": 3,
    "prices": 3,
    # 4 decisions and output
    "alerts": 4,
    "summarise": 4,
    "digest": 4,
    "scoring": 4,
    "bus": 4,
    # 5 wiring (engine/retention.py included)
    "engine": 5,
    # 6 entry points
    "cli": 6,
    "__main__": 6,
    "api": 6,  # api/ui included
    "golive": 6,  # planned: doctor, setup, service, log rotation, menu bar (council W6)
    "feed": 6,
    "replay": 6,
}


def top_module(dotted: str) -> str:
    """'newsengine.store.memory' -> 'store'; 'newsengine' -> ''."""
    parts = dotted.split(".")
    assert parts[0] == "newsengine", dotted
    return parts[1] if len(parts) > 1 else ""


def module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def internal_imports(source: str, mod: str, is_package: bool) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "newsengine"]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = mod.split(".") if is_package else mod.split(".")[:-1]
                base = base[: len(base) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            if target.split(".")[0] == "newsengine":
                found.append(target)
    return found


def violations(root: Path) -> list[str]:
    bad: list[str] = []
    for path in sorted(root.rglob("*.py")):
        mod = module_name(path, root)
        top = top_module(mod)
        if top not in LAYERS:
            bad.append(f"{mod}: not in the layer table (add it to ARCH 2.1 and LAYERS)")
            continue
        for target in internal_imports(path.read_text(), mod, path.name == "__init__.py"):
            dep = top_module(target)
            if dep not in LAYERS:
                bad.append(f"{mod} imports unknown module {target}")
            elif LAYERS[dep] > LAYERS[top]:
                bad.append(f"{mod} (layer {LAYERS[top]}) imports {target} (layer {LAYERS[dep]})")
    return bad


def test_lower_layers_do_not_import_higher() -> None:
    assert violations(SRC) == []


def test_checker_catches_upward_import(tmp_path: Path) -> None:
    pkg = tmp_path / "newsengine"
    (pkg / "store").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "models.py").write_text("from newsengine.store import x\n")
    (pkg / "store" / "__init__.py").write_text("from .memory import y\nfrom ..engine import z\n")
    (pkg / "mystery.py").write_text("")
    bad = violations(pkg)
    assert any("newsengine.models (layer 0) imports newsengine.store" in b for b in bad)
    assert any("newsengine.store (layer 1) imports newsengine.engine" in b for b in bad)
    assert any("mystery: not in the layer table" in b for b in bad)
    assert not any("store.memory" in b for b in bad)


@pytest.mark.parametrize("name", ["store", "models"])
def test_layer_table_covers_existing(name: str) -> None:
    assert name in LAYERS
