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
                disclosure="Known, already-fixed defect · 1 hand-written post-hoc approval",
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
        assert findings[0]["preset_disclosure"] == "Known, already-fixed defect · 1 hand-written post-hoc approval"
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
