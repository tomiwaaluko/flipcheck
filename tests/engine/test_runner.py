"""Unit tests for flipcheck_engine.runner."""

from __future__ import annotations

import sys
import threading
import time
import types
import uuid
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for path in (str(REPO_ROOT), str(REPO_ROOT / "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

from contracts.schemas import (  # noqa: E402
    LIVE_ENGINE_VERSION,
    EngineJobRequest,
    HouseholdInputRow,
    InputFieldSpec,
    OutputVariableSpec,
    OutputVarType,
)
from flipcheck_engine import runner  # noqa: E402
from flipcheck_engine.runner import (  # noqa: E402
    DEFAULT_RSS_LIMIT_BYTES,
    EngineMemoryError,
    EngineTimeoutError,
    HouseholdResult,
    check_rss_watchdog,
    evaluate_chunk,
    warm,
)


def _request(
    households: list[HouseholdInputRow] | None = None,
    *,
    output_entity: str = "spm_unit",
    input_fields: list[InputFieldSpec] | None = None,
) -> EngineJobRequest:
    fields = input_fields or [
        InputFieldSpec(
            name="ms_ccpp_countable_income",
            entity="spm_unit",
            type="float",
            unit="USD/month",
            definition="Countable income",
        ),
        InputFieldSpec(
            name="state_code",
            entity="household",
            type="enum",
            unit="none",
            definition="State code",
        ),
    ]
    rows = households or [HouseholdInputRow(id="h1", inputs={"state_code": "MS"})]
    return EngineJobRequest(
        run_id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        approval_hash="a" * 64,
        engine_version=LIVE_ENGINE_VERSION,
        period="2026-10",
        output_variable=OutputVariableSpec(
            name="ms_ccpp_income_eligible",
            entity=output_entity,
            type=OutputVarType.BOOL,
            definition="Eligible",
        ),
        input_fields=fields,
        is_preset=False,
        households=tuple(rows),
    )


def _install_fake_policyengine(monkeypatch, sim_cls, variables=None) -> SimpleNamespace:
    runner._reset_for_tests()
    system = SimpleNamespace(variables=variables or {})
    sim_cls.default_tax_benefit_system_instance = system
    module = types.ModuleType("policyengine_us")
    module.Simulation = sim_cls
    module.CountryTaxBenefitSystem = lambda: system
    monkeypatch.setitem(sys.modules, "policyengine_us", module)
    monkeypatch.setattr(runner, "_verify_installed_engine_version", lambda: LIVE_ENGINE_VERSION)
    return system


def test_household_result_is_frozen_dataclass():
    res = HouseholdResult(household_id="h1", value=True, error=None)
    assert res.household_id == "h1"
    assert res.value is True
    assert res.error is None
    with pytest.raises(FrozenInstanceError):
        res.value = False  # type: ignore[misc]


def test_same_fields_isolation_prevents_default_contamination(monkeypatch):
    """Mimics OpenFisca's omitted-field default-filling bug if mixed in one Simulation."""

    class ContaminationSim:
        default_tax_benefit_system_instance = None

        def __init__(self, situation, default_input_period, default_calculation_period):
            self.situation = situation

        def calculate(self, var_name, period):
            spm_units = self.situation["spm_units"]
            # If ANY household supplies ms_ccpp_countable_income, OpenFisca fills
            # omitted households with 0.0 instead of computing 5000.0.
            any_supplied = any("ms_ccpp_countable_income" in unit for unit in spm_units.values())
            out = []
            for key in sorted(spm_units.keys(), key=lambda k: int(k.removeprefix("spm_unit") or "0")):
                unit = spm_units[key]
                if "ms_ccpp_countable_income" in unit:
                    income = unit["ms_ccpp_countable_income"][period]
                elif any_supplied:
                    income = 0.0  # Contaminated bare default!
                else:
                    income = 5000.0  # Computed value when run alone
                out.append(income <= 4336.2)
            return out

    _install_fake_policyengine(
        monkeypatch,
        ContaminationSim,
        variables={
            "ms_ccpp_income_eligible": SimpleNamespace(
                definition_period="month", entity=SimpleNamespace(key="spm_unit")
            ),
            "ms_ccpp_countable_income": SimpleNamespace(
                definition_period="month", entity=SimpleNamespace(key="spm_unit")
            ),
            "state_code": SimpleNamespace(
                definition_period="year", entity=SimpleNamespace(key="household")
            ),
        },
    )

    households = [
        HouseholdInputRow(id="supplied-low", inputs={"state_code": "MS", "ms_ccpp_countable_income": 4000.0}),
        HouseholdInputRow(id="omitted-computed", inputs={"state_code": "MS"}),
        HouseholdInputRow(id="supplied-high", inputs={"state_code": "MS", "ms_ccpp_countable_income": 4500.0}),
    ]
    req = _request(households)
    warm(exit_on_rss_exceeded=False)
    results = evaluate_chunk(req, households, exit_on_rss_exceeded=False)

    assert [r.household_id for r in results] == ["supplied-low", "omitted-computed", "supplied-high"]
    assert results[0] == HouseholdResult("supplied-low", True, None)
    assert results[1] == HouseholdResult("omitted-computed", False, None)
    assert results[2] == HouseholdResult("supplied-high", False, None)


def test_vectorized_fallback_isolates_bad_household(monkeypatch):
    class FailingBatchSim:
        default_tax_benefit_system_instance = None

        def __init__(self, situation, default_input_period, default_calculation_period):
            self.situation = situation

        def calculate(self, var_name, period):
            values = [
                unit["ms_ccpp_countable_income"][period]
                for unit in self.situation["spm_units"].values()
            ]
            if any(v < 0 for v in values):
                raise ValueError("negative income invalid")
            return [v <= 4336.2 for v in values]

    _install_fake_policyengine(monkeypatch, FailingBatchSim)
    households = [
        HouseholdInputRow(id="good-1", inputs={"state_code": "MS", "ms_ccpp_countable_income": 100.0}),
        HouseholdInputRow(id="bad", inputs={"state_code": "MS", "ms_ccpp_countable_income": -5.0}),
        HouseholdInputRow(id="good-2", inputs={"state_code": "MS", "ms_ccpp_countable_income": 5000.0}),
    ]
    results = evaluate_chunk(_request(households), households, exit_on_rss_exceeded=False)
    assert results[0] == HouseholdResult("good-1", True, None)
    assert results[1].household_id == "bad"
    assert results[1].value is None
    assert "negative income invalid" in (results[1].error or "")
    assert results[2] == HouseholdResult("good-2", False, None)


def test_concurrency_lock_serializes_simulations(monkeypatch):
    active = 0
    max_active = 0
    counter_lock = threading.Lock()

    class SerialCheckSim:
        default_tax_benefit_system_instance = None

        def __init__(self, situation, default_input_period, default_calculation_period):
            pass

        def calculate(self, var_name, period):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with counter_lock:
                active -= 1
            return [True]

    _install_fake_policyengine(monkeypatch, SerialCheckSim)
    households = [HouseholdInputRow(id="h1", inputs={"state_code": "MS"})]
    req = _request(households)

    errors: list[BaseException] = []
    outputs: list[list[HouseholdResult]] = []

    def _run() -> None:
        try:
            outputs.append(evaluate_chunk(req, households, exit_on_rss_exceeded=False))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors
    assert len(outputs) == 4
    assert max_active == 1


def test_rss_watchdog_triggers_above_limit_and_respects_gc(monkeypatch):
    assert DEFAULT_RSS_LIMIT_BYTES == 1_400_000_000

    readings = iter([1_500_000_000, 1_100_000_000])
    monkeypatch.setattr(runner, "get_rss_bytes", lambda: next(readings))
    triggered: list[tuple[int, int]] = []
    rss = check_rss_watchdog(
        max_rss_bytes=1_400_000_000,
        collect_garbage=True,
        on_exceeded=lambda r, lim: triggered.append((r, lim)),
    )
    assert rss == 1_100_000_000
    assert triggered == []

    monkeypatch.setattr(runner, "get_rss_bytes", lambda: 1_500_000_000)
    with pytest.raises(EngineMemoryError, match="exceeds watchdog limit"):
        check_rss_watchdog(
            max_rss_bytes=1_400_000_000,
            collect_garbage=True,
            raise_on_exceeded=True,
            on_exceeded=lambda r, lim: triggered.append((r, lim)),
        )
    assert triggered == [(1_500_000_000, 1_400_000_000)]


def test_cooperative_chunk_timeout_stops_between_subchunks(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    class AdvancingClockSim:
        default_tax_benefit_system_instance = None

        def __init__(self, situation, default_input_period, default_calculation_period):
            pass

        def calculate(self, var_name, period):
            # Advance fake clock past the 1.0s deadline during subchunk 1 so the
            # worker stops cleanly before starting subchunk 2.
            clock[0] += 1.5
            return [True]

    _install_fake_policyengine(monkeypatch, AdvancingClockSim)
    households = [
        HouseholdInputRow(id="h1", inputs={"state_code": "MS"}),
        HouseholdInputRow(id="h2", inputs={"state_code": "MS", "ms_ccpp_countable_income": 100.0}),
    ]
    req = _request(households)

    with pytest.raises(EngineTimeoutError) as exc_info:
        evaluate_chunk(req, households, timeout_seconds=1.0, exit_on_timeout=False, exit_on_rss_exceeded=False)

    assert len(exc_info.value.partial_results) == 1
    assert not runner._ENGINE_TAINTED
    assert not runner._ENGINE_LOCK.locked()


def test_subchunk_finishing_just_after_deadline_is_not_discarded(monkeypatch):
    class SlowSim:
        default_tax_benefit_system_instance = None

        def __init__(self, situation, default_input_period, default_calculation_period):
            pass

        def calculate(self, var_name, period):
            time.sleep(0.08)
            return [True]

    _install_fake_policyengine(monkeypatch, SlowSim)
    households = [HouseholdInputRow(id="h1", inputs={"state_code": "MS"})]
    req = _request(households)

    results = evaluate_chunk(req, households, timeout_seconds=0.01, exit_on_timeout=False, exit_on_rss_exceeded=False)
    assert [result.value for result in results] == [True]
    assert not runner._ENGINE_TAINTED
    assert not runner._ENGINE_LOCK.locked()


def test_hung_single_simulation_timeout_taints_and_triggers_restart(monkeypatch):
    release_hung = threading.Event()
    restart_calls: list[str] = []

    class HungSim:
        default_tax_benefit_system_instance = None

        def __init__(self, situation, default_input_period, default_calculation_period):
            pass

        def calculate(self, var_name, period):
            release_hung.wait(timeout=5)
            return [True]

    _install_fake_policyengine(monkeypatch, HungSim)
    monkeypatch.setattr(runner, "_trigger_graceful_restart", lambda: restart_calls.append("restarted"))

    households = [HouseholdInputRow(id="h1", inputs={"state_code": "MS"})]
    req = _request(households)

    started = time.monotonic()
    try:
        with pytest.raises(EngineTimeoutError, match="exceeded"):
            evaluate_chunk(req, households, timeout_seconds=0.05, exit_on_timeout=True, exit_on_rss_exceeded=False)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert restart_calls == ["restarted"]
        assert runner._ENGINE_TAINTED is True
        with pytest.raises(EngineTimeoutError, match="tainted"):
            evaluate_chunk(req, households, timeout_seconds=0.05, exit_on_rss_exceeded=False)
    finally:
        release_hung.set()
        if runner._ENGINE_LOCK.locked():
            runner._ENGINE_LOCK.release()
        runner._reset_for_tests()


def test_entity_mismatch_rejected(monkeypatch):
    class DummySim:
        default_tax_benefit_system_instance = None

    _install_fake_policyengine(
        monkeypatch,
        DummySim,
        variables={
            "ms_ccpp_income_eligible": SimpleNamespace(
                definition_period="month", entity=SimpleNamespace(key="spm_unit")
            ),
        },
    )
    req = _request(output_entity="person")
    with pytest.raises(ValueError, match="engine entity 'spm_units'"):
        evaluate_chunk(req, req.households, exit_on_rss_exceeded=False)


def test_live_policyengine_r12_boundary():
    pytest.importorskip("policyengine_us")
    runner._reset_for_tests()
    fields = [
        InputFieldSpec(
            name="ms_ccpp_countable_income",
            entity="spm_unit",
            type="float",
            unit="USD/month",
            definition="Mississippi CCPP countable income",
        ),
        InputFieldSpec(
            name="spm_unit_size",
            entity="spm_unit",
            type="int",
            unit="count",
            definition="SPM unit size",
        ),
        InputFieldSpec(
            name="state_code",
            entity="household",
            type="enum",
            unit="none",
            definition="State code",
        ),
    ]
    rows = [
        HouseholdInputRow(
            id="r12-below",
            inputs={"state_code": "MS", "spm_unit_size": 2, "ms_ccpp_countable_income": 4336.20},
        ),
        HouseholdInputRow(
            id="r12-above",
            inputs={"state_code": "MS", "spm_unit_size": 2, "ms_ccpp_countable_income": 4337.20},
        ),
    ]
    req = _request(rows, input_fields=fields)
    warm(exit_on_rss_exceeded=False)
    results = evaluate_chunk(req, rows, exit_on_rss_exceeded=False)
    assert results == [
        HouseholdResult(household_id="r12-below", value=True, error=None),
        HouseholdResult(household_id="r12-above", value=False, error=None),
    ]


def test_get_engine_variables_maps_metadata_and_wires_adapter(monkeypatch):
    import datetime
    import enum
    import json

    from contracts.schemas import RunCreateRequest, check_declared_fields
    from flipcheck_api.ports import DefaultEngineVariablesAdapter
    from flipcheck_engine.runner import get_engine_variables

    class StateCode(enum.Enum):
        MS = "MS"
        NJ = "NJ"

    class DummySim:
        default_tax_benefit_system_instance = None

    variables = {
        "ms_ccpp_income_eligible": SimpleNamespace(
            entity=SimpleNamespace(key="spm_unit"),
            value_type=bool,
            unit=None,
            definition_period="month",
            label="Eligible for Mississippi CCPP based on income",
        ),
        "ms_ccpp_countable_income": SimpleNamespace(
            entity=SimpleNamespace(key="spm_unit"),
            value_type=float,
            unit="currency-USD",
            definition_period="month",
            label="Mississippi CCPP countable income",
        ),
        "employment_income": SimpleNamespace(
            entity=SimpleNamespace(key="person"),
            value_type=float,
            unit="currency-USD",
            definition_period="year",
            label="employment income",
        ),
        "age": SimpleNamespace(
            entity=SimpleNamespace(key="person"),
            value_type=float,
            unit=None,
            definition_period="year",
            label="age",
        ),
        "spm_unit_size": SimpleNamespace(
            entity=SimpleNamespace(key="spm_unit"),
            value_type=int,
            unit=None,
            definition_period="year",
            label="SPM unit size",
        ),
        "state_code": SimpleNamespace(
            entity=SimpleNamespace(key="household"),
            value_type=StateCode,
            possible_values=StateCode,
            unit=None,
            definition_period="year",
            label="State code",
        ),
        "birth_date": SimpleNamespace(
            entity=SimpleNamespace(key="person"),
            value_type=datetime.date,
            unit=None,
            definition_period="eternity",
            label="Birth date",
        ),
    }
    _install_fake_policyengine(monkeypatch, DummySim, variables=variables)

    resp = DefaultEngineVariablesAdapter().get_engine_variables()
    assert resp.engine_version == LIVE_ENGINE_VERSION
    assert get_engine_variables() is resp  # cached after warm

    in_by_name = {f.name: f for f in resp.input_fields}
    out_by_name = {v.name: v for v in resp.output_variables}

    assert in_by_name["ms_ccpp_countable_income"].unit == "USD/month"
    assert in_by_name["employment_income"].unit == "USD/year"
    assert in_by_name["age"].unit == "years"
    assert in_by_name["spm_unit_size"].unit == "count"
    assert in_by_name["state_code"].type == "enum"
    assert in_by_name["state_code"].unit == "none"
    assert "birth_date" in in_by_name
    assert "birth_date" not in out_by_name  # date is not an OutputVarType

    r12_raw = json.loads((REPO_ROOT / "experiments" / "flipcheck-heldout" / "corpus" / "public" / "R12.json").read_text())
    subset_fields = [f for f in r12_raw["input_fields"] if f["name"] in in_by_name]
    req = RunCreateRequest.model_validate(
        {
            "case_id": "R12",
            "rule_text": r12_raw["sources"][0]["text"],
            "sources": r12_raw["sources"],
            "output_variable": r12_raw["output_variable"],
            "input_fields": subset_fields,
            "jurisdiction": "MS",
            "period": "2026-10",
        }
    )
    check_declared_fields(req, resp)
    runner._reset_for_tests()
