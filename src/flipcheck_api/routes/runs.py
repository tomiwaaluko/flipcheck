"""Run lifecycle, revisions, approval gate, SSE events, job status, findings, and export routes."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections import defaultdict
from typing import Annotated, AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response

from contracts.api import BODY, EventStream, NOT_FOUND, _responses, _zip_responses
from contracts.schemas import (
    ApprovalPreviewRequest,
    ApprovalPreviewResponse,
    ApprovalRequest,
    CompilationResponse,
    EngineJobResponse,
    ExecuteRequest,
    ExportBundle,
    FindingRow,
    HouseholdSummaryResponse,
    RevisionCreateRequest,
    RunCreateRequest,
    RunResponse,
    RunStatus,
    RunStepEvent,
)
from flipcheck_api.errors import ApiError
from flipcheck_api.workflow import WorkflowService

logger = logging.getLogger("flipcheck.routes")

router = APIRouter()

TERMINAL_RUN_STATUSES = frozenset({RunStatus.COMPLETE, RunStatus.FAILED, RunStatus.HALTED_SPEND_CAP})


class SseConnectionTracker:
    """Bounds concurrent global and per-IP SSE streams."""

    def __init__(self, *, max_global: int = 20, max_per_ip: int = 5) -> None:
        self.max_global = max(1, max_global)
        self.max_per_ip = max(1, max_per_ip)
        self._total = 0
        self._per_ip: dict[str, int] = defaultdict(int)

    def acquire(self, client_ip: str) -> None:
        if self._total >= self.max_global or self._per_ip[client_ip] >= self.max_per_ip:
            raise ApiError(
                429,
                "RATE_OR_QUEUE_LIMIT",
                "Too many concurrent SSE event streams.",
                headers={"Retry-After": "10"},
            )
        self._total += 1
        self._per_ip[client_ip] += 1

    def release(self, client_ip: str) -> None:
        self._total = max(0, self._total - 1)
        remaining = self._per_ip.get(client_ip, 0) - 1
        if remaining <= 0:
            self._per_ip.pop(client_ip, None)
        else:
            self._per_ip[client_ip] = remaining


def _client_ip(request: Request) -> str:
    direct_ip = request.client.host if (request.client and request.client.host) else "unknown"
    source = str(getattr(request.app.state, "client_ip_source", "direct") or "direct").strip().lower()
    resolved = direct_ip

    if source == "x-real-ip":
        candidate = request.headers.get("x-real-ip", "").strip()
        if candidate:
            try:
                resolved = str(ipaddress.ip_address(candidate))
            except ValueError:
                resolved = direct_ip
    elif source == "x-forwarded-for":
        trusted_hops = int(getattr(request.app.state, "trusted_proxy_hops", 0) or 0)
        if trusted_hops > 0:
            forwarded_lines = request.headers.getlist("x-forwarded-for")
            forwarded = ",".join(forwarded_lines)
            parts = [p.strip() for p in forwarded.split(",") if p.strip()]
            if len(parts) >= trusted_hops:
                candidate = parts[-trusted_hops]
                try:
                    resolved = str(ipaddress.ip_address(candidate))
                except ValueError:
                    resolved = direct_ip

    remaining = getattr(request.app.state, "client_ip_log_remaining", 0)
    if remaining > 0:
        request.app.state.client_ip_log_remaining = remaining - 1
        logger.info(
            "client_ip_resolved source=%s client_ip=%s peer=%s",
            source,
            resolved,
            direct_ip,
        )
    return resolved


def _workflow(request: Request) -> WorkflowService:
    return request.app.state.workflow


@router.post(
    "/runs",
    status_code=201,
    responses=_responses(
        201, {**BODY, 402: "SPEND_CAP_EXCEEDED", 409: "IDEMPOTENCY_KEY_CONFLICT", 429: "RATE_OR_QUEUE_LIMIT"}
    ),
)
async def create_run(
    request: Request,
    body: RunCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200, pattern=r".*\S.*")],
) -> RunResponse:
    """422 also covers a variable whose entity, type, or unit differs from /engine/variables.

    use_cached_preset is matched against server-side preset definitions only; never trusted to bypass reserve_spend.
    """
    return await _workflow(request).create_run(
        body,
        idempotency_key=idempotency_key,
        client_ip=_client_ip(request),
    )


@router.get("/runs/{run_id}", responses=_responses(200, NOT_FOUND))
async def get_run(request: Request, run_id: UUID) -> RunResponse:
    return await _workflow(request).get_run(run_id)


@router.get(
    "/runs/{run_id}/events",
    response_class=EventStream,
    response_model=RunStepEvent,
    responses=_responses(200, NOT_FOUND, stream_model="RunStepEvent"),
)
async def stream_events(
    request: Request,
    run_id: UUID,
    after_step: int | None = None,
    last_event_id: Annotated[int | None, Header(alias="Last-Event-ID")] = None,
):
    """Server-Sent Events. Each `data:` line is one RunStepEvent and `id:` is its step_index."""
    wf = _workflow(request)
    cursor = last_event_id if last_event_id is not None else after_step
    if cursor is not None and (cursor < 0 or cursor > 2_147_483_647):
        raise ApiError(422, "VALIDATION_ERROR", "SSE event cursor must be a non-negative 32-bit integer.")

    tracker: SseConnectionTracker | None = getattr(request.app.state, "sse_tracker", None)
    client_ip = _client_ip(request)
    if tracker is not None:
        tracker.acquire(client_ip)

    try:
        status, initial_steps = await wf.list_steps(run_id, after_step=cursor)
    except Exception:
        if tracker is not None:
            tracker.release(client_ip)
        raise

    async def event_generator() -> AsyncIterator[str]:
        try:
            last_sent = cursor
            for step in initial_steps:
                last_sent = step.step_index
                yield f"id: {step.step_index}\ndata: {step.model_dump_json()}\n\n"

            current_status = status
            poll_interval = float(getattr(request.app.state, "sse_poll_interval", 1.0))
            max_idle_polls = int(getattr(request.app.state, "sse_max_polls", 60))
            polls = 0
            while current_status not in TERMINAL_RUN_STATUSES and polls < max_idle_polls:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(poll_interval)
                polls += 1
                current_status, new_steps = await wf.list_steps(run_id, after_step=last_sent)
                for step in new_steps:
                    last_sent = step.step_index
                    polls = 0
                    yield f"id: {step.step_index}\ndata: {step.model_dump_json()}\n\n"
        finally:
            if tracker is not None:
                tracker.release(client_ip)

    return EventStream(event_generator())


@router.get("/runs/{run_id}/compilations/{compilation_id}", responses=_responses(200, NOT_FOUND))
async def get_compilation(request: Request, run_id: UUID, compilation_id: UUID) -> CompilationResponse:
    return await _workflow(request).get_compilation(run_id, compilation_id)


@router.post(
    "/runs/{run_id}/revisions",
    status_code=201,
    responses=_responses(201, {**BODY, **NOT_FOUND, 409: "STALE_BASE_COMPILATION", 429: "RATE_OR_QUEUE_LIMIT"}),
)
async def create_revision(
    request: Request, run_id: UUID, body: RevisionCreateRequest
) -> CompilationResponse:
    """Edits and answers to open questions. Clears any earlier approval."""
    return await _workflow(request).create_revision(
        run_id,
        body,
        client_ip=_client_ip(request),
    )


@router.post(
    "/runs/{run_id}/approval-preview",
    responses=_responses(200, {**BODY, **NOT_FOUND, 409: "STALE_COMPILATION"}),
)
async def preview_approval(
    request: Request, run_id: UUID, body: ApprovalPreviewRequest
) -> ApprovalPreviewResponse:
    """Returns what would be approved and its hash. Stores nothing."""
    return await _workflow(request).preview_approval(run_id, body)


@router.post(
    "/runs/{run_id}/approve",
    responses=_responses(200, {**BODY, **NOT_FOUND, 409: "STALE_APPROVAL_HASH"}),
)
async def approve_run(request: Request, run_id: UUID, body: ApprovalRequest) -> RunResponse:
    return await _workflow(request).approve_run(run_id, body)


@router.get("/runs/{run_id}/approval", responses=_responses(200, NOT_FOUND))
async def get_approval(request: Request, run_id: UUID) -> ApprovalPreviewResponse:
    """Returns the currently locked approval target and hash, if approved."""
    return await _workflow(request).get_approval(run_id)


@router.post(
    "/runs/{run_id}/execute",
    status_code=202,
    responses=_responses(202, {**BODY, **NOT_FOUND, 409: "STALE_APPROVAL_HASH", 429: "MAX_QUEUED_JOBS_EXCEEDED"}),
)
async def execute_run(request: Request, run_id: UUID, body: ExecuteRequest) -> EngineJobResponse:
    """include_seeded_historical is honored only when the run matches a server-side preset definition."""
    return await _workflow(request).execute_run(
        run_id,
        body,
        client_ip=_client_ip(request),
    )


@router.get("/runs/{run_id}/job", responses=_responses(200, NOT_FOUND))
async def get_job(request: Request, run_id: UUID) -> EngineJobResponse:
    """Queue position and progress of the latest job of this run."""
    return await _workflow(request).get_job(run_id)


@router.get("/runs/{run_id}/findings", responses=_responses(200, NOT_FOUND))
async def get_findings(request: Request, run_id: UUID) -> list[FindingRow]:
    return await _workflow(request).get_findings(run_id)


@router.get(
    "/runs/{run_id}/export",
    responses=_responses(200, {**NOT_FOUND, 429: "RATE_OR_QUEUE_LIMIT"}),
)
async def export_bundle(request: Request, run_id: UUID) -> ExportBundle:
    return await _workflow(request).export_bundle(run_id, client_ip=_client_ip(request))


@router.get(
    "/runs/{run_id}/export.zip",
    response_class=Response,
    responses=_zip_responses({**NOT_FOUND, 429: "RATE_OR_QUEUE_LIMIT"}),
)
async def export_bundle_zip(request: Request, run_id: UUID) -> Response:
    """Download bundle.json, test_flipcheck_bundle.py, households.json and README.txt as one zip archive."""
    payload = await _workflow(request).export_zip_bytes(run_id, client_ip=_client_ip(request))
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="flipcheck-evidence-{run_id}.zip"'},
    )


@router.get(
    "/runs/{run_id}/household-summary",
    responses=_responses(200, {**NOT_FOUND, 429: "RATE_OR_QUEUE_LIMIT"}),
)
async def get_household_summary(request: Request, run_id: UUID) -> HouseholdSummaryResponse:
    """Per-engine household counts: tested/compared/differing households, not result pairs."""
    return await _workflow(request).household_summary(run_id, client_ip=_client_ip(request))
