"""Deterministic boundary-candidate enumeration and one-fact transition selection."""

from __future__ import annotations

import datetime as _datetime
import itertools
import json
import math
import re
from hashlib import sha256
from typing import Any, Callable

from .schema import canonical_json, normalize_type


def _unique(values):
    out = []
    seen = set()
    for value in values:
        marker = canonical_json(value)
        if marker not in seen:
            seen.add(marker)
            out.append(value)
    return out


def _numeric_levels(anchors: list[float], kind: str) -> list[float | int]:
    clean = sorted({float(value) for value in anchors if math.isfinite(float(value))})
    if not clean:
        base_levels = [0.0, 1.0, 100.0]
    else:
        # Keep the complete outer span but thin the middle deterministically
        # when a long rule contains many thresholds.
        max_levels = 24
        max_anchors = max(1, max_levels // 3)
        if len(clean) <= max_anchors:
            chosen = clean
        else:
            chosen = sorted({clean[round(index * (len(clean) - 1) / (max_anchors - 1))] for index in range(max_anchors)})
        base_levels = []
        for anchor in chosen:
            base_levels.extend([anchor - 1.0, anchor, anchor + 1.0])
        base_levels.extend([0.0, 1.0])
    levels = []
    for value in base_levels:
        if kind == "int":
            value = int(round(value))
        elif value.is_integer():
            value = int(value)
        levels.append(value)
    return _unique(levels)[:24]




def declared_enum_values(spec: dict) -> list[str]:
    values = list(spec.get("values") if isinstance(spec.get("values"), list) else [])
    text = " ".join(str(spec.get(key, "")) for key in ("unit", "definition"))
    for pattern in (r"values?\s+(?:include|are)\s*[:;]?\s*([^.]*)", r"one\s+of\s*[:;]?\s*([^.]*)"):
        for match in re.finditer(pattern, text, re.IGNORECASE):
            segment = match.group(1)
            values.extend(re.findall(r"'([^']{1,80})'|\"([^\"]{1,80})\"", segment))
    flattened = []
    for value in values:
        if isinstance(value, tuple):
            flattened.extend(part for part in value if part)
        elif isinstance(value, str):
            flattened.append(value)
    return flattened


def variable_levels(name: str, spec: dict, anchors: dict, enum_literals: dict, fallback_anchors: list[float] | None = None) -> list:
    kind = normalize_type(spec.get("type"))
    if kind == "bool":
        return [False, True]
    if kind in {"int", "float"}:
        return _numeric_levels(anchors.get(name, []) or list(fallback_anchors or []), kind)
    if kind == "date":
        mentioned = sorted(_unique(enum_literals.get(name, [])))
        declared = sorted(_unique(declared_enum_values(spec)))
        levels = []
        for value in mentioned:
            try:
                day = _datetime.date.fromisoformat(str(value)[:10])
                levels.extend([(day - _datetime.timedelta(days=1)).isoformat(), day.isoformat(), (day + _datetime.timedelta(days=1)).isoformat()])
            except ValueError:
                levels.append(value)
        levels.extend(declared)
        return _unique(levels)[:6]
    if kind in {"enum", "string"}:
        declared = sorted(_unique(declared_enum_values(spec)))
        mentioned = sorted(_unique(enum_literals.get(name, [])))
        return _unique([*mentioned, *declared])[:6]
    return []


def generate_candidates(
    variables: list[str],
    input_fields: dict[str, dict],
    anchors: dict[str, list[float]],
    enum_literals: dict[str, list[str]],
    *,
    max_full_product: int = 20000,
    structured_sample_size: int = 5000,
    fallback_anchors: list[float] | None = None,
) -> list[dict]:
    """Generate deterministic boundary-grid candidates for used variables only."""

    levels_by_name: dict[str, list] = {}
    ordered = [name for name in input_fields if name in variables]
    ordered.extend(name for name in variables if name not in ordered)
    for name in ordered:
        levels = variable_levels(name, input_fields[name], anchors, enum_literals, fallback_anchors)
        if not levels:
            return []
        levels_by_name[name] = levels
    if not ordered:
        return [{}]

    product_size = 1
    for levels in levels_by_name.values():
        product_size *= len(levels)

    def assignment(indices):
        return {name: levels_by_name[name][index] for name, index in zip(ordered, indices)}

    if product_size <= max_full_product:
        return [assignment(indices) for indices in itertools.product(*(range(len(levels_by_name[name])) for name in ordered))]

    # Long rules can make the full grid astronomical.  Keep every one-factor
    # boundary around a reference point, add structured pairs, then use a
    # deterministic hash-ordered sample.  This remains independent of the case
    # answer key and reproducible across runner machines.
    candidates = []
    base = {name: levels[0] for name, levels in levels_by_name.items()}
    candidates.append(base.copy())
    for name in ordered:
        for value in levels_by_name[name][1:]:
            row = base.copy()
            row[name] = value
            candidates.append(row)

    for left_index, right_index in itertools.combinations(range(len(ordered)), 2):
        left, right = ordered[left_index], ordered[right_index]
        for left_value in levels_by_name[left][:5]:
            for right_value in levels_by_name[right][:5]:
                row = base.copy()
                row[left] = left_value
                row[right] = right_value
                candidates.append(row)
                if len(candidates) >= structured_sample_size // 2:
                    break
            if len(candidates) >= structured_sample_size // 2:
                break
        if len(candidates) >= structured_sample_size // 2:
            break

    seed_material = canonical_json({name: levels_by_name[name] for name in ordered})
    random_rows = []
    for draw in range(structured_sample_size * 2):
        digest = sha256(f"{seed_material}|{draw}".encode()).digest()
        row = {}
        for offset, name in enumerate(ordered):
            levels = levels_by_name[name]
            row[name] = levels[digest[offset % len(digest)] % len(levels)]
        random_rows.append(row)
    candidates.extend(random_rows)

    unique = []
    seen = set()
    for row in candidates:
        marker = canonical_json(row)
        if marker not in seen:
            seen.add(marker)
            unique.append(row)
        if len(unique) >= structured_sample_size:
            break
    return unique




def outcomes_scorably_different(left: Any, right: Any) -> bool:
    """Whether two labels can ever score as different under the protocol.

    Numeric outputs match within one unit, so a smaller compiled transition is
    a correct calculation but cannot expose a defect.  Boolean values are not
    treated as numbers here even though Python subclasses int.
    """

    numeric = type(left) in {int, float} and type(right) in {int, float}
    if numeric and math.isfinite(float(left)) and math.isfinite(float(right)):
        return abs(float(left) - float(right)) > 1.0
    return left != right


def _marker(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def choose_quote(inputs: dict, clauses: list[dict] | None) -> str:
    if not clauses:
        return ""
    input_names = set(inputs)
    best = ""
    best_score = -1
    for clause in clauses:
        fields = set(clause.get("fields") or [])
        score = len(fields & input_names) * 3 + len(fields)
        quote = str(clause.get("quote", ""))
        if score > best_score or (score == best_score and len(quote) < len(best)):
            best = quote
            best_score = score
    return best or str(clauses[0].get("quote", ""))


def select_labeled_households(
    candidates: list[dict],
    evaluate: Callable[[dict], Any],
    variables: list[str],
    input_fields: dict[str, dict],
    anchors: dict[str, list[float]] | None = None,
    *,
    clauses: list[dict] | None = None,
    limit: int = 40,
) -> list[dict]:
    """Evaluate candidates and prefer pairs differing in exactly one fact.

    Households whose compiled outcome is unknown are omitted.  If the grid
    contains no output-changing one-fact transition, the conservative result is
    an empty list (the caller reports an abstention) rather than a confident
    but untested label.
    """

    anchors = anchors or {}
    entries = []
    seen = set()
    for row in candidates:
        inputs = {name: row[name] for name in variables if name in row}
        marker = canonical_json(inputs)
        if marker in seen:
            continue
        seen.add(marker)
        expected = evaluate(inputs)
        if expected is None:
            continue
        entries.append({"inputs": inputs, "expected": expected, "key": marker})
    if not entries:
        return []

    by_key = {entry["key"]: entry for entry in entries}
    groups: dict[tuple, list[dict]] = {}
    variable_order = {name: index for index, name in enumerate(variables)}
    for entry in entries:
        inputs = entry["inputs"]
        for name in variables:
            if name not in inputs:
                continue
            others = tuple((other, _marker(inputs[other])) for other in variables if other != name and other in inputs)
            groups.setdefault((name, others), []).append(entry)

    edges = []
    for (name, _others), group in groups.items():
        if len(group) < 2:
            continue
        def level_order(item):
            value = item["inputs"].get(name)
            if type(value) in {int, float}:
                return (0, float(value), _marker(value))
            return (1, 0, _marker(value))

        group = sorted(group, key=level_order)
        for left, right in zip(group, group[1:]):
            if not outcomes_scorably_different(left["expected"], right["expected"]):
                continue
            lv, rv = left["inputs"].get(name), right["inputs"].get(name)
            crosses = 0
            if isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
                low, high = sorted((float(lv), float(rv)))
                crosses = sum(1 for anchor in anchors.get(name, []) if low <= float(anchor) <= high)
            distance = sum(1 for value in left["inputs"].values() if value not in (0, False))
            edges.append(
                {
                    "variable": name,
                    "left": left,
                    "right": right,
                    "crosses": crosses,
                    "distance": distance,
                    "span": abs(float(rv) - float(lv)) if isinstance(lv, (int, float)) and isinstance(rv, (int, float)) else 0,
                }
            )

    edges.sort(
        key=lambda edge: (
            -edge["crosses"],
            variable_order.get(edge["variable"], 999),
            edge["span"],
            edge["distance"],
            canonical_json(edge["left"]["inputs"]),
            canonical_json(edge["right"]["inputs"]),
        )
    )

    selected: dict[str, dict] = {}
    ordered_rows: list[dict] = []
    covered_variables = set()

    def add_entry(entry):
        if entry["key"] in selected or len(ordered_rows) >= limit:
            return False
        selected[entry["key"]] = entry
        ordered_rows.append(entry)
        return True

    # First cover as many distinct boundary variables as possible, then spend
    # remaining capacity on additional transition pairs.
    for require_new in (True, False):
        for edge in edges:
            if len(ordered_rows) >= limit:
                break
            if require_new and edge["variable"] in covered_variables:
                continue
            before = len(ordered_rows)
            add_entry(edge["left"])
            add_entry(edge["right"])
            if len(ordered_rows) > before:
                covered_variables.add(edge["variable"])
        if len(ordered_rows) >= limit:
            break

    if not ordered_rows:
        return []

    # Fill unused capacity with evaluated boundary-grid points that add level
    # or outcome diversity.  These are supplementary controls; the transition
    # pairs above are the primary evidence.
    covered_levels = {
        (name, _marker(entry["inputs"].get(name)))
        for entry in ordered_rows
        for name in variables
        if name in entry["inputs"]
    }
    outcome_counts = {}
    for entry in ordered_rows:
        outcome_counts[_marker(entry["expected"])] = outcome_counts.get(_marker(entry["expected"]), 0) + 1
    while len(ordered_rows) < limit:
        best = None
        best_score = -1
        for entry in entries:
            if entry["key"] in selected:
                continue
            new_levels = sum(
                1
                for name in variables
                if name in entry["inputs"] and (name, _marker(entry["inputs"][name])) not in covered_levels
            )
            outcome_penalty = outcome_counts.get(_marker(entry["expected"]), 0)
            score = new_levels * 10 - outcome_penalty
            if score > best_score:
                best = entry
                best_score = score
        if best is None or best_score < 0:
            break
        add_entry(best)
        for name in variables:
            if name in best["inputs"]:
                covered_levels.add((name, _marker(best["inputs"][name])))
        outcome_counts[_marker(best["expected"])] = outcome_counts.get(_marker(best["expected"]), 0) + 1
        if best_score == 0 and len(ordered_rows) >= min(limit, 12):
            break

    return [
        {"inputs": entry["inputs"], "expected": entry["expected"], "quote": choose_quote(entry["inputs"], clauses)}
        for entry in ordered_rows[:limit]
    ]
