"""Periodic 30s lease reaper and startup reclamation for Flipcheck."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from uuid import UUID

from contracts.schemas import LEASE_TTL_SECONDS, MAX_ATTEMPTS, StepStatus, StepType
from flipcheck_api.db import Database, append_run_step

logger = logging.getLogger("flipcheck.reaper")

REAPER_INTERVAL_SECONDS = 30.0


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
        on_draft_reclaimed: Callable[[UUID], Awaitable[Any]] | None = None,
        on_job_reclaimed: Callable[[], None] | None = None,
    ) -> None:
        self.db = db
        self.instance_id = instance_id
        self.interval_seconds = interval_seconds
        self.on_draft_reclaimed = on_draft_reclaimed
        self.on_job_reclaimed = on_job_reclaimed
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def reap_once(self) -> ReapReport:
        """Run one full reclamation sweep over expired leases and reservations."""
        reclaimed_drafts: list[UUID] = []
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
                    await conn.execute(
                        """
                        UPDATE runs
                        SET lease_owner = %s,
                            lease_expires_at = NOW() + make_interval(secs => %s),
                            attempt = attempt + 1,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (self.instance_id, LEASE_TTL_SECONDS, run_id),
                    )
                    reclaimed_drafts.append(run_id)

            # 2. Expired LEASED engine_jobs (N7: attempt >= MAX_ATTEMPTS moves to FAILED)
            job_cur = await conn.execute(
                """
                SELECT id, run_id, attempt
                FROM engine_jobs
                WHERE status = 'LEASED'
                  AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
                FOR UPDATE SKIP LOCKED
                """
            )
            for job in await job_cur.fetchall():
                job_id = job["id"]
                run_id = job["run_id"]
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

        if reclaimed_jobs and self.on_job_reclaimed is not None:
            self.on_job_reclaimed()
        if reclaimed_drafts and self.on_draft_reclaimed is not None:
            for run_id in reclaimed_drafts:
                try:
                    await self.on_draft_reclaimed(run_id)
                except Exception:
                    logger.exception("Failed resuming reclaimed draft run %s", run_id)

        return ReapReport(
            reclaimed_draft_runs=reclaimed_drafts,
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
                FOR UPDATE SKIP LOCKED
                """,
                (self.instance_id,),
            )
            for job in await cur.fetchall():
                job_id = job["id"]
                run_id = job["run_id"]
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
            try:
                await self.reap_once()
            except Exception:
                logger.exception("Error in reaper sweep")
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
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
