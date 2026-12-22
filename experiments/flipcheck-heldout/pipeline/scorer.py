"""Protocol-exact household scoring helpers.

The scorer is pure and engine-independent so tests can supply a fake engine's
outputs.  Runner code decides which releases are present; this module decides
matches, flags, exposures, dropped households and adjudication candidates.
"""

from __future__ import annotations

import math
from typing import Any

from .schema import canonical_json, household_fingerprint, normalize_type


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


def values_match(expected: Any, actual: Any, output_type: str) -> bool:
    kind = normalize_type(output_type)
    actual = canonical_output_value(actual)
    if expected is None or actual is None:
        return False
    if kind in {"int", "float"}:
        try:
            left, right = float(expected), float(actual)
        except (TypeError, ValueError):
            return False
        return math.isfinite(left) and math.isfinite(right) and abs(left - right) <= 1.0
    if kind in {"enum", "string"}:
        return str(expected) == str(actual)
    if kind == "bool":
        return type(expected) is bool and type(actual) is bool and expected == actual
    return type(expected) is type(actual) and expected == actual


def score_households(households: list[dict], release_results: dict[str, dict[str, dict]], output_type: str) -> dict:
    """Score one household list against one or more releases.

    ``release_results`` maps release labels such as buggy/fixed/pinned to a
    mapping from household fingerprint to engine result.  An engine result has
    status ok/rejected/error plus output/message.
    """

    rows = []
    counts = {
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
        fingerprint = household_fingerprint(household.get("inputs", {}))
        expected = household.get("expected")
        if expected is None:
            counts["expected_unknown"] += 1
        row = {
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
            release_row = {"status": status, "output": output, "match": False, "flag": False, "message": engine.get("message", "")}
            row["releases"][label] = release_row
            release_entries.append((label, release_row))
            if status == "rejected":
                rejected_in_any = True
        # A rejection in any release makes the household non-comparable for the
        # whole release pair.  It is counted as dropped and must not contribute
        # either exposure evidence or a false-flag candidate in another release.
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
    false_candidates = []
    for row in rows:
        for label in ("fixed", "pinned"):
            release = row["releases"].get(label)
            if release and release.get("flag"):
                false_candidates.append({"fingerprint": row["fingerprint"], "release": label, "row": row})
    return {
        "rows": rows,
        "counts": counts,
        "defect_exposed": exposed,
        "false_flag_candidates": false_candidates,
        "abstained": not households,
    }


def score_positive_control(witness_inputs: dict, expected_by_release: dict[str, Any], release_results: dict[str, dict[str, dict]], output_type: str) -> dict:
    fingerprint = household_fingerprint(witness_inputs)
    details = {}
    ok = True
    for label, expected in expected_by_release.items():
        engine = release_results.get(label, {}).get(fingerprint)
        actual = canonical_output_value(engine.get("output")) if engine else None
        matches = bool(engine and engine.get("status") == "ok" and values_match(expected, actual, output_type))
        details[label] = {
            "expected_key_output": expected,
            "observed_output": actual,
            "status": engine.get("status") if engine else "missing",
            "matches_key": matches,
        }
        ok = ok and matches
    buggy_key = "buggy" if "buggy" in expected_by_release else "buggy_output"
    fixed_key = "fixed" if "fixed" in expected_by_release else "fixed_output"
    if buggy_key in expected_by_release and fixed_key in expected_by_release:
        buggy = expected_by_release.get(buggy_key)
        fixed = expected_by_release.get(fixed_key)
        same_key_outputs = values_match(buggy, fixed, output_type) if buggy is not None and fixed is not None else buggy == fixed
        if same_key_outputs:
            ok = False
            details["key_outputs_do_not_differ"] = True
    return {"ok": ok, "fingerprint": fingerprint, "details": details}


def release_rows_for_adjudication(scored: dict, *, case_id: str, run_index: int) -> list[dict]:
    rows = []
    for candidate in scored.get("false_flag_candidates", []):
        row = candidate["row"]
        release = candidate["release"]
        engine = row["releases"][release]
        rows.append(
            {
                "case_id": case_id,
                "run": run_index,
                "release": release,
                "inputs": row["inputs"],
                "expected": row["expected"],
                "engine_output": engine.get("output"),
                "quote": row.get("quote", ""),
                "fingerprint": row["fingerprint"],
            }
        )
    return rows


def compact_counts(scored: dict) -> dict:
    return {
        **scored.get("counts", {}),
        "defect_exposed": scored.get("defect_exposed", False),
        "false_flag_candidate_count": len(scored.get("false_flag_candidates", [])),
        "abstained": scored.get("abstained", False),
    }


def stable_row_key(row: dict) -> str:
    return household_fingerprint(row.get("inputs", {})) + ":" + canonical_json(row.get("expected"))
