"""Shared pytest path setup and corpus fixtures for tests/core/."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import UUID

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
for path in (str(SRC_ROOT), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from contracts.schemas import ApprovalTarget, ClauseSpec, RunCreateRequest  # noqa: E402

PRESETS_DIR = REPO_ROOT / "data" / "presets"
SYNTHETIC_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
CORPUS_PUBLIC_DIR = REPO_ROOT / "experiments" / "flipcheck-heldout" / "corpus" / "public"
FIXED_COMPILATION_ID = UUID("22222222-2222-4222-8222-222222222222")


def load_public_case(case_id: str) -> dict:
    if case_id.startswith("synthetic_"):
        return json.loads((SYNTHETIC_FIXTURES_DIR / f"{case_id}.json").read_text(encoding="utf-8"))
    preset_path = PRESETS_DIR / f"{case_id}.json"
    if preset_path.is_file():
        return json.loads(preset_path.read_text(encoding="utf-8"))["request"]
    return json.loads((CORPUS_PUBLIC_DIR / f"{case_id}.json").read_text(encoding="utf-8"))


def case_to_run_request(case_id: str) -> RunCreateRequest:
    raw = load_public_case(case_id)
    joined_text = "\n\n".join(src["text"] for src in raw["sources"])
    return RunCreateRequest.model_validate(
        {
            "case_id": raw["case_id"],
            "rule_text": joined_text,
            "sources": raw["sources"],
            "output_variable": raw["output_variable"],
            "input_fields": raw["input_fields"],
            "jurisdiction": raw["jurisdiction"],
            "period": raw["period"],
        }
    )


def case_to_approval_target(
    case_id: str,
    *,
    clauses: list[dict],
    rule: object,
    open_questions: list[dict] | None = None,
    context_defaults: dict | None = None,
    period: str | None = None,
    jurisdiction: str | None = None,
) -> ApprovalTarget:
    req = case_to_run_request(case_id)
    defaults = context_defaults if context_defaults is not None else {"state_code": req.jurisdiction}
    return ApprovalTarget(
        compilation_id=FIXED_COMPILATION_ID,
        clauses=[ClauseSpec.model_validate(c) for c in clauses],
        rule=rule,
        open_questions=open_questions or [],
        context_defaults=defaults,
        output_variable=req.output_variable,
        input_fields=req.input_fields,
        rule_text=req.rule_text,
        sources=req.sources,
        period=period or req.period,
        jurisdiction=jurisdiction or req.jurisdiction,
    )
