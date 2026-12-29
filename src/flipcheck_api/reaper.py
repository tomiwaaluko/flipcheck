"""Event-driven lease reaper (active every 30s while work exists; idle sleep otherwise) and startup reclamation."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from uuid import UUID

from contracts.schemas import LEASE_TTL_SECONDS, MAX_ATTEMPTS, StepStatus, StepType
from flipcheck_api.db import Database, append_run_step
from flipcheck_api.errors import LeaseLostError

logger = logging.getLogger("flipcheck.reaper")

REAPER_INTERVAL_SECONDS = 30.0
DEFAULT_MAX_RECLAIM_TASKS = 4


@dataclass(frozen=True)
class ReapReport:
    reclaimed_draft_runs: list[UUID]
    failed_draft_runs: list[UUID]
    reclaimed_engine_jobs: list[UUID]
    failed_engine_jobs: list[UUID]
    timed_out_spend_rows: int


class LeaseReaper:
    """Reclaims expired DRAFTING run leases, LEASED engine jobs, and RESERVED spend rows."""

    def __init__(
        self,
        db: Database,
        *,
        instance_id: str,
        interval_seconds: float = REAPER_INTERVAL_SECONDS,
        on_draft_reclaimed: Callable[..., Awaitable[Any]] | None = None,
        on_job_reclaimed: Callable[[], None] | None = None,
        max_concurrent_draft_resumes: int = DEFAULT_MAX_RECLAIM_TASKS,
    ) -> None:
        self.db = db
        self.instance_id = instance_id
        self.interval_seconds = interval_seconds
        self.on_draft_reclaimed = on_draft_reclaimed
        self.on_job_reclaimed = on_job_reclaimed
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._active_work = False
        self._last_had_active_work = False
        self._sweep_lock = asyncio.Lock()
        self._resume_semaphore = asyncio.Semaphore(max(1, max_concurrent_draft_resumes))
        self._resume_tasks: set[asyncio.Task[Any]] = set()

    def notify(self) -> None:
        """Wake the reaper because new DRAFTING, LEASED, or RESERVED work may exist."""
        self._active_work = True
        self._wakeup.set()

    def _dispatch_draft_resume(self, run_id: UUID, lease_owner: str, attempt: int) -> None:
        if self.on_draft_reclaimed is None:
            return
        callback = self.on_draft_reclaimed
        sig = inspect.signature(callback)
        accepts_lease_keywords = "lease_owner" in sig.parameters and "attempt" in sig.parameters
        accepts_lease_positionally = (
            sum(
                1
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            >= 3
        )

        async def _runner() -> None:
            async with self._resume_semaphore:
                try:
                    if accepts_lease_keywords:
                        await callback(run_id, lease_owner=lease_owner, attempt=attempt)
                    elif accepts_lease_positionally:
                        await callback(run_id, lease_owner, attempt)
                    else:
                        await callback(run_id)
                except LeaseLostError as exc:
                    logger.warning("Reclaimed draft %s lost lease before resume: %s", run_id, exc)
                except Exception:
                    logger.exception("Failed resuming reclaimed draft run %s", run_id)

        task = asyncio.create_task(_runner(), name=f"flipcheck-resume-draft-{run_id}")
        self._resume_tasks.add(task)
        task.add_done_callback(self._resume_tasks.discard)

    async def reap_once(self) -> ReapReport:
        """Run one full reclamation sweep over expired leases and reservations."""
        async with self._sweep_lock:
            return await self._reap_once_locked()

    async def _reap_once_locked(self) -> ReapReport:
        reclaimed_drafts: list[tuple[UUID, str, int]] = []
        failed_drafts: list[UUID] = []
        reclaimed_jobs: list[UUID] = []
        failed_jobs: list[UUID] = []

        async with self.db.transaction() as conn:
            # 1. Expired DRAFTING runs
            cur = await conn.execute(
                """
                SELECT id, attempt
                FROM runs
                WHERE status = 'DRAFTING'
                  AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
                ORDER BY id ASC
                FOR UPDATE SKIP LOCKED
                """
            )
            for row in await cur.fetchall():
                run_id = row["id"]
                if int(row["attempt"]) >= MAX_ATTEMPTS:
                    await conn.execute(
                        """
                        UPDATE runs
                        SET status = 'FAILED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (run_id,),
                    )
                    await append_run_step(
                        conn,
                        run_id=run_id,
                        step_type=StepType.ERROR.value,
                        status=StepStatus.FAILED.value,
                        error_text="Drafting exceeded MAX_ATTEMPTS after lease expiry.",
                    )
                    failed_drafts.append(run_id)
                else:
                    upd_cur = await conn.execute(
                        """
                        UPDATE runs
                        SET lease_owner = %s,
                            lease_expires_at = NOW() + make_interval(secs => %s),
                            attempt = attempt + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        RETURNING attempt
                        """,
                        (self.instance_id, LEASE_TTL_SECONDS, run_id),
                    )
                    upd_row = await upd_cur.fetchone()
                    new_attempt = int(upd_row["attempt"]) if upd_row else int(row["attempt"]) + 1
                    reclaimed_drafts.append((run_id, self.instance_id, new_attempt))

            # 2. Expired LEASED engine_jobs (N7: attempt >= MAX_ATTEMPTS moves to FAILED)
            job_cur = await conn.execute(
                """
                SELECT id, run_id, attempt
                FROM engine_jobs
                WHERE status = 'LEASED'
                  AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
                ORDER BY run_id ASC, id ASC
                """
            )
            for candidate in await job_cur.fetchall():
                run_id = candidate["run_id"]
                await conn.execute("SELECT id FROM runs WHERE id = %s FOR UPDATE", (run_id,))
                locked_cur = await conn.execute(
                    """
                    SELECT id, run_id, attempt
                    FROM engine_jobs
                    WHERE id = %s
                      AND status = 'LEASED'
                      AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
                    FOR UPDATE
                    """,
                    (candidate["id"],),
                )
                job = await locked_cur.fetchone()
                if job is None:
                    continue
                job_id = job["id"]
                if int(job["attempt"]) >= MAX_ATTEMPTS:
                    await conn.execute(
                        """
                        UPDATE engine_jobs
                        SET status = 'FAILED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            error_text = 'Max engine job attempts exceeded after lease expiry.',
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (job_id,),
                    )
                    await conn.execute(
                        """
                        UPDATE runs
                        SET status = 'FAILED', updated_at = NOW()
                        WHERE id = %s AND status = 'RUNNING_ENGINE'
                        """,
                        (run_id,),
                    )
                    await append_run_step(
                        conn,
                        run_id=run_id,
                        step_type=StepType.ERROR.value,
                        status=StepStatus.FAILED.value,
                        error_text="Engine job exceeded MAX_ATTEMPTS after lease expiry.",
                    )
                    failed_jobs.append(job_id)
                else:
                    await conn.execute(
                        """
                        UPDATE engine_jobs
                        SET status = 'QUEUED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (job_id,),
                    )
                    await conn.execute(
                        """
                        UPDATE runs
                        SET status = 'QUEUED_ENGINE', updated_at = NOW()
                        WHERE id = %s AND status = 'RUNNING_ENGINE'
                        """,
                        (run_id,),
                    )
                    reclaimed_jobs.append(job_id)

            # 3. Expired RESERVED spend rows -> UNKNOWN_TIMEOUT (N9)
            spend_cur = await conn.execute(
                """
                UPDATE spend_ledger
                SET status = 'UNKNOWN_TIMEOUT'
                WHERE status = 'RESERVED' AND expires_at < NOW()
                RETURNING id
                """
            )
            timed_out = len(await spend_cur.fetchall())

            # Check in the same transaction whether any non-expired work remains
            # so the background loop can sleep with zero DB calls when completely idle.
            active_cur = await conn.execute(
                """
                SELECT (
                    EXISTS (SELECT 1 FROM runs WHERE status = 'DRAFTING')
                    OR EXISTS (SELECT 1 FROM engine_jobs WHERE status IN ('QUEUED', 'LEASED'))
                    OR EXISTS (SELECT 1 FROM spend_ledger WHERE status = 'RESERVED')
                ) AS has_active_work,
                EXISTS (SELECT 1 FROM engine_jobs WHERE status = 'QUEUED') AS has_queued_jobs
                """
            )
            active_row = await active_cur.fetchone()
            self._last_had_active_work = bool(active_row and active_row["has_active_work"])
            has_queued_jobs = bool(active_row and active_row["has_queued_jobs"])

        if (reclaimed_jobs or has_queued_jobs) and self.on_job_reclaimed is not None:
            self.on_job_reclaimed()
        if reclaimed_drafts and self.on_draft_reclaimed is not None:
            for run_id, owner, new_attempt in reclaimed_drafts:
                self._dispatch_draft_resume(run_id, owner, new_attempt)

        return ReapReport(
            reclaimed_draft_runs=[rid for rid, _owner, _att in reclaimed_drafts],
            failed_draft_runs=failed_drafts,
            reclaimed_engine_jobs=reclaimed_jobs,
            failed_engine_jobs=failed_jobs,
            timed_out_spend_rows=timed_out,
        )

    async def reclaim_startup_leases(self) -> ReapReport:
        """Immediately reclaim leases from prior crashed processes once ENGINE_LOCK_ID is held (M3)."""
        reclaimed_jobs: list[UUID] = []
        failed_jobs: list[UUID] = []

        async with self.db.transaction() as conn:
            cur = await conn.execute(
                """
                SELECT id, run_id, attempt
                FROM engine_jobs
                WHERE status = 'LEASED'
                  AND (lease_owner IS DISTINCT FROM %s OR lease_expires_at IS NULL OR lease_expires_at < NOW())
                ORDER BY run_id ASC, id ASC
                """,
                (self.instance_id,),
            )
            for candidate in await cur.fetchall():
                run_id = candidate["run_id"]
                await conn.execute("SELECT id FROM runs WHERE id = %s FOR UPDATE", (run_id,))
                locked_cur = await conn.execute(
                    """
                    SELECT id, run_id, attempt
                    FROM engine_jobs
                    WHERE id = %s
                      AND status = 'LEASED'
                      AND (lease_owner IS DISTINCT FROM %s OR lease_expires_at IS NULL OR lease_expires_at < NOW())
                    FOR UPDATE
                    """,
                    (candidate["id"], self.instance_id),
                )
                job = await locked_cur.fetchone()
                if job is None:
                    continue
                job_id = job["id"]
                if int(job["attempt"]) >= MAX_ATTEMPTS:
                    await conn.execute(
                        """
                        UPDATE engine_jobs
                        SET status = 'FAILED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            error_text = 'Max engine job attempts exceeded on startup recovery.',
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (job_id,),
                    )
                    await conn.execute(
                        "UPDATE runs SET status = 'FAILED', updated_at = NOW() WHERE id = %s AND status = 'RUNNING_ENGINE'",
                        (run_id,),
                    )
                    await append_run_step(
                        conn,
                        run_id=run_id,
                        step_type=StepType.ERROR.value,
                        status=StepStatus.FAILED.value,
                        error_text="Engine job exceeded MAX_ATTEMPTS on startup recovery.",
                    )
                    failed_jobs.append(job_id)
                else:
                    await conn.execute(
                        """
                        UPDATE engine_jobs
                        SET status = 'QUEUED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (job_id,),
                    )
                    await conn.execute(
                        "UPDATE runs SET status = 'QUEUED_ENGINE', updated_at = NOW() WHERE id = %s AND status = 'RUNNING_ENGINE'",
                        (run_id,),
                    )
                    reclaimed_jobs.append(job_id)

        expired_report = await self.reap_once()
        if reclaimed_jobs and self.on_job_reclaimed is not None:
            self.on_job_reclaimed()
        if self._last_had_active_work or reclaimed_jobs:
            self.notify()

        return ReapReport(
            reclaimed_draft_runs=expired_report.reclaimed_draft_runs,
            failed_draft_runs=expired_report.failed_draft_runs,
            reclaimed_engine_jobs=reclaimed_jobs + expired_report.reclaimed_engine_jobs,
            failed_engine_jobs=failed_jobs + expired_report.failed_engine_jobs,
            timed_out_spend_rows=expired_report.timed_out_spend_rows,
        )

    async def run_loop(self) -> None:
        self._stop_event.clear()
        while not self._stop_event.is_set():
            self._wakeup.clear()
            self._active_work = False
            try:
                await self.reap_once()
                had_active = self._last_had_active_work
            except Exception:
                logger.exception("Error in reaper sweep")
                had_active = True

            if self._stop_event.is_set():
                break

            if not (had_active or self._active_work or self._wakeup.is_set()):
                await self._wakeup.wait()
                if self._stop_event.is_set():
                    break

            # Active work exists, a wakeup arrived during the sweep, or we just woke from idle.
            # Wait interval_seconds before the next sweep (fresh leases have 300s / 120s TTLs).
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_loop(), name="flipcheck-lease-reaper")
        return self._task

    async def stop(self) -> None:
        self._stop_event.set()
        self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        for task in list(self._resume_tasks):
            task.cancel()
        if self._resume_tasks:
            await asyncio.gather(*list(self._resume_tasks), return_exceptions=True)
            self._resume_tasks.clear()
