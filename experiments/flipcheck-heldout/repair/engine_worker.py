"""Standalone PolicyEngine worker executed in a pinned installation.

Input: one JSON object on stdin with case, period, output_variable and a list of
{id, inputs} households.  Output: one JSON object on stdout.  The worker is
intentionally independent of the pipeline package so the engine subprocess can
run with only the pinned engine target on PYTHONPATH.
"""

from __future__ import annotations

import contextlib
import gc
import io
import json
import math
import os
import sys
import traceback

ENTITY_PLURALS = {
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
GROUPS = ["households", "spm_units", "families", "tax_units", "marital_units"]
SINGULAR_IDS = {
    "households": "household",
    "spm_units": "spm_unit",
    "families": "family",
    "tax_units": "tax_unit",
    "marital_units": "marital_unit",
}


def jsonable(value):
    try:
        import numpy as np
    except Exception:  # pragma: no cover - numpy is present with the engine
        np = None
    if hasattr(value, "decode_to_str") and hasattr(value, "possible_values"):
        # OpenFisca enum results are integer-coded EnumArray instances.  Decode
        # them before the generic ndarray branch, or scoring would compare
        # category indices rather than the public enum names.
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
        if value is np.nan:
            return None
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if hasattr(value, "name") and hasattr(value, "value") and not isinstance(value, (str, bytes)):
        # OpenFisca/PolicyEngine enum values are represented by Enum members.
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




def period_for_definition(period, definition_period):
    """Choose the input/calculation period matching an engine variable.

    The public case supplies one reference instant.  Inputs can legitimately
    be annual even when a benefit output is monthly, so convert only in the
    unambiguous direction from the case instant.  If the case period is too
    coarse for a monthly/daily variable, leave it unchanged and let the engine
    reject that household rather than inventing a month.
    """

    text = str(period)
    unit = str(definition_period or "").lower()
    if unit == "year":
        return text[:4] if len(text) >= 4 else text
    if unit == "month":
        return text[:7] if len(text) >= 7 else text
    if unit == "day":
        if len(text) >= 10:
            return text[:10]
        return text
    if unit == "eternity":
        return "ETERNITY"
    return text


def _definitions(variable_definitions, name):
    if not variable_definitions:
        return None
    variable = variable_definitions.get(name)
    return getattr(variable, "definition_period", None) if variable is not None else None


def is_native_situation(inputs):
    """True for a witness stored in the engine's own input format.

    corpus/NOTES.md replays witnesses by passing witness.inputs unchanged to the
    engine's SimulationBuilder.  Such inputs name entity groups or carry
    {period: value} objects.  Method households never do: they are flat
    {public field: scalar} objects.
    """

    return any(name in GROUPS or name == "people" or isinstance(value, dict) for name, value in inputs.items())


def build_situation(case, inputs, variable_definitions=None):
    if is_native_situation(inputs):
        return inputs
    period = case["period"]
    people = {"p1": {}}
    situation = {"people": people}
    for plural in GROUPS:
        situation[plural] = {SINGULAR_IDS[plural]: {"members": ["p1"]}}

    specs = {field["name"]: field for field in case.get("input_fields", [])}
    for name, value in inputs.items():
        spec = specs.get(name)
        if spec is None:
            # The arm schema should prevent this.  Let the engine worker reject
            # the household explicitly rather than silently inventing an entity.
            raise ValueError(f"unknown input field {name}")
        entity = str(spec.get("entity", "person")).strip().lower().replace("-", "_").replace(" ", "_")
        plural = ENTITY_PLURALS.get(entity)
        if plural is None:
            raise ValueError(f"unknown entity {entity!r} for input field {name}")
        if plural == "people":
            target = people["p1"]
        else:
            target = situation[plural][SINGULAR_IDS[plural]]
        input_period = period_for_definition(period, _definitions(variable_definitions, name))
        target[name] = {input_period: value}
    return situation


def build_multi_situation(case, households, variable_definitions=None):
    """Build independent one-person entities for a whole batch.

    PolicyEngine stores entity arrays once, so evaluating many independent
    households in one simulation is much cheaper than constructing one
    simulation per household.  Every person gets its own household, SPM unit,
    family, tax unit and marital unit, matching the single-household shape.
    """

    period = case["period"]
    people = {}
    situation = {"people": people}
    for plural in GROUPS:
        situation[plural] = {}
    specs = {field["name"]: field for field in case.get("input_fields", [])}

    for index, household in enumerate(households):
        person_id = f"p{index}"
        people[person_id] = {}
        entity_targets = {}
        for plural in GROUPS:
            group_id = f"{SINGULAR_IDS[plural]}{index}"
            situation[plural][group_id] = {"members": [person_id]}
            entity_targets[plural] = situation[plural][group_id]
        for name, value in household.get("inputs", {}).items():
            spec = specs.get(name)
            if spec is None:
                raise ValueError(f"unknown input field {name}")
            entity = str(spec.get("entity", "person")).strip().lower().replace("-", "_").replace(" ", "_")
            plural = ENTITY_PLURALS.get(entity)
            if plural is None:
                raise ValueError(f"unknown entity {entity!r} for input field {name}")
            target = people[person_id] if plural == "people" else entity_targets[plural]
            input_period = period_for_definition(period, _definitions(variable_definitions, name))
            target[name] = {input_period: value}
    return situation


def scalar_output(value):
    converted = jsonable(value)
    if isinstance(converted, list):
        if len(converted) == 1:
            return converted[0]
        return converted
    return converted


def run_batch(payload):
    # Imports happen inside the redirected region because some engine releases
    # print deprecation or compatibility messages while importing.
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            from policyengine_us import Simulation
        except Exception as exc:
            return {
                "fatal": True,
                "message": f"engine import failed: {exc}",
                "traceback": traceback.format_exc(),
                "results": {},
            }

        case = payload["case"]
        output_variable = case["output_variable"]["name"]
        period = case["period"]
        system = getattr(Simulation, "default_tax_benefit_system_instance", None)
        if system is None:
            try:
                from policyengine_us import CountryTaxBenefitSystem

                system = CountryTaxBenefitSystem()
            except Exception:
                system = None
        variable_definitions = getattr(system, "variables", {}) if system is not None else {}
        output_period = period_for_definition(period, _definitions(variable_definitions, output_variable))
        households = list(payload.get("households", []))
        results = {}
        batch_error = ""

        def evaluate_individual(household):
            hid = household.get("id") or json.dumps(household.get("inputs", {}), sort_keys=True)
            simulation = None
            try:
                situation = build_situation(case, household.get("inputs", {}), variable_definitions)
                simulation = Simulation(
                    situation=situation,
                    default_input_period=period,
                    default_calculation_period=period,
                )
                value = simulation.calculate(output_variable, output_period)
                results[hid] = {"status": "ok", "output": scalar_output(value), "message": ""}
            except Exception as exc:
                results[hid] = {
                    "status": "rejected",
                    "output": None,
                    "message": str(exc)[:2000],
                    "traceback": traceback.format_exc(limit=8),
                }
            finally:
                del simulation
                gc.collect()

        # Fast path: vectorized simulations for chunks of independent
        # households.  Chunking bounds memory use and confines fallback cost
        # when one invalid input makes a whole vectorized calculation fail.
        chunk_size = 40
        # A vectorized simulation fills a field that one household omits with
        # the variable's bare default as soon as another household in the same
        # simulation supplies it, instead of letting the engine compute it.
        # Only households that supply exactly the same fields share a chunk.
        native = [household for household in households if is_native_situation(household.get("inputs", {}))]
        same_fields = {}
        for household in households:
            inputs = household.get("inputs", {})
            if not is_native_situation(inputs):
                same_fields.setdefault(tuple(sorted(inputs)), []).append(household)
        chunks = [
            rows[start:start + chunk_size]
            for rows in same_fields.values()
            for start in range(0, len(rows), chunk_size)
        ]
        batched_chunks = 0
        batch_errors = []
        for household in native:
            evaluate_individual(household)
        for chunk in chunks:
            if not chunk:
                continue
            simulation = None
            chunk_batched = False
            try:
                situation = build_multi_situation(case, chunk, variable_definitions)
                simulation = Simulation(
                    situation=situation,
                    default_input_period=period,
                    default_calculation_period=period,
                )
                value = jsonable(simulation.calculate(output_variable, output_period))
                values = value if isinstance(value, list) else [value]
                if len(values) != len(chunk):
                    raise ValueError(f"batched output length {len(values)} does not match household count {len(chunk)}")
                for household, output in zip(chunk, values):
                    hid = household.get("id") or json.dumps(household.get("inputs", {}), sort_keys=True)
                    results[hid] = {"status": "ok", "output": scalar_output(output), "message": ""}
                chunk_batched = True
                batched_chunks += 1
            except Exception as exc:
                batch_errors.append(str(exc)[:1000])
            finally:
                del simulation
                gc.collect()
            if not chunk_batched:
                for household in chunk:
                    evaluate_individual(household)
        batch_error = " | ".join(batch_errors[:3])
        return {
            "fatal": False,
            "message": "",
            "results": results,
            "batched": batched_chunks == len(chunks) and bool(chunks),
            "batched_chunks": batched_chunks,
            "chunk_count": len(chunks),
            "batch_error": batch_error,
        }


def main():
    try:
        payload = json.load(sys.stdin)
        response = run_batch(payload)
    except Exception as exc:
        response = {"fatal": True, "message": str(exc), "traceback": traceback.format_exc(), "results": {}}
    json.dump(response, sys.stdout, ensure_ascii=True, allow_nan=False, sort_keys=True)
    sys.stdout.write("\n")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
