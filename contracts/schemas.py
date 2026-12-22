"""Frozen shared Pydantic v2 contracts, bounds, and canonical hashing helpers.

All work packages (WP15-WP24) import from this module so API schemas,
database constraints, AST bounds, and approval hashes cannot drift.
"""

from __future__ import annotations

import json
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CONTRACT_SCHEMA_VERSION = "2026-12-22.v1"

ALLOWED_ENGINE_VERSIONS: frozenset[str] = frozenset({"2.239.23", "2.239.12"})
LIVE_ENGINE_VERSION = "2.239.23"

MAX_AST_DEPTH = 32
MAX_AST_NODES = 256
MAX_RULE_JSON_BYTES = 16_384
MAX_RULE_TEXT_BYTES = 25_600
MAX_CUSTOM_HOUSEHOLDS = 100
MAX_PRESET_HOUSEHOLDS = 252
ENGINE_CHUNK_SIZE = 40

LEASE_TTL_SECONDS = 300
ENGINE_JOB_TIMEOUT_SECONDS = 180
MAX_QUEUED_JOBS = 5

MAX_OUTPUT_TOKENS = 2500
DEFAULT_REASONING_EFFORT = "medium"

RUN_SPEND_CAP_USD = Decimal("0.25")
DAILY_SPEND_CAP_USD = Decimal("1.50")
GLOBAL_SPEND_CAP_USD = Decimal("10.00")

SPEND_LOCK_ID = 741_901
ENGINE_LOCK_ID = 741_902

MIN_PROSE_QUOTE_CHARS = 12
MIN_NUMERIC_QUOTE_CHARS = 4

ALLOWED_AST_OPERATORS: frozenset[str] = frozenset(
    {
        "var",
        "and",
        "or",
        "not",
        "if",
        "coalesce",
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "add",
        "sub",
        "mul",
        "div",
        "min",
        "max",
        "abs",
        "round",
        "floor",
        "ceil",
    }
)


class RunStatus(str, Enum):
    DRAFTING = "DRAFTING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    QUEUED_ENGINE = "QUEUED_ENGINE"
    RUNNING_ENGINE = "RUNNING_ENGINE"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"
    HALTED_SPEND_CAP = "HALTED_SPEND_CAP"


class StepType(str, Enum):
    INDEX_SENTENCES = "INDEX_SENTENCES"
    DRAFT_LLM = "DRAFT_LLM"
    CHECK_AST = "CHECK_AST"
    REVISION = "REVISION"
    APPROVAL_GATE = "APPROVAL_GATE"
    GENERATE_BOUNDARIES = "GENERATE_BOUNDARIES"
    ENGINE_CHUNK = "ENGINE_CHUNK"
    COMPLETE = "COMPLETE"
    ERROR = "ERROR"


class StepStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class SourceOrigin(str, Enum):
    LLM_DRAFT = "LLM_DRAFT"
    HUMAN_REVISION = "HUMAN_REVISION"


class EngineJobStatus(str, Enum):
    QUEUED = "QUEUED"
    LEASED = "LEASED"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"


class DataOrigin(str, Enum):
    LIVE_ENGINE = "LIVE_ENGINE"
    SEEDED_HISTORICAL_CACHE = "SEEDED_HISTORICAL_CACHE"
    RECORDED_TRACE = "RECORDED_TRACE"


class ReviewLabel(str, Enum):
    NEEDS_REVIEW = "NEEDS_REVIEW"
    KNOWN_HISTORICAL_FIX = "KNOWN_HISTORICAL_FIX"
    MATCH = "MATCH"


class SpendStatus(str, Enum):
    RESERVED = "RESERVED"
    SETTLED = "SETTLED"
    RELEASED = "RELEASED"
    UNKNOWN_TIMEOUT = "UNKNOWN_TIMEOUT"


class ClauseType(str, Enum):
    CONDITION = "condition"
    EXCEPTION = "exception"
    THRESHOLD = "threshold"
    CALCULATION = "calculation"
    DEFINITION = "definition"
    EXCLUSION = "exclusion"
    CROSS_REFERENCE = "cross_reference"
    EFFECTIVE_DATE = "effective_date"
    OUTPUT = "output"


class OutputVarType(str, Enum):
    BOOL = "bool"
    FLOAT = "float"
    INT = "int"
    ENUM = "enum"


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
        default=_json_default,
    )


def sha256_canonical(value: Any) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def validate_http_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"citation URL must use http:// or https:// with host: {url!r}")
    return url.strip()


def validate_ast_bounds(rule_ast: Any) -> tuple[int, int]:
    """Validate AST operator whitelist, depth, node count, and serialized byte limit.

    Returns (max_depth, node_count). Raises ValueError on violation.
    """

    if rule_ast is None:
        return (0, 0)
    raw_bytes = len(canonical_json(rule_ast).encode("utf-8"))
    if raw_bytes > MAX_RULE_JSON_BYTES:
        raise ValueError(f"rule AST exceeds {MAX_RULE_JSON_BYTES} JSON bytes ({raw_bytes})")

    max_depth = 0
    node_count = 0
    stack: list[tuple[Any, int]] = [(rule_ast, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_AST_DEPTH:
            raise ValueError(f"rule AST exceeds maximum nesting depth {MAX_AST_DEPTH}")
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise ValueError(f"rule AST exceeds maximum node count {MAX_AST_NODES}")
        if depth > max_depth:
            max_depth = depth

        if isinstance(node, list):
            if not node or not isinstance(node[0], str):
                raise ValueError("AST expression list must start with a string operator")
            op = node[0]
            if op not in ALLOWED_AST_OPERATORS:
                raise ValueError(f"unsupported AST operator {op!r}")
            for child in node[1:]:
                stack.append((child, depth + 1))
        elif isinstance(node, dict):
            raise ValueError("AST nodes cannot be JSON objects")
        elif node is not None and not isinstance(node, (bool, int, float, str)):
            raise ValueError(f"unsupported AST literal type {type(node).__name__}")
    return (max_depth, node_count)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SourceExcerpt(StrictModel):
    citation: str = Field(min_length=1, max_length=500)
    url: str = Field(min_length=1, max_length=2000)
    accessed: str = Field(min_length=4, max_length=40)
    text: str = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_http_url(value)


class OutputVariableSpec(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    entity: str = Field(min_length=1, max_length=64)
    type: OutputVarType
    definition: str = Field(min_length=1, max_length=1000)


class InputFieldSpec(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    entity: str = Field(min_length=1, max_length=64)
    type: str = Field(min_length=1, max_length=32)
    unit: str = Field(max_length=64)
    definition: str = Field(min_length=1, max_length=1000)


class ClauseSpec(StrictModel):
    id: str = Field(min_length=1, max_length=32)
    type: ClauseType
    quote: str = Field(min_length=1)
    fields: list[str] = Field(default_factory=list)


class OpenQuestion(StrictModel):
    id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(min_length=1, max_length=1000)
    default_assumption: str = Field(default="", max_length=500)
    resolved_value: Any = None
    affected_clause_ids: list[str] = Field(default_factory=list)


class UnmappedSentence(StrictModel):
    index: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=1000)


class CompilationPayload(StrictModel):
    abstain: bool = False
    abstain_reason: str = ""
    clauses: list[ClauseSpec] = Field(default_factory=list)
    rule: Any = None
    unmapped_sentences: list[UnmappedSentence] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _validate_ast(self) -> "CompilationPayload":
        if self.rule is not None:
            validate_ast_bounds(self.rule)
        return self


class RunCreateRequest(StrictModel):
    case_id: str | None = Field(default=None, max_length=64)
    rule_text: str = Field(min_length=1)
    sources: list[SourceExcerpt] = Field(min_length=1)
    output_variable: OutputVariableSpec
    input_fields: list[InputFieldSpec] = Field(min_length=1)
    jurisdiction: str = Field(min_length=2, max_length=16)
    period: str = Field(min_length=4, max_length=16)
    use_cached_preset: bool = False

    @field_validator("rule_text")
    @classmethod
    def _check_rule_text_size(cls, value: str) -> str:
        byte_len = len(value.encode("utf-8"))
        if byte_len > MAX_RULE_TEXT_BYTES:
            raise ValueError(f"rule_text exceeds {MAX_RULE_TEXT_BYTES} UTF-8 bytes ({byte_len})")
        return value


class RunResponse(StrictModel):
    id: str
    status: RunStatus
    case_id: str | None = None
    jurisdiction: str
    period: str
    active_compilation_id: str | None = None
    approved_hash: str | None = None
    total_cost_usd: Decimal = Decimal("0")
    data_origin: DataOrigin = DataOrigin.LIVE_ENGINE
    preset_disclosure: str | None = None
    created_at: str
    updated_at: str


class RevisionCreateRequest(StrictModel):
    base_compilation_id: str = Field(min_length=1)
    clauses: list[ClauseSpec] = Field(min_length=1)
    rule: Any
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _validate_ast(self) -> "RevisionCreateRequest":
        validate_ast_bounds(self.rule)
        return self


class ApprovalRequest(StrictModel):
    compilation_id: str = Field(min_length=1)
    approval_hash: str = Field(min_length=64, max_length=64)
    approved_clauses: list[ClauseSpec] = Field(min_length=1)
    question_answers: dict[str, Any] = Field(default_factory=dict)
    context_defaults: dict[str, Any]
    reviewer_label: str = Field(default="human_reviewer", min_length=1, max_length=120)

    @field_validator("context_defaults")
    @classmethod
    def _require_state_code(cls, value: dict[str, Any]) -> dict[str, Any]:
        state_code = value.get("state_code")
        if not isinstance(state_code, str) or len(state_code.strip()) < 2:
            raise ValueError("context_defaults must include a valid state_code")
        return value


class ExecuteRequest(StrictModel):
    approval_hash: str = Field(min_length=64, max_length=64)
    include_seeded_historical: bool = False


class HouseholdInputRow(StrictModel):
    id: str = Field(min_length=1, max_length=64)
    inputs: dict[str, Any]


class EngineJobRequest(StrictModel):
    run_id: str = Field(min_length=1)
    approval_hash: str = Field(min_length=64, max_length=64)
    engine_version: str
    period: str = Field(min_length=4, max_length=16)
    output_variable: OutputVariableSpec
    input_fields: list[InputFieldSpec]
    households: list[HouseholdInputRow] = Field(min_length=1, max_length=MAX_PRESET_HOUSEHOLDS)

    @field_validator("engine_version")
    @classmethod
    def _check_engine_version(cls, value: str) -> str:
        if value not in ALLOWED_ENGINE_VERSIONS:
            raise ValueError(f"engine_version {value!r} not in allowlist {sorted(ALLOWED_ENGINE_VERSIONS)}")
        return value


class EngineJobResponse(StrictModel):
    job_id: str
    status: EngineJobStatus
    engine_version: str
    progress_done: int = Field(ge=0)
    progress_total: int = Field(ge=0)
    results_count: int = Field(ge=0)
    error_text: str | None = None


class FindingRow(StrictModel):
    id: str
    pair_id: str
    changed_field: str
    left_inputs: dict[str, Any]
    right_inputs: dict[str, Any]
    expected_left: Any = None
    expected_right: Any = None
    engine_outputs: dict[str, Any]
    review_label: ReviewLabel
    data_origin: DataOrigin
    preset_disclosure: str | None = None
    clause_quote: str = ""


class ExportBundle(StrictModel):
    schema_version: str = CONTRACT_SCHEMA_VERSION
    run_id: str
    approval_hash: str = Field(min_length=64, max_length=64)
    case_id: str | None = None
    jurisdiction: str
    period: str
    output_variable: OutputVariableSpec
    sources: list[SourceExcerpt]
    approved_clauses: list[ClauseSpec]
    findings: list[FindingRow]
    data_origin: DataOrigin
    preset_disclosure: str | None = None
    exported_at: str


class UpstreamPackageOffer(StrictModel):
    name: str
    version: str
    license: str
    source_archive_url: str


class SourceOfferResponse(StrictModel):
    license: str = "AGPL-3.0-only"
    git_sha: str
    repo_archive_url: str
    dockerfile_url: str
    requirements_lock_url: str
    acknowledgments_url: str
    upstream_packages: list[UpstreamPackageOffer]


class ErrorResponse(StrictModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


def compute_sources_sha256(sources: list[SourceExcerpt | dict[str, Any]]) -> str:
    normalized = [
        src.model_dump(mode="json") if isinstance(src, BaseModel) else SourceExcerpt.model_validate(src).model_dump(mode="json")
        for src in sources
    ]
    return sha256_canonical(normalized)


def compute_request_hash(request: RunCreateRequest | dict[str, Any]) -> str:
    model = request if isinstance(request, RunCreateRequest) else RunCreateRequest.model_validate(request)
    return sha256_canonical(model.model_dump(mode="json"))


def compute_approval_hash(
    *,
    compilation_id: str,
    clauses: list[ClauseSpec | dict[str, Any]],
    rule_ast: Any,
    context_defaults: dict[str, Any],
    output_variable: OutputVariableSpec | dict[str, Any],
    period: str,
    jurisdiction: str,
    sources_sha256: str,
    schema_version: str = CONTRACT_SCHEMA_VERSION,
) -> str:
    """Compute canonical SHA-256 over the complete approved evaluation target.

    Changing any clause, rule AST, context default, output variable, period,
    jurisdiction, source excerpt, or schema version invalidates the hash.
    """

    state_code = context_defaults.get("state_code")
    if not isinstance(state_code, str) or len(state_code.strip()) < 2:
        raise ValueError("context_defaults must include state_code")
    validate_ast_bounds(rule_ast)
    norm_clauses = [
        c.model_dump(mode="json") if isinstance(c, BaseModel) else ClauseSpec.model_validate(c).model_dump(mode="json")
        for c in clauses
    ]
    norm_output = (
        output_variable.model_dump(mode="json")
        if isinstance(output_variable, BaseModel)
        else OutputVariableSpec.model_validate(output_variable).model_dump(mode="json")
    )
    payload = {
        "schema_version": schema_version,
        "compilation_id": compilation_id,
        "clauses": norm_clauses,
        "rule_ast": rule_ast,
        "context_defaults": context_defaults,
        "output_variable": norm_output,
        "period": period,
        "jurisdiction": jurisdiction,
        "sources_sha256": sources_sha256,
    }
    return sha256_canonical(payload)
