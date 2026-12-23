"""System, health, AGPL source offer, presets, and engine variable routes."""

from __future__ import annotations

import asyncio
import os

from fastapi import APIRouter, HTTPException, Request

from contracts.api import NOT_FOUND, _responses
from contracts.schemas import (
    EngineVariablesResponse,
    PresetExtrasResponse,
    PresetResponse,
    SuggestedPresetRevision,
    SourceOfferResponse,
    UpstreamPackageOffer,
)
from flipcheck_api.errors import ApiError

router = APIRouter()

UPSTREAM_PACKAGES = [
    UpstreamPackageOffer(
        name="policyengine-us",
        version="2.239.23",
        license="AGPL-3.0-only",
        source_archive_url="https://github.com/PolicyEngine/policyengine-us/archive/1e6d01017b90e17ba9a86b69861af51f861fa079.tar.gz",
    ),
    UpstreamPackageOffer(
        name="policyengine-us",
        version="2.239.12",
        license="AGPL-3.0-only",
        source_archive_url="https://github.com/PolicyEngine/policyengine-us/archive/61671dedbb7224cc4e0d4f711a3b0043cd55441b.tar.gz",
    ),
    # Tag 3.49.42 resolves to commit 4da7e04a2e27aaf9dad70c83968c51617dd55b04
    # (git ls-remote) and the archive URL returns HTTP 200. At that tag,
    # pyproject.toml (and the Docker wheel METADATA) list only the classifier
    # "License :: OSI Approved :: GNU Affero General Public License v3",
    # README.md says "AGPL License", and LICENSE is the standard GNU AGPL v3
    # text with no project-specific SPDX -only/-or-later qualifier.
    UpstreamPackageOffer(
        name="policyengine-core",
        version="3.49.42",
        license="AGPL-3.0 (wheel classifier; SPDX -only/-or-later unverified)",
        source_archive_url="https://github.com/PolicyEngine/policyengine-core/archive/refs/tags/3.49.42.tar.gz",
    ),
]


@router.get("/health", responses=_responses(200))
async def health(request: Request) -> dict[str, str]:
    db = getattr(request.app.state, "db", None)
    if db is not None:
        ok = await db.ping()
        if not ok:
            raise HTTPException(status_code=503, detail="Database health check failed")

    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        requires_restart = bool(getattr(worker, "requires_restart", False))
        running = bool(getattr(worker, "is_running", False))
        expected = bool(getattr(request.app.state, "expect_worker_running", False))
        worker_ok = not requires_restart and (running or not expected)
        if not worker_ok:
            raise ApiError(
                503,
                "SERVICE_UNAVAILABLE",
                "Engine worker is unavailable.",
                details={
                    "worker": {
                        "ok": False,
                        "running": running,
                        "expected": expected,
                        "requires_restart": requires_restart,
                    }
                },
            )
    return {"status": "ok"}


@router.get("/api/source", responses=_responses(200))
async def get_source() -> SourceOfferResponse:
    git_sha = os.environ.get("GIT_SHA", "HEAD")
    repo_base = os.environ.get("REPO_SOURCE_URL", "").strip().rstrip("/")
    if repo_base:
        repo_archive_url = f"{repo_base}/archive/{git_sha}.tar.gz"
        dockerfile_url = f"{repo_base}/blob/{git_sha}/Dockerfile"
        requirements_lock_url = f"{repo_base}/blob/{git_sha}/requirements.lock"
        acknowledgments_url = f"{repo_base}/blob/{git_sha}/ACKNOWLEDGMENTS.md"
    else:
        repo_archive_url = ""
        dockerfile_url = ""
        requirements_lock_url = ""
        acknowledgments_url = ""
    return SourceOfferResponse(
        license="AGPL-3.0-only",
        git_sha=git_sha,
        repo_archive_url=repo_archive_url,
        dockerfile_url=dockerfile_url,
        requirements_lock_url=requirements_lock_url,
        acknowledgments_url=acknowledgments_url,
        upstream_packages=UPSTREAM_PACKAGES,
    )


@router.get("/presets", responses=_responses(200))
async def list_presets(request: Request) -> list[PresetResponse]:
    presets = request.app.state.presets
    return list(presets.list_presets())


@router.get("/presets/{case_id}/extras", responses=_responses(200, NOT_FOUND))
async def get_preset_extras(request: Request, case_id: str) -> PresetExtrasResponse:
    """Preset disclosure and hand-written post-hoc correction metadata."""
    presets = request.app.state.presets
    getter = getattr(presets, "get_preset_document", None)
    document = getter(case_id) if callable(getter) else None
    if document is None:
        raise ApiError(404, "NOT_FOUND", f"Preset {case_id} not found.")

    historical = document.provenance.get("historical_engine_results") or {}
    has_saved_older = bool(document.seeded_historical_results)
    older_version = historical.get("engine_version") if has_saved_older else None

    suggested: SuggestedPresetRevision | None = None
    approved = document.provenance.get("approved_rule") or {}
    if (
        isinstance(approved, dict)
        and approved.get("rule") is not None
        and approved.get("approval_text")
        and approved.get("note")
        and approved.get("written_after_seeing_engine_behavior") is True
    ):
        note = (
            "Written by a person after seeing engine behavior; it is not model output. "
            + str(approved["note"])
        )
        suggested = SuggestedPresetRevision(
            note=note,
            approval_text=str(approved["approval_text"]),
            rule=approved["rule"],
        )

    return PresetExtrasResponse(
        case_id=document.case_id,
        disclosure=document.disclosure,
        has_saved_older_results=has_saved_older,
        older_engine_version=older_version,
        suggested_revision=suggested,
    )


@router.get("/engine/variables", responses=_responses(200))
async def list_engine_variables(request: Request) -> EngineVariablesResponse:
    engine_variables = request.app.state.engine_variables
    try:
        return await asyncio.to_thread(engine_variables.get_engine_variables)
    except Exception as exc:
        raise ApiError(
            503,
            "ENGINE_UNAVAILABLE",
            "Engine variable metadata is unavailable.",
            headers={"Retry-After": "5"},
        ) from exc
