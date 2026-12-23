"""WP21 E2E: Spend caps ($0.25/run, $1.50/day, $10.00/global) including concurrency.

Runs against the local Docker stack (postgres:17-alpine + Flipcheck API + local fake
Anthropic stub, zero real API calls, zero spend). Verifies:
  1. Direct concurrent Postgres reserve_spend() calls across 10 parallel threads enforce
     exact atomic caps at $0.25/run, $1.50/day, and $10.00/global under advisory lock 741901.
  2. Real HTTP POST /runs hits $0.25/run cap cleanly (402 SPEND_CAP_EXCEEDED, HALTED_SPEND_CAP)
     when primary times out holding UNKNOWN_TIMEOUT on a max-size rule and fallback exceeds $0.25.
  3. Concurrent HTTP POST /runs burst (10 parallel requests) halts cleanly at $1.50/day
     with zero over-limit reservations and zero model calls for rejected requests.
  4. Concurrent HTTP POST /runs burst (10 parallel requests) halts cleanly at $10.00/global
     (with daily spend at $0.00) with zero over-limit reservations and zero rejected model calls.

Existing unit/integration coverage (not duplicated here):
  - tests/api/test_spend_and_router.py: pricing math, 80% global alert, RELEASED exclusion,
    UNKNOWN_TIMEOUT reconciliation, H11 alert failure isolation.
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from flipcheck_api.model_router import estimate_call_cost_usd  # noqa: E402
from flipcheck_api.presets import get_preset_document  # noqa: E402
from flipcheck_core.prompts import build_compile_prompt  # noqa: E402
from contracts.schemas import RunCreateRequest  # noqa: E402
from tests.e2e._stack import (  # noqa: E402
    DockerStack,
    StubResponse,
    default_r12_payload,
    psql,
    wait_engine_warm,
)


def _r12_request_dict() -> dict[str, Any]:
    doc = get_preset_document("R12")
    assert doc is not None
    req = doc.request.model_dump(mode="json")
    req["use_cached_preset"] = False
    return req


def _insert_dummy_run(dsn: str, run_id: uuid.UUID) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO runs (
                id, idempotency_key, request_hash, status, rule_text, sources_json,
                output_var_json, input_fields_json, jurisdiction, period
            )
            VALUES (%s, %s, %s, 'AWAITING_APPROVAL', 'seed', %s, %s, %s, 'MS', '2026-10')
            """,
            (run_id, f"seed-{run_id}", "a" * 64, Jsonb([]), Jsonb({}), Jsonb([])),
        )


def _insert_settled_spend(dsn: str, run_id: uuid.UUID, amount: str, *, days_ago: int = 0) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO spend_ledger (
                run_id, provider, model_id, estimated_usd, actual_usd, status,
                expires_at, created_at, settled_at
            )
            VALUES (
                %s, 'anthropic', 'claude-sonnet-5-6', %s, %s, 'SETTLED',
                NOW() - make_interval(days => %s),
                NOW() - make_interval(days => %s),
                NOW() - make_interval(days => %s)
            )
            """,
            (run_id, amount, amount, days_ago, days_ago, days_ago),
        )


def _clear_ledger_for_test(dsn: str) -> None:
    # Delete spend_ledger rows? Wait: spend_ledger trigger blocks DELETE!
    # So each spend cap test uses a fresh container? No, separate Postgres DB per test!
    raise NotImplementedError("Use separate database per spend test (spend_ledger is append-only).")


def _create_isolated_db(admin_dsn: str, db_name: str) -> str:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        conn.execute(f'CREATE DATABASE "{db_name}"')
    # Replace database path cleanly
    base = admin_dsn.rsplit("/", 1)[0]
    return f"{base}/{db_name}"


@pytest.fixture(scope="module")
def spend_stack():
    stack = DockerStack()
    stack.start_base()
    # local env disables per-IP rate limits so concurrent HTTP bursts test the spend caps directly.
    # Keep the fallback model distinct from the primary. ModelRouter de-duplicates
    # identical (provider, model) candidates, so using sonnet twice would silently
    # remove the fallback and make this test vacuous.
    app_name, base_url = stack.start_app(
        "spend",
        flipcheck_env="local",
        seed_historical_cache=False,
        fallback_model="claude-haiku-5-5",
        extra_env={"LLM_TIMEOUT_SECONDS": "1.0"},
    )
    with httpx.Client(base_url=base_url, timeout=60.0) as client:
        wait_engine_warm(client, timeout_s=120.0)
    try:
        yield stack, app_name, base_url
    finally:
        stack.stop_all()


def _estimate_r12_sonnet(req_dict: dict[str, Any]) -> Decimal:
    req = RunCreateRequest.model_validate(req_dict)
    sys_p, usr_p = build_compile_prompt(req)
    return estimate_call_cost_usd("anthropic", "claude-sonnet-5-6", sys_p, usr_p)


def test_concurrent_reserve_spend_sql_caps(spend_stack) -> None:
    """10 concurrent READ COMMITTED reserve_spend calls enforce exact $0.25, $1.50, and $10.00 ceilings."""
    stack, _app_name, _base_url = spend_stack
    migration_sql = (REPO_ROOT / "db" / "migrations" / "001_init.sql").read_text(encoding="utf-8")

    # Helper to run 10 concurrent reservations of $0.05 each in an isolated DB.
    def _run_cap_scenario(db_name: str, *, same_run: bool, seed_amount: str | None, seed_days_ago: int) -> dict[str, Any]:
        dsn = _create_isolated_db(stack.pg_dsn, db_name)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(migration_sql)
        if seed_amount is not None:
            seed_run = uuid.uuid4()
            _insert_dummy_run(dsn, seed_run)
            _insert_settled_spend(dsn, seed_run, seed_amount, days_ago=seed_days_ago)

        shared_run = uuid.uuid4()
        if same_run:
            _insert_dummy_run(dsn, shared_run)
            run_ids = [shared_run] * 10
        else:
            run_ids = [uuid.uuid4() for _ in range(10)]
            for rid in run_ids:
                _insert_dummy_run(dsn, rid)

        def _worker(rid: uuid.UUID) -> tuple[int | None, str | None]:
            with psycopg.connect(dsn, autocommit=False) as conn:
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                row = conn.execute(
                    "SELECT reservation_id, rejection_reason FROM reserve_spend(%s, 'anthropic', 'claude-sonnet-5-6', 0.050000, 0.25, 1.50, 10.00, 120)",
                    (rid,),
                ).fetchone()
                conn.commit()
                return row[0], row[1]

        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(_worker, run_ids))

        with psycopg.connect(dsn, autocommit=True) as conn:
            total = Decimal(
                str(
                    conn.execute(
                        "SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) FROM spend_ledger "
                        "WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')"
                    ).fetchone()[0]
                )
            )
        accepted = sum(1 for rid, reason in outcomes if rid is not None and reason is None)
        reasons = [reason for rid, reason in outcomes if reason is not None]
        return {"accepted": accepted, "rejected": len(reasons), "reasons": reasons, "total_usd": str(total)}

    run_cap = _run_cap_scenario("wp21_cap_run", same_run=True, seed_amount=None, seed_days_ago=0)
    assert run_cap["accepted"] == 5
    assert run_cap["rejected"] == 5
    assert set(run_cap["reasons"]) == {"RUN_CAP_EXCEEDED"}
    assert Decimal(run_cap["total_usd"]) == Decimal("0.250000")

    day_cap = _run_cap_scenario("wp21_cap_day", same_run=False, seed_amount="1.350000", seed_days_ago=0)
    assert day_cap["accepted"] == 3
    assert day_cap["rejected"] == 7
    assert set(day_cap["reasons"]) == {"DAILY_CAP_EXCEEDED"}
    assert Decimal(day_cap["total_usd"]) == Decimal("1.500000")

    global_cap = _run_cap_scenario("wp21_cap_global", same_run=False, seed_amount="9.850000", seed_days_ago=3)
    assert global_cap["accepted"] == 3
    assert global_cap["rejected"] == 7
    assert set(global_cap["reasons"]) == {"GLOBAL_CAP_EXCEEDED"}
    assert Decimal(global_cap["total_usd"]) == Decimal("10.000000")

    print("\nWP21_SQL_CONCURRENT_CAPS=" + json.dumps({"run": run_cap, "day": day_cap, "global": global_cap}, indent=2))


def test_http_run_daily_and_global_caps_concurrent(spend_stack) -> None:
    """Real HTTP POST /runs hits $0.25/run, $1.50/day (concurrent), and $10.00/global (concurrent)."""
    stack, _app_name, base_url = spend_stack
    r12_req = _r12_request_dict()
    est_r12 = _estimate_r12_sonnet(r12_req)
    print(f"\nEstimated single R12 reservation (claude-sonnet-5-6): ${est_r12}")
    assert est_r12 > Decimal("0.01")

    # 1. $0.25/run cap via real HTTP POST /runs on a max-size rule:
    #    primary drops connection after request (UNKNOWN_TIMEOUT ~$0.15+), fallback hits RUN_CAP_EXCEEDED.
    big_req = _r12_request_dict()
    # Max-size rule text plus nearly max-size aggregate source text makes the
    # conservative sonnet reservation fit under $0.25, while the distinct haiku
    # fallback estimate pushes the same run over the cap. Padding one input-field
    # definition is valid contract metadata and provides the final few hundred
    # conservative prompt bytes needed for that ordering.
    big_req["rule_text"] = "R" * 25600
    big_req["sources"][0]["text"] = "S" * 24000
    big_req["input_fields"][0]["definition"] = "D" * 1000
    est_big = _estimate_r12_sonnet(big_req)
    big_model = RunCreateRequest.model_validate(big_req)
    big_sys, big_usr = build_compile_prompt(big_model)
    est_big_fallback = estimate_call_cost_usd("anthropic", "claude-haiku-5-5", big_sys, big_usr)
    assert Decimal("0.20") < est_big <= Decimal("0.25"), f"Primary estimate outside (0.20, 0.25]: {est_big}"
    assert est_big + est_big_fallback > Decimal("0.25"), (
        f"Primary+fallback estimates do not cross run cap: {est_big}+{est_big_fallback}"
    )

    stack.stub.reset()
    stack.stub.handler = lambda _b, _h, _i: StubResponse(drop_connection=True)
    with httpx.Client(base_url=base_url, timeout=60.0) as client:
        r_run_cap = client.post(
            "/runs",
            json=big_req,
            headers={"Idempotency-Key": f"wp21-runcap-{uuid.uuid4().hex[:8]}"},
        )
    assert r_run_cap.status_code == 402, r_run_cap.text
    assert r_run_cap.json()["code"] == "SPEND_CAP_EXCEEDED"
    assert r_run_cap.json()["details"]["reason"] == "RUN_CAP_EXCEEDED"
    run_cap_stub_calls = len(stack.stub.requests)
    assert run_cap_stub_calls == 1  # fallback never called the model!
    halted_run_id = psql("SELECT id FROM runs WHERE idempotency_key LIKE 'wp21-runcap-%' ORDER BY created_at DESC LIMIT 1")
    halted_status = psql(f"SELECT status FROM runs WHERE id = '{halted_run_id}'")
    assert halted_status == "HALTED_SPEND_CAP"

    # 2. $1.50/day cap under 10 concurrent HTTP POST /runs requests.
    #    Use a fresh app container on a clean database so prior ledger rows don't interfere.
    day_db_dsn = _create_isolated_db(stack.pg_dsn, "wp21_http_day")
    day_migration = (REPO_ROOT / "db" / "migrations" / "001_init.sql").read_text(encoding="utf-8")
    with psycopg.connect(day_db_dsn, autocommit=True) as conn:
        conn.execute(day_migration)
    # Leave headroom for EXACTLY 2 reservations of est_r12 (plus small margin < 3 * est_r12).
    # Note: after each call settles at actual (~$0.006), subsequent calls see actual not estimate,
    # so delay stub 3s so ALL 10 concurrent requests race against RESERVED headroom!
    allow_n = 2
    headroom = est_r12 * Decimal(allow_n) + Decimal("0.001000")
    seed_day_amt = (Decimal("1.500000") - headroom).quantize(Decimal("0.000001"))
    seed_day_run = uuid.uuid4()
    _insert_dummy_run(day_db_dsn, seed_day_run)
    _insert_settled_spend(day_db_dsn, seed_day_run, str(seed_day_amt), days_ago=0)

    _day_name, day_url = stack.start_app(
        "spend-day",
        flipcheck_env="local",
        seed_historical_cache=False,
        extra_env={"DATABASE_URL": "postgresql://postgres:postgres@zyx-wp21-pg:5432/wp21_http_day"},
    )
    with httpx.Client(base_url=day_url, timeout=60.0) as day_client:
        wait_engine_warm(day_client, timeout_s=120.0)
    stack.stub.reset()
    stack.stub.handler = lambda _b, _h, _i: StubResponse(payload=default_r12_payload(), delay_s=3.0)

    burst_barrier = threading.Barrier(10)

    def _post_run(url: str, key: str) -> tuple[int, dict[str, Any]]:
        # Release all ten client threads together; the 3-second stub delay then keeps
        # every accepted reservation in RESERVED state while the others race the SQL cap.
        burst_barrier.wait()
        with httpx.Client(base_url=url, timeout=60.0) as c:
            resp = c.post("/runs", json=r12_req, headers={"Idempotency-Key": key})
            return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=10) as pool:
        day_results = list(
            pool.map(lambda i: _post_run(day_url, f"wp21-http-day-{i}-{uuid.uuid4().hex[:6]}"), range(10))
        )

    day_201 = [b for s, b in day_results if s == 201]
    day_402 = [b for s, b in day_results if s == 402]
    assert len(day_201) + len(day_402) == 10, day_results
    assert len(day_201) == allow_n, f"Expected {allow_n} accepted, got {len(day_201)} (402={len(day_402)})"
    assert all(b["code"] == "SPEND_CAP_EXCEEDED" and b["details"]["reason"] == "DAILY_CAP_EXCEEDED" for b in day_402)
    day_stub_calls = len(stack.stub.requests)
    assert day_stub_calls == allow_n  # zero rejected requests reached the model!

    with psycopg.connect(day_db_dsn, autocommit=True) as conn:
        day_total = Decimal(
            str(
                conn.execute(
                    "SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) FROM spend_ledger "
                    "WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')"
                ).fetchone()[0]
            )
        )
        day_halted_cnt = conn.execute("SELECT COUNT(*) FROM runs WHERE status = 'HALTED_SPEND_CAP'").fetchone()[0]
    assert day_total <= Decimal("1.500000")
    assert day_halted_cnt == 10 - allow_n

    # 3. $10.00/global cap under 10 concurrent HTTP POST /runs requests (daily spend = $0.00).
    glob_db_dsn = _create_isolated_db(stack.pg_dsn, "wp21_http_global")
    with psycopg.connect(glob_db_dsn, autocommit=True) as conn:
        conn.execute(day_migration)
    seed_glob_amt = (Decimal("10.000000") - headroom).quantize(Decimal("0.000001"))
    seed_glob_run = uuid.uuid4()
    _insert_dummy_run(glob_db_dsn, seed_glob_run)
    _insert_settled_spend(glob_db_dsn, seed_glob_run, str(seed_glob_amt), days_ago=3)

    _glob_name, glob_url = stack.start_app(
        "spend-global",
        flipcheck_env="local",
        seed_historical_cache=False,
        extra_env={"DATABASE_URL": "postgresql://postgres:postgres@zyx-wp21-pg:5432/wp21_http_global"},
    )
    with httpx.Client(base_url=glob_url, timeout=60.0) as glob_client:
        wait_engine_warm(glob_client, timeout_s=120.0)
    stack.stub.reset()
    stack.stub.handler = lambda _b, _h, _i: StubResponse(payload=default_r12_payload(), delay_s=3.0)

    with ThreadPoolExecutor(max_workers=10) as pool:
        glob_results = list(
            pool.map(lambda i: _post_run(glob_url, f"wp21-http-glob-{i}-{uuid.uuid4().hex[:6]}"), range(10))
        )

    glob_201 = [b for s, b in glob_results if s == 201]
    glob_402 = [b for s, b in glob_results if s == 402]
    assert len(glob_201) + len(glob_402) == 10, glob_results
    assert len(glob_201) == allow_n, f"Expected {allow_n} accepted, got {len(glob_201)} (402={len(glob_402)})"
    assert all(b["code"] == "SPEND_CAP_EXCEEDED" and b["details"]["reason"] == "GLOBAL_CAP_EXCEEDED" for b in glob_402)
    glob_stub_calls = len(stack.stub.requests)
    assert glob_stub_calls == allow_n

    with psycopg.connect(glob_db_dsn, autocommit=True) as conn:
        glob_total = Decimal(
            str(
                conn.execute(
                    "SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) FROM spend_ledger "
                    "WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')"
                ).fetchone()[0]
            )
        )
        glob_halted_cnt = conn.execute("SELECT COUNT(*) FROM runs WHERE status = 'HALTED_SPEND_CAP'").fetchone()[0]
    assert glob_total <= Decimal("10.000000")
    assert glob_halted_cnt == 10 - allow_n

    print(
        "\nWP21_HTTP_SPEND_CAPS="
        + json.dumps(
            {
                "r12_estimated_usd": str(est_r12),
                "run_cap": {
                    "sized_est_usd": str(est_big),
                    "fallback_est_usd": str(est_big_fallback),
                    "http_status": r_run_cap.status_code,
                    "reason": r_run_cap.json()["details"]["reason"],
                    "db_status": halted_status,
                    "stub_calls": run_cap_stub_calls,
                },
                "day_cap_concurrent_10": {
                    "seeded_today_usd": str(seed_day_amt),
                    "accepted_201": len(day_201),
                    "halted_402": len(day_402),
                    "stub_calls": day_stub_calls,
                    "db_total_usd": str(day_total),
                    "db_halted_runs": day_halted_cnt,
                },
                "global_cap_concurrent_10": {
                    "seeded_3d_ago_usd": str(seed_glob_amt),
                    "accepted_201": len(glob_201),
                    "halted_402": len(glob_402),
                    "stub_calls": glob_stub_calls,
                    "db_total_usd": str(glob_total),
                    "db_halted_runs": glob_halted_cnt,
                },
            },
            indent=2,
        )
    )
