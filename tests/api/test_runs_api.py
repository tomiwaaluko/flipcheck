"""Tests for FastAPI endpoints, OpenAPI parity, idempotency, approval gate, SSE, and security guards."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import httpx
import pytest
from contracts.schemas import (
    CompilationPayload,
    DataOrigin,
    ErrorResponse,
    ExportBundle,
    LIVE_ENGINE_VERSION,
    MAX_QUEUED_JOBS,
    MAX_REQUEST_BODY_BYTES,
    PresetResponse,
    RunCreateRequest,
    RunStatus,
    StepStatus,
    StepType,
    compute_approval_hash,
)
from flipcheck_api.db import append_run_step
from tests.api.conftest import (
    CLAUSES,
    FIELDS,
    FakeCore,
    FakeEngine,
    FakeEngineVariables,
    FakePresets,
    OUTPUT,
    QUESTION,
    REPO_ROOT,
    RULE,
    SOURCE,
    build_test_app,
    make_run_request_dict,
)


def test_app_openapi_matches_frozen_contracts():
    from flipcheck_api.app import create_app

    app = create_app(start_background_tasks=False)
    frozen = json.loads((REPO_ROOT / "contracts" / "openapi.json").read_text(encoding="utf-8"))
    assert app.openapi() == frozen


@pytest.mark.asyncio
async def test_system_endpoints_and_agpl_headers(db):
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_health = await client.get("/health")
        assert r_health.status_code == 200
        assert r_health.headers.get("x-agpl-source") == "/api/source"

        r_src = await client.get("/api/source")
        assert r_src.status_code == 200
        assert r_src.headers.get("x-agpl-source") == "/api/source"
        assert r_src.json()["license"] == "AGPL-3.0-only"

        r_vars = await client.get("/engine/variables")
        assert r_vars.status_code == 200
        assert r_vars.headers.get("x-agpl-source") == "/api/source"
        assert r_vars.json()["engine_version"] == LIVE_ENGINE_VERSION


@pytest.mark.asyncio
async def test_source_offer_without_repo_source_url_uses_empty_contract_fields(db, monkeypatch):
    monkeypatch.delenv("REPO_SOURCE_URL", raising=False)
    monkeypatch.delenv("REPO_ARCHIVE_BASE_URL", raising=False)
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/source")

    assert response.status_code == 200
    payload = response.json()
    assert payload["license"] == "AGPL-3.0-only"
    assert payload["repo_archive_url"] == ""
    assert payload["dockerfile_url"] == ""
    assert payload["requirements_lock_url"] == ""
    assert payload["acknowledgments_url"] == ""
    assert "github.com" not in json.dumps({k: v for k, v in payload.items() if k.endswith("_url")})


@pytest.mark.asyncio
async def test_source_offer_with_repo_source_url_builds_links(db, monkeypatch):
    monkeypatch.setenv("GIT_SHA", "abc123")
    monkeypatch.setenv("REPO_SOURCE_URL", "https://source.example/flipcheck/")
    monkeypatch.setenv("REPO_ARCHIVE_BASE_URL", "https://ignored.example/flipcheck")
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/source")

    assert response.status_code == 200
    payload = response.json()
    assert payload["repo_archive_url"] == "https://source.example/flipcheck/archive/abc123.tar.gz"
    assert payload["dockerfile_url"] == "https://source.example/flipcheck/blob/abc123/Dockerfile"
    assert payload["requirements_lock_url"] == "https://source.example/flipcheck/blob/abc123/requirements.lock"
    assert payload["acknowledgments_url"] == "https://source.example/flipcheck/blob/abc123/ACKNOWLEDGMENTS.md"


@pytest.mark.asyncio
async def test_idempotency_replay_and_conflict(db):
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    payload = make_run_request_dict()
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post("/runs", json=payload, headers={"Idempotency-Key": "key-1"})
        assert r1.status_code == 201
        assert r1.headers.get("x-agpl-source") == "/api/source"
        run1 = r1.json()
        assert run1["status"] == "AWAITING_APPROVAL"
        assert run1["active_compilation_id"] is not None

        # Replay with identical payload -> returns same run_id
        r2 = await client.post("/runs", json=payload, headers={"Idempotency-Key": "key-1"})
        assert r2.status_code == 201
        assert r2.json()["id"] == run1["id"]

        # Same key, different payload -> 409 IDEMPOTENCY_KEY_CONFLICT
        modified = make_run_request_dict(jurisdiction="NJ")
        r3 = await client.post("/runs", json=modified, headers={"Idempotency-Key": "key-1"})
        assert r3.status_code == 409
        err = ErrorResponse.model_validate(r3.json())
        assert err.code == "IDEMPOTENCY_KEY_CONFLICT"
        assert r3.headers.get("x-agpl-source") == "/api/source"


@pytest.mark.asyncio
async def test_body_size_limit_and_duplicate_json_keys(db):
    """M7 and N8: >256KB body -> 413 ErrorResponse, duplicate JSON keys -> 400 ErrorResponse."""
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        oversized = b'{"x":"' + (b"a" * (MAX_REQUEST_BODY_BYTES + 100)) + b'"}'
        r413 = await client.post(
            "/runs",
            content=oversized,
            headers={"Content-Type": "application/json", "Idempotency-Key": "big-1"},
        )
        assert r413.status_code == 413
        assert ErrorResponse.model_validate(r413.json()).code == "BODY_TOO_LARGE"
        assert r413.headers.get("x-agpl-source") == "/api/source"

        dup_body = (
            '{"case_id":"R12","rule_text":"hi","jurisdiction":"MS","jurisdiction":"NJ","period":"2026-10"}'
        )
        r400 = await client.post(
            "/runs",
            content=dup_body,
            headers={"Content-Type": "application/json", "Idempotency-Key": "dup-1"},
        )
        assert r400.status_code == 400
        assert ErrorResponse.model_validate(r400.json()).code == "MALFORMED_BODY"
        assert r400.headers.get("x-agpl-source") == "/api/source"


@pytest.mark.asyncio
async def test_declared_fields_and_production_ssrf_checks(db):
    """H5 check_declared_fields 422 and N8 https/non-loopback production check."""
    app = build_test_app(db, strict_https_citations=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Wrong entity on input field -> 422
        bad_entity = make_run_request_dict(input_fields=[{**FIELDS[0], "entity": "person"}, FIELDS[1]])
        r_ent = await client.post("/runs", json=bad_entity, headers={"Idempotency-Key": "ent-1"})
        assert r_ent.status_code == 422
        assert ErrorResponse.model_validate(r_ent.json()).code == "VALIDATION_ERROR"

        # http:// in production -> 422
        http_src = make_run_request_dict(sources=[{**SOURCE, "url": "http://example.gov/rule"}])
        r_http = await client.post("/runs", json=http_src, headers={"Idempotency-Key": "ssrf-http"})
        assert r_http.status_code == 422

        # Loopback / metadata IP in production -> 422
        for bad_url in (
            "https://127.0.0.1/admin",
            "https://localhost/secret",
            "https://169.254.169.254/latest/meta-data",
        ):
            bad_src = make_run_request_dict(sources=[{**SOURCE, "url": bad_url}])
            r_loop = await client.post("/runs", json=bad_src, headers={"Idempotency-Key": f"ssrf-{bad_url}"})
            assert r_loop.status_code == 422, bad_url


@pytest.mark.asyncio
async def test_revision_rate_limit_and_stale_hash_and_revert_reapprove(db):
    """Revisions, approval-preview, L4 compile check, stale hash 409, unchanged re-approval, and rate limit."""
    app = build_test_app(db, revision_rate_limit=2)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "rev-flow"})
        assert r_create.status_code == 201
        run_id = r_create.json()["id"]
        comp1_id = r_create.json()["active_compilation_id"]

        # Preview approval for comp1
        prev1 = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": comp1_id, "context_defaults": {"state_code": "MS"}},
        )
        assert prev1.status_code == 200
        hash1 = prev1.json()["approval_hash"]

        # Approve comp1 -> status remains AWAITING_APPROVAL
        app1 = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": comp1_id, "approval_hash": hash1, "context_defaults": {"state_code": "MS"}},
        )
        assert app1.status_code == 200
        assert app1.json()["status"] == "AWAITING_APPROVAL"
        assert app1.json()["approved_hash"] == hash1

        # Revision 2 edits threshold -> clears approved_hash
        rev2 = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": comp1_id,
                "clauses": CLAUSES,
                "rule": ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 99999.0, 12]], True, False],
                "open_questions": [{**QUESTION, "resolved_value": False}],
            },
        )
        assert rev2.status_code == 201
        comp2_id = rev2.json()["id"]

        # Trying to approve comp1 or execute old hash1 fails with 409 STALE_APPROVAL_HASH
        stale_exec = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": hash1})
        assert stale_exec.status_code == 409
        assert stale_exec.json()["code"] == "STALE_APPROVAL_HASH"

        stale_app = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": comp1_id, "approval_hash": hash1, "context_defaults": {"state_code": "MS"}},
        )
        assert stale_app.status_code == 409
        assert stale_app.json()["code"] == "STALE_APPROVAL_HASH"

        # Revision 3 reverts back to original RULE and QUESTION (tests rate limit count=2)
        rev3 = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": comp2_id,
                "clauses": CLAUSES,
                "rule": RULE,
                "open_questions": [QUESTION],
            },
        )
        assert rev3.status_code == 201
        comp3_id = rev3.json()["id"]

        # Third revision within window triggers 429 rate limit
        rev_limited = await client.post(
            f"/runs/{run_id}/revisions",
            json={"base_compilation_id": comp3_id, "clauses": CLAUSES, "rule": RULE, "open_questions": [QUESTION]},
        )
        assert rev_limited.status_code == 429

        # Preview & approve comp3, then re-approve same (run_id, approval_hash) -> ON CONFLICT DO NOTHING works
        prev3 = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": comp3_id, "context_defaults": {"state_code": "MS"}},
        )
        assert prev3.status_code == 200
        hash3 = prev3.json()["approval_hash"]

        app3a = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": comp3_id, "approval_hash": hash3, "context_defaults": {"state_code": "MS"}},
        )
        assert app3a.status_code == 200
        app3b = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": comp3_id, "approval_hash": hash3, "context_defaults": {"state_code": "MS"}},
        )
        assert app3b.status_code == 200
        assert app3b.json()["approved_hash"] == hash3

        # Execute moves to QUEUED_ENGINE and is idempotent on double-click
        ex1 = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": hash3})
        assert ex1.status_code == 202
        assert ex1.json()["status"] == "QUEUED"
        ex2 = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": hash3})
        assert ex2.status_code == 202
        assert ex2.json()["job_id"] == ex1.json()["job_id"]


@pytest.mark.asyncio
async def test_l4_compile_expression_gate_blocks_malformed_approval(db):
    """L4: compile_expression failure returns 422 before approval."""
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "l4-gate"})
        run_id = r_create.json()["id"]
        comp1_id = r_create.json()["active_compilation_id"]

        rev_bad = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": comp1_id,
                "clauses": CLAUSES,
                "rule": ["var"],  # passes AST operator whitelist but fails compile_expression!
                "open_questions": [],
            },
        )
        assert rev_bad.status_code == 201
        bad_comp_id = rev_bad.json()["id"]

        prev = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": bad_comp_id, "context_defaults": {"state_code": "MS"}},
        )
        assert prev.status_code == 422
        assert prev.json()["code"] == "VALIDATION_ERROR"

        # Even if client computes hash manually, /approve also rejects with 422
        target_dict = {
            "compilation_id": bad_comp_id,
            "clauses": CLAUSES,
            "rule": ["var"],
            "open_questions": [],
            "context_defaults": {"state_code": "MS"},
            "output_variable": OUTPUT,
            "input_fields": FIELDS,
            "rule_text": SOURCE["text"],
            "sources": [SOURCE],
            "period": "2026-10",
            "jurisdiction": "MS",
        }
        manual_hash = compute_approval_hash(target_dict)
        app_resp = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": bad_comp_id, "approval_hash": manual_hash, "context_defaults": {"state_code": "MS"}},
        )
        assert app_resp.status_code == 422


@pytest.mark.asyncio
async def test_sse_events_last_event_id_resume(db):
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "sse-1"})
        run_id = uuid.UUID(r_create.json()["id"])

        # Mark COMPLETE so SSE stream closes cleanly after replaying events
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE runs SET status = 'FAILED', updated_at = NOW() WHERE id = %s",
                (run_id,),
            )
            await append_run_step(conn, run_id=run_id, step_type="ERROR", status="FAILED", error_text="done")

        all_ev = await client.get(f"/runs/{run_id}/events")
        assert all_ev.status_code == 200
        ids = [int(line.split(": ", 1)[1]) for line in all_ev.text.splitlines() if line.startswith("id: ")]
        assert ids == [0, 1, 2, 3]

        # Resume from Last-Event-ID: 1 -> receives only 2 and 3
        resumed = await client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": "1"})
        assert resumed.status_code == 200
        resumed_ids = [int(line.split(": ", 1)[1]) for line in resumed.text.splitlines() if line.startswith("id: ")]
        assert resumed_ids == [2, 3]


@pytest.mark.asyncio
async def test_server_side_preset_matching_n5(db):
    """N5: client use_cached_preset=True is honored ONLY when request matches a registered preset."""
    preset_req = RunCreateRequest.model_validate(make_run_request_dict(case_id="R12"))
    recorded_payload = CompilationPayload(clauses=CLAUSES, rule=RULE, open_questions=[QUESTION])
    presets = FakePresets(
        presets=[
            PresetResponse(
                case_id="R12",
                title="MS CCPP",
                disclosure="Known, already-fixed defect",
                request=preset_req,
            )
        ],
        recorded={"R12": recorded_payload},
    )
    app = build_test_app(db, presets=presets)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Exact preset match with use_cached_preset=True -> RECORDED_TRACE & 0 spend rows
        r_cached = await client.post(
            "/runs",
            json=make_run_request_dict(use_cached_preset=True),
            headers={"Idempotency-Key": "preset-ok"},
        )
        assert r_cached.status_code == 201
        assert r_cached.json()["data_origin"] == "RECORDED_TRACE"
        assert r_cached.json()["preset_disclosure"] == "Known, already-fixed defect"
        async with db.connection() as conn:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM spend_ledger")
            assert (await cur.fetchone())["cnt"] == 0

        # 2. Tampered rule_text claiming case_id='R12' and use_cached_preset=True -> IGNORED (calls LLM + reserves spend)
        r_spoof = await client.post(
            "/runs",
            json=make_run_request_dict(rule_text="Spoofed text", use_cached_preset=True),
            headers={"Idempotency-Key": "preset-spoof"},
        )
        assert r_spoof.status_code == 422
        assert r_spoof.json()["details"]["reason"] == "CACHED_PRESET_MISS"
        async with db.connection() as conn:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM spend_ledger")
            assert (await cur.fetchone())["cnt"] == 0


@pytest.mark.asyncio
async def test_max_queued_jobs_limit(db):
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        approved_runs: list[tuple[str, str]] = []
        for idx in range(MAX_QUEUED_JOBS + 1):
            r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": f"q-{idx}"})
            run_id = r.json()["id"]
            comp_id = r.json()["active_compilation_id"]
            prev = await client.post(
                f"/runs/{run_id}/approval-preview",
                json={"compilation_id": comp_id, "context_defaults": {"state_code": "MS"}},
            )
            h = prev.json()["approval_hash"]
            await client.post(
                f"/runs/{run_id}/approve",
                json={"compilation_id": comp_id, "approval_hash": h, "context_defaults": {"state_code": "MS"}},
            )
            approved_runs.append((run_id, h))

        for run_id, h in approved_runs[:MAX_QUEUED_JOBS]:
            ex = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": h})
            assert ex.status_code == 202

        last_id, last_h = approved_runs[-1]
        ex_over = await client.post(f"/runs/{last_id}/execute", json={"approval_hash": last_h})
        assert ex_over.status_code == 429
        assert ex_over.json()["code"] == "MAX_QUEUED_JOBS_EXCEEDED"


def test_lazy_core_adapter_forwards_fields_and_output_type():
    from flipcheck_api.ports import LazyCoreAdapter, invoke_compile_expression, is_compile_error

    core = LazyCoreAdapter()
    req = RunCreateRequest.model_validate(make_run_request_dict())
    # Valid rule succeeds with 3-arg compile_expression
    invoke_compile_expression(core, RULE, req)

    # Hallucinated variable not in input_fields is rejected via CompileError
    with pytest.raises(Exception) as exc_info:
        invoke_compile_expression(core, ["eq", ["var", "hallucinated_field"], 1], req)
    assert is_compile_error(exc_info.value, core)

    # Output type mismatch (returning float for bool output) is rejected
    with pytest.raises(Exception) as exc_info_type:
        invoke_compile_expression(core, ["add", 1.0, 2.0], req)
    assert is_compile_error(exc_info_type.value, core)


@pytest.mark.asyncio
async def test_c1_approval_preview_and_approve_reject_invalid_rules_with_lazy_core(db):
    """C1: LazyCoreAdapter + /approval-preview + /approve must reject unknown fields & type mismatches with 422."""
    import inspect
    from flipcheck_api.ports import CorePort, LazyCoreAdapter
    from tests.api.conftest import FakeCore

    for cls in (CorePort, LazyCoreAdapter, FakeCore):
        sig = inspect.signature(cls.compile_expression)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        # self + rule + input_fields + output_type
        assert len(positional) >= 4, f"{cls.__name__}.compile_expression must accept (self, rule, input_fields, output_type)"

    app = build_test_app(db, core=LazyCoreAdapter())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "c1-api"})
        assert r_create.status_code == 201
        run_id = r_create.json()["id"]
        comp_id = r_create.json()["active_compilation_id"]

        for idx, bad_rule in enumerate(
            (
                ["eq", ["var", "hallucinated_field"], 1],
                ["add", 1.0, 2.0],
            )
        ):
            rev = await client.post(
                f"/runs/{run_id}/revisions",
                json={
                    "base_compilation_id": comp_id,
                    "clauses": CLAUSES,
                    "rule": bad_rule,
                    "open_questions": [],
                },
            )
            assert rev.status_code == 201
            comp_id = rev.json()["id"]

            prev = await client.post(
                f"/runs/{run_id}/approval-preview",
                json={"compilation_id": comp_id, "context_defaults": {"state_code": "MS"}},
            )
            assert prev.status_code == 422, f"preview should fail 422 for {bad_rule}"

            target_dict = {
                "compilation_id": comp_id,
                "clauses": CLAUSES,
                "rule": bad_rule,
                "open_questions": [],
                "context_defaults": {"state_code": "MS"},
                "output_variable": OUTPUT,
                "input_fields": FIELDS,
                "rule_text": SOURCE["text"],
                "sources": [SOURCE],
                "period": "2026-10",
                "jurisdiction": "MS",
            }
            app_resp = await client.post(
                f"/runs/{run_id}/approve",
                json={
                    "compilation_id": comp_id,
                    "approval_hash": compute_approval_hash(target_dict),
                    "context_defaults": {"state_code": "MS"},
                },
            )
            assert app_resp.status_code == 422, f"approve should fail 422 for {bad_rule}"


@pytest.mark.asyncio
async def test_h1_empty_or_unavailable_engine_variables_refuses_custom_runs(db):
    """H1: custom runs must be refused (not silently accepted) when engine variables are empty or unavailable."""
    from contracts.schemas import EngineVariablesResponse

    empty_vars = FakeEngineVariables(
        EngineVariablesResponse(engine_version=LIVE_ENGINE_VERSION, output_variables=[], input_fields=[])
    )
    app_empty = build_test_app(db, engine_variables=empty_vars)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_empty), base_url="http://test") as client:
        r_empty = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h1-empty"})
        assert r_empty.status_code == 503
        assert ErrorResponse.model_validate(r_empty.json()).code == "ENGINE_UNAVAILABLE"

        # Duplicate input_fields must still be rejected with 422 unconditionally
        dup_fields = make_run_request_dict(input_fields=[FIELDS[0], {**FIELDS[0], "entity": "person"}])
        r_dup = await client.post("/runs", json=dup_fields, headers={"Idempotency-Key": "h1-dup"})
        assert r_dup.status_code == 422

    class _BrokenEngineVars:
        def get_engine_variables(self) -> EngineVariablesResponse:
            raise RuntimeError("engine warm failed")

    app_broken = build_test_app(db, engine_variables=_BrokenEngineVars())  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_broken), base_url="http://test") as client:
        r_broken = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h1-broken"})
        assert r_broken.status_code == 503
        assert ErrorResponse.model_validate(r_broken.json()).code == "ENGINE_UNAVAILABLE"

    async with db.connection() as conn:
        cnt = (await (await conn.execute("SELECT COUNT(*) AS c FROM spend_ledger")).fetchone())["c"]
        assert cnt == 0


@pytest.mark.asyncio
async def test_h2_xff_trusted_proxy_hops_and_bounded_rate_limiter(db):
    """H2: X-Forwarded-For is ignored unless trusted_proxy_hops > 0, and rate limiter memory is bounded."""
    from flipcheck_api.app import create_app
    from flipcheck_api.workflow import SlidingWindowRateLimiter
    from tests.api.conftest import make_fake_router

    # Default trusted_proxy_hops=0 ignores spoofed X-Forwarded-For
    app_default = build_test_app(db, enable_rate_limits=True, run_rate_limit=1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_default), base_url="http://test") as client:
        r1 = await client.post(
            "/runs",
            json=make_run_request_dict(),
            headers={"Idempotency-Key": "h2-d1", "X-Forwarded-For": "1.1.1.1"},
        )
        assert r1.status_code == 201
        r2 = await client.post(
            "/runs",
            json=make_run_request_dict(),
            headers={"Idempotency-Key": "h2-d2", "X-Forwarded-For": "1.1.1.2"},
        )
        assert r2.status_code == 429

    # With trusted_proxy_hops=1, read 1 hop from right (cannot spoof by prepending leftmost IP)
    app_hops = create_app(
        db=db,
        core=FakeCore(),
        engine=FakeEngine(),
        presets=FakePresets(),
        engine_variables=FakeEngineVariables(),
        model_router=make_fake_router(db),
        enable_rate_limits=True,
        run_rate_limit=1,
        trusted_proxy_hops=1,
        client_ip_source="x-forwarded-for",
        start_background_tasks=False,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_hops), base_url="http://test") as client:
        ok = await client.post(
            "/runs",
            json=make_run_request_dict(),
            headers={"Idempotency-Key": "h2-h1", "X-Forwarded-For": "9.9.9.9, 203.0.113.10"},
        )
        assert ok.status_code == 201
        # Spoofing leftmost IP with same rightmost proxy-appended IP still hits 429
        blocked = await client.post(
            "/runs",
            json=make_run_request_dict(),
            headers={"Idempotency-Key": "h2-h2", "X-Forwarded-For": "8.8.8.8, 203.0.113.10"},
        )
        assert blocked.status_code == 429
        # Different client IP appended by trusted proxy is allowed
        other = await client.post(
            "/runs",
            json=make_run_request_dict(),
            headers={"Idempotency-Key": "h2-h3", "X-Forwarded-For": "8.8.8.8, 203.0.113.11"},
        )
        assert other.status_code == 201

    # Bounded memory in SlidingWindowRateLimiter
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60, enabled=True, max_keys=5)
    for idx in range(20):
        limiter.check_and_record(f"198.51.100.{idx}")
    assert len(limiter._hits) <= 5


@pytest.mark.asyncio
async def test_h4_and_m8_validate_compilation_unmapped_and_surface_open_questions(db):
    """H4 + M8: validate_compilation checks quotes/IDs/fields, keeps deterministic unmapped, and wires surface_open_questions."""
    from flipcheck_api.ports import LazyCoreAdapter
    from tests.api.conftest import make_anthropic_transport

    bad_llm_payload = {
        "abstain": False,
        "abstain_reason": "",
        "clauses": [
            {
                "id": "C1",
                "type": "threshold",
                "quote": "completely fabricated quote not in source",
                "fields": ["unknown_clause_field"],
            },
            {
                "id": "C1",
                "type": "threshold",
                "quote": "$52,034.45",
                "fields": ["ms_ccpp_countable_income"],
            },
        ],
        "rule": json.dumps(["if", ["le", ["var", "ms_ccpp_countable_income"], 4336.2], True, None]),
        # Fake model unmapped list must NOT hide the real uncovered sentence 0
        "unmapped_sentences": [{"index": 99, "reason": "fake excuse"}],
        "open_questions": [],
        "notes": "",
    }
    app = build_test_app(
        db,
        core=LazyCoreAdapter(),
        transport=make_anthropic_transport(payload_dict=bad_llm_payload),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h4-m8"})
        assert r_create.status_code == 201
        run_id = r_create.json()["id"]
        comp_id = r_create.json()["active_compilation_id"]

        comp = (await client.get(f"/runs/{run_id}/compilations/{comp_id}")).json()
        assert comp["checker_valid"] is False
        joined_warnings = " | ".join(comp["checker_warnings"])
        assert "not an exact substring" in joined_warnings
        assert "duplicate clause id" in joined_warnings
        assert "unknown field unknown_clause_field" in joined_warnings
        # Deterministic unmapped sentence 0 preserved (not replaced by fake index 99)
        assert [u["index"] for u in comp["unmapped_sentences"]] == [0]
        # surface_open_questions wired in drafting -> auto question surfaced for null branch
        assert len(comp["open_questions"]) == 1
        assert comp["open_questions"][0]["id"].startswith("Q_AUTO_")

        # surface_open_questions wired in create_revision as well
        rev = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": comp_id,
                "clauses": CLAUSES,
                "rule": ["if", ["le", ["var", "ms_ccpp_countable_income"], 4336.2], True, None],
                "open_questions": [],
            },
        )
        assert rev.status_code == 201
        assert len(rev.json()["open_questions"]) == 1
        assert rev.json()["open_questions"][0]["id"].startswith("Q_AUTO_")


@pytest.mark.asyncio
async def test_h7_and_l5_plus_json_duplicate_keys_and_malformed_content_length(db):
    """H7 (+json duplicate keys -> 400) and L5 (malformed Content-Length -> 400)."""
    app = build_test_app(db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        dup_body = (
            '{"case_id":"R12","rule_text":"hi","jurisdiction":"MS","jurisdiction":"NJ","period":"2026-10"}'
        )
        r_patch = await client.post(
            "/runs",
            content=dup_body,
            headers={"Content-Type": "application/merge-patch+json", "Idempotency-Key": "h7-1"},
        )
        assert r_patch.status_code == 400
        assert ErrorResponse.model_validate(r_patch.json()).code == "MALFORMED_BODY"

        r_cl = await client.post(
            "/runs",
            content=b"{}",
            headers={
                "Content-Type": "application/json",
                "Content-Length": "not-a-number",
                "Idempotency-Key": "l5-1",
            },
        )
        assert r_cl.status_code == 400
        assert ErrorResponse.model_validate(r_cl.json()).code == "MALFORMED_BODY"
        assert r_cl.headers.get("x-agpl-source") == "/api/source"


@pytest.mark.asyncio
async def test_h8_concurrent_execute_enforces_max_queued_jobs(db):
    """H8: concurrent /execute calls must serialize queue count check with pg_advisory_xact_lock."""
    import asyncio

    app = build_test_app(db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        approved: list[tuple[str, str]] = []
        for idx in range(MAX_QUEUED_JOBS + 3):
            r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": f"h8-{idx}"})
            run_id = r.json()["id"]
            comp_id = r.json()["active_compilation_id"]
            h = (
                await client.post(
                    f"/runs/{run_id}/approval-preview",
                    json={"compilation_id": comp_id, "context_defaults": {"state_code": "MS"}},
                )
            ).json()["approval_hash"]
            await client.post(
                f"/runs/{run_id}/approve",
                json={"compilation_id": comp_id, "approval_hash": h, "context_defaults": {"state_code": "MS"}},
            )
            approved.append((run_id, h))

        responses = await asyncio.gather(
            *(client.post(f"/runs/{rid}/execute", json={"approval_hash": h}) for rid, h in approved)
        )
        statuses = sorted(r.status_code for r in responses)
        assert statuses.count(202) == MAX_QUEUED_JOBS
        assert statuses.count(429) == 3

    async with db.connection() as conn:
        cnt = (
            await (
                await conn.execute("SELECT COUNT(*) AS c FROM engine_jobs WHERE status IN ('QUEUED', 'LEASED')")
            ).fetchone()
        )["c"]
        assert cnt == MAX_QUEUED_JOBS

    # Also verify execute_run acquires EXECUTE_QUEUE_LOCK_ID (741903) before inserting a new job
    from flipcheck_api.workflow import EXECUTE_QUEUE_LOCK_ID

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_extra = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h8-lock"})
        extra_id = r_extra.json()["id"]
        extra_comp = r_extra.json()["active_compilation_id"]
        extra_h = (
            await client.post(
                f"/runs/{extra_id}/approval-preview",
                json={"compilation_id": extra_comp, "context_defaults": {"state_code": "MS"}},
            )
        ).json()["approval_hash"]
        await client.post(
            f"/runs/{extra_id}/approve",
            json={"compilation_id": extra_comp, "approval_hash": extra_h, "context_defaults": {"state_code": "MS"}},
        )

        # Hold EXECUTE_QUEUE_LOCK_ID on a dedicated connection; execute_run must wait on the advisory lock
        async with db.transaction() as lock_conn:
            await lock_conn.execute("SELECT pg_advisory_xact_lock(%s)", (EXECUTE_QUEUE_LOCK_ID,))
            # Delete one queued job inside another session isn't needed; we expect 429 once lock releases
            pending = asyncio.create_task(
                client.post(f"/runs/{extra_id}/execute", json={"approval_hash": extra_h})
            )
            await asyncio.sleep(0.15)
            assert not pending.done(), "execute_run must serialize on EXECUTE_QUEUE_LOCK_ID"
        resp_after_lock = await asyncio.wait_for(pending, timeout=2.0)
        assert resp_after_lock.status_code == 429


@pytest.mark.asyncio
async def test_h12_and_l6_complete_run_immutable_and_findings_rules(db):
    """H12-API + L6-API: COMPLETE runs return 409 on revision/approve; get_findings [] when unapproved; disclosure scoped."""
    preset_req = RunCreateRequest.model_validate(make_run_request_dict(case_id="R12"))
    presets = FakePresets(
        presets=[
            PresetResponse(
                case_id="R12",
                title="MS CCPP",
                disclosure="Known, already-fixed defect",
                request=preset_req,
            )
        ]
    )
    app = build_test_app(db, presets=presets)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h12-l6"})
        run_id = r.json()["id"]
        comp_id = r.json()["active_compilation_id"]
        h = (
            await client.post(
                f"/runs/{run_id}/approval-preview",
                json={"compilation_id": comp_id, "context_defaults": {"state_code": "MS"}},
            )
        ).json()["approval_hash"]
        await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": comp_id, "approval_hash": h, "context_defaults": {"state_code": "MS"}},
        )
        await client.post(f"/runs/{run_id}/execute", json={"approval_hash": h})

        from flipcheck_api.reaper import LeaseReaper
        from flipcheck_api.worker import EngineWorker

        worker = EngineWorker(
            db,
            core=app.state.core,
            engine=app.state.engine,
            presets=presets,
            reaper=LeaseReaper(db, instance_id="r-h12"),
            instance_id="w-h12",
        )
        try:
            assert await worker.process_one_job() is True
        finally:
            await worker.release_advisory_lock()

        # L6-API: MATCH finding must NOT carry preset_disclosure
        findings = (await client.get(f"/runs/{run_id}/findings")).json()
        assert len(findings) >= 1
        assert all(f["review_label"] == "MATCH" for f in findings)
        assert all(f["preset_disclosure"] is None for f in findings)

        # H12-API: revision and approve on COMPLETE run must return 409, not 500
        rev_complete = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": comp_id,
                "clauses": CLAUSES,
                "rule": RULE,
                "open_questions": [],
            },
        )
        assert rev_complete.status_code == 409

        app_complete = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": comp_id, "approval_hash": h, "context_defaults": {"state_code": "MS"}},
        )
        assert app_complete.status_code == 409

        # H12-API: get_findings returns [] when approved_hash is NULL (even if prior findings exist in DB)
        r2 = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h12-null"})
        run2_id = r2.json()["id"]
        comp2_id = r2.json()["active_compilation_id"]
        h2 = (
            await client.post(
                f"/runs/{run2_id}/approval-preview",
                json={"compilation_id": comp2_id, "context_defaults": {"state_code": "MS"}},
            )
        ).json()["approval_hash"]
        await client.post(
            f"/runs/{run2_id}/approve",
            json={"compilation_id": comp2_id, "approval_hash": h2, "context_defaults": {"state_code": "MS"}},
        )
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO households (fingerprint, inputs_json)
                VALUES ('%s', '{}') ON CONFLICT DO NOTHING
                """
                % ("a" * 64)
            )
            await conn.execute(
                """
                INSERT INTO findings (
                    id, run_id, approval_hash, pair_id, left_fingerprint, right_fingerprint,
                    changed_field, expected_left, expected_right, engine_outputs_json,
                    review_label, data_origin, clause_quote
                )
                VALUES (%s, %s, %s, 'pair-0', %s, %s, 'x', 'true', 'false', '{}', 'MATCH', 'LIVE_ENGINE', 'q')
                """,
                (uuid.uuid4(), run2_id, h2, "a" * 64, "a" * 64),
            )
        # Revise to clear approved_hash
        rev2 = await client.post(
            f"/runs/{run2_id}/revisions",
            json={"base_compilation_id": comp2_id, "clauses": CLAUSES, "rule": RULE, "open_questions": []},
        )
        assert rev2.status_code == 201
        assert (await client.get(f"/runs/{run2_id}/findings")).json() == []


@pytest.mark.asyncio
async def test_m6_noncanonical_ipv4_cgnat_and_safe_defaults(db, monkeypatch):
    """M6: non-canonical IPv4/CGNAT URLs blocked and production security flags default to True."""
    from flipcheck_api.app import create_app

    app = build_test_app(db, strict_https_citations=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for bad_url in (
            "https://2130706433/secret",
            "https://0x7f000001/secret",
            "https://0177.0.0.1/secret",
            "https://127.1/secret",
            "https://100.64.0.1/internal",
            "https://0.0.0.0/internal",
        ):
            bad_src = make_run_request_dict(sources=[{**SOURCE, "url": bad_url}])
            resp = await client.post("/runs", json=bad_src, headers={"Idempotency-Key": f"m6-{bad_url}"})
            assert resp.status_code == 422, bad_url

    monkeypatch.delenv("FLIPCHECK_ENV", raising=False)
    default_app = create_app(db=db, start_background_tasks=False)
    assert default_app.state.workflow.strict_https_citations is True
    assert default_app.state.workflow.run_rate_limiter.enabled is True
    assert default_app.state.workflow.execute_rate_limiter.enabled is True


@pytest.mark.asyncio
async def test_m9_sse_connection_cap_and_negative_cursor_rejected(db):
    """M9: SSE streams enforce concurrent connection caps and reject negative cursors."""
    import asyncio
    from flipcheck_api.app import create_app
    from tests.api.conftest import make_fake_router

    app = create_app(
        db=db,
        core=FakeCore(),
        engine=FakeEngine(),
        presets=FakePresets(),
        engine_variables=FakeEngineVariables(),
        model_router=make_fake_router(db),
        start_background_tasks=False,
        sse_poll_interval=0.2,
        sse_max_polls=5,
        max_sse_connections=2,
        max_sse_per_ip=2,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "m9-1"})
        run_id = r_create.json()["id"]

        # Negative cursor -> 422
        r_neg = await client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": "-1"})
        assert r_neg.status_code == 422
        r_neg_q = await client.get(f"/runs/{run_id}/events?after_step=-5")
        assert r_neg_q.status_code == 422

        # When global/per-IP SSE connection cap is reached, new SSE stream returns 429 and recovers after release
        tracker = app.state.sse_tracker
        tracker.acquire("127.0.0.1")
        tracker.acquire("127.0.0.1")
        try:
            r_over = await client.get(f"/runs/{run_id}/events")
            assert r_over.status_code == 429
            assert ErrorResponse.model_validate(r_over.json()).code == "RATE_OR_QUEUE_LIMIT"
        finally:
            tracker.release("127.0.0.1")
            tracker.release("127.0.0.1")

        async with client.stream("GET", f"/runs/{run_id}/events") as s3:
            assert s3.status_code == 200
