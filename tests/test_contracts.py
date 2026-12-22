"""Frozen contract, approval-hash, OpenAPI, and PostgreSQL concurrency tests (WP14b).

PostgreSQL tests run against TEST_DATABASE_URL when set (e.g. a local ephemeral
PostgreSQL container); otherwise they skip cleanly and explain why.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from contracts.schemas import (  # noqa: E402
    ALLOWED_ENGINE_VERSIONS,
    CONTRACT_SCHEMA_VERSION,
    DAILY_SPEND_CAP_USD,
    GLOBAL_SPEND_CAP_USD,
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_RULE_JSON_BYTES,
    MAX_RULE_TEXT_BYTES,
    RUN_SPEND_CAP_USD,
    ApprovalRequest,
    ClauseSpec,
    ClauseType,
    CompilationPayload,
    DataOrigin,
    EngineJobRequest,
    ExportBundle,
    FindingRow,
    InputFieldSpec,
    OutputVariableSpec,
    OutputVarType,
    ReviewLabel,
    RevisionCreateRequest,
    RunCreateRequest,
    SourceExcerpt,
    SourceOfferResponse,
    compute_approval_hash,
    compute_request_hash,
    compute_sources_sha256,
    validate_ast_bounds,
)


def _sample_source() -> dict:
    return {
        "citation": "Mississippi CCPP Policy Manual, rule 5.1(2)",
        "url": "https://www.mdhs.ms.gov/wp-content/uploads/2026/01/CCPP-Policy-Manual_Final_1142025.pdf",
        "accessed": "2026-12-22",
        "text": "Reside with a family whose income does not exceed 85% of the State Median Income.",
    }


def _sample_output() -> dict:
    return {
        "name": "ms_ccpp_income_eligible",
        "entity": "spm_unit",
        "type": "bool",
        "definition": "Eligible for Mississippi CCPP based on income",
    }


def _sample_fields() -> list[dict]:
    return [
        {
            "name": "ms_ccpp_countable_income",
            "entity": "spm_unit",
            "type": "float",
            "unit": "USD/month",
            "definition": "Mississippi CCPP countable income",
        },
        {
            "name": "state_code",
            "entity": "household",
            "type": "enum",
            "unit": "none",
            "definition": "State code",
        },
    ]


def _sample_clauses() -> list[dict]:
    return [
        {
            "id": "C1",
            "type": "threshold",
            "quote": "income does not exceed 85% of the State Median Income",
            "fields": ["ms_ccpp_countable_income"],
        }
    ]


def _sample_rule() -> list:
    return ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 52034.45, 12]], True, False]


# ---------------------------------------------------------------------------
# 1. Pydantic schemas, AST bounds & URL validation
# ---------------------------------------------------------------------------


def test_run_create_request_and_bounds():
    req = RunCreateRequest(
        case_id="R12",
        rule_text="Sample rule text",
        sources=[_sample_source()],
        output_variable=_sample_output(),
        input_fields=_sample_fields(),
        jurisdiction="MS",
        period="2026-10",
    )
    assert len(compute_request_hash(req)) == 64

    oversized = "x" * (MAX_RULE_TEXT_BYTES + 1)
    with pytest.raises(ValidationError, match="MAX_RULE_TEXT_BYTES|25600"):
        RunCreateRequest(
            case_id="R12",
            rule_text=oversized,
            sources=[_sample_source()],
            output_variable=_sample_output(),
            input_fields=_sample_fields(),
            jurisdiction="MS",
            period="2026-10",
        )


@pytest.mark.parametrize("bad_url", ["javascript:alert(1)", "data:text/html,hi", "file:fixture.txt", "ftp://example.com/a", "not-a-url"])
def test_source_url_rejects_unsafe_schemes(bad_url: str):
    src = _sample_source()
    src["url"] = bad_url
    with pytest.raises(ValidationError, match="http://"):
        SourceExcerpt.model_validate(src)


def test_ast_bounds_reject_depth_width_bytes_and_unknown_ops():
    # Deep nesting > MAX_AST_DEPTH (32)
    deep = ["var", "x"]
    for _ in range(MAX_AST_DEPTH + 2):
        deep = ["not", deep]
    with pytest.raises(ValueError, match="depth"):
        validate_ast_bounds(deep)

    # Shallow but > MAX_AST_NODES (256)
    wide = ["add"] + [1] * (MAX_AST_NODES + 5)
    with pytest.raises(ValueError, match="node count"):
        validate_ast_bounds(wide)

    # Exceeds MAX_RULE_JSON_BYTES (16384)
    huge_literal = ["eq", ["var", "x"], "a" * (MAX_RULE_JSON_BYTES + 100)]
    with pytest.raises(ValueError, match="bytes"):
        validate_ast_bounds(huge_literal)

    # Disallowed operator
    with pytest.raises(ValueError, match="unsupported AST operator"):
        validate_ast_bounds(["eval", "os.system('id')"])

    # Enforced through CompilationPayload and RevisionCreateRequest
    with pytest.raises(ValidationError, match="unsupported AST operator"):
        CompilationPayload(clauses=_sample_clauses(), rule=["__import__", "os"])
    with pytest.raises(ValidationError, match="node count"):
        RevisionCreateRequest(base_compilation_id="c1", clauses=_sample_clauses(), rule=wide)


def test_engine_job_request_version_allowlist():
    req = EngineJobRequest(
        run_id="r1",
        approval_hash="a" * 64,
        engine_version="2.239.23",
        period="2026-10",
        output_variable=_sample_output(),
        input_fields=_sample_fields(),
        households=[{"id": "h1", "inputs": {"state_code": "MS"}}],
    )
    assert req.engine_version in ALLOWED_ENGINE_VERSIONS

    with pytest.raises(ValidationError, match="allowlist"):
        EngineJobRequest(
            run_id="r1",
            approval_hash="a" * 64,
            engine_version="2.0.0",
            period="2026-10",
            output_variable=_sample_output(),
            input_fields=_sample_fields(),
            households=[{"id": "h1", "inputs": {"state_code": "MS"}}],
        )


def test_approval_request_requires_state_code():
    with pytest.raises(ValidationError, match="state_code"):
        ApprovalRequest(
            compilation_id="c1",
            approval_hash="b" * 64,
            approved_clauses=_sample_clauses(),
            context_defaults={},
        )


# ---------------------------------------------------------------------------
# 2. Approval hash canonicalization & sensitivity
# ---------------------------------------------------------------------------


def test_approval_hash_canonical_and_sensitive_to_every_target_field():
    src_hash = compute_sources_sha256([_sample_source()])
    base_kwargs = {
        "compilation_id": "comp-1",
        "clauses": _sample_clauses(),
        "rule_ast": _sample_rule(),
        "context_defaults": {"state_code": "MS", "household_shape": "single_unit"},
        "output_variable": _sample_output(),
        "period": "2026-10",
        "jurisdiction": "MS",
        "sources_sha256": src_hash,
    }
    base_hash = compute_approval_hash(**base_kwargs)
    assert len(base_hash) == 64

    # Reordered context_defaults keys must yield identical hash
    reordered = {
        **base_kwargs,
        "context_defaults": {"household_shape": "single_unit", "state_code": "MS"},
    }
    assert compute_approval_hash(**reordered) == base_hash

    # Changing ANY target field must invalidate the hash
    mutations = [
        {"compilation_id": "comp-2"},
        {"clauses": [{**_sample_clauses()[0], "quote": "85% of the State Median Income"}]},
        {"rule_ast": ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 52035.45, 12]], True, False]},
        {"context_defaults": {"state_code": "NJ", "household_shape": "single_unit"}},
        {"output_variable": {**_sample_output(), "name": "other_var"}},
        {"output_variable": {**_sample_output(), "type": "float"}},
        {"period": "2025-10"},
        {"jurisdiction": "NJ"},
        {"sources_sha256": compute_sources_sha256([{**_sample_source(), "text": "Changed statute text."}])},
        {"schema_version": "2026-12-23.v2"},
    ]
    for patch in mutations:
        mutated_hash = compute_approval_hash(**{**base_kwargs, **patch})
        assert mutated_hash != base_hash, f"approval_hash failed to change for {patch}"


# ---------------------------------------------------------------------------
# 3. OpenAPI contract consistency
# ---------------------------------------------------------------------------


def _collect_refs(node: object, refs: set[str]) -> None:
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str):
            refs.add(node["$ref"])
        for val in node.values():
            _collect_refs(val, refs)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, refs)


def test_openapi_json_matches_frozen_contracts():
    openapi_path = REPO_ROOT / "contracts" / "openapi.json"
    spec = json.loads(openapi_path.read_text(encoding="utf-8"))

    assert spec["openapi"].startswith("3.1")
    assert spec["info"]["version"] == CONTRACT_SCHEMA_VERSION

    expected_paths = {
        "/health",
        "/api/source",
        "/runs",
        "/runs/{run_id}",
        "/runs/{run_id}/events",
        "/runs/{run_id}/revisions",
        "/runs/{run_id}/approve",
        "/runs/{run_id}/execute",
        "/runs/{run_id}/findings",
        "/runs/{run_id}/export",
    }
    assert expected_paths <= set(spec["paths"])

    # Verify required headers & status codes
    post_runs = spec["paths"]["/runs"]["post"]
    header_names = {p["name"] for p in post_runs.get("parameters", []) if p.get("in") == "header"}
    assert "Idempotency-Key" in header_names
    assert {"201", "402", "409", "429"} <= set(post_runs["responses"])

    stream_events = spec["paths"]["/runs/{run_id}/events"]["get"]
    stream_headers = {p["name"] for p in stream_events.get("parameters", []) if p.get("in") == "header"}
    assert "Last-Event-ID" in stream_headers

    for path_item in spec["paths"].values():
        for op in path_item.values():
            if not isinstance(op, dict) or "responses" not in op:
                continue
            ok_codes = [c for c in op["responses"] if c.startswith("2")]
            assert ok_codes, f"missing 2xx response in {op}"
            for code in ok_codes:
                assert "X-AGPL-Source" in op["responses"][code].get("headers", {})

    # No dangling $ref targets
    schemas = spec["components"]["schemas"]
    refs: set[str] = set()
    _collect_refs(spec, refs)
    for ref in refs:
        assert ref.startswith("#/components/schemas/"), f"unexpected ref {ref}"
        name = ref.split("/")[-1]
        assert name in schemas, f"dangling schema ref {name}"


# ---------------------------------------------------------------------------
# 4. PostgreSQL DDL, engine_results PK, constraints & concurrent spend cap
# ---------------------------------------------------------------------------


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


async def _setup_pg_conn():
    import asyncpg

    conn = await asyncpg.connect(TEST_DATABASE_URL)
    ddl = (REPO_ROOT / "db" / "migrations" / "001_init.sql").read_text(encoding="utf-8")
    # Run inside a clean test schema or drop/recreate tables in test DB
    await conn.execute(
        "DROP FUNCTION IF EXISTS reserve_spend(UUID, TEXT, TEXT, NUMERIC, NUMERIC, NUMERIC, NUMERIC, INTEGER);"
        "DROP TABLE IF EXISTS spend_ledger, findings, engine_results, engine_jobs, households, approvals, compilations, run_steps, runs CASCADE;"
    )
    await conn.execute(ddl)
    return conn


@pytest.mark.asyncio
async def test_postgres_engine_results_pk_and_constraints():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set; PostgreSQL runtime not available")

    import asyncpg

    conn = await _setup_pg_conn()
    try:
        fp = "c" * 64
        await conn.execute(
            "INSERT INTO households (fingerprint, inputs_json) VALUES ($1, $2::jsonb)",
            fp,
            json.dumps({"age": 30, "state_code": "MS"}),
        )

        # Same household_fingerprint across different variables, periods, and versions must coexist
        rows = [
            ("2.239.23", "2026-10", "ms_ccpp_income_eligible", fp, "ok", "true", "LIVE_ENGINE"),
            ("2.239.23", "2025-10", "ms_ccpp_income_eligible", fp, "ok", "false", "LIVE_ENGINE"),
            ("2.239.23", "2026-10", "snap", fp, "ok", "250.0", "LIVE_ENGINE"),
            ("2.239.12", "2026-10", "ms_ccpp_income_eligible", fp, "ok", "false", "SEEDED_HISTORICAL_CACHE"),
        ]
        for row in rows:
            await conn.execute(
                """
                INSERT INTO engine_results (
                    engine_version, period, output_var_name, household_fingerprint,
                    status, output_json, data_origin
                ) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
                """,
                *row,
            )

        count = await conn.fetchval("SELECT COUNT(*) FROM engine_results WHERE household_fingerprint = $1", fp)
        assert count == 4

        # Duplicate full composite PK must fail
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                """
                INSERT INTO engine_results (
                    engine_version, period, output_var_name, household_fingerprint,
                    status, output_json, data_origin
                ) VALUES ('2.239.23', '2026-10', 'ms_ccpp_income_eligible', $1, 'ok', 'true'::jsonb, 'LIVE_ENGINE')
                """,
                fp,
            )

        # Disallowed engine_version must fail CHECK constraint
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                """
                INSERT INTO engine_results (
                    engine_version, period, output_var_name, household_fingerprint,
                    status, output_json, data_origin
                ) VALUES ('9.9.9', '2026-10', 'snap', $1, 'ok', '0'::jsonb, 'LIVE_ENGINE')
                """,
                fp,
            )

        # Verify engine_jobs UNIQUE(run_id, approval_hash, engine_version)
        run_id = uuid.uuid4()
        await conn.execute(
            """
            INSERT INTO runs (
                id, idempotency_key, request_hash, status, rule_text,
                sources_json, sources_sha256, output_var_json, input_fields_json,
                jurisdiction, period
            ) VALUES ($1, 'k1', $2, 'QUEUED_ENGINE', 'text', '[]'::jsonb, $3, '{}'::jsonb, '[]'::jsonb, 'MS', '2026-10')
            """,
            run_id,
            "d" * 64,
            "e" * 64,
        )
        ahash = "f" * 64
        await conn.execute(
            "INSERT INTO engine_jobs (id, run_id, approval_hash, engine_version, status) VALUES ($1, $2, $3, '2.239.23', 'QUEUED')",
            uuid.uuid4(),
            run_id,
            ahash,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO engine_jobs (id, run_id, approval_hash, engine_version, status) VALUES ($1, $2, $3, '2.239.23', 'QUEUED')",
                uuid.uuid4(),
                run_id,
                ahash,
            )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_postgres_concurrent_spend_cap_and_released_exclusion():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set; PostgreSQL runtime not available")

    import asyncpg

    conn = await _setup_pg_conn()
    run_ids = [uuid.uuid4() for _ in range(6)]
    try:
        for idx, rid in enumerate(run_ids):
            await conn.execute(
                """
                INSERT INTO runs (
                    id, idempotency_key, request_hash, status, rule_text,
                    sources_json, sources_sha256, output_var_json, input_fields_json,
                    jurisdiction, period
                ) VALUES ($1, $2, $3, 'DRAFTING', 'text', '[]'::jsonb, $4, '{}'::jsonb, '[]'::jsonb, 'MS', '2026-10')
                """,
                rid,
                f"idem-{idx}",
                "a" * 64,
                "b" * 64,
            )
    finally:
        await conn.close()

    pool = await asyncpg.create_pool(TEST_DATABASE_URL, min_size=4, max_size=20)
    try:
        # 1) 20 concurrent reservations of $0.05 on run_ids[0] with RUN_SPEND_CAP_USD ($0.25)
        async def try_reserve(rid: uuid.UUID, est: Decimal, run_cap: Decimal, daily_cap: Decimal, global_cap: Decimal):
            async with pool.acquire() as c:
                async with c.transaction():
                    row = await c.fetchrow(
                        "SELECT * FROM reserve_spend($1, 'anthropic', 'claude-sonnet-5-6', $2, $3, $4, $5, 120)",
                        rid,
                        est,
                        run_cap,
                        daily_cap,
                        global_cap,
                    )
                    return dict(row)

        results = await asyncio.gather(
            *[
                try_reserve(run_ids[0], Decimal("0.05"), RUN_SPEND_CAP_USD, DAILY_SPEND_CAP_USD, GLOBAL_SPEND_CAP_USD)
                for _ in range(20)
            ]
        )
        accepted = [r for r in results if r["reservation_id"] is not None]
        rejected = [r for r in results if r["reservation_id"] is None]
        assert len(accepted) == 5
        assert len(rejected) == 15
        assert all(r["rejection_reason"] == "RUN_CAP_EXCEEDED" for r in rejected)

        # 2) Release 2 reservations and settle 1 at $0.02 -> freed capacity = $0.13
        async with pool.acquire() as c:
            await c.execute(
                "UPDATE spend_ledger SET status = 'RELEASED' WHERE id = ANY($1::bigint[])",
                [accepted[0]["reservation_id"], accepted[1]["reservation_id"]],
            )
            await c.execute(
                "UPDATE spend_ledger SET status = 'SETTLED', actual_usd = 0.02 WHERE id = $1",
                accepted[2]["reservation_id"],
            )
            # Mark 1 as UNKNOWN_TIMEOUT -> must STILL count conservatively ($0.05)
            await c.execute(
                "UPDATE spend_ledger SET status = 'UNKNOWN_TIMEOUT' WHERE id = $1",
                accepted[3]["reservation_id"],
            )
            # Remaining active total for run_ids[0]: 0.02 (settled) + 0.05 (timeout) + 0.05 (reserved) = $0.12
            active_sum = await c.fetchval(
                "SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) FROM spend_ledger WHERE run_id = $1 AND status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')",
                run_ids[0],
            )
            assert active_sum == Decimal("0.120000")

        # 3) Concurrent reservations across remaining runs against a tight daily/global cap ($0.30)
        # Current active global sum is $0.12, so at most 3 more $0.06 reservations ($0.18) fit under $0.30
        multi_results = await asyncio.gather(
            *[
                try_reserve(run_ids[(i % 5) + 1], Decimal("0.06"), RUN_SPEND_CAP_USD, Decimal("0.30"), GLOBAL_SPEND_CAP_USD)
                for i in range(12)
            ]
        )
        multi_accepted = [r for r in multi_results if r["reservation_id"] is not None]
        multi_rejected = [r for r in multi_results if r["reservation_id"] is None]
        assert len(multi_accepted) == 3
        assert len(multi_rejected) == 9
        assert all(r["rejection_reason"] == "DAILY_CAP_EXCEEDED" for r in multi_rejected)

        async with pool.acquire() as c:
            final_global = await c.fetchval(
                "SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) FROM spend_ledger WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')"
            )
            assert final_global == Decimal("0.300000")
    finally:
        await pool.close()
