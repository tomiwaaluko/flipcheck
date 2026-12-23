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
