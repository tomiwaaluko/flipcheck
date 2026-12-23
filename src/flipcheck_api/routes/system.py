"""System, health, AGPL source offer, presets, and engine variable routes."""

from __future__ import annotations

import asyncio
import os

from fastapi import APIRouter, HTTPException, Request

from contracts.api import _responses
from contracts.schemas import (
    EngineVariablesResponse,
    PresetResponse,
    SourceOfferResponse,
    UpstreamPackageOffer,
)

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
    UpstreamPackageOffer(
        name="policyengine-core",
        version="3.49.37",
        license="AGPL-3.0-only",
        source_archive_url="https://github.com/PolicyEngine/policyengine-core/archive/refs/tags/3.49.37.tar.gz",
    ),
]


@router.get("/health", responses=_responses(200))
async def health(request: Request) -> dict[str, str]:
    db = getattr(request.app.state, "db", None)
    if db is not None:
        ok = await db.ping()
        if not ok:
            raise HTTPException(status_code=503, detail="Database health check failed")
    return {"status": "ok"}


@router.get("/api/source", responses=_responses(200))
async def get_source() -> SourceOfferResponse:
    git_sha = os.environ.get("GIT_SHA", "HEAD")
    repo_base = (
        os.environ.get("REPO_SOURCE_URL")
        or os.environ.get("REPO_ARCHIVE_BASE_URL")
        or "https://source.example/flipcheck"
    ).rstrip("/")
    return SourceOfferResponse(
        license="AGPL-3.0-only",
        git_sha=git_sha,
        repo_archive_url=f"{repo_base}/archive/{git_sha}.tar.gz",
        dockerfile_url=f"{repo_base}/blob/{git_sha}/Dockerfile",
        requirements_lock_url=f"{repo_base}/blob/{git_sha}/requirements.lock",
        acknowledgments_url=f"{repo_base}/blob/{git_sha}/ACKNOWLEDGMENTS.md",
        upstream_packages=UPSTREAM_PACKAGES,
    )


@router.get("/presets", responses=_responses(200))
async def list_presets(request: Request) -> list[PresetResponse]:
    presets = request.app.state.presets
    return list(presets.list_presets())


@router.get("/engine/variables", responses=_responses(200))
async def list_engine_variables(request: Request) -> EngineVariablesResponse:
    engine_variables = request.app.state.engine_variables
    return await asyncio.to_thread(engine_variables.get_engine_variables)
