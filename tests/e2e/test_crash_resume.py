"""WP21 E2E: Repeated mid-run crash-and-resume on R12 (252 households).

Proves against a live local Docker stack (postgres:17-alpine + policyengine-us==2.239.23
under --memory=2g --cpus=2) that killing and restarting the backend mid-run:
  1. Reclaims the dead worker's lease on startup (well under 45 s target).
  2. Resumes from stored engine_results with zero duplicate evaluations.
  3. Completes all 252 households with exact engine_results count = 252 and
     valid historical comparison against seeded 2.239.12 (39 differing households).

Repeats the full kill-and-restart cycle 3 times at different checkpoint depths
(chunk 1, chunk 2, chunk 3) and prints JSON metrics for VERIFICATION.md.

Existing unit/integration coverage (not duplicated here):
  - tests/api/test_reaper_and_worker.py: M2 fencing, M3 unit reclaim, H5 rejected-household exclusion, N7/N9 reaper.
  - tests/e2e/run_docker_e2e.py: single crash-resume pass + export.zip + RSS check.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from flipcheck_api.presets import get_preset_document  # noqa: E402
from tests.e2e._stack import (  # noqa: E402
    DockerStack,
    R12_CLAUSES,
    R12_QUESTION,
    build_r12_rule,
    parse_sse_events,
    psql,
    run_cmd,
    wait_app_health,
    wait_engine_warm,
)

TARGET_RESUME_SECONDS = 45.0
TRIAL_TARGETS = [
    {"trial": 1, "kill_at_min_done": 40},
    {"trial": 2, "kill_at_min_done": 80},
    {"trial": 3, "kill_at_min_done": 120},
]


@pytest.fixture(scope="module")
def crash_stack():
    stack = DockerStack()
    stack.start_base()
    # Use local env only so 3 consecutive runs from 127.0.0.1 do not hit the 3/hr public rate limit.
    app_name, base_url = stack.start_app(
        "crash",
        flipcheck_env="local",
        seed_historical_cache=True,
    )
    with httpx.Client(base_url=base_url, timeout=90.0) as client:
        warm_s = wait_engine_warm(client, timeout_s=120.0)
    try:
        yield stack, app_name, base_url, warm_s
    finally:
        stack.stop_all()


def _create_approved_r12_run(client: httpx.Client, key: str) -> tuple[str, str]:
    doc = get_preset_document("R12")
    assert doc is not None
    payload = doc.request.model_dump(mode="json")
    payload["use_cached_preset"] = False
    r_create = client.post("/runs", json=payload, headers={"Idempotency-Key": key})
    assert r_create.status_code == 201, r_create.text
    run_id = r_create.json()["id"]
    comp1_id = r_create.json()["active_compilation_id"]

    rev = client.post(
        f"/runs/{run_id}/revisions",
        json={
            "base_compilation_id": comp1_id,
            "clauses": R12_CLAUSES,
            "rule": build_r12_rule(false_branch=False),
            "open_questions": [{**R12_QUESTION, "resolved_value": False}],
        },
    )
    assert rev.status_code == 201, rev.text
    comp2_id = rev.json()["id"]

    prev = client.post(
        f"/runs/{run_id}/approval-preview",
        json={"compilation_id": comp2_id, "context_defaults": {"state_code": "MS"}},
    )
    assert prev.status_code == 200, prev.text
    approval_hash = prev.json()["approval_hash"]

    app = client.post(
        f"/runs/{run_id}/approve",
        json={
            "compilation_id": comp2_id,
            "approval_hash": approval_hash,
            "context_defaults": {"state_code": "MS"},
        },
    )
    assert app.status_code == 200, app.text
    return run_id, approval_hash


def test_r12_crash_and_resume_three_trials(crash_stack) -> None:
    stack, app_name, base_url, warm_s = crash_stack
    results: list[dict[str, Any]] = []

    with httpx.Client(base_url=base_url, timeout=90.0) as client:
        for cfg in TRIAL_TARGETS:
            trial_num = cfg["trial"]
            kill_min = cfg["kill_at_min_done"]

            # Ensure fresh 2.239.23 cache before each trial so all 252 households execute live.
            psql("DELETE FROM engine_results WHERE engine_version = '2.239.23'")
            assert int(psql("SELECT COUNT(*) FROM engine_results WHERE engine_version = '2.239.23'")) == 0
            assert int(psql("SELECT COUNT(*) FROM engine_results WHERE engine_version = '2.239.12'")) == 272

            run_id, approval_hash = _create_approved_r12_run(client, f"wp21-crash-{trial_num}-{uuid.uuid4().hex[:6]}")
            r_exec = client.post(
                f"/runs/{run_id}/execute",
                json={"approval_hash": approval_hash, "include_seeded_historical": True},
            )
            assert r_exec.status_code == 202, r_exec.text

            before_crash_done = 0
            t_exec = time.monotonic()
            deadline = t_exec + 120.0
            killed = False
            while time.monotonic() < deadline:
                j = client.get(f"/runs/{run_id}/job").json()
                done = int(j.get("progress_done", 0))
                total = int(j.get("progress_total", 0))
                if total > 0 and kill_min <= done < total:
                    before_crash_done = done
                    t_kill = time.monotonic()
                    run_cmd(["docker", "kill", app_name])
                    kill_elapsed = time.monotonic() - t_kill
                    killed = True
                    break
                if j.get("status") in {"COMPLETE", "FAILED"}:
                    raise AssertionError(
                        f"Trial {trial_num}: job finished ({j['status']}) before reaching kill_min={kill_min}: {j}"
                    )
                time.sleep(0.05)

            assert killed, f"Trial {trial_num}: timed out waiting for progress_done >= {kill_min}"
            cached_rows_at_kill = int(
                psql("SELECT COUNT(*) FROM engine_results WHERE engine_version = '2.239.23'")
            )
            # `docker kill` is asynchronous chaos: additional chunk(s) can commit while the
            # CLI is delivering SIGKILL. The authoritative crash checkpoint is therefore
            # the durable database state after the container is dead, not the last HTTP
            # poll that merely triggered the kill command.
            progress_done_at_kill = int(
                psql(f"SELECT progress_done FROM engine_jobs WHERE run_id = '{run_id}'")
            )
            progress_total_at_kill = int(
                psql(f"SELECT progress_total FROM engine_jobs WHERE run_id = '{run_id}'")
            )
            assert 0 < progress_done_at_kill < progress_total_at_kill
            assert progress_total_at_kill == 252
            assert cached_rows_at_kill == progress_done_at_kill

            # Start timer immediately before `docker start` to measure real restart -> resumed progress.
            t_restart = time.monotonic()
            run_cmd(["docker", "start", app_name])
            health_s = wait_app_health(client, app_name, timeout_s=60.0)
            restart_to_health_s = round(time.monotonic() - t_restart, 3)

            restart_to_resumed_progress_s: float | None = None
            resumed_progress_value: int | None = None
            job_final: dict[str, Any] = {}
            poll_deadline = time.monotonic() + 180.0
            while time.monotonic() < poll_deadline:
                try:
                    j = client.get(f"/runs/{run_id}/job", timeout=10.0).json()
                except Exception:
                    time.sleep(0.1)
                    continue
                done = int(j.get("progress_done", 0))
                if restart_to_resumed_progress_s is None and done > progress_done_at_kill:
                    restart_to_resumed_progress_s = round(time.monotonic() - t_restart, 3)
                    resumed_progress_value = done
                if j.get("status") == "COMPLETE":
                    job_final = j
                    break
                if j.get("status") == "FAILED":
                    raise AssertionError(f"Trial {trial_num}: job FAILED after restart: {j}")
                time.sleep(0.15)

            restart_to_complete_s = round(time.monotonic() - t_restart, 3)
            assert job_final.get("status") == "COMPLETE", f"Trial {trial_num}: job did not complete: {job_final}"
            assert restart_to_resumed_progress_s is not None, f"Trial {trial_num}: never observed resumed progress"
            assert restart_to_resumed_progress_s <= TARGET_RESUME_SECONDS, (
                f"Trial {trial_num}: restart->resumed progress took {restart_to_resumed_progress_s}s "
                f"(target <= {TARGET_RESUME_SECONDS}s)"
            )
            assert job_final["progress_total"] == 252
            assert job_final["progress_done"] == 252
            assert job_final["attempt"] >= 2

            # Verify zero duplicate evaluations via run_steps and Postgres engine_results count.
            r_sse = client.get(f"/runs/{run_id}/events")
            assert r_sse.status_code == 200
            events = parse_sse_events(r_sse.text)
            gen_steps = [ev for _id, ev in events if ev["step_type"] == "GENERATE_BOUNDARIES"]
            chunk_steps = [ev for _id, ev in events if ev["step_type"] == "ENGINE_CHUNK"]
            assert len(gen_steps) == 2, f"Trial {trial_num}: expected 2 GENERATE_BOUNDARIES steps, got {len(gen_steps)}"
            assert gen_steps[0]["payload"]["cached_hits"] == 0
            cached_hits_on_resume = int(gen_steps[1]["payload"]["cached_hits"])
            assert cached_hits_on_resume == cached_rows_at_kill == progress_done_at_kill, (
                f"Trial {trial_num}: mismatch cached_hits_on_resume={cached_hits_on_resume}, "
                f"cached_rows_at_kill={cached_rows_at_kill}, progress_done_at_kill={progress_done_at_kill}"
            )
            rejected_counts = [int(ev["payload"]["rejected_count"]) for ev in chunk_steps]
            assert all(count == 0 for count in rejected_counts), (
                f"Trial {trial_num}: rejected households would make evaluated-count de-duplication ambiguous: "
                f"{rejected_counts}"
            )
            total_evaluated = sum(int(ev["payload"]["evaluated"]) for ev in chunk_steps)
            assert total_evaluated == 252, (
                f"Trial {trial_num}: expected exactly 252 evaluations with zero duplicates, got {total_evaluated}"
            )

            pg_live_count = int(psql("SELECT COUNT(*) FROM engine_results WHERE engine_version = '2.239.23'"))
            assert pg_live_count == 252

            summary = client.get(f"/runs/{run_id}/household-summary").json()
            assert summary["households_tested"] == 252
            by_role = {row["role"]: row for row in summary["versions"]}
            assert by_role["current"]["households_compared"] == 252
            assert by_role["current"]["households_differing"] == 0
            assert by_role["saved_older"]["households_compared"] == 252
            assert by_role["saved_older"]["households_differing"] == 39

            trial_record = {
                "trial": trial_num,
                "run_id": run_id,
                "kill_target_min_done": kill_min,
                "kill_trigger_observed_done": before_crash_done,
                "progress_done_at_kill": progress_done_at_kill,
                "cached_rows_at_kill": cached_rows_at_kill,
                "cached_hits_on_resume": cached_hits_on_resume,
                "resumed_progress_first_seen": resumed_progress_value,
                "kill_cmd_seconds": round(kill_elapsed, 3),
                "restart_health_wait_seconds": round(health_s, 3),
                "restart_to_health_seconds": restart_to_health_s,
                "restart_to_resumed_progress_seconds": restart_to_resumed_progress_s,
                "restart_to_complete_seconds": restart_to_complete_s,
                "attempt_final": job_final["attempt"],
                "total_evaluated_across_crash": total_evaluated,
                "chunk_step_evaluated_counts": [int(ev["payload"]["evaluated"]) for ev in chunk_steps],
                "pg_live_engine_results": pg_live_count,
                "saved_older_differing": by_role["saved_older"]["households_differing"],
                "within_45s_target": restart_to_resumed_progress_s <= TARGET_RESUME_SECONDS,
            }
            results.append(trial_record)

    summary_out = {
        "git_sha": stack.git_sha,
        "initial_engine_warm_seconds": round(warm_s, 3),
        "target_resume_seconds": TARGET_RESUME_SECONDS,
        "trials": results,
    }
    print("\nWP21_CRASH_RESUME_METRICS=" + json.dumps(summary_out, indent=2))
