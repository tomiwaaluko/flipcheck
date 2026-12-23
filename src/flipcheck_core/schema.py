"""Shared type-normalization and field-mapping helpers for flipcheck_core.

Delegates canonical JSON serialization, hashing, and household fingerprinting to
the frozen contracts module so core logic cannot drift from API/DB contracts.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

from contracts.schemas import (
    InputFieldSpec,
    canonical_json,
    compute_household_fingerprint,
    sha256_canonical,
)


def sha256_json(value: Any) -> str:
    return sha256_canonical(value)


def normalize_type(value: Any) -> str:
    if isinstance(value, Enum):
        value = value.value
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
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        return (type(value) in {int, float} or str(type(value)).endswith("floating'>")) and math.isfinite(numeric)
    if kind in {"enum", "string", "date"}:
        return isinstance(value, str) and bool(value)
    return value is None or isinstance(value, (str, int, float, bool))


def field_spec_to_dict(spec: InputFieldSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(spec, InputFieldSpec):
        return spec.model_dump(mode="python")
    if isinstance(spec, Mapping):
        return dict(spec)
    raise ValueError(f"invalid input field specification: {spec!r}")


def field_map(source: Mapping[str, Any] | Sequence[InputFieldSpec | Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build a `{field_name: field_dict}` lookup from a case dict, mapping, or field list."""

    if isinstance(source, Mapping) and "input_fields" in source and not isinstance(source["input_fields"], Mapping):
        fields: Any = source["input_fields"]
    elif isinstance(source, Mapping):
        out: dict[str, dict[str, Any]] = {}
        for name, spec in source.items():
            if not isinstance(name, str) or not name:
                raise ValueError("every input field needs a non-empty name")
            out[name] = field_spec_to_dict(spec)
        return out
    else:
        fields = source

    if not isinstance(fields, Sequence) or isinstance(fields, (str, bytes)):
        raise ValueError("input_fields must be a list or mapping")

    out = {}
    for raw in fields:
        spec = field_spec_to_dict(raw)
        name = spec.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("every input field needs a non-empty name")
        if name in out:
            raise ValueError(f"duplicate input field {name}")
        out[name] = spec
    return out


def household_fingerprint(
    inputs: dict[str, Any],
    input_fields: Sequence[InputFieldSpec | Mapping[str, Any]] | None = None,
) -> str:
    if input_fields is not None:
        return compute_household_fingerprint(inputs, list(input_fields))
    return sha256_canonical(inputs)
