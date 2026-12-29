"""Tests for 30s lease reaper, startup reclamation, worker fencing, caching, and crash-resume."""

from __future__ import annotations

import uuid

import httpx
import pytest
from contracts.schemas import (
    DataOrigin,
    LIVE_ENGINE_VERSION,
    MAX_ATTEMPTS,
    PresetResponse,
    RunCreateRequest,
    compute_household_fingerprint,
)
from flipcheck_api.reaper import LeaseReaper
from flipcheck_api.worker import EngineWorker
from tests.api.conftest import (
    CLAUSES,
    FIELDS,
    FakeCore,
    FakeEngine,
    FakePresets,
    RULE,
    build_test_app,
    make_run_request_dict,
)


async def _create_approved_and_queued(client: httpx.AsyncClient, key: str, *, include_hist: bool = False) -> tuple[str, str, str]:
    r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": key})
    assert r.status_code == 201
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
    ex = await client.post(
        f"/runs/{run_id}/execute",
        json={"approval_hash": h, "include_seeded_historical": include_hist},
    )
    assert ex.status_code == 202
    return run_id, h, ex.json()["job_id"]


@pytest.mark.asyncio
async def test_reaper_reclaims_expired_leases_and_marks_max_attempts_failed(db):
    """N7 (attempt >= MAX_ATTEMPTS -> FAILED) and N9 (expired RESERVED -> UNKNOWN_TIMEOUT)."""
    app = build_test_app(db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        run_id, _h, job_id = await _create_approved_and_queued(client, "reap-1")

    # 1. Expired DRAFTING run at attempt=1 -> reclaimed to attempt=2; at attempt=3 -> FAILED
    draft_run_a = uuid.uuid4()
    draft_run_b = uuid.uuid4()
    async with db.transaction() as conn:
        for rid, att in ((draft_run_a, 1), (draft_run_b, MAX_ATTEMPTS)):
            await conn.execute(
                """
                INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                                  output_var_json, input_fields_json, jurisdiction, period,
                                  lease_owner, lease_expires_at, attempt)
                VALUES (%s, %s, %s, 'DRAFTING', 't', '[]', '{}', '[]', 'MS', '2026-10',
                        'dead-worker', NOW() - interval '10 seconds', %s)
                """,
                (rid, str(rid), "c" * 64, att),
            )
        # Expired RESERVED spend row (N9)
        await conn.execute(
            """
            INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at)
            VALUES (%s, 'anthropic', 'claude-sonnet-5-6', 0.05, 'RESERVED', NOW() - interval '5 seconds')
            """,
            (run_id,),
        )
        # Expired LEASED engine job at attempt=1
        await conn.execute(
            """
            UPDATE engine_jobs
            SET status = 'LEASED', lease_owner = 'dead-worker',
                lease_expires_at = NOW() - interval '10 seconds', attempt = 1
            WHERE id = %s
            """,
            (job_id,),
        )
        await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id = %s", (run_id,))

    reaper = LeaseReaper(db, instance_id="reaper-1")
    report1 = await reaper.reap_once()
    assert draft_run_a in report1.reclaimed_draft_runs
    assert draft_run_b in report1.failed_draft_runs
    assert uuid.UUID(job_id) in report1.reclaimed_engine_jobs
    assert report1.timed_out_spend_rows == 1

    async with db.connection() as conn:
        j1 = await (await conn.execute("SELECT status, attempt FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
        assert (j1["status"], j1["attempt"]) == ("QUEUED", 1)
        s1 = await (await conn.execute("SELECT status FROM spend_ledger WHERE run_id = %s AND model_id = 'claude-sonnet-5-6' ORDER BY id DESC LIMIT 1", (run_id,))).fetchone()
        assert s1["status"] == "UNKNOWN_TIMEOUT"

    # Now set job to LEASED at attempt = MAX_ATTEMPTS with expired lease -> reaper marks FAILED (N7)
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE engine_jobs
            SET status = 'LEASED', lease_owner = 'dead-worker',
                lease_expires_at = NOW() - interval '10 seconds', attempt = %s
            WHERE id = %s
            """,
            (MAX_ATTEMPTS, job_id),
        )
        await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id = %s", (run_id,))

    report2 = await reaper.reap_once()
    assert uuid.UUID(job_id) in report2.failed_engine_jobs
    async with db.connection() as conn:
        j2 = await (await conn.execute("SELECT status FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
        r2 = await (await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))).fetchone()
        assert j2["status"] == "FAILED"
        assert r2["status"] == "FAILED"


@pytest.mark.asyncio
async def test_startup_lease_reclaim_m3_and_worker_fencing_m2(db):
    """M3: startup reclaims non-expired LEASED jobs from prior dead process. M2: stale (owner, attempt) is fenced."""
    core = FakeCore(household_count=3)
    engine = FakeEngine()
    app = build_test_app(db, core=core, engine=engine)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        run_id, _h, job_id = await _create_approved_and_queued(client, "m3-1")

    # Simulate dead process holding a fresh 290s lease
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE engine_jobs
            SET status = 'LEASED', lease_owner = 'crashed-proc',
                lease_expires_at = NOW() + interval '290 seconds', attempt = 1
            WHERE id = %s
            """,
            (job_id,),
        )
        await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id = %s", (run_id,))

    reaper = LeaseReaper(db, instance_id="new-proc")
    worker = EngineWorker(db, core=core, engine=engine, presets=FakePresets(), reaper=reaper, instance_id="new-proc")
    try:
        await worker.warm_and_recover()
        assert engine.warmed is True
        # Reclaimed immediately on startup without waiting 300s!
        async with db.connection() as conn:
            j = await (await conn.execute("SELECT status, attempt FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
            assert (j["status"], j["attempt"]) == ("QUEUED", 1)

        # Verify ENGINE_LOCK_ID blocks a second worker simultaneously
        worker2 = EngineWorker(db, core=core, engine=engine, presets=FakePresets(), reaper=reaper, instance_id="rival")
        assert await worker2.acquire_advisory_lock() is False

        # Process job with new-proc
        assert await worker.process_one_job() is True
        async with db.connection() as conn:
            j_done = await (await conn.execute("SELECT status, attempt FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
            r_done = await (await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))).fetchone()
            assert (j_done["status"], j_done["attempt"]) == ("COMPLETE", 2)
            assert r_done["status"] == "COMPLETE"

        # Stale fencing write with old (owner, attempt) fails with LeaseLostError
        from flipcheck_api.errors import LeaseLostError

        stale_worker = EngineWorker(db, core=core, engine=engine, presets=FakePresets(), reaper=reaper, instance_id="crashed-proc")
        with pytest.raises(LeaseLostError):
            await stale_worker._assert_fenced_heartbeat(
                job_id=uuid.UUID(job_id), attempt=1, progress_done=1, progress_total=3
            )
    finally:
        await worker.release_advisory_lock()


@pytest.mark.asyncio
async def test_never_cache_rejected_households_and_crash_resume_skips_cached(db):
    """H5: rejected households never enter engine_results; crash-resume skips already-cached chunks."""
    core = FakeCore(household_count=4)
    # Reject hh-3 on first engine pass; verify hh-0..hh-2 cached and hh-3 NOT cached
    engine1 = FakeEngine(reject_ids={"hh-3"})
    app = build_test_app(db, core=core, engine=engine1)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        run_id, _h, job_id = await _create_approved_and_queued(client, "h5-1")

    reaper = LeaseReaper(db, instance_id="w1")
    worker1 = EngineWorker(db, core=core, engine=engine1, presets=FakePresets(), reaper=reaper, instance_id="w1")
    try:
        assert await worker1.process_one_job() is True
    finally:
        await worker1.release_advisory_lock()

    async with db.connection() as conn:
        res_rows = await (await conn.execute("SELECT household_fingerprint, output_json FROM engine_results")).fetchall()
        assert len(res_rows) == 3  # hh-0, hh-1, hh-2 only; hh-3 rejected and NEVER cached!

        # Verify ENGINE_CHUNK step recorded the rejection
        step_row = await (
            await conn.execute(
                "SELECT payload_json FROM run_steps WHERE run_id = %s AND step_type = 'ENGINE_CHUNK' LIMIT 1",
                (run_id,),
            )
        ).fetchone()
        assert step_row["payload_json"]["rejected_count"] == 1
        assert step_row["payload_json"]["rejected"][0]["household_id"] == "hh-3"

    # Second run with identical target & household_count=4:
    # engine2 should ONLY be asked to evaluate hh-3 (skipping cached hh-0..hh-2)!
    engine2 = FakeEngine(reject_ids=set())
    app2 = build_test_app(db, core=core, engine=engine2)
    transport2 = httpx.ASGITransport(app=app2)
    async with httpx.AsyncClient(transport=transport2, base_url="http://test") as client2:
        run2_id, _h2, _job2 = await _create_approved_and_queued(client2, "h5-2")

    worker2 = EngineWorker(db, core=core, engine=engine2, presets=FakePresets(), reaper=reaper, instance_id="w2")
    try:
        assert await worker2.process_one_job() is True
    finally:
        await worker2.release_advisory_lock()

    assert engine2.calls == [["hh-3"]]

    # Verify findings and export endpoints work end-to-end
    async with httpx.AsyncClient(transport=transport2, base_url="http://test") as client2:
        f_resp = await client2.get(f"/runs/{run2_id}/findings")
        assert f_resp.status_code == 200
        assert len(f_resp.json()) == 1
        e_resp = await client2.get(f"/runs/{run2_id}/export")
        assert e_resp.status_code == 200
        assert e_resp.json()["run_id"] == run2_id


@pytest.mark.asyncio
async def test_seeded_historical_cache_attached_only_for_matched_preset(db):
    """N5 + preset_disclosure join on findings & export."""
    preset_req = RunCreateRequest.model_validate(make_run_request_dict(case_id="R12"))
    presets = FakePresets(
        presets=[
            PresetResponse(
                case_id="R12",
                title="MS CCPP",
                disclosure="Known, already-fixed defect · 1 post-hoc correction written by an AI coding agent",
                request=preset_req,
            )
        ]
    )
    core = FakeCore(household_count=2)
    engine = FakeEngine()
    app = build_test_app(db, core=core, engine=engine, presets=presets)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        run_id, _h, _job = await _create_approved_and_queued(client, "hist-1", include_hist=True)

    # Seed 2.239.12 rows into households + engine_results
    hh0_fp = compute_household_fingerprint({"ms_ccpp_countable_income": 4330.0, "state_code": "MS"}, FIELDS)
    hh1_fp = compute_household_fingerprint({"ms_ccpp_countable_income": 4335.0, "state_code": "MS"}, FIELDS)
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO households (fingerprint, inputs_json) VALUES (%s, %s), (%s, %s) ON CONFLICT DO NOTHING",
            (hh0_fp, '{"ms_ccpp_countable_income": 4330.0, "state_code": "MS"}', hh1_fp, '{"ms_ccpp_countable_income": 4335.0, "state_code": "MS"}'),
        )
        await conn.execute(
            """
            INSERT INTO engine_results (engine_version, period, output_var_name, household_fingerprint, output_json, data_origin)
            VALUES
              ('2.239.12', '2026-10', 'ms_ccpp_income_eligible', %s, 'false'::jsonb, 'SEEDED_HISTORICAL_CACHE'),
              ('2.239.12', '2026-10', 'ms_ccpp_income_eligible', %s, 'false'::jsonb, 'SEEDED_HISTORICAL_CACHE')
            """,
            (hh0_fp, hh1_fp),
        )

    reaper = LeaseReaper(db, instance_id="w-hist")
    worker = EngineWorker(db, core=core, engine=engine, presets=presets, reaper=reaper, instance_id="w-hist")
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        findings = (await client.get(f"/runs/{run_id}/findings")).json()
        assert len(findings) == 1
        assert findings[0]["review_label"] == "KNOWN_HISTORICAL_FIX"
        assert findings[0]["preset_disclosure"] == "Known, already-fixed defect · 1 post-hoc correction written by an AI coding agent"
        assert "2.239.12" in findings[0]["engine_outputs"]

        export = (await client.get(f"/runs/{run_id}/export")).json()
        assert set(export["engine_versions"]) == {LIVE_ENGINE_VERSION, "2.239.12"}


@pytest.mark.asyncio
async def test_real_flipcheck_core_interface_integration(db):
    """Verify LazyCoreAdapter works end-to-end with WP15's real flipcheck_core module."""
    from flipcheck_api.ports import LazyCoreAdapter
    from flipcheck_engine.runner import HouseholdResult

    class _RealShapeEngine(FakeEngine):
        def evaluate_chunk(self, request, households):
            return [
                HouseholdResult(
                    household_id=hh.id,
                    value=(float(hh.inputs.get("ms_ccpp_countable_income", 0.0)) <= 4336.20),
                    error=None,
                )
                for hh in households
            ]

    core = LazyCoreAdapter()
    engine = _RealShapeEngine()
    from flipcheck_api.app import create_app
    from tests.api.conftest import FakeEngineVariables, make_fake_router

    app = create_app(
        db=db,
        core=core,
        engine=engine,
        presets=FakePresets(),
        engine_variables=FakeEngineVariables(),
        model_router=make_fake_router(db),
        start_background_tasks=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        run_id, _h, _job = await _create_approved_and_queued(client, "real-core-1")

    reaper = LeaseReaper(db, instance_id="w-real")
    worker = EngineWorker(db, core=core, engine=engine, presets=FakePresets(), reaper=reaper, instance_id="w-real")
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        findings = (await client.get(f"/runs/{run_id}/findings")).json()
        assert len(findings) >= 1
        export_data = (await client.get(f"/runs/{run_id}/export")).json()
        assert export_data["run_id"] == run_id


@pytest.mark.asyncio
async def test_h3_resume_drafting_run_fenced_and_reaper_non_blocking(db):
    """H3: resume_drafting_run enforces DRAFTING + (lease_owner, attempt) fence and reaper dispatches asynchronously."""
    import asyncio
    from flipcheck_api.errors import LeaseLostError
    from flipcheck_api.workflow import WorkflowService

    llm_calls = 0

    def counting_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "abstain": False,
                                "abstain_reason": "",
                                "clauses": CLAUSES,
                                "rule": json.dumps(RULE),
                                "unmapped_sentences": [],
                                "open_questions": [],
                                "notes": "",
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        )

    import json
    from tests.api.conftest import FakeEngineVariables, make_fake_router

    app = build_test_app(db, transport=httpx.MockTransport(counting_handler))
    wf: WorkflowService = app.state.workflow
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "h3-done"})
        assert r.status_code == 201
        done_run_id = uuid.UUID(r.json()["id"])
    assert llm_calls == 1

    # Calling resume_drafting_run on AWAITING_APPROVAL run must NOT hit LLM or overwrite status
    with pytest.raises(LeaseLostError):
        await wf.resume_drafting_run(done_run_id)
    assert llm_calls == 1
    assert (await wf.get_run(done_run_id)).status.value == "AWAITING_APPROVAL"

    # Reaper must dispatch reclaimed drafts without awaiting LLM I/O inside reap_once()
    expired_draft = uuid.uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period,
                              lease_owner, lease_expires_at, attempt)
            VALUES (%s, %s, %s, 'DRAFTING', 't', '[]', '{}', '[]', 'MS', '2026-10',
                    'dead-owner', NOW() - interval '10 seconds', 1)
            """,
            (expired_draft, str(expired_draft), "d" * 64),
        )

    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_resume(rid: UUID, _owner: str, _attempt: int) -> None:
        started.set()
        await gate.wait()

    reaper = LeaseReaper(db, instance_id="reaper-async", on_draft_reclaimed=slow_resume)
    try:
        report = await asyncio.wait_for(reaper.reap_once(), timeout=2.0)
        assert expired_draft in report.reclaimed_draft_runs
        await asyncio.wait_for(started.wait(), timeout=2.0)
    finally:
        gate.set()
        await reaper.stop()


@pytest.mark.asyncio
async def test_h9_warm_lock_and_chunk_timeout_poisons_worker(db):
    """H9: warm_and_recover does not hold _engine_thread_lock on event loop, and chunk timeout poisons worker."""
    import threading
    from tests.api.conftest import FakeEngineVariables

    hung_release = threading.Event()
    entered_eval = threading.Event()
    warm_on_main_thread: list[bool] = []

    class _SlowEngine(FakeEngine):
        def warm(self) -> None:
            warm_on_main_thread.append(threading.current_thread() is threading.main_thread())
            super().warm()

        def evaluate_chunk(self, request, households):
            entered_eval.set()
            hung_release.wait(timeout=5.0)
            return super().evaluate_chunk(request, households)

    core = FakeCore(household_count=2)
    engine = _SlowEngine()
    app = build_test_app(db, core=core, engine=engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        _r_id, _h, job_id = await _create_approved_and_queued(client, "h9-1")

    timed_out_flag: list[bool] = []
    reaper = LeaseReaper(db, instance_id="r-h9")
    worker = EngineWorker(
        db,
        core=core,
        engine=engine,
        presets=FakePresets(),
        reaper=reaper,
        instance_id="w-h9",
        chunk_timeout_seconds=0.1,
        on_engine_timeout=lambda: timed_out_flag.append(True),
    )
    try:
        await worker.warm_and_recover()
        assert warm_on_main_thread == [False]
        await worker.process_one_job()
        assert worker._engine_poisoned is True
        assert timed_out_flag == [True]
        # Poisoned worker must refuse to claim any further jobs
        assert await worker.process_one_job() is False
    finally:
        hung_release.set()
        await worker.release_advisory_lock()


@pytest.mark.asyncio
async def test_m4_concurrent_append_run_step_serialized(db):
    """M4: concurrent append_run_step transactions for the same run_id must serialize cleanly."""
    import asyncio
    from flipcheck_api.db import append_run_step

    run_id = uuid.uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period)
            VALUES (%s, %s, %s, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', 'MS', '2026-10')
            """,
            (run_id, str(run_id), "a" * 64),
        )

    entered = asyncio.Barrier(2)

    async def writer(tag: str) -> int:
        async with db.transaction() as conn:
            await entered.wait()
            row = await append_run_step(conn, run_id=run_id, step_type="ERROR", status="FAILED", error_text=tag)
            return int(row["step_index"])

    indices = await asyncio.gather(writer("a"), writer("b"))
    assert sorted(indices) == [0, 1]


@pytest.mark.asyncio
async def test_m12_fake_core_mirrors_real_and_worker_handles_numpy_enum(db):
    """M12: FakeCore mirrors real scorer.build_findings and EngineWorker handles numpy-like/enum outputs."""
    from contracts.schemas import HouseholdInputRow, ReviewLabel
    from flipcheck_core.scorer import build_findings as real_build_findings
    from tests.api.conftest import OUTPUT, SOURCE, make_run_request_dict
    from contracts.schemas import ApprovalTarget

    core = FakeCore(household_count=2)
    target = ApprovalTarget(
        compilation_id=uuid.uuid4(),
        clauses=CLAUSES,
        rule=RULE,
        open_questions=[],
        context_defaults={"state_code": "MS"},
        output_variable=OUTPUT,
        input_fields=FIELDS,
        rule_text=SOURCE["text"],
        sources=[SOURCE],
        period="2026-10",
        jurisdiction="MS",
    )
    hhs = core.generate_households(target)
    live_vals = {hh.id: True for hh in hhs}
    fake_findings = core.build_findings(target, hhs, live_vals)
    real_findings = real_build_findings(target, hhs, live_vals)
    assert [(f.review_label, f.expected_left, f.expected_right) for f in fake_findings] == [
        (f.review_label, f.expected_left, f.expected_right) for f in real_findings
    ]
    assert all(f.review_label is ReviewLabel.MATCH for f in fake_findings)

    # Numpy-like scalar returned from EnginePort must serialize safely into engine_results
    class _NpBool:
        def __init__(self, val: bool) -> None:
            self._v = val

        def item(self) -> bool:
            return self._v

    class _NpEngine(FakeEngine):
        def evaluate_chunk(self, request, households):
            return [
                type("Res", (), {"household_id": hh.id, "value": _NpBool(True), "error": None})()
                for hh in households
            ]

    np_engine = _NpEngine()
    app = build_test_app(db, core=core, engine=np_engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        run_id, _h, _job = await _create_approved_and_queued(client, "m12-np")
    worker = EngineWorker(
        db, core=core, engine=np_engine, presets=FakePresets(), reaper=LeaseReaper(db, instance_id="r-np"), instance_id="w-np"
    )
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with db.connection() as conn:
        rows = await (await conn.execute("SELECT output_json FROM engine_results")).fetchall()
        assert rows and all(r["output_json"] is True for r in rows)
