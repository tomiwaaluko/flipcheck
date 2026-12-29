"""Packaging and Dockerfile contract tests for WP17."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _require_repo_file(name: str) -> Path:
    path = REPO_ROOT / name
    if not path.exists():
        pytest.skip(f"{name} is not present in the runtime container image")
    return path


def test_dockerfile_pins_digest_nonroot_single_worker_port():
    dockerfile = _require_repo_file("Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM\s+python:3\.12-slim@sha256:[0-9a-f]{64}\s*$", dockerfile, re.M)
    assert "--require-hashes" in dockerfile
    assert "requirements.lock" in dockerfile
    assert re.search(r"^USER\s+appuser\s*$", dockerfile, re.M)
    assert "flipcheck_api.app:app" in dockerfile
    assert "--workers 1" in dockerfile
    assert "${PORT:-8000}" in dockerfile or "$PORT" in dockerfile


def test_host_neutral_no_provider_configs():
    for forbidden in ("railway.toml", "railway.json", "fly.toml", "render.yaml", "Procfile"):
        assert not (REPO_ROOT / forbidden).exists(), f"unexpected host config {forbidden}"


def test_requirements_in_and_hashed_lock_cover_required_packages():
    req_in = (REPO_ROOT / "requirements.in").read_text(encoding="utf-8")
    for pkg in ("pydantic", "fastapi", "uvicorn", "psycopg[binary]", "httpx", "policyengine-us==2.239.23"):
        assert pkg in req_in

    req_lock = (REPO_ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert "--hash=sha256:" in req_lock
    for pinned in ("policyengine-us==2.239.23", "fastapi==", "uvicorn==", "pydantic==", "psycopg==", "psycopg-binary==", "httpx=="):
        assert pinned in req_lock

    # Every pinned package line in requirements.lock must be followed by at least one sha256 hash.
    blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", req_lock)
    pkg_blocks = [b for b in blocks if re.match(r"^[A-Za-z0-9_.-]+==", b)]
    assert len(pkg_blocks) >= 7
    for block in pkg_blocks:
        assert "--hash=sha256:" in block, block.splitlines()[0]


def test_pyproject_keeps_pytest_in_test_extras_only():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert all(not d.startswith("pytest") for d in deps)
    test_deps = data["project"]["optional-dependencies"]["test"]
    assert any(d.startswith("pytest") for d in test_deps)


def test_env_example_and_dockerignore_present():
    env_example = _require_repo_file(".env.example").read_text(encoding="utf-8")
    for key in ("PORT=", "DATABASE_URL=", "ENGINE_CHUNK_TIMEOUT_SECONDS=", "FLIPCHECK_MAX_RSS_BYTES="):
        assert key in env_example
    dockerignore = _require_repo_file(".dockerignore").read_text(encoding="utf-8")
    for entry in (".git/", ".tmp/", ".env", "tests/"):
        assert entry in dockerignore


def test_wave2_f12_seed_cache_is_shipped_and_documented():
    dockerfile = _require_repo_file("Dockerfile").read_text(encoding="utf-8")
    assert "scripts/seed_cache.py" in dockerfile
    deploy = _require_repo_file("docs/DEPLOY.md").read_text(encoding="utf-8")
    assert "SEED_HISTORICAL_CACHE=1" in deploy
    assert "python /app/scripts/seed_cache.py" in deploy
    env_example = _require_repo_file(".env.example").read_text(encoding="utf-8")
    assert "SEED_HISTORICAL_CACHE=1" in env_example
    dockerignore = _require_repo_file(".dockerignore").read_text(encoding="utf-8")
    assert "!scripts/seed_cache.py" in dockerignore
