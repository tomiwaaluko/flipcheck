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
STATIC_TEST_PATH = Path(__file__).resolve().parent / "static_bundle" / BUNDLE_TEST_NAME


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


def build_export_zip(bundle: dict[str, Any] | ExportBundle) -> bytes:
    """Build a deterministic ZIP containing exactly bundle.json and the static pytest file."""

    payload = bundle_json_bytes(bundle)
    test_payload = static_test_bytes()
    out = BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in ((BUNDLE_JSON_NAME, payload), (BUNDLE_TEST_NAME, test_payload)):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return out.getvalue()


def write_export_bundle(bundle: dict[str, Any] | ExportBundle, output_dir: str | Path) -> dict[str, Path]:
    """Write ``bundle.json`` and the static pytest file into ``output_dir``.

    Returns the written paths. Existing files are overwritten only after the
    bundle has validated, so a malformed input cannot leave a partial export.
    """

    json_payload = bundle_json_bytes(bundle)
    test_payload = static_test_bytes()
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    bundle_path = destination / BUNDLE_JSON_NAME
    test_path = destination / BUNDLE_TEST_NAME
    bundle_path.write_bytes(json_payload)
    test_path.write_bytes(test_payload)
    return {"bundle_json": bundle_path, "test_file": test_path}
