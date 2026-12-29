"""Tests proving zero periodic DB calls when idle, event-driven wakeup, recovery, reaping, and .env.example alignment."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import httpx
import pytest
from flipcheck_api.model_router import ModelRouter
from flipcheck_api.reaper import LeaseReaper
from flipcheck_api.worker import EngineWorker
from tests.api.conftest import (
    FakeCore,
    FakeEngine,
    FakePresets,
    build_test_app,
    make_run_request_dict,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class DbCallCounter:
    """Wraps a Database instance's entry points to count every DB access."""

    def __init__(self, db) -> None:
        self.db = db
        self.connections = 0
        self.transactions = 0
        self.dedicated = 0
        self.pings = 0
        self._orig_connection = db.connection
        self._orig_transaction = db.transaction
        self._orig_dedicated = db.open_dedicated_connection
        self._orig_ping = db.ping

    @property
    def total(self) -> int:
        return self.connections + self.transactions + self.dedicated + self.pings

    def reset(self) -> None:
        self.connections = 0
        self.transactions = 0
        self.dedicated = 0
        self.pings = 0

    def install(self) -> None:
        counter = self

        @asynccontextmanager
        async def counted_connection() -> AsyncIterator:
            counter.connections += 1
            async with counter._orig_connection() as conn:
                yield conn

        @asynccontextmanager
        async def counted_transaction(*args, **kwargs) -> AsyncIterator:
            counter.transactions += 1
            async with counter._orig_transaction(*args, **kwargs) as conn:
                yield conn

        async def counted_dedicated():
            counter.dedicated += 1
            return await counter._orig_dedicated()

        async def counted_ping() -> bool:
            counter.pings += 1
            return await counter._orig_ping()

        self.db.connection = counted_connection
        self.db.transaction = counted_transaction
        self.db.open_dedicated_connection = counted_dedicated
        self.db.ping = counted_ping

    def uninstall(self) -> None:
        self.db.connection = self._orig_connection
        self.db.transaction = self._orig_transaction
        self.db.open_dedicated_connection = self._orig_dedicated
        self.db.ping = self._orig_ping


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


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def test_env_example_matches_model_router_defaults(monkeypatch):
    env_values = _parse_env_file(REPO_ROOT / ".env.example")
    assert env_values["LLM_PRIMARY_PROVIDER"] == "anthropic"
    assert env_values["LLM_PRIMARY_MODEL"] == "claude-sonnet-5-6"
    assert env_values["LLM_FALLBACK_PROVIDER"] == "anthropic"
    assert env_values["LLM_FALLBACK_MODEL"] == "claude-haiku-5-5"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gk-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for key in ("LLM_PRIMARY_PROVIDER", "LLM_PRIMARY_MODEL", "LLM_FALLBACK_PROVIDER", "LLM_FALLBACK_MODEL"):
        monkeypatch.delenv(key, raising=False)

    default_router = ModelRouter.from_env(spend_guard=None)  # type: ignore[arg-type]
    default_pairs = [(c.provider, c.model_id) for c in default_router.candidates]
    assert default_pairs == [
        ("anthropic", "claude-sonnet-5-6"),
        ("anthropic", "claude-haiku-5-5"),
    ]

    for key in ("LLM_PRIMARY_PROVIDER", "LLM_PRIMARY_MODEL", "LLM_FALLBACK_PROVIDER", "LLM_FALLBACK_MODEL"):
        monkeypatch.setenv(key, env_values[key])
    example_router = ModelRouter.from_env(spend_guard=None)  # type: ignore[arg-type]
    assert [(c.provider, c.model_id) for c in example_router.candidates] == default_pairs


@pytest.mark.asyncio
async def test_health_does_not_ping_db_and_checks_pool_and_worker(db):
    app = build_test_app(db)
    counter = DbCallCounter(db)
    counter.install()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            ok = await client.get("/health")
            assert ok.status_code == 200
            assert ok.json() == {"status": "ok"}
            assert counter.total == 0

            # Worker not running when expected -> 503 without touching DB
            app.state.expect_worker_running = True
            stopped = await client.get("/health")
            assert stopped.status_code == 503
            assert counter.total == 0

            # Closed DB pool -> 503 without touching DB
            app.state.expect_worker_running = False
            db._closed = True
            closed = await client.get("/health")
            assert closed.status_code == 503
            assert counter.total == 0
    finally:
        db._closed = False
        counter.uninstall()


async def _wait_until_quiet(counter: DbCallCounter, *, quiet_seconds: float = 0.25, timeout: float = 10.0) -> None:
    """Wait for finite startup or wrap-up work. Several 0.05 s poll intervals must pass with no DB call."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        before = counter.total
        await asyncio.sleep(quiet_seconds)
        if counter.total == before:
            counter.reset()
            return
    pytest.fail(f"DB calls never stopped while idle: {counter.total}")


@pytest.mark.asyncio
async def test_idle_worker_reaper_and_health_make_zero_db_calls(db):
    """Over a simulated idle period (~8x poll/reaper intervals), zero DB calls occur and advisory lock is released."""
    core = FakeCore(household_count=2)
    engine = FakeEngine()
    app = build_test_app(db, core=core, engine=engine)
    reaper = LeaseReaper(db, instance_id="idle-inst", interval_seconds=0.05)
    worker = EngineWorker(
        db,
        core=core,
        engine=engine,
        presets=FakePresets(),
        reaper=reaper,
        instance_id="idle-inst",
        poll_interval_seconds=0.05,
    )
    app.state.reaper = reaper
    app.state.worker = worker

    counter = DbCallCounter(db)
    counter.install()
    try:
        reaper.start()
        worker.start()
        app.state.expect_worker_running = True

        # Allow initial startup sweep + empty queue check to finish.
        await _wait_until_quiet(counter)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for _ in range(4):
                r = await client.get("/health")
                assert r.status_code == 200
                await asyncio.sleep(0.1)

        assert counter.total == 0, (
            f"Expected zero DB calls while idle, got connections={counter.connections} "
            f"transactions={counter.transactions} dedicated={counter.dedicated} pings={counter.pings}"
        )
        assert worker._has_advisory_lock is False
        assert worker._lock_conn is None
    finally:
        app.state.expect_worker_running = False
        await worker.stop()
        await reaper.stop()
        counter.uninstall()


@pytest.mark.asyncio
async def test_idle_worker_wakes_on_enqueue_completes_job_and_returns_idle(db):
    core = FakeCore(household_count=2)
    engine = FakeEngine()
    app = build_test_app(db, core=core, engine=engine)
    reaper = app.state.reaper
    worker = app.state.worker
    reaper.interval_seconds = 0.05
    worker.poll_interval_seconds = 0.05

    counter = DbCallCounter(db)
    counter.install()
    try:
        reaper.start()
        worker.start()
        app.state.expect_worker_running = True

        # Let worker and reaper enter idle sleep.
        await _wait_until_quiet(counter)
        await asyncio.sleep(0.2)
        assert counter.total == 0

        # Enqueue through real HTTP workflow (on_job_queued notifies worker & reaper).
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            run_id, _h, job_id = await _create_approved_and_queued(client, "idle-wake-1")

            deadline = asyncio.get_running_loop().time() + 3.0
            final_status = None
            while asyncio.get_running_loop().time() < deadline:
                j = (await client.get(f"/runs/{run_id}/job")).json()
                final_status = j["status"]
                if final_status == "COMPLETE":
                    break
                await asyncio.sleep(0.02)
            assert final_status == "COMPLETE"

        # Wait past one reaper sweep so it observes empty active set, then verify quiet again.
        await _wait_until_quiet(counter)
        await asyncio.sleep(0.3)
        assert counter.total == 0, f"Expected zero DB calls after job completed, got {counter.total}"
        assert worker._has_advisory_lock is False
    finally:
        app.state.expect_worker_running = False
        await worker.stop()
        await reaper.stop()
        counter.uninstall()


@pytest.mark.asyncio
async def test_startup_recovery_and_reaper_active_loop_still_work(db):
    """Startup reclaims a prior process's live LEASED job, finishes it, and reaper reclaims stale leases when notified."""
    core = FakeCore(household_count=2)
    engine = FakeEngine()
    app = build_test_app(db, core=core, engine=engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        run_id, _h, job_id = await _create_approved_and_queued(client, "recover-idle-1")

    # Simulate crashed process holding a non-expired lease before startup.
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

    reaper = LeaseReaper(db, instance_id="recovered-inst", interval_seconds=0.05)
    worker = EngineWorker(
        db,
        core=core,
        engine=engine,
        presets=FakePresets(),
        reaper=reaper,
        instance_id="recovered-inst",
        poll_interval_seconds=0.05,
    )
    reaper.on_job_reclaimed = worker.notify

    counter = DbCallCounter(db)
    try:
        reaper.start()
        worker.start()

        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            async with db.connection() as conn:
                j = await (await conn.execute("SELECT status, attempt FROM engine_jobs WHERE id = %s", (job_id,))).fetchone()
            if j["status"] == "COMPLETE":
                assert j["attempt"] == 2
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("Startup recovery did not complete job")

        # Now insert an expired RESERVED spend row while reaper is sleeping idle, and notify reaper.
        await asyncio.sleep(0.2)
        counter.install()
        counter.reset()
        await asyncio.sleep(0.2)
        assert counter.total == 0
        counter.uninstall()

        spend_id = None
        async with db.transaction() as conn:
            cur = await conn.execute(
                """
                INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at)
                VALUES (%s, 'anthropic', 'claude-sonnet-5-6', 0.05, 'RESERVED', NOW() - interval '5 seconds')
                RETURNING id
                """,
                (run_id,),
            )
            spend_id = (await cur.fetchone())["id"]

        reaper.notify()
        deadline = asyncio.get_running_loop().time() + 2.0
        while asyncio.get_running_loop().time() < deadline:
            async with db.connection() as conn:
                s = await (await conn.execute("SELECT status FROM spend_ledger WHERE id = %s", (spend_id,))).fetchone()
            if s["status"] == "UNKNOWN_TIMEOUT":
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("Reaper did not wake on notify() to expire RESERVED spend row")

        # Once active work drops to zero again, reaper returns to idle sleep.
        await asyncio.sleep(0.15)
        counter.install()
        counter.reset()
        await asyncio.sleep(0.25)
        assert counter.total == 0
    finally:
        counter.uninstall()
        await worker.stop()
        await reaper.stop()


@pytest.mark.asyncio
async def test_reaper_does_not_sleep_indefinitely_when_notified_during_sweep(db):
    """If notify() fires while reap_once() is in flight, reaper stays active instead of sleeping forever."""
    reaper = LeaseReaper(db, instance_id="race-inst", interval_seconds=0.05)
    sweep_count = 0
    orig_reap_once = reaper.reap_once

    async def wrapping_reap_once():
        nonlocal sweep_count
        sweep_count += 1
        report = await orig_reap_once()
        if sweep_count == 1:
            # Simulate a new run starting right as the sweep completes.
            reaper.notify()
        return report

    reaper.reap_once = wrapping_reap_once  # type: ignore[method-assign]
    try:
        reaper.start()
        await asyncio.sleep(0.2)
        assert sweep_count >= 2
    finally:
        await reaper.stop()
