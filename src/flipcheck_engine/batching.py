"""Batch grouping, situation construction, period selection, and enum decoding.

Designed so
vectorized PolicyEngine simulations never mix households with different input
field sets (which otherwise causes omitted fields to be filled with variable
defaults instead of being computed).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar

from contracts.schemas import ENGINE_CHUNK_SIZE, HouseholdInputRow, InputFieldSpec, Scalar, normalize_json

ENTITY_PLURALS: dict[str, str] = {
    "person": "people",
    "people": "people",
    "household": "households",
    "households": "households",
    "spm_unit": "spm_units",
    "spm_units": "spm_units",
    "family": "families",
    "families": "families",
    "tax_unit": "tax_units",
    "tax_units": "tax_units",
    "marital_unit": "marital_units",
    "marital_units": "marital_units",
}

GROUPS: tuple[str, ...] = ("households", "spm_units", "families", "tax_units", "marital_units")

SINGULAR_IDS: dict[str, str] = {
    "households": "household",
    "spm_units": "spm_unit",
    "families": "family",
    "tax_units": "tax_unit",
    "marital_units": "marital_unit",
}

_T = TypeVar("_T")


def normalize_entity_plural(entity: str) -> str:
    """Map a declared entity name to its PolicyEngine situation plural key."""

    normalized = str(entity).strip().lower().replace("-", "_").replace(" ", "_")
    plural = ENTITY_PLURALS.get(normalized)
    if plural is None:
        raise ValueError(f"unknown entity {entity!r}")
    return plural


def definition_period_for(variable_definitions: Mapping[str, Any] | None, name: str) -> str | None:
    """Return the variable's definition_period if present in engine metadata."""

    if not variable_definitions:
        return None
    variable = variable_definitions.get(name)
    if variable is None:
        return None
    return getattr(variable, "definition_period", None)


def variable_entity_plural(variable_definitions: Mapping[str, Any] | None, name: str) -> str | None:
    """Return the normalized plural entity key from engine variable metadata, if known."""

    if not variable_definitions:
        return None
    variable = variable_definitions.get(name)
    if variable is None:
        return None
    entity = getattr(variable, "entity", None)
    key = getattr(entity, "key", None) or getattr(entity, "plural", None)
    if not key:
        return None
    return ENTITY_PLURALS.get(str(key).strip().lower().replace("-", "_").replace(" ", "_"))


def period_for_definition(period: str, definition_period: str | None) -> str:
    """Choose the input or calculation period matching an engine variable's definition_period."""

    text = str(period)
    unit = str(definition_period or "").lower()
    if unit == "year":
        return text[:4] if len(text) >= 4 else text
    if unit == "month":
        return text[:7] if len(text) >= 7 else text
    if unit == "day":
        return text[:10] if len(text) >= 10 else text
    if unit == "eternity":
        return "ETERNITY"
    return text


def jsonable(value: Any) -> Any:
    """Convert PolicyEngine/OpenFisca outputs (including EnumArray) into plain Python values."""

    try:
        import numpy as np
    except Exception:  # pragma: no cover - numpy is bundled with policyengine-us
        np = None

    if hasattr(value, "decode_to_str") and hasattr(value, "possible_values"):
        # OpenFisca EnumArray values store integer category indices; decode to
        # public enum names before generic ndarray handling.
        try:
            return jsonable(value.decode_to_str())
        except Exception:
            pass

    if np is not None:
        if isinstance(value, np.ndarray):
            if value.ndim == 0:
                return jsonable(value.item())
            return [jsonable(item) for item in value.tolist()]
        if isinstance(value, np.generic):
            return jsonable(value.item())

    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if hasattr(value, "name") and hasattr(value, "value") and not isinstance(value, (str, bytes)):
        return str(value.name)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "isoformat") and not isinstance(value, (str, bytes)):
        try:
            return value.isoformat()
        except Exception:
            pass
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def scalar_output(value: Any) -> Scalar:
    """Decode and normalize a single-household simulation output to a contract Scalar."""

    converted = jsonable(value)
    if isinstance(converted, list):
        if len(converted) != 1:
            raise ValueError(f"expected single scalar output, got list of length {len(converted)}")
        converted = converted[0]
    if converted is None:
        raise ValueError("engine returned null or non-finite output")
    if isinstance(converted, list | dict):
        raise ValueError(f"expected scalar output, got {type(converted).__name__}")
    normalized = normalize_json(converted)
    if isinstance(normalized, str) and len(normalized) > 500:
        raise ValueError("engine returned string longer than 500 characters")
    if not (normalized is None or isinstance(normalized, (bool, int, float, str))):
        raise ValueError(f"unsupported scalar output type {type(normalized).__name__}")
    return normalized


def _chunk_by_signature(
    items: Sequence[_T],
    get_inputs: Callable[[_T], Mapping[str, Any]],
    chunk_size: int = ENGINE_CHUNK_SIZE,
) -> list[list[_T]]:
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    grouped: dict[tuple[str, ...], list[_T]] = {}
    for item in items:
        signature = tuple(sorted(get_inputs(item).keys()))
        grouped.setdefault(signature, []).append(item)
    return [
        rows[start : start + chunk_size]
        for rows in grouped.values()
        for start in range(0, len(rows), chunk_size)
    ]


def group_by_same_fields(
    households: Sequence[HouseholdInputRow],
    chunk_size: int = ENGINE_CHUNK_SIZE,
) -> list[list[HouseholdInputRow]]:
    """Group households with identical supplied input field sets into bounded chunks."""

    return _chunk_by_signature(households, lambda row: row.inputs, chunk_size=chunk_size)


def group_indexed_by_same_fields(
    indexed_households: Sequence[tuple[int, HouseholdInputRow]],
    chunk_size: int = ENGINE_CHUNK_SIZE,
) -> list[list[tuple[int, HouseholdInputRow]]]:
    """Group (index, HouseholdInputRow) pairs by identical input field sets."""

    return _chunk_by_signature(indexed_households, lambda pair: pair[1].inputs, chunk_size=chunk_size)


def _populate_entity_inputs(
    period: str,
    specs: Mapping[str, InputFieldSpec],
    person_target: dict[str, Any],
    entity_targets: Mapping[str, dict[str, Any]],
    inputs: Mapping[str, Scalar],
    variable_definitions: Mapping[str, Any] | None,
) -> None:
    for name, value in inputs.items():
        if name in GROUPS or name == "people" or isinstance(value, dict):
            raise ValueError(f"native situation structure is not allowed for field {name!r}")
        spec = specs.get(name)
        if spec is None:
            raise ValueError(f"unknown input field {name!r}")
        plural = normalize_entity_plural(spec.entity)
        target = person_target if plural == "people" else entity_targets[plural]
        input_period = period_for_definition(period, definition_period_for(variable_definitions, name))
        target[name] = {input_period: value}


def build_situation(
    period: str,
    input_fields: Sequence[InputFieldSpec],
    inputs: Mapping[str, Scalar],
    variable_definitions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a single-person PolicyEngine situation dict for one flat household."""

    specs = {field.name: field for field in input_fields}
    person_target: dict[str, Any] = {}
    entity_targets = {plural: {"members": ["p1"]} for plural in GROUPS}
    situation: dict[str, Any] = {
        "people": {"p1": person_target},
        **{plural: {SINGULAR_IDS[plural]: entity_targets[plural]} for plural in GROUPS},
    }
    _populate_entity_inputs(period, specs, person_target, entity_targets, inputs, variable_definitions)
    return situation


def build_multi_situation(
    period: str,
    input_fields: Sequence[InputFieldSpec],
    households: Sequence[HouseholdInputRow],
    variable_definitions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build independent single-person entities for a same-fields household chunk."""

    specs = {field.name: field for field in input_fields}
    people: dict[str, Any] = {}
    situation: dict[str, Any] = {"people": people, **{plural: {} for plural in GROUPS}}

    for index, household in enumerate(households):
        person_id = f"p{index}"
        person_target: dict[str, Any] = {}
        people[person_id] = person_target
        entity_targets: dict[str, dict[str, Any]] = {}
        for plural in GROUPS:
            group_id = f"{SINGULAR_IDS[plural]}{index}"
            group_dict: dict[str, Any] = {"members": [person_id]}
            situation[plural][group_id] = group_dict
            entity_targets[plural] = group_dict
        _populate_entity_inputs(
            period,
            specs,
            person_target,
            entity_targets,
            household.inputs,
            variable_definitions,
        )
    return situation
