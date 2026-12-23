"""Shared fixtures, schema-isolated Postgres helper, and fake ports for WP16 tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Sequence
from urllib.parse import parse_qs, urlparse

import httpx
import psycopg
import pytest
import pytest_asyncio

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
for path in (str(REPO_ROOT), str(SRC_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from contracts.schemas import (  # noqa: E402
    ApprovalTarget,
    ClauseSpec,
    CompilationPayload,
    DataOrigin,
    EngineJobRequest,
    EngineVariablesResponse,
    FindingRow,
    HouseholdInputRow,
    LIVE_ENGINE_VERSION,
    OpenQuestion,
    OutputVarType,
    PresetResponse,
    ReviewLabel,
    RunCreateRequest,
    Scalar,
    SourceExcerpt,
    UnmappedSentence,
    compute_request_hash,
)
from flipcheck_api.app import create_app  # noqa: E402
from flipcheck_api.db import DEFAULT_MIGRATION_PATH, Database  # noqa: E402
from flipcheck_api.model_router import ModelCandidate, ModelRouter  # noqa: E402
from flipcheck_api.spend_guard import SpendGuard  # noqa: E402

SOURCE = {
    "citation": "Mississippi CCPP Policy Manual, rule 5.1(2)",
    "url": "https://www.mdhs.ms.gov/wp-content/uploads/2026/01/CCPP-Policy-Manual_Final_1142025.pdf",
    "accessed": "2026-12-22",
    "text": "Reside with a family whose income does not exceed 85% of the State Median Income ($52,034.45).",
}
OUTPUT = {
    "name": "ms_ccpp_income_eligible",
    "entity": "spm_unit",
    "type": "bool",
    "definition": "Eligible for Mississippi CCPP based on income",
}
FIELDS = [
    {
        "name": "ms_ccpp_countable_income",
        "entity": "spm_unit",
        "type": "float",
        "unit": "USD/month",
        "definition": "Mississippi CCPP countable income",
    },
    {
        "name": "state_code",
        "entity": "household",
        "type": "enum",
        "unit": "none",
        "definition": "State code",
    },
]
CLAUSES = [
    {
        "id": "C1",
        "type": "threshold",
        "quote": "income does not exceed 85% of the State Median Income ($52,034.45)",
        "fields": ["ms_ccpp_countable_income"],
    }
]
RULE = ["if", ["le", ["var", "ms_ccpp_countable_income"], ["div", 52034.45, 12]], True, False]
QUESTION = {
    "id": "Q1",
    "prompt": "Assume non-priority household above 85% SMI returns false?",
    "default_assumption": "false",
    "resolved_value": None,
    "affected_clause_ids": ["C1"],
}


def make_run_request_dict(**changes: Any) -> dict[str, Any]:
    return {
        "case_id": "R12",
        "rule_text": SOURCE["text"],
        "sources": [SOURCE],
        "output_variable": OUTPUT,
        "input_fields": FIELDS,
        "jurisdiction": "MS",
        "period": "2026-10",
        **changes,
    }


def require_local_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    parsed = urlparse(url)
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or "host" in parse_qs(parsed.query):
        pytest.fail("TEST_DATABASE_URL must target localhost/127.0.0.1")
    return url


@asynccontextmanager
async def isolated_database() -> AsyncIterator[Database]:
    url = require_local_db_url()
    schema = f"wp16_{uuid.uuid4().hex}"
    admin = await psycopg.AsyncConnection.connect(url, autocommit=True)
    db: Database | None = None
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        db = Database(url, min_size=1, max_size=10, schema=schema)
        await db.open()
        await db.apply_migrations(DEFAULT_MIGRATION_PATH)
        yield db
    finally:
        if db is not None:
            await db.close()
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.close()


@pytest_asyncio.fixture
async def db() -> AsyncIterator[Database]:
    async with isolated_database() as database:
        yield database


class FakeCompileError(ValueError):
    pass


class FakeCore:
    """Deterministic fake implementing WP15's CorePort interface."""

    def __init__(self, *, unmapped: list[UnmappedSentence] | None = None, household_count: int = 4) -> None:
        self.unmapped = unmapped
        self.household_count = household_count

    def get_compile_error_type(self) -> type[Exception]:
        from flipcheck_core.expr import CompileError

        return CompileError

    def compile_expression(
        self, rule: Any, input_fields: Any = None, output_type: Any = None
    ) -> Any:
        from flipcheck_core.expr import compile_expression as _real_compile_expression

        return _real_compile_expression(rule, input_fields, output_type)

    def build_compile_prompt(self, request: RunCreateRequest) -> tuple[str, str]:
        return (
            "You are a regulatory compiler.",
            f"Rule: {request.rule_text}\nSources: {json.dumps([s.model_dump(mode='json') for s in request.sources])}",
        )

    def check_compilation(
        self, payload: CompilationPayload, sources: list[SourceExcerpt]
    ) -> list[UnmappedSentence]:
        if self.unmapped is not None:
            return list(self.unmapped)
        from flipcheck_core.checker import check_compilation as _real_check_compilation

        return _real_check_compilation(payload, sources)

    def validate_compilation(
        self,
        payload: CompilationPayload,
        sources: list[SourceExcerpt],
        input_fields: Any = None,
        output_type: Any = None,
    ) -> dict[str, Any]:
        from flipcheck_core.checker import validate_compilation as _real_validate_compilation

        res = _real_validate_compilation(payload, sources, input_fields, output_type)
        if self.unmapped is not None:
            res = {**res, "unmapped_sentences": list(self.unmapped)}
        return res

    def surface_open_questions(
        self,
        rule: Any,
        clauses: Sequence[ClauseSpec] | None = None,
        existing: Sequence[OpenQuestion] | None = None,
    ) -> list[OpenQuestion]:
        from flipcheck_core.boundary import surface_open_questions as _real_surface_open_questions

        return _real_surface_open_questions(rule, clauses=clauses, existing=existing)

    def generate_households(self, target: ApprovalTarget, *, is_preset: bool = False) -> list[HouseholdInputRow]:
        rows: list[HouseholdInputRow] = []
        for idx in range(self.household_count):
            rows.append(
                HouseholdInputRow(
                    id=f"hh-{idx}",
                    inputs={
                        "ms_ccpp_countable_income": 4330.0 + idx * 5.0,
                        "state_code": target.context_defaults["state_code"],
                    },
                )
            )
        return rows

    def build_findings(
        self,
        target: ApprovalTarget,
        households: list[HouseholdInputRow],
        engine_values: dict[str, Scalar],
        *,
        historical_values: dict[str, Scalar] | None = None,
        preset_disclosure: str | None = None,
        data_origin: DataOrigin = DataOrigin.LIVE_ENGINE,
    ) -> list[FindingRow]:
        from flipcheck_core.scorer import build_findings as _real_build_findings

        return _real_build_findings(
            target,
            households,
            engine_values,
            historical_values=historical_values,
            preset_disclosure=preset_disclosure,
            data_origin=data_origin,
        )


@dataclass
class FakeHouseholdResult:
    household_id: str
    value: Scalar
    error: str | None = None


class FakeEngine:
    """Deterministic fake implementing WP17's EnginePort interface."""

    def __init__(self, *, reject_ids: set[str] | None = None, fail_times: int = 0) -> None:
        self.warmed = False
        self.calls: list[list[str]] = []
        self.reject_ids = reject_ids or set()
        self.fail_times = fail_times
        self._failures_done = 0

    def warm(self) -> None:
        self.warmed = True

    def evaluate_chunk(
        self, request: EngineJobRequest, households: Sequence[HouseholdInputRow]
    ) -> list[FakeHouseholdResult]:
        self.calls.append([hh.id for hh in households])
        if self._failures_done < self.fail_times:
            self._failures_done += 1
            raise RuntimeError("transient engine failure")
        results: list[FakeHouseholdResult] = []
        for hh in households:
            if hh.id in self.reject_ids:
                results.append(FakeHouseholdResult(household_id=hh.id, value=None, error="rejected input"))
            else:
                income = float(hh.inputs.get("ms_ccpp_countable_income", 0.0))
                results.append(FakeHouseholdResult(household_id=hh.id, value=(income <= 4336.20), error=None))
        return results


class FakePresets:
    """In-memory server-side preset registry for tests (N5)."""

    def __init__(self, presets: list[PresetResponse] | None = None, recorded: dict[str, CompilationPayload] | None = None) -> None:
        self._presets = presets or []
        self._recorded = recorded or {}

    def list_presets(self) -> list[PresetResponse]:
        return list(self._presets)

    def match_preset(self, request: RunCreateRequest, request_hash: str) -> PresetResponse | None:
        normalized_hash = compute_request_hash(request.model_copy(update={"use_cached_preset": False}))
        for preset in self._presets:
            preset_hash = compute_request_hash(preset.request.model_copy(update={"use_cached_preset": False}))
            if preset.case_id == request.case_id and preset_hash == normalized_hash:
                return preset
        return None

    def get_recorded_compilation(self, case_id: str) -> CompilationPayload | None:
        return self._recorded.get(case_id)


class FakeEngineVariables:
    def __init__(self, resp: EngineVariablesResponse | None = None) -> None:
        self._resp = resp or EngineVariablesResponse(
            engine_version=LIVE_ENGINE_VERSION,
            output_variables=[OUTPUT],
            input_fields=FIELDS,
        )

    def get_engine_variables(self) -> EngineVariablesResponse:
        return self._resp


def make_anthropic_transport(
    handler: Any | None = None,
    *,
    payload_dict: dict[str, Any] | None = None,
    input_tokens: int = 400,
    output_tokens: int = 120,
) -> httpx.MockTransport:
    default_payload = payload_dict or {
        "abstain": False,
        "abstain_reason": "",
        "clauses": CLAUSES,
        "rule": json.dumps(RULE),
        "unmapped_sentences": [],
        "open_questions": [QUESTION],
        "notes": "",
    }

    def _default_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_fake",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": json.dumps(default_payload)}],
                "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
            },
        )

    return httpx.MockTransport(handler or _default_handler)


def make_fake_router(
    db: Database,
    *,
    transport: httpx.MockTransport | None = None,
    spend_guard: SpendGuard | None = None,
) -> ModelRouter:
    guard = spend_guard or SpendGuard(db)
    client = httpx.AsyncClient(transport=transport or make_anthropic_transport())
    candidates = [
        ModelCandidate("anthropic", "claude-sonnet-5-6", "test-key", "https://api.anthropic.com"),
        ModelCandidate("anthropic", "claude-haiku-5-5", "test-key", "https://api.anthropic.com"),
    ]
    return ModelRouter(guard, candidates, http_client=client)


def build_test_app(
    db: Database,
    *,
    transport: httpx.MockTransport | None = None,
    core: FakeCore | None = None,
    engine: FakeEngine | None = None,
    presets: FakePresets | None = None,
    engine_variables: FakeEngineVariables | None = None,
    spend_guard: SpendGuard | None = None,
    strict_https_citations: bool = False,
    enable_rate_limits: bool = False,
    run_rate_limit: int = 3,
    revision_rate_limit: int = 30,
    execute_rate_limit: int = 5,
    export_rate_limit: int = 30,
    max_sse_connections: int = 20,
    max_sse_per_ip: int = 5,
):
    guard = spend_guard or SpendGuard(db)
    router = make_fake_router(db, transport=transport, spend_guard=guard)
    return create_app(
        db=db,
        core=core or FakeCore(),
        engine=engine or FakeEngine(),
        presets=presets or FakePresets(),
        engine_variables=engine_variables or FakeEngineVariables(),
        spend_guard=guard,
        model_router=router,
        strict_https_citations=strict_https_citations,
        enable_rate_limits=enable_rate_limits,
        run_rate_limit=run_rate_limit,
        revision_rate_limit=revision_rate_limit,
        execute_rate_limit=execute_rate_limit,
        export_rate_limit=export_rate_limit,
        max_sse_connections=max_sse_connections,
        max_sse_per_ip=max_sse_per_ip,
        start_background_tasks=False,
        sse_poll_interval=0.05,
        sse_max_polls=5,
    )
