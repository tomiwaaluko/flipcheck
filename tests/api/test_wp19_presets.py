"""WP19 tests for curated preset provenance, deterministic seeds, and cache seeding."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType

import httpx
import pytest

from contracts.schemas import ApprovalTarget, EngineVariablesResponse, compute_household_fingerprint, compute_request_hash
from flipcheck_api.ports import OptionalPresetAdapter
from flipcheck_api.presets import (
    get_preset_document,
    get_recorded_compilation,
    get_recorded_compilation_source_origin,
    list_presets,
    load_preset_documents,
)
from flipcheck_core.boundary import generate_households
from flipcheck_core.expr import compile_expression

from .conftest import FakeEngineVariables, build_test_app


def _load_seed_module() -> ModuleType:
    path = Path("scripts/seed_cache.py").resolve()
    spec = importlib.util.spec_from_file_location("wp19_seed_cache", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_preset_registry_contract_and_provenance() -> None:
    presets = list_presets()
    assert {preset.case_id for preset in presets} == {"R12", "R05", "CA_MEDICAID_1619B"}
    assert all(preset.request.use_cached_preset is False for preset in presets)

    r12 = get_preset_document("R12")
    r05 = get_preset_document("R05")
    current = get_preset_document("CA_MEDICAID_1619B")
    assert r12 and r05 and current
    for document in (r12, r05):
        assert "Known, already-fixed defect" in document.disclosure
        assert "not an accuracy result" in document.disclosure
        approval = document.provenance["approved_rule"]
        assert approval["written_after_seeing_engine_behavior"] is True
        assert "AI coding agent" in approval["author"]
        assert document.provenance["historical_engine_results"]["hand_typed"] is False
        assert document.provenance["historical_engine_results"]["engine_version"] == "2.239.12"
        assert "zyx-wp19-engine:2.239.12" in document.provenance["historical_engine_results"]["method"]

    assert "not a bug claim" in current.disclosure
    assert "not output from the app's drafting model" in current.disclosure
    assert current.provenance["recorded_compilation"]["fake_or_nonmodel_label"] == "not output from the app's drafting model"
    assert get_recorded_compilation_source_origin("R12") == "LLM_DRAFT"
    assert get_recorded_compilation_source_origin("R05") == "LLM_DRAFT"
    assert get_recorded_compilation_source_origin("CA_MEDICAID_1619B") == "HUMAN_REVISION"
    assert current.provenance["official_source"]["url"].startswith("https://www.govinfo.gov/")
    assert current.provenance["current_release_probe"]["no_bug_claim"] is True


def test_saved_examples_say_an_ai_coding_agent_wrote_them() -> None:
    for case_id in ("R12", "R05", "CA_MEDICAID_1619B"):
        document = get_preset_document(case_id)
        assert document is not None
        assert "written" in document.disclosure and "AI coding agent" in document.disclosure
        assert "independent expert" in document.disclosure
        assert "AI coding agent" in document.provenance["approved_rule"]["author"]
        text = document.model_dump_json().lower()
        for claim in ("hand-written", "hand-authored", "by a person", "project analyst"):
            assert claim not in text, f"{case_id} still says {claim!r}"


def test_ca_medicaid_upstream_disclosure_and_committed_probe_paths() -> None:
    document = get_preset_document("CA_MEDICAID_1619B")
    assert document is not None
    assert "PolicyEngine/policyengine-us" in document.disclosure
    assert "issue #12528" in document.disclosure
    assert "https://github.com/PolicyEngine/policyengine-us/issues/12528" in document.disclosure
    assert "not a Flipcheck discovery" in document.disclosure

    probe = document.provenance["current_release_probe"]
    assert probe["probe_file"] == "scripts/probes/wp19_medicaid_1619b_probe_2025.py"
    assert probe["production_runner_probe_file"] == "scripts/probes/wp19_runner_boundary_probe.py"
    assert probe["input_override_probe_file"] == "scripts/probes/wp19_check_set_input.py"
    repo_root = Path(__file__).resolve().parents[2]
    for key in ("probe_file", "production_runner_probe_file", "input_override_probe_file"):
        assert (repo_root / probe[key]).is_file(), key

    def walk(value):
        if isinstance(value, dict):
            for child in value.values():
                yield from walk(child)
        elif isinstance(value, list):
            for child in value:
                yield from walk(child)
        elif isinstance(value, str):
            yield value

    for text in walk(document.provenance):
        if ".tmp/" in text:
            assert text.startswith("local generated artifact (not committed): .tmp/"), text


def test_optional_preset_adapter_matches_exact_server_side_definition() -> None:
    adapter = OptionalPresetAdapter()
    document = get_preset_document("R12")
    assert document is not None
    request = document.request.model_copy(update={"use_cached_preset": True})
    matched = adapter.match_preset(request, compute_request_hash(request))
    assert matched is not None
    assert matched.case_id == "R12"

    edited = request.model_copy(update={"period": "2026-11"})
    assert adapter.match_preset(edited, compute_request_hash(edited)) is None
    recorded = get_recorded_compilation("R12")
    assert recorded is not None
    assert recorded.clauses


@pytest.mark.parametrize(("case_id", "expected_rows", "expected_mismatches"), [("R12", 252, 39), ("R05", 20, 1)])
def test_seeded_rows_cover_exact_deterministic_approved_boundary(case_id: str, expected_rows: int, expected_mismatches: int) -> None:
    document = get_preset_document(case_id)
    assert document is not None
    approved_rule = document.provenance["approved_rule"]["rule"]
    target = ApprovalTarget(
        compilation_id="00000000-0000-0000-0000-000000000000",
        clauses=list(document.recorded_compilation.clauses),
        rule=approved_rule,
        open_questions=[],
        context_defaults={"state_code": document.request.jurisdiction},
        output_variable=document.request.output_variable,
        input_fields=list(document.request.input_fields),
        rule_text=document.request.rule_text,
        sources=list(document.request.sources),
        period=document.request.period,
        jurisdiction=document.request.jurisdiction,
    )
    generated = generate_households(target, is_preset=True)
    generated_inputs = [dict(row.inputs) for row in generated]
    seeded_inputs = [dict(row.inputs) for row in document.seeded_historical_results]
    assert len(generated_inputs) == expected_rows
    assert sorted(json.dumps(row, sort_keys=True) for row in generated_inputs) == sorted(
        json.dumps(row, sort_keys=True) for row in seeded_inputs
    )

    evaluate, _ = compile_expression(approved_rule, list(document.request.input_fields), document.request.output_variable.type)
    mismatches = 0
    for row in document.seeded_historical_results:
        assert row.household_fingerprint == compute_household_fingerprint(dict(row.inputs), list(document.request.input_fields))
        expected = evaluate(dict(row.inputs))
        actual = row.output
        numeric = (
            isinstance(expected, (int, float))
            and not isinstance(expected, bool)
            and isinstance(actual, (int, float))
            and not isinstance(actual, bool)
        )
        same = abs(float(expected) - float(actual)) <= 1.0 if numeric else expected == actual
        mismatches += 0 if same else 1
    assert mismatches == expected_mismatches


def test_current_release_boundary_contains_verified_needs_review_pair() -> None:
    document = get_preset_document("CA_MEDICAID_1619B")
    assert document is not None
    target = ApprovalTarget(
        compilation_id="00000000-0000-0000-0000-000000000000",
        clauses=list(document.recorded_compilation.clauses),
        rule=document.recorded_compilation.rule,
        open_questions=[],
        context_defaults={"state_code": "CA"},
        output_variable=document.request.output_variable,
        input_fields=list(document.request.input_fields),
        rule_text=document.request.rule_text,
        sources=list(document.request.sources),
        period=document.request.period,
        jurisdiction=document.request.jurisdiction,
    )
    rows = [dict(row.inputs) for row in generate_households(target, is_preset=True)]
    base = {"state_code": "CA", "ssi": 0, "receives_ssi": False, "medicaid_ltss_has_section_1619b_ssi_status": False}
    mismatch = dict(base, medicaid_ltss_has_section_1619b_ssi_status=True)
    assert base in rows
    assert mismatch in rows
    evaluate, _ = compile_expression(document.recorded_compilation.rule, list(document.request.input_fields), document.request.output_variable.type)
    assert evaluate(base) is False
    assert evaluate(mismatch) is True


@pytest.mark.asyncio
async def test_agent_written_cached_compilation_is_not_labeled_llm_draft(db) -> None:
    document = get_preset_document("CA_MEDICAID_1619B")
    assert document is not None
    engine_variables = FakeEngineVariables(
        EngineVariablesResponse(
            engine_version="2.239.23",
            output_variables=[document.request.output_variable],
            input_fields=list(document.request.input_fields),
        )
    )
    app = build_test_app(db, presets=OptionalPresetAdapter(), engine_variables=engine_variables)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        listed = await client.get("/presets")
        assert listed.status_code == 200, listed.text
        ca_listed = next(row for row in listed.json() if row["case_id"] == "CA_MEDICAID_1619B")
        assert "https://github.com/PolicyEngine/policyengine-us/issues/12528" in ca_listed["disclosure"]
        assert "not a Flipcheck discovery" in ca_listed["disclosure"]

        request_payload = document.request.model_dump(mode="json")
        request_payload["use_cached_preset"] = True
        response = await client.post("/runs", json=request_payload, headers={"Idempotency-Key": "wp19-ca-origin"})
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["data_origin"] == "RECORDED_TRACE"
        assert body["preset_disclosure"] == ca_listed["disclosure"]
        compilation = await client.get(f"/runs/{body['id']}/compilations/{body['active_compilation_id']}")
        assert compilation.status_code == 200, compilation.text
        assert compilation.json()["source_origin"] == "HUMAN_REVISION"
        assert "by an AI coding agent" in compilation.json()["notes"]
        assert "not output from the app's drafting model" in compilation.json()["notes"]


@pytest.mark.asyncio
async def test_seed_cache_populates_engine_results_idempotently(db) -> None:
    database_url = os.environ.get("TEST_DATABASE_URL", "")
    assert database_url
    seed_module = _load_seed_module()

    first = await asyncio.to_thread(seed_module.seed_historical_cache, database_url, schema=db.schema)
    assert first["rows_seen"] == 272
    assert first["engine_results_inserted"] == 272
    assert first["households_inserted"] == 272
    assert first["cases"] == {"R12": 252, "R05": 20}

    second = await asyncio.to_thread(seed_module.seed_historical_cache, database_url, schema=db.schema)
    assert second["rows_seen"] == 272
    assert second["engine_results_inserted"] == 0
    assert second["households_inserted"] == 0

    async with db.connection() as conn:
        cur = await conn.execute(
            """
            SELECT engine_version, data_origin, COUNT(*) AS count
            FROM engine_results
            GROUP BY engine_version, data_origin
            """
        )
        rows = await cur.fetchall()
    assert rows == [
        {"engine_version": "2.239.12", "data_origin": "SEEDED_HISTORICAL_CACHE", "count": 272}
    ]


def test_wave2_f10_tmp_provenance_paths_are_labeled_not_committed() -> None:
    for case_id in ("R05", "R12"):
        document = get_preset_document(case_id)
        assert document is not None
        historical = document.provenance["historical_engine_results"]
        for key in ("input_file", "output_file"):
            assert historical[key].startswith("local generated artifact (not committed): .tmp/")
