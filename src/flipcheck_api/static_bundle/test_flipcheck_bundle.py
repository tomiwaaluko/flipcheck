"""Offline integrity tests for a Flipcheck export bundle.

This file is static and reviewed. It treats bundle.json strictly as data: it
never imports Flipcheck, never evaluates Python from the bundle, and executes
only the small whitelisted JSON expression interpreter below.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
from uuid import UUID

import pytest

ALLOWED_ENGINE_VERSIONS = {"2.239.23", "2.239.12"}
ALLOWED_OPERATORS = {
    "var", "and", "or", "not", "if", "coalesce", "eq", "ne", "lt", "le", "gt", "ge",
    "add", "sub", "mul", "div", "min", "max", "abs", "round", "floor", "ceil",
}
CLAUSE_TYPES = {
    "condition", "exception", "threshold", "calculation", "definition", "exclusion",
    "cross_reference", "effective_date", "output",
}
OUTPUT_TYPES = {"bool", "float", "int", "enum"}
_MISSING = object()
REVIEW_LABELS = {"NEEDS_REVIEW", "KNOWN_HISTORICAL_FIX", "MATCH"}
DATA_ORIGINS = {"LIVE_ENGINE", "SEEDED_HISTORICAL_CACHE", "RECORDED_TRACE"}
TOP_KEYS = {
    "run_id", "approval_hash", "target", "case_id", "engine_versions", "findings",
    "data_origin", "preset_disclosure", "exported_at",
}
TARGET_KEYS = {
    "schema_version", "compilation_id", "clauses", "rule", "open_questions",
    "context_defaults", "output_variable", "input_fields", "rule_text", "sources",
    "period", "jurisdiction",
}
FINDING_KEYS = {
    "id", "pair_id", "changed_field", "left_inputs", "right_inputs", "expected_left",
    "expected_right", "engine_outputs", "review_label", "data_origin",
    "preset_disclosure", "clause_quote",
}


def _fail(message: str) -> None:
    pytest.fail(message)


def _object_without_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON object key {key!r}")
        out[key] = value
    return out


def _load_bundle() -> dict:
    path = Path(__file__).with_name("bundle.json")
    if not path.is_file():
        _fail("bundle.json is missing beside test_flipcheck_bundle.py")
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object_without_duplicates)
    except Exception as exc:
        _fail(f"bundle.json is malformed JSON: {exc}")
    if not isinstance(value, dict):
        _fail("bundle.json top level must be an object")
    return value


@pytest.fixture(scope="module")
def bundle() -> dict:
    return _load_bundle()


def _load_households() -> dict:
    path = Path(__file__).with_name("households.json")
    if not path.is_file():
        _fail("households.json is missing beside test_flipcheck_bundle.py")
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object_without_duplicates)
    except Exception as exc:
        _fail(f"households.json is malformed JSON: {exc}")
    if not isinstance(value, dict):
        _fail("households.json top level must be an object")
    return value


@pytest.fixture(scope="module")
def households() -> dict:
    return _load_households()


def _normalize(value, depth=0):
    if depth > 100:
        raise ValueError("JSON nesting too deep")
    if type(value) is str:
        if "\x00" in value:
            raise ValueError("NUL in string")
        return unicodedata.normalize("NFC", value)
    if type(value) in (int, float):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non-finite number")
        return int(number) if number.is_integer() and abs(number) < 2**53 else number
    if isinstance(value, list):
        return [_normalize(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {
            _normalize(key, depth + 1): _normalize(item, depth + 1)
            for key, item in value.items()
        }
    return value


def _canonical(value) -> str:
    return json.dumps(
        _normalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def _sha256_json(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _is_scalar(value) -> bool:
    return value is None or type(value) in {bool, int, float, str}


def _validate_scalar_map(value, label: str) -> None:
    if not isinstance(value, dict) or len(value) > 64:
        _fail(f"{label} must be an object with at most 64 properties")
    for key, item in value.items():
        if not isinstance(key, str) or not key or len(key) > 128:
            _fail(f"{label} has an invalid input name {key!r}")
        if not _is_scalar(item) or (type(item) is float and not math.isfinite(item)):
            _fail(f"{label}.{key} is not a finite scalar")
        if type(item) is str and len(item) > 500:
            _fail(f"{label}.{key} is longer than 500 characters")


def _validate_rule_ast(rule) -> None:
    serialized = _canonical(rule).encode("utf-8")
    assert len(serialized) <= 16384, "rule AST exceeds 16 KiB"
    nodes = 0

    def walk(node, depth):
        nonlocal nodes
        assert depth <= 32, "rule AST exceeds depth 32"
        nodes += 1
        assert nodes <= 256, "rule AST exceeds 256 nodes"
        if isinstance(node, list):
            assert node and isinstance(node[0], str), "AST array must start with an operator"
            assert node[0] in ALLOWED_OPERATORS, f"unsupported AST operator {node[0]!r}"
            if node[0] == "var":
                assert len(node) == 2 and isinstance(node[1], str) and node[1], "malformed var node"
            for child in node[1:]:
                walk(child, depth + 1)
        else:
            assert node is None or type(node) in {bool, int, float, str}, "unsupported AST literal"
            if type(node) is float:
                assert math.isfinite(node), "non-finite AST literal"

    walk(rule, 0)


def _numeric(value) -> bool:
    return type(value) in {int, float} and math.isfinite(float(value))


def _eval_rule(node, inputs):
    if not isinstance(node, list):
        return node
    op = node[0]
    args = node[1:]
    if op == "var":
        return inputs.get(args[0])
    values = [_eval_rule(arg, inputs) for arg in args]
    if op == "and":
        return False if False in values else (None if None in values else True)
    if op == "or":
        return True if True in values else (None if None in values else False)
    if op == "not":
        return None if values[0] is None else not values[0]
    if op == "if":
        return None if values[0] is None else (values[1] if values[0] is True else values[2])
    if op == "coalesce":
        return next((value for value in values if value is not None), None)
    if op in {"eq", "ne", "lt", "le", "gt", "ge"}:
        left, right = values
        if left is None or right is None:
            return None
        try:
            return {
                "eq": left == right, "ne": left != right, "lt": left < right,
                "le": left <= right, "gt": left > right, "ge": left >= right,
            }[op]
        except (TypeError, ValueError, OverflowError):
            return None
    if any(value is None for value in values):
        return None
    if op in {"add", "sub", "mul", "div", "min", "max"}:
        try:
            if op == "add":
                result = values[0]
                for value in values[1:]:
                    result += value
            elif op == "sub":
                result = values[0]
                for value in values[1:]:
                    result -= value
            elif op == "mul":
                result = values[0]
                for value in values[1:]:
                    result *= value
            elif op == "div":
                result = values[0]
                for value in values[1:]:
                    if value == 0:
                        return None
                    result /= value
            elif op == "min":
                result = min(values)
            else:
                result = max(values)
            return result if _numeric(result) else None
        except (TypeError, ValueError, OverflowError, ZeroDivisionError):
            return None
    if op in {"abs", "round", "floor", "ceil"}:
        value = values[0]
        try:
            if op == "abs":
                result = abs(value)
            elif op == "round":
                result = math.floor(value + 0.5) if value >= 0 else math.ceil(value - 0.5)
            elif op == "floor":
                result = math.floor(value)
            else:
                result = math.ceil(value)
            return result if _numeric(result) else None
        except (TypeError, ValueError, OverflowError):
            return None
    raise AssertionError(f"unsupported operator reached interpreter: {op!r}")


def _values_match(expected, actual, output_type) -> bool:
    if expected is None or actual is None:
        return False
    if output_type in {"int", "float"}:
        if type(expected) is bool or type(actual) is bool or not _numeric(expected) or not _numeric(actual):
            return False
        return abs(float(expected) - float(actual)) <= 1.0
    if output_type in {"enum", "string"}:
        return type(expected) is str and type(actual) is str and expected == actual
    if output_type == "bool":
        return type(expected) is bool and type(actual) is bool and expected == actual
    return type(expected) is type(actual) and expected == actual


def _expected_reproduced(expected, actual, output_type) -> bool:
    if expected is None and actual is None:
        return True
    return _values_match(expected, actual, output_type)


def test_top_level_shape_and_versions(bundle):
    assert set(bundle) == TOP_KEYS, "top-level keys do not match the frozen export shape"
    UUID(str(bundle["run_id"]))
    assert re.fullmatch(r"[0-9a-f]{64}", str(bundle["approval_hash"]))
    assert isinstance(bundle["engine_versions"], list) and bundle["engine_versions"]
    assert set(bundle["engine_versions"]) <= ALLOWED_ENGINE_VERSIONS
    assert "2.239.23" in bundle["engine_versions"]
    assert bundle["data_origin"] in DATA_ORIGINS
    assert isinstance(bundle["findings"], list)
    assert isinstance(bundle["exported_at"], str) and bundle["exported_at"]
    if bundle["case_id"] is not None:
        assert isinstance(bundle["case_id"], str) and len(bundle["case_id"]) <= 64


def test_target_shape_and_self_checking_approval_hash(bundle):
    target = bundle["target"]
    assert isinstance(target, dict) and set(target) == TARGET_KEYS
    UUID(str(target["compilation_id"]))
    assert re.fullmatch(r"^(19|20)[0-9]{2}(-(0[1-9]|1[0-2]))?$", target["period"])
    assert re.fullmatch(r"^[A-Z]{2}$", target["jurisdiction"])
    assert _sha256_json(target) == bundle["approval_hash"], "approval_hash does not match target"

    output = target["output_variable"]
    assert set(output) == {"name", "entity", "type", "definition"}
    assert output["type"] in OUTPUT_TYPES
    fields = target["input_fields"]
    assert isinstance(fields, list) and 1 <= len(fields) <= 64
    names = []
    for field in fields:
        assert set(field) == {"name", "entity", "type", "unit", "definition"}
        names.append(field["name"])
    assert len(names) == len(set(names)), "duplicate input field"

    assert isinstance(target["clauses"], list) and target["clauses"]
    for clause in target["clauses"]:
        assert set(clause) == {"id", "type", "quote", "fields"}
        assert clause["type"] in CLAUSE_TYPES
        assert isinstance(clause["quote"], str) and clause["quote"]
        assert all(name in names for name in clause["fields"])
    for question in target["open_questions"]:
        assert set(question) == {"id", "prompt", "default_assumption", "resolved_value", "affected_clause_ids"}
    for source in target["sources"]:
        assert set(source) == {"citation", "url", "accessed", "text"}
        assert source["url"].startswith(("https://", "http://"))
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", source["accessed"])
    _validate_scalar_map(target["context_defaults"], "target.context_defaults")
    state_code = target["context_defaults"].get("state_code")
    assert type(state_code) is str and re.fullmatch(r"^[A-Z]{2}$", state_code)


def test_rule_is_whitelisted_data_not_code(bundle):
    _validate_rule_ast(bundle["target"]["rule"])
    rule = bundle["target"]["rule"]
    assert not (type(rule) is str and rule.lstrip().startswith(("[", "{")))


def test_findings_shape_and_disclosure_rules(bundle):
    declared = {field["name"] for field in bundle["target"]["input_fields"]}
    for finding in bundle["findings"]:
        assert set(finding) == FINDING_KEYS
        UUID(str(finding["id"]))
        assert finding["review_label"] in REVIEW_LABELS
        assert finding["data_origin"] in DATA_ORIGINS
        _validate_scalar_map(finding["left_inputs"], "finding.left_inputs")
        _validate_scalar_map(finding["right_inputs"], "finding.right_inputs")
        assert set(finding["left_inputs"]) <= declared
        assert set(finding["right_inputs"]) <= declared
        assert isinstance(finding["engine_outputs"], dict)
        assert set(finding["engine_outputs"]) <= ALLOWED_ENGINE_VERSIONS
        assert "2.239.23" in finding["engine_outputs"]
        for outputs in finding["engine_outputs"].values():
            assert isinstance(outputs, dict) and set(outputs) == {"left", "right"}
            assert _is_scalar(outputs["left"]) and _is_scalar(outputs["right"])
        if finding["review_label"] == "KNOWN_HISTORICAL_FIX":
            assert bundle["preset_disclosure"], "historical-fix finding lacks mandatory disclosure"
            assert finding["preset_disclosure"], "historical-fix finding lacks row disclosure"
    if any(f["review_label"] == "KNOWN_HISTORICAL_FIX" for f in bundle["findings"]):
        assert bundle["preset_disclosure"], "bundle lacks mandatory historical-fix disclosure"


def test_expected_values_are_reproduced_by_approved_rule(bundle):
    target = bundle["target"]
    output_type = target["output_variable"]["type"]
    for finding in bundle["findings"]:
        for side in ("left", "right"):
            inputs = finding[f"{side}_inputs"]
            expected = finding[f"expected_{side}"]
            reproduced = _eval_rule(target["rule"], inputs)
            assert _values_match(expected, reproduced, output_type), (
                f"{finding['pair_id']} {side}: stored expected value is not reproduced by the approved rule"
            )


def test_households_file_shape_and_cross_file_identity(bundle, households):
    assert set(households) == {
        "schema_version", "run_id", "approval_hash", "households_tested", "versions", "households"
    }
    assert households["schema_version"] == "flipcheck-households/v1"
    assert households["run_id"] == bundle["run_id"]
    assert households["approval_hash"] == bundle["approval_hash"]
    assert isinstance(households["households"], list)
    assert households["households_tested"] == len(households["households"])
    assert isinstance(households["versions"], list)
    seen_version_keys = set()
    for version in households["versions"]:
        assert set(version) == {"engine_version", "role", "households_compared", "households_differing"}
        assert version["engine_version"] in ALLOWED_ENGINE_VERSIONS
        assert version["engine_version"] not in seen_version_keys, "duplicate engine version summary"
        seen_version_keys.add(version["engine_version"])
        assert version["role"] in {"current", "saved_older"}
        assert type(version["households_compared"]) is int and version["households_compared"] >= 0
        assert type(version["households_differing"]) is int and version["households_differing"] >= 0


def test_household_expected_answers_and_advertised_counts_are_reproducible(bundle, households):
    target = bundle["target"]
    output_type = target["output_variable"]["type"]
    declared = {field["name"] for field in target["input_fields"]}
    actual_counts = {
        version["engine_version"]: {"compared": 0, "differing": 0}
        for version in households["versions"]
    }
    for household in households["households"]:
        assert set(household) == {"id", "inputs", "results"}
        assert isinstance(household["id"], str) and household["id"]
        _validate_scalar_map(household["inputs"], f"households.{household['id']}.inputs")
        assert set(household["inputs"]) <= declared
        assert isinstance(household["results"], list) and household["results"]
        expected_seen = _MISSING
        seen_versions = set()
        for result in household["results"]:
            assert set(result) == {"engine_version", "role", "engine_answer", "expected_answer", "differs"}
            assert result["engine_version"] in actual_counts
            assert result["engine_version"] not in seen_versions, (
                f"household {household['id']}: duplicate result for engine version {result['engine_version']}"
            )
            seen_versions.add(result["engine_version"])
            assert result["role"] in {"current", "saved_older"}
            assert _is_scalar(result["engine_answer"])
            assert _is_scalar(result["expected_answer"])
            if expected_seen is _MISSING:
                expected_seen = result["expected_answer"]
            else:
                assert (
                    type(result["expected_answer"]) is type(expected_seen)
                    and result["expected_answer"] == expected_seen
                )
            compared = result["expected_answer"] is not None and result["engine_answer"] is not None
            differs = bool(
                compared and not _values_match(result["expected_answer"], result["engine_answer"], output_type)
            )
            assert result["differs"] is differs
            if compared:
                actual_counts[result["engine_version"]]["compared"] += 1
            if differs:
                actual_counts[result["engine_version"]]["differing"] += 1
        reproduced = _eval_rule(target["rule"], household["inputs"])
        assert _expected_reproduced(expected_seen, reproduced, output_type), (
            f"household {household['id']}: expected answer is not reproduced by the approved rule"
        )

    for version in households["versions"]:
        counts = actual_counts[version["engine_version"]]
        assert version["households_compared"] == counts["compared"]
        assert version["households_differing"] == counts["differing"]
