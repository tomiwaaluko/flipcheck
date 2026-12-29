"""Deterministic boundary-candidate enumeration and one-fact transition selection."""

from __future__ import annotations

import datetime as _datetime
import itertools
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from hashlib import sha256
from typing import Any, Callable

from contracts.schemas import (
    MAX_CUSTOM_HOUSEHOLDS,
    MAX_PRESET_HOUSEHOLDS,
    ApprovalTarget,
    ClauseSpec,
    HouseholdInputRow,
    InputFieldSpec,
    OpenQuestion,
    canonical_json,
    compute_household_fingerprint,
    normalize_json,
)

from .expr import compile_expression, expression_variables
from .schema import field_map, normalize_type

_MISSING = object()

# StateCode enum from the pinned PolicyEngine US 2.239.23 release.
SUPPORTED_EVALUATION_STATES = frozenset(
    "AK AL AR AZ CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT "
    "NC ND NE NH NJ NM NV NY OH OK OR PA RI SC SD TN TX UT VA VT WA WI WV WY "
    "GU MP PW PR VI AA AE AP".split()
)
_STATE_ALIAS_FIELDS = frozenset(code.casefold() for code in SUPPORTED_EVALUATION_STATES) | {
    "state_name", "state_fips", "state_code_str", "state_group", "state_group_str",
}


def has_state_alias(fields: Iterable[str]) -> bool:
    """Detect declarations that could override or contradict state_code in the engine."""
    return any(name.casefold() in _STATE_ALIAS_FIELDS for name in fields)


def _unique(values: Sequence[Any]) -> list[Any]:
    out: list[Any] = []
    seen: set[str] = set()
    for value in values:
        marker = canonical_json(value)
        if marker not in seen:
            seen.add(marker)
            out.append(value)
    return out


def _expand_numeric_anchor(anchor: float, kind: str) -> list[float | int]:
    if kind == "int":
        if anchor.is_integer():
            base = int(anchor)
            return [base - 1, base, base + 1]
        low = math.floor(anchor)
        high = math.ceil(anchor)
        return [low - 1, low, high, high + 1]
    values = [anchor - 1.0, anchor, anchor + 1.0]
    return [int(value) if value.is_integer() else value for value in values]


def _numeric_levels(anchors: list[float], kind: str) -> list[float | int]:
    clean = sorted({float(value) for value in anchors if math.isfinite(float(value))})
    if not clean:
        base_levels = [0.0, 1.0, 100.0]
        return [int(round(value)) if kind == "int" else (int(value) if value.is_integer() else value) for value in base_levels]

    # Preserve every anchor for normal-sized tables (e.g., R12's 9 sizes,
    # R10's 14 sizes) while thinning uniformly on large anchor sets without
    # truncating the top anchors.
    max_anchors = 16
    max_levels = 36

    def expand(chosen: list[float]) -> list[float | int]:
        raw: list[float | int] = []
        for anchor in chosen:
            raw.extend(_expand_numeric_anchor(anchor, kind))
        raw.extend([0, 1])
        return _unique(raw)

    if len(clean) <= max_anchors:
        levels = expand(clean)
        if len(levels) <= max_levels:
            return levels

    budget = min(len(clean), max_levels // 3)
    while budget >= 2:
        indices = {round(index * (len(clean) - 1) / (budget - 1)) for index in range(budget)}
        chosen = [clean[index] for index in sorted(indices)]
        levels = expand(chosen)
        if len(levels) <= max_levels:
            return levels
        budget -= 1

    return expand([clean[0], clean[-1]])[:max_levels]


def declared_enum_values(spec: InputFieldSpec | Mapping[str, Any]) -> list[str]:
    """Extract declared enum/categorical values from metadata or definition text."""

    if isinstance(spec, InputFieldSpec):
        raw_values: list[Any] = []
        text = f"{spec.unit} {spec.definition}"
    else:
        raw_values = list(spec.get("values")) if isinstance(spec.get("values"), list) else []
        text = " ".join(str(spec.get(key, "")) for key in ("unit", "definition"))

    values: list[str] = [v.strip() for v in raw_values if isinstance(v, str) and v.strip()]

    for pattern in (r"values?\s+(?:include|are)\s*[:;]?\s*([^.]*)", r"one\s+of\s*[:;]?\s*([^.]*)"):
        for match in re.finditer(pattern, text, re.IGNORECASE):
            segment = match.group(1)
            for q1, q2 in re.findall(r"'([^']{1,80})'|\"([^\"]{1,80})\"", segment):
                token = (q1 or q2).strip()
                if token:
                    values.append(token)

    # Support corpus wording like: "values: SINGLE, JOINT, SEPARATE, HEAD_OF_HOUSEHOLD, SURVIVING_SPOUSE"
    for match in re.finditer(r"\bvalues?\s*:\s*([^.;\n]+)", text, re.IGNORECASE):
        segment = match.group(1)
        for part in segment.split(","):
            token = part.strip().strip("'\"")
            if token and not any(ch.isspace() for ch in token):
                values.append(token)

    return _unique(values)


def variable_levels(
    name: str,
    spec: InputFieldSpec | Mapping[str, Any],
    anchors: Mapping[str, Sequence[float]],
    enum_literals: Mapping[str, Sequence[str]],
    fallback_anchors: Sequence[float] | None = None,
) -> list[Any]:
    kind = normalize_type(spec.type if isinstance(spec, InputFieldSpec) else spec.get("type"))
    if kind == "bool":
        return [False, True]
    if kind in {"int", "float"}:
        field_anchors = list(anchors.get(name, [])) or list(fallback_anchors or [])
        return _numeric_levels(field_anchors, kind)
    if kind == "date":
        mentioned = sorted(_unique(list(enum_literals.get(name, []))))
        declared = sorted(_unique(declared_enum_values(spec)))
        levels: list[str] = []
        for value in mentioned:
            try:
                day = _datetime.date.fromisoformat(str(value)[:10])
                levels.extend(
                    [
                        (day - _datetime.timedelta(days=1)).isoformat(),
                        day.isoformat(),
                        (day + _datetime.timedelta(days=1)).isoformat(),
                    ]
                )
            except ValueError:
                levels.append(str(value))
        levels.extend(declared)
        return _unique(levels)[:6]
    if kind in {"enum", "string"}:
        declared = sorted(_unique(declared_enum_values(spec)))
        mentioned = sorted(_unique(list(enum_literals.get(name, []))))
        return _unique([*mentioned, *declared])[:10]
    return []


def computed_thresholds(
    rule: Any,
    fields: Mapping[str, Mapping[str, Any]],
    levels: Mapping[str, Sequence[Any]],
    *,
    max_combos: int = 5000,
) -> dict[str, set[float]]:
    """Evaluate dependent threshold expressions (e.g., ``table(size) / 12``)."""

    found: dict[str, set[float]] = {}

    def walk(node: Any) -> None:
        if not isinstance(node, list) or not node:
            return
        if node[0] in {"lt", "le", "gt", "ge", "eq", "ne"} and len(node) == 3:
            for field_node, other_node in ((node[1], node[2]), (node[2], node[1])):
                if isinstance(field_node, list) and field_node[:1] == ["var"] and len(field_node) == 2:
                    target_field = field_node[1]
                    dep_names = sorted(expression_variables(other_node))
                    if dep_names and target_field not in dep_names and all(n in levels and levels[n] for n in dep_names):
                        field_kind = normalize_type(fields.get(target_field, {}).get("type"))
                        if field_kind not in {"int", "float"}:
                            continue
                        try:
                            evaluate_side, _ = compile_expression(other_node, fields, "float")
                        except Exception:
                            continue
                        combo_count = 1
                        for n in dep_names:
                            combo_count *= len(levels[n])
                            if combo_count > max_combos:
                                break
                        if combo_count <= max_combos:
                            for combo in itertools.product(*(levels[n] for n in dep_names)):
                                value = evaluate_side(dict(zip(dep_names, combo)))
                                if type(value) in {int, float} and math.isfinite(float(value)):
                                    found.setdefault(target_field, set()).add(float(value))
        for child in node[1:]:
            walk(child)

    walk(rule)
    return found


def find_undecided_null_branches(rule: Any) -> list[tuple[set[str], str]]:
    null_branches: list[tuple[set[str], str]] = []

    def walk(node: Any, cond_vars: set[str]) -> None:
        if node is None:
            null_branches.append((set(cond_vars), "top-level or direct null expression"))
            return
        if not isinstance(node, list) or not node:
            return
        op = node[0]
        if op == "if" and len(node) == 4:
            branch_vars = cond_vars | expression_variables(node[1])
            if node[2] is None:
                null_branches.append((branch_vars, "when condition holds"))
            else:
                walk(node[2], branch_vars)
            if node[3] is None:
                null_branches.append((branch_vars, "when condition does not hold"))
            else:
                walk(node[3], branch_vars)
            return
        if op == "coalesce":
            return
        for child in node[1:]:
            walk(child, cond_vars)

    walk(rule, set())
    return null_branches


def surface_open_questions(
    rule: Any,
    clauses: Sequence[ClauseSpec | Mapping[str, Any]] | None = None,
    existing: Sequence[OpenQuestion | Mapping[str, Any]] | None = None,
) -> list[OpenQuestion]:
    """Detect ``null`` branches in ``rule`` and surface them as ``OpenQuestion`` entries.

    Preserves any existing open questions and appends synthesized questions for
    undecided ``null`` branches that lack an existing prompt.
    """

    parsed_existing: list[OpenQuestion] = [
        q if isinstance(q, OpenQuestion) else OpenQuestion.model_validate(q) for q in (existing or [])
    ]
    clause_objs: list[ClauseSpec] = [
        c if isinstance(c, ClauseSpec) else ClauseSpec.model_validate(c) for c in (clauses or [])
    ]
    seen_ids = {q.id for q in parsed_existing}

    null_branches = find_undecided_null_branches(rule)

    synthesized: list[OpenQuestion] = []
    unmatched_existing = list(parsed_existing)
    auto_idx = 1
    for branch_vars, branch_desc in null_branches:
        matching_clauses = [
            c.id for c in clause_objs if (set(c.fields) & branch_vars) or (not branch_vars and not c.fields)
        ]
        matching_set = set(matching_clauses)
        matched_idx = None
        if matching_set:
            for idx_q, q in enumerate(unmatched_existing):
                if q.resolved_value is None and set(q.affected_clause_ids) & matching_set:
                    matched_idx = idx_q
                    break

        if matched_idx is None:
            var_text = ", ".join(sorted(branch_vars)) if branch_vars else "this rule"
            prompt = f"Rule leaves outcome undecided ({branch_desc}) involving {var_text}. What should it return?"
            for idx_q, q in enumerate(unmatched_existing):
                if q.resolved_value is None and not q.affected_clause_ids and q.prompt == prompt:
                    matched_idx = idx_q
                    break

        if matched_idx is not None:
            unmatched_existing.pop(matched_idx)
            continue

        while f"Q_AUTO_{auto_idx}" in seen_ids:
            auto_idx += 1
        qid = f"Q_AUTO_{auto_idx}"
        seen_ids.add(qid)
        auto_idx += 1

        var_text = ", ".join(sorted(branch_vars)) if branch_vars else "this rule"
        prompt = f"Rule leaves outcome undecided ({branch_desc}) involving {var_text}. What should it return?"
        synthesized.append(
            OpenQuestion(
                id=qid,
                prompt=prompt[:1000],
                default_assumption="Specify the expected value (e.g., false or 0) for this branch.",
                resolved_value=None,
                affected_clause_ids=matching_clauses[:64],
            )
        )

    return [*parsed_existing, *synthesized]


def generate_candidates(
    variables: Sequence[str],
    input_fields: Mapping[str, Any],
    anchors: Mapping[str, Sequence[float]],
    enum_literals: Mapping[str, Sequence[str]],
    *,
    rule: Any = None,
    context_inputs: Mapping[str, Any] | None = None,
    max_full_product: int = 20000,
    structured_sample_size: int = 5000,
    fallback_anchors: Sequence[float] | None = None,
) -> list[dict[str, Any]]:
    """Generate deterministic boundary-grid candidates for used variables."""

    fields = field_map(input_fields)
    ordered = [name for name in fields if name in variables]
    ordered.extend(name for name in variables if name not in ordered)
    if not ordered:
        return [{}]

    state = (context_inputs or {}).get("state_code")
    levels_by_name: dict[str, list[Any]] = {}
    for name in ordered:
        # Pin the candidate domain so selection and dependent thresholds see the approved state.
        levels = (
            [state] if name == "state_code" and isinstance(state, str)
            else variable_levels(name, fields[name], anchors, enum_literals, fallback_anchors)
        )
        if not levels:
            return []
        levels_by_name[name] = levels

    if rule is not None:
        dep_thresholds = computed_thresholds(rule, fields, levels_by_name)
        for name, values in dep_thresholds.items():
            kind = normalize_type(fields[name].get("type"))
            existing_anchors = list(anchors.get(name, []))
            combined: list[float | int] = []
            for v in sorted(set(values) | {float(a) for a in existing_anchors}):
                combined.extend([v - 1.0, v, v + 1.0])
            combined.append(0.0)
            formatted: list[float | int] = []
            for val in combined:
                if kind == "int":
                    formatted.append(int(round(val)))
                elif float(val).is_integer():
                    formatted.append(int(val))
                else:
                    formatted.append(float(val))
            levels_by_name[name] = sorted(_unique(formatted), key=float)

    product_size = 1
    for levels in levels_by_name.values():
        product_size *= len(levels)

    def assignment(indices: tuple[int, ...]) -> dict[str, Any]:
        return {name: levels_by_name[name][index] for name, index in zip(ordered, indices)}

    if product_size <= max_full_product:
        return [
            assignment(indices)
            for indices in itertools.product(*(range(len(levels_by_name[name])) for name in ordered))
        ]

    candidates: list[dict[str, Any]] = []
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
    for draw in range(structured_sample_size * 2):
        digest = sha256(f"{seed_material}|{draw}".encode("utf-8")).digest()
        row = {}
        for offset, name in enumerate(ordered):
            levels = levels_by_name[name]
            row[name] = levels[digest[offset % len(digest)] % len(levels)]
        candidates.append(row)

    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in candidates:
        marker = canonical_json(row)
        if marker not in seen:
            seen.add(marker)
            unique.append(row)
        if len(unique) >= structured_sample_size:
            break
    return unique


def outcomes_scorably_different(left: Any, right: Any) -> bool:
    """Whether two labels differ beyond numeric tolerance (1.0)."""

    if (type(left) is bool) != (type(right) is bool):
        return True
    numeric = type(left) in {int, float} and type(right) in {int, float}
    if numeric and math.isfinite(float(left)) and math.isfinite(float(right)):
        return abs(float(left) - float(right)) > 1.0
    return left != right


def _marker(value: Any) -> str:
    return canonical_json(value)


_CITATION_RE = re.compile(
    r"\b\d+\s+(?:CFR|C\.F\.R\.|U\.?S\.?C\.?|FR|F\.R\.)\s+[\d.\-a-zA-Z()]+"
    r"|\b(?:P\.?\s*L\.?|Pub\.?\s*L\.?|N\.?J\.?S\.?(?:A\.?)?)\s*[\dA-Za-z:.\-]+(?:\s*,\s*c\.\s*\d+)?"
    r"|§+\s*[\d.\-a-zA-Z()]+"
    r"|\b(?:19|20)\d{2}-\d{2}-\d{2}\b",
    re.IGNORECASE,
)
_STRUCTURAL_REF_RE = re.compile(
    r"\b(?:chapters?|ch\.?|sections?|secs?\.?|rules?|articles?|art\.?|parts?|subparts?|"
    r"titles?|subtitles?|subchapters?|paragraphs?|paras?\.?|subparagraphs?|clauses?|subclauses?|"
    r"subsections?|subsecs?\.?|items?|divisions?|div\.?|lines?|pages?|pp?\.?|forms?|schedules?|sched\.?|"
    r"appendix(?:es)?|app\.?|tables?|exhibits?|figures?|figs?\.?|notes?|footnotes?|steps?)\s+"
    r"\(?\d+(?:\.\d+)*(?:[a-zA-Z]|\([a-zA-Z0-9]+\))*\)?"
    r"(?:\s*(?:,\s*(?:and|or)?\s*|and|or|to|through|-|–)\s*\(?\d+(?:\.\d+)*(?:[a-zA-Z]|\([a-zA-Z0-9]+\))*\)?)*",
    re.IGNORECASE,
)
_OUTLINE_ITEM_RE = re.compile(r"(?:^|[\n:])\s*\d+\.(?!\d)|\((?!\$)\d+\)")
_NUMERIC_LITERAL_RE = re.compile(r"\$?\d[\d,]*(?:\.\d+)?")


def _extract_quote_numbers(quote: str) -> list[float]:
    """Extract numeric values from a regulatory quote while ignoring citation/section numbers."""

    cleaned = _CITATION_RE.sub(" ", quote)
    cleaned = _STRUCTURAL_REF_RE.sub(" ", cleaned)
    cleaned = _OUTLINE_ITEM_RE.sub(" ", cleaned)
    numbers: list[float] = []
    for match in _NUMERIC_LITERAL_RE.findall(cleaned):
        raw = match.replace("$", "").replace(",", "")
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value):
            numbers.append(value)
    return numbers


def _trace_rule_execution(
    node: Any, inputs: Mapping[str, Any]
) -> tuple[Any, set[str], set[float], set[str]]:
    """Evaluate ``node`` on ``inputs`` and collect fields/literals on the active path."""

    if not isinstance(node, list):
        if type(node) in {int, float} and math.isfinite(float(node)):
            return node, set(), {float(node)}, set()
        if isinstance(node, str):
            return node, set(), set(), {node.lower()}
        return node, set(), set(), set()

    if not node:
        return None, set(), set(), set()

    op, *args = node
    if op == "var" and len(args) == 1 and isinstance(args[0], str):
        return inputs.get(args[0]), {args[0]}, set(), set()

    if op == "if" and len(args) == 3:
        dec, cf, cn, cs = _trace_rule_execution(args[0], inputs)
        if dec is True:
            val, bf, bn, bs = _trace_rule_execution(args[1], inputs)
            return val, cf | bf, cn | bn, cs | bs
        if dec is False:
            val, bf, bn, bs = _trace_rule_execution(args[2], inputs)
            return val, cf | bf, cn | bn, cs | bs
        return None, cf, cn, cs

    if op == "coalesce":
        for arg in args:
            val, af, an, a_s = _trace_rule_execution(arg, inputs)
            if val is not None:
                return val, af, an, a_s
        return None, set(), set(), set()

    if op in {"and", "or"}:
        traced = [_trace_rule_execution(arg, inputs) for arg in args]
        vals = [item[0] for item in traced]
        if op == "and":
            if False in vals:
                relevant = [item for item in traced if item[0] is False]
                res: Any = False
            elif None in vals:
                relevant = [item for item in traced if item[0] is None]
                res = None
            else:
                relevant = traced
                res = True
        else:
            if True in vals:
                relevant = [item for item in traced if item[0] is True]
                res = True
            elif None in vals:
                relevant = [item for item in traced if item[0] is None]
                res = None
            else:
                relevant = traced
                res = False
        fields: set[str] = set()
        nums: set[float] = set()
        strs: set[str] = set()
        for _, af, an, a_s in relevant:
            fields |= af
            nums |= an
            strs |= a_s
        return res, fields, nums, strs

    if op == "not" and len(args) == 1:
        val, af, an, a_s = _trace_rule_execution(args[0], inputs)
        return (None if val is None else not val), af, an, a_s

    if op in {"eq", "ne", "lt", "le", "gt", "ge"} and len(args) == 2:
        lval, lf, ln, ls = _trace_rule_execution(args[0], inputs)
        rval, rf, rn, rs = _trace_rule_execution(args[1], inputs)
        fields = lf | rf
        if lval is None or rval is None:
            return None, fields, set(), set()
        try:
            cmp_res = {
                "eq": lval == rval,
                "ne": lval != rval,
                "lt": lval < rval,
                "le": lval <= rval,
                "gt": lval > rval,
                "ge": lval >= rval,
            }[op]
        except (TypeError, ValueError, OverflowError):
            return None, fields, set(), set()
        # Only retain equality literals when the equality actually matched, so
        # non-matching branches (e.g., eq(size, 2) when size==3) don't pollute traces.
        if op == "eq" and not cmp_res:
            return bool(cmp_res), fields, set(), set()
        return bool(cmp_res), fields, ln | rn, ls | rs

    traced = [_trace_rule_execution(arg, inputs) for arg in args]
    vals = [item[0] for item in traced]
    fields = set().union(*(item[1] for item in traced))
    nums = set().union(*(item[2] for item in traced))
    strs = set().union(*(item[3] for item in traced))
    if any(v is None for v in vals):
        return None, fields, nums, strs
    try:
        if op == "add":
            res = vals[0]
            for v in vals[1:]:
                res += v
        elif op == "sub":
            res = vals[0]
            for v in vals[1:]:
                res -= v
        elif op == "mul":
            res = vals[0]
            for v in vals[1:]:
                res *= v
        elif op == "div":
            res = vals[0]
            for v in vals[1:]:
                if v == 0:
                    return None, fields, nums, strs
                res /= v
        elif op == "min":
            res = min(vals)
        elif op == "max":
            res = max(vals)
        elif op == "abs" and len(vals) == 1:
            res = abs(vals[0])
        elif op == "round" and len(vals) == 1:
            res = math.floor(vals[0] + 0.5) if vals[0] >= 0 else math.ceil(vals[0] - 0.5)
        elif op == "floor" and len(vals) == 1:
            res = math.floor(vals[0])
        elif op == "ceil" and len(vals) == 1:
            res = math.ceil(vals[0])
        else:
            return None, fields, nums, strs
        if type(res) in {int, float} and math.isfinite(float(res)):
            return res, fields, nums, strs
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        pass
    return None, fields, nums, strs


QUOTE_PAIR_SEPARATOR = " \u2016 "
QUOTE_PAIR_FALLBACK_SEPARATORS = (QUOTE_PAIR_SEPARATOR, " /// ", "\n\u2016\n")


def _score_clause_for_inputs(
    clause: ClauseSpec | Mapping[str, Any],
    inputs: Mapping[str, Any],
    *,
    active_fields: set[str],
    active_numbers: set[float],
    active_strings: set[str],
    changed_field: str | None = None,
) -> tuple[int, int, int, int, int, int, int, int, int]:
    if isinstance(clause, ClauseSpec):
        fields = set(clause.fields)
        quote = clause.quote
    else:
        fields = set(clause.get("fields") or [])
        quote = str(clause.get("quote", ""))

    input_names = set(inputs)
    quote_nums = _extract_quote_numbers(quote)
    quote_lower = quote.lower()

    active_field_matches = len(fields & active_fields)
    fired = 1 if active_field_matches > 0 else 0
    num_matches = sum(
        1 for num in active_numbers if any(abs(qn - num) < 1e-4 for qn in quote_nums)
    )
    str_matches = sum(1 for s in active_strings if len(s) >= 3 and s in quote_lower)
    changed_match = (
        1
        if (
            changed_field
            and changed_field in fields
            and (not active_fields or changed_field in active_fields)
        )
        else 0
    )
    unrelated_fields = len(fields - active_fields) if active_fields else 0
    input_field_matches = len(fields & input_names)
    return (
        fired,
        num_matches,
        str_matches,
        changed_match,
        active_field_matches,
        -unrelated_fields,
        input_field_matches,
        len(fields),
        -len(quote),
    )


def choose_quote(
    inputs: Mapping[str, Any],
    clauses: Sequence[ClauseSpec | Mapping[str, Any]] | None,
    *,
    rule: Any = None,
    changed_field: str | None = None,
) -> str:
    if not clauses:
        return ""
    effective_changed = None if changed_field in {None, "(single)", "(constant)"} else changed_field
    if rule is not None:
        _, active_fields, active_numbers, active_strings = _trace_rule_execution(rule, inputs)
    else:
        active_fields, active_numbers, active_strings = set(), set(), set()

    best = ""
    best_score: tuple[int, ...] | None = None
    for clause in clauses:
        quote = clause.quote if isinstance(clause, ClauseSpec) else str(clause.get("quote", ""))
        score = _score_clause_for_inputs(
            clause,
            inputs,
            active_fields=active_fields,
            active_numbers=active_numbers,
            active_strings=active_strings,
            changed_field=effective_changed,
        )
        if best_score is None or score > best_score:
            best = quote
            best_score = score
    first = clauses[0]
    return best or (first.quote if isinstance(first, ClauseSpec) else str(first.get("quote", "")))


def choose_quote_for_pair(
    left_inputs: Mapping[str, Any],
    right_inputs: Mapping[str, Any],
    clauses: Sequence[ClauseSpec | Mapping[str, Any]] | None,
    *,
    rule: Any = None,
    changed_field: str | None = None,
) -> str:
    """Select the governing official quote(s) for a pair of households.

    When both households evaluate under the same clause, returns that single
    verbatim quote. When the pair legitimately straddles two distinct governing
    clauses (e.g., an ``spm_unit_size`` flip between size 2 and size 3), joins
    both in order with ``QUOTE_PAIR_SEPARATOR`` (falling back to an unused
    delimiter if a source quote itself contains ``QUOTE_PAIR_SEPARATOR``).
    """

    if not clauses:
        return ""
    left_quote = choose_quote(left_inputs, clauses, rule=rule, changed_field=changed_field)
    right_quote = choose_quote(right_inputs, clauses, rule=rule, changed_field=changed_field)
    if left_quote == right_quote or not right_quote:
        return left_quote
    if not left_quote:
        return right_quote
    separator = next(
        (sep for sep in QUOTE_PAIR_FALLBACK_SEPARATORS if sep not in left_quote and sep not in right_quote),
        QUOTE_PAIR_SEPARATOR,
    )
    return f"{left_quote}{separator}{right_quote}"


def select_labeled_households(
    candidates: Sequence[Mapping[str, Any]],
    evaluate: Callable[[dict[str, Any]], Any],
    variables: Sequence[str],
    anchors: Mapping[str, Sequence[float]] | None = None,
    *,
    clauses: Sequence[ClauseSpec | Mapping[str, Any]] | None = None,
    limit: int = MAX_CUSTOM_HOUSEHOLDS,
) -> list[dict[str, Any]]:
    """Evaluate candidates, prioritizing one-fact transition pairs up to ``limit``.

    Unlike the held-out selector, one-sided rules (where ``null`` sits on the
    other side of a boundary) and constant rules do NOT discard known entries.
    """

    anchors = anchors or {}
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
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

    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    variable_order = {name: index for index, name in enumerate(variables)}
    for entry in entries:
        inputs = entry["inputs"]
        for name in variables:
            if name not in inputs:
                continue
            others = tuple((other, _marker(inputs[other])) for other in variables if other != name and other in inputs)
            groups.setdefault((name, others), []).append(entry)

    edges: list[dict[str, Any]] = []
    for (name, _others), group in groups.items():
        if len(group) < 2:
            continue

        def level_order(item: dict[str, Any]) -> tuple[int, float, str]:
            value = item["inputs"].get(name)
            if type(value) in {int, float}:
                return (0, float(value), _marker(value))
            return (1, 0.0, _marker(value))

        ordered_group = sorted(group, key=level_order)
        for left, right in zip(ordered_group, ordered_group[1:]):
            if not outcomes_scorably_different(left["expected"], right["expected"]):
                continue
            lv, rv = left["inputs"].get(name), right["inputs"].get(name)
            crosses = 0
            if type(lv) in {int, float} and type(rv) in {int, float}:
                low, high = sorted((float(lv), float(rv)))
                crosses = sum(1 for anchor in anchors.get(name, []) if low <= float(anchor) <= high)
            distance = sum(1 for value in left["inputs"].values() if value not in (0, False))
            span = abs(float(rv) - float(lv)) if type(lv) in {int, float} and type(rv) in {int, float} else 0.0
            edges.append(
                {
                    "variable": name,
                    "left": left,
                    "right": right,
                    "crosses": crosses,
                    "distance": distance,
                    "span": span,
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

    selected: dict[str, dict[str, Any]] = {}
    ordered_rows: list[dict[str, Any]] = []
    covered_variables: set[str] = set()

    def add_entry(entry: dict[str, Any]) -> bool:
        if entry["key"] in selected or len(ordered_rows) >= limit:
            return False
        selected[entry["key"]] = entry
        ordered_rows.append(entry)
        return True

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

    # Fill remaining capacity up to `limit` with diverse evaluated grid points
    # (and handle one-sided rules where `edges` was empty without returning []).
    covered_levels = {
        (name, _marker(entry["inputs"].get(name)))
        for entry in ordered_rows
        for name in variables
        if name in entry["inputs"]
    }
    outcome_counts: dict[str, int] = {}
    for entry in ordered_rows:
        outcome_counts[_marker(entry["expected"])] = outcome_counts.get(_marker(entry["expected"]), 0) + 1

    while len(ordered_rows) < limit and len(selected) < len(entries):
        best = None
        best_score = -10**9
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
        if best is None:
            break
        add_entry(best)
        for name in variables:
            if name in best["inputs"]:
                covered_levels.add((name, _marker(best["inputs"][name])))
        outcome_counts[_marker(best["expected"])] = outcome_counts.get(_marker(best["expected"]), 0) + 1

    return [
        {"inputs": entry["inputs"], "expected": entry["expected"], "quote": choose_quote(entry["inputs"], clauses)}
        for entry in ordered_rows[:limit]
    ]


def _constant_rule_candidates(
    fields: Mapping[str, Mapping[str, Any]],
    context_inputs: Mapping[str, Any],
    limit: int,
) -> list[dict[str, Any]]:
    """Generate deterministic baseline + one-fact probes for constant rules."""

    base = dict(context_inputs)
    rows: list[dict[str, Any]] = [base]
    seen = {canonical_json(base)}
    probe_cap = min(limit, 24)

    for name, spec in fields.items():
        if len(rows) >= probe_cap:
            break
        if name == "state_code":
            continue
        kind = normalize_type(spec.get("type"))
        probe_values: list[Any] = []
        if kind == "bool":
            probe_values = [False, True]
        elif kind in {"enum", "string"}:
            probe_values = declared_enum_values(spec)[:3]
        elif kind in {"int", "float"}:
            probe_values = [0, 1] if kind == "int" else [0.0, 100.0]

        for val in probe_values:
            if len(rows) >= probe_cap:
                break
            candidate = {**base, name: val}
            marker = canonical_json(candidate)
            if marker not in seen:
                seen.add(marker)
                rows.append(candidate)

    return rows


def generate_households(
    target: ApprovalTarget,
    *,
    is_preset: bool = False,
    max_households: int | None = None,
) -> list[HouseholdInputRow]:
    """Generate deterministic boundary test households for an approved target.

    Default cap is ``MAX_CUSTOM_HOUSEHOLDS`` (100) so callers passing the result
    directly to ``EngineJobRequest(..., is_preset=False)`` stay within contract
    limits; pass ``is_preset=True`` for presets (up to ``MAX_PRESET_HOUSEHOLDS`` = 252).
    """

    parsed = target if isinstance(target, ApprovalTarget) else ApprovalTarget.model_validate(target)
    state_code = parsed.context_defaults.get("state_code")
    if not isinstance(state_code, str) or state_code not in SUPPORTED_EVALUATION_STATES:
        raise ValueError("context_defaults must include a supported state_code")

    fields = field_map(parsed.input_fields)
    if has_state_alias(fields):
        raise ValueError("Use state_code as the only state input.")
    if "state_code" not in fields:
        raise ValueError("input_fields must declare state_code")
    if parsed.output_variable.name in fields:
        raise ValueError("the output variable cannot also be an input")
    context_inputs = {
        key: normalize_json(value)
        for key, value in parsed.context_defaults.items()
        if key in fields
    }
    evaluate, meta = compile_expression(parsed.rule, fields, parsed.output_variable.type)
    variables: list[str] = list(meta["variables"])

    default_cap = MAX_PRESET_HOUSEHOLDS if is_preset else MAX_CUSTOM_HOUSEHOLDS
    limit = default_cap if max_households is None else max(1, min(max_households, MAX_PRESET_HOUSEHOLDS))

    if not variables:
        if evaluate({}) is None:
            return []
        raw_rows = _constant_rule_candidates(fields, context_inputs, limit)
    else:
        candidates = generate_candidates(
            variables,
            fields,
            meta["anchors"],
            meta["enum_literals"],
            rule=parsed.rule,
            context_inputs=context_inputs,
            fallback_anchors=meta["constants"],
        )
        selected = select_labeled_households(
            candidates,
            evaluate,
            variables,
            meta["anchors"],
            clauses=parsed.clauses,
            limit=limit,
        )
        raw_rows = []
        for item in selected:
            merged = dict(context_inputs)
            merged.update(item["inputs"])
            raw_rows.append(merged)

    households: list[HouseholdInputRow] = []
    seen_fps: set[str] = set()
    for idx, inputs in enumerate(raw_rows[:limit]):
        normalized_inputs = normalize_json(inputs)
        if normalized_inputs.get("state_code") != state_code:
            raise ValueError("generated household state_code differs from the approved evaluation state")
        fp = compute_household_fingerprint(normalized_inputs, parsed.input_fields)
        if fp in seen_fps:
            continue
        seen_fps.add(fp)
        households.append(
            HouseholdInputRow(
                id=f"hh-{idx:03d}-{fp[:12]}",
                inputs=normalized_inputs,
            )
        )
    return households
