"""Release regressions for state-pinned household generation."""

import pytest

from conftest import case_to_approval_target
from contracts.schemas import compute_household_fingerprint
from flipcheck_core.boundary import generate_households
from flipcheck_core.expr import compile_expression


def _target(rule, *, state="NJ"):
    return case_to_approval_target(
        "R12",
        clauses=[{
            "id": "C1",
            "type": "threshold",
            "quote": "income does not exceed 85% of the State Median Income",
            "fields": ["ms_ccpp_countable_income"],
        }],
        rule=rule,
        context_defaults={"state_code": state},
    )


def test_state_branch_is_evaluated_only_in_approved_state():
    target = _target([
        "if",
        ["eq", ["var", "state_code"], "NJ"],
        ["le", ["var", "ms_ccpp_countable_income"], 100],
        ["eq", ["var", "state_code"], "MS"],
    ])
    evaluate, _ = compile_expression(target.rule, target.input_fields, target.output_variable.type)
    rows = generate_households(target)
    assert target.jurisdiction == "MS"
    assert rows
    assert {row.inputs["state_code"] for row in rows} == {"NJ"}
    assert {evaluate(row.inputs) for row in rows} == {True, False}
    for row in rows:
        assert row.id.endswith(compute_household_fingerprint(row.inputs, target.input_fields)[:12])


def test_generation_refuses_undeclared_state_instead_of_dropping_it():
    target = _target(["le", ["var", "ms_ccpp_countable_income"], 100])
    target = target.model_copy(update={"input_fields": [field for field in target.input_fields if field.name != "state_code"]})
    with pytest.raises(ValueError, match="state_code"):
        generate_households(target)


def test_generation_refuses_unsupported_state_value():
    with pytest.raises(ValueError, match="state_code"):
        generate_households(_target(True, state="ZZ"))
