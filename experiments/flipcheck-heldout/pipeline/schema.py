"""Shared validation helpers for the held-out Flipcheck pipeline.

The corpus schema is intentionally small.  These helpers validate only the
public contract; they never inspect engine or corpus files themselves.
"""

from __future__ import annotations

import json
import math
from typing import Any

RESULT_KEYS = {"case_id", "arm", "run", "abstained", "households", "before_repair", "model", "calls", "seconds"}
ARMS = {"N", "O", "F"}
MAX_HOUSEHOLDS = 40


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_json(value: Any) -> str:
    from hashlib import sha256

    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def normalize_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"bool", "boolean"}:
        return "bool"
    if text in {"int", "integer", "count"}:
        return "int"
    if text in {"float", "number", "numeric", "decimal", "money", "currency"}:
        return "float"
    if text in {"enum", "enumeration", "categorical"}:
        return "enum"
    if text in {"date", "datetime"}:
        return "date"
    if text in {"str", "string", "text"}:
        return "string"
    return text or "unknown"


def is_numeric_type(kind: str) -> bool:
    return kind in {"int", "float"}


def valid_typed_value(value: Any, kind: str) -> bool:
    kind = normalize_type(kind)
    if kind == "bool":
        return type(value) is bool
    if kind == "int":
        return type(value) is int
    if kind == "float":
        return (type(value) in {int, float} or str(type(value)).endswith("floating'>")) and math.isfinite(float(value))
    if kind in {"enum", "string", "date"}:
        return isinstance(value, str) and bool(value)
    # The public schema is terse.  Treat unknown types as JSON scalars rather
    # than rejecting a field the curator legitimately used.
    return value is None or isinstance(value, (str, int, float, bool))


def field_map(case_public: dict) -> dict[str, dict]:
    fields = case_public.get("input_fields", [])
    if not isinstance(fields, list):
        raise ValueError("input_fields must be a list")
    out: dict[str, dict] = {}
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get("name"), str) or not field["name"]:
            raise ValueError("every input field needs a non-empty name")
        if field["name"] in out:
            raise ValueError(f"duplicate input field {field['name']}")
        out[field["name"]] = field
    return out


def validate_public_case(case_public: dict) -> list[str]:
    """Return contract errors in a public case dictionary."""

    errors: list[str] = []
    for key in ("case_id", "period", "jurisdiction", "sources", "output_variable", "input_fields"):
        if key not in case_public:
            errors.append(f"missing {key}")
    if errors:
        return errors
    if not isinstance(case_public["case_id"], str) or not case_public["case_id"]:
        errors.append("case_id must be a non-empty string")
    if not isinstance(case_public["sources"], list) or not case_public["sources"]:
        errors.append("sources must be a non-empty list")
    else:
        for index, source in enumerate(case_public["sources"]):
            if not isinstance(source, dict):
                errors.append(f"source {index} is not an object")
                continue
            for key in ("citation", "url", "accessed", "text"):
                if key not in source:
                    errors.append(f"source {index} missing {key}")
            if not isinstance(source.get("text"), str) or not source.get("text"):
                errors.append(f"source {index} has empty text")
    output = case_public.get("output_variable")
    if not isinstance(output, dict):
        errors.append("output_variable must be an object")
    else:
        for key in ("name", "entity", "type", "definition"):
            if key not in output:
                errors.append(f"output_variable missing {key}")
        if output.get("type") not in {"bool", "float", "int", "enum"}:
            errors.append("output_variable type must be one of bool, float, int, enum")
    try:
        fields = field_map(case_public)
        for index, field in enumerate(case_public.get("input_fields", [])):
            for key in ("entity", "type", "unit", "definition"):
                if key not in field:
                    errors.append(f"input field {field.get('name', index)} missing {key}")
    except ValueError as exc:
        errors.append(str(exc))
    return errors


def validate_household(household: Any, fields: dict[str, dict], output_type: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(household, dict):
        return ["household is not an object"]
    missing = {"inputs", "expected", "quote"} - set(household)
    if missing:
        return [f"household missing {', '.join(sorted(missing))}"]
    inputs = household["inputs"]
    if not isinstance(inputs, dict):
        errors.append("inputs must be an object")
    else:
        for name, value in inputs.items():
            if name not in fields:
                errors.append(f"unknown input field {name}")
                continue
            kind = normalize_type(fields[name].get("type"))
            if not valid_typed_value(value, kind):
                errors.append(f"input {name} has wrong type for {kind}: {value!r}")
    expected = household["expected"]
    if expected is not None and not valid_typed_value(expected, output_type):
        errors.append(f"expected value has wrong type for {output_type}: {expected!r}")
    if not isinstance(household["quote"], str):
        errors.append("quote must be a string")
    return errors


def validate_arm_result(result: Any, case_id: str, arm: str, run_index: int) -> list[str]:
    errors: list[str] = []
    if not isinstance(result, dict):
        return ["arm result is not an object"]
    missing = RESULT_KEYS - set(result)
    if missing:
        errors.append(f"arm result missing {', '.join(sorted(missing))}")
        return errors
    if result.get("case_id") != case_id:
        errors.append("case_id mismatch")
    if result.get("arm") != arm:
        errors.append("arm mismatch")
    if result.get("run") != run_index:
        errors.append("run index mismatch")
    if type(result.get("abstained")) is not bool:
        errors.append("abstained must be boolean")
    if not isinstance(result.get("households"), list):
        errors.append("households must be a list")
    elif len(result["households"]) > MAX_HOUSEHOLDS:
        errors.append(f"more than {MAX_HOUSEHOLDS} households")
    if not isinstance(result.get("before_repair"), list):
        errors.append("before_repair must be a list")
    if not isinstance(result.get("model"), str):
        errors.append("model must be a string")
    if type(result.get("calls")) is not int or result.get("calls", -1) < 0:
        errors.append("calls must be a non-negative integer")
    if not isinstance(result.get("seconds"), (int, float)) or result.get("seconds", -1) < 0:
        errors.append("seconds must be a non-negative number")
    return errors


def household_fingerprint(inputs: dict) -> str:
    return sha256_json(inputs)
