"""Server-side curated preset registry and provenance-validated preset documents.

Preset JSON files live in ``data/presets`` so the Docker image ships exactly the
same definitions used in tests. The registry deliberately exposes only the
contract-frozen ``PresetResponse`` shape to HTTP clients; richer provenance is
kept in the versioned documents and in compilation notes for auditability.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from contracts.schemas import (
    CompilationPayload,
    ContextDefaults,
    PresetResponse,
    RunCreateRequest,
    Scalar,
    ScalarMap,
    Sha256Hex,
    SourceOrigin,
    compute_household_fingerprint,
)

PRESET_SCHEMA_VERSION = "flipcheck-preset/v1"
DEFAULT_PRESET_DIR = Path(__file__).resolve().parents[2] / "data" / "presets"


class SeededHistoricalRow(BaseModel):
    """One real recorded policyengine-us==2.239.12 output for one household."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    inputs: ScalarMap
    output: Scalar
    household_fingerprint: Sha256Hex


class PresetDocument(BaseModel):
    """Versioned on-disk preset format (not part of the frozen HTTP contract)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    schema_version: Literal["flipcheck-preset/v1"]
    case_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    disclosure: str = Field(min_length=1, max_length=2000)
    provenance: dict[str, Any]
    request: RunCreateRequest
    recorded_compilation: CompilationPayload
    suggested_context_defaults: ContextDefaults
    seeded_historical_results: list[SeededHistoricalRow] = Field(default_factory=list, max_length=300)

    def validate_seed_fingerprints(self) -> None:
        for row in self.seeded_historical_results:
            actual = compute_household_fingerprint(dict(row.inputs), list(self.request.input_fields))
            if actual != row.household_fingerprint:
                raise ValueError(
                    f"{self.case_id} seed fingerprint mismatch for inputs {dict(row.inputs)!r}: "
                    f"stored {row.household_fingerprint}, recomputed {actual}"
                )


_cache_lock = threading.Lock()
_cache_signature: tuple[str, tuple[tuple[str, int, int], ...]] | None = None
_cache_documents: tuple[PresetDocument, ...] = ()


def preset_directory() -> Path:
    raw = os.environ.get("FLIPCHECK_PRESET_DIR")
    return Path(raw).resolve() if raw else DEFAULT_PRESET_DIR


def _directory_signature(directory: Path) -> tuple[str, tuple[tuple[str, int, int], ...]]:
    files = sorted(directory.glob("*.json"), key=lambda path: path.name)
    stat_rows = []
    for path in files:
        stat = path.stat()
        stat_rows.append((path.name, int(stat.st_mtime_ns), int(stat.st_size)))
    return (str(directory), tuple(stat_rows))


def _load_documents(directory: Path) -> tuple[PresetDocument, ...]:
    documents: list[PresetDocument] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.json"), key=lambda item: item.name):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            document = PresetDocument.model_validate(raw)
            document.validate_seed_fingerprints()
        except Exception as exc:
            raise ValueError(f"invalid preset document {path}: {exc}") from exc
        if document.case_id in seen:
            raise ValueError(f"duplicate preset case_id {document.case_id!r} in {directory}")
        if document.request.case_id != document.case_id:
            raise ValueError(f"{path}: request.case_id does not match document case_id")
        declared_origin = document.provenance.get("recorded_compilation", {}).get("source_origin")
        if declared_origin not in {origin.value for origin in SourceOrigin}:
            raise ValueError(
                f"{path}: recorded_compilation provenance must declare source_origin "
                f"as one of {[origin.value for origin in SourceOrigin]!r}"
            )
        seen.add(document.case_id)
        documents.append(document)
    return tuple(documents)


def load_preset_documents(*, refresh: bool = False) -> tuple[PresetDocument, ...]:
    """Load and validate every preset document, cached by directory content signature."""

    global _cache_signature, _cache_documents
    directory = preset_directory()
    signature = _directory_signature(directory)
    with _cache_lock:
        if not refresh and _cache_signature == signature:
            return _cache_documents
        documents = _load_documents(directory)
        _cache_signature = signature
        _cache_documents = documents
        return documents


def reset_presets_cache() -> None:
    """Clear the registry cache (used by tests that point at temporary data)."""

    global _cache_signature, _cache_documents
    with _cache_lock:
        _cache_signature = None
        _cache_documents = ()


def list_presets() -> list[PresetResponse]:
    """Return contract-frozen preset summaries for ``GET /presets``."""

    return [
        PresetResponse(
            case_id=document.case_id,
            title=document.title,
            disclosure=document.disclosure,
            request=document.request.model_copy(update={"use_cached_preset": False}),
        )
        for document in load_preset_documents()
    ]


def get_preset_document(case_id: str) -> PresetDocument | None:
    for document in load_preset_documents():
        if document.case_id == case_id:
            return document
    return None


def get_recorded_compilation(case_id: str) -> CompilationPayload | None:
    document = get_preset_document(case_id)
    return document.recorded_compilation if document is not None else None


def get_recorded_compilation_source_origin(case_id: str) -> SourceOrigin | None:
    """Return the stored origin label for a cached compilation.

    ``LLM_DRAFT`` is used only for payloads really produced by a model (the
    held-out experiment checkpoints). Cached material written by an AI coding
    agent during development must use ``HUMAN_REVISION`` because the frozen
    schema has no more precise label; it does not mean a person wrote it.
    """

    document = get_preset_document(case_id)
    if document is None:
        return None
    value = document.provenance.get("recorded_compilation", {}).get("source_origin")
    return SourceOrigin(value) if value is not None else None


def get_suggested_context_defaults(case_id: str) -> dict[str, Any] | None:
    """Return operator defaults for UI code that knows the preset case id.

    This is intentionally not part of the frozen ``PresetResponse`` schema.
    """

    document = get_preset_document(case_id)
    return dict(document.suggested_context_defaults) if document is not None else None


def iter_seeded_historical_rows():
    """Yield ``(document, seed_row)`` pairs for scripts/seed_cache.py."""

    for document in load_preset_documents():
        for row in document.seeded_historical_results:
            yield document, row
