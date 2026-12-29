"""Unit tests for flipcheck_engine.batching."""

from __future__ import annotations

import sys
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for path in (str(REPO_ROOT), str(REPO_ROOT / "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

from contracts.schemas import HouseholdInputRow, InputFieldSpec  # noqa: E402
from flipcheck_engine.batching import (  # noqa: E402
    build_multi_situation,
    build_situation,
    group_by_same_fields,
    jsonable,
    period_for_definition,
    scalar_output,
)


class _Color(Enum):
    NONE = 0
    SINGLE = 1


class _FakeEnumArray:
    possible_values = ["NONE", "SINGLE"]

    def __init__(self, labels: list[str]) -> None:
        self._labels = labels

    def decode_to_str(self) -> list[str]:
        return list(self._labels)


def _fields() -> list[InputFieldSpec]:
    return [
        InputFieldSpec(
            name="ms_ccpp_countable_income",
            entity="spm_unit",
            type="float",
            unit="USD/month",
            definition="Countable income",
        ),
        InputFieldSpec(
            name="employment_income",
            entity="person",
            type="float",
            unit="USD/year",
            definition="Employment income",
        ),
        InputFieldSpec(
            name="state_code",
            entity="household",
            type="enum",
            unit="none",
            definition="State code",
        ),
    ]


def test_group_by_same_fields_separates_distinct_field_sets_and_chunks():
    rows = [
        HouseholdInputRow(id="h1", inputs={"state_code": "MS", "ms_ccpp_countable_income": 100.0}),
        HouseholdInputRow(id="h2", inputs={"state_code": "MS"}),
        HouseholdInputRow(id="h3", inputs={"ms_ccpp_countable_income": 200.0, "state_code": "MS"}),
        HouseholdInputRow(id="h4", inputs={"state_code": "NJ"}),
        HouseholdInputRow(id="h5", inputs={"state_code": "MS", "ms_ccpp_countable_income": 300.0}),
    ]
    chunks = group_by_same_fields(rows, chunk_size=2)
    assert [[r.id for r in chunk] for chunk in chunks] == [
        ["h1", "h3"],
        ["h5"],
        ["h2", "h4"],
    ]


def test_period_for_definition_matches_unit():
    assert period_for_definition("2026-10", "year") == "2026"
    assert period_for_definition("2026-10", "month") == "2026-10"
    assert period_for_definition("2026-10", "day") == "2026-10"
    assert period_for_definition("2026-10-15", "day") == "2026-10-15"
    assert period_for_definition("2026-10", "eternity") == "ETERNITY"
    assert period_for_definition("2026-10", None) == "2026-10"


def test_jsonable_and_scalar_output_decode_enums_and_reject_non_finite():
    assert jsonable(_FakeEnumArray(["SINGLE", "NONE"])) == ["SINGLE", "NONE"]
    assert scalar_output(_FakeEnumArray(["SINGLE"])) == "SINGLE"
    assert scalar_output(_Color.SINGLE) == "SINGLE"
    assert scalar_output([True]) is True
    assert scalar_output([12.0]) == 12
    assert type(scalar_output([12.0])) is int
    assert scalar_output([-0.0]) == 0

    with pytest.raises(ValueError, match="null or non-finite"):
        scalar_output([float("nan")])
    with pytest.raises(ValueError, match="null or non-finite"):
        scalar_output([float("inf")])
    with pytest.raises(ValueError, match="length 2"):
        scalar_output([1, 2])


def test_build_situation_and_multi_situation_map_entities_and_periods():
    fields = _fields()
    var_defs = {
        "ms_ccpp_countable_income": SimpleNamespace(definition_period="month"),
        "employment_income": SimpleNamespace(definition_period="year"),
        "state_code": SimpleNamespace(definition_period="year"),
    }
    single = build_situation(
        "2026-10",
        fields,
        {"ms_ccpp_countable_income": 4336.2, "employment_income": 12000, "state_code": "MS"},
        var_defs,
    )
    assert single["people"]["p1"]["employment_income"] == {"2026": 12000}
    assert single["spm_units"]["spm_unit"]["ms_ccpp_countable_income"] == {"2026-10": 4336.2}
    assert single["households"]["household"]["state_code"] == {"2026": "MS"}

    multi = build_multi_situation(
        "2026-10",
        fields,
        [
            HouseholdInputRow(id="a", inputs={"state_code": "MS", "employment_income": 1000}),
            HouseholdInputRow(id="b", inputs={"state_code": "NJ", "employment_income": 2000}),
        ],
        var_defs,
    )
    assert set(multi["people"]) == {"p0", "p1"}
    assert multi["households"]["household0"]["state_code"] == {"2026": "MS"}
    assert multi["households"]["household1"]["state_code"] == {"2026": "NJ"}
    assert multi["people"]["p1"]["employment_income"] == {"2026": 2000}


def test_build_situation_rejects_unknown_field():
    with pytest.raises(ValueError, match="unknown input field"):
        build_situation("2026-10", _fields(), {"not_declared": 1})
