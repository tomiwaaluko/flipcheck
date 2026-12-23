"""HTTP contract: the source of contracts/openapi.json, and the shared error handlers.

The operations here only declare the interface. WP16 implements them, installs
the same error handlers, and checks that its own app produces the same document.
Regenerate the file with `python scripts/export_openapi.py`.
"""

from __future__ import annotations

import json
from typing import Annotated, Any
from uuid import UUID

from fastapi import FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException

from contracts.schemas import (
    CONTRACT_SCHEMA_VERSION,
    ApprovalPreviewRequest,
    ApprovalPreviewResponse,
    ApprovalRequest,
    CompilationResponse,
    EngineJobResponse,
    EngineVariablesResponse,
    ErrorResponse,
    ExecuteRequest,
    ExportBundle,
    FindingRow,
    HouseholdSummaryResponse,
    PresetExtrasResponse,
    PresetResponse,
    RevisionCreateRequest,
    RunCreateRequest,
    RunResponse,
    RunStepEvent,
    SourceOfferResponse,
)

AGPL_HEADERS = {
    "X-AGPL-Source": {
        "description": "URL to AGPL-3.0 Corresponding Source metadata",
        "schema": {"type": "string", "default": "/api/source"},
    }
}
INVALID = {422: "VALIDATION_ERROR"}
NOT_FOUND = {404: "NOT_FOUND", **INVALID}
BODY = {400: "MALFORMED_BODY", 413: "BODY_TOO_LARGE", **INVALID}


class EventStream(StreamingResponse):
    media_type = "text/event-stream"


def _zip_responses(errors: dict[int, str] | None = None) -> dict[int | str, dict[str, Any]]:
    out = _responses(200, errors)
    out[200]["content"] = {"application/zip": {"schema": {"type": "string", "format": "binary"}}}
    return out


def _responses(
    success: int, errors: dict[int, str] | None = None, *, stream_model: str | None = None
) -> dict[int | str, dict[str, Any]]:
    success_spec: dict[str, Any] = {"headers": AGPL_HEADERS}
    if stream_model is not None:
        success_spec["content"] = {"text/event-stream": {"schema": {"$ref": f"#/components/schemas/{stream_model}"}}}
    error_schema = (
        {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}}
        if stream_model is not None
        else {"model": ErrorResponse}
    )
    return {
        success: success_spec,
        **{
            code: {"description": description, "headers": AGPL_HEADERS, **error_schema}
            for code, description in sorted((errors or {}).items())
        },
    }


def _printable(text: str) -> str:
    return text[:300].encode("ascii", "backslashreplace").decode("ascii")


def _error(
    status: int, code: str, message: str, details: dict[str, Any] | None = None, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = ErrorResponse(code=code, message=message, details=details or {})
    merged = {**(headers or {}), "X-AGPL-Source": "/api/source"}
    return JSONResponse(body.model_dump(mode="json"), status_code=status, headers=merged)


def install_error_handlers(app: FastAPI) -> None:
    """Return every error as ErrorResponse.

    FastAPI's default 422 handler echoes the input, which fails with a 500 when the
    input holds NaN, very deep nesting or an unpaired surrogate.
    """

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"field": _printable(".".join(map(str, error["loc"]))), "message": _printable(error["msg"])}
            for error in exc.errors()[:20]
        ]
        return _error(422, "VALIDATION_ERROR", "The request is not valid.", {"errors": errors})

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        codes = {
            400: "MALFORMED_BODY",
            402: "SPEND_CAP_EXCEEDED",
            404: "NOT_FOUND",
            409: "CONFLICT",
            413: "BODY_TOO_LARGE",
            422: "VALIDATION_ERROR",
            429: "RATE_OR_QUEUE_LIMIT",
        }
        code = codes.get(exc.status_code, "HTTP_ERROR")
        return _error(exc.status_code, code, _printable(str(exc.detail)), headers=exc.headers)

    @app.exception_handler(Exception)
    async def unhandled_error(_request: Request, _exc: Exception) -> JSONResponse:
        return _error(500, "INTERNAL_ERROR", "An unexpected internal error occurred.")


app = FastAPI(
    title="Flipcheck API",
    version=CONTRACT_SCHEMA_VERSION,
    description="Human-approved regulatory clause compiler and PolicyEngine verification API (AGPL-3.0).",
    generate_unique_id_function=lambda route: route.name,
)
install_error_handlers(app)


@app.get("/health", responses=_responses(200))
def health() -> dict[str, str]:
    raise NotImplementedError


@app.get("/api/source", responses=_responses(200))
def get_source() -> SourceOfferResponse:
    raise NotImplementedError


@app.get("/presets", responses=_responses(200))
def list_presets() -> list[PresetResponse]:
    raise NotImplementedError


@app.get("/presets/{case_id}/extras", responses=_responses(200, NOT_FOUND))
def get_preset_extras(case_id: str) -> PresetExtrasResponse:
    """Preset disclosure and hand-written post-hoc correction metadata."""
    raise NotImplementedError


@app.get("/engine/variables", responses=_responses(200))
def list_engine_variables() -> EngineVariablesResponse:
    raise NotImplementedError


@app.post(
    "/runs",
    status_code=201,
    responses=_responses(
        201, {**BODY, 402: "SPEND_CAP_EXCEEDED", 409: "IDEMPOTENCY_KEY_CONFLICT", 429: "RATE_OR_QUEUE_LIMIT"}
    ),
)
def create_run(
    body: RunCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200, pattern=r".*\S.*")],
) -> RunResponse:
    """422 also covers a variable whose entity, type, or unit differs from /engine/variables.

    use_cached_preset is matched against server-side preset definitions only; never trusted to bypass reserve_spend.
    """
    raise NotImplementedError


@app.get("/runs/{run_id}", responses=_responses(200, NOT_FOUND))
def get_run(run_id: UUID) -> RunResponse:
    raise NotImplementedError


@app.get(
    "/runs/{run_id}/events",
    response_class=EventStream,
    response_model=RunStepEvent,
    responses=_responses(200, NOT_FOUND, stream_model="RunStepEvent"),
)
def stream_events(
    run_id: UUID,
    after_step: int | None = None,
    last_event_id: Annotated[int | None, Header(alias="Last-Event-ID")] = None,
):
    """Server-Sent Events. Each `data:` line is one RunStepEvent and `id:` is its step_index."""
    raise NotImplementedError


@app.get("/runs/{run_id}/compilations/{compilation_id}", responses=_responses(200, NOT_FOUND))
def get_compilation(run_id: UUID, compilation_id: UUID) -> CompilationResponse:
    raise NotImplementedError


@app.post(
    "/runs/{run_id}/revisions",
    status_code=201,
    responses=_responses(201, {**BODY, **NOT_FOUND, 409: "STALE_BASE_COMPILATION", 429: "RATE_OR_QUEUE_LIMIT"}),
)
def create_revision(run_id: UUID, body: RevisionCreateRequest) -> CompilationResponse:
    """Edits and answers to open questions. Clears any earlier approval."""
    raise NotImplementedError


@app.post(
    "/runs/{run_id}/approval-preview",
    responses=_responses(200, {**BODY, **NOT_FOUND, 409: "STALE_COMPILATION"}),
)
def preview_approval(run_id: UUID, body: ApprovalPreviewRequest) -> ApprovalPreviewResponse:
    """Returns what would be approved and its hash. Stores nothing."""
    raise NotImplementedError


@app.post(
    "/runs/{run_id}/approve",
    responses=_responses(200, {**BODY, **NOT_FOUND, 409: "STALE_APPROVAL_HASH"}),
)
def approve_run(run_id: UUID, body: ApprovalRequest) -> RunResponse:
    raise NotImplementedError


@app.get("/runs/{run_id}/approval", responses=_responses(200, NOT_FOUND))
def get_approval(run_id: UUID) -> ApprovalPreviewResponse:
    """Returns the currently locked approval target and hash, if approved."""
    raise NotImplementedError


@app.post(
    "/runs/{run_id}/execute",
    status_code=202,
    responses=_responses(202, {**BODY, **NOT_FOUND, 409: "STALE_APPROVAL_HASH", 429: "MAX_QUEUED_JOBS_EXCEEDED"}),
)
def execute_run(run_id: UUID, body: ExecuteRequest) -> EngineJobResponse:
    """include_seeded_historical is honored only when the run matches a server-side preset definition."""
    raise NotImplementedError


@app.get("/runs/{run_id}/job", responses=_responses(200, NOT_FOUND))
def get_job(run_id: UUID) -> EngineJobResponse:
    """Queue position and progress of the latest job of this run."""
    raise NotImplementedError


@app.get("/runs/{run_id}/findings", responses=_responses(200, NOT_FOUND))
def get_findings(run_id: UUID) -> list[FindingRow]:
    raise NotImplementedError


@app.get(
    "/runs/{run_id}/export",
    responses=_responses(200, {**NOT_FOUND, 429: "RATE_OR_QUEUE_LIMIT"}),
)
def export_bundle(run_id: UUID) -> ExportBundle:
    raise NotImplementedError


@app.get(
    "/runs/{run_id}/export.zip",
    response_class=Response,
    responses=_zip_responses({**NOT_FOUND, 429: "RATE_OR_QUEUE_LIMIT"}),
)
def export_bundle_zip(run_id: UUID):
    """Download bundle.json, test_flipcheck_bundle.py, households.json and README.txt as one zip archive."""
    raise NotImplementedError


@app.get(
    "/runs/{run_id}/household-summary",
    responses=_responses(200, {**NOT_FOUND, 429: "RATE_OR_QUEUE_LIMIT"}),
)
def get_household_summary(run_id: UUID) -> HouseholdSummaryResponse:
    """Per-engine household counts: tested/compared/differing households, not result pairs."""
    raise NotImplementedError


def render_openapi() -> str:
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
