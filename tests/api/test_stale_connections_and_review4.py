"""Reproduction and regression tests for stale DB connections and Review Round 4 fixes."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import AsyncIterator

import httpx
import psycopg
import pytest

from flipcheck_api.db import Database, append_run_step
from flipcheck_api.reaper import LeaseReaper
from flipcheck_api.spend_guard import SpendGuard
from flipcheck_api.worker import EngineWorker
from tests.api.conftest import (
    FakeCore,
    FakeEngine,
    FakePresets,
    build_test_app,
    make_run_request_dict,
    require_local_db_url,
)


@asynccontextmanager
async def _isolated_pool(*, min_size: int = 1, max_size: int = 3) -> AsyncIterator[tuple[Database, str, str]]:
    url = require_local_db_url()
    schema = f"rv4_{uuid.uuid4().hex}"
    admin = await psycopg.AsyncConnection.connect(url, autocommit=True)
    db: Database | None = None
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        db = Database(url, min_size=min_size, max_size=max_size, schema=schema)
        await db.open()
        await db.apply_migrations()
        yield db, url, schema
    finally:
        if db is not None:
            await db.close()
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.close()


async def _collect_pool_pids(db: Database, count: int) -> list[int]:
    """Checkout `count` connections concurrently so the pool holds `count` live connections, returning their backend PIDs."""
    barrier = asyncio.Barrier(count)

    async def _get_pid() -> int:
        async with db.connection() as conn:
            cur = await conn.execute("SELECT pg_backend_pid() AS pid")
            row = await cur.fetchone()
            assert row is not None
            await barrier.wait()
            return int(row["pid"])

    return list(await asyncio.gather(*(_get_pid() for _ in range(count))))


async def _terminate_pids(url: str, pids: list[int]) -> None:
    admin = await psycopg.AsyncConnection.connect(url, autocommit=True)
    try:
        for pid in pids:
            await admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
    finally:
        await admin.close()
    await asyncio.sleep(0.1)


async def _create_approved_and_queued(client: httpx.AsyncClient, key: str) -> tuple[str, str, str]:
    r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": key})
    assert r.status_code == 201, r.text
    run_id = r.json()["id"]
    comp_id = r.json()["active_compilation_id"]
    prev = await client.post(
        f"/runs/{run_id}/approval-preview",
        json={"compilation_id": comp_id, "context_defaults": {"state_code": "MS"}},
    )
    h = prev.json()["approval_hash"]
    appr = await client.post(
        f"/runs/{run_id}/approve",
        json={"compilation_id": comp_id, "approval_hash": h, "context_defaults": {"state_code": "MS"}},
    )
    assert appr.status_code == 200, appr.text
    ex = await client.post(
        f"/runs/{run_id}/execute",
        json={"approval_hash": h, "include_seeded_historical": False},
    )
    assert ex.status_code == 202, ex.text
    return run_id, h, ex.json()["job_id"]


@pytest.mark.asyncio
async def test_stale_pooled_connections_recover_across_real_endpoints_and_sse():
    """Kill all pooled backends with pg_terminate_backend, verify conn.closed was False, and hit real endpoints + SSE."""
    async with _isolated_pool(min_size=3, max_size=3) as (db, url, _schema):
        app = build_test_app(db, core=FakeCore(household_count=2), engine=FakeEngine())
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "rv4-stale-1"})
            assert r_create.status_code == 201, r_create.text
            run_id = r_create.json()["id"]

            # Populate all 3 pooled connections and confirm conn.closed is False even after server termination.
            pids = await _collect_pool_pids(db, 3)
            assert len(set(pids)) == 3
            await _terminate_pids(url, pids)

            pooled_conns = list(db._pool._queue)  # type: ignore[attr-defined]
            assert len(pooled_conns) == 3
            assert all(not c.closed for c in pooled_conns)

            # Sequential calls across real read, write, and SSE endpoints must all succeed without 500s.
            for idx in range(3):
                r_get = await client.get(f"/runs/{run_id}")
                assert r_get.status_code == 200, f"GET /runs/{run_id} iter={idx} failed: {r_get.status_code} {r_get.text}"

            # Kill again and hit POST /runs (transactional write path).
            pids2 = await _collect_pool_pids(db, 3)
            await _terminate_pids(url, pids2)

            r_post = await client.post(
                "/runs",
                json=make_run_request_dict(case_id="R12-after-drop"),
                headers={"Idempotency-Key": "rv4-stale-2"},
            )
            assert r_post.status_code == 201, f"POST /runs after idle drop failed: {r_post.status_code} {r_post.text}"
            run2_id = r_post.json()["id"]

            # Kill again right before SSE stream open, and verify SSE still succeeds.
            pids3 = await _collect_pool_pids(db, 3)
            await _terminate_pids(url, pids3)

            r_sse = await client.get(f"/runs/{run2_id}/events")
            assert r_sse.status_code == 200, f"SSE /events after idle drop failed: {r_sse.status_code} {r_sse.text}"
            assert "data: " in r_sse.text


@pytest.mark.asyncio
async def test_stale_connection_waiting_at_max_size_recovers():
    """When pool is at max_size=1 and a waiter gets a server-terminated connection from _pool.get(), it recovers."""
    async with _isolated_pool(min_size=1, max_size=1) as (db, url, _schema):
        holding = asyncio.Event()
        release = asyncio.Event()
        pid_holder: list[int] = []

        async def first_caller() -> None:
            async with db.connection() as conn:
                cur = await conn.execute("SELECT pg_backend_pid() AS pid")
                pid_holder.append(int((await cur.fetchone())["pid"]))  # type: ignore[index]
                holding.set()
                await release.wait()
                # Terminate the backend just before releasing conn back to _pool for the waiter.
                await _terminate_pids(url, pid_holder)

        async def second_caller() -> int:
            await holding.wait()
            async with db.connection() as conn:
                cur = await conn.execute("SELECT pg_backend_pid() AS pid")
                return int((await cur.fetchone())["pid"])  # type: ignore[index]

        t1 = asyncio.create_task(first_caller())
        t2 = asyncio.create_task(second_caller())
        await holding.wait()
        await asyncio.sleep(0.05)
        release.set()
        await t1
        new_pid = await t2
        assert new_pid != pid_holder[0]
        assert db._total == 1


@pytest.mark.asyncio
async def test_worker_dedicated_advisory_lock_connection_recovers_from_server_drop():
    """Worker's dedicated _lock_conn must detect server termination instead of falsely returning _has_advisory_lock=True."""
    async with _isolated_pool(min_size=1, max_size=3) as (db, url, _schema):
        reaper = LeaseReaper(db, instance_id="rv4-r")
        worker = EngineWorker(
            db,
            core=FakeCore(household_count=1),
            engine=FakeEngine(),
            presets=FakePresets(),
            reaper=reaper,
            instance_id="rv4-w1",
        )
        worker2 = EngineWorker(
            db,
            core=FakeCore(household_count=1),
            engine=FakeEngine(),
            presets=FakePresets(),
            reaper=reaper,
            instance_id="rv4-w2",
        )
        try:
            assert await worker.acquire_advisory_lock() is True
            assert worker._lock_conn is not None
            cur = await worker._lock_conn.execute("SELECT pg_backend_pid() AS pid")
            pid1 = int((await cur.fetchone())["pid"])  # type: ignore[index]

            # worker2 tries and gets lock_busy; keep its _lock_conn around then kill it too.
            assert await worker2.acquire_advisory_lock() is False
            assert worker2._lock_conn is not None
            cur2 = await worker2._lock_conn.execute("SELECT pg_backend_pid() AS pid")
            pid2 = int((await cur2.fetchone())["pid"])  # type: ignore[index]

            # Terminate both dedicated connections on Postgres.
            await _terminate_pids(url, [pid1, pid2])
            assert worker._lock_conn.closed is False

            # worker2 must recover from its dead _lock_conn and acquire the lock without raising OperationalError.
            assert await worker2.acquire_advisory_lock() is True

            # worker1 must detect its dead _lock_conn and NOT return True while worker2 holds ENGINE_LOCK_ID!
            assert await worker.acquire_advisory_lock() is False

            await worker2.release_advisory_lock()
            assert await worker.acquire_advisory_lock() is True
        finally:
            await worker.release_advisory_lock()
            await worker2.release_advisory_lock()


@pytest.mark.asyncio
async def test_transaction_never_silently_retries_or_applies_write_twice():
    """If a connection drops mid-transaction after a write, Database.transaction() raises and never replays the body."""
    async with _isolated_pool(min_size=1, max_size=2) as (db, url, _schema):
        run_id = uuid.uuid4()
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                                  output_var_json, input_fields_json, jurisdiction, period)
                VALUES (%s, %s, %s, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', 'MS', '2026-10')
                """,
                (run_id, str(run_id), "e" * 64),
            )

        attempts = 0
        with pytest.raises((psycopg.OperationalError, psycopg.InterfaceError)):
            async with db.transaction() as conn:
                attempts += 1
                cur = await conn.execute("SELECT pg_backend_pid() AS pid")
                pid = int((await cur.fetchone())["pid"])  # type: ignore[index]
                await append_run_step(conn, run_id=run_id, step_type="ERROR", status="FAILED", error_text="once")
                await _terminate_pids(url, [pid])

        assert attempts == 1
        async with db.connection() as conn:
            cnt = await (await conn.execute("SELECT COUNT(*) AS c FROM run_steps WHERE run_id = %s", (run_id,))).fetchone()
            assert cnt is not None and cnt["c"] == 0


@pytest.mark.asyncio
async def test_rolling_deploy_lock_contention_still_runs_startup_reclamation():
    """If another replica holds ENGINE_LOCK_ID during warm_and_recover(), worker still runs startup reclaim once acquired."""
    async with _isolated_pool(min_size=1, max_size=4) as (db, _url, _schema):
        core = FakeCore(household_count=2)
        engine = FakeEngine()
        app = build_test_app(db, core=core, engine=engine)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            run_id, _h, job_id = await _create_approved_and_queued(client, "rv4-rolling-1")

        # Simulate crashed prior worker holding a fresh 290s lease.
        async with db.transaction() as conn:
            await conn.execute(
                """
                UPDATE engine_jobs
                SET status = 'LEASED', lease_owner = 'crashed-old-replica',
                    lease_expires_at = NOW() + interval '290 seconds', attempt = 1
                WHERE id = %s
                """,
                (job_id,),
            )
            await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id = %s", (run_id,))

        # Simulate an exiting rolling-deploy peer holding ENGINE_LOCK_ID during startup.
        peer_reaper = LeaseReaper(db, instance_id="exiting-peer")
        peer = EngineWorker(db, core=core, engine=engine, presets=FakePresets(), reaper=peer_reaper, instance_id="exiting-peer")
        assert await peer.acquire_advisory_lock() is True

        reaper = LeaseReaper(db, instance_id="new-replica", interval_seconds=60.0)
        worker = EngineWorker(
            db,
            core=core,
            engine=engine,
            presets=FakePresets(),
            reaper=reaper,
            instance_id="new-replica",
            poll_interval_seconds=0.05,
        )
        reaper.on_job_reclaimed = worker.notify

        try:
            worker.start()
            # Give warm_and_recover time to run while peer holds ENGINE_LOCK_ID.
            await asyncio.sleep(0.15)
            # Now exiting peer releases the advisory lock; new-replica must reclaim & finish immediately (< 2s, not 300s).
            await peer.release_advisory_lock()

            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                async with db.connection() as conn:
                    j = await (await conn.execute("SELECT status, attempt FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
                if j is not None and j["status"] == "COMPLETE":
                    assert j["attempt"] == 2
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Rolling deploy worker never ran startup lease reclamation after lock contention cleared")
        finally:
            await peer.release_advisory_lock()
            await worker.stop()
            await reaper.stop()


@pytest.mark.asyncio
async def test_startup_db_error_during_warm_and_recover_retries_startup_reclamation():
    """If warm_and_recover fails transiently on DB access, worker still reclaims prior leases once DB recovers."""
    async with _isolated_pool(min_size=1, max_size=4) as (db, _url, _schema):
        core = FakeCore(household_count=2)
        engine = FakeEngine()
        app = build_test_app(db, core=core, engine=engine)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            run_id, _h, job_id = await _create_approved_and_queued(client, "rv4-startup-err")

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

        reaper = LeaseReaper(db, instance_id="new-proc", interval_seconds=60.0)
        worker = EngineWorker(
            db,
            core=core,
            engine=engine,
            presets=FakePresets(),
            reaper=reaper,
            instance_id="new-proc",
            poll_interval_seconds=0.05,
        )
        reaper.on_job_reclaimed = worker.notify

        orig_acquire = worker.acquire_advisory_lock
        calls = 0

        async def flaky_acquire() -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise psycopg.OperationalError("simulated transient startup DB outage")
            return await orig_acquire()

        worker.acquire_advisory_lock = flaky_acquire  # type: ignore[method-assign]
        try:
            worker.start()
            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                async with db.connection() as conn:
                    j = await (await conn.execute("SELECT status FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
                if j is not None and j["status"] == "COMPLETE":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Worker did not run startup lease reclamation after initial warm_and_recover DB error")
        finally:
            await worker.stop()
            await reaper.stop()


@pytest.mark.asyncio
async def test_cancelled_execute_and_create_after_commit_still_wake_worker_and_reaper():
    """CancelledError during transaction exit after commit must still notify worker/reaper and roll back pre-commit."""
    async with _isolated_pool(min_size=1, max_size=4) as (db, _url, _schema):
        core = FakeCore(household_count=2)
        engine = FakeEngine()
        app = build_test_app(db, core=core, engine=engine)
        wf = app.state.workflow

        worker_notified = 0
        reaper_notified = 0

        def count_job_queued() -> None:
            nonlocal worker_notified, reaper_notified
            worker_notified += 1
            reaper_notified += 1

        def count_draft_started() -> None:
            nonlocal reaper_notified
            reaper_notified += 1

        wf.on_job_queued = count_job_queued
        wf.on_draft_started = count_draft_started

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "rv4-cancel-1"})
            assert r.status_code == 201
            run_id = uuid.UUID(r.json()["id"])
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

        # Inject CancelledError right after commit (simulating disconnect during post-commit cleanup) on execute_run.
        orig_tx = db.transaction

        @asynccontextmanager
        async def cancel_after_commit_tx(*, isolation: str = "READ COMMITTED"):
            async with orig_tx(isolation=isolation) as conn:
                yield conn
            raise asyncio.CancelledError()

        db.transaction = cancel_after_commit_tx  # type: ignore[method-assign]
        try:
            from contracts.schemas import ExecuteRequest

            worker_notified = 0
            reaper_notified = 0
            with pytest.raises(asyncio.CancelledError):
                await wf.execute_run(run_id, ExecuteRequest(approval_hash=h, include_seeded_historical=False))
            assert worker_notified >= 1
            assert reaper_notified >= 1

            # Also verify SpendGuard.reserve_spend notifies reaper on post-commit cancellation.
            reserved_notified = 0
            guard = SpendGuard(db, on_reserved=lambda: None)

            def _inc_reserved() -> None:
                nonlocal reserved_notified
                reserved_notified += 1

            guard.on_reserved = _inc_reserved
            with pytest.raises(asyncio.CancelledError):
                await guard.reserve_spend(
                    run_id=run_id,
                    provider="anthropic",
                    model_id="claude-sonnet-5-6",
                    estimated_usd=Decimal("0.01"),
                )
            assert reserved_notified == 1
        finally:
            db.transaction = orig_tx  # type: ignore[method-assign]

        # Also verify pre-commit CancelledError rolls back cleanly instead of leaving an open transaction.
        async with db.connection() as conn:
            before_cnt = (
                await (await conn.execute("SELECT COUNT(*) AS c FROM run_steps WHERE run_id = %s", (run_id,))).fetchone()
            )["c"]  # type: ignore[index]
        with pytest.raises(asyncio.CancelledError):
            async with db.transaction() as conn:
                await append_run_step(conn, run_id=run_id, step_type="ERROR", status="FAILED", error_text="rollback-me")
                raise asyncio.CancelledError()
        async with db.connection() as conn:
            after_cnt = (
                await (await conn.execute("SELECT COUNT(*) AS c FROM run_steps WHERE run_id = %s", (run_id,))).fetchone()
            )["c"]  # type: ignore[index]
        assert after_cnt == before_cnt


@pytest.mark.asyncio
async def test_reaper_wakes_worker_when_queued_job_present_during_sweep():
    """If a QUEUED job exists during reaper sweep (e.g. missed wakeup), reaper wakes worker and stays active."""
    async with _isolated_pool(min_size=1, max_size=3) as (db, _url, _schema):
        app = build_test_app(db, core=FakeCore(household_count=1), engine=FakeEngine())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await _create_approved_and_queued(client, "rv4-reaper-q")

        woke = 0

        def _wake() -> None:
            nonlocal woke
            woke += 1

        reaper = LeaseReaper(db, instance_id="rv4-r-q", on_job_reclaimed=_wake)
        await reaper.reap_once()
        assert woke == 1
        assert reaper._last_had_active_work is True


@pytest.mark.asyncio
async def test_sse_mid_stream_poll_recovers_after_pooled_backend_drop():
    """If a pooled connection is terminated while an SSE stream is sleeping between polls, the stream recovers."""
    async with _isolated_pool(min_size=2, max_size=2) as (db, url, _schema):
        app = build_test_app(db, core=FakeCore(household_count=1), engine=FakeEngine())
        app.state.sse_poll_interval = 0.05
        app.state.sse_max_polls = 3

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            r = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "rv4-sse-mid"})
            assert r.status_code == 201
            run_id = r.json()["id"]
            # Move run back to AWAITING_APPROVAL -> stay non-terminal while SSE polls.
            pids = await _collect_pool_pids(db, 2)

            async def _kill_during_stream() -> None:
                await asyncio.sleep(0.03)
                await _terminate_pids(url, pids)

            killer = asyncio.create_task(_kill_during_stream())
            try:
                r_sse = await client.get(f"/runs/{run_id}/events")
            finally:
                await killer
            assert r_sse.status_code == 200, r_sse.text
            assert "data: " in r_sse.text


@pytest.mark.asyncio
async def test_cancelled_create_run_after_commit_still_wakes_reaper():
    """CancelledError during create_run's post-commit cleanup still calls on_draft_started."""
    async with _isolated_pool(min_size=1, max_size=3) as (db, _url, _schema):
        app = build_test_app(db, core=FakeCore(household_count=1), engine=FakeEngine())
        wf = app.state.workflow
        draft_notified = 0

        def _count_draft() -> None:
            nonlocal draft_notified
            draft_notified += 1

        wf.on_draft_started = _count_draft
        orig_tx = db.transaction

        @asynccontextmanager
        async def cancel_first_tx(*, isolation: str = "READ COMMITTED"):
            async with orig_tx(isolation=isolation) as conn:
                yield conn
            raise asyncio.CancelledError()

        db.transaction = cancel_first_tx  # type: ignore[method-assign]
        try:
            from contracts.schemas import RunCreateRequest

            with pytest.raises(asyncio.CancelledError):
                await wf.create_run(
                    RunCreateRequest.model_validate(make_run_request_dict()),
                    idempotency_key="rv4-cancel-create",
                )
            assert draft_notified == 1
        finally:
            db.transaction = orig_tx  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_reaper_concurrent_sweeps_are_serialized():
    """Concurrent reap_once() and reclaim_startup_leases() serialize cleanly via _sweep_lock."""
    async with _isolated_pool(min_size=1, max_size=3) as (db, _url, _schema):
        reaper = LeaseReaper(db, instance_id="rv4-serial")
        in_flight = 0
        max_in_flight = 0
        orig_locked = reaper._reap_once_locked

        async def tracked_locked():
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.05)
            try:
                return await orig_locked()
            finally:
                in_flight -= 1

        reaper._reap_once_locked = tracked_locked  # type: ignore[method-assign]
        await asyncio.gather(reaper.reap_once(), reaper.reclaim_startup_leases())
        assert max_in_flight == 1
