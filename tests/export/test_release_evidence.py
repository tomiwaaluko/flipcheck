"""Release evidence checks with synthetic engine outputs and local Postgres."""

from __future__ import annotations

import asyncio
import io
import json
import math
import subprocess
import sys
import zipfile
from collections import Counter
from contextlib import asynccontextmanager
from itertools import permutations

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from contracts.schemas import (
    LIVE_ENGINE_VERSION,
    EngineVariablesResponse,
    PresetResponse,
    canonical_json,
    compute_approval_hash,
    compute_household_fingerprint,
    sha256_canonical,
)
from flipcheck_api.db import append_run_step
from flipcheck_api.exporter import BUNDLE_JSON_NAME, BUNDLE_TEST_NAME, HOUSEHOLDS_JSON_NAME, static_test_bytes
from flipcheck_api.ports import LazyCoreAdapter, OptionalPresetAdapter
from flipcheck_api.presets import get_preset_document
from flipcheck_api.reaper import LeaseReaper
from flipcheck_api.static_bundle import test_flipcheck_bundle as offline
from flipcheck_api.worker import EngineWorker
from flipcheck_core.checker import quote_matches_sources
from flipcheck_core.expr import compile_expression
from scripts.seed_cache import seed_historical_cache
from tests.api.conftest import (
    CLAUSES,
    FIELDS,
    OUTPUT,
    FakeCore,
    FakeEngine,
    FakeEngineVariables,
    FakeHouseholdResult,
    FakePresets,
    build_test_app,
    db,
    make_anthropic_transport,
    make_run_request_dict,
    require_local_db_url,
)

HISTORICAL_VERSION = "2.239.12"
INCOME = "ms_ccpp_countable_income"


@asynccontextmanager
async def _client(db, core, engine):
    app = build_test_app(db, core=core, engine=engine)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _create_approved_and_queued(client, key, *, request=None, include_hist=False):
    response = await client.post(
        "/runs", json=request or make_run_request_dict(), headers={"Idempotency-Key": key}
    )
    assert response.status_code == 201, response.text
    run_id = response.json()["id"]
    approval = {
        "compilation_id": response.json()["active_compilation_id"], "context_defaults": {"state_code": "MS"},
    }
    response = await client.post(f"/runs/{run_id}/approval-preview", json=approval)
    assert response.status_code == 200, response.text
    approval_hash = response.json()["approval_hash"]
    response = await client.post(f"/runs/{run_id}/approve", json={**approval, "approval_hash": approval_hash})
    assert response.status_code == 200, response.text
    response = await client.post(f"/runs/{run_id}/execute", json={
        "approval_hash": approval_hash, "include_seeded_historical": include_hist,
    })
    assert response.status_code == 202, response.text
    return run_id, approval_hash, response.json()["job_id"]


async def _complete_job(db, core, engine, worker_id):
    worker = EngineWorker(
        db, core=core, engine=engine, presets=FakePresets(),
        reaper=LeaseReaper(db, instance_id=worker_id), instance_id=worker_id,
    )
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()


async def _export(client, run_id, extraction=None):
    response = await client.get(f"/runs/{run_id}/export.zip")
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        if extraction is not None:
            assert archive.read(BUNDLE_TEST_NAME) == static_test_bytes()
            for name in (BUNDLE_JSON_NAME, HOUSEHOLDS_JSON_NAME, BUNDLE_TEST_NAME):
                (extraction / name).write_bytes(archive.read(name))
        return tuple(
            json.loads(archive.read(name)) for name in (BUNDLE_JSON_NAME, HOUSEHOLDS_JSON_NAME)
        )


def _current_answer(households, household_id):
    row = next(row for row in households["households"] if row["id"] == household_id)
    return next(result["engine_answer"] for result in row["results"] if result["role"] == "current")


@pytest.mark.asyncio
async def test_completed_export_does_not_gain_observations_after_restart(db):
    core = FakeCore(household_count=4)
    rejected = FakeEngine(reject_ids={"hh-3"})
    accepting = FakeEngine()
    async with _client(db, core, rejected) as client:
        first_run, approval_hash, first_job = await _create_approved_and_queued(client, "evidence-first")
        await _complete_job(db, core, rejected, "evidence-rejecting")
        first_bundle, first_households = await _export(client, first_run)
        assert first_bundle["approval_hash"] == approval_hash
        assert first_households["versions"][0]["households_compared"] == 3
        assert _current_answer(first_households, "hh-3") is None

        second_run, _, second_job = await _create_approved_and_queued(client, "evidence-second")
        assert (first_run != second_run) and (first_job != second_job)
        await _complete_job(db, core, accepting, "evidence-accepting")
        assert accepting.calls == [["hh-3"]]
        _, second_households = await _export(client, second_run)
        assert second_households["versions"][0]["households_compared"] == 4
        assert _current_answer(second_households, "hh-3") is False

        warm_bundle, warm_households = await _export(client, first_run)

    restarted_engine = FakeEngine()
    async with _client(db, FakeCore(household_count=4), restarted_engine) as restarted_client:
        cold_bundle, cold_households = await _export(restarted_client, first_run)
    assert restarted_engine.calls == []

    # Download time is not a run observation.
    for bundle in (first_bundle, warm_bundle, cold_bundle):
        bundle.pop("exported_at")
    assert warm_bundle == cold_bundle == first_bundle
    assert warm_households == first_households, "same-instance export changed after the cache fill"
    assert cold_households == first_households, "fresh-instance export changed after the cache fill"


async def _complete_payloads(db, run_id):
    async with db.connection() as conn:
        rows = await (await conn.execute(
            "SELECT payload_json FROM run_steps WHERE run_id = %s AND step_type = 'COMPLETE'", (run_id,)
        )).fetchall()
    return [row["payload_json"] for row in rows]


async def _rewrite_complete_payload(db, run_id, payload):
    """Simulate database corruption by bypassing the append-only trigger."""
    async with db.transaction() as conn:
        await conn.execute("ALTER TABLE run_steps DISABLE TRIGGER run_steps_append_only_update")
        await conn.execute(
            "UPDATE run_steps SET payload_json = %s WHERE run_id = %s AND step_type = 'COMPLETE'",
            (Jsonb(payload), run_id),
        )
        await conn.execute("ALTER TABLE run_steps ENABLE TRIGGER run_steps_append_only_update")


async def _assert_unverifiable(db, core, run_id):
    async with _client(db, core, FakeEngine()) as client:
        for path in ("household-summary", "export", "export.zip"):
            response = await client.get(f"/runs/{run_id}/{path}")
            assert response.status_code == 404, (path, response.text[:300])
            body = response.json()
            assert body["code"] == "NOT_FOUND"
            assert body["details"] == {"reason": "EVIDENCE_UNVERIFIABLE"}


def _drop_snapshot(payload):
    del payload["evidence_snapshot"]


def _unknown_format(payload):
    payload["evidence_snapshot"]["format"] = 2


def _not_an_object(payload):
    payload["evidence_snapshot"] = [1]


def _short_values(payload):
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION].pop()


def _missing_version(payload):
    payload["evidence_snapshot"]["values"] = {}


def _extra_version(payload):
    payload["evidence_snapshot"]["values"][HISTORICAL_VERSION] = [None] * 4


def _nested_value(payload):
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION][0] = {"value": True}


def _changed_fingerprint(payload):
    payload["evidence_snapshot"]["fingerprints"][0] = "0" * 64


def _reordered_fingerprints(payload):
    payload["evidence_snapshot"]["fingerprints"].reverse()


def _reordered_rows(payload):
    payload["evidence_snapshot"]["fingerprints"].reverse()
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION].reverse()


def _reordered_values(payload):
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION].reverse()


def _invented_observation(payload):
    values = payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION]
    values[values.index(None)] = False


def _boolean_format(payload):
    payload["evidence_snapshot"]["format"] = True


def _float_format(payload):
    payload["evidence_snapshot"]["format"] = 1.0


def _extra_key(payload):
    payload["evidence_snapshot"]["note"] = "unexpected"


def _missing_digest(payload):
    del payload["evidence_snapshot"]["digest"]


def _number_without_exact_json_form(payload):
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION][0] = 2**53 + 1


def _number_outside_float_range(payload):
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION][0] = 10**400


def _number_too_long_to_decode(payload):
    sys.set_int_max_str_digits(0)
    payload["evidence_snapshot"]["values"][LIVE_ENGINE_VERSION][0] = 10**5000


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [
    _drop_snapshot, _unknown_format, _not_an_object, _short_values, _missing_version, _extra_version,
    _nested_value, _changed_fingerprint, _reordered_fingerprints, _reordered_rows, _reordered_values,
    _invented_observation, _boolean_format, _float_format, _extra_key, _missing_digest,
    _number_without_exact_json_form, _number_outside_float_range, _number_too_long_to_decode,
])
async def test_missing_or_damaged_snapshot_is_refused_without_cache_fallback(db, damage):
    core = FakeCore(household_count=4)
    engine = FakeEngine(reject_ids={"hh-3"})
    async with _client(db, core, engine) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-damage")
    await _complete_job(db, core, engine, "evidence-damage")
    [payload] = await _complete_payloads(db, run_id)
    digits = sys.get_int_max_str_digits()
    try:
        damage(payload)
        await _rewrite_complete_payload(db, run_id, payload)
    finally:
        sys.set_int_max_str_digits(digits)
    await _assert_unverifiable(db, core, run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_snapshot", [True, False])
async def test_more_than_one_complete_step_is_refused(db, with_snapshot):
    core = FakeCore(household_count=4)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-duplicate")
    await _complete_job(db, core, FakeEngine(), "evidence-duplicate")
    [payload] = await _complete_payloads(db, run_id)
    if not with_snapshot:
        _drop_snapshot(payload)
    async with db.transaction() as conn:
        await append_run_step(conn, run_id=run_id, step_type="COMPLETE", status="COMPLETE", payload=payload)
    await _assert_unverifiable(db, core, run_id)


@pytest.mark.asyncio
async def test_run_without_a_valid_state_scope_is_refused(db):
    class OutdatedScopeCore(FakeCore):
        def generate_households(self, target, *, is_preset=False):
            raise ValueError("input_fields must declare state_code")

    core = FakeCore(household_count=4)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-scope")
    await _complete_job(db, core, FakeEngine(), "evidence-scope")
    await _assert_unverifiable(db, OutdatedScopeCore(household_count=4), run_id)


@pytest.mark.asyncio
async def test_changed_household_generator_is_refused(db):
    core = FakeCore(household_count=4)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-generator")
    await _complete_job(db, core, FakeEngine(), "evidence-generator")
    await _assert_unverifiable(db, FakeCore(household_count=3), run_id)


async def _edit_findings(db, statement, params):
    """Simulate database corruption by bypassing the completed-run trigger."""
    async with db.transaction() as conn:
        await conn.execute("ALTER TABLE findings DISABLE TRIGGER USER")
        cursor = await conn.execute(statement, params)
        assert cursor.rowcount >= 1
        await conn.execute("ALTER TABLE findings ENABLE TRIGGER USER")


@pytest.mark.asyncio
@pytest.mark.parametrize(("column", "value"), [
    ("engine_outputs_json", {LIVE_ENGINE_VERSION: {"left": False, "right": False}}),
    ("engine_outputs_json", {
        LIVE_ENGINE_VERSION: {"left": True, "right": False}, HISTORICAL_VERSION: {"left": True, "right": True},
    }),
    ("engine_outputs_json", {}),
    ("engine_outputs_json", [1]),
    ("engine_outputs_json", {LIVE_ENGINE_VERSION: True}),
    ("engine_outputs_json", {LIVE_ENGINE_VERSION: {"left": True, "right": False, "middle": True}}),
    ("engine_outputs_json", {LIVE_ENGINE_VERSION: {"left": 2**53 + 1, "right": False}}),
    ("expected_left", False),
    ("expected_left", None),
    ("expected_left", ["not a scalar"]),
    ("review_label", "NEEDS_REVIEW"),
    ("review_label", "KNOWN_HISTORICAL_FIX"),
])
async def test_finding_that_contradicts_snapshot_is_refused(db, column, value):
    core = FakeCore(household_count=4)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-finding")
        await _complete_job(db, core, FakeEngine(), "evidence-finding")
        [finding] = (await client.get(f"/runs/{run_id}/findings")).json()
        assert finding["engine_outputs"] == {LIVE_ENGINE_VERSION: {"left": True, "right": False}}
        assert (finding["expected_left"], finding["review_label"]) == (True, "MATCH")
    stored = value if column == "review_label" else Jsonb(value)
    await _edit_findings(db, f"UPDATE findings SET {column} = %s WHERE run_id = %s", (stored, run_id))
    await _assert_unverifiable(db, core, run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("disagrees", [True, False])
async def test_removed_findings_are_refused(db, disagrees):
    core = FakeCore(household_count=4)
    engine = _DisagreeingEngine() if disagrees else FakeEngine()
    async with _client(db, core, engine) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-removed")
    await _complete_job(db, core, engine, "evidence-removed")
    removed = "review_label = 'NEEDS_REVIEW'" if disagrees else "TRUE"
    await _edit_findings(db, f"DELETE FROM findings WHERE {removed} AND run_id = %s", (run_id,))
    await _assert_unverifiable(db, core, run_id)


def _string_app(db, engine, rule, *, core=None):
    output = {**OUTPUT, "type": "enum"}
    draft = {
        "abstain": False, "abstain_reason": "", "clauses": CLAUSES, "rule": json.dumps(rule),
        "unmapped_sentences": [], "open_questions": [], "notes": "",
    }
    return build_test_app(
        db, core=core or FakeCore(household_count=4), engine=engine,
        transport=make_anthropic_transport(payload_dict=draft),
        engine_variables=FakeEngineVariables(EngineVariablesResponse(
            engine_version=LIVE_ENGINE_VERSION, output_variables=[output], input_fields=FIELDS,
        )),
    ), make_run_request_dict(output_variable=output)


class _StringEngine(FakeEngine):
    """Answer with text; the first household always gets the second answer."""

    def __init__(self, below, above):
        super().__init__()
        self.answers = {True: below, False: above}

    def evaluate_chunk(self, request, households):
        return [
            FakeHouseholdResult(row.household_id, self.answers[row.value and row.household_id != "hh-0"])
            for row in super().evaluate_chunk(request, households)
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("below", "above"), [("SINGLE", "JOINT"), ("123", "1e5"), ("true", "false"), ("null", "[1]")])
async def test_string_answers_keep_their_type_through_cache_findings_and_export(db, below, above):
    rule = ["if", ["le", ["var", INCOME], 4336], below, above]
    engine = _StringEngine(below, above)
    app, request = _string_app(db, engine, rule)
    exports = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for key in ("evidence-text-live", "evidence-text-cached"):
            run_id, _, _ = await _create_approved_and_queued(client, key, request=request)
            await _complete_job(db, FakeCore(household_count=4), engine, key)
            job = (await client.get(f"/runs/{run_id}/job")).json()
            assert job["status"] == "COMPLETE", job
            [payload] = await _complete_payloads(db, run_id)
            assert payload["evidence_snapshot"]["values"] == {LIVE_ENGINE_VERSION: [above, below, above, above]}
            findings = (await client.get(f"/runs/{run_id}/findings")).json()
            assert [
                (row["expected_left"], row["expected_right"], row["engine_outputs"][LIVE_ENGINE_VERSION], row["review_label"])
                for row in findings
            ] == [
                (below, below, {"left": above, "right": below}, "NEEDS_REVIEW"),
                (below, above, {"left": below, "right": above}, "MATCH"),
            ]
            summary = await client.get(f"/runs/{run_id}/household-summary")
            assert summary.status_code == 200, summary.text
            assert summary.json()["versions"] == [{
                "engine_version": LIVE_ENGINE_VERSION, "role": "current",
                "households_compared": 4, "households_differing": 1,
            }]
            bundle, households = await _export(client, run_id)
            assert bundle["findings"] == findings
            exports.append([row["results"] for row in households["households"]])
    assert engine.calls == [["hh-0", "hh-1", "hh-2", "hh-3"]], "the second run must use the cache"
    assert exports[0] == exports[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["SINGLE", "123", "true"])
async def test_constant_text_rule_completes_and_exports(db, answer):
    engine = _StringEngine(answer, answer)
    app, request = _string_app(db, engine, answer)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-constant-text", request=request)
        await _complete_job(db, FakeCore(household_count=4), engine, "evidence-constant-text")
        bundle, households = await _export(client, run_id)
    assert bundle["target"]["rule"] == answer
    assert {result["expected_answer"] for row in households["households"] for result in row["results"]} == {answer}


@pytest.mark.asyncio
async def test_cached_values_are_normalized_like_live_values_or_count_as_missing(db):
    request = make_run_request_dict()
    presets = FakePresets(presets=[PresetResponse(
        case_id="R12", title="Synthetic", disclosure="Synthetic disclosure", request=request,
    )])
    core = FakeCore(household_count=4)
    engine = FakeEngine(reject_ids={"hh-3"})
    unusable = {"unexpected": True}
    stored = {
        LIVE_ENGINE_VERSION: [{"_enum_name": True}, [True], unusable, unusable],
        HISTORICAL_VERSION: [[False], unusable, [[False]], [None]],
    }
    inputs = [{INCOME: 4330 + 5 * index, "state_code": "MS"} for index in range(4)]
    async with db.transaction() as conn:
        for row in inputs:
            await conn.execute(
                "INSERT INTO households (fingerprint, inputs_json) VALUES (%s, %s)",
                (compute_household_fingerprint(row, FIELDS), Jsonb(row)),
            )
        for version, values in stored.items():
            for row, value in zip(inputs, values, strict=True):
                await conn.execute(
                    """
                    INSERT INTO engine_results (
                        engine_version, period, output_var_name, household_fingerprint, output_json, data_origin
                    ) VALUES (%s, '2026-10', %s, %s, %s, %s)
                    """,
                    (version, OUTPUT["name"], compute_household_fingerprint(row, FIELDS), Jsonb(value),
                     "LIVE_ENGINE" if version == LIVE_ENGINE_VERSION else "SEEDED_HISTORICAL_CACHE"),
                )
    app = build_test_app(db, core=core, engine=engine, presets=presets)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-normalized", include_hist=True)
        try:
            assert await app.state.worker.process_one_job() is True
        finally:
            await app.state.worker.release_advisory_lock()
        assert engine.calls == [["hh-2", "hh-3"]], "an unusable cached value is a cache miss"
        [payload] = await _complete_payloads(db, run_id)
        assert payload["evidence_snapshot"]["values"] == {
            LIVE_ENGINE_VERSION: [True, True, False, None], HISTORICAL_VERSION: [False, None, False, None],
        }
        _, households = await _export(client, run_id)
    assert [
        (row["role"], row["households_compared"], row["households_differing"]) for row in households["versions"]
    ] == [("current", 3, 0), ("saved_older", 2, 1)]


@pytest.mark.asyncio
async def test_unusable_live_values_are_rejected_without_failing_the_job(db):
    class OddEngine(FakeEngine):
        def evaluate_chunk(self, request, households):
            values = [True, {"unexpected": True}, [None], float("nan")]
            return [FakeHouseholdResult(row.id, value) for row, value in zip(households, values, strict=True)]

    core = FakeCore(household_count=4)
    async with _client(db, core, OddEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-odd")
        await _complete_job(db, core, OddEngine(), "evidence-odd")
        _, households = await _export(client, run_id)
    assert [_current_answer(households, f"hh-{index}") for index in range(4)] == [True, None, None, None]


@pytest.mark.asyncio
async def test_unknown_expectation_without_a_finding_is_still_exported(db):
    """A household whose expected answer is unknown is not compared, so it needs no finding."""
    rule = ["if", ["le", ["var", INCOME], 4334], None, "JOINT"]
    engine = _StringEngine("SINGLE", "SINGLE")
    app, request = _string_app(db, engine, rule, core=FakeCore(household_count=1))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-unknown", request=request)
        await _complete_job(db, FakeCore(household_count=1), engine, "evidence-unknown")
        bundle, households = await _export(client, run_id)
    assert bundle["findings"] == []
    assert households["versions"][0]["households_compared"] == 0
    assert _current_answer(households, "hh-0") == "SINGLE"


class _InterruptedCore(FakeCore):
    """Interrupt the first scoring call, after every chunk was committed."""

    def __init__(self, interrupt):
        super().__init__(household_count=4)
        self.interrupt = interrupt

    def build_findings(self, *args, **kwargs):
        interrupt, self.interrupt = self.interrupt, None
        if interrupt is not None:
            interrupt()
        return super().build_findings(*args, **kwargs)


@pytest.mark.asyncio
async def test_crash_and_requeue_stores_one_snapshot_of_the_completing_attempt(db):
    def crash():
        raise RuntimeError("simulated crash before completion")

    core = _InterruptedCore(crash)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-crash")
        await _complete_job(db, core, FakeEngine(reject_ids={"hh-3"}), "evidence-crash-1")
        assert await _complete_payloads(db, run_id) == []
        retry = FakeEngine()
        await _complete_job(db, core, retry, "evidence-crash-2")
        assert retry.calls == [["hh-3"]]
        [payload] = await _complete_payloads(db, run_id)
        assert payload["evidence_snapshot"]["values"] == {LIVE_ENGINE_VERSION: [True, True, False, False]}
        _, households = await _export(client, run_id)
    assert [_current_answer(households, f"hh-{i}") for i in range(4)] == [True, True, False, False]


@pytest.mark.asyncio
async def test_stale_worker_cannot_write_a_snapshot(db):
    def lose_lease():
        with psycopg.connect(require_local_db_url()) as conn:
            conn.execute(f"SET search_path TO {db.schema}, public")
            conn.execute("UPDATE engine_jobs SET lease_owner = 'new-owner', attempt = attempt + 1")

    core = _InterruptedCore(lose_lease)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, job_id = await _create_approved_and_queued(client, "evidence-stale")
        await _complete_job(db, core, FakeEngine(reject_ids={"hh-3"}), "evidence-stale")
        assert await _complete_payloads(db, run_id) == []
        assert (await client.get(f"/runs/{run_id}/household-summary")).status_code == 404
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE engine_jobs SET status = 'QUEUED', lease_owner = NULL, lease_expires_at = NULL WHERE id = %s",
            (job_id,),
        )
    await _complete_job(db, core, FakeEngine(), "evidence-current")
    [payload] = await _complete_payloads(db, run_id)
    assert payload["evidence_snapshot"]["values"] == {LIVE_ENGINE_VERSION: [True, True, False, False]}


@pytest.mark.asyncio
async def test_snapshot_is_not_exposed_in_step_responses(db):
    core = FakeCore(household_count=4)
    async with _client(db, core, FakeEngine()) as client:
        run_id, _, _ = await _create_approved_and_queued(client, "evidence-private")
        await _complete_job(db, core, FakeEngine(), "evidence-private")
        [payload] = await _complete_payloads(db, run_id)
        assert payload.keys() == {"findings_count", "progress_total", "evidence_snapshot"}
        for query in ("", "?after_step=0"):
            response = await client.get(f"/runs/{run_id}/events{query}")
            assert response.status_code == 200
            assert "evidence_snapshot" not in response.text
            assert payload["evidence_snapshot"]["fingerprints"][0] not in response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            [complete] = [event for event in events if event["step_type"] == "COMPLETE"]
            assert complete["payload"] == {"findings_count": 1, "progress_total": 4}


def _raw_equal(left, right):
    return canonical_json(left) == canonical_json(right)


def _matches(expected, actual, output_type):
    if expected is None or actual is None:
        return False
    if output_type in {"int", "float"}:
        return (
            type(expected) in {int, float} and type(actual) in {int, float}
            and math.isfinite(expected) and math.isfinite(actual)
            and abs(expected - actual) <= 1
        )
    scalar_type = bool if output_type == "bool" else str
    return type(expected) is type(actual) is scalar_type and expected == actual


async def _engine_observations(db):
    async with db.connection() as conn:
        rows = await (await conn.execute(
            """
            SELECT e.engine_version, e.period, e.output_var_name, e.household_fingerprint,
                   e.output_json, h.inputs_json
              FROM engine_results e JOIN households h ON h.fingerprint = e.household_fingerprint
            """
        )).fetchall()
    return {
        (row["engine_version"], row["period"], row["output_var_name"], row["household_fingerprint"]):
        (row["inputs_json"], row["output_json"])
        for row in rows
    }


def _assert_evidence_join(bundle, households, approved_hash, observations):
    """Release-side cross-check; distinct from what the shipped offline test proves."""
    target = bundle["target"]
    assert bundle["approval_hash"] == approved_hash == compute_approval_hash(target), "approved target"
    assert households["run_id"] == bundle["run_id"] and households["approval_hash"] == approved_hash
    output = target["output_variable"]
    evaluate, _ = compile_expression(target["rule"], target["input_fields"], output["type"])
    entities = {field["name"]: field["entity"] for field in target["input_fields"]}
    state = target["context_defaults"]["state_code"]
    counts = Counter()
    comparison_rows = {}
    by_fp = {}

    def fingerprint(inputs):
        assert inputs.get("state_code") == state, "approved evaluation state"
        assert set(inputs) <= entities.keys(), "undeclared household inputs"
        return sha256_canonical({name: [entities[name], value] for name, value in inputs.items()})

    rows = households["households"]
    assert type(households["households_tested"]) is int and households["households_tested"] == len(rows), "generated count"
    assert len({row["id"] for row in rows}) == len(rows), "duplicate household ID"
    versions = {row["engine_version"]: row for row in households["versions"]}
    assert len(versions) == len(households["versions"])
    assert LIVE_ENGINE_VERSION in versions and versions.keys() <= {LIVE_ENGINE_VERSION, HISTORICAL_VERSION}
    disclosed_versions = bundle["engine_versions"]
    assert set(disclosed_versions) == {LIVE_ENGINE_VERSION} | {
        version for finding in bundle["findings"] for version in finding["engine_outputs"]
    }
    assert len(disclosed_versions) == len(set(disclosed_versions))

    for row in rows:
        inputs = row["inputs"]
        fp = fingerprint(inputs)
        assert fp not in by_fp, "duplicate household fingerprint"
        results = {result["engine_version"]: result for result in row["results"]}
        assert set(results) == versions.keys() and len(results) == len(row["results"]), "version coverage"
        by_fp[fp] = row, results
        expected = evaluate(inputs)
        for version, result in results.items():
            assert result["role"] == versions[version]["role"] == (
                "current" if version == LIVE_ENGINE_VERSION else "saved_older"
            )
            assert _raw_equal(result["expected_answer"], expected), "approved household expectation"
            key = (version, target["period"], output["name"], fp)
            observed = observations.get(key)
            actual = result["engine_answer"]
            assert _raw_equal(actual, observed[1] if observed else None), "raw persisted engine answer"
            if observed:
                assert _raw_equal(observed[0], inputs), "persisted household inputs"
            compared = actual is not None and expected is not None
            differs = compared and not _matches(expected, actual, output["type"])
            assert result["differs"] is differs, "household comparison flag"
            counts[version, "compared"] += compared
            counts[version, "differing"] += differs
            if compared and version == LIVE_ENGINE_VERSION:
                comparison_rows[fp] = inputs

    for version, summary in versions.items():
        assert 0 <= summary["households_differing"] <= summary["households_compared"] <= len(rows)
        for name in ("compared", "differing"):
            value = summary[f"households_{name}"]
            assert type(value) is int and value == counts[version, name], f"advertised {name} count"

    sources = [source["text"] for source in target["sources"]]
    quotes = {clause["quote"] for clause in target["clauses"]}
    assert all(quote_matches_sources(quote, sources) for quote in quotes), "approved quote extent"
    separators = (" \u2016 ", " /// ", "\n\u2016\n")
    allowed_quotes = quotes | {
        left + next((sep for sep in separators if sep not in left and sep not in right), separators[0]) + right
        for left, right in permutations(quotes, 2)
    }
    pair_ids = set()
    covered_mismatches = set()
    for finding in bundle["findings"]:
        pair_id = finding["pair_id"]
        assert pair_id not in pair_ids, "duplicate pair ID"
        pair_ids.add(pair_id)
        assert finding["clause_quote"] in allowed_quotes, "finding quote extent"
        outputs = finding["engine_outputs"]
        assert LIVE_ENGINE_VERSION in outputs and outputs.keys() <= versions.keys()
        side_fps = []
        live_differs = historical_differs = False
        for side in ("left", "right"):
            inputs = finding[f"{side}_inputs"]
            fp = fingerprint(inputs)
            assert fp in comparison_rows, "finding side membership"
            row, results = by_fp[fp]
            assert _raw_equal(row["inputs"], inputs), "finding side raw inputs"
            side_fps.append(fp)
            expected = finding[f"expected_{side}"]
            assert _raw_equal(expected, results[LIVE_ENGINE_VERSION]["expected_answer"]), "finding expectation"
            for version, values in outputs.items():
                assert _raw_equal(values[side], results[version]["engine_answer"]), "finding side raw engine answer"
            if HISTORICAL_VERSION in results:
                historical = results[HISTORICAL_VERSION]
                assert HISTORICAL_VERSION in outputs or historical["engine_answer"] is None, "missing historical side"
                historical_differs |= historical["differs"]
            if results[LIVE_ENGINE_VERSION]["differs"]:
                covered_mismatches.add(fp)
                live_differs = True

        label = "NEEDS_REVIEW" if live_differs else (
            "KNOWN_HISTORICAL_FIX" if historical_differs and bundle["preset_disclosure"] else "MATCH"
        )
        assert finding["review_label"] == label, "review label"
        if label == "KNOWN_HISTORICAL_FIX":
            assert finding["preset_disclosure"] == bundle["preset_disclosure"]

        left, right = (comparison_rows[fp] for fp in side_fps)
        changed = finding["changed_field"]
        if changed in {"(single)", "(constant)"}:
            assert side_fps[0] == side_fps[1], "explicit singleton"
            assert live_differs is (changed == "(single)"), "singleton label semantics"
            continue
        left_rest = {key: value for key, value in left.items() if key != changed}
        right_rest = {key: value for key, value in right.items() if key != changed}
        assert _raw_equal(left_rest, right_rest) and side_fps[0] != side_fps[1], "one-field difference"

        def sort_key(inputs):
            value = inputs.get(changed)
            return (0, value, canonical_json(value)) if type(value) in {int, float} else (1, 0, canonical_json(value))

        neighbors = sorted(
            (fp for fp, row in comparison_rows.items()
             if _raw_equal({key: value for key, value in row.items() if key != changed}, left_rest)),
            key=lambda fp: sort_key(comparison_rows[fp]),
        )
        i = neighbors.index(side_fps[0])
        assert neighbors[i:i + 2] == side_fps, "one-field adjacency"

    assert len(covered_mismatches) == counts[LIVE_ENGINE_VERSION, "differing"], "unreported current mismatch"


class _DisagreeingEngine(FakeEngine):
    def evaluate_chunk(self, request, households):
        original = super().evaluate_chunk(request, households)
        return [
            FakeHouseholdResult(result.household_id, not result.value)
            if result.household_id == "hh-0" else result
            for result in original
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("household_count", [1, 4], ids=["singleton", "pairs-and-tampering"])
async def test_release_finding_sides_join_to_exact_engine_observations(db, household_count):
    core = FakeCore(household_count=household_count)
    engine = _DisagreeingEngine()
    async with _client(db, core, engine) as client:
        run_id, approved_hash, _ = await _create_approved_and_queued(client, "evidence-join")
        await _complete_job(db, core, engine, "evidence-join")
        bundle, households = await _export(client, run_id)
        summary = await client.get(f"/runs/{run_id}/household-summary")
        assert summary.status_code == 200
        assert summary.json() == {
            key: households[key] for key in ("run_id", "households_tested", "versions")
        }
    observations = await _engine_observations(db)
    _assert_evidence_join(bundle, households, approved_hash, observations)
    assert households["versions"][0]["households_differing"] == 1
    finding = bundle["findings"][0]
    if household_count == 1:
        assert [row["changed_field"] for row in bundle["findings"]] == ["(single)"]
        return
    assert len(bundle["findings"]) == 2 and finding["changed_field"] == INCOME

    # Each case starts from the intact archive and changes one field only.
    cases = (
        ("target", bundle["target"], "period", "2026-11", "approval_hash does not match target"),
        ("quote", finding, "clause_quote", finding["clause_quote"][:-1], "finding quote extent"),
        ("side", finding["left_inputs"], INCOME, 1, "finding side membership"),
        ("side value", finding["engine_outputs"][LIVE_ENGINE_VERSION], "left", True, "finding side raw engine answer"),
        ("expectation", finding, "expected_left", False, "finding expectation"),
        ("label", finding, "review_label", "MATCH", "review label"),
        ("state", finding["left_inputs"], "state_code", "NJ", "approved evaluation state"),
        ("count", households["versions"][0], "households_compared", 3, "advertised compared count"),
    )
    for case, mapping, key, changed, message in cases:
        intact = mapping[key]
        try:
            assert not _raw_equal(intact, changed), case
            mapping[key] = changed
            with pytest.raises(AssertionError, match=message):
                if case == "target":
                    offline.test_target_shape_and_self_checking_approval_hash(bundle)
                else:
                    _assert_evidence_join(bundle, households, approved_hash, observations)
        finally:
            mapping[key] = intact

    # A cache hit for the same fingerprint is not sufficient with any coordinate wrong.
    target = bundle["target"]
    fields = [
        {**field, "entity": "person"} if field["name"] == INCOME else field
        for field in target["input_fields"]
    ]
    version, period, output, fp = next(iter(observations))
    wrong_entity_fp = compute_household_fingerprint(observations[version, period, output, fp][0], fields)
    for index, decoy in enumerate((HISTORICAL_VERSION, "2026-11", "other_output", wrong_entity_fp)):
        decoys = observations.copy()
        value = decoys.pop((version, period, output, fp))
        key = [version, period, output, fp]
        assert key[index] != decoy
        key[index] = decoy
        decoys[tuple(key)] = value
        with pytest.raises(AssertionError, match="raw persisted engine answer"):
            _assert_evidence_join(bundle, households, approved_hash, decoys)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "state", "row_count", "historical_differing"),
    [("R12", "MS", 252, 39), ("R05", "NJ", 20, 1), ("CA_MEDICAID_1619B", "CA", 12, None)],
)
async def test_preset_artifact_joins_and_passes_offline(db, tmp_path, case_id, state, row_count, historical_differing):
    document = get_preset_document(case_id)
    assert document is not None
    request = document.request
    rule = document.provenance["approved_rule"]["rule"]
    evaluate, _ = compile_expression(rule, request.input_fields, request.output_variable.type)
    include_historical = historical_differing is not None
    if include_historical:
        await asyncio.to_thread(seed_historical_cache, require_local_db_url(), schema=db.schema)

    class PresetStubEngine(FakeEngine):
        """Synthetic current answers, not a rerun of either PolicyEngine release."""

        def evaluate_chunk(self, request, households):
            return [FakeHouseholdResult(row.id, evaluate(row.inputs)) for row in households]

    app = build_test_app(
        db, core=LazyCoreAdapter(), engine=PresetStubEngine(), presets=OptionalPresetAdapter(),
        engine_variables=FakeEngineVariables(EngineVariablesResponse(
            engine_version=LIVE_ENGINE_VERSION,
            output_variables=[request.output_variable],
            input_fields=request.input_fields,
        )),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/runs", json={**request.model_dump(mode="json"), "use_cached_preset": True},
            headers={"Idempotency-Key": f"evidence-preset-{case_id}"},
        )
        assert response.status_code == 201, response.text
        run_id = response.json()["id"]
        compilation_id = response.json()["active_compilation_id"]
        if include_historical:
            response = await client.post(f"/runs/{run_id}/revisions", json={
                "base_compilation_id": compilation_id,
                "clauses": document.recorded_compilation.model_dump(mode="json")["clauses"],
                "rule": rule, "open_questions": [],
            })
            assert response.status_code == 201, response.text
            compilation_id = response.json()["id"]
        approval = {"compilation_id": compilation_id, "context_defaults": {"state_code": state}}
        preview = await client.post(f"/runs/{run_id}/approval-preview", json=approval)
        assert preview.status_code == 200, preview.text
        approved_hash = preview.json()["approval_hash"]
        response = await client.post(f"/runs/{run_id}/approve", json={**approval, "approval_hash": approved_hash})
        assert response.status_code == 200, response.text
        response = await client.post(f"/runs/{run_id}/execute", json={
            "approval_hash": approved_hash, "include_seeded_historical": include_historical,
        })
        assert response.status_code == 202, response.text
        try:
            assert await app.state.worker.process_one_job() is True
        finally:
            await app.state.worker.release_advisory_lock()
        bundle, households = await _export(client, run_id, extraction=tmp_path)

    assert bundle["findings"], "preset comparison must not be vacuous"
    assert households["households_tested"] == row_count
    observations = await _engine_observations(db)
    _assert_evidence_join(bundle, households, approved_hash, observations)
    [payload] = await _complete_payloads(db, run_id)
    snapshot = payload["evidence_snapshot"]
    assert len(snapshot["fingerprints"]) == row_count
    assert snapshot["values"].keys() == {LIVE_ENGINE_VERSION} | ({HISTORICAL_VERSION} if include_historical else set())
    for version, values in snapshot["values"].items():
        assert _raw_equal(values, [
            next((result["engine_answer"] for result in row["results"] if result["engine_version"] == version), None)
            for row in households["households"]
        ])
    assert len(json.dumps(snapshot)) < 32_768
    if include_historical:
        older = next(row for row in households["versions"] if row["engine_version"] == HISTORICAL_VERSION)
        assert older["households_differing"] == historical_differing
        assert any(row["review_label"] == "KNOWN_HISTORICAL_FIX" for row in bundle["findings"])
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", BUNDLE_TEST_NAME], cwd=tmp_path,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0 and "7 passed" in result.stdout, result.stdout + result.stderr

    if case_id == "R05":
        finding = bundle["findings"][0]
        raw = finding["engine_outputs"][LIVE_ENGINE_VERSION]
        intact = raw["left"]
        raw["left"] = intact + 0.5
        assert _matches(finding["expected_left"], raw["left"], "float")
        with pytest.raises(AssertionError, match="finding side raw engine answer"):
            _assert_evidence_join(bundle, households, approved_hash, observations)
