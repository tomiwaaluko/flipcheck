from __future__ import annotations

import io
import json
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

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


def make_bundle(*, marker: str = "income does not exceed 1000") -> ExportBundle:
    source = {
        "citation": "Test official source",
        "url": "https://example.gov/rule",
        "accessed": "2026-12-23",
        "text": marker,
    }
    target = ApprovalTarget(
        compilation_id=uuid.uuid4(),
        clauses=[{"id": "C1", "type": "threshold", "quote": marker, "fields": ["income"]}],
        rule=["le", ["var", "income"], 1000],
        open_questions=[],
        context_defaults={"state_code": "MS"},
        output_variable={"name": "test_eligible", "entity": "person", "type": "bool", "definition": "Test eligibility"},
        input_fields=[
            {"name": "income", "entity": "person", "type": "float", "unit": "USD/month", "definition": "Income"},
            {"name": "state_code", "entity": "household", "type": "enum", "unit": "none", "definition": "State"},
        ],
        rule_text=marker,
        sources=[source],
        period="2026-01",
        jurisdiction="MS",
    )
    finding = FindingRow(
        id=uuid.uuid4(),
        pair_id="pair-000",
        changed_field="income",
        left_inputs={"income": 999, "state_code": "MS"},
        right_inputs={"income": 1001, "state_code": "MS"},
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
        findings=[finding],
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
        assert "does not prove" in archive.read(README_NAME).decode("utf-8")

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
