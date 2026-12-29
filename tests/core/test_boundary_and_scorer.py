"""Unit tests for flipcheck_core.boundary, flipcheck_core.scorer, and approval_hash sensitivity."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from conftest import REPO_ROOT, case_to_approval_target, case_to_run_request
from contracts.schemas import (
    ApprovalTarget,
    ClauseSpec,
    DataOrigin,
    EngineJobRequest,
    ReviewLabel,
    compute_approval_hash,
    compute_household_fingerprint,
)
from flipcheck_core.boundary import (
    QUOTE_PAIR_SEPARATOR,
    _numeric_levels,
    choose_quote_for_pair,
    declared_enum_values,
    generate_households,
    outcomes_scorably_different,
    surface_open_questions,
)
from flipcheck_core.scorer import build_findings, values_match

R12_RULE = [
    "if",
    [
        "le",
        ["var", "ms_ccpp_countable_income"],
        [
            "div",
            [
                "coalesce",
                ["if", ["eq", ["var", "spm_unit_size"], 2], 52034.45, None],
                ["if", ["eq", ["var", "spm_unit_size"], 3], 64277.85, None],
                ["if", ["eq", ["var", "spm_unit_size"], 4], 76521.25, None],
                ["if", ["eq", ["var", "spm_unit_size"], 5], 88764.65, None],
                ["if", ["eq", ["var", "spm_unit_size"], 6], 101008.05, None],
                ["if", ["eq", ["var", "spm_unit_size"], 7], 103303.69, None],
                ["if", ["eq", ["var", "spm_unit_size"], 8], 105599.33, None],
                ["if", ["eq", ["var", "spm_unit_size"], 9], 107894.96, None],
                ["if", ["eq", ["var", "spm_unit_size"], 10], 110190.60, None],
            ],
            12,
        ],
    ],
    True,
    False,
]

R12_CLAUSES = [
    {
        "id": "C1",
        "type": "threshold",
        "quote": "Reside with a family whose income does not exceed 85% of the State Median Income (SMI) for a family of the same size",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    }
]


def test_r12_preset_generates_252_households_and_custom_caps_at_100():
    target = case_to_approval_target(
        "R12",
        clauses=R12_CLAUSES,
        rule=R12_RULE,
        context_defaults={"state_code": "MS", "household_shape": "single_unit"},
    )
    preset_households = generate_households(target, is_preset=True)
    assert len(preset_households) == 252
    assert all(hh.inputs["state_code"] == "MS" for hh in preset_households)
    assert all("household_shape" not in hh.inputs for hh in preset_households)

    # Computed thresholds (table / 12) include 52034.45 / 12 (~4336.204166...) and +/- 1
    incomes = {hh.inputs["ms_ccpp_countable_income"] for hh in preset_households}
    expected_limit = 52034.45 / 12
    assert any(abs(val - expected_limit) < 1e-6 for val in incomes)
    assert any(abs(val - (expected_limit + 1.0)) < 1e-6 for val in incomes)
    assert all(len(compute_household_fingerprint(hh.inputs, target.input_fields)) == 64 for hh in preset_households)

    # Default 1-arg call respects EngineJobRequest custom limit (<= 100)
    custom_households = generate_households(target)
    assert 18 <= len(custom_households) <= 100
    EngineJobRequest(
        run_id="11111111-1111-4111-8111-111111111111",
        approval_hash=compute_approval_hash(target),
        engine_version="2.239.23",
        period=target.period,
        output_variable=target.output_variable,
        input_fields=target.input_fields,
        is_preset=False,
        households=tuple(custom_households),
    )


def test_r05_separate_filing_status_and_20_households():
    target = case_to_approval_target(
        "R05",
        clauses=[
            {
                "id": "C1",
                "type": "calculation",
                "quote": "enter $50 ($25 if married, filing separately).",
                "fields": ["nj_property_tax_credit_eligible", "nj_taking_property_tax_deduction", "filing_status"],
            }
        ],
        rule=[
            "if",
            ["or", ["not", ["var", "nj_property_tax_credit_eligible"]], ["var", "nj_taking_property_tax_deduction"]],
            0.0,
            ["if", ["eq", ["var", "filing_status"], "SEPARATE"], 25.0, 50.0],
        ],
        context_defaults={"state_code": "NJ"},
    )
    households = generate_households(target)
    assert len(households) == 20
    assert all(hh.inputs["state_code"] == "NJ" for hh in households)
    statuses = {hh.inputs["filing_status"] for hh in households}
    assert {"SEPARATE", "SINGLE", "JOINT", "HEAD_OF_HOUSEHOLD", "SURVIVING_SPOUSE"} <= statuses

    engine_vals = {
        hh.id: (
            0.0
            if (not hh.inputs["nj_property_tax_credit_eligible"] or hh.inputs["nj_taking_property_tax_deduction"])
            else (25.0 if hh.inputs["filing_status"] == "SEPARATE" else 50.0)
        )
        for hh in households
    }
    findings = build_findings(target, households, engine_vals)
    assert findings
    assert all(f.review_label is ReviewLabel.MATCH for f in findings)
    assert any(
        {f.expected_left, f.expected_right} == {25.0, 50.0} and f.changed_field == "filing_status"
        for f in findings
    )


def test_r16_parses_colon_enum_values_and_handles_null_joint_branch():
    req = case_to_run_request("R16")
    filing_spec = next(f for f in req.input_fields if f.name == "filing_status")
    assert declared_enum_values(filing_spec) == ["SINGLE", "JOINT", "SEPARATE", "HEAD_OF_HOUSEHOLD", "SURVIVING_SPOUSE"]

    target = case_to_approval_target(
        "R16",
        clauses=[
            {
                "id": "C1",
                "type": "threshold",
                "quote": "You can claim a $1,000 exemption if you were 65 or older on the last day of the tax year",
                "fields": ["age", "filing_status"],
            }
        ],
        rule=["if", ["eq", ["var", "filing_status"], "JOINT"], None, ["if", ["ge", ["var", "age"], 65], 1000.0, 0.0]],
        context_defaults={"state_code": "NJ"},
    )
    households = generate_households(target)
    assert len(households) > 0
    assert all(hh.inputs["filing_status"] != "JOINT" for hh in households)
    assert {"SINGLE", "SEPARATE"} <= {hh.inputs["filing_status"] for hh in households}
    assert {64, 65} <= {hh.inputs["age"] for hh in households}


def test_synthetic_constant_rule_produces_households_and_findings():
    target = case_to_approval_target(
        "synthetic_constant_case",
        clauses=[
            {
                "id": "C1",
                "type": "effective_date",
                "quote": "Synthetic Supplemental Stipend payments, created for unit test Example 101, took effect January 1, 2020.",
                "fields": [],
            }
        ],
        rule=False,
        context_defaults={"state_code": "EX"},
    )
    households = generate_households(target)
    assert len(households) >= 2
    assert all(hh.inputs["state_code"] == "EX" for hh in households)

    # Matching constant engine
    match_findings = build_findings(target, households, {hh.id: False for hh in households})
    assert len(match_findings) >= 1
    assert all(f.review_label is ReviewLabel.MATCH for f in match_findings)

    # Mismatch on one household -> NEEDS_REVIEW
    engine_vals = {hh.id: False for hh in households}
    engine_vals[households[0].id] = True
    review_findings = build_findings(target, households, engine_vals)
    assert any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in review_findings)


def test_surface_open_questions_and_one_sided_null_branch_handling():
    draft_rule = ["if", ["le", ["var", "ms_ccpp_countable_income"], 4000], True, None]
    questions = surface_open_questions(draft_rule, clauses=R12_CLAUSES)
    assert len(questions) == 1
    assert questions[0].resolved_value is None
    assert "C1" in questions[0].affected_clause_ids

    # Even if an approved rule still has a one-sided null branch, generate_households keeps known entries.
    target = case_to_approval_target("R12", clauses=R12_CLAUSES, rule=draft_rule, context_defaults={"state_code": "MS"})
    households = generate_households(target)
    assert len(households) >= 2
    assert all(hh.inputs["ms_ccpp_countable_income"] <= 4000 for hh in households)


def test_scorer_skips_rejected_households_and_isolates_single_mismatches():
    target = case_to_approval_target(
        "R12",
        clauses=R12_CLAUSES,
        rule=["if", ["le", ["var", "ms_ccpp_countable_income"], 4000.0], True, False],
        context_defaults={"state_code": "MS"},
    )
    households = generate_households(target)
    # Simulate engine rejecting ALL households with income > 4000 (absent from engine_values)
    # AND disagreeing on one remaining household.
    non_rejected = [hh for hh in households if hh.inputs["ms_ccpp_countable_income"] <= 4000.0]
    rejected = [hh for hh in households if hh.inputs["ms_ccpp_countable_income"] > 4000.0]
    assert non_rejected and rejected

    engine_vals = {hh.id: True for hh in non_rejected}
    engine_vals[non_rejected[0].id] = False
    findings = build_findings(target, households, engine_vals)

    rejected_inputs = {tuple(sorted(hh.inputs.items())) for hh in rejected}
    for f in findings:
        assert tuple(sorted(f.left_inputs.items())) not in rejected_inputs
        assert tuple(sorted(f.right_inputs.items())) not in rejected_inputs
    assert any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in findings)
    assert all(f.data_origin is DataOrigin.LIVE_ENGINE for f in findings)


def test_values_match_protocol_rules():
    assert values_match(100.0, 101.0, "float") is True
    assert values_match(100.0, 101.5, "float") is False
    assert values_match(True, 1, "bool") is False
    assert values_match("SEPARATE", {"_enum_name": "SEPARATE"}, "enum") is True
    # M11: bool must not be conflated with int/float or string/enum
    assert values_match(1, True, "int") is False
    assert values_match(True, 1, "int") is False
    assert values_match(0.0, False, "float") is False
    assert values_match(1.0, True, "float") is False
    assert values_match("1", 1, "enum") is False
    assert values_match("True", True, "string") is False


def test_outcomes_scorably_different_separates_bool_from_numeric():
    """M11."""
    assert outcomes_scorably_different(True, 1) is True
    assert outcomes_scorably_different(False, 0) is True
    assert outcomes_scorably_different(True, 1.0) is True
    assert outcomes_scorably_different(True, False) is True
    assert outcomes_scorably_different(True, True) is False
    assert outcomes_scorably_different(10.0, 10.5) is False
    assert outcomes_scorably_different(10.0, 11.5) is True


def test_numeric_levels_preserves_top_anchors_and_half_integer_ints():
    """M10."""
    sparse_20 = [100.0 * i for i in range(1, 21)]
    levels_20 = _numeric_levels(sparse_20, "float")
    assert len(levels_20) <= 36
    assert 2000 in levels_20 or 2001 in levels_20
    assert 100 in levels_20 or 99 in levels_20

    sparse_14 = [100.0 * i for i in range(1, 15)]
    levels_14 = _numeric_levels(sparse_14, "float")
    assert len(levels_14) <= 36
    assert 1400 in levels_14 or 1401 in levels_14

    half_int_levels = _numeric_levels([65.5], "int")
    assert {64, 65, 66, 67} <= set(half_int_levels)

    neg_half_int_levels = _numeric_levels([-2.5], "int")
    assert {-4, -3, -2, -1} <= set(neg_half_int_levels)


def test_h10_partial_or_undisclosed_historical_never_emits_false_needs_review():
    """H10: matching 2.239.23 must NEVER be labeled NEEDS_REVIEW due to partial/missing 2.239.12."""
    target = case_to_approval_target(
        "R12",
        clauses=R12_CLAUSES,
        rule=R12_RULE,
        context_defaults={"state_code": "MS"},
    )
    households = generate_households(target, is_preset=True)
    eval_fn, _ = __import__("flipcheck_core.expr", fromlist=["compile_expression"]).compile_expression(
        target.rule, target.input_fields, target.output_variable.type
    )
    live_vals = {hh.id: eval_fn(dict(hh.inputs)) for hh in households}

    # Case 1: Only ONE side of a transition pair exists in historical_values and mismatches 2.239.12,
    # while 2.239.23 matches 100%.
    baseline_pairs = build_findings(target, households, live_vals)
    assert baseline_pairs
    first_left_id = next(
        hh.id for hh in households if hh.inputs == baseline_pairs[0].left_inputs
    )
    partial_hist = {first_left_id: (not live_vals[first_left_id])}

    findings_partial = build_findings(
        target,
        households,
        live_vals,
        historical_values=partial_hist,
        preset_disclosure="Known, already-fixed defect",
    )
    assert findings_partial
    assert not any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in findings_partial)
    assert any(
        f.review_label is ReviewLabel.KNOWN_HISTORICAL_FIX and "2.239.12" in f.engine_outputs
        for f in findings_partial
    )

    # Case 2: historical_values contains NaN (becomes None) on one side -> still no false NEEDS_REVIEW.
    nan_hist = {first_left_id: float("nan")}
    findings_nan = build_findings(
        target,
        households,
        live_vals,
        historical_values=nan_hist,
        preset_disclosure="Known, already-fixed defect",
    )
    assert not any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in findings_nan)

    # Case 3: Even if preset_disclosure is omitted while live 2.239.23 matches 100%, never emit NEEDS_REVIEW.
    findings_no_disclosure = build_findings(
        target,
        households,
        live_vals,
        historical_values=partial_hist,
        preset_disclosure=None,
    )
    assert not any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in findings_no_disclosure)

    # Case 4: Real mismatch on 2.239.23 MUST still emit NEEDS_REVIEW even when historical_values also mismatches.
    bad_live = dict(live_vals)
    bad_live[first_left_id] = not bad_live[first_left_id]
    findings_real_bug = build_findings(
        target,
        households,
        bad_live,
        historical_values=partial_hist,
        preset_disclosure="Known, already-fixed defect",
    )
    assert any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in findings_real_bug)

    # Case 5: Right-side-only partial historical mismatch, and matching historical cache.
    first_right_id = next(hh.id for hh in households if hh.inputs == baseline_pairs[0].right_inputs)
    right_only_hist = {first_right_id: (not live_vals[first_right_id])}
    findings_right = build_findings(
        target,
        households,
        live_vals,
        historical_values=right_only_hist,
        preset_disclosure="Known, already-fixed defect",
    )
    assert not any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in findings_right)
    assert any(
        f.review_label is ReviewLabel.KNOWN_HISTORICAL_FIX and "2.239.12" in f.engine_outputs
        for f in findings_right
    )

    matching_hist = {first_left_id: live_vals[first_left_id], first_right_id: live_vals[first_right_id]}
    findings_hist_match = build_findings(
        target,
        households,
        live_vals,
        historical_values=matching_hist,
        preset_disclosure="Known, already-fixed defect",
    )
    assert all(f.review_label is ReviewLabel.MATCH for f in findings_hist_match)

    # Case 6: Constant rule with historical mismatch and matching 2.239.23 -> KNOWN_HISTORICAL_FIX, never NEEDS_REVIEW.
    const_target = case_to_approval_target(
        "synthetic_constant_case",
        clauses=[
            {
                "id": "C1",
                "type": "effective_date",
                "quote": "Synthetic Supplemental Stipend payments, created for unit test Example 101, took effect January 1, 2020.",
                "fields": [],
            }
        ],
        rule=False,
        context_defaults={"state_code": "EX"},
    )
    const_hhs = generate_households(const_target)
    const_live = {hh.id: False for hh in const_hhs}
    const_hist = {const_hhs[0].id: True}
    const_findings = build_findings(
        const_target,
        const_hhs,
        const_live,
        historical_values=const_hist,
        preset_disclosure="Known, already-fixed defect",
    )
    assert const_findings
    assert not any(f.review_label is ReviewLabel.NEEDS_REVIEW for f in const_findings)
    assert any(f.review_label is ReviewLabel.KNOWN_HISTORICAL_FIX for f in const_findings)


def test_approval_hash_sensitivity_to_target_and_period_edits():
    base = case_to_approval_target("R12", clauses=R12_CLAUSES, rule=R12_RULE, context_defaults={"state_code": "MS"})
    h_base = compute_approval_hash(base)

    diff_period = case_to_approval_target(
        "R12", clauses=R12_CLAUSES, rule=R12_RULE, context_defaults={"state_code": "MS"}, period="2025-10"
    )
    diff_state = case_to_approval_target(
        "R12", clauses=R12_CLAUSES, rule=R12_RULE, context_defaults={"state_code": "NJ"}
    )
    edited_threshold = ["if", ["le", ["var", "ms_ccpp_countable_income"], 4336.2], True, False]
    diff_rule = case_to_approval_target(
        "R12", clauses=R12_CLAUSES, rule=edited_threshold, context_defaults={"state_code": "MS"}
    )

    assert compute_approval_hash(diff_period) != h_base
    assert compute_approval_hash(diff_state) != h_base
    assert compute_approval_hash(diff_rule) != h_base


def test_findings_cite_governing_clause_for_each_pair_across_r12_r05_and_ca():
    """Defect 1 regression: every finding must cite the clause(s) governing that pair's households and cutoff."""

    r12_full_clauses = [
        {
            "id": "C1",
            "type": "exception",
            "quote": "Rule 5.1 Eligibility Requirements To be eligible to participate in CCPP, a child typically must meet the following requirements to receive CCDF subsidy unless the child is a member of a household that falls within one of the priority populations as described in Chapter 3: 1.",
            "fields": [],
        },
        {
            "id": "C2",
            "type": "threshold",
            "quote": "Reside with a family whose income does not exceed 85% of the State Median Income (SMI) for a family of the same size",
            "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
        },
        {
            "id": "C3",
            "type": "threshold",
            "quote": "Family Size           SMI            (85% of SMI)",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C4",
            "type": "threshold",
            "quote": "2           $61,217.00         $52,034.45",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C5",
            "type": "threshold",
            "quote": "3           $75,621.00         $64,277.85",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C6",
            "type": "threshold",
            "quote": "4           $90,025.00         $76,521.25",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C7",
            "type": "threshold",
            "quote": "5          $104,429.00         $88,764.65",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C8",
            "type": "threshold",
            "quote": "6          $118,833.00        $101,008.05",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C9",
            "type": "threshold",
            "quote": "7          $121,533.75        $103,303.69",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C10",
            "type": "threshold",
            "quote": "8          $124,234.50        $105,599.33",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C11",
            "type": "threshold",
            "quote": "9          $126,935.25        $107,894.96",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
        {
            "id": "C12",
            "type": "threshold",
            "quote": "10          $129,636.00        $110,190.60",
            "fields": ["spm_unit_size", "ms_ccpp_countable_income"],
        },
    ]
    r12_target = case_to_approval_target(
        "R12",
        clauses=r12_full_clauses,
        rule=R12_RULE,
        context_defaults={"state_code": "MS"},
    )
    r12_households = generate_households(r12_target, is_preset=True)
    eval_r12, _ = __import__("flipcheck_core.expr", fromlist=["compile_expression"]).compile_expression(
        r12_target.rule, r12_target.input_fields, r12_target.output_variable.type
    )
    r12_live = {hh.id: eval_r12(dict(hh.inputs)) for hh in r12_households}
    r12_findings = build_findings(r12_target, r12_households, r12_live)

    quote_by_size = {idx + 2: c["quote"] for idx, c in enumerate(r12_full_clauses[3:])}
    income_pairs = [f for f in r12_findings if f.changed_field == "ms_ccpp_countable_income"]
    assert income_pairs
    for f in income_pairs:
        size = f.left_inputs["spm_unit_size"]
        assert f.right_inputs["spm_unit_size"] == size
        assert f.clause_quote == quote_by_size[size], (
            f"{f.pair_id} (size {size}) cited {f.clause_quote!r} instead of {quote_by_size[size]!r}"
        )

    size_pairs = [f for f in r12_findings if f.changed_field == "spm_unit_size"]
    assert size_pairs
    for f in size_pairs:
        left_q = quote_by_size[f.left_inputs["spm_unit_size"]]
        right_q = quote_by_size[f.right_inputs["spm_unit_size"]]
        assert left_q in f.clause_quote and right_q in f.clause_quote
        assert f.clause_quote == f"{left_q}{QUOTE_PAIR_SEPARATOR}{right_q}"

    def load_preset(case_id: str) -> tuple[dict, ApprovalTarget]:
        doc = json.loads((REPO_ROOT / "data" / "presets" / f"{case_id}.json").read_text(encoding="utf-8"))
        req = doc["request"]
        comp = doc["recorded_compilation"]
        target = ApprovalTarget(
            compilation_id=UUID("22222222-2222-4222-8222-222222222222"),
            clauses=[ClauseSpec.model_validate(c) for c in comp["clauses"]],
            rule=doc["provenance"]["approved_rule"]["rule"],
            open_questions=comp["open_questions"],
            context_defaults=doc["suggested_context_defaults"],
            output_variable=req["output_variable"],
            input_fields=req["input_fields"],
            rule_text=req["rule_text"],
            sources=req["sources"],
            period=req["period"],
            jurisdiction=req["jurisdiction"],
        )
        return doc, target

    def seeded_historical_map(doc: dict, households: list, target: ApprovalTarget) -> dict:
        by_fp = {row["household_fingerprint"]: row["output"] for row in doc["seeded_historical_results"]}
        return {
            hh.id: by_fp[fp]
            for hh in households
            if (fp := compute_household_fingerprint(dict(hh.inputs), target.input_fields)) in by_fp
        }

    # Verify all 103 findings on the full R12 preset (including historical-fix pairs)
    r12_doc, r12_preset_target = load_preset("R12")
    r12_preset_hhs = generate_households(r12_preset_target, is_preset=True)
    r12_hist = seeded_historical_map(r12_doc, r12_preset_hhs, r12_preset_target)
    r12_preset_live = {hh.id: eval_r12(dict(hh.inputs)) for hh in r12_preset_hhs}
    r12_all_findings = build_findings(
        r12_preset_target,
        r12_preset_hhs,
        r12_preset_live,
        historical_values=r12_hist,
        preset_disclosure=r12_doc["disclosure"],
    )
    assert len(r12_all_findings) == 103
    for f in r12_all_findings:
        if f.changed_field == "ms_ccpp_countable_income":
            assert f.clause_quote == quote_by_size[f.left_inputs["spm_unit_size"]]
        else:
            assert f.changed_field == "spm_unit_size"
            lq = quote_by_size[f.left_inputs["spm_unit_size"]]
            rq = quote_by_size[f.right_inputs["spm_unit_size"]]
            assert f.clause_quote == f"{lq}{QUOTE_PAIR_SEPARATOR}{rq}"

    # CA_MEDICAID_1619B: assert the exact governing quote for every one of the 9 findings
    _ca_doc, ca_target = load_preset("CA_MEDICAID_1619B")
    ca_clauses = {c.id: c.quote for c in ca_target.clauses}
    ca_households = generate_households(ca_target, is_preset=True)
    ca_live = {
        hh.id: (hh.inputs["ssi"] > 0 or bool(hh.inputs["receives_ssi"]))
        for hh in ca_households
    }
    ca_findings = build_findings(ca_target, ca_households, ca_live)
    assert len(ca_findings) == 9
    expected_ca_quotes = {
        "pair-0000": ca_clauses["C2"],
        "pair-0001": ca_clauses["C2"],
        "pair-0002": f"{ca_clauses['C2']}{QUOTE_PAIR_SEPARATOR}{ca_clauses['C1']}",
        "pair-0003": f"{ca_clauses['C2']}{QUOTE_PAIR_SEPARATOR}{ca_clauses['C1']}",
        "pair-0004": f"{ca_clauses['C2']}{QUOTE_PAIR_SEPARATOR}{ca_clauses['C1']}",
        "pair-0005": ca_clauses["C2"],
        "pair-0006": ca_clauses["C1"],
        "pair-0007": ca_clauses["C1"],
        "pair-0008": ca_clauses["C1"],
    }
    assert {f.pair_id: f.clause_quote for f in ca_findings} == expected_ca_quotes

    # R05: assert the exact governing quote for every one of the 12 findings using the full preset clauses
    r05_doc, r05_target = load_preset("R05")
    r05_clauses_by_id = {c.id: c.quote for c in r05_target.clauses}
    r05_households = generate_households(r05_target, is_preset=True)
    eval_r05, _ = __import__("flipcheck_core.expr", fromlist=["compile_expression"]).compile_expression(
        r05_target.rule, r05_target.input_fields, r05_target.output_variable.type
    )
    r05_live = {hh.id: eval_r05(dict(hh.inputs)) for hh in r05_households}
    r05_hist = seeded_historical_map(r05_doc, r05_households, r05_target)
    r05_findings = build_findings(
        r05_target,
        r05_households,
        r05_live,
        historical_values=r05_hist,
        preset_disclosure=r05_doc["disclosure"],
    )
    assert len(r05_findings) == 12
    expected_r05_quotes = {
        "pair-0000": r05_clauses_by_id["C4"],
        "pair-0001": r05_clauses_by_id["C4"],
        "pair-0002": r05_clauses_by_id["C4"],
        "pair-0003": f"{r05_clauses_by_id['C4']}{QUOTE_PAIR_SEPARATOR}{r05_clauses_by_id['C5']}",
        "pair-0004": r05_clauses_by_id["C4"],
        "pair-0005": r05_clauses_by_id["C4"],
        "pair-0006": r05_clauses_by_id["C4"],
        "pair-0007": r05_clauses_by_id["C4"],
        "pair-0008": f"{r05_clauses_by_id['C2']}{QUOTE_PAIR_SEPARATOR}{r05_clauses_by_id['C5']}",
        "pair-0009": f"{r05_clauses_by_id['C2']}{QUOTE_PAIR_SEPARATOR}{r05_clauses_by_id['C5']}",
        "pair-0010": f"{r05_clauses_by_id['C2']}{QUOTE_PAIR_SEPARATOR}{r05_clauses_by_id['C5']}",
        "pair-0011": f"{r05_clauses_by_id['C2']}{QUOTE_PAIR_SEPARATOR}{r05_clauses_by_id['C5']}",
    }
    assert {f.pair_id: f.clause_quote for f in r05_findings} == expected_r05_quotes

    # Also verify live-only R05 (without historical cache): deduction pairs still match by filing_status
    r05_live_only = build_findings(r05_target, r05_households, r05_live)
    assert len(r05_live_only) == 12
    for f in r05_live_only:
        if f.changed_field == "nj_taking_property_tax_deduction":
            left_cid = "C4" if f.left_inputs["filing_status"] == "SEPARATE" else "C2"
            assert f.clause_quote == f"{r05_clauses_by_id[left_cid]}{QUOTE_PAIR_SEPARATOR}{r05_clauses_by_id['C5']}"
        else:
            assert f.clause_quote == r05_clauses_by_id["C4"]


def test_choose_quote_for_pair_handles_pipe_and_separator_safely():
    """Single verbatim quotes containing ' | ' or the pair separator remain verbatim and distinct."""

    pipe_quote = "Income | Assets limit is $1,000 for eligibility"
    sep_quote = f"Category A{QUOTE_PAIR_SEPARATOR}Category B applies when active"
    other_quote = "Exclusion applies when claiming the deduction"

    rule = ["or", ["var", "flag_a"], ["var", "flag_b"]]
    clauses_pipe = [
        {"id": "C1", "type": "condition", "quote": pipe_quote, "fields": ["flag_a"]},
        {"id": "C2", "type": "condition", "quote": other_quote, "fields": ["flag_b"]},
    ]
    # Single-clause pair with ' | ' returns verbatim without adding a separator
    assert (
        choose_quote_for_pair(
            {"flag_a": True, "flag_b": False},
            {"flag_a": False, "flag_b": False},
            clauses_pipe,
            rule=rule,
            changed_field="flag_a",
        )
        == pipe_quote
    )
    # Straddling pair where left quote contains ' | ' joins cleanly with QUOTE_PAIR_SEPARATOR
    assert (
        choose_quote_for_pair(
            {"flag_a": True, "flag_b": False},
            {"flag_a": True, "flag_b": True},
            clauses_pipe,
            rule=rule,
            changed_field="flag_b",
        )
        == f"{pipe_quote}{QUOTE_PAIR_SEPARATOR}{other_quote}"
    )

    # Single-clause pair where quote contains QUOTE_PAIR_SEPARATOR returns verbatim
    clauses_sep = [
        {"id": "C1", "type": "condition", "quote": sep_quote, "fields": ["flag_a"]},
        {"id": "C2", "type": "condition", "quote": other_quote, "fields": ["flag_b"]},
    ]
    assert (
        choose_quote_for_pair(
            {"flag_a": True, "flag_b": False},
            {"flag_a": False, "flag_b": False},
            clauses_sep,
            rule=rule,
            changed_field="flag_a",
        )
        == sep_quote
    )
    # Straddling pair where one quote contains QUOTE_PAIR_SEPARATOR falls back to an unused delimiter
    joined_fallback = choose_quote_for_pair(
        {"flag_a": True, "flag_b": False},
        {"flag_a": True, "flag_b": True},
        clauses_sep,
        rule=rule,
        changed_field="flag_b",
    )
    assert joined_fallback == f"{sep_quote} /// {other_quote}"
    assert sep_quote in joined_fallback and other_quote in joined_fallback

    # An unfired clause mentioning changed_field must not beat a clause that actually fired
    assert (
        choose_quote_for_pair(
            {"flag_a": False, "flag_b": True},
            {"flag_a": True, "flag_b": True},
            clauses_pipe,
            rule=rule,
            changed_field="flag_a",
        )
        == f"{other_quote}{QUOTE_PAIR_SEPARATOR}{pipe_quote}"
    )
