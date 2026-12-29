"""Single-concurrency Postgres engine worker loop with lease fencing and caching."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import uuid
from typing import Any, Callable
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from contracts.schemas import (
    ApprovalTarget,
    DataOrigin,
    ENGINE_CHUNK_SIZE,
    ENGINE_CHUNK_TIMEOUT_SECONDS,
    ENGINE_LOCK_ID,
    EngineJobRequest,
    FindingRow,
    HouseholdInputRow,
    LEASE_TTL_SECONDS,
    LIVE_ENGINE_VERSION,
    MAX_ATTEMPTS,
    MAX_CUSTOM_HOUSEHOLDS,
    MAX_PRESET_HOUSEHOLDS,
    RunCreateRequest,
    Scalar,
    StepStatus,
    StepType,
    compute_approval_hash,
    compute_household_fingerprint,
    normalize_json,
)
from flipcheck_api.db import Database, append_run_step
from flipcheck_api.errors import LeaseLostError
from flipcheck_api.ports import (
    CorePort,
    EnginePort,
    PresetPort,
    invoke_build_findings,
    invoke_generate_households,
)
from flipcheck_api.reaper import LeaseReaper
from flipcheck_api.workflow import (
    EVIDENCE_SNAPSHOT_KEY,
    HISTORICAL_ENGINE_VERSION,
    build_approval_target_from_rows,
    build_evidence_snapshot,
)
from flipcheck_engine.runner import EngineMemoryError

logger = logging.getLogger("flipcheck.worker")

DEFAULT_RSS_WATCHDOG_MB = 1_400_000_000 / (1024 * 1024)


def _resolve_rss_watchdog_mb(explicit: float | None) -> float:
    if explicit is not None:
        return explicit
    raw = os.environ.get("FLIPCHECK_MAX_RSS_BYTES")
    if raw:
        return int(raw) / (1024 * 1024)
    return DEFAULT_RSS_WATCHDOG_MB


def _loads_if_str(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _current_rss_mb() -> float | None:
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
    except Exception:
        pass
    try:
        with open("/proc/self/statm", encoding="utf-8") as fh:
            pages = int(fh.read().split()[1])
        return (pages * os.sysconf("SC_PAGE_SIZE")) / (1024 * 1024)
    except Exception:
        return None


def _normalize_engine_value(value: Any) -> Any:
    """Convert numpy scalars or enum wrappers to one plain JSON scalar, or raise ValueError."""
    if isinstance(value, dict) and "_enum_name" in value:
        return _normalize_engine_value(value["_enum_name"])
    if hasattr(value, "item") and callable(value.item):
        with contextlib.suppress(Exception):
            value = value.item()
    if isinstance(value, (list, tuple)) and len(value) == 1:
        return _normalize_engine_value(value[0])
    normalized = normalize_json(value)
    if normalized is not None and not isinstance(normalized, (bool, int, float, str)):
        raise ValueError("engine output is not a single JSON value")
    return normalized


def _usable_cached_values(rows: list[dict[str, Any]]) -> dict[str, Scalar]:
    """Map fingerprints to stored outputs in the live form, leaving out any that cannot take it."""
    values: dict[str, Scalar] = {}
    for row in rows:
        with contextlib.suppress(ValueError):
            value = _normalize_engine_value(row["output_json"])
            if value is not None:
                values[row["household_fingerprint"]] = value
    return values


def _group_chunks(
    rows: list[tuple[HouseholdInputRow, str]],
    chunk_size: int = ENGINE_CHUNK_SIZE,
) -> list[list[tuple[HouseholdInputRow, str]]]:
    """Group uncached households by identical input field sets (same_fields) before chunking."""
    groups: dict[tuple[str, ...], list[tuple[HouseholdInputRow, str]]] = {}
    for row, fp in rows:
        key = tuple(sorted(row.inputs.keys()))
        groups.setdefault(key, []).append((row, fp))
    chunks: list[list[tuple[HouseholdInputRow, str]]] = []
    for group in groups.values():
        for start in range(0, len(group), chunk_size):
            chunks.append(group[start : start + chunk_size])
    return chunks


async def _lock_run_for_update(conn: psycopg.AsyncConnection[dict[str, Any]], run_id: UUID) -> None:
    await conn.execute("SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (run_id,))


class EngineWorker:
    """Executes queued engine jobs one at a time under ENGINE_LOCK_ID + threading.Lock."""

    def __init__(
        self,
        db: Database,
        *,
        core: CorePort,
        engine: EnginePort,
        presets: PresetPort,
        reaper: LeaseReaper,
        instance_id: str | None = None,
        chunk_timeout_seconds: float | None = None,
        poll_interval_seconds: float = 1.0,
        rss_watchdog_mb: float | None = None,
        on_rss_exceeded: Callable[[float], Any] | None = None,
        on_engine_timeout: Callable[[], Any] | None = None,
    ) -> None:
        self.db = db
        self.core = core
        self.engine = engine
        self.presets = presets
        self.reaper = reaper
        self.instance_id = instance_id or f"worker-{uuid.uuid4().hex[:12]}"
        if chunk_timeout_seconds is None:
            raw_runner_timeout = os.environ.get("ENGINE_CHUNK_TIMEOUT_SECONDS")
            runner_timeout = float(raw_runner_timeout) if raw_runner_timeout else float(ENGINE_CHUNK_TIMEOUT_SECONDS)
            runner_grace = min(5.0, max(0.5, runner_timeout * 0.05))
            self.chunk_timeout_seconds = runner_timeout + runner_grace + 1.0
        else:
            self.chunk_timeout_seconds = chunk_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.rss_watchdog_mb = _resolve_rss_watchdog_mb(rss_watchdog_mb)
        self.on_rss_exceeded = on_rss_exceeded
        self.on_engine_timeout = on_engine_timeout

        self._engine_thread_lock = threading.Lock()
        self._engine_poisoned = False
        self._exit_after_commit = False
        self._lock_conn: psycopg.AsyncConnection[dict[str, Any]] | None = None
        self._has_advisory_lock = False
        self._startup_reclaimed = False
        self._wakeup = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def requires_restart(self) -> bool:
        return self._engine_poisoned

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def notify(self) -> None:
        self._wakeup.set()

    async def acquire_advisory_lock(self) -> bool:
        if self._has_advisory_lock and self._lock_conn is not None:
            if not self._lock_conn.closed and not getattr(self._lock_conn, "broken", False):
                try:
                    await self._lock_conn.execute("SELECT 1")
                    return True
                except (psycopg.OperationalError, psycopg.InterfaceError, OSError):
                    pass
            await self.release_advisory_lock()

        for attempt in range(2):
            if self._lock_conn is None or self._lock_conn.closed or getattr(self._lock_conn, "broken", False):
                self._lock_conn = await self.db.open_dedicated_connection()
            try:
                cur = await self._lock_conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (ENGINE_LOCK_ID,))
                row = await cur.fetchone()
                self._has_advisory_lock = bool(row and row["locked"])
                return self._has_advisory_lock
            except (psycopg.OperationalError, psycopg.InterfaceError, OSError):
                await self.release_advisory_lock()
                if attempt == 1:
                    raise
        return False

    async def release_advisory_lock(self) -> None:
        if self._lock_conn is not None and not self._lock_conn.closed:
            with contextlib.suppress(Exception):
                if self._has_advisory_lock:
                    await self._lock_conn.execute("SELECT pg_advisory_unlock(%s)", (ENGINE_LOCK_ID,))
            with contextlib.suppress(Exception):
                await self._lock_conn.close()
        self._lock_conn = None
        self._has_advisory_lock = False

    async def warm_and_recover(self) -> None:
        """Warm the engine in-process and immediately reclaim prior process leases if lock held."""
        def _warm_locked() -> None:
            with self._engine_thread_lock:
                self.engine.warm()

        try:
            await asyncio.to_thread(_warm_locked)
        except EngineMemoryError:
            exit_on_rss = os.environ.get("FLIPCHECK_EXIT_ON_RSS", "1").strip().lower() in {"1", "true", "yes"}
            if exit_on_rss:
                os._exit(1)
            raise
        if await self.acquire_advisory_lock():
            await self.reaper.reclaim_startup_leases()
            self._startup_reclaimed = True

    async def _claim_next_job(self) -> dict[str, Any] | None:
        async with self.db.transaction() as conn:
            candidate_cur = await conn.execute(
                """
                SELECT id, run_id
                FROM engine_jobs
                WHERE status = 'QUEUED' AND attempt < %s
                ORDER BY created_at ASC, id ASC
                LIMIT 1
                """,
                (MAX_ATTEMPTS,),
            )
            candidate = await candidate_cur.fetchone()
            if candidate is None:
                return None

            await _lock_run_for_update(conn, candidate["run_id"])
            cur = await conn.execute(
                """
                UPDATE engine_jobs
                SET status = 'LEASED',
                    lease_owner = %s,
                    lease_expires_at = NOW() + make_interval(secs => %s),
                    heartbeat_at = NOW(),
                    attempt = attempt + 1,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'QUEUED'
                  AND attempt < %s
                RETURNING *
                """,
                (self.instance_id, LEASE_TTL_SECONDS, candidate["id"], MAX_ATTEMPTS),
            )
            job = await cur.fetchone()
            if job is None:
                return None
            await conn.execute(
                """
                UPDATE runs
                SET status = 'RUNNING_ENGINE', updated_at = NOW()
                WHERE id = %s AND approved_hash = %s
                """,
                (job["run_id"], job["approval_hash"]),
            )
            return job

    async def _assert_fenced_heartbeat(
        self,
        *,
        job_id: UUID,
        attempt: int,
        progress_done: int,
        progress_total: int,
    ) -> None:
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE engine_jobs
                SET progress_done = %s,
                    progress_total = %s,
                    heartbeat_at = NOW(),
                    lease_expires_at = NOW() + make_interval(secs => %s),
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'LEASED'
                  AND lease_owner = %s
                  AND attempt = %s
                """,
                (progress_done, progress_total, LEASE_TTL_SECONDS, job_id, self.instance_id, attempt),
            )
            if cur.rowcount != 1:
                raise LeaseLostError(f"Lost lease on engine job {job_id} (owner={self.instance_id}, attempt={attempt})")

    def _handle_engine_poisoned(self) -> None:
        self._engine_poisoned = True
        self._stop_event.set()
        self._wakeup.set()
        if self.on_engine_timeout is not None:
            try:
                self.on_engine_timeout()
            except Exception:
                logger.exception("on_engine_timeout callback failed")
        if os.environ.get("FLIPCHECK_EXIT_ON_TIMEOUT", "").strip().lower() in {"1", "true", "yes"}:
            self._exit_after_commit = True

    async def _evaluate_chunk_locked(
        self, request: EngineJobRequest, households: list[HouseholdInputRow]
    ) -> list[Any]:
        if self._engine_poisoned:
            raise RuntimeError("Engine worker is poisoned after an earlier timeout; restart required.")

        def _call() -> list[Any]:
            acquired = self._engine_thread_lock.acquire(blocking=False)
            if not acquired:
                raise RuntimeError("Engine thread lock is held by a hung worker thread.")
            try:
                return list(self.engine.evaluate_chunk(request, households))
            finally:
                self._engine_thread_lock.release()

        try:
            return await asyncio.wait_for(asyncio.to_thread(_call), timeout=self.chunk_timeout_seconds)
        except Exception as exc:
            if exc.__class__.__name__ == "EngineTimeoutError":
                if getattr(exc, "restart_required", True):
                    self._handle_engine_poisoned()
                raise
            if isinstance(exc, TimeoutError):
                logger.critical(
                    "engine_chunk_timeout_poisoned: run_id=%s timeout_s=%.1f",
                    request.run_id,
                    self.chunk_timeout_seconds,
                )
                self._handle_engine_poisoned()
                raise TimeoutError(
                    f"Engine chunk exceeded {self.chunk_timeout_seconds:.1f}s timeout; worker poisoned for restart."
                ) from exc
            raise

    async def _load_execution_context(
        self, run_id: UUID, approval_hash: str
    ) -> tuple[dict[str, Any], ApprovalTarget, bool, bool]:
        async with self.db.connection() as conn:
            run_cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise RuntimeError(f"Run {run_id} missing")
            comp_cur = await conn.execute(
                "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                (run_id, run_row["active_compilation_id"]),
            )
            comp_row = await comp_cur.fetchone()
            app_cur = await conn.execute(
                "SELECT * FROM approvals WHERE run_id = %s AND approval_hash = %s",
                (run_id, approval_hash),
            )
            app_row = await app_cur.fetchone()
            if comp_row is None or app_row is None:
                raise RuntimeError(f"Missing compilation/approval for run {run_id}")

            step_cur = await conn.execute(
                """
                SELECT payload_json
                FROM run_steps
                WHERE run_id = %s AND step_type = 'APPROVAL_GATE'
                ORDER BY step_index DESC
                LIMIT 5
                """,
                (run_id,),
            )
            gate_steps = await step_cur.fetchall()

        target = build_approval_target_from_rows(
            run_row, comp_row, _loads_if_str(app_row["context_defaults_json"])
        )
        if compute_approval_hash(target) != approval_hash:
            raise RuntimeError(f"Approval hash mismatch for run {run_id}")

        pseudo_req = RunCreateRequest(
            case_id=run_row["case_id"],
            rule_text=target.rule_text,
            sources=target.sources,
            output_variable=target.output_variable,
            input_fields=target.input_fields,
            jurisdiction=target.jurisdiction,
            period=target.period,
        )
        is_preset = self.presets.match_preset(pseudo_req, run_row["request_hash"]) is not None
        include_historical = False
        if is_preset:
            for s in gate_steps:
                payload = _loads_if_str(s["payload_json"]) or {}
                if payload.get("action") == "execute_queued":
                    include_historical = bool(payload.get("include_seeded_historical", False))
                    break

        return run_row, target, is_preset, include_historical

    async def process_one_job(self) -> bool:
        """Acquire ENGINE_LOCK_ID, claim one QUEUED job if available, and run it. Returns True if a job was processed."""
        return (await self._step_once()) == "worked"

    async def _step_once(self) -> str:
        """Execute one worker iteration and return its outcome ('worked', 'idle', 'lock_busy', 'poisoned')."""
        if self._engine_poisoned:
            return "poisoned"
        if not await self.acquire_advisory_lock():
            return "lock_busy"
        if not self._startup_reclaimed:
            await self.reaper.reclaim_startup_leases()
            self._startup_reclaimed = True

        job = await self._claim_next_job()
        if job is None:
            return "idle"

        notify_reaper = getattr(self.reaper, "notify", None)
        if callable(notify_reaper):
            notify_reaper()

        job_id: UUID = job["id"]
        run_id: UUID = job["run_id"]
        approval_hash: str = job["approval_hash"]
        attempt: int = int(job["attempt"])

        try:
            run_row, target, is_preset, include_historical = await self._load_execution_context(run_id, approval_hash)
            households = invoke_generate_households(self.core, target, is_preset=is_preset)
            max_hh = MAX_PRESET_HOUSEHOLDS if is_preset else MAX_CUSTOM_HOUSEHOLDS
            if len(households) > max_hh:
                raise ValueError(f"Generated {len(households)} households exceeding limit {max_hh}")

            fp_by_id: dict[str, str] = {}
            for hh in households:
                fp_by_id[hh.id] = compute_household_fingerprint(hh.inputs, target.input_fields)

            total = len(households)
            # Upsert households and read cached 2.239.23 outputs
            async with self.db.transaction() as conn:
                for hh in households:
                    await conn.execute(
                        """
                        INSERT INTO households (fingerprint, inputs_json)
                        VALUES (%s, %s)
                        ON CONFLICT (fingerprint) DO NOTHING
                        """,
                        (fp_by_id[hh.id], Jsonb(hh.inputs)),
                    )
                all_fps = list(set(fp_by_id.values()))
                cached_cur = await conn.execute(
                    """
                    SELECT household_fingerprint, output_json
                    FROM engine_results
                    WHERE engine_version = %s
                      AND period = %s
                      AND output_var_name = %s
                      AND household_fingerprint = ANY(%s)
                    """,
                    (LIVE_ENGINE_VERSION, target.period, target.output_variable.name, all_fps),
                )
                cached_by_fp = _usable_cached_values(await cached_cur.fetchall())
                await append_run_step(
                    conn,
                    run_id=run_id,
                    step_type=StepType.GENERATE_BOUNDARIES.value,
                    status=StepStatus.COMPLETE.value,
                    payload={
                        "total_households": total,
                        "cached_hits": sum(1 for hh in households if fp_by_id[hh.id] in cached_by_fp),
                    },
                )

            engine_values: dict[str, Scalar] = {}
            uncached: list[tuple[HouseholdInputRow, str]] = []
            for hh in households:
                fp = fp_by_id[hh.id]
                if fp in cached_by_fp:
                    engine_values[hh.id] = cached_by_fp[fp]
                else:
                    uncached.append((hh, fp))

            done = total - len(uncached)
            await self._assert_fenced_heartbeat(
                job_id=job_id, attempt=attempt, progress_done=done, progress_total=total
            )

            if uncached:
                job_req = EngineJobRequest(
                    run_id=run_id,
                    approval_hash=approval_hash,
                    engine_version=LIVE_ENGINE_VERSION,
                    period=target.period,
                    output_variable=target.output_variable,
                    input_fields=target.input_fields,
                    is_preset=is_preset,
                    households=tuple(hh for hh in households),
                )
                chunks = _group_chunks(uncached, ENGINE_CHUNK_SIZE)
                for chunk_idx, chunk in enumerate(chunks):
                    rss_mb = _current_rss_mb()
                    if rss_mb is not None and rss_mb > self.rss_watchdog_mb:
                        logger.critical("rss_watchdog_exceeded: rss_mb=%.1f limit=%.1f", rss_mb, self.rss_watchdog_mb)
                        if self.on_rss_exceeded is not None:
                            self.on_rss_exceeded(rss_mb)
                        if os.environ.get("FLIPCHECK_EXIT_ON_RSS", "").strip().lower() in {"1", "true", "yes"}:
                            self._exit_after_commit = True
                        raise RuntimeError(f"RSS watchdog triggered at {rss_mb:.1f} MB")

                    chunk_rows = [hh for hh, _fp in chunk]
                    fp_lookup = {hh.id: fp for hh, fp in chunk}
                    results = await self._evaluate_chunk_locked(job_req, chunk_rows)
                    rejected: list[dict[str, str]] = []
                    accepted_rows: list[tuple[str, Any]] = []

                    for res in results:
                        hid = res.household_id
                        if res.error is not None or res.value is None:
                            # H5: NEVER cache rejected or null-output households in engine_results
                            rejected.append({"household_id": hid, "error": (res.error or "null output")[:200]})
                        else:
                            try:
                                normalized_val = _normalize_engine_value(res.value)
                            except ValueError as norm_exc:
                                rejected.append({"household_id": hid, "error": str(norm_exc)[:200]})
                                continue
                            if normalized_val is None:
                                rejected.append({"household_id": hid, "error": "null output"})
                                continue
                            engine_values[hid] = normalized_val
                            accepted_rows.append((fp_lookup[hid], normalized_val))

                    done = min(total, done + len(chunk))
                    async with self.db.transaction() as conn:
                        await _lock_run_for_update(conn, run_id)
                        fence_cur = await conn.execute(
                            """
                            UPDATE engine_jobs
                            SET progress_done = %s,
                                progress_total = %s,
                                heartbeat_at = NOW(),
                                lease_expires_at = NOW() + make_interval(secs => %s),
                                updated_at = NOW()
                            WHERE id = %s
                              AND status = 'LEASED'
                              AND lease_owner = %s
                              AND attempt = %s
                            """,
                            (done, total, LEASE_TTL_SECONDS, job_id, self.instance_id, attempt),
                        )
                        if fence_cur.rowcount != 1:
                            raise LeaseLostError(
                                f"Lost lease on engine job {job_id} during chunk {chunk_idx} (owner={self.instance_id}, attempt={attempt})"
                            )
                        for fp, val in accepted_rows:
                            await conn.execute(
                                """
                                INSERT INTO engine_results (
                                    engine_version, period, output_var_name,
                                    household_fingerprint, output_json, data_origin
                                )
                                VALUES (%s, %s, %s, %s, %s, 'LIVE_ENGINE')
                                ON CONFLICT (engine_version, period, output_var_name, household_fingerprint)
                                DO NOTHING
                                """,
                                (LIVE_ENGINE_VERSION, target.period, target.output_variable.name, fp, Jsonb(val)),
                            )
                        await append_run_step(
                            conn,
                            run_id=run_id,
                            step_type=StepType.ENGINE_CHUNK.value,
                            status=StepStatus.COMPLETE.value,
                            payload={
                                "chunk_index": chunk_idx,
                                "evaluated": len(accepted_rows),
                                "rejected_count": len(rejected),
                                "rejected": rejected[:10],
                                "progress_done": done,
                                "progress_total": total,
                            },
                        )

            historical_values: dict[str, Scalar] | None = None
            if include_historical:
                historical_values = await self._load_historical_values(target, households, fp_by_id)

            findings: list[FindingRow] = invoke_build_findings(
                self.core,
                target,
                households,
                engine_values,
                historical_values=historical_values,
                preset_disclosure=run_row["preset_disclosure"],
                data_origin=DataOrigin(run_row["data_origin"]),
            )
            if historical_values and findings and not any(HISTORICAL_ENGINE_VERSION in f.engine_outputs for f in findings):
                self._attach_historical_outputs(target, historical_values, fp_by_id, findings)

            observed_by_version = {LIVE_ENGINE_VERSION: engine_values}
            if historical_values is not None:
                observed_by_version[HISTORICAL_ENGINE_VERSION] = historical_values
            snapshot = build_evidence_snapshot(
                run_id,
                approval_hash,
                [fp_by_id[hh.id] for hh in households],
                {version: [values.get(hh.id) for hh in households] for version, values in observed_by_version.items()},
            )

            async with self.db.transaction() as conn:
                await _lock_run_for_update(conn, run_id)
                for f in findings:
                    left_fp = compute_household_fingerprint(f.left_inputs, target.input_fields)
                    right_fp = compute_household_fingerprint(f.right_inputs, target.input_fields)
                    await conn.execute(
                        """
                        INSERT INTO households (fingerprint, inputs_json)
                        VALUES (%s, %s), (%s, %s)
                        ON CONFLICT (fingerprint) DO NOTHING
                        """,
                        (left_fp, Jsonb(f.left_inputs), right_fp, Jsonb(f.right_inputs)),
                    )
                    await conn.execute(
                        """
                        INSERT INTO findings (
                            id, run_id, approval_hash, pair_id,
                            left_fingerprint, right_fingerprint, changed_field,
                            expected_left, expected_right, engine_outputs_json,
                            review_label, data_origin, clause_quote
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (run_id, approval_hash, pair_id) DO NOTHING
                        """,
                        (
                            f.id,
                            run_id,
                            approval_hash,
                            f.pair_id,
                            left_fp,
                            right_fp,
                            f.changed_field,
                            Jsonb(f.expected_left) if f.expected_left is not None else None,
                            Jsonb(f.expected_right) if f.expected_right is not None else None,
                            Jsonb(f.engine_outputs),
                            f.review_label.value,
                            f.data_origin.value,
                            f.clause_quote,
                        ),
                    )

                finish_cur = await conn.execute(
                    """
                    UPDATE engine_jobs
                    SET status = 'COMPLETE',
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        progress_done = %s,
                        progress_total = %s,
                        heartbeat_at = NOW(),
                        updated_at = NOW()
                    WHERE id = %s
                      AND status = 'LEASED'
                      AND lease_owner = %s
                      AND attempt = %s
                    """,
                    (total, total, job_id, self.instance_id, attempt),
                )
                if finish_cur.rowcount != 1:
                    raise LeaseLostError(
                        f"Lost lease on engine job {job_id} before completion (owner={self.instance_id}, attempt={attempt})"
                    )
                await conn.execute(
                    "UPDATE runs SET status = 'COMPLETE', updated_at = NOW() WHERE id = %s",
                    (run_id,),
                )
                await append_run_step(
                    conn,
                    run_id=run_id,
                    step_type=StepType.COMPLETE.value,
                    status=StepStatus.COMPLETE.value,
                    payload={
                        "findings_count": len(findings),
                        "progress_total": total,
                        EVIDENCE_SNAPSHOT_KEY: snapshot,
                    },
                )
            return "worked"

        except LeaseLostError as exc:
            logger.warning("worker_lease_lost: %s", exc)
            return "worked"
        except Exception as exc:
            logger.exception("worker_job_error: job_id=%s run_id=%s", job_id, run_id)
            err_msg = str(exc)[:1000]
            if self._engine_poisoned:
                await self.release_advisory_lock()
            async with self.db.transaction() as conn:
                await _lock_run_for_update(conn, run_id)
                if attempt >= MAX_ATTEMPTS:
                    fence_cur = await conn.execute(
                        """
                        UPDATE engine_jobs
                        SET status = 'FAILED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            error_text = %s,
                            updated_at = NOW()
                        WHERE id = %s
                          AND status = 'LEASED'
                          AND lease_owner = %s
                          AND attempt = %s
                        """,
                        (err_msg, job_id, self.instance_id, attempt),
                    )
                    if fence_cur.rowcount == 1:
                        await conn.execute(
                            "UPDATE runs SET status = 'FAILED', updated_at = NOW() WHERE id = %s",
                            (run_id,),
                        )
                        await append_run_step(
                            conn,
                            run_id=run_id,
                            step_type=StepType.ERROR.value,
                            status=StepStatus.FAILED.value,
                            error_text=err_msg,
                        )
                else:
                    fence_cur = await conn.execute(
                        """
                        UPDATE engine_jobs
                        SET status = 'QUEUED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            error_text = %s,
                            updated_at = NOW()
                        WHERE id = %s
                          AND status = 'LEASED'
                          AND lease_owner = %s
                          AND attempt = %s
                        """,
                        (err_msg, job_id, self.instance_id, attempt),
                    )
                    if fence_cur.rowcount == 1:
                        await conn.execute(
                            "UPDATE runs SET status = 'QUEUED_ENGINE', updated_at = NOW() WHERE id = %s",
                            (run_id,),
                        )
                        await append_run_step(
                            conn,
                            run_id=run_id,
                            step_type=StepType.ERROR.value,
                            status=StepStatus.FAILED.value,
                            error_text=f"Retryable engine error (attempt {attempt}/{MAX_ATTEMPTS}): {err_msg}"[:1000],
                        )
            if self._exit_after_commit:
                self._exit_after_commit = False
                os._exit(1)
            return "worked"

    async def _load_historical_values(
        self,
        target: ApprovalTarget,
        households: list[HouseholdInputRow],
        fp_by_id: dict[str, str],
    ) -> dict[str, Scalar]:
        all_fps = list(set(fp_by_id.values()))
        if not all_fps:
            return {}
        async with self.db.connection() as conn:
            cur = await conn.execute(
                """
                SELECT household_fingerprint, output_json
                FROM engine_results
                WHERE engine_version = '2.239.12'
                  AND period = %s
                  AND output_var_name = %s
                  AND household_fingerprint = ANY(%s)
                """,
                (target.period, target.output_variable.name, all_fps),
            )
            hist_by_fp = _usable_cached_values(await cur.fetchall())
        return {hh.id: hist_by_fp[fp_by_id[hh.id]] for hh in households if fp_by_id[hh.id] in hist_by_fp}

    def _attach_historical_outputs(
        self,
        target: ApprovalTarget,
        historical_values: dict[str, Scalar],
        fp_by_id: dict[str, str],
        findings: list[FindingRow],
    ) -> None:
        hist_by_fp = {fp_by_id[household_id]: value for household_id, value in historical_values.items()}
        for idx, f in enumerate(findings):
            l_fp = compute_household_fingerprint(f.left_inputs, target.input_fields)
            r_fp = compute_household_fingerprint(f.right_inputs, target.input_fields)
            if l_fp in hist_by_fp or r_fp in hist_by_fp:
                outputs = dict(f.engine_outputs)
                outputs["2.239.12"] = {
                    "left": hist_by_fp.get(l_fp),
                    "right": hist_by_fp.get(r_fp),
                }
                findings[idx] = f.model_copy(update={"engine_outputs": outputs})

    async def _wait_retry_or_wakeup(self, timeout_seconds: float) -> None:
        if self._stop_event.is_set() or self._wakeup.is_set():
            return
        wakeup_task = asyncio.create_task(self._wakeup.wait())
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            _done, pending = await asyncio.wait(
                {wakeup_task, stop_task},
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
        finally:
            await asyncio.gather(wakeup_task, stop_task, return_exceptions=True)

    async def run_loop(self) -> None:
        self._stop_event.clear()
        try:
            await self.warm_and_recover()
        except Exception:
            logger.exception("Error during worker warm_and_recover")

        error_count = 0
        while not self._stop_event.is_set():
            self._wakeup.clear()
            try:
                outcome = await self._step_once()
            except Exception:
                logger.exception("Error in engine worker loop")
                await self.release_advisory_lock()
                error_count = min(error_count + 1, 6)
                delay = min(60.0, self.poll_interval_seconds * (2 ** (error_count - 1)))
                await self._wait_retry_or_wakeup(delay)
                continue

            if outcome == "worked":
                error_count = 0
                continue
            if outcome == "poisoned":
                await self.release_advisory_lock()
                await self._stop_event.wait()
                break
            if outcome == "lock_busy":
                error_count = 0
                await self.release_advisory_lock()
                await self._wait_retry_or_wakeup(self.poll_interval_seconds)
                continue

            # outcome == "idle": release session lock so Neon scale-to-zero drops no active lock,
            # then sleep purely on the wakeup event with zero periodic DB queries.
            error_count = 0
            await self.release_advisory_lock()
            if self._stop_event.is_set():
                break
            if self._wakeup.is_set():
                continue
            await self._wakeup.wait()

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_loop(), name="flipcheck-engine-worker")
        return self._task

    async def stop(self) -> None:
        self._stop_event.set()
        self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.release_advisory_lock()
