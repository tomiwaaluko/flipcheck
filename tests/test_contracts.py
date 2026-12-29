"""Tests for the shared contracts, the OpenAPI file and the PostgreSQL schema.

Database tests need TEST_DATABASE_URL to name a local PostgreSQL server. They
work in a schema of their own and drop only that schema. Without the variable
they skip, except when CI is set, where they fail. Finding ids such as H2 refer
to the original contract review checklist.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from contracts import schemas as s  # noqa: E402

RUN_ID = "11111111-1111-4111-8111-111111111111"
COMP_ID = "22222222-2222-4222-8222-222222222222"
HASH = "a" * 64
SOURCE = {
    "citation": "Mississippi CCPP Policy Manual, rule 5.1(2)",
    "url": "https://www.mdhs.ms.gov/wp-content/uploads/2026/01/CCPP-Policy-Manual_Final_1142025.pdf",
    "accessed": "2026-12-22",
    "text": "Reside with a family whose income does not exceed 85% of the State Median Income.",
}
OUTPUT = {
    "name": "ms_ccpp_income_eligible",
    "entity": "spm_unit",
    "type": "bool",
    "definition": "Eligible for Mississippi CCPP based on income",
}
FIELDS = [
    {
        "name": "ms_ccpp_countable_income",
        "entity": "spm_unit",
        "type": "float",
        "unit": "USD/month",
        "definition": "Mississippi CCPP countable income",
    },
    {"name": "state_code", "entity": "household", "type": "enum", "unit": "none", "definition": "State code"},
]
CLAUSES = [
    {
        "id": "C1",
        "type": "threshold",
        "quote": "income does not exceed 85% of the State Median Income",
        "fields": ["ms_ccpp_countable_income"],
    }
]
RULE = ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 52034.45, 12]], True, False]
QUESTION = {"id": "Q1", "prompt": "Assume the household is not a priority group?", "resolved_value": True}


def run_request(**changes) -> s.RunCreateRequest:
    return s.RunCreateRequest.model_validate(
        {
            "case_id": "R12",
            "rule_text": "Sample rule text",
            "sources": [SOURCE],
            "output_variable": OUTPUT,
            "input_fields": FIELDS,
            "jurisdiction": "MS",
            "period": "2026-10",
            **changes,
        }
    )


def revision(**changes) -> s.RevisionCreateRequest:
    return s.RevisionCreateRequest.model_validate(
        {"base_compilation_id": COMP_ID, "clauses": CLAUSES, "rule": RULE, **changes}
    )


def approval(**changes) -> s.ApprovalRequest:
    return s.ApprovalRequest.model_validate(
        {"compilation_id": COMP_ID, "approval_hash": HASH, "context_defaults": {"state_code": "MS"}, **changes}
    )


def job(**changes) -> s.EngineJobRequest:
    return s.EngineJobRequest.model_validate(
        {
            "run_id": RUN_ID,
            "approval_hash": HASH,
            "engine_version": "2.239.23",
            "period": "2026-10",
            "output_variable": OUTPUT,
            "input_fields": FIELDS,
            "households": [{"id": "h1", "inputs": {"state_code": "MS"}}],
            **changes,
        }
    )


def target(**changes) -> dict:
    return {
        "compilation_id": COMP_ID,
        "clauses": CLAUSES,
        "rule": RULE,
        "open_questions": [QUESTION],
        "context_defaults": {"state_code": "MS", "household_shape": "single_unit"},
        "output_variable": OUTPUT,
        "input_fields": FIELDS,
        "rule_text": "Sample rule text",
        "sources": [SOURCE],
        "period": "2026-10",
        "jurisdiction": "MS",
        **changes,
    }


def approval_hash(**changes) -> str:
    return s.compute_approval_hash(target(**changes))


def finding(**changes) -> dict:
    return {
        "id": RUN_ID,
        "pair_id": "pair-1",
        "changed_field": "ms_ccpp_countable_income",
        "left_inputs": {"ms_ccpp_countable_income": 4336.2},
        "right_inputs": {"ms_ccpp_countable_income": 4337.2},
        "engine_outputs": {"2.239.23": True},
        "review_label": "NEEDS_REVIEW",
        "data_origin": "LIVE_ENGINE",
        **changes,
    }


def nested_not(levels: int):
    rule = True
    for _ in range(levels):
        rule = ["not", rule]
    return rule


# ---------------------------------------------------------------------------
# 1. Request validation
# ---------------------------------------------------------------------------


def test_rule_text_byte_limit_is_exact():
    assert len(s.compute_request_hash(run_request(rule_text="é" * (s.MAX_RULE_TEXT_BYTES // 2)))) == 64
    with pytest.raises(ValidationError, match="25600"):
        run_request(rule_text="é" * (s.MAX_RULE_TEXT_BYTES // 2) + "x")


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "data:text/html,hi",
        "file:///etc/passwd",
        "ftp://example.com/a",
        "not-a-url",
        "https://:80/",
        "https://a b/",
        "https://user:pw@example.com/",
        "https://example.com:99999/",
        "http://\\evil",
        "https://example.com/\njavascript:alert(1)",
    ],
)
def test_source_url_rejects_unsafe_urls(bad_url: str):
    with pytest.raises(ValidationError, match="http://"):
        s.SourceExcerpt.model_validate({**SOURCE, "url": bad_url})


def test_ast_limits_are_exact():
    assert s.validate_ast_bounds(nested_not(32)) == (32, 33)
    with pytest.raises(ValueError, match="depth"):
        s.validate_ast_bounds(nested_not(33))

    assert s.validate_ast_bounds(["add"] + [1] * 255) == (1, 256)
    with pytest.raises(ValueError, match="node count"):
        s.validate_ast_bounds(["add"] + [1] * 256)

    padding = 16_384 - len('["eq",1,""]')
    s.validate_ast_bounds(["eq", 1, "a" * padding])
    with pytest.raises(ValueError, match="bytes"):
        s.validate_ast_bounds(["eq", 1, "a" * (padding + 1)])


def test_ast_operator_allowlist_applies_to_drafts_and_revisions():
    for bad in (["eval", "x"], [["var", "x"]], [], {"var": "x"}, "[1, 2", '{"a":1}'):
        with pytest.raises(ValueError, match="AST"):
            s.validate_ast_bounds(bad)
    with pytest.raises(ValidationError, match="unsupported AST operator"):
        s.CompilationPayload(clauses=CLAUSES, rule=["__import__", "os"])
    with pytest.raises(ValidationError, match="unsupported AST operator"):
        revision(rule=["not", ["__import__", "os"]])
    # M7: unparsed JSON-array rule strings must be rejected by CompilationPayload and RevisionCreateRequest
    with pytest.raises(ValidationError, match="AST"):
        s.CompilationPayload(clauses=CLAUSES, rule="[1, 2")
    with pytest.raises(ValidationError, match="AST"):
        revision(rule="[1, 2")
    # String literals inside an AST expression starting with '[' remain allowed
    assert s.validate_ast_bounds(["eq", ["var", "x"], "[literal]"]) == (2, 4)


OVERSIZED = {
    "one long source": lambda: run_request(sources=[{**SOURCE, "text": "a" * 100_000}]),
    "sources over the total": lambda: run_request(sources=[{**SOURCE, "text": "a" * 9_000}] * 3),
    "many sources": lambda: run_request(sources=[{**SOURCE, "text": "a"}] * 1_000),
    "many input fields": lambda: run_request(input_fields=FIELDS * 500),
    "long quote": lambda: revision(clauses=[{**CLAUSES[0], "quote": "q" * 100_000}]),
    "many clauses": lambda: revision(clauses=CLAUSES * 1_000),
    "many clause fields": lambda: revision(clauses=[{**CLAUSES[0], "fields": ["x"] * 10_000}]),
    "long clause field": lambda: revision(clauses=[{**CLAUSES[0], "fields": ["x" * 10_000]}]),
    "many questions": lambda: revision(open_questions=[QUESTION] * 1_000),
    "long answer": lambda: revision(open_questions=[{**QUESTION, "resolved_value": "a" * 100_000}]),
    "nested answer": lambda: revision(open_questions=[{**QUESTION, "resolved_value": ["nested"]}]),
    "long default": lambda: approval(context_defaults={"state_code": "MS", "x": "a" * 100_000}),
    "nested default": lambda: approval(context_defaults={"state_code": "MS", "x": ["nested"]}),
    "many defaults": lambda: approval(context_defaults={"state_code": "MS", **{f"k{i}": 1 for i in range(1_000)}}),
    "nested household": lambda: job(households=[{"id": "h", "inputs": {"people": {"p1": {}}}}]),
    "many job fields": lambda: job(input_fields=FIELDS * 500),
    "long notes": lambda: s.CompilationPayload(notes="n" * 100_000),
    "long abstain reason": lambda: s.CompilationPayload(abstain_reason="n" * 100_000),
}


@pytest.mark.parametrize("name", OVERSIZED)
def test_untrusted_fields_are_size_limited(name: str):
    """M7."""
    with pytest.raises(ValidationError):
        OVERSIZED[name]()


@pytest.mark.parametrize(
    "bad",
    ["a\x00b", "\ud800", b"a\x00b", float("nan"), float("inf"), D("NaN"), D("Infinity"), D("1e400"), 10**400],
    ids=ascii,
)
def test_values_postgres_or_the_hash_cannot_hold_are_rejected(bad):
    """M8 and N5."""
    with pytest.raises(ValidationError):
        revision(rule=["eq", ["var", "x"], bad])
    with pytest.raises(ValidationError):
        revision(open_questions=[{**QUESTION, "resolved_value": bad}])
    with pytest.raises(ValidationError):
        approval(context_defaults={"state_code": "MS", "x": bad})
    with pytest.raises(ValidationError):
        job(households=[{"id": "h", "inputs": {"state_code": bad}}])
    if isinstance(bad, (str, bytes)):
        with pytest.raises(ValidationError):
            run_request(rule_text=bad)


def test_large_integers_do_not_collide_silently():
    """N1: integers outside float64 integer precision must not collapse to the same hash."""
    for bad in (2**53 + 1, 10**20 + 1, 10**99 + 1):
        with pytest.raises(ValidationError, match="precision"):
            revision(rule=["eq", ["var", "x"], bad])
        with pytest.raises(ValidationError, match="precision"):
            approval_hash(rule=["eq", ["var", "x"], bad])
    h = approval_hash(rule=["eq", ["var", "x"], 2**53])
    assert approval_hash(rule=["eq", ["var", "x"], 2**53 + 2]) != h

    # L2: Decimal values serialize cleanly through normalize_json / canonical_json,
    # reject >2**53 precision loss, and preserve exact Decimal on cost_usd/total_cost_usd.
    with pytest.raises(ValueError, match="precision"):
        s.normalize_json(D("10000000000000001"))
    assert s.normalize_json(D("12.0")) == 12
    assert s.normalize_json(D("1.5")) == 1.5
    assert s.canonical_json({"a": D("1.5"), "b": D("12.0")}) == '{"a":1.5,"b":12}'
    resp = s.RunResponse(
        id=RUN_ID,
        status="DRAFTING",
        jurisdiction="MS",
        period="2026-10",
        total_cost_usd=D("0.05"),
        created_at="2026-12-22T00:00:00Z",
        updated_at="2026-12-22T00:00:00Z",
    )
    assert resp.total_cost_usd == D("0.05")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from contracts.api import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)
    app.post("/revisions")(accept_revision)
    client = TestClient(app, raise_server_exceptions=False)
    body = '{"base_compilation_id":"' + COMP_ID + '","clauses":' + json.dumps(CLAUSES) + ',"rule":["eq",["var","x"],9007199254740993]}'
    response = client.post("/revisions", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422
    assert s.ErrorResponse.model_validate(response.json()).code == "VALIDATION_ERROR"


def test_n8_bounds_and_api_error_handlers():
    """N8: bounds on response/event models, duplicate stripped keys, negative cost, and error handler edge cases."""
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from contracts.api import app as contract_app
    from contracts.api import install_error_handlers

    with pytest.raises(ValidationError):
        s.RunStepEvent(
            step_index=0,
            step_type="INDEX_SENTENCES",
            status="COMPLETE",
            payload={"blob": "x" * 20_000},
            created_at="2026-12-22T00:00:00Z",
        )
    with pytest.raises(ValidationError):
        s.CompilationResponse(
            id=COMP_ID,
            run_id=RUN_ID,
            revision=1,
            source_origin="LLM_DRAFT",
            clauses=CLAUSES,
            rule=RULE,
            open_questions=[],
            unmapped_sentences=[],
            checker_valid=True,
            checker_warnings=["w"] * 101,
            created_at="2026-12-22T00:00:00Z",
        )
    with pytest.raises(ValidationError):
        s.RunResponse(
            id=RUN_ID,
            status="DRAFTING",
            jurisdiction="MS",
            period="2026-10",
            total_cost_usd=D("-1"),
            created_at="2026-12-22T00:00:00Z",
            updated_at="2026-12-22T00:00:00Z",
        )
    with pytest.raises(ValidationError):
        approval(context_defaults={"state_code": "MS", "a": 1, " a ": 2})
    with pytest.raises(ValidationError):
        s.SourceExcerpt.model_validate({**SOURCE, "accessed": "abcd"})

    client = TestClient(contract_app, raise_server_exceptions=False)
    blank_key = client.post("/runs", json=run_request().model_dump(mode="json"), headers={"Idempotency-Key": "   "})
    assert blank_key.status_code == 422
    assert blank_key.headers.get("X-AGPL-Source") == "/api/source"

    method_not_allowed = client.delete("/health")
    assert method_not_allowed.status_code == 405
    assert method_not_allowed.headers.get("X-AGPL-Source") == "/api/source"
    assert "allow" in {k.lower() for k in method_not_allowed.headers}

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/conflict")
    def conflict():
        raise HTTPException(status_code=409, detail="stale hash")

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret-internal-trace")

    err_client = TestClient(app, raise_server_exceptions=False)
    r409 = err_client.get("/conflict")
    assert r409.status_code == 409
    assert s.ErrorResponse.model_validate(r409.json()).code == "CONFLICT"
    assert r409.headers.get("X-AGPL-Source") == "/api/source"

    r500 = err_client.get("/boom")
    assert r500.status_code == 500
    assert s.ErrorResponse.model_validate(r500.json()).code == "INTERNAL_ERROR"
    assert "secret-internal-trace" not in r500.text
    assert r500.headers.get("X-AGPL-Source") == "/api/source"


INVALID_BODIES = {
    "nested 990": '{"rule":' + '["not",' * 990 + "true" + "]" * 990 + "}",
    "nested 50000": '{"rule":' + "[" * 50_000 + "]" * 50_000 + "}",
    "NaN": '{"rule":["eq",["var","x"],NaN]}',
    "NUL": '{"rule":["eq",["var","x"],"\\u0000"]}',
    "surrogate key": '{"\\ud800":1}',
    "not JSON": "{not json",
}


@pytest.mark.parametrize("name", INVALID_BODIES)
def test_invalid_bodies_get_an_error_response_not_a_500(name: str):
    """M8: the shared handlers must not echo input that cannot be serialised."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from contracts.api import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)

    app.post("/revisions")(accept_revision)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/revisions", content=INVALID_BODIES[name], headers={"content-type": "application/json"})
    assert response.status_code in {400, 422}, response.text[:200]
    assert s.ErrorResponse.model_validate(response.json()).code
    assert response.headers.get("X-AGPL-Source") == "/api/source"
    assert len(response.content) < 10_000


def accept_revision(body: s.RevisionCreateRequest) -> dict:
    return {}


def test_engine_jobs_run_only_the_live_version():
    """M9."""
    assert job().engine_version == s.LIVE_ENGINE_VERSION == "2.239.23"
    for version in ("2.239.12", "2.0.0", "v2.239.23", None):
        with pytest.raises(ValidationError):
            job(engine_version=version)
    built = job()
    with pytest.raises(ValidationError):
        built.engine_version = "9.9.9"
    with pytest.raises((AttributeError, TypeError, ValidationError)):
        built.households.append(built.households[0])


def test_household_limit_is_100_unless_the_server_marks_a_preset():
    """M9."""
    rows = [{"id": str(i), "inputs": {"ms_ccpp_countable_income": i}} for i in range(253)]
    assert len(job(households=rows[:100]).households) == 100
    with pytest.raises(ValidationError, match="100"):
        job(households=rows[:101])
    assert len(job(households=rows[:252], is_preset=True).households) == 252
    with pytest.raises(ValidationError):
        job(households=rows, is_preset=True)


def test_context_defaults_need_a_real_state_code():
    for bad in (None, "M", "!!", "MSX", 12):
        with pytest.raises(ValidationError, match="state_code"):
            approval(context_defaults={"state_code": bad})
    with pytest.raises(ValidationError, match="state_code"):
        approval(context_defaults={})
    assert approval(context_defaults={"state_code": " ms "}).context_defaults == {"state_code": "MS"}


@pytest.mark.parametrize("period", ["abcd", "0000-01", "2026-99", "2026-1", "2026-10-45", "../../x", "20261"])
def test_period_format(period: str):
    """L3."""
    with pytest.raises(ValidationError, match="period"):
        run_request(period=period)


def test_code_and_hash_formats():
    """L3."""
    assert run_request(period="2026").period == "2026"
    assert run_request(jurisdiction="nj").jurisdiction == "NJ"
    for bad in ("!!", "M", "MSX"):
        with pytest.raises(ValidationError, match="jurisdiction"):
            run_request(jurisdiction=bad)
    for bad in ("z" * 64, "a" * 63, "A" * 64):
        with pytest.raises(ValidationError, match="approval_hash"):
            approval(approval_hash=bad)


def test_engine_timeout_fits_inside_the_lease():
    """M3: 215.3 s is the slowest batch in HLD section 2."""
    assert 215.3 < s.ENGINE_CHUNK_TIMEOUT_SECONDS < s.LEASE_TTL_SECONDS


# ---------------------------------------------------------------------------
# 2. Approval hash, household fingerprint, export
# ---------------------------------------------------------------------------


def test_approval_hash_changes_with_every_target_field():
    """M4: a new target field without a mutation here fails the test."""
    mutations = {
        "schema_version": "2020-01-01.v0",
        "compilation_id": RUN_ID,
        "clauses": [{**CLAUSES[0], "quote": "85% of the State Median Income"}],
        "rule": ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 52035.45, 12]], True, False],
        "open_questions": [{**QUESTION, "resolved_value": False}],
        "context_defaults": {"state_code": "NJ", "household_shape": "single_unit"},
        "output_variable": {**OUTPUT, "type": "float"},
        "input_fields": [{**FIELDS[0], "entity": "person"}, FIELDS[1]],
        "rule_text": "Other rule text",
        "sources": [{**SOURCE, "text": "Changed statute text."}],
        "period": "2025-10",
        "jurisdiction": "NJ",
    }
    assert set(mutations) == set(s.ApprovalTarget.model_fields)
    base = approval_hash()
    for field, value in mutations.items():
        assert approval_hash(**{field: value}) != base, field


def test_approval_covers_everything_that_decides_the_result():
    """M4: nothing the server evaluates, or the person answers, sits outside the hash."""
    evaluated = {"rule_text", "sources", "output_variable", "input_fields", "jurisdiction", "period"}
    assert evaluated <= set(s.ApprovalTarget.model_fields)
    assert set(s.RunCreateRequest.model_fields) - evaluated == {"case_id", "use_cached_preset"}
    with pytest.raises(ValidationError, match="question_answers"):
        approval(question_answers={"Q1": True})


def test_browser_number_format_gives_the_same_hash():
    """H1 and M5: JavaScript sends 25.0 back as 25."""
    python_text = '{"rule":["mul",["var","x"],25.0],"context_defaults":{"state_code":"NJ","rent":1200.0}}'
    browser_text = '{"rule":["mul",["var","x"],25],"context_defaults":{"state_code":"NJ","rent":1200}}'
    assert approval_hash(**json.loads(python_text)) == approval_hash(**json.loads(browser_text))


@pytest.mark.parametrize(
    "left, right",
    [
        ({"rule": ["le", ["var", "x"], 12]}, {"rule": ["le", ["var", "x"], 12.0]}),
        ({"rule": ["le", ["var", "x"], 0]}, {"rule": ["le", ["var", "x"], -0.0]}),
        ({"rule": ["le", ["var", "x"], 1e99]}, {"rule": ["le", ["var", "x"], 10**99]}),
        ({"jurisdiction": "MS"}, {"jurisdiction": " ms "}),
        ({"context_defaults": {"state_code": "MS"}}, {"context_defaults": {"state_code": " ms "}}),
        ({"context_defaults": {"state_code": "MS", "a": 1}}, {"context_defaults": {"a": 1.0, "state_code": "MS"}}),
        ({"rule_text": "caf\u00e9"}, {"rule_text": "cafe\u0301"}),
        ({"compilation_id": COMP_ID}, {"compilation_id": uuid.UUID(COMP_ID)}),
    ],
)
def test_equal_targets_hash_equally(left, right):
    """M5."""
    assert approval_hash(**left) == approval_hash(**right)


def test_different_values_do_not_collide():
    """M5: normalising must not merge values the engine treats differently."""
    literals = [True, 1, "1", None, False, 0, "0", 0.1, 0.1 + 0.2, 0.3, 52034.45, 2**53 - 1, 2**53 - 2]
    hashes = {approval_hash(rule=["eq", ["var", "x"], value]) for value in literals}
    assert len(hashes) == len(literals)


def test_a_missing_rule_cannot_be_approved():
    """L4."""
    with pytest.raises(ValidationError, match="rule"):
        approval_hash(rule=None)


def test_household_fingerprint_includes_the_declared_entity():
    """H5: the same inputs under another entity give another engine result."""
    inputs = {"ms_ccpp_countable_income": 3000.0, "state_code": "MS"}
    wrong = [{**FIELDS[0], "entity": "person"}, FIELDS[1]]
    base = s.compute_household_fingerprint(inputs, FIELDS)
    assert re.fullmatch("[0-9a-f]{64}", base)
    assert s.compute_household_fingerprint(inputs, wrong) != base
    assert s.compute_household_fingerprint({**inputs, "ms_ccpp_countable_income": 3000.01}, FIELDS) != base
    assert s.compute_household_fingerprint({"state_code": "MS", "ms_ccpp_countable_income": 3000}, FIELDS[::-1]) == base
    with pytest.raises(ValueError, match="undeclared"):
        s.compute_household_fingerprint({"undeclared": 1}, FIELDS)


def test_declared_fields_must_match_the_engine():
    """H5 and N6."""
    engine = s.EngineVariablesResponse(engine_version="2.239.23", output_variables=[OUTPUT], input_fields=FIELDS)
    s.check_declared_fields(run_request(), engine)
    for changes, message in (
        ({"input_fields": [{**FIELDS[0], "entity": "person"}]}, "ms_ccpp_countable_income"),
        ({"input_fields": [{**FIELDS[0], "type": "int"}]}, "ms_ccpp_countable_income"),
        ({"input_fields": [{**FIELDS[0], "unit": "USD/year"}]}, "ms_ccpp_countable_income"),
        ({"input_fields": [FIELDS[0], FIELDS[0], FIELDS[1]]}, "duplicate"),
        ({"input_fields": [{**FIELDS[0], "name": "made_up"}]}, "made_up"),
        ({"output_variable": {**OUTPUT, "entity": "person"}}, "ms_ccpp_income_eligible"),
    ):
        with pytest.raises(ValueError, match=message):
            s.check_declared_fields(run_request(**changes), engine)


def test_historical_fix_findings_need_the_disclosure():
    """M11."""
    s.FindingRow.model_validate(finding())
    with pytest.raises(ValidationError, match="preset_disclosure"):
        s.FindingRow.model_validate(finding(review_label="KNOWN_HISTORICAL_FIX"))
    s.FindingRow.model_validate(finding(review_label="KNOWN_HISTORICAL_FIX", preset_disclosure="Known, already-fixed defect"))


def test_export_proves_what_was_approved():
    """M11: a bundle whose contents do not match its hash is refused."""
    bundle = {
        "run_id": RUN_ID,
        "approval_hash": approval_hash(),
        "target": target(),
        "engine_versions": ["2.239.23", "2.239.12"],
        "findings": [finding()],
        "data_origin": "LIVE_ENGINE",
        "exported_at": "2026-12-22T00:00:00Z",
    }
    exported = json.loads(s.ExportBundle.model_validate(bundle).model_dump_json())
    s.ExportBundle.model_validate(exported)
    exported["target"]["rule"][1][2][1] = 5203.445
    with pytest.raises(ValidationError, match="approval_hash"):
        s.ExportBundle.model_validate(exported)
    with pytest.raises(ValidationError, match="engine_versions"):
        s.ExportBundle.model_validate({**bundle, "engine_versions": ["9.9.9"]})
    with pytest.raises(ValidationError, match="preset_disclosure"):
        s.ExportBundle.model_validate(
            {**bundle, "findings": [finding(review_label="KNOWN_HISTORICAL_FIX", preset_disclosure="Fixed in 2.239.23")]}
        )


# ---------------------------------------------------------------------------
# 3. OpenAPI
# ---------------------------------------------------------------------------


def _spec() -> dict:
    return json.loads((REPO_ROOT / "contracts" / "openapi.json").read_text(encoding="utf-8"))


def _operations(spec: dict) -> dict[str, dict]:
    return {f"{method.upper()} {path}": op for path, item in spec["paths"].items() for method, op in item.items()}


def _schema_name(response: dict, media_type: str = "application/json") -> str:
    return response["content"][media_type]["schema"]["$ref"].rsplit("/", 1)[-1]


def test_openapi_json_is_generated_from_code():
    """M10 and M12: run `python scripts/export_openapi.py` after changing a contract."""
    from contracts.api import render_openapi

    assert (REPO_ROOT / "contracts" / "openapi.json").read_text(encoding="utf-8") == render_openapi()
    assert _spec()["info"]["version"] == s.CONTRACT_SCHEMA_VERSION not in {"2026-12-22.v1", "2026-12-22.v2"}


def test_openapi_lets_a_browser_approve_without_hashing():
    """H1: draft, id, server-computed hash, progress, presets and variables are all served."""
    operations = _operations(_spec())
    returns = {
        "POST /runs/{run_id}/revisions": ("201", "CompilationResponse"),
        "GET /runs/{run_id}/compilations/{compilation_id}": ("200", "CompilationResponse"),
        "POST /runs/{run_id}/approval-preview": ("200", "ApprovalPreviewResponse"),
        "POST /runs/{run_id}/approve": ("200", "RunResponse"),
        "GET /runs/{run_id}/job": ("200", "EngineJobResponse"),
        "GET /engine/variables": ("200", "EngineVariablesResponse"),
    }
    for name, (code, model) in returns.items():
        assert _schema_name(operations[name]["responses"][code]) == model
    presets = operations["GET /presets"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert presets["items"]["$ref"].endswith("/PresetResponse")

    schemas = _spec()["components"]["schemas"]
    draft = {"id", "run_id", "revision", "source_origin", "clauses", "rule", "open_questions", "unmapped_sentences"}
    assert draft | {"checker_valid", "checker_warnings", "abstain", "abstain_reason", "notes"} <= set(
        schemas["CompilationResponse"]["required"] | schemas["CompilationResponse"]["properties"].keys()
    )
    assert set(schemas["ApprovalPreviewResponse"]["required"]) == {"approval_hash", "target"}
    assert set(schemas["ApprovalPreviewRequest"]["properties"]) == {"compilation_id", "context_defaults"}
    assert {"queue_position", "progress_done", "attempt"} <= set(schemas["EngineJobResponse"]["properties"])


def test_openapi_matches_the_design():
    """M10."""
    spec = _spec()
    schemas = spec["components"]["schemas"]
    operations = _operations(spec)
    for name, operation in operations.items():
        for code, response in operation["responses"].items():
            assert "X-AGPL-Source" in response["headers"], f"{name} {code}"
            if not code.startswith("2"):
                assert _schema_name(response) == "ErrorResponse", f"{name} {code}"
        if "{run_id}" in name:
            assert {"404", "422"} <= set(operation["responses"]), name
        for parameter in operation.get("parameters", []):
            if parameter["in"] == "path":
                if name == "GET /presets/{case_id}/extras" and parameter["name"] == "case_id":
                    assert parameter["schema"]["type"] == "string", name
                else:
                    assert parameter["schema"]["format"] == "uuid", name
    assert {"201", "402", "409", "413", "422", "429"} <= set(operations["POST /runs"]["responses"])
    assert "409" in operations["POST /runs/{run_id}/approve"]["responses"]
    assert {"409", "429"} <= set(operations["POST /runs/{run_id}/execute"]["responses"])

    events = operations["GET /runs/{run_id}/events"]
    assert list(events["responses"]["200"]["content"]) == ["text/event-stream"]
    assert _schema_name(events["responses"]["200"], "text/event-stream") == "RunStepEvent"
    assert "Last-Event-ID" in {p["name"] for p in events["parameters"]}
    assert "Idempotency-Key" in {p["name"] for p in operations["POST /runs"]["parameters"]}

    used, pending = set(), [spec["paths"]]
    while pending:
        for name in re.findall(r'"#/components/schemas/([^"]+)"', json.dumps(pending.pop())):
            if name not in used:
                used.add(name)
                pending.append(schemas[name])
    assert used == set(schemas)

    # M1: object maps must emit maxProperties: 64, never maxLength on an object schema.
    for schema_name, prop_name in (
        ("ApprovalPreviewRequest", "context_defaults"),
        ("ApprovalRequest", "context_defaults"),
        ("ApprovalTarget", "context_defaults"),
        ("FindingRow", "left_inputs"),
        ("FindingRow", "right_inputs"),
        ("RunStepEvent", "payload"),
    ):
        prop_schema = schemas[schema_name]["properties"][prop_name]
        assert prop_schema.get("maxProperties") == 64, f"{schema_name}.{prop_name}"
        assert "maxLength" not in prop_schema, f"{schema_name}.{prop_name}"
    hh_inputs_schema = s.HouseholdInputRow.model_json_schema()["properties"]["inputs"]
    assert hh_inputs_schema.get("maxProperties") == 64
    assert "maxLength" not in hh_inputs_schema
    for schema_name, schema_def in schemas.items():
        for prop_name, prop_def in schema_def.get("properties", {}).items():
            if prop_def.get("type") == "object":
                assert "maxLength" not in prop_def, f"{schema_name}.{prop_name}"

    with pytest.raises(ValidationError):
        approval(context_defaults={"state_code": "MS", **{f"k{i}": 1 for i in range(64)}})
    with pytest.raises(ValidationError):
        s.RunStepEvent(
            step_index=0,
            step_type="INDEX_SENTENCES",
            status="COMPLETE",
            payload={f"k{i}": i for i in range(65)},
            created_at="2026-12-22T00:00:00Z",
        )


# ---------------------------------------------------------------------------
# 4. SQL text against the Python enums
# ---------------------------------------------------------------------------


DDL = (REPO_ROOT / "db" / "migrations" / "001_init.sql").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "table, column, expected",
    [
        ("runs", "status", s.RunStatus),
        ("runs", "data_origin", s.DataOrigin),
        ("run_steps", "step_type", s.StepType),
        ("run_steps", "status", s.StepStatus),
        ("compilations", "source_origin", s.SourceOrigin),
        ("engine_jobs", "status", s.EngineJobStatus),
        ("engine_jobs", "engine_version", {s.LIVE_ENGINE_VERSION}),
        ("engine_results", "engine_version", {"2.239.23", "2.239.12"}),
        ("engine_results", "engine_version", s.ALLOWED_ENGINE_VERSIONS),
        ("engine_results", "data_origin", s.DataOrigin),
        ("findings", "review_label", s.ReviewLabel),
        ("findings", "data_origin", s.DataOrigin),
        ("spend_ledger", "status", s.SpendStatus),
    ],
)
def test_sql_lists_match_the_python_enums(table, column, expected):
    """M12."""
    body = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", DDL, re.S).group(1)
    values = re.search(rf"\b{column} IN \((.*?)\)", body, re.S).group(1)
    assert set(re.findall(r"'([^']+)'", values)) == {getattr(item, "value", item) for item in expected}


# ---------------------------------------------------------------------------
# 5. PostgreSQL behaviour
# ---------------------------------------------------------------------------


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_database = pytest.mark.skipif(
    not TEST_DATABASE_URL and not os.environ.get("CI"), reason="TEST_DATABASE_URL not set"
)
CAPS = (s.RUN_SPEND_CAP_USD, s.DAILY_SPEND_CAP_USD, s.GLOBAL_SPEND_CAP_USD)


def require_local_database(url: str | None) -> str:
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set in CI")
    parsed = urlparse(url)
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or "host" in parse_qs(parsed.query):
        pytest.fail("TEST_DATABASE_URL must name a local server")
    return url


def test_database_tests_refuse_remote_servers():
    """L6."""
    assert require_local_database("postgresql://postgres:x@127.0.0.1:5432/postgres")
    remote = ("postgresql://u:p@db.example.com/db", "postgresql:///db", "postgresql://u@localhost/db?host=db.example.com")
    for url in (None, "", *remote):
        with pytest.raises(pytest.fail.Exception):
            require_local_database(url)


@asynccontextmanager
async def database():
    import asyncpg

    url = require_local_database(TEST_DATABASE_URL)
    schema = f"test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(url)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        async with asyncpg.create_pool(url, min_size=1, max_size=20, server_settings={"search_path": schema}) as pool:
            await pool.execute(DDL)
            yield pool
    finally:
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.close()


async def refused(pool, query, *args) -> str:
    """Run a statement that a constraint, trigger or function must refuse."""
    import asyncpg

    with pytest.raises((asyncpg.IntegrityConstraintViolationError, asyncpg.RaiseError)) as caught:
        await pool.fetch(query, *args)
    return str(caught.value)


async def add_run(pool, request: s.RunCreateRequest | None = None) -> uuid.UUID:
    run_id = uuid.uuid4()
    r = (request or run_request()).model_dump(mode="json")
    await pool.execute(
        """
        INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json, output_var_json,
                          input_fields_json, jurisdiction, period, lease_owner, lease_expires_at)
        VALUES ($1, $2, $3, 'DRAFTING', $4, $5, $6, $7, $8, $9, 'worker-1', now() + interval '5 minutes')
        """,
        run_id, str(run_id), HASH, r["rule_text"], json.dumps(r["sources"]), json.dumps(r["output_variable"]),
        json.dumps(r["input_fields"]), r["jurisdiction"], r["period"],
    )
    return run_id


async def add_compilation(pool, run_id, rule=RULE, number=1) -> uuid.UUID:
    compilation_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO compilations (id, run_id, revision, source_origin, clauses_json, rule_ast_json,
                                  open_questions_json, checker_valid)
        VALUES ($1, $2, $3, 'LLM_DRAFT', $4, $5, $6, TRUE)
        """,
        compilation_id, run_id, number, json.dumps(CLAUSES), json.dumps(rule), json.dumps([QUESTION]),
    )
    return compilation_id


async def add_approval(pool, run_id, compilation_id=None, h=HASH, defaults='{"state_code": "MS"}') -> uuid.UUID:
    if compilation_id is None:
        compilation_id = await add_compilation(pool, run_id)
    approval_id = uuid.uuid4()
    await pool.execute(ADD_APPROVAL, approval_id, run_id, compilation_id, h, defaults)
    return approval_id


ADD_APPROVAL = (
    "INSERT INTO approvals (id, run_id, compilation_id, approval_hash, context_defaults_json) VALUES ($1, $2, $3, $4, $5)"
)
ADD_JOB = "INSERT INTO engine_jobs (id, run_id, approval_hash, engine_version, status) VALUES ($1, $2, $3, $4, $5)"
ADD_RESULT = (
    "INSERT INTO engine_results (engine_version, period, output_var_name, household_fingerprint, output_json, data_origin)"
    " VALUES ($1, $2, $3, $4, 'true', $5)"
)
ADD_FINDING = (
    "INSERT INTO findings (id, run_id, approval_hash, pair_id, left_fingerprint, right_fingerprint, changed_field,"
    " engine_outputs_json, review_label, data_origin)"
    " VALUES ($1, $2, $3, $4, $5, $5, 'x', '{}', 'NEEDS_REVIEW', 'LIVE_ENGINE')"
)
RESERVE = "SELECT * FROM reserve_spend($1, 'p', $2, $3, $4, $5, $6)"
MARK = "UPDATE spend_ledger SET status = $2, actual_usd = $3 WHERE id = $1"


async def reserve(pool, run_id, amount="0.05", caps=CAPS, model="m"):
    return await pool.fetchrow(RESERVE, run_id, model, D(amount), *caps)


async def add_spend(pool, run_id, amount, status, age="0 days"):
    await pool.execute(
        f"""
        INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, actual_usd, status, expires_at, created_at)
        VALUES ($1, 'p', 'old', $2, $3, $4, now(), now() - interval '{age}')
        """,
        run_id, D(amount), D(amount) if status == "SETTLED" else None, status,
    )


@needs_database
@pytest.mark.asyncio
async def test_migration_can_be_applied_twice():
    async with database() as pool:
        await pool.execute(DDL)


@needs_database
@pytest.mark.asyncio
async def test_engine_results_key_and_origin():
    """H5 and M9."""
    async with database() as pool:
        household = "c" * 64
        await pool.execute("INSERT INTO households (fingerprint, inputs_json) VALUES ($1, '{}')", household)
        rows = [
            ("2.239.23", "2026-10", "ms_ccpp_income_eligible", household, "LIVE_ENGINE"),
            ("2.239.23", "2025-10", "ms_ccpp_income_eligible", household, "LIVE_ENGINE"),
            ("2.239.23", "2026-10", "snap", household, "LIVE_ENGINE"),
            ("2.239.12", "2026-10", "ms_ccpp_income_eligible", household, "SEEDED_HISTORICAL_CACHE"),
        ]
        for row in rows:
            await pool.execute(ADD_RESULT, *row)
        assert "duplicate key" in await refused(pool, ADD_RESULT, *rows[0])
        await refused(pool, ADD_RESULT, "9.9.9", "2026-10", "snap", household, "SEEDED_HISTORICAL_CACHE")
        await refused(pool, ADD_RESULT, "2.239.12", "2026-10", "snap", household, "LIVE_ENGINE")


@needs_database
@pytest.mark.asyncio
async def test_rejected_households_are_not_cached():
    """H5: a rejection has no place in the shared table, so no later run can reuse one."""
    async with database() as pool:
        household = "c" * 64
        await pool.execute("INSERT INTO households (fingerprint, inputs_json) VALUES ($1, '{}')", household)
        columns = await pool.fetch(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = 'engine_results'"
        )
        assert {c[0] for c in columns}.isdisjoint({"status", "message"})
        await pool.execute(ADD_RESULT, "2.239.23", "2026-10", "snap", household, "LIVE_ENGINE")
        await refused(pool, "UPDATE engine_results SET output_json = NULL")
        await refused(
            pool,
            "INSERT INTO engine_results (engine_version, period, output_var_name, household_fingerprint, output_json, data_origin)"
            " VALUES ('2.239.23', '2026-10', 'bad_null', $1, 'null'::jsonb, 'LIVE_ENGINE')",
            household,
        )


@needs_database
@pytest.mark.asyncio
async def test_job_lease_attempt_and_retry_rules():
    """M2 and M9."""
    async with database() as pool:
        run_id, job_id = await add_run(pool), uuid.uuid4()
        await add_approval(pool, run_id)
        await refused(pool, ADD_JOB, job_id, run_id, HASH, "2.239.12", "QUEUED")
        await refused(pool, ADD_JOB, job_id, run_id, HASH, "2.239.23", "LEASED")
        await refused(pool, ADD_JOB, job_id, run_id, "not-a-hash", "2.239.23", "QUEUED")
        await refused(pool, ADD_JOB, job_id, run_id, "f" * 64, "2.239.23", "QUEUED")
        await pool.execute(ADD_JOB, job_id, run_id, HASH, "2.239.23", "QUEUED")
        await refused(pool, ADD_JOB, uuid.uuid4(), run_id, HASH, "2.239.23", "QUEUED")

        claim = (
            "UPDATE engine_jobs SET status = 'LEASED', attempt = attempt + 1, lease_owner = 'w',"
            " lease_expires_at = now() - interval '1 second' WHERE status = 'QUEUED'"
        )
        reclaim = "UPDATE engine_jobs SET status = 'QUEUED' WHERE status = 'LEASED' AND lease_expires_at < now()"
        for _ in range(s.MAX_ATTEMPTS):
            await pool.execute(claim)
            assert await pool.execute(reclaim) == "UPDATE 1"
        await refused(pool, claim)
        await pool.execute("UPDATE engine_jobs SET status = 'FAILED'")
        await pool.execute("UPDATE engine_jobs SET status = 'QUEUED', attempt = 0 WHERE status = 'FAILED'")
        await pool.execute(claim)

        await pool.execute("UPDATE engine_jobs SET progress_total = 252, progress_done = 252")
        await refused(pool, "UPDATE engine_jobs SET progress_done = 253")


@needs_database
@pytest.mark.asyncio
async def test_drafting_runs_always_have_a_lease():
    """M2."""
    async with database() as pool:
        run_id = await add_run(pool)
        await refused(pool, "UPDATE runs SET lease_expires_at = NULL")
        await refused(pool, "UPDATE runs SET lease_owner = NULL")
        await pool.execute("UPDATE runs SET attempt = $1 WHERE id = $2", s.MAX_ATTEMPTS, run_id)
        await refused(pool, "UPDATE runs SET attempt = attempt + 1")
        await pool.execute("UPDATE runs SET status = 'FAILED', lease_owner = NULL, lease_expires_at = NULL")


@needs_database
@pytest.mark.asyncio
async def test_approval_hash_survives_storage():
    """M4 and M5: the hash recomputed from stored rows equals the approved one."""
    async with database() as pool:
        numbers = [52034.45, 0.0, -0.0, 25.0, 12, 1e15, 1e16, 1e18, 1e99, 1e-7, 0.1 + 0.2, 1.7976931348623157e308]
        rule = revision(rule=["max", ["var", "ms_ccpp_countable_income"], *numbers]).rule
        run_id = await add_run(pool)
        compilation_id = await add_compilation(pool, run_id, rule)
        defaults = approval(context_defaults={"state_code": "ms", "limit": 1e18}).context_defaults
        approved = approval_hash(compilation_id=compilation_id, rule=rule, context_defaults=defaults)
        await pool.execute(ADD_APPROVAL, uuid.uuid4(), run_id, compilation_id, approved, json.dumps(defaults))

        row = await pool.fetchrow(
            "SELECT * FROM approvals a JOIN compilations c ON c.id = a.compilation_id JOIN runs r ON r.id = a.run_id"
        )
        assert row["approval_hash"] == s.compute_approval_hash(
            {
                "compilation_id": row["compilation_id"],
                "clauses": json.loads(row["clauses_json"]),
                "rule": json.loads(row["rule_ast_json"]),
                "open_questions": json.loads(row["open_questions_json"]),
                "context_defaults": json.loads(row["context_defaults_json"]),
                "output_variable": json.loads(row["output_var_json"]),
                "input_fields": json.loads(row["input_fields_json"]),
                "rule_text": row["rule_text"],
                "sources": json.loads(row["sources_json"]),
                "period": row["period"],
                "jurisdiction": row["jurisdiction"],
            }
        )


@needs_database
@pytest.mark.asyncio
async def test_approved_content_cannot_be_edited():
    """M4 and N3."""
    async with database() as pool:
        run_id = await add_run(pool)
        first = await add_compilation(pool, run_id)
        await pool.execute(ADD_APPROVAL, uuid.uuid4(), run_id, first, HASH, '{"state_code": "MS"}')
        await pool.execute("UPDATE runs SET active_compilation_id = $1, approved_hash = $2", first, HASH)
        for change in (
            "period = '2025-01'",
            "jurisdiction = 'NJ'",
            "rule_text = 'other'",
            "output_var_json = '{}'",
            "input_fields_json = '[1]'",
            "sources_json = '[1]'",
            "idempotency_key = 'tampered'",
            f"request_hash = '{'b' * 64}'",
            "data_origin = 'RECORDED_TRACE'",
        ):
            assert "immutable" in await refused(pool, f"UPDATE runs SET {change}"), change
        assert "immutable" in await refused(pool, "UPDATE compilations SET rule_ast_json = '1'")
        assert "immutable" in await refused(pool, "UPDATE approvals SET reviewer_label = 'someone else'")
        await refused(pool, "DELETE FROM approvals")
        await refused(pool, "DELETE FROM compilations WHERE id = $1", first)
        await refused(pool, "UPDATE runs SET approved_hash = $1", "e" * 64)
        await refused(pool, "UPDATE runs SET approved_hash = 'abc'")

        # Cannot switch active compilation or clear approved_hash while executing, or enter execution unapproved.
        await pool.execute("UPDATE runs SET status = 'RUNNING_ENGINE'")
        second = await add_compilation(pool, run_id, number=2)
        await refused(pool, "UPDATE runs SET active_compilation_id = $1, approved_hash = NULL", second)
        await pool.execute("UPDATE runs SET status = 'AWAITING_APPROVAL'")
        await refused(pool, "UPDATE runs SET active_compilation_id = $1", second)
        await pool.execute("UPDATE runs SET active_compilation_id = $1, approved_hash = NULL", second)
        await refused(pool, "UPDATE runs SET status = 'COMPLETE'")
        await pool.execute("UPDATE runs SET status = 'AWAITING_APPROVAL', updated_at = now()")

        # H12: COMPLETE runs cannot be reverted to AWAITING_APPROVAL, have approved_hash cleared, or switch compilations.
        await pool.execute("UPDATE runs SET active_compilation_id = $1, approved_hash = $2", first, HASH)
        await pool.execute("UPDATE runs SET status = 'COMPLETE'")
        await refused(pool, "UPDATE runs SET status = 'AWAITING_APPROVAL', approved_hash = NULL")
        await refused(pool, "UPDATE runs SET status = 'AWAITING_APPROVAL'")
        await refused(pool, "UPDATE runs SET active_compilation_id = $1, approved_hash = NULL", second)
        await pool.execute(ADD_APPROVAL, uuid.uuid4(), run_id, first, "e" * 64, '{"state_code": "MS"}')
        await refused(pool, "UPDATE runs SET approved_hash = $1", "e" * 64)

        # run_steps are append-only, and runs enforce jurisdiction/period format in SQL.
        await pool.execute("INSERT INTO run_steps (run_id, step_index, step_type, status) VALUES ($1, 0, 'INDEX_SENTENCES', 'COMPLETE')", run_id)
        await refused(pool, "UPDATE run_steps SET status = 'FAILED'")
        await refused(pool, "DELETE FROM run_steps")
        await refused(pool, "INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json, output_var_json, input_fields_json, jurisdiction, period) VALUES ($1, $2, $3, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', '!!', '2026-10')", uuid.uuid4(), str(uuid.uuid4()), HASH)
        await refused(pool, "INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json, output_var_json, input_fields_json, jurisdiction, period) VALUES ($1, $2, $3, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', 'MS', 'not-a-period')", uuid.uuid4(), str(uuid.uuid4()), HASH)


@needs_database
@pytest.mark.asyncio
async def test_approval_rows_are_checked():
    """M6, L1 and L2."""
    async with database() as pool:
        run_id, other_run = await add_run(pool), await add_run(pool)
        compilation_id = await add_compilation(pool, run_id)
        states = [f'{{"state_code": {value}}}' for value in ("null", '["MS"]', "12345", '"M"', '"  "', '"!!"', '"ms"')]
        for defaults in (*states, "{}", "[]", '"MS"', "null"):
            await refused(pool, ADD_APPROVAL, uuid.uuid4(), run_id, compilation_id, HASH, defaults)
        good = '{"state_code": "MS"}'
        await refused(pool, ADD_APPROVAL, uuid.uuid4(), other_run, compilation_id, HASH, good)
        await pool.execute(ADD_APPROVAL, uuid.uuid4(), run_id, compilation_id, HASH, good)
        await refused(pool, ADD_APPROVAL, uuid.uuid4(), run_id, compilation_id, HASH, good)

        await refused(pool, "UPDATE runs SET active_compilation_id = $1 WHERE id = $2", uuid.uuid4(), run_id)
        await refused(pool, "UPDATE runs SET active_compilation_id = $1 WHERE id = $2", compilation_id, other_run)
        await pool.execute("UPDATE runs SET active_compilation_id = $1 WHERE id = $2", compilation_id, run_id)
        # L1: deleting an unspent run with run_steps still cascades, while direct run_steps delete is refused.
        await pool.execute("INSERT INTO run_steps (run_id, step_index, step_type, status) VALUES ($1, 0, 'INDEX_SENTENCES', 'COMPLETE')", run_id)
        await refused(pool, "DELETE FROM run_steps WHERE run_id = $1", run_id)
        await pool.execute("DELETE FROM runs WHERE id = $1", run_id)
        assert await pool.fetchval("SELECT count(*) FROM approvals") == 0
        assert await pool.fetchval("SELECT count(*) FROM run_steps WHERE run_id = $1", run_id) == 0


@needs_database
@pytest.mark.asyncio
async def test_findings_cannot_be_duplicated():
    """M6 and N3."""
    async with database() as pool:
        run_id, household = await add_run(pool), "c" * 64
        compilation_id = await add_compilation(pool, run_id)
        await add_approval(pool, run_id, compilation_id, HASH)
        await add_approval(pool, run_id, compilation_id, "b" * 64)
        await pool.execute("INSERT INTO households (fingerprint, inputs_json) VALUES ($1, '{}')", household)
        await refused(pool, ADD_FINDING, uuid.uuid4(), run_id, "f" * 64, "pair-unapproved", household)
        await pool.execute(ADD_FINDING, uuid.uuid4(), run_id, HASH, "pair-1", household)
        await refused(pool, ADD_FINDING, uuid.uuid4(), run_id, HASH, "pair-1", household)
        await pool.execute(ADD_FINDING, uuid.uuid4(), run_id, HASH, "pair-2", household)
        await pool.execute(ADD_FINDING, uuid.uuid4(), run_id, "b" * 64, "pair-1", household)


@needs_database
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope, cap, status",
    [
        (scope, cap, status.value)
        for scope, cap in (("RUN", "0.25"), ("DAILY", "1.50"), ("GLOBAL", "10.00"))
        for status in s.SpendStatus
        # An open reservation of any age counts today, so the daily cap would answer first.
        if (scope, status) != ("GLOBAL", s.SpendStatus.RESERVED)
    ],
)
async def test_each_cap_is_exact_for_each_status(scope, cap, status):
    """M12: existing spend sits $0.02 under one cap; only RELEASED rows are free."""
    async with database() as pool:
        run_id, other_run = await add_run(pool), await add_run(pool)
        payer, age = (run_id if scope == "RUN" else other_run), ("3 days" if scope == "GLOBAL" else "0 days")
        await add_spend(pool, payer, D(cap) - D("0.02"), status, age)
        assert (await reserve(pool, run_id, "0.02"))["reservation_id"] is not None
        row = await reserve(pool, run_id, "0.000001")
        assert row["rejection_reason"] == (None if status == "RELEASED" else f"{scope}_CAP_EXCEEDED")
        assert (row["reservation_id"] is None) == (status != "RELEASED")


@needs_database
@pytest.mark.asyncio
async def test_daily_cap_resets_except_for_calls_in_flight():
    """L5 and M12."""
    async with database() as pool:
        old_run, run_id = await add_run(pool), await add_run(pool)
        await add_spend(pool, old_run, "1.50", "SETTLED", "1 day")
        assert (await reserve(pool, run_id, "0.01"))["reservation_id"] is not None
        await add_spend(pool, old_run, "1.50", "RESERVED", "1 day")
        assert (await reserve(pool, run_id, "0.01"))["rejection_reason"] == "DAILY_CAP_EXCEEDED"


@needs_database
@pytest.mark.asyncio
@pytest.mark.parametrize("isolation, accepted", [("read_committed", 5), ("repeatable_read", 0), ("serializable", 0)])
async def test_concurrent_reservations_never_exceed_the_cap(isolation, accepted):
    """H2."""
    import asyncpg

    async with database() as pool:
        run_id = await add_run(pool)

        async def attempt():
            async with pool.acquire() as conn:
                try:
                    async with conn.transaction(isolation=isolation):
                        return (await reserve(conn, run_id))["reservation_id"]
                except asyncpg.PostgresError as error:
                    assert "READ COMMITTED" in str(error)

        results = await asyncio.gather(*[attempt() for _ in range(20)])
        assert sum(r is not None for r in results) == accepted
        total = await pool.fetchval("SELECT COALESCE(SUM(estimated_usd), 0) FROM spend_ledger")
        assert total == accepted * D("0.05")


@needs_database
@pytest.mark.asyncio
async def test_concurrent_daily_cap_across_runs():
    async with database() as pool:
        runs = [await add_run(pool) for _ in range(10)]
        results = await asyncio.gather(*[reserve(pool, runs[i % 10], "0.10") for i in range(40)])
        assert sum(r["reservation_id"] is not None for r in results) == 15
        assert {r["rejection_reason"] for r in results} <= {None, "RUN_CAP_EXCEEDED", "DAILY_CAP_EXCEEDED"}


@needs_database
@pytest.mark.asyncio
async def test_reserve_spend_rejects_bad_amounts_and_caps():
    """H4 and M1."""
    async with database() as pool:
        run_id = await add_run(pool)
        for amount in (None, D("0"), D("-1"), D("NaN"), D("0.0000004")):
            assert "invalid" in await refused(pool, RESERVE, run_id, "m", amount, *CAPS), amount
        for index, cap in enumerate(CAPS):
            for bad in (None, D("NaN"), D("-1"), cap + D("0.000001")):
                caps = [*CAPS[:index], bad, *CAPS[index + 1 :]]
                assert "invalid" in await refused(pool, RESERVE, run_id, "m", D("0.01"), *caps), caps
        lower = (D("0.01"), *CAPS[1:])
        assert (await reserve(pool, run_id, "0.02", lower))["rejection_reason"] == "RUN_CAP_EXCEEDED"
        assert (await reserve(pool, run_id, "0.000001"))["reservation_id"] is not None
        await refused(pool, "SELECT * FROM reserve_spend($1, 'p', 'm', 0.01, 0.25, 1.50, 10.00, 0)", run_id)
        await refused(pool, "SELECT * FROM reserve_spend($1, 'p', 'm', 0.01, 0.25, 1.50, 10.00, -10)", run_id)
        await refused(pool, "SELECT * FROM reserve_spend($1, '   ', 'm', 0.01, 0.25, 1.50, 10.00, 60)", run_id)
        await refused(pool, "SELECT * FROM reserve_spend($1, 'p', '', 0.01, 0.25, 1.50, 10.00, 60)", run_id)
        # M3: tab/newline/CR-only provider and model_id must be rejected in reserve_spend and spend_ledger.
        await refused(pool, "SELECT * FROM reserve_spend($1, E'\\t\\n', 'm', 0.01, 0.25, 1.50, 10.00, 60)", run_id)
        await refused(pool, "SELECT * FROM reserve_spend($1, 'p', E'\\r\\t', 0.01, 0.25, 1.50, 10.00, 60)", run_id)
        await refused(
            pool,
            "INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at)"
            " VALUES ($1, E'\\t\\n', 'm', 0.01, 'RESERVED', now())",
            run_id,
        )
        await refused(
            pool,
            "INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at)"
            " VALUES ($1, 'p', E'\\n\\r', 0.01, 'RESERVED', now())",
            run_id,
        )


@needs_database
@pytest.mark.asyncio
async def test_cost_columns_reject_nan():
    """H4."""
    async with database() as pool:
        run_id = await add_run(pool)
        reservation = (await reserve(pool, run_id))["reservation_id"]
        await refused(pool, MARK, reservation, "SETTLED", D("NaN"))
        await refused(pool, "UPDATE runs SET total_cost_usd = 'NaN'")
        for query in (
            "INSERT INTO run_steps (run_id, step_index, step_type, status, cost_usd) VALUES ($1, 0, 'ERROR', 'FAILED', 'NaN')",
            "INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at)"
            " VALUES ($1, 'p', 'm', 'NaN', 'RESERVED', now())",
        ):
            await refused(pool, query, run_id)
        assert (await reserve(pool, run_id))["reservation_id"] is not None


@needs_database
@pytest.mark.asyncio
async def test_spend_transitions():
    """H3 and M13."""
    allowed = {
        ("RESERVED", "SETTLED"),
        ("RESERVED", "RELEASED"),
        ("RESERVED", "UNKNOWN_TIMEOUT"),
        ("UNKNOWN_TIMEOUT", "SETTLED"),
    }
    async with database() as pool:
        run_id = await add_run(pool)
        for old in [status.value for status in s.SpendStatus]:
            for new in [status.value for status in s.SpendStatus]:
                await pool.execute("TRUNCATE spend_ledger")
                reservation = (await reserve(pool, run_id))["reservation_id"]
                if old != "RESERVED":
                    await pool.execute(MARK, reservation, old, D("0.03") if old == "SETTLED" else None)
                change = (MARK, reservation, new, D("0.02") if new == "SETTLED" else None)
                if (old, new) in allowed:
                    await pool.execute(*change)
                else:
                    await refused(pool, *change)


@needs_database
@pytest.mark.asyncio
async def test_recorded_spend_cannot_be_erased():
    """H3 and N10."""
    import asyncpg

    async with database() as pool:
        run_id = await add_run(pool)
        reservation = (await reserve(pool, run_id))["reservation_id"]
        with pytest.raises((asyncpg.ForeignKeyViolationError, asyncpg.RestrictViolationError)):
            await pool.execute("DELETE FROM runs")
        await refused(pool, "DELETE FROM spend_ledger")
        await refused(pool, "UPDATE spend_ledger SET estimated_usd = 0.01")
        await refused(pool, "UPDATE spend_ledger SET created_at = now() - interval '2 days'")
        await refused(pool, MARK, reservation, "SETTLED", None)
        await refused(pool, MARK, reservation, "RELEASED", D("0.05"))
        assert await pool.fetchval("SELECT SUM(estimated_usd) FROM spend_ledger") == D("0.05")


@needs_database
@pytest.mark.asyncio
async def test_an_overrun_stops_that_model_for_the_day():
    """M1, N2 and N10: an overrun stops only that provider+model until the next UTC day."""
    async with database() as pool:
        first, second = await add_run(pool), await add_run(pool)
        for actual, reason in (("0.05", None), ("0.06", "ESTIMATE_OVERRUN")):
            reservation = (await reserve(pool, first))["reservation_id"]
            await pool.execute(MARK, reservation, "SETTLED", D(actual))
            assert (await reserve(pool, second))["rejection_reason"] == reason
        # Case/whitespace variants of the same provider+model are still stopped, while other providers/models work.
        assert (await pool.fetchrow("SELECT * FROM reserve_spend($1, 'P', ' m ', 0.01, $2, $3, $4)", second, *CAPS))["rejection_reason"] == "ESTIMATE_OVERRUN"
        assert (await pool.fetchrow("SELECT * FROM reserve_spend($1, 'other', 'm', 0.01, $2, $3, $4)", second, *CAPS))["reservation_id"] is not None
        assert (await reserve(pool, second, model="fallback"))["reservation_id"] is not None

        # Yesterday's overrun resets on the new UTC day, while a stale timeout settled today with an overrun triggers it.
        await pool.execute("TRUNCATE spend_ledger")
        await pool.execute(
            "INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, actual_usd, status, expires_at, created_at, settled_at)"
            " VALUES ($1, 'p', 'm', 0.05, 0.06, 'SETTLED', now(), now() - interval '1 day', now() - interval '1 day')",
            first,
        )
        assert (await reserve(pool, second))["reservation_id"] is not None

        await pool.execute(
            "INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at, created_at)"
            " VALUES ($1, 'p', 'm', 0.05, 'UNKNOWN_TIMEOUT', now() - interval '2 days', now() - interval '2 days')",
            first,
        )
        tid = await pool.fetchval("SELECT id FROM spend_ledger WHERE status = 'UNKNOWN_TIMEOUT'")
        await pool.execute(MARK, tid, "SETTLED", D("0.08"))
        assert (await reserve(pool, second))["rejection_reason"] == "ESTIMATE_OVERRUN"

        # M2: backdating settled_at on UPDATE -> SETTLED must not bypass ESTIMATE_OVERRUN today.
        await pool.execute("TRUNCATE spend_ledger")
        await pool.execute(
            "INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, status, expires_at, created_at)"
            " VALUES ($1, 'p', 'm', 0.01, 'UNKNOWN_TIMEOUT', now() - interval '2 days', now() - interval '2 days')",
            first,
        )
        tid2 = await pool.fetchval("SELECT id FROM spend_ledger WHERE status = 'UNKNOWN_TIMEOUT'")
        await pool.execute(
            "UPDATE spend_ledger SET status = 'SETTLED', actual_usd = 0.09, settled_at = now() - interval '2 days' WHERE id = $1",
            tid2,
        )
        assert (await reserve(pool, second))["rejection_reason"] == "ESTIMATE_OVERRUN"
        # M3: whitespace variants (tab/newline) around provider/model_id still match overrun check.
        assert (await pool.fetchrow("SELECT * FROM reserve_spend($1, E'\\tP\\n', E' m\\t', 0.01, $2, $3, $4)", second, *CAPS))["rejection_reason"] == "ESTIMATE_OVERRUN"
