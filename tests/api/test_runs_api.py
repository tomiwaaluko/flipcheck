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
        assert r_spoof.status_code == 201
        assert r_spoof.json()["data_origin"] == "LIVE_ENGINE"
        async with db.connection() as conn:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM spend_ledger")
            assert (await cur.fetchone())["cnt"] == 1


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
