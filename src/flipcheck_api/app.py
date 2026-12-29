"""FastAPI application factory, ASGI request/header guards, and lifecycle management."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from contracts.api import _error, install_error_handlers
from contracts.schemas import CONTRACT_SCHEMA_VERSION, MAX_REQUEST_BODY_BYTES
from flipcheck_api.db import Database
from flipcheck_api.errors import ApiError
from flipcheck_api.model_router import ModelRouter
from flipcheck_api.ports import (
    CorePort,
    DefaultEngineVariablesAdapter,
    EnginePort,
    EngineVariablesPort,
    LazyCoreAdapter,
    LazyEngineAdapter,
    OptionalPresetAdapter,
    PresetPort,
)
from flipcheck_api.reaper import LeaseReaper, REAPER_INTERVAL_SECONDS
from flipcheck_api.routes import runs_router, system_router
from flipcheck_api.routes.runs import SseConnectionTracker
from flipcheck_api.spend_guard import SpendGuard
from flipcheck_api.workflow import SlidingWindowRateLimiter, WorkflowService
from flipcheck_api.worker import EngineWorker

logger = logging.getLogger("flipcheck.app")


def _configure_application_logging() -> None:
    package_logger = logging.getLogger("flipcheck")
    if package_logger.level == logging.NOTSET or package_logger.level > logging.INFO:
        package_logger.setLevel(logging.INFO)
    root = logging.getLogger()
    if not package_logger.handlers and not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        package_logger.addHandler(handler)


class _BodyTooLarge(Exception):
    pass


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        out[key] = value
    return out


async def _seed_historical_cache_if_requested(db: Database) -> None:
    if os.environ.get("SEED_HISTORICAL_CACHE", "").strip().lower() not in {"1", "true", "yes"}:
        return

    def _seed() -> dict[str, Any]:
        from scripts.seed_cache import seed_historical_cache

        return seed_historical_cache(db.dsn, schema=db.schema)

    summary = await asyncio.to_thread(_seed)
    logger.info(
        "historical_cache_seeded rows_seen=%s engine_results_inserted=%s households_inserted=%s",
        summary["rows_seen"],
        summary["engine_results_inserted"],
        summary["households_inserted"],
    )


class RequestGuardMiddleware:
    """Pure ASGI middleware for body size limits, duplicate JSON key rejection, and X-AGPL-Source.

    Pure ASGI avoids buffering StreamingResponse / SSE event streams.
    """

    def __init__(self, app: Any, *, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        content_length_raw = headers.get(b"content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw.decode("ascii"))
                if content_length < 0:
                    raise ValueError("negative Content-Length")
            except (UnicodeDecodeError, ValueError):
                resp = _error(
                    400,
                    "MALFORMED_BODY",
                    "Invalid Content-Length header.",
                )
                await resp(scope, receive, send)
                return
            if content_length > self.max_body_bytes:
                resp = _error(
                    413,
                    "BODY_TOO_LARGE",
                    f"Request body exceeds {self.max_body_bytes} bytes.",
                )
                await resp(scope, receive, send)
                return

        method = scope.get("method", "GET").upper()
        content_type = headers.get(b"content-type", b"").decode("latin-1").lower()
        media_type = content_type.split(";", 1)[0].strip()
        check_json_duplicates = media_type == "application/json" or media_type.endswith("+json") or not media_type

        buffered_receive = receive
        if method in {"POST", "PUT", "PATCH"}:
            chunks: list[bytes] = []
            total = 0
            try:
                while True:
                    message = await receive()
                    msg_type = message.get("type")
                    if msg_type == "http.disconnect":
                        chunks.append(b"")
                        break
                    body_part = message.get("body", b"")
                    if body_part:
                        total += len(body_part)
                        if total > self.max_body_bytes:
                            raise _BodyTooLarge()
                        chunks.append(body_part)
                    if not message.get("more_body", False):
                        break
            except _BodyTooLarge:
                resp = _error(
                    413,
                    "BODY_TOO_LARGE",
                    f"Request body exceeds {self.max_body_bytes} bytes.",
                )
                await resp(scope, receive, send)
                return

            raw_body = b"".join(chunks)
            if check_json_duplicates and raw_body.strip():
                try:
                    text = raw_body.decode("utf-8")
                    json.loads(text, object_pairs_hook=_reject_duplicate_keys)
                except UnicodeDecodeError as exc:
                    resp = _error(400, "MALFORMED_BODY", f"Invalid UTF-8 request body: {exc}")
                    await resp(scope, receive, send)
                    return
                except RecursionError as exc:
                    resp = _error(400, "MALFORMED_BODY", f"JSON nesting exceeds parser limits: {exc}")
                    await resp(scope, receive, send)
                    return
                except (json.JSONDecodeError, ValueError) as exc:
                    resp = _error(400, "MALFORMED_BODY", f"Malformed JSON body: {exc}")
                    await resp(scope, receive, send)
                    return

            sent_body = False

            async def replay_receive() -> dict[str, Any]:
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return await receive()

            buffered_receive = replay_receive

        async def send_with_agpl(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                has_agpl = any(k.lower() == b"x-agpl-source" for k, _v in raw_headers)
                if not has_agpl:
                    raw_headers.append((b"x-agpl-source", b"/api/source"))
                message = {**message, "headers": raw_headers}
            await send(message)

        await self.app(scope, buffered_receive, send_with_agpl)


def create_app(
    *,
    db: Database | None = None,
    database_url: str | None = None,
    core: CorePort | None = None,
    engine: EnginePort | None = None,
    presets: PresetPort | None = None,
    engine_variables: EngineVariablesPort | None = None,
    model_router: ModelRouter | None = None,
    spend_guard: SpendGuard | None = None,
    strict_https_citations: bool | None = None,
    enable_rate_limits: bool | None = None,
    run_rate_limit: int = 3,
    revision_rate_limit: int = 30,
    execute_rate_limit: int = 5,
    export_rate_limit: int = 30,
    start_background_tasks: bool = True,
    reaper_interval_seconds: float = REAPER_INTERVAL_SECONDS,
    instance_id: str | None = None,
    trusted_proxy_hops: int | None = None,
    client_ip_source: str | None = None,
    sse_poll_interval: float = 1.0,
    sse_max_polls: int = 60,
    max_sse_connections: int = 20,
    max_sse_per_ip: int = 5,
) -> FastAPI:
    """Create the unified Flipcheck FastAPI application."""
    _configure_application_logging()
    resolved_db = db
    if resolved_db is None:
        dsn = database_url or os.environ.get("DATABASE_URL")
        if dsn:
            resolved_db = Database(dsn)

    env_name = os.environ.get("FLIPCHECK_ENV", "").strip().lower()
    is_non_prod = env_name in {"development", "dev", "test", "local"}
    strict_https = (not is_non_prod) if strict_https_citations is None else strict_https_citations
    rate_limits_on = (not is_non_prod) if enable_rate_limits is None else enable_rate_limits

    if trusted_proxy_hops is None:
        raw_hops = os.environ.get("TRUSTED_PROXY_HOPS", "0").strip()
        try:
            resolved_trusted_hops = max(0, int(raw_hops))
        except ValueError:
            resolved_trusted_hops = 0
    else:
        resolved_trusted_hops = max(0, int(trusted_proxy_hops))

    raw_ip_source = client_ip_source if client_ip_source is not None else os.environ.get("FLIPCHECK_CLIENT_IP_SOURCE", "")
    resolved_client_ip_source = raw_ip_source.strip().lower()
    if not resolved_client_ip_source:
        resolved_client_ip_source = "direct"
        logger.warning(
            "client_ip_source_unset: FLIPCHECK_CLIENT_IP_SOURCE is unset; using the direct socket peer. "
            "Set it explicitly after verifying how the hosting edge overwrites client-IP headers."
        )
    if resolved_client_ip_source not in {"direct", "x-forwarded-for", "x-real-ip"}:
        raise ValueError("FLIPCHECK_CLIENT_IP_SOURCE must be one of: direct, x-forwarded-for, x-real-ip")

    resolved_core: CorePort = core or LazyCoreAdapter()
    resolved_engine: EnginePort = engine or LazyEngineAdapter()
    resolved_presets: PresetPort = presets or OptionalPresetAdapter()
    resolved_engine_vars: EngineVariablesPort = engine_variables or DefaultEngineVariablesAdapter()

    inst_id = instance_id or f"flipcheck-{uuid.uuid4().hex[:10]}"

    worker_holder: dict[str, EngineWorker | None] = {"worker": None}
    reaper_holder: dict[str, LeaseReaper | None] = {"reaper": None}
    workflow_holder: dict[str, WorkflowService | None] = {"workflow": None}

    def _notify_reaper() -> None:
        r = reaper_holder["reaper"]
        if r is not None:
            r.notify()

    resolved_spend_guard = spend_guard
    if resolved_spend_guard is None and resolved_db is not None:
        resolved_spend_guard = SpendGuard(resolved_db, on_reserved=_notify_reaper)

    resolved_router = model_router
    if resolved_router is None and resolved_spend_guard is not None:
        resolved_router = ModelRouter.from_env(resolved_spend_guard)

    if resolved_db is not None and resolved_router is not None:
        def _notify_worker() -> None:
            w = worker_holder["worker"]
            if w is not None:
                w.notify()

        def _notify_job_queued() -> None:
            _notify_worker()
            _notify_reaper()

        wf = WorkflowService(
            resolved_db,
            model_router=resolved_router,
            core=resolved_core,
            presets=resolved_presets,
            engine_variables=resolved_engine_vars,
            instance_id=inst_id,
            strict_https_citations=strict_https,
            run_rate_limiter=SlidingWindowRateLimiter(
                max_requests=run_rate_limit, window_seconds=3600, enabled=rate_limits_on
            ),
            revision_rate_limiter=SlidingWindowRateLimiter(
                max_requests=revision_rate_limit, window_seconds=60, enabled=True
            ),
            execute_rate_limiter=SlidingWindowRateLimiter(
                max_requests=execute_rate_limit, window_seconds=3600, enabled=rate_limits_on
            ),
            export_rate_limiter=SlidingWindowRateLimiter(
                max_requests=export_rate_limit, window_seconds=60, enabled=rate_limits_on
            ),
            on_job_queued=_notify_job_queued,
            on_draft_started=_notify_reaper,
        )
        reaper = LeaseReaper(
            resolved_db,
            instance_id=inst_id,
            interval_seconds=reaper_interval_seconds,
            on_draft_reclaimed=wf.resume_drafting_run,
            on_job_reclaimed=_notify_worker,
        )
        worker = EngineWorker(
            resolved_db,
            core=resolved_core,
            engine=resolved_engine,
            presets=resolved_presets,
            reaper=reaper,
            instance_id=inst_id,
        )
        workflow_holder["workflow"] = wf
        reaper_holder["reaper"] = reaper
        worker_holder["worker"] = worker

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        if resolved_db is not None:
            await resolved_db.open()
            if os.environ.get("RUN_MIGRATIONS", "").strip().lower() in {"1", "true", "yes"}:
                await resolved_db.apply_migrations()
            await _seed_historical_cache_if_requested(resolved_db)
        if start_background_tasks:
            if reaper_holder["reaper"] is not None:
                reaper_holder["reaper"].start()
            if worker_holder["worker"] is not None:
                worker_holder["worker"].start()
                app_instance.state.expect_worker_running = True
        try:
            yield
        finally:
            app_instance.state.expect_worker_running = False
            if worker_holder["worker"] is not None:
                await worker_holder["worker"].stop()
            if reaper_holder["reaper"] is not None:
                await reaper_holder["reaper"].stop()
            if resolved_db is not None:
                await resolved_db.close()

    app = FastAPI(
        title="Flipcheck API",
        version=CONTRACT_SCHEMA_VERSION,
        description="Human-approved regulatory clause compiler and PolicyEngine verification API (AGPL-3.0).",
        generate_unique_id_function=lambda route: route.name,
        lifespan=lifespan,
    )

    install_error_handlers(app)

    @app.exception_handler(ApiError)
    async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.message, exc.details, headers=exc.headers)

    cors_origins_raw = (os.environ.get("CORS_ORIGINS") or os.environ.get("CORS_ALLOW_ORIGINS") or "").strip()
    if cors_origins_raw:
        origins = [o.strip() for o in cors_origins_raw.split(",") if o.strip()]
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["X-AGPL-Source", "Retry-After"],
        )

    app.add_middleware(RequestGuardMiddleware, max_body_bytes=MAX_REQUEST_BODY_BYTES)

    app.state.db = resolved_db
    app.state.spend_guard = resolved_spend_guard
    app.state.model_router = resolved_router
    app.state.core = resolved_core
    app.state.engine = resolved_engine
    app.state.presets = resolved_presets
    app.state.engine_variables = resolved_engine_vars
    app.state.workflow = workflow_holder["workflow"]
    app.state.reaper = reaper_holder["reaper"]
    app.state.worker = worker_holder["worker"]
    app.state.expect_worker_running = False
    app.state.trusted_proxy_hops = resolved_trusted_hops
    app.state.client_ip_source = resolved_client_ip_source
    app.state.client_ip_log_remaining = 5
    app.state.sse_poll_interval = sse_poll_interval
    app.state.sse_max_polls = sse_max_polls
    app.state.sse_tracker = SseConnectionTracker(
        max_global=max_sse_connections,
        max_per_ip=max_sse_per_ip,
    )

    app.include_router(system_router)
    app.include_router(runs_router)
    return app


app = create_app()
