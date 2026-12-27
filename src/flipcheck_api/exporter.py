"""Safe static export packaging for Flipcheck regression bundles.

The Python test file is copied byte-for-byte from ``static_bundle``. Model output,
rule text, citations, and findings are data inside ``bundle.json`` only; none of
those strings is ever interpolated into Python source.
"""

from __future__ import annotations

import json
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

from contracts.schemas import ExportBundle

BUNDLE_JSON_NAME = "bundle.json"
BUNDLE_TEST_NAME = "test_flipcheck_bundle.py"
HOUSEHOLDS_JSON_NAME = "households.json"
README_NAME = "README.txt"
STATIC_TEST_PATH = Path(__file__).resolve().parent / "static_bundle" / BUNDLE_TEST_NAME

README_TEXT = """Flipcheck evidence package

Contents:
- bundle.json: the approved rule, approval target, findings, provenance labels, and
  self-checking approval hash. In each finding, `clause_quote` holds the governing
  verbatim quote from `target.clauses` (punctuation inside a single quote, including
  " | ", is preserved intact). When the left and right households in a pair are
  governed by two different clauses, `clause_quote` joins the left and right quotes
  in order with " ‖ " (U+2016 DOUBLE VERTICAL LINE; or " /// " if either source quote
  itself contains " ‖ ").
- households.json: every deterministic boundary household generated for this run,
  with the approved rule's expected answer and each saved engine answer used in the
  comparison. The version summaries in this file are counts of households, not
  household pairs.
- test_flipcheck_bundle.py: a static offline pytest module.

How to run the offline check from a fresh extraction:
  python -m pytest -q test_flipcheck_bundle.py

What the check proves:
- the JSON files are well formed and internally consistent;
- approval_hash is recomputed from the complete approval target;
- the stored expected answers are reproduced by the approved rule using the
  bundled expression interpreter;
- the advertised household counts can be recomputed from households.json alone.

What it does not prove:
- that the approved rule is legally or politically correct;
- that engine answers were produced by a particular machine or software build;
- that a household absent from an engine version was evaluated by that version;
- that this package is independent accuracy evidence. It is an inspection and
  regression package, not proof of correctness.
"""


class ExportBundleError(ValueError):
    """Raised when an export bundle cannot be schema-validated or packaged."""


def validate_bundle_payload(payload: dict[str, Any] | ExportBundle) -> ExportBundle:
    """Validate a bundle payload against the frozen ExportBundle contract."""

    try:
        if isinstance(payload, ExportBundle):
            return payload
        return ExportBundle.model_validate(payload)
    except Exception as exc:
        raise ExportBundleError(f"bundle.json failed ExportBundle validation: {exc}") from exc


def static_test_bytes() -> bytes:
    """Return the pre-reviewed static pytest file exactly as shipped."""

    try:
        return STATIC_TEST_PATH.read_bytes()
    except OSError as exc:
        raise ExportBundleError(f"static bundle test is missing: {STATIC_TEST_PATH}") from exc


def bundle_json_bytes(bundle: dict[str, Any] | ExportBundle) -> bytes:
    """Serialize a schema-validated bundle as deterministic UTF-8 JSON."""

    validated = validate_bundle_payload(bundle)
    try:
        return (
            json.dumps(
                validated.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ExportBundleError(f"bundle.json is not canonical JSON serializable: {exc}") from exc


def _canonical_json_bytes(payload: Any, label: str) -> bytes:
    try:
        return (
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ExportBundleError(f"{label} is not canonical JSON serializable: {exc}") from exc


def households_json_bytes(households_payload: dict[str, Any]) -> bytes:
    required = {"schema_version", "run_id", "approval_hash", "households_tested", "versions", "households"}
    if not isinstance(households_payload, dict) or set(households_payload) != required:
        raise ExportBundleError("households.json payload has the wrong top-level shape")
    if households_payload["schema_version"] != "flipcheck-households/v1":
        raise ExportBundleError("households.json payload has an unsupported schema_version")
    if not isinstance(households_payload["households"], list):
        raise ExportBundleError("households.json households must be a list")
    if households_payload["households_tested"] != len(households_payload["households"]):
        raise ExportBundleError("households.json households_tested does not match its rows")
    return _canonical_json_bytes(households_payload, "households.json")


def _empty_households_payload(bundle: ExportBundle) -> dict[str, Any]:
    return {
        "schema_version": "flipcheck-households/v1",
        "run_id": str(bundle.run_id),
        "approval_hash": bundle.approval_hash,
        "households_tested": 0,
        "versions": [],
        "households": [],
    }


def _export_parts(
    bundle: dict[str, Any] | ExportBundle, households_payload: dict[str, Any] | None = None
) -> list[tuple[str, bytes]]:
    validated = validate_bundle_payload(bundle)
    household_payload = _empty_households_payload(validated) if households_payload is None else households_payload
    return [
        (README_NAME, README_TEXT.encode("utf-8")),
        (BUNDLE_JSON_NAME, bundle_json_bytes(validated)),
        (HOUSEHOLDS_JSON_NAME, households_json_bytes(household_payload)),
        (BUNDLE_TEST_NAME, static_test_bytes()),
    ]


def build_export_zip(bundle: dict[str, Any] | ExportBundle, households_payload: dict[str, Any] | None = None) -> bytes:
    """Build a deterministic ZIP containing the README, bundle, households file and static pytest file."""

    out = BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in _export_parts(bundle, households_payload):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return out.getvalue()


def write_export_bundle(
    bundle: dict[str, Any] | ExportBundle,
    output_dir: str | Path,
    households_payload: dict[str, Any] | None = None,
) -> dict[str, Path]:
    """Write the complete offline export package into ``output_dir``.

    Returns the written paths. Existing files are overwritten only after the
    bundle has validated, so a malformed input cannot leave a partial export.
    """

    parts = _export_parts(bundle, households_payload)
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    key_by_name = {
        README_NAME: "readme",
        BUNDLE_JSON_NAME: "bundle_json",
        HOUSEHOLDS_JSON_NAME: "households_json",
        BUNDLE_TEST_NAME: "test_file",
    }
    for name, payload in parts:
        path = destination / name
        path.write_bytes(payload)
        written[key_by_name[name]] = path
    return written
