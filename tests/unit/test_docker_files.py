"""Static checks of the Docker files (P8b, ARCH 18) [O-29, O-05, D-09].

Docker cannot run on the build box (D-23), so these parse the files instead: the port is
published on the host's loopback only, the server listens on 0.0.0.0 inside the container
through the explicit ``--unsafe-bind`` path, the container is non-root, the healthcheck hits
``/healthz``, and no secret can end up in the image.
"""

from __future__ import annotations

import re
import shlex
from typing import Any

import yaml

from newsengine.cli import _parser, check_bind
from newsengine.config import SECRET_FIELDS
from tests.conftest import REPO_ROOT

DOCKERFILE = (REPO_ROOT / "Dockerfile").read_text()
COMPOSE: dict[str, Any] = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
DOCKERIGNORE = (REPO_ROOT / ".dockerignore").read_text().split()
SECRET_ENV = {
    "FINNHUB_API_KEY",
    "ALPACA_API_KEY_ID",
    "ALPACA_API_SECRET_KEY",
    "MASSIVE_API_KEY",
    "SEC_USER_AGENT",
    "ANTHROPIC_API_KEY",
    "MONGODB_URI",
}


def _instructions() -> list[tuple[str, str]]:
    """Dockerfile instructions with line continuations joined, comments dropped."""
    joined = re.sub(r"\\\n", " ", DOCKERFILE)
    out = []
    for line in joined.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        op, _, rest = line.partition(" ")
        out.append((op.upper(), rest.strip()))
    return out


def _service() -> dict[str, Any]:
    svc: dict[str, Any] = COMPOSE["services"]["newsengine"]
    return svc


def test_compose_publishes_localhost_only() -> None:
    svc = _service()
    assert svc["ports"] == [
        "127.0.0.1:${NE_API__PORT:-8787}:${NE_API__PORT:-8787}"
    ]  # O-29: never the host's LAN
    assert svc["environment"]["NE_API__HOST"] == "0.0.0.0"
    # a port set only in the shell reaches the app too, not just the published side
    assert svc["environment"]["NE_API__PORT"] == "${NE_API__PORT:-8787}"
    assert svc["restart"] == "unless-stopped"
    assert {"path": ".env", "required": False} in svc["env_file"]
    assert "./config.toml:/app/config.toml:ro" in svc["volumes"]
    assert {"./state:/app/state", "./data:/app/data"} <= set(svc["volumes"])
    assert "/healthz" in " ".join(svc["healthcheck"]["test"])
    # no service publishes on all interfaces
    for s in COMPOSE["services"].values():
        for p in s.get("ports", []):
            assert str(p).startswith("127.0.0.1:"), p


def test_dockerfile_binds_wildcard_inside_container_via_unsafe_bind() -> None:
    ins = _instructions()
    env = " ".join(rest for op, rest in ins if op == "ENV")
    assert "NE_API__HOST=0.0.0.0" in env
    cmd = [rest for op, rest in ins if op == "CMD"]
    assert len(cmd) == 1
    argv = yaml.safe_load(cmd[0])  # exec form is a JSON array
    assert argv == ["python", "-m", "newsengine", "serve", "--unsafe-bind"]
    # and that CMD really parses and passes the bind check for 0.0.0.0 (O-05 path)
    args = _parser().parse_args(argv[3:])
    check_bind("0.0.0.0", unsafe=args.unsafe_bind)


def test_dockerfile_non_root_healthcheck_and_base() -> None:
    ins = _instructions()
    froms = [rest for op, rest in ins if op == "FROM"]
    assert froms == ["python:3.12-slim"]  # multi-arch official image
    users = [rest for op, rest in ins if op == "USER"]
    assert users and users[-1].split(":")[0] not in ("root", "0")
    health = [rest for op, rest in ins if op == "HEALTHCHECK"]
    assert len(health) == 1 and "http://127.0.0.1:{load_settings().api.port}/healthz" in health[0]
    assert any(op == "EXPOSE" and rest == "8787" for op, rest in ins)
    vols = " ".join(rest for op, rest in ins if op == "VOLUME")
    assert "/app/state" in vols and "/app/data" in vols


def test_no_secrets_in_dockerfile_or_image_context() -> None:
    ins = _instructions()
    for op, rest in ins:
        if op in ("ENV", "ARG", "LABEL"):
            for token in shlex.split(rest):
                name = token.split("=", 1)[0].upper()
                assert name not in SECRET_ENV, f"{op} {name} would bake a secret in"
                assert name.lower() not in SECRET_FIELDS
        if op in ("COPY", "ADD"):
            assert ".env" not in rest.split(), rest
            assert "." != rest.split()[0], "COPY . copies everything; list what is needed"
    assert ".env" in DOCKERIGNORE and ".env.*" in DOCKERIGNORE
    assert {"state", "data", ".git", ".venv"} <= set(DOCKERIGNORE)
    assert not re.search(r"(sk-ant-|api[_-]?key\s*=\s*\S)", DOCKERFILE, re.IGNORECASE)


def test_env_example_has_no_values_for_secrets() -> None:
    lines = (REPO_ROOT / ".env.example").read_text().splitlines()
    for line in lines:
        if line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        assert name in SECRET_ENV, name
        if name != "SEC_USER_AGENT":  # a placeholder, not a value
            assert value == "", f"{name} must be empty in .env.example"


def test_mongo_guide_distinguishes_container_and_host() -> None:
    guide = (REPO_ROOT / "docs/MONGO.md").read_text()
    assert "MONGODB_URI=mongodb://localhost:27017/?directConnection=true" in guide
    assert "MONGODB_URI=mongodb://host.docker.internal:27017/?directConnection=true" in guide
    assert "Compose 2.24+" in guide  # env_file.required
    assert "IP Access List" in guide
    assert "pause" in guide and "resume" in guide


def test_healthchecks_follow_server_port(monkeypatch: Any) -> None:
    from unittest.mock import patch

    health = next(rest for op, rest in _instructions() if op == "HEALTHCHECK")
    image = yaml.safe_load(health.split("CMD ", 1)[1])
    compose = _service()["healthcheck"]["test"][1:]
    for port in (8787, 9991):
        monkeypatch.setenv("NE_API__PORT", str(port))
        for argv in (image, compose):
            assert argv[:2] == ["python", "-c"]
            with patch("urllib.request.urlopen") as urlopen:
                urlopen.return_value.status = 200
                try:
                    exec(argv[2], {})
                except SystemExit as exc:
                    assert exc.code == 0
                urlopen.assert_called_once_with(f"http://127.0.0.1:{port}/healthz", timeout=4)
