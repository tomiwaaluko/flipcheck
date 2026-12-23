"""Contract tests ensuring advertised upstream package versions match requirements.lock."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from contracts.schemas import LIVE_ENGINE_VERSION
from flipcheck_api.routes.system import UPSTREAM_PACKAGES, get_source

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS_LOCK = REPO_ROOT / "requirements.lock"


def _parse_locked_versions(lock_path: Path) -> dict[str, str]:
    text = lock_path.read_text(encoding="utf-8")
    versions: dict[str, str] = {}
    for match in re.finditer(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", text, flags=re.MULTILINE):
        versions[match.group(1).lower()] = match.group(2)
    return versions


def test_advertised_upstream_versions_match_requirements_lock():
    locked = _parse_locked_versions(REQUIREMENTS_LOCK)
    assert "policyengine-us" in locked
    assert "policyengine-core" in locked

    assert LIVE_ENGINE_VERSION == locked["policyengine-us"]

    by_name: dict[str, list[str]] = {}
    for pkg in UPSTREAM_PACKAGES:
        by_name.setdefault(pkg.name.lower(), []).append(pkg.version)

    assert locked["policyengine-us"] in by_name.get("policyengine-us", []), (
        "UPSTREAM_PACKAGES must advertise the exact policyengine-us version pinned in requirements.lock"
    )
    assert by_name.get("policyengine-core") == [locked["policyengine-core"]], (
        "UPSTREAM_PACKAGES policyengine-core version must exactly match requirements.lock"
    )


@pytest.mark.asyncio
async def test_api_source_endpoint_advertises_locked_versions():
    locked = _parse_locked_versions(REQUIREMENTS_LOCK)
    offer = await get_source()

    us_versions = [pkg.version for pkg in offer.upstream_packages if pkg.name == "policyengine-us"]
    core_versions = [pkg.version for pkg in offer.upstream_packages if pkg.name == "policyengine-core"]

    assert locked["policyengine-us"] in us_versions
    assert core_versions == [locked["policyengine-core"]]


def test_upstream_packages_have_https_source_archive_urls():
    locked = _parse_locked_versions(REQUIREMENTS_LOCK)
    assert UPSTREAM_PACKAGES

    for pkg in UPSTREAM_PACKAGES:
        assert pkg.source_archive_url.startswith("https://"), (
            f"{pkg.name}=={pkg.version} must have a non-empty https source_archive_url"
        )

    core_packages = [pkg for pkg in UPSTREAM_PACKAGES if pkg.name.lower() == "policyengine-core"]
    assert len(core_packages) == 1
    assert locked["policyengine-core"] in core_packages[0].source_archive_url
