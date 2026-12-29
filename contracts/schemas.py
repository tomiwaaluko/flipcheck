"""Frozen shared Pydantic v2 contracts, bounds, and canonical hashing helpers.

All work packages (WP15-WP24) import from this module so API schemas,
database constraints, AST bounds, and approval hashes cannot drift.
"""

from __future__ import annotations

import json
import math
import unicodedata
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from typing import Annotated, Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

CONTRACT_SCHEMA_VERSION = "2026-12-22.v3"

ALLOWED_ENGINE_VERSIONS: frozenset[str] = frozenset({"2.239.23", "2.239.12"})
LIVE_ENGINE_VERSION = "2.239.23"

MAX_AST_DEPTH = 32
MAX_AST_NODES = 256
MAX_RULE_JSON_BYTES = 16_384
MAX_RULE_TEXT_BYTES = 25_600
MAX_REQUEST_BODY_BYTES = 262_144
MAX_JSON_DEPTH = 64
MAX_CUSTOM_HOUSEHOLDS = 100
MAX_PRESET_HOUSEHOLDS = 252
MAX_OPEN_QUESTIONS = 64
ENGINE_CHUNK_SIZE = 40

LEASE_TTL_SECONDS = 300
ENGINE_CHUNK_TIMEOUT_SECONDS = 240
MAX_ATTEMPTS = 3
MAX_QUEUED_JOBS = 5

MAX_OUTPUT_TOKENS = 8000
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
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def normalize_json(value: Any, depth: int = 0) -> Any:
    """Return JSON data in the one form that is stored and hashed.

    Whole numbers become integers and -0.0 becomes 0, so a rule hashes the same
    after a trip through JavaScript or JSONB. Text becomes Unicode NFC. Raises
    ValueError for data that PostgreSQL or the engine cannot hold. Objects that
    are not plain JSON are returned unchanged.
    """

    if depth > MAX_JSON_DEPTH:
        raise ValueError(f"JSON exceeds maximum nesting depth {MAX_JSON_DEPTH}")
    if isinstance(value, bytes):
        raise ValueError("bytes are not valid JSON data")
    if type(value) is str:
        if "\x00" in value or any("\ud800" <= char <= "\udfff" for char in value):
            raise ValueError("text must not contain NUL or unpaired surrogate characters")
        return unicodedata.normalize("NFC", value)
    if isinstance(value, Decimal):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if not value.is_finite() or not math.isfinite(number):
            raise ValueError("numbers must be finite and within float range")
        if value == value.to_integral_value() and abs(value) >= 2**53 and Decimal(str(number)) != value:
            raise ValueError("integers outside safe JSON precision are not supported")
        return int(number) if number.is_integer() and abs(number) < 2**53 else number
    if type(value) in (int, float):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if not math.isfinite(number):
            raise ValueError("numbers must be finite and within float range")
        if type(value) is int and abs(value) >= 2**53 and Decimal(value) != Decimal(str(number)):
            raise ValueError("integers outside safe JSON precision are not supported")
        return int(number) if number.is_integer() and abs(number) < 2**53 else number
    if isinstance(value, (list, tuple)):
        return [normalize_json(item, depth + 1) for item in value]
    if isinstance(value, dict):
        out = {normalize_json(key, depth + 1): normalize_json(item, depth + 1) for key, item in value.items()}
        if len(out) != len(value):
            raise ValueError("object keys must stay distinct after Unicode normalization")
        return out
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(
        normalize_json(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
        default=_json_default,
    )


def sha256_canonical(value: Any) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def validate_http_url(url: str) -> str:
    url = url.strip()
    try:
        parsed = urlparse(url)
        safe = (
            parsed.scheme.lower() in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.port != 0
            and "\\" not in url
            and not any(char.isspace() or ord(char) < 32 for char in url)
        )
    except ValueError:
        safe = False
    if not safe:
        raise ValueError("citation URL must use http:// or https:// with a host and no spaces or credentials")
    return url


def validate_ast_bounds(rule_ast: Any) -> tuple[int, int]:
    """Validate AST operator whitelist, depth, node count, and serialized byte limit.

    Returns (max_depth, node_count). Raises ValueError on violation.
    """

    if rule_ast is None:
        return (0, 0)
    if isinstance(rule_ast, str) and rule_ast.lstrip().startswith(("[", "{")):
        raise ValueError("rule AST must be a parsed expression, not an unparsed JSON string")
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

    raw_bytes = len(canonical_json(rule_ast).encode("utf-8"))
    if raw_bytes > MAX_RULE_JSON_BYTES:
        raise ValueError(f"rule AST exceeds {MAX_RULE_JSON_BYTES} JSON bytes ({raw_bytes})")
    return (max_depth, node_count)


def _check_rule(rule: Any) -> Any:
    validate_ast_bounds(rule)
    return rule


def _require_rule(rule: Any) -> Any:
    if rule is None:
        raise ValueError("a rule is required for approval")
    return rule


def _limit_rule_text(text: str) -> str:
    size = len(text.encode("utf-8"))
    if size > MAX_RULE_TEXT_BYTES:
        raise ValueError(f"text exceeds {MAX_RULE_TEXT_BYTES} UTF-8 bytes ({size})")
    return text


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True)

    @field_validator("*", mode="before")
    @classmethod
    def _normalize(cls, value: Any, info: ValidationInfo) -> Any:
        if isinstance(value, Decimal) and info.field_name:
            field_info = cls.model_fields.get(info.field_name)
            if field_info is not None and field_info.annotation is Decimal:
                if not value.is_finite():
                    raise ValueError("numbers must be finite")
                return value
        return normalize_json(value)


def _no_duplicate_stripped_keys(value: Any) -> Any:
    if isinstance(value, dict):
        seen: set[Any] = set()
        for key in value:
            norm_key = key.strip() if isinstance(key, str) else key
            if norm_key in seen:
                raise ValueError(f"duplicate key after whitespace stripping: {norm_key!r}")
            seen.add(norm_key)
    return value


def _limit_map_properties(value: dict[Any, Any]) -> dict[Any, Any]:
    if len(value) > 64:
        raise ValueError("mapping must have at most 64 entries")
    return value


def _limit_payload_bytes(payload: dict[str, Any]) -> dict[str, Any]:
    size = len(canonical_json(payload).encode("utf-8"))
    if size > MAX_RULE_JSON_BYTES:
        raise ValueError(f"event payload exceeds {MAX_RULE_JSON_BYTES} JSON bytes ({size})")
    return payload


Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
StateCode = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{2}$")]
Period = Annotated[str, StringConstraints(pattern=r"^(19|20)[0-9]{2}(-(0[1-9]|1[0-2]))?$")]
Name = Annotated[str, StringConstraints(min_length=1, max_length=128)]
RuleText = Annotated[str, StringConstraints(min_length=1), AfterValidator(_limit_rule_text)]
RuleAst = Annotated[Any, AfterValidator(_check_rule)]
Scalar = Annotated[bool | int | float | Annotated[str, StringConstraints(max_length=500)] | None, AfterValidator(normalize_json)]
ScalarMap = Annotated[
    dict[Name, Scalar],
    BeforeValidator(_no_duplicate_stripped_keys),
    AfterValidator(_limit_map_properties),
    Field(json_schema_extra={"maxProperties": 64}),
]


def _check_context_defaults(value: dict[str, Any]) -> dict[str, Any]:
    state_code = value.get("state_code")
    code = state_code.upper() if isinstance(state_code, str) else ""
    if not (len(code) == 2 and code.isascii() and code.isalpha()):
        raise ValueError("context_defaults must include a two-letter state_code")
    return {**value, "state_code": code}


ContextDefaults = Annotated[ScalarMap, AfterValidator(_check_context_defaults)]


class SourceExcerpt(StrictModel):
    citation: str = Field(min_length=1, max_length=500)
    url: str = Field(min_length=1, max_length=2000)
    accessed: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    text: RuleText

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_http_url(value)


def _limit_sources(sources: list[SourceExcerpt]) -> list[SourceExcerpt]:
    _limit_rule_text("".join(source.text for source in sources))
    return sources


SourceList = Annotated[list[SourceExcerpt], Field(min_length=1, max_length=20), AfterValidator(_limit_sources)]


class OutputVariableSpec(StrictModel):
    name: Name
    entity: str = Field(min_length=1, max_length=64)
    type: OutputVarType
    definition: str = Field(min_length=1, max_length=1000)


class InputFieldSpec(StrictModel):
    name: Name
    entity: str = Field(min_length=1, max_length=64)
    type: str = Field(min_length=1, max_length=32)
    unit: str = Field(max_length=64)
    definition: str = Field(min_length=1, max_length=1000)


InputFieldList = Annotated[list[InputFieldSpec], Field(min_length=1, max_length=64)]


class ClauseSpec(StrictModel):
    id: str = Field(min_length=1, max_length=32)
    type: ClauseType
    quote: str = Field(min_length=1, max_length=4000)
    fields: list[Name] = Field(default_factory=list, max_length=64)


ClauseList = Annotated[list[ClauseSpec], Field(max_length=64)]


class OpenQuestion(StrictModel):
    """A decision the text leaves open. The person's answer goes in resolved_value."""

    id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(min_length=1, max_length=1000)
    default_assumption: str = Field(default="", max_length=500)
    resolved_value: Scalar = None
    affected_clause_ids: list[Name] = Field(default_factory=list, max_length=64)


OpenQuestionList = Annotated[list[OpenQuestion], Field(max_length=MAX_OPEN_QUESTIONS)]


class UnmappedSentence(StrictModel):
    index: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=1000)


UnmappedList = Annotated[list[UnmappedSentence], Field(max_length=1000)]


class CompilationPayload(StrictModel):
    """What the model returns. It is stored and served as CompilationResponse."""

    abstain: bool = False
    abstain_reason: str = Field(default="", max_length=4000)
    clauses: ClauseList = Field(default_factory=list)
    rule: RuleAst = None
    unmapped_sentences: UnmappedList = Field(default_factory=list)
    open_questions: OpenQuestionList = Field(default_factory=list)
    notes: str = Field(default="", max_length=4000)


class CompilationResponse(StrictModel):
    id: UUID
    run_id: UUID
    revision: int = Field(ge=1)
    source_origin: SourceOrigin
    abstain: bool = False
    abstain_reason: str = Field(default="", max_length=4000)
    clauses: ClauseList
    rule: RuleAst
    open_questions: OpenQuestionList
    unmapped_sentences: UnmappedList
    notes: str = Field(default="", max_length=4000)
    checker_valid: bool
    checker_warnings: list[Annotated[str, StringConstraints(max_length=1000)]] = Field(default_factory=list, max_length=100)
    created_at: str


class RunCreateRequest(StrictModel):
    case_id: str | None = Field(default=None, max_length=64)
    rule_text: RuleText
    sources: SourceList
    output_variable: OutputVariableSpec
    input_fields: InputFieldList
    jurisdiction: StateCode
    period: Period
    use_cached_preset: bool = False


class RunResponse(StrictModel):
    id: UUID
    status: RunStatus
    case_id: str | None = None
    jurisdiction: str
    period: str
    active_compilation_id: UUID | None = None
    approved_hash: Sha256Hex | None = None
    total_cost_usd: Decimal = Field(default=Decimal("0"), ge=0)
    data_origin: DataOrigin = DataOrigin.LIVE_ENGINE
    preset_disclosure: str | None = None
    created_at: str
    updated_at: str


class RunStepEvent(StrictModel):
    """The JSON in each `data:` line of the event stream; `id:` is step_index."""

    step_index: int = Field(ge=0)
    step_type: StepType
    status: StepStatus
    model_id: str | None = None
    provider: str | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: Decimal = Decimal("0")
    latency_ms: int = Field(default=0, ge=0)
    payload: Annotated[
        dict[Name, Any],
        BeforeValidator(_no_duplicate_stripped_keys),
        AfterValidator(_limit_map_properties),
        AfterValidator(_limit_payload_bytes),
        Field(default_factory=dict, json_schema_extra={"maxProperties": 64}),
    ]
    error_text: str | None = None
    created_at: str


class PresetResponse(StrictModel):
    case_id: str
    title: str
    disclosure: str | None = None
    request: RunCreateRequest


class EngineVariablesResponse(StrictModel):
    """The supported variables, with entity and type read from the engine itself."""

    engine_version: str
    output_variables: list[OutputVariableSpec]
    input_fields: list[InputFieldSpec]


class RevisionCreateRequest(StrictModel):
    base_compilation_id: UUID
    clauses: Annotated[ClauseList, Field(min_length=1)]
    rule: RuleAst
    open_questions: OpenQuestionList = Field(default_factory=list)


class ApprovalPreviewRequest(StrictModel):
    compilation_id: UUID
    context_defaults: ContextDefaults


class ApprovalTarget(StrictModel):
    """Everything a person approves. The approval hash covers all of it and nothing else."""

    schema_version: str = CONTRACT_SCHEMA_VERSION
    compilation_id: UUID
    clauses: Annotated[ClauseList, Field(min_length=1)]
    rule: Annotated[RuleAst, AfterValidator(_require_rule)]
    open_questions: OpenQuestionList
    context_defaults: ContextDefaults
    output_variable: OutputVariableSpec
    input_fields: InputFieldList
    rule_text: RuleText
    sources: SourceList
    period: Period
    jurisdiction: StateCode


class ApprovalPreviewResponse(StrictModel):
    """The browser shows target and sends approval_hash back unchanged."""

    approval_hash: Sha256Hex
    target: ApprovalTarget


class ApprovalRequest(StrictModel):
    compilation_id: UUID
    approval_hash: Sha256Hex
    context_defaults: ContextDefaults
    reviewer_label: str = Field(default="human_reviewer", min_length=1, max_length=120)


class ExecuteRequest(StrictModel):
    approval_hash: Sha256Hex
    include_seeded_historical: bool = False


class HouseholdInputRow(StrictModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True, frozen=True)

    id: str = Field(min_length=1, max_length=64)
    inputs: ScalarMap


class EngineJobRequest(StrictModel):
    """Built by the server for the engine worker; is_preset is never taken from a request."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True, frozen=True)

    run_id: UUID
    approval_hash: Sha256Hex
    engine_version: str
    period: Period
    output_variable: OutputVariableSpec
    input_fields: InputFieldList
    is_preset: bool = False
    households: tuple[HouseholdInputRow, ...] = Field(min_length=1, max_length=MAX_PRESET_HOUSEHOLDS)

    @field_validator("engine_version")
    @classmethod
    def _check_engine_version(cls, value: str) -> str:
        if value != LIVE_ENGINE_VERSION:
            raise ValueError(f"engine jobs run only {LIVE_ENGINE_VERSION}")
        return value

    @model_validator(mode="after")
    def _check_household_limit(self) -> "EngineJobRequest":
        if len(self.households) > MAX_CUSTOM_HOUSEHOLDS and not self.is_preset:
            raise ValueError(f"custom runs are limited to {MAX_CUSTOM_HOUSEHOLDS} households")
        return self


class EngineJobResponse(StrictModel):
    job_id: UUID
    status: EngineJobStatus
    engine_version: str
    queue_position: int | None = Field(default=None, ge=0)
    attempt: int = Field(ge=0, le=MAX_ATTEMPTS)
    heartbeat_at: str | None = None
    progress_done: int = Field(ge=0)
    progress_total: int = Field(ge=0)
    results_count: int = Field(ge=0)
    error_text: str | None = None


class FindingRow(StrictModel):
    id: UUID
    pair_id: str
    changed_field: str
    left_inputs: ScalarMap
    right_inputs: ScalarMap
    expected_left: Scalar = None
    expected_right: Scalar = None
    engine_outputs: dict[str, Any]
    review_label: ReviewLabel
    data_origin: DataOrigin
    preset_disclosure: str | None = None
    clause_quote: str = ""

    @model_validator(mode="after")
    def _require_disclosure(self) -> "FindingRow":
        if self.review_label is ReviewLabel.KNOWN_HISTORICAL_FIX and not self.preset_disclosure:
            raise ValueError("KNOWN_HISTORICAL_FIX findings need a preset_disclosure")
        return self


class ExportBundle(StrictModel):
    """Self-checking: approval_hash must match target, so a reader can verify the approval."""

    run_id: UUID
    approval_hash: Sha256Hex
    target: ApprovalTarget
    case_id: str | None = None
    engine_versions: list[str] = Field(min_length=1)
    findings: list[FindingRow]
    data_origin: DataOrigin
    preset_disclosure: str | None = None
    exported_at: str

    @field_validator("engine_versions")
    @classmethod
    def _check_engine_versions(cls, value: list[str]) -> list[str]:
        if not set(value) <= ALLOWED_ENGINE_VERSIONS:
            raise ValueError(f"engine_versions must be in {sorted(ALLOWED_ENGINE_VERSIONS)}")
        return value

    @model_validator(mode="after")
    def _check_approval_hash(self) -> "ExportBundle":
        if compute_approval_hash(self.target) != self.approval_hash:
            raise ValueError("approval_hash does not match target")
        return self

    @model_validator(mode="after")
    def _check_preset_disclosure(self) -> "ExportBundle":
        if any(f.review_label is ReviewLabel.KNOWN_HISTORICAL_FIX for f in self.findings) and not self.preset_disclosure:
            raise ValueError("KNOWN_HISTORICAL_FIX export bundles require a preset_disclosure")
        return self


class HouseholdVersionSummary(StrictModel):
    engine_version: str
    role: Literal["current", "saved_older"]
    households_compared: int = Field(ge=0)
    households_differing: int = Field(ge=0)

    @field_validator("engine_version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if value not in ALLOWED_ENGINE_VERSIONS:
            raise ValueError(f"engine_version must be in {sorted(ALLOWED_ENGINE_VERSIONS)}")
        return value


class HouseholdSummaryResponse(StrictModel):
    run_id: UUID
    households_tested: int = Field(ge=0)
    versions: list[HouseholdVersionSummary]


class SuggestedPresetRevision(StrictModel):
    note: str
    approval_text: str
    rule: RuleAst


class PresetExtrasResponse(StrictModel):
    case_id: str
    disclosure: str
    has_saved_older_results: bool
    older_engine_version: str | None = None
    suggested_revision: SuggestedPresetRevision | None = None

    @field_validator("older_engine_version")
    @classmethod
    def _check_older_version(cls, value: str | None) -> str | None:
        if value is not None and value not in ALLOWED_ENGINE_VERSIONS:
            raise ValueError(f"older_engine_version must be in {sorted(ALLOWED_ENGINE_VERSIONS)}")
        return value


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


def compute_request_hash(request: RunCreateRequest | dict[str, Any]) -> str:
    return sha256_canonical(RunCreateRequest.model_validate(request))


def compute_approval_hash(target: ApprovalTarget | dict[str, Any]) -> str:
    """Hash the complete approval target. Only the server calls this.

    /approval-preview, /approve and /execute each rebuild the target from stored
    rows, so a changed row, rule or schema version gives a different hash.
    """

    return sha256_canonical(ApprovalTarget.model_validate(target))


def compute_household_fingerprint(
    inputs: dict[str, Any], input_fields: list[InputFieldSpec | dict[str, Any]]
) -> str:
    """Hash a household as the engine sees it: each value with its declared entity.

    Without the entity, a request that declares a field on the wrong entity would
    share cached results with a correct one.
    """

    entities: dict[str, str] = {}
    for field in map(InputFieldSpec.model_validate, input_fields):
        if field.name in entities:
            raise ValueError(f"duplicate input_fields entry: {field.name}")
        entities[field.name] = field.entity
    undeclared = sorted(set(inputs) - set(entities))
    if undeclared:
        raise ValueError(f"inputs not declared in input_fields: {undeclared}")
    return sha256_canonical({name: [entities[name], value] for name, value in inputs.items()})


def check_declared_fields(request: RunCreateRequest, engine: EngineVariablesResponse) -> None:
    """Raise ValueError when a declared variable does not match the engine's own metadata."""

    for declared, supported, check_duplicates in (
        ([request.output_variable], engine.output_variables, False),
        (request.input_fields, engine.input_fields, True),
    ):
        known = {variable.name: (variable.entity, variable.type, getattr(variable, "unit", None)) for variable in supported}
        seen: set[str] = set()
        for variable in declared:
            if check_duplicates and variable.name in seen:
                raise ValueError(f"duplicate input field {variable.name}")
            seen.add(variable.name)
            if known.get(variable.name) != (variable.entity, variable.type, getattr(variable, "unit", None)):
                raise ValueError(f"{variable.name} is unsupported or declared with the wrong entity, type, or unit")
