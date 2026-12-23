"""Regression tests for the independent Wave-1 re-check findings.

Each test exercises the production API/worker/SQL wiring. Small fakes are used
only at documented port boundaries; they do not bypass the defect under test.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from decimal import Decimal, ROUND_CEILING
from typing import Any, Sequence

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from contracts.schemas import (
    ClauseSpec,
    CompilationPayload,
    OpenQuestion,
    PresetResponse,
    RunCreateRequest,
)
import flipcheck_api.worker as worker_module
from flipcheck_api.model_router import estimate_call_cost_usd, estimate_prompt_tokens
from flipcheck_api.ports import DefaultEngineVariablesAdapter
from flipcheck_engine import runner

from tests.api.conftest import (
    CLAUSES,
    QUESTION,
    RULE,
    SOURCE,
    FakeCore,
    FakeEngine,
    FakeEngineVariables,
    FakePresets,
    build_test_app,
    make_anthropic_transport,
    make_run_request_dict,
)


def client_for(
    app: Any,
    *,
    peer: tuple[str, int] = ("127.0.0.1", 12345),
    raise_app_exceptions: bool = True,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=peer, raise_app_exceptions=raise_app_exceptions),
        base_url="http://test",
    )


def llm_ok_response(payload: dict[str, Any] | None = None) -> httpx.Response:
    body = payload or {
        "abstain": False,
        "abstain_reason": "",
        "clauses": CLAUSES,
        "rule": json.dumps(RULE),
        "unmapped_sentences": [],
        "open_questions": [QUESTION],
        "notes": "",
    }
    return httpx.Response(
        200,
        json={
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": json.dumps(body)}],
            "usage": {"input_tokens": 400, "output_tokens": 120},
        },
    )


async def create_run(client: httpx.AsyncClient, key: str, **changes: Any) -> httpx.Response:
    return await client.post(
        "/runs",
        json=make_run_request_dict(**changes),
        headers={"Idempotency-Key": key},
    )


async def approve_and_queue(client: httpx.AsyncClient, run_payload: dict[str, Any]) -> tuple[str, str]:
    run_id = run_payload["id"]
    compilation_id = run_payload["active_compilation_id"]
    context = {"state_code": "MS"}
    preview = await client.post(
        f"/runs/{run_id}/approval-preview",
        json={"compilation_id": compilation_id, "context_defaults": context},
    )
    assert preview.status_code == 200, preview.text
    approval_hash = preview.json()["approval_hash"]
    approved = await client.post(
        f"/runs/{run_id}/approve",
        json={"compilation_id": compilation_id, "approval_hash": approval_hash, "context_defaults": context},
    )
    assert approved.status_code == 200, approved.text
    queued = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": approval_hash})
    assert queued.status_code == 202, queued.text
    return run_id, approval_hash


@pytest.mark.asyncio
async def test_n1_reaper_resumes_crashed_draft_with_keyword_fencing(db):
    class Crash(BaseException):
        pass

    state = {"mode": "crash", "calls": 0}

    async def handler(_request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["mode"] == "crash":
            raise Crash("simulated process death during provider call")
        return llm_ok_response()

    app = build_test_app(db, transport=httpx.MockTransport(handler))
    workflow = app.state.workflow
    reaper = app.state.reaper

    try:
        await workflow.create_run(RunCreateRequest.model_validate(make_run_request_dict()), idempotency_key="n1-crash")
    except Crash:
        pass

    async with db.connection() as conn:
        row = await (await conn.execute("SELECT id, status, attempt FROM runs")).fetchone()
    assert row is not None and row["status"] == "DRAFTING"
    run_id = row["id"]

    state["mode"] = "ok"
    async with db.transaction() as conn:
        await conn.execute("UPDATE runs SET lease_expires_at = NOW() - interval '1 second' WHERE id = %s", (run_id,))
    report = await reaper.reap_once()
    assert len(report.reclaimed_draft_runs) == 1
    if reaper._resume_tasks:
        await asyncio.gather(*list(reaper._resume_tasks), return_exceptions=True)

    async with db.connection() as conn:
        row = await (
            await conn.execute("SELECT status, attempt, active_compilation_id FROM runs WHERE id=%s", (run_id,))
        ).fetchone()
    assert row["status"] == "AWAITING_APPROVAL"
    assert row["attempt"] == 2
    assert row["active_compilation_id"] is not None
    assert state["calls"] == 2


@pytest.mark.asyncio
async def test_n2_railway_x_real_ip_is_configurable_and_xff_cannot_be_forged(db, monkeypatch, caplog):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("FLIPCHECK_CLIENT_IP_SOURCE", "x-real-ip")
    app = build_test_app(db, enable_rate_limits=True, run_rate_limit=1)
    proxy_peer = ("100.64.0.3", 41000)
    forged_xff = "198.51.100.99"

    caplog.set_level(logging.INFO, logger="flipcheck.routes")
    async with client_for(app, peer=proxy_peer) as client:
        first = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="N2A"),
            headers={"Idempotency-Key": "n2-a", "X-Real-IP": "203.0.113.10", "X-Forwarded-For": forged_xff},
        )
        second = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="N2B"),
            headers={"Idempotency-Key": "n2-b", "X-Real-IP": "203.0.113.11", "X-Forwarded-For": forged_xff},
        )
        repeat_first = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="N2C"),
            headers={"Idempotency-Key": "n2-c", "X-Real-IP": "203.0.113.10", "X-Forwarded-For": forged_xff},
        )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert repeat_first.status_code == 429
    assert any(
        "client_ip_resolved source=x-real-ip client_ip=203.0.113.10 peer=100.64.0.3" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_n3_health_fails_when_worker_not_running_or_restart_required(db):
    app = build_test_app(db)
    app.state.expect_worker_running = True
    async with client_for(app, raise_app_exceptions=False) as client:
        stopped = await client.get("/health")
        app.state.worker._engine_poisoned = True
        poisoned = await client.get("/health")
    assert stopped.status_code == 503
    assert poisoned.status_code == 503
    assert poisoned.json()["details"]["worker"]["ok"] is False


@pytest.mark.asyncio
async def test_n3_clean_chunk_timeout_does_not_poison_worker(db, monkeypatch):
    monkeypatch.delenv("FLIPCHECK_EXIT_ON_TIMEOUT", raising=False)

    class CleanTimeoutEngine(FakeEngine):
        def evaluate_chunk(self, request, households: Sequence[Any]):
            raise runner.EngineTimeoutError("chunk deadline stopped cleanly")

    app = build_test_app(db, core=FakeCore(household_count=1), engine=CleanTimeoutEngine())
    async with client_for(app) as client:
        created = await create_run(client, "n3-clean-timeout")
        assert created.status_code == 201, created.text
        await approve_and_queue(client, created.json())

    worker = app.state.worker
    try:
        assert await worker.process_one_job() is True
        assert worker.requires_restart is False
    finally:
        await worker.release_advisory_lock()


@pytest.mark.asyncio
async def test_n3_forced_restart_exits_nonzero_only_after_requeue_commit(db, monkeypatch):
    monkeypatch.setenv("FLIPCHECK_EXIT_ON_TIMEOUT", "1")
    observations: list[tuple[int, str | None]] = []

    def fake_exit(code: int) -> None:
        url = os.environ["TEST_DATABASE_URL"]
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f"SET search_path TO {db.schema}")
            row = conn.execute("SELECT status FROM engine_jobs ORDER BY created_at DESC LIMIT 1").fetchone()
            status = row[0] if row else None
        observations.append((code, status))

    class CleanTimeoutEngine(FakeEngine):
        def evaluate_chunk(self, request, households: Sequence[Any]):
            raise runner.EngineTimeoutError("chunk deadline requires restart", restart_required=True)

    app = build_test_app(db, core=FakeCore(household_count=1), engine=CleanTimeoutEngine())
    async with client_for(app) as client:
        created = await create_run(client, "n3-exit-order")
        assert created.status_code == 201, created.text
        await approve_and_queue(client, created.json())

    worker = app.state.worker
    monkeypatch.setattr(worker_module.os, "_exit", fake_exit)
    try:
        assert await worker.process_one_job() is True
        assert observations == [(1, "QUEUED")]
    finally:
        await worker.release_advisory_lock()


@pytest.mark.asyncio
async def test_n4_cost_model_splits_input_and_output_and_max_size_rule_reaches_primary(db):
    system_prompt = "s" * 10_000
    user_prompt = "u" * 10_000
    max_output = 4096
    estimate = estimate_call_cost_usd("anthropic", "claude-sonnet-5-6", system_prompt, user_prompt, max_output)
    prompt_tokens = estimate_prompt_tokens(system_prompt, user_prompt)
    expected = (
        (Decimal(prompt_tokens) * Decimal("2.00") + Decimal(max_output) * Decimal("10.00"))
        / Decimal(1_000_000)
    ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
    assert estimate == expected
    assert estimate < Decimal("0.25")

    from flipcheck_core.prompts import build_compile_prompt

    two_kb_text = "x" * 2_000
    two_kb_source = dict(SOURCE)
    two_kb_source["text"] = two_kb_text
    two_kb_request = RunCreateRequest.model_validate(
        make_run_request_dict(rule_text=two_kb_text, sources=[two_kb_source])
    )
    compile_system, compile_user = build_compile_prompt(two_kb_request)
    primary_reserve = estimate_call_cost_usd("anthropic", "claude-sonnet-5-6", compile_system, compile_user)
    fallback_reserve = estimate_call_cost_usd("google", "gemini-4-hydrogen", compile_system, compile_user)
    assert primary_reserve + fallback_reserve <= Decimal("0.25")

    large_text = "x" * 25_600
    large_source = dict(SOURCE)
    large_source["text"] = large_text
    large_source["citation"] = "Large synthetic regression source"

    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return llm_ok_response()

    app = build_test_app(db, transport=httpx.MockTransport(handler))
    async with client_for(app, raise_app_exceptions=False) as client:
        response = await create_run(
            client,
            "n4-large",
            case_id="N4LARGE",
            rule_text=large_text,
            sources=[large_source],
        )
    assert response.status_code == 201, response.text
    assert calls and calls[0]["model"] == "claude-sonnet-5-6"


@pytest.mark.asyncio
async def test_n5_idempotent_repeat_is_returned_before_engine_metadata_validation(db):
    class FlakyEngineVariables(FakeEngineVariables):
        def __init__(self):
            super().__init__()
            self.fail = False

        def get_engine_variables(self):
            if self.fail:
                raise RuntimeError("engine metadata unavailable")
            return super().get_engine_variables()

    vars_adapter = FlakyEngineVariables()
    app = build_test_app(db, engine_variables=vars_adapter)
    async with client_for(app, raise_app_exceptions=False) as client:
        first = await create_run(client, "n5-repeat")
        assert first.status_code == 201, first.text
        vars_adapter.fail = True
        repeat = await create_run(client, "n5-repeat")
    assert repeat.status_code == 201, repeat.text
    assert repeat.json()["id"] == first.json()["id"]


@pytest.mark.asyncio
async def test_n5_recorded_preset_skips_engine_metadata_lookup(db):
    class CountingUnavailableVariables:
        def __init__(self):
            self.calls = 0

        def get_engine_variables(self):
            self.calls += 1
            raise RuntimeError("engine unavailable")

    request = RunCreateRequest.model_validate(make_run_request_dict(case_id="N5PRESET"))
    preset = PresetResponse(case_id="N5PRESET", title="Recorded regression preset", request=request)
    recorded = CompilationPayload(
        clauses=[ClauseSpec.model_validate(c) for c in CLAUSES],
        rule=RULE,
        open_questions=[OpenQuestion.model_validate(QUESTION)],
    )
    vars_adapter = CountingUnavailableVariables()
    app = build_test_app(
        db,
        presets=FakePresets([preset], {"N5PRESET": recorded}),
        engine_variables=vars_adapter,
    )
    async with client_for(app, raise_app_exceptions=False) as client:
        response = await create_run(client, "n5-preset", case_id="N5PRESET", use_cached_preset=True)
    assert response.status_code == 201, response.text
    assert vars_adapter.calls == 0


@pytest.mark.asyncio
async def test_n5_custom_run_fails_fast_while_engine_is_warming(db):
    runner._reset_for_tests()
    acquired = runner._ENGINE_LOCK.acquire(blocking=False)
    assert acquired
    app = build_test_app(db, engine_variables=DefaultEngineVariablesAdapter())
    async with client_for(app, raise_app_exceptions=False) as client:
        pending = asyncio.create_task(create_run(client, "n5-warming"))
        await asyncio.sleep(0.05)
        finished_while_locked = pending.done()
        runner._ENGINE_LOCK.release()
        try:
            response = await pending
        finally:
            runner._reset_for_tests()
    assert finished_while_locked
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "5"


@pytest.mark.asyncio
async def test_n5_engine_variables_endpoint_returns_503_when_engine_unavailable(db):
    class UnavailableVariables:
        def get_engine_variables(self):
            raise RuntimeError("policyengine import failed")

    app = build_test_app(db, engine_variables=UnavailableVariables())
    async with client_for(app, raise_app_exceptions=False) as client:
        response = await client.get("/engine/variables")
    assert response.status_code == 503
    assert response.json()["code"] == "ENGINE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_n6_answered_or_unrelated_question_cannot_hide_undecided_null_branch(db):
    null_rule = ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 52034.45, 12]], True, None]
    answered_same_clause = {
        "id": "Q_ANSWERED",
        "prompt": "Already answered question about the same clause",
        "default_assumption": "false",
        "resolved_value": False,
        "affected_clause_ids": ["C1"],
    }
    payload = {
        "abstain": False,
        "abstain_reason": "",
        "clauses": CLAUSES,
        "rule": json.dumps(null_rule),
        "unmapped_sentences": [],
        "open_questions": [answered_same_clause],
        "notes": "",
    }
    app = build_test_app(db, transport=make_anthropic_transport(payload_dict=payload))
    async with client_for(app, raise_app_exceptions=False) as client:
        created = await create_run(client, "n6-null")
        assert created.status_code == 201, created.text
        comp = await client.get(f"/runs/{created.json()['id']}/compilations/{created.json()['active_compilation_id']}")
        assert comp.status_code == 200, comp.text
        body = comp.json()
        assert any("undecided" in warning.lower() and "null" in warning.lower() for warning in body["checker_warnings"])
        unresolved = [q for q in body["open_questions"] if q["resolved_value"] is None]
        assert unresolved, body["open_questions"]

        preview = await client.post(
            f"/runs/{created.json()['id']}/approval-preview",
            json={"compilation_id": created.json()["active_compilation_id"], "context_defaults": {"state_code": "MS"}},
        )
    assert preview.status_code == 200, preview.text
    assert preview.json()["target"]["rule"] == null_rule


@pytest.mark.asyncio
async def test_n7_repeated_execute_during_chunk_commit_does_not_deadlock(db, monkeypatch):
    app = build_test_app(db, core=FakeCore(household_count=1))
    async with client_for(app, raise_app_exceptions=False) as client:
        created = await create_run(client, "n7-deadlock")
        assert created.status_code == 201, created.text
        run_id, approval_hash = await approve_and_queue(client, created.json())

        append_entered = asyncio.Event()
        allow_append = asyncio.Event()
        original_append = worker_module.append_run_step

        async def synchronized_append(conn, *, run_id, step_type, status, payload=None, error_text=None):
            if step_type == "ENGINE_CHUNK":
                append_entered.set()
                await allow_append.wait()
            return await original_append(
                conn,
                run_id=run_id,
                step_type=step_type,
                status=status,
                payload=payload,
                error_text=error_text,
            )

        monkeypatch.setattr(worker_module, "append_run_step", synchronized_append)
        worker_task = asyncio.create_task(app.state.worker.process_one_job())
        await asyncio.wait_for(append_entered.wait(), timeout=2)
        execute_task = asyncio.create_task(client.post(f"/runs/{run_id}/execute", json={"approval_hash": approval_hash}))
        await asyncio.sleep(0.15)
        allow_append.set()
        execute_response, worker_result = await asyncio.wait_for(asyncio.gather(execute_task, worker_task), timeout=5)

    await app.state.worker.release_advisory_lock()
    assert worker_result is True
    assert execute_response.status_code == 202, execute_response.text
    async with db.connection() as conn:
        row = await (await conn.execute("SELECT status FROM runs WHERE id=%s", (run_id,))).fetchone()
    assert row["status"] == "COMPLETE"


@pytest.mark.asyncio
async def test_n8_lost_drafting_lease_returns_run_instead_of_500(db):
    started = asyncio.Event()
    release_model = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        started.set()
        await release_model.wait()
        return llm_ok_response()

    app = build_test_app(db, transport=httpx.MockTransport(handler))
    async with client_for(app, raise_app_exceptions=False) as client:
        pending = asyncio.create_task(create_run(client, "n8-lost-lease"))
        await asyncio.wait_for(started.wait(), timeout=2)
        async with db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                    UPDATE runs
                    SET lease_owner = 'another-owner', attempt = attempt + 1,
                        lease_expires_at = NOW() + interval '5 minutes'
                    RETURNING id
                    """
                )
            ).fetchone()
        assert row is not None
        release_model.set()
        response = await asyncio.wait_for(pending, timeout=3)
    assert response.status_code == 201, response.text
    assert response.json()["id"] == str(row["id"])


@pytest.mark.asyncio
async def test_n9_checker_invalid_revision_cannot_be_previewed_or_approved(db):
    app = build_test_app(db)
    async with client_for(app, raise_app_exceptions=False) as client:
        created = await create_run(client, "n9-invalid")
        assert created.status_code == 201, created.text
        run_id = created.json()["id"]
        base_id = created.json()["active_compilation_id"]
        invalid_clause = dict(CLAUSES[0])
        invalid_clause["quote"] = "this sentence is fabricated and does not appear in the source"
        revision = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": base_id,
                "clauses": [invalid_clause],
                "rule": RULE,
                "open_questions": [],
            },
        )
        assert revision.status_code == 201, revision.text
        revision_id = revision.json()["id"]
        assert revision.json()["checker_valid"] is False
        preview = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": revision_id, "context_defaults": {"state_code": "MS"}},
        )
    assert preview.status_code == 422
    assert "checker" in preview.json()["message"].lower()


@pytest.mark.asyncio
async def test_n10_complete_run_findings_and_engine_jobs_are_immutable_in_sql(db):
    app = build_test_app(db, core=FakeCore(household_count=1))
    async with client_for(app) as client:
        created = await create_run(client, "n10-immutable")
        assert created.status_code == 201, created.text
        run_id, approval_hash = await approve_and_queue(client, created.json())

    async with db.transaction() as conn:
        fp = "n10-household-fingerprint"
        await conn.execute("INSERT INTO households (fingerprint, inputs_json) VALUES (%s, %s)", (fp, Jsonb({})))
        await conn.execute(
            """
            INSERT INTO findings (
                id, run_id, approval_hash, pair_id, left_fingerprint, right_fingerprint,
                changed_field, expected_left, expected_right, engine_outputs_json,
                review_label, data_origin, clause_quote
            ) VALUES (gen_random_uuid(), %s, %s, 'pair-1', %s, %s, 'income', NULL, NULL, '{}', 'MATCH', 'LIVE_ENGINE', '')
            """,
            (run_id, approval_hash, fp, fp),
        )
        await conn.execute("UPDATE runs SET status = 'COMPLETE', updated_at = NOW() WHERE id = %s", (run_id,))

    async def write_error(sql: str, params: tuple[Any, ...]) -> Exception | None:
        try:
            async with db.transaction() as conn:
                await conn.execute(sql, params)
        except Exception as exc:  # asserting the SQL guard itself raised
            return exc
        return None

    update_error = await write_error("UPDATE findings SET changed_field = 'x' WHERE run_id = %s", (run_id,))
    delete_error = await write_error("DELETE FROM findings WHERE run_id = %s", (run_id,))
    assert update_error is not None and "immutable" in str(update_error)
    assert delete_error is not None and "immutable" in str(delete_error)
    insert_finding_error = await write_error(
            """
            INSERT INTO findings (
                id, run_id, approval_hash, pair_id, left_fingerprint, right_fingerprint,
                changed_field, expected_left, expected_right, engine_outputs_json,
                review_label, data_origin, clause_quote
            ) VALUES (gen_random_uuid(), %s, %s, 'pair-2', %s, %s, 'income', NULL, NULL, '{}', 'MATCH', 'LIVE_ENGINE', '')
            """,
            (run_id, approval_hash, fp, fp),
        )
    assert insert_finding_error is not None and "immutable" in str(insert_finding_error)
    update_job_error = await write_error("UPDATE engine_jobs SET status = 'QUEUED' WHERE run_id = %s", (run_id,))
    assert update_job_error is not None and "immutable" in str(update_job_error)
    insert_job_error = await write_error(
            """
            INSERT INTO engine_jobs (id, run_id, approval_hash, engine_version, status)
            VALUES (gen_random_uuid(), %s, %s, '2.239.23', 'QUEUED')
            """,
            (run_id, approval_hash),
        )
    assert insert_job_error is not None and "immutable" in str(insert_job_error)


@pytest.mark.asyncio
async def test_n11_queue_full_429_does_not_spend_execute_rate_limit_token(db, monkeypatch):
    monkeypatch.setattr("flipcheck_api.workflow.MAX_QUEUED_JOBS", 0)
    app = build_test_app(db, enable_rate_limits=True, execute_rate_limit=1)
    async with client_for(app, raise_app_exceptions=False) as client:
        created = await create_run(client, "n11-token")
        assert created.status_code == 201, created.text
        run_id = created.json()["id"]
        compilation_id = created.json()["active_compilation_id"]
        preview = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": compilation_id, "context_defaults": {"state_code": "MS"}},
        )
        assert preview.status_code == 200, preview.text
        approval_hash = preview.json()["approval_hash"]
        approved = await client.post(
            f"/runs/{run_id}/approve",
            json={"compilation_id": compilation_id, "approval_hash": approval_hash, "context_defaults": {"state_code": "MS"}},
        )
        assert approved.status_code == 200, approved.text

        full = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": approval_hash})
        assert full.status_code == 429
        assert full.json()["code"] == "MAX_QUEUED_JOBS_EXCEEDED"

        monkeypatch.setattr("flipcheck_api.workflow.MAX_QUEUED_JOBS", 10)
        retry = await client.post(f"/runs/{run_id}/execute", json={"approval_hash": approval_hash})
    assert retry.status_code == 202, retry.text
