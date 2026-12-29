"""Release regressions for evaluation scope and explicit saved-mode intent."""

from uuid import uuid4

import httpx
import pytest
from psycopg.types.json import Jsonb

from contracts.schemas import CompilationPayload, PresetResponse, RunCreateRequest, compute_request_hash
from tests.api.conftest import (
    CLAUSES,
    FIELDS,
    OUTPUT,
    RULE,
    FakePresets,
    build_test_app,
    make_anthropic_transport,
    make_run_request_dict,
)


def _saved_presets(*, with_payload=True):
    req = RunCreateRequest.model_validate(make_run_request_dict())
    preset = PresetResponse(case_id=req.case_id, title="Recorded case", disclosure="Synthetic fixture", request=req)
    payload = CompilationPayload(clauses=CLAUSES, rule=RULE)
    return FakePresets(presets=[preset], recorded={req.case_id: payload} if with_payload else {})


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _assert_validation(response, reason):
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert response.json()["details"]["reason"] == reason


async def _assert_counts(db, *, runs=0, spend=0):
    async with db.connection() as conn:
        cur = await conn.execute("SELECT (SELECT COUNT(*) FROM runs) AS runs, (SELECT COUNT(*) FROM spend_ledger) AS spend")
        assert await cur.fetchone() == {"runs": runs, "spend": spend}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"input_fields": FIELDS[:1]}, "STATE_REQUIRED"),
        ({"jurisdiction": "ZZ"}, "STATE_INVALID"),
        ({"input_fields": [FIELDS[0], {**FIELDS[1], "entity": "person"}]}, "STATE_INVALID"),
        ({"input_fields": [*FIELDS, {**OUTPUT, "unit": "none"}]}, "OUTPUT_IS_INPUT"),
        ({"input_fields": [*FIELDS, FIELDS[0]]}, "DUPLICATE_FIELD"),
    ],
)
async def test_custom_scope_rejected_before_draft(db, changes, reason):
    app = build_test_app(db, enable_rate_limits=True, run_rate_limit=1)
    async with _client(app) as client:
        response = await client.post("/runs", json=make_run_request_dict(**changes), headers={"Idempotency-Key": "invalid"})
        _assert_validation(response, reason)
        await _assert_counts(db)
        following = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "valid"})
        assert following.status_code == 201


@pytest.mark.asyncio
async def test_approval_preview_rejects_unsupported_state_but_allows_explicit_override(db):
    app = build_test_app(db)
    async with _client(app) as client:
        draft = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "state-override"})
        assert draft.status_code == 201
        run = draft.json()
        url = f"/runs/{run['id']}/approval-preview"
        body = {"compilation_id": run["active_compilation_id"], "context_defaults": {"state_code": "ZZ"}}
        _assert_validation(await client.post(url, json=body), "STATE_INVALID")
        body["context_defaults"]["state_code"] = "NJ"
        valid = await client.post(url, json=body)
        assert valid.status_code == 200
        assert valid.json()["target"]["jurisdiction"] == "MS"
        assert valid.json()["target"]["context_defaults"]["state_code"] == "NJ"


@pytest.mark.asyncio
@pytest.mark.parametrize("exact_match", [False, True])
async def test_saved_mode_miss_never_drafts_or_charges_rate_limit(db, exact_match):
    calls = []
    delegate = make_anthropic_transport()

    def counting_handler(request):
        calls.append(request)
        return delegate.handle_request(request)

    app = build_test_app(
        db, presets=_saved_presets(with_payload=not exact_match), transport=httpx.MockTransport(counting_handler),
        enable_rate_limits=True, run_rate_limit=1,
    )
    request = make_run_request_dict(use_cached_preset=True)
    if not exact_match:
        request["rule_text"] = "Edited text"
    async with _client(app) as client:
        refused = await client.post("/runs", json=request, headers={"Idempotency-Key": "saved-miss"})
        _assert_validation(refused, "CACHED_PRESET_MISS")
        await _assert_counts(db)
        assert not calls
        live = await client.post("/runs", json={**request, "use_cached_preset": False}, headers={"Idempotency-Key": "live"})
        assert live.status_code == 201
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_saved_replay_returns_original_run_even_when_recording_is_removed(db):
    app = build_test_app(db, presets=_saved_presets())
    request = make_run_request_dict(use_cached_preset=True)
    headers = {"Idempotency-Key": "saved-replay"}
    async with _client(app) as client:
        original = await client.post("/runs", json=request, headers=headers)
        assert original.status_code == 201
        assert original.json()["data_origin"] == "RECORDED_TRACE"
        app.state.workflow.presets = FakePresets()
        replay = await client.post("/runs", json=request, headers=headers)
        assert replay.json() == original.json()
        conflicting = await client.post("/runs", json={**request, "rule_text": "Edited text"}, headers=headers)
        assert conflicting.status_code == 409
    await _assert_counts(db, runs=1)


@pytest.mark.asyncio
async def test_reclaimed_recorded_run_without_recording_fails_closed(db):
    app = build_test_app(db, presets=_saved_presets(with_payload=False))
    request = RunCreateRequest.model_validate(make_run_request_dict(use_cached_preset=True))
    run_id = uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, case_id, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period, data_origin,
                              lease_owner, lease_expires_at, attempt)
            VALUES (%s, %s, %s, %s, 'DRAFTING', %s, %s, %s, %s, %s, %s, 'RECORDED_TRACE',
                    'reaper', NOW() + interval '30 seconds', 2)
            """,
            (
                run_id, "reclaimed-saved", compute_request_hash(request), request.case_id, request.rule_text,
                Jsonb([source.model_dump(mode="json") for source in request.sources]),
                Jsonb(request.output_variable.model_dump(mode="json")),
                Jsonb([field.model_dump(mode="json") for field in request.input_fields]),
                request.jurisdiction, request.period,
            ),
        )
    run = await app.state.workflow.resume_drafting_run(run_id, lease_owner="reaper", attempt=2)
    assert run.status.value == "FAILED"
    assert run.data_origin.value == "RECORDED_TRACE"
    async with db.connection() as conn:
        cur = await conn.execute("SELECT payload_json FROM run_steps WHERE run_id = %s AND step_type = 'ERROR'", (run_id,))
        assert (await cur.fetchone())["payload_json"]["reason"] == "CACHED_PRESET_MISS"
    await _assert_counts(db, runs=1)
