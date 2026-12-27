from __future__ import annotations

import io
import json
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest

from contracts.schemas import ApprovalTarget, ExportBundle, FindingRow, compute_approval_hash
from flipcheck_api.exporter import (
    BUNDLE_JSON_NAME,
    BUNDLE_TEST_NAME,
    HOUSEHOLDS_JSON_NAME,
    README_NAME,
    ExportBundleError,
    build_export_zip,
    bundle_json_bytes,
    static_test_bytes,
    write_export_bundle,
)


def make_bundle(
    *,
    marker: str = "income does not exceed 1000",
    jurisdiction: str = "MS",
    state_code: str = "MS",
    rule: Any = None,
    findings: list[FindingRow] | None = None,
) -> ExportBundle:
    source = {
        "citation": "Test official source",
        "url": "https://example.gov/rule",
        "accessed": "2026-12-23",
        "text": marker,
    }
    target = ApprovalTarget(
        compilation_id=uuid.uuid4(),
        clauses=[{"id": "C1", "type": "threshold", "quote": marker, "fields": ["income"]}],
        rule=rule if rule is not None else ["le", ["var", "income"], 1000],
        open_questions=[],
        context_defaults={"state_code": state_code},
        output_variable={"name": "test_eligible", "entity": "person", "type": "bool", "definition": "Test eligibility"},
        input_fields=[
            {"name": "income", "entity": "person", "type": "float", "unit": "USD/month", "definition": "Income"},
            {"name": "state_code", "entity": "household", "type": "enum", "unit": "none", "definition": "State"},
        ],
        rule_text=marker,
        sources=[source],
        period="2026-01",
        jurisdiction=jurisdiction,
    )
    default_finding = FindingRow(
        id=uuid.uuid4(),
        pair_id="pair-000",
        changed_field="income",
        left_inputs={"income": 999, "state_code": state_code},
        right_inputs={"income": 1001, "state_code": state_code},
        expected_left=True,
        expected_right=False,
        engine_outputs={"2.239.23": {"left": True, "right": False}},
        review_label="MATCH",
        data_origin="LIVE_ENGINE",
        clause_quote=marker,
    )
    return ExportBundle(
        run_id=uuid.uuid4(),
        approval_hash=compute_approval_hash(target),
        target=target,
        case_id="TEST",
        engine_versions=["2.239.23"],
        findings=[default_finding] if findings is None else findings,
        data_origin="LIVE_ENGINE",
        exported_at="2026-12-23T00:00:00Z",
    )


def extract_zip(payload: bytes, destination: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        archive.extractall(destination)


def run_exported_pytest(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(directory / BUNDLE_TEST_NAME)],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_zip_contains_exactly_static_test_and_schema_validated_bundle(tmp_path: Path) -> None:
    bundle = make_bundle()
    first = build_export_zip(bundle)
    second = build_export_zip(bundle)
    assert first == second, "ZIP packaging should be deterministic for the same bundle"

    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert sorted(archive.namelist()) == [README_NAME, BUNDLE_JSON_NAME, HOUSEHOLDS_JSON_NAME, BUNDLE_TEST_NAME]
        assert archive.read(BUNDLE_TEST_NAME) == static_test_bytes()
        bundle_payload = archive.read(BUNDLE_JSON_NAME)
        households_payload = json.loads(archive.read(HOUSEHOLDS_JSON_NAME).decode("utf-8"))
        readme_text = archive.read(README_NAME).decode("utf-8")
        assert "does not prove" in readme_text
        assert "clause_quote" in readme_text
        assert "\u2016" in readme_text

    assert bundle_payload == bundle_json_bytes(bundle)
    decoded = json.loads(bundle_payload.decode("utf-8"))
    assert decoded["approval_hash"] == bundle.approval_hash
    assert len(decoded["findings"]) == 1
    assert households_payload["run_id"] == str(bundle.run_id)
    assert households_payload["households_tested"] == 0


def test_exported_bundle_runs_offline_with_pytest(tmp_path: Path) -> None:
    extract_zip(build_export_zip(make_bundle()), tmp_path)
    result = run_exported_pytest(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "7 passed" in result.stdout


def test_malformed_bundle_json_is_rejected_offline(tmp_path: Path) -> None:
    extract_zip(build_export_zip(make_bundle()), tmp_path)
    path = tmp_path / BUNDLE_JSON_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["approval_hash"] = "0" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")

    result = run_exported_pytest(tmp_path)
    assert result.returncode != 0
    assert "approval_hash does not match target" in result.stdout


def test_invalid_json_is_rejected_offline(tmp_path: Path) -> None:
    extract_zip(build_export_zip(make_bundle()), tmp_path)
    (tmp_path / BUNDLE_JSON_NAME).write_text('{"run_id": "x",]', encoding="utf-8")
    result = run_exported_pytest(tmp_path)
    assert result.returncode != 0
    assert "malformed JSON" in result.stdout


def test_untrusted_rule_and_model_text_is_never_interpolated_into_python() -> None:
    marker = "UNTRUSTED_MODEL_MARKER_7f3c9e51_IMPORT_OS_DELETE_ALL"
    payload = build_export_zip(make_bundle(marker=marker))
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        python_payload = archive.read(BUNDLE_TEST_NAME)
        bundle_payload = archive.read(BUNDLE_JSON_NAME)
    assert marker.encode("utf-8") in bundle_payload
    assert marker.encode("utf-8") not in python_payload
    assert python_payload == static_test_bytes()


def test_write_export_bundle_validates_before_writing(tmp_path: Path) -> None:
    with pytest.raises(ExportBundleError):
        write_export_bundle({"run_id": "not-a-uuid"}, tmp_path)
    assert not (tmp_path / BUNDLE_JSON_NAME).exists()
    assert not (tmp_path / BUNDLE_TEST_NAME).exists()

    bundle = make_bundle()
    written = write_export_bundle(bundle, tmp_path)
    assert written["bundle_json"].read_bytes() == bundle_json_bytes(bundle)
    assert written["test_file"].read_bytes() == static_test_bytes()


def _make_null_branch_bundle_and_households(
    *, state_code: str = "MS", jurisdiction: str = "MS", include_older: bool = False
) -> tuple[ExportBundle, dict[str, Any]]:
    one_sided_rule = ["if", ["le", ["var", "income"], 1000], True, None]
    bundle = make_bundle(
        jurisdiction=jurisdiction,
        state_code=state_code,
        rule=one_sided_rule,
        findings=[],
    )
    versions = [
        {
            "engine_version": "2.239.23",
            "role": "current",
            "households_compared": 1,
            "households_differing": 0,
        }
    ]
    if include_older:
        versions.append(
            {
                "engine_version": "2.239.12",
                "role": "saved_older",
                "households_compared": 1,
                "households_differing": 0,
            }
        )

    hh0_results = [
        {
            "engine_version": "2.239.23",
            "role": "current",
            "engine_answer": True,
            "expected_answer": True,
            "differs": False,
        }
    ]
    hh1_results = [
        {
            "engine_version": "2.239.23",
            "role": "current",
            "engine_answer": False,
            "expected_answer": None,
            "differs": False,
        }
    ]
    if include_older:
        hh0_results.append(
            {
                "engine_version": "2.239.12",
                "role": "saved_older",
                "engine_answer": True,
                "expected_answer": True,
                "differs": False,
            }
        )
        hh1_results.append(
            {
                "engine_version": "2.239.12",
                "role": "saved_older",
                "engine_answer": False,
                "expected_answer": None,
                "differs": False,
            }
        )

    households_payload = {
        "schema_version": "flipcheck-households/v1",
        "run_id": str(bundle.run_id),
        "approval_hash": bundle.approval_hash,
        "households_tested": 2,
        "versions": versions,
        "households": [
            {"id": "hh-000", "inputs": {"income": 999, "state_code": state_code}, "results": hh0_results},
            {"id": "hh-001", "inputs": {"income": 1001, "state_code": state_code}, "results": hh1_results},
        ],
    }
    return bundle, households_payload


def test_r2_2_null_expected_household_passes_offline_bundle_and_catches_tampering(tmp_path: Path) -> None:
    bundle, households_payload = _make_null_branch_bundle_and_households(include_older=True)
    valid_dir = tmp_path / "valid"
    extract_zip(build_export_zip(bundle, households_payload), valid_dir)
    ok = run_exported_pytest(valid_dir)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "7 passed" in ok.stdout

    # Tampering expected_answer from null to true must still fail
    tamper_expected = tmp_path / "tamper_expected"
    extract_zip(build_export_zip(bundle, households_payload), tamper_expected)
    hh_path = tamper_expected / HOUSEHOLDS_JSON_NAME
    hh_data = json.loads(hh_path.read_text(encoding="utf-8"))
    hh_data["households"][1]["results"][0]["expected_answer"] = True
    hh_data["households"][1]["results"][1]["expected_answer"] = True
    hh_path.write_text(json.dumps(hh_data), encoding="utf-8")
    r_tamper_exp = run_exported_pytest(tamper_expected)
    assert r_tamper_exp.returncode != 0

    # Tampering only the second version's expected_answer when the first is null must also fail
    tamper_second = tmp_path / "tamper_second"
    extract_zip(build_export_zip(bundle, households_payload), tamper_second)
    hh_path2 = tamper_second / HOUSEHOLDS_JSON_NAME
    hh_data2 = json.loads(hh_path2.read_text(encoding="utf-8"))
    hh_data2["households"][1]["results"][1]["expected_answer"] = True
    hh_path2.write_text(json.dumps(hh_data2), encoding="utf-8")
    r_tamper_second = run_exported_pytest(tamper_second)
    assert r_tamper_second.returncode != 0

    # Tampering a non-null household's expected_answer to null must fail
    tamper_to_null = tmp_path / "tamper_to_null"
    extract_zip(build_export_zip(bundle, households_payload), tamper_to_null)
    hh_path3 = tamper_to_null / HOUSEHOLDS_JSON_NAME
    hh_data3 = json.loads(hh_path3.read_text(encoding="utf-8"))
    hh_data3["households"][0]["results"][0]["expected_answer"] = None
    hh_data3["households"][0]["results"][1]["expected_answer"] = None
    hh_path3.write_text(json.dumps(hh_data3), encoding="utf-8")
    r_tamper_null = run_exported_pytest(tamper_to_null)
    assert r_tamper_null.returncode != 0

    # Tampering second version's expected_answer from bool True to int 1 must fail (no bool==int coercion)
    tamper_bool_int = tmp_path / "tamper_bool_int"
    extract_zip(build_export_zip(bundle, households_payload), tamper_bool_int)
    hh_path4 = tamper_bool_int / HOUSEHOLDS_JSON_NAME
    hh_data4 = json.loads(hh_path4.read_text(encoding="utf-8"))
    hh_data4["households"][0]["results"][1]["expected_answer"] = 1
    hh_path4.write_text(json.dumps(hh_data4), encoding="utf-8")
    r_tamper_bool_int = run_exported_pytest(tamper_bool_int)
    assert r_tamper_bool_int.returncode != 0

    # Duplicating an engine_version result row in a household must fail (no double-counting)
    tamper_dup = tmp_path / "tamper_dup"
    extract_zip(build_export_zip(bundle, households_payload), tamper_dup)
    hh_path5 = tamper_dup / HOUSEHOLDS_JSON_NAME
    hh_data5 = json.loads(hh_path5.read_text(encoding="utf-8"))
    hh_data5["households"][0]["results"].append(dict(hh_data5["households"][0]["results"][0]))
    hh_data5["versions"][0]["households_compared"] += 1
    hh_path5.write_text(json.dumps(hh_data5), encoding="utf-8")
    r_tamper_dup = run_exported_pytest(tamper_dup)
    assert r_tamper_dup.returncode != 0


def test_r2_3_non_jurisdiction_state_code_passes_offline_bundle_and_catches_tampering(tmp_path: Path) -> None:
    bundle, households_payload = _make_null_branch_bundle_and_households(state_code="NY", jurisdiction="NJ")
    # Also include a non-null finding using NY on an NJ case
    bundle_with_finding = make_bundle(jurisdiction="NJ", state_code="NY")
    households_with_finding = {
        "schema_version": "flipcheck-households/v1",
        "run_id": str(bundle_with_finding.run_id),
        "approval_hash": bundle_with_finding.approval_hash,
        "households_tested": 1,
        "versions": [
            {
                "engine_version": "2.239.23",
                "role": "current",
                "households_compared": 1,
                "households_differing": 0,
            }
        ],
        "households": [
            {
                "id": "hh-000",
                "inputs": {"income": 999, "state_code": "NY"},
                "results": [
                    {
                        "engine_version": "2.239.23",
                        "role": "current",
                        "engine_answer": True,
                        "expected_answer": True,
                        "differs": False,
                    }
                ],
            }
        ],
    }

    valid_dir = tmp_path / "valid_ny_on_nj"
    extract_zip(build_export_zip(bundle_with_finding, households_with_finding), valid_dir)
    ok = run_exported_pytest(valid_dir)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "7 passed" in ok.stdout

    # Tampering state_code to an invalid code must still fail
    tamper_dir = tmp_path / "tamper_state"
    extract_zip(build_export_zip(bundle, households_payload), tamper_dir)
    b_path = tamper_dir / BUNDLE_JSON_NAME
    b_data = json.loads(b_path.read_text(encoding="utf-8"))
    b_data["target"]["context_defaults"]["state_code"] = "invalid"
    b_path.write_text(json.dumps(b_data), encoding="utf-8")
    r_tamper = run_exported_pytest(tamper_dir)
    assert r_tamper.returncode != 0
