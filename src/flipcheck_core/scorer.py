"""Protocol-exact household scoring and finding construction."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from contracts.schemas import (
    LIVE_ENGINE_VERSION,
    ApprovalTarget,
    DataOrigin,
    FindingRow,
    HouseholdInputRow,
    ReviewLabel,
    Scalar,
    canonical_json,
    compute_approval_hash,
    normalize_json,
)

from .boundary import choose_quote, outcomes_scorably_different
from .expr import compile_expression
from .schema import household_fingerprint, normalize_type

_MISSING = object()


def canonical_output_value(value: Any) -> Any:
    if isinstance(value, dict) and "_enum_name" in value:
        return value["_enum_name"]
    if hasattr(value, "item") and callable(value.item):
        try:
            return canonical_output_value(value.item())
        except Exception:
            pass
    if isinstance(value, (list, tuple)) and len(value) == 1:
        return canonical_output_value(value[0])
    if type(value) is float and not math.isfinite(value):
        return None
    return value


def values_match(expected: Any, actual: Any, output_type: Any) -> bool:
    """Compare an expected rule output with an engine output under protocol tolerance."""

    kind = normalize_type(output_type)
    actual = canonical_output_value(actual)
    if expected is None or actual is None:
        return False
    if kind in {"int", "float"}:
        if type(expected) is bool or type(actual) is bool:
            return False
        try:
            left, right = float(expected), float(actual)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(left) and math.isfinite(right) and abs(left - right) <= 1.0
    if kind in {"enum", "string"}:
        return isinstance(expected, str) and isinstance(actual, str) and expected == actual
    if kind == "bool":
        return type(expected) is bool and type(actual) is bool and expected == actual
    return type(expected) is type(actual) and expected == actual


def _sort_key_for_field(household: HouseholdInputRow, field_name: str) -> tuple[int, float, str]:
    value = household.inputs.get(field_name)
    if type(value) in {int, float}:
        return (0, float(value), canonical_json(value))
    return (1, 0.0, canonical_json(value))


def _finding_uuid(seed: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"flipcheck-finding:{seed}")


def _normalized_historical(historical_values: Mapping[str, Scalar] | None, household_id: str) -> Scalar:
    if historical_values is None or household_id not in historical_values:
        return None
    val = canonical_output_value(historical_values[household_id])
    return normalize_json(val) if val is not None else None


def build_findings(
    target: ApprovalTarget,
    households: list[HouseholdInputRow],
    engine_values: dict[str, Scalar],
    *,
    engine_version: str = LIVE_ENGINE_VERSION,
    data_origin: DataOrigin = DataOrigin.LIVE_ENGINE,
    historical_values: Mapping[str, Scalar] | None = None,
    preset_disclosure: str | None = None,
) -> list[FindingRow]:
    """Pair adjacent one-fact boundary households and label engine comparisons.

    ``engine_values`` is keyed by ``household.id``; households rejected by the
    engine are absent and excluded from findings. Any mismatch on a current
    release is labeled ``NEEDS_REVIEW`` (never ``bug found``).
    """

    parsed = target if isinstance(target, ApprovalTarget) else ApprovalTarget.model_validate(target)
    evaluate, meta = compile_expression(parsed.rule, parsed.input_fields, parsed.output_variable.type)
    output_type = parsed.output_variable.type
    target_hash = compute_approval_hash(parsed)

    evaluated: list[tuple[HouseholdInputRow, Scalar, Scalar]] = []
    for raw_hh in households:
        hh = raw_hh if isinstance(raw_hh, HouseholdInputRow) else HouseholdInputRow.model_validate(raw_hh)
        if hh.id not in engine_values:
            continue
        eng_val = canonical_output_value(engine_values[hh.id])
        if eng_val is None:
            continue
        expected = evaluate(dict(hh.inputs))
        if expected is None:
            continue
        evaluated.append((hh, normalize_json(expected), normalize_json(eng_val)))

    if not evaluated:
        return []

    by_id = {hh.id: (hh, exp, eng) for hh, exp, eng in evaluated}
    all_keys = sorted({key for hh, _exp, _eng in evaluated for key in hh.inputs})
    varying_fields = [
        name
        for name in meta["variables"]
        if name in all_keys
        and len({canonical_json(hh.inputs[name]) if name in hh.inputs else "<MISSING>" for hh, _, _ in evaluated}) > 1
    ]
    for key in all_keys:
        if key not in varying_fields:
            if len({canonical_json(hh.inputs[key]) if key in hh.inputs else "<MISSING>" for hh, _, _ in evaluated}) > 1:
                varying_fields.append(key)

    groups: dict[tuple[str, tuple[tuple[str, str], ...]], list[HouseholdInputRow]] = {}
    for hh, _exp, _eng in evaluated:
        for field_name in varying_fields:
            others = tuple(
                (other, canonical_json(hh.inputs.get(other)) if other in hh.inputs else "<MISSING>")
                for other in all_keys
                if other != field_name
            )
            groups.setdefault((field_name, others), []).append(hh)

    candidate_pairs: list[tuple[str, HouseholdInputRow, HouseholdInputRow]] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    for (field_name, _others), group in groups.items():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda item: _sort_key_for_field(item, field_name))
        for left_hh, right_hh in zip(ordered, ordered[1:]):
            pair_key = (field_name, left_hh.id, right_hh.id)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            candidate_pairs.append((field_name, left_hh, right_hh))

    selected_pairs: list[tuple[str, HouseholdInputRow, HouseholdInputRow, bool]] = []
    covered_mismatches: set[str] = set()

    for field_name, left_hh, right_hh in candidate_pairs:
        _, exp_l, eng_l = by_id[left_hh.id]
        _, exp_r, eng_r = by_id[right_hh.id]
        left_ok = values_match(exp_l, eng_l, output_type)
        right_ok = values_match(exp_r, eng_r, output_type)
        hist_l = _normalized_historical(historical_values, left_hh.id)
        hist_r = _normalized_historical(historical_values, right_hh.id)
        hist_mismatch = (
            (hist_l is not None and not values_match(exp_l, hist_l, output_type))
            or (hist_r is not None and not values_match(exp_r, hist_r, output_type))
        )

        has_mismatch = (not left_ok) or (not right_ok) or hist_mismatch
        flips = outcomes_scorably_different(exp_l, exp_r)
        if has_mismatch or flips:
            selected_pairs.append((field_name, left_hh, right_hh, has_mismatch))
            if not left_ok:
                covered_mismatches.add(left_hh.id)
            if not right_ok:
                covered_mismatches.add(right_hh.id)

    for hh, exp, eng in evaluated:
        is_mismatch = not values_match(exp, eng, output_type)
        if is_mismatch and hh.id not in covered_mismatches:
            selected_pairs.append(("(single)", hh, hh, True))
            covered_mismatches.add(hh.id)

    if not selected_pairs:
        if candidate_pairs:
            field_name, left_hh, right_hh = candidate_pairs[0]
            selected_pairs.append((field_name, left_hh, right_hh, False))
        else:
            first_hh = evaluated[0][0]
            selected_pairs.append(("(constant)", first_hh, first_hh, False))

    selected_pairs.sort(key=lambda item: (not item[3], item[0], item[1].id, item[2].id))

    findings: list[FindingRow] = []
    for idx, (field_name, left_hh, right_hh, _has_mismatch) in enumerate(selected_pairs):
        _, exp_l, eng_l = by_id[left_hh.id]
        _, exp_r, eng_r = by_id[right_hh.id]
        outputs: dict[str, Any] = {engine_version: {"left": eng_l, "right": eng_r}}

        live_ok = values_match(exp_l, eng_l, output_type) and values_match(exp_r, eng_r, output_type)
        hist_l = _normalized_historical(historical_values, left_hh.id)
        hist_r = _normalized_historical(historical_values, right_hh.id)
        hist_mismatch = False
        if hist_l is not None or hist_r is not None:
            outputs["2.239.12"] = {"left": hist_l, "right": hist_r}
            hist_mismatch = (
                (hist_l is not None and not values_match(exp_l, hist_l, output_type))
                or (hist_r is not None and not values_match(exp_r, hist_r, output_type))
            )

        if not live_ok:
            review_label = ReviewLabel.NEEDS_REVIEW
        elif hist_mismatch and preset_disclosure:
            review_label = ReviewLabel.KNOWN_HISTORICAL_FIX
        else:
            review_label = ReviewLabel.MATCH

        pair_id = f"pair-{idx:04d}"
        quote_inputs = {**left_hh.inputs, **right_hh.inputs}
        if field_name not in {"(single)", "(constant)"}:
            quote_inputs = {field_name: right_hh.inputs.get(field_name), **quote_inputs}
        quote = choose_quote(quote_inputs, parsed.clauses)

        findings.append(
            FindingRow(
                id=_finding_uuid(f"{target_hash}:{pair_id}:{left_hh.id}:{right_hh.id}"),
                pair_id=pair_id,
                changed_field=field_name,
                left_inputs=left_hh.inputs,
                right_inputs=right_hh.inputs,
                expected_left=exp_l,
                expected_right=exp_r,
                engine_outputs=outputs,
                review_label=review_label,
                data_origin=data_origin,
                preset_disclosure=preset_disclosure if review_label is ReviewLabel.KNOWN_HISTORICAL_FIX else None,
                clause_quote=quote,
            )
        )

    return findings


def score_households(
    households: Sequence[Mapping[str, Any]],
    release_results: Mapping[str, Mapping[str, Mapping[str, Any]]],
    output_type: Any,
) -> dict[str, Any]:
    """Score one household list against one or more engine release result maps."""

    rows = []
    counts: dict[str, int] = {
        "generated": len(households),
        "expected_unknown": 0,
        "dropped_rejected": 0,
        "engine_errors": 0,
        "missing_engine_results": 0,
        "executed": 0,
    }
    for label in release_results:
        counts[f"{label}_flags"] = 0
        counts[f"{label}_matches"] = 0

    for household in households:
        fingerprint = household_fingerprint(dict(household.get("inputs", {})))
        expected = household.get("expected")
        if expected is None:
            counts["expected_unknown"] += 1
        row: dict[str, Any] = {
            "inputs": household.get("inputs", {}),
            "expected": expected,
            "quote": household.get("quote", ""),
            "fingerprint": fingerprint,
            "releases": {},
        }
        executable_in_any = False
        rejected_in_any = False
        release_entries = []
        for label, results in release_results.items():
            engine = results.get(fingerprint)
            if engine is None:
                counts["missing_engine_results"] += 1
                row["releases"][label] = {"status": "missing", "output": None, "match": False, "flag": False}
                continue
            status = engine.get("status", "error")
            output = canonical_output_value(engine.get("output"))
            release_row = {
                "status": status,
                "output": output,
                "match": False,
                "flag": False,
                "message": engine.get("message", ""),
            }
            row["releases"][label] = release_row
            release_entries.append((label, release_row))
            if status == "rejected":
                rejected_in_any = True

        for label, release_row in release_entries:
            status = release_row["status"]
            output = release_row["output"]
            if status != "ok":
                if status not in {"rejected", "missing"}:
                    counts["engine_errors"] += 1
                continue
            if rejected_in_any or expected is None:
                continue
            executable_in_any = True
            release_row["match"] = values_match(expected, output, output_type)
            release_row["flag"] = not release_row["match"]
            counts[f"{label}_matches"] += int(release_row["match"])
            counts[f"{label}_flags"] += int(release_row["flag"])
        counts["executed"] += int(executable_in_any)
        counts["dropped_rejected"] += int(rejected_in_any)
        rows.append(row)

    exposed = False
    if "buggy" in release_results and "fixed" in release_results:
        exposed = any(
            row["releases"].get("buggy", {}).get("flag") and row["releases"].get("fixed", {}).get("match")
            for row in rows
        )
    false_candidates = [
        {"fingerprint": row["fingerprint"], "release": label, "row": row}
        for row in rows
        for label in ("fixed", "pinned")
        if (rel := row["releases"].get(label)) and rel.get("flag")
    ]
    return {
        "rows": rows,
        "counts": counts,
        "defect_exposed": exposed,
        "false_flag_candidates": false_candidates,
        "abstained": not households,
    }
