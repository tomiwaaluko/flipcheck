"""Durable PostgreSQL workflow orchestration for Flipcheck runs."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable
from urllib.parse import urlparse
from uuid import UUID

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from contracts.schemas import (
    ApprovalPreviewRequest,
    ApprovalPreviewResponse,
    ApprovalRequest,
    ApprovalTarget,
    CONTRACT_SCHEMA_VERSION,
    ClauseSpec,
    CompilationPayload,
    CompilationResponse,
    DataOrigin,
    EngineJobResponse,
    EngineJobStatus,
    ExecuteRequest,
    ExportBundle,
    FindingRow,
    HouseholdSummaryResponse,
    HouseholdVersionSummary,
    InputFieldSpec,
    LEASE_TTL_SECONDS,
    LIVE_ENGINE_VERSION,
    MAX_OPEN_QUESTIONS,
    MAX_QUEUED_JOBS,
    MAX_RULE_JSON_BYTES,
    OpenQuestion,
    OutputVariableSpec,
    PresetResponse,
    ReviewLabel,
    RevisionCreateRequest,
    RunCreateRequest,
    RunResponse,
    RunStatus,
    RunStepEvent,
    SourceExcerpt,
    SourceOrigin,
    StepStatus,
    StepType,
    UnmappedSentence,
    canonical_json,
    check_declared_fields,
    compute_approval_hash,
    compute_household_fingerprint,
    compute_request_hash,
    normalize_json,
    sha256_canonical,
)
from flipcheck_core.boundary import SUPPORTED_EVALUATION_STATES, find_undecided_null_branches, has_state_alias
from flipcheck_core.scorer import canonical_output_value, values_match
from flipcheck_api.db import Database, append_run_step
from flipcheck_api.errors import ApiError, LeaseLostError, SpendCapExceededError
from flipcheck_api.exporter import build_export_zip, validate_bundle_payload
from flipcheck_api.model_router import ModelRouter
from flipcheck_api.ports import (
    CorePort,
    EngineVariablesPort,
    PresetPort,
    invoke_compile_expression,
    invoke_generate_households,
    is_compile_error,
)

logger = logging.getLogger("flipcheck.workflow")

EXECUTE_QUEUE_LOCK_ID = 741_903
LOOPBACK_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "metadata.google.internal"})
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
HISTORICAL_ENGINE_VERSION = "2.239.12"
EVIDENCE_SNAPSHOT_KEY = "evidence_snapshot"
_EVIDENCE_SNAPSHOT_FORMAT = 1
_CACHED_PRESET_MISS = "CACHED_PRESET_MISS"
_CACHED_PRESET_MISS_MESSAGE = "No exact recorded example is available for this request."


def _validate_evaluation_scope(
    input_fields: list[InputFieldSpec], output_name: str, state_code: str, *, allow_federal_jurisdiction: bool = False
) -> None:
    seen_fields: set[str] = set()
    for field in input_fields:
        if field.name in seen_fields:
            raise ApiError(422, "VALIDATION_ERROR", "Declare each input field only once.", {"reason": "DUPLICATE_FIELD"})
        seen_fields.add(field.name)
    if output_name in seen_fields:
        raise ApiError(422, "VALIDATION_ERROR", "The output variable cannot also be an input.", {"reason": "OUTPUT_IS_INPUT"})
    if has_state_alias(seen_fields):
        raise ApiError(422, "VALIDATION_ERROR", "Use state_code as the only state input.", {"reason": "STATE_INVALID"})
    if "state_code" not in seen_fields:
        raise ApiError(422, "VALIDATION_ERROR", "Declare state_code as an input.", {"reason": "STATE_REQUIRED"})
    is_federal_jurisdiction = allow_federal_jurisdiction and state_code == "US"
    if state_code not in SUPPORTED_EVALUATION_STATES and not is_federal_jurisdiction:
        raise ApiError(422, "VALIDATION_ERROR", "Choose a supported evaluation state_code.", {"reason": "STATE_INVALID"})
    state_field = next(field for field in input_fields if field.name == "state_code")
    if (state_field.entity, state_field.type, state_field.unit) != ("household", "enum", "none"):
        raise ApiError(
            422, "VALIDATION_ERROR", "Declare state_code as a household enum with no unit.", {"reason": "STATE_INVALID"}
        )


class SlidingWindowRateLimiter:
    """Bounded-memory sliding-window per-IP rate limiter (used for /runs, /revisions, /execute)."""

    def __init__(
        self,
        *,
        max_requests: int,
        window_seconds: int = 3600,
        enabled: bool = True,
        max_keys: int = 10_000,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.enabled = enabled
        self.max_keys = max(1, max_keys)
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _evict_if_needed(self, cutoff: float, incoming_key: str) -> None:
        if len(self._hits) < self.max_keys or incoming_key in self._hits:
            return
        # First drop keys whose hits have completely expired.
        expired_keys: list[str] = []
        for k, dq in self._hits.items():
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                expired_keys.append(k)
        for k in expired_keys:
            del self._hits[k]
        # If still at capacity, evict least-recently-used keys.
        while len(self._hits) >= self.max_keys:
            self._hits.popitem(last=False)

    def check_and_record(self, key: str) -> None:
        if not self.enabled or self.max_requests <= 0:
            return
        now = time.monotonic()
        cutoff = now - self.window_seconds
        self._evict_if_needed(cutoff, key)
        bucket = self._hits.get(key)
        if bucket is None:
            bucket = deque()
            self._hits[key] = bucket
        else:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            self._hits.move_to_end(key)
        if len(bucket) >= self.max_requests:
            retry_after = max(1, math.ceil(self.window_seconds - (now - bucket[0])))
            raise ApiError(
                429,
                "RATE_OR_QUEUE_LIMIT",
                f"Rate limit exceeded: max {self.max_requests} requests per {self.window_seconds}s.",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _loads_if_str(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _bounded_step_payload(payload: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(payload, ensure_ascii=True, default=str)
    if len(raw.encode("utf-8")) <= MAX_RULE_JSON_BYTES:
        return payload
    return {"truncated": True, "summary": raw[:2000]}


def _parse_noncanonical_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Parse legacy/non-canonical IPv4 literals (decimal int, hex, octal, shorthand dotted)."""
    if not host or any(ch not in "0123456789abcdefABCDEFxX." for ch in host):
        return None
    parts = host.split(".")
    if not 1 <= len(parts) <= 4 or any(not p for p in parts):
        return None
    parsed: list[int] = []
    for part in parts:
        try:
            if part.lower().startswith("0x"):
                val = int(part, 16)
            elif part.startswith("0") and len(part) > 1:
                val = int(part, 8)
            else:
                val = int(part, 10)
        except ValueError:
            return None
        if val < 0:
            return None
        parsed.append(val)
    if len(parsed) == 1:
        num = parsed[0]
        if num > 0xFFFFFFFF:
            return None
    else:
        if any(p > 0xFF for p in parsed[:-1]):
            return None
        last = parsed[-1]
        max_last = (1 << (8 * (5 - len(parsed)))) - 1
        if last > max_last:
            return None
        num = 0
        for p in parsed[:-1]:
            num = (num << 8) | p
        shift = 8 * (5 - len(parsed))
        num = (num << shift) | last
    return ipaddress.IPv4Address(num)


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_disallowed_ip(ip.ipv4_mapped):
            return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return True
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_citation_urls(sources: list[SourceExcerpt], *, strict_https: bool) -> None:
    """Enforce https:// and block loopback/private/CGNAT/metadata URLs in production (N8)."""
    if not strict_https:
        return
    for src in sources:
        parsed = urlparse(src.url)
        if parsed.scheme.lower() != "https":
            raise ApiError(
                422,
                "VALIDATION_ERROR",
                "Citation URLs must use https:// in production.",
                {"url": src.url},
            )
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host or host in LOOPBACK_HOSTNAMES or host.endswith(".localhost"):
            raise ApiError(
                422,
                "VALIDATION_ERROR",
                "Citation URL host is not allowed (loopback/internal hostname).",
                {"host": host},
            )
        try:
            ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
        except ValueError:
            ip = _parse_noncanonical_ipv4(host)
        if ip is not None and _is_disallowed_ip(ip):
            raise ApiError(
                422,
                "VALIDATION_ERROR",
                "Citation URL IP address is not allowed (private/loopback/CGNAT/link-local).",
                {"host": host},
            )


def row_to_run_response(row: dict[str, Any]) -> RunResponse:
    return RunResponse(
        id=row["id"],
        status=RunStatus(row["status"]),
        case_id=row["case_id"],
        jurisdiction=row["jurisdiction"],
        period=row["period"],
        active_compilation_id=row["active_compilation_id"],
        approved_hash=row["approved_hash"],
        total_cost_usd=Decimal(str(row["total_cost_usd"])),
        data_origin=DataOrigin(row["data_origin"]),
        preset_disclosure=row["preset_disclosure"],
        created_at=_iso(row["created_at"]),
        updated_at=_iso(row["updated_at"]),
    )


def row_to_compilation_response(row: dict[str, Any]) -> CompilationResponse:
    return CompilationResponse(
        id=row["id"],
        run_id=row["run_id"],
        revision=row["revision"],
        source_origin=SourceOrigin(row["source_origin"]),
        abstain=bool(row["abstain"]),
        abstain_reason=row["abstain_reason"] or "",
        clauses=[ClauseSpec.model_validate(c) for c in _loads_if_str(row["clauses_json"])],
        rule=row["rule_ast_json"],
        open_questions=[OpenQuestion.model_validate(q) for q in _loads_if_str(row["open_questions_json"])],
        unmapped_sentences=[UnmappedSentence.model_validate(u) for u in _loads_if_str(row["unmapped_json"])],
        notes=row["notes"] or "",
        checker_valid=bool(row["checker_valid"]),
        checker_warnings=list(_loads_if_str(row["checker_warnings_json"])),
        created_at=_iso(row["created_at"]),
    )


def row_to_step_event(row: dict[str, Any]) -> RunStepEvent:
    payload = _loads_if_str(row["payload_json"]) or {}
    return RunStepEvent(
        step_index=row["step_index"],
        step_type=StepType(row["step_type"]),
        status=StepStatus(row["status"]),
        model_id=row["model_id"],
        provider=row["provider"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        cost_usd=Decimal(str(row["cost_usd"])),
        latency_ms=row["latency_ms"],
        payload={key: value for key, value in payload.items() if key != EVIDENCE_SNAPSHOT_KEY},
        error_text=row["error_text"],
        created_at=_iso(row["created_at"]),
    )


def _evidence_digest(
    run_id: UUID, approval_hash: str, fingerprints: list[str], values: dict[str, list[Any]]
) -> str:
    return sha256_canonical([_EVIDENCE_SNAPSHOT_FORMAT, str(run_id), approval_hash, fingerprints, values])


def build_evidence_snapshot(
    run_id: UUID, approval_hash: str, fingerprints: list[str], values: dict[str, list[Any]]
) -> dict[str, Any]:
    """Record what one engine job observed: per version, values aligned to fingerprints, null when missing or rejected."""
    return {
        "format": _EVIDENCE_SNAPSHOT_FORMAT,
        "fingerprints": fingerprints,
        "values": values,
        "digest": _evidence_digest(run_id, approval_hash, fingerprints, values),
    }


def _evidence_unverifiable(run_id: UUID) -> ApiError:
    return ApiError(
        404,
        "NOT_FOUND",
        f"Run {run_id} has no verifiable record of its engine results, so its summary and export are unavailable.",
        details={"reason": "EVIDENCE_UNVERIFIABLE"},
    )


def _read_evidence_snapshot(
    snapshot: Any, *, run_id: UUID, approval_hash: str, fingerprints: list[str], versions: list[str]
) -> dict[str, list[Any]]:
    """Return the recorded values per version, or refuse unless the snapshot is intact and matches these households."""
    if (
        isinstance(snapshot, dict)
        and snapshot.keys() == {"format", "fingerprints", "values", "digest"}
        and type(snapshot["format"]) is int
        and snapshot["format"] == _EVIDENCE_SNAPSHOT_FORMAT
        and snapshot["fingerprints"] == fingerprints
        and isinstance(snapshot["values"], dict)
        and snapshot["values"].keys() == set(versions)
        and all(
            isinstance(column, list)
            and len(column) == len(fingerprints)
            and all(value is None or isinstance(value, (bool, int, float, str)) for value in column)
            for column in snapshot["values"].values()
        )
    ):
        try:
            values = normalize_json(snapshot["values"])
        except ValueError:
            raise _evidence_unverifiable(run_id) from None
        if snapshot["digest"] == _evidence_digest(run_id, approval_hash, fingerprints, values):
            return values
    raise _evidence_unverifiable(run_id)


def _findings_match_evidence(
    findings: list[FindingRow], households: list[dict[str, Any]], preset_disclosure: str | None
) -> bool:
    """Check that findings agree with the approved rule and recorded answers, and cover every current difference."""
    results_by_inputs = {
        canonical_json(household["inputs"]): {result["engine_version"]: result for result in household["results"]}
        for household in households
    }
    compared: set[str] = set()
    uncovered: set[str] = set()
    for key, results in results_by_inputs.items():
        current = results[LIVE_ENGINE_VERSION]
        if current["expected_answer"] is not None and current["engine_answer"] is not None:
            compared.add(key)
        if current["differs"]:
            uncovered.add(key)
    if compared and not findings:
        return False

    for finding in findings:
        outputs = finding.engine_outputs
        if any(not isinstance(sides, dict) or sides.keys() != {"left", "right"} for sides in outputs.values()):
            return False
        differs = {LIVE_ENGINE_VERSION: False, HISTORICAL_ENGINE_VERSION: False}
        for side, inputs, expected in (
            ("left", finding.left_inputs, finding.expected_left),
            ("right", finding.right_inputs, finding.expected_right),
        ):
            key = canonical_json(inputs)
            if key not in compared or not outputs.keys() <= results_by_inputs[key].keys():
                return False
            uncovered.discard(key)
            for version, result in results_by_inputs[key].items():
                reported = outputs[version][side] if version in outputs else None
                if canonical_json([expected, reported]) != canonical_json(
                    [result["expected_answer"], result["engine_answer"]]
                ):
                    return False
                differs[version] |= result["differs"]
        label = ReviewLabel.MATCH
        if differs[LIVE_ENGINE_VERSION]:
            label = ReviewLabel.NEEDS_REVIEW
        elif differs[HISTORICAL_ENGINE_VERSION] and preset_disclosure:
            label = ReviewLabel.KNOWN_HISTORICAL_FIX
        if finding.review_label is not label:
            return False
    return not uncovered


def build_approval_target_from_rows(
    run_row: dict[str, Any],
    comp_row: dict[str, Any],
    context_defaults: dict[str, Any],
) -> ApprovalTarget:
    return ApprovalTarget(
        schema_version=CONTRACT_SCHEMA_VERSION,
        compilation_id=comp_row["id"],
        clauses=[ClauseSpec.model_validate(c) for c in _loads_if_str(comp_row["clauses_json"])],
        rule=comp_row["rule_ast_json"],
        open_questions=[OpenQuestion.model_validate(q) for q in _loads_if_str(comp_row["open_questions_json"])],
        context_defaults=context_defaults,
        output_variable=OutputVariableSpec.model_validate(_loads_if_str(run_row["output_var_json"])),
        input_fields=[InputFieldSpec.model_validate(f) for f in _loads_if_str(run_row["input_fields_json"])],
        rule_text=run_row["rule_text"],
        sources=[SourceExcerpt.model_validate(s) for s in _loads_if_str(run_row["sources_json"])],
        period=run_row["period"],
        jurisdiction=run_row["jurisdiction"],
    )


class WorkflowService:
    """Implements the Flipcheck durable Postgres state machine and HTTP operations."""

    def __init__(
        self,
        db: Database,
        *,
        model_router: ModelRouter,
        core: CorePort,
        presets: PresetPort,
        engine_variables: EngineVariablesPort,
        instance_id: str | None = None,
        strict_https_citations: bool = True,
        run_rate_limiter: SlidingWindowRateLimiter | None = None,
        revision_rate_limiter: SlidingWindowRateLimiter | None = None,
        execute_rate_limiter: SlidingWindowRateLimiter | None = None,
        export_rate_limiter: SlidingWindowRateLimiter | None = None,
        on_job_queued: Callable[[], None] | None = None,
        on_draft_started: Callable[[], None] | None = None,
    ) -> None:
        self.db = db
        self.model_router = model_router
        self.core = core
        self.presets = presets
        self.engine_variables = engine_variables
        self.instance_id = instance_id or f"api-{uuid.uuid4().hex[:12]}"
        self.strict_https_citations = strict_https_citations
        self.run_rate_limiter = run_rate_limiter or SlidingWindowRateLimiter(max_requests=3, window_seconds=3600, enabled=True)
        self.revision_rate_limiter = revision_rate_limiter or SlidingWindowRateLimiter(max_requests=30, window_seconds=60, enabled=True)
        self.execute_rate_limiter = execute_rate_limiter or SlidingWindowRateLimiter(max_requests=5, window_seconds=3600, enabled=True)
        self.export_rate_limiter = export_rate_limiter or SlidingWindowRateLimiter(max_requests=30, window_seconds=60, enabled=True)
        self.on_job_queued = on_job_queued
        self.on_draft_started = on_draft_started
        self._completed_evidence_cache: OrderedDict[UUID, tuple[ExportBundle, HouseholdSummaryResponse, dict[str, Any], bytes]] = OrderedDict()
        self._evidence_cache_max_entries = 128

    def _run_checker(
        self,
        payload: CompilationPayload,
        sources: list[SourceExcerpt],
        target_or_req: Any,
    ) -> tuple[list[UnmappedSentence], bool, list[str]]:
        warnings: list[str] = []
        checker_valid = True
        unmapped: list[UnmappedSentence] = []
        try:
            if hasattr(self.core, "validate_compilation"):
                result = self.core.validate_compilation(
                    payload,
                    sources,
                    target_or_req.input_fields,
                    target_or_req.output_variable.type,
                )
                unmapped = list(result.get("unmapped_sentences") or [])
                checker_valid = bool(result.get("valid", True))
                warnings.extend(str(e)[:300] for e in (result.get("errors") or []))
                warnings.extend(str(w)[:300] for w in (result.get("warnings") or []))
            else:
                unmapped = list(self.core.check_compilation(payload, sources))
                if payload.abstain:
                    if not payload.abstain_reason.strip():
                        warnings.append("abstain is true without a reason")
                elif payload.rule is None:
                    checker_valid = False
                    warnings.append("rule is null and requires human completion")
                else:
                    invoke_compile_expression(self.core, payload.rule, target_or_req)
        except Exception as exc:
            checker_valid = False
            prefix = "compile error" if is_compile_error(exc, self.core) else "checker error"
            warnings.append(f"{prefix}: {str(exc)[:300]}")

        if payload.rule is not None:
            null_branch_count = len(find_undecided_null_branches(payload.rule))
            if null_branch_count:
                warnings.append(f"{null_branch_count} undecided null branch(es) remain in the compiled rule")

        unresolved_count = sum(1 for q in payload.open_questions if q.resolved_value is None)
        if unresolved_count:
            warnings.append(f"{unresolved_count} open question(s) await human resolution")

        if unmapped:
            warnings.append(f"{len(unmapped)} unmapped sentence(s) flagged for human review")

        return unmapped, checker_valid, warnings[:100]

    async def _validate_run_target(self, request: RunCreateRequest, *, is_cached_preset: bool = False) -> None:
        validate_citation_urls(request.sources, strict_https=self.strict_https_citations)
        # Federal drafts defer choosing an evaluation state until approval.
        _validate_evaluation_scope(
            request.input_fields, request.output_variable.name, request.jurisdiction, allow_federal_jurisdiction=True
        )
        if is_cached_preset:
            return

        try:
            engine_vars = await asyncio.to_thread(self.engine_variables.get_engine_variables)
        except Exception as exc:
            if not is_cached_preset:
                raise ApiError(
                    503,
                    "ENGINE_UNAVAILABLE",
                    "Engine variable metadata is unavailable; cannot validate custom run target.",
                    headers={"Retry-After": "5"},
                ) from exc
            return

        if not engine_vars.output_variables or not engine_vars.input_fields:
            if not is_cached_preset:
                raise ApiError(
                    503,
                    "ENGINE_UNAVAILABLE",
                    "Engine variable metadata is empty; cannot validate custom run target.",
                    headers={"Retry-After": "5"},
                )
            return

        try:
            check_declared_fields(request, engine_vars)
        except ValueError as exc:
            raise ApiError(422, "VALIDATION_ERROR", str(exc)) from exc

    async def create_run(
        self,
        request: RunCreateRequest,
        *,
        idempotency_key: str,
        client_ip: str = "unknown",
    ) -> RunResponse:
        req_hash = compute_request_hash(request)

        # Fast idempotency check
        async with self.db.connection() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE idempotency_key = %s", (idempotency_key,))
            existing = await cur.fetchone()
        if existing is not None:
            if existing["request_hash"] != req_hash:
                raise ApiError(
                    409,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "Idempotency-Key was already used with a different request payload.",
                )
            return row_to_run_response(existing)

        matched_preset = self.presets.match_preset(request, req_hash)
        use_recorded = request.use_cached_preset
        recorded_payload = (
            self.presets.get_recorded_compilation(matched_preset.case_id)
            if use_recorded and matched_preset is not None
            else None
        )
        if use_recorded and recorded_payload is None:
            raise ApiError(422, "VALIDATION_ERROR", _CACHED_PRESET_MISS_MESSAGE, {"reason": _CACHED_PRESET_MISS})

        await self._validate_run_target(request, is_cached_preset=use_recorded)

        if not use_recorded:
            self.run_rate_limiter.check_and_record(client_ip)

        data_origin = DataOrigin.RECORDED_TRACE if use_recorded else DataOrigin.LIVE_ENGINE
        preset_disclosure = matched_preset.disclosure if matched_preset is not None else None
        run_id = uuid.uuid4()

        draft_committed = False
        try:
            async with self.db.transaction() as conn:
                await conn.execute(
                    """
                    INSERT INTO runs (
                        id, idempotency_key, request_hash, case_id, status,
                        rule_text, sources_json, output_var_json, input_fields_json,
                        jurisdiction, period, lease_owner, lease_expires_at,
                        attempt, data_origin, preset_disclosure
                    )
                    VALUES (
                        %s, %s, %s, %s, 'DRAFTING',
                        %s, %s, %s, %s,
                        %s, %s, %s, NOW() + make_interval(secs => %s),
                        1, %s, %s
                    )
                    """,
                    (
                        run_id,
                        idempotency_key,
                        req_hash,
                        request.case_id,
                        request.rule_text,
                        Jsonb([s.model_dump(mode="json") for s in request.sources]),
                        Jsonb(request.output_variable.model_dump(mode="json")),
                        Jsonb([f.model_dump(mode="json") for f in request.input_fields]),
                        request.jurisdiction,
                        request.period,
                        self.instance_id,
                        LEASE_TTL_SECONDS,
                        data_origin.value,
                        preset_disclosure,
                    ),
                )
                draft_committed = True
        except UniqueViolation:
            async with self.db.connection() as conn:
                cur = await conn.execute("SELECT * FROM runs WHERE idempotency_key = %s", (idempotency_key,))
                existing = await cur.fetchone()
            assert existing is not None
            if existing["request_hash"] != req_hash:
                raise ApiError(
                    409,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "Idempotency-Key was already used with a different request payload.",
                )
            return row_to_run_response(existing)
        finally:
            if draft_committed and self.on_draft_started is not None:
                self.on_draft_started()

        try:
            return await self._execute_drafting(
                run_id=run_id,
                request=request,
                recorded_payload=recorded_payload,
                matched_preset=matched_preset,
                lease_owner=self.instance_id,
                attempt=1,
            )
        except LeaseLostError:
            async with self.db.connection() as conn:
                cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
                current = await cur.fetchone()
            if current is not None:
                return row_to_run_response(current)
            raise

    async def _assert_drafting_lease(
        self,
        conn: psycopg.AsyncConnection[dict[str, Any]],
        *,
        run_id: UUID,
        lease_owner: str,
        attempt: int,
    ) -> None:
        cur = await conn.execute(
            "SELECT status, lease_owner, attempt FROM runs WHERE id = %s FOR UPDATE",
            (run_id,),
        )
        row = await cur.fetchone()
        if (
            row is None
            or row["status"] != RunStatus.DRAFTING.value
            or row["lease_owner"] != lease_owner
            or int(row["attempt"]) != attempt
        ):
            raise LeaseLostError(
                f"Lost drafting lease on run {run_id} (expected owner={lease_owner}, attempt={attempt})"
            )

    async def _sync_run_total_cost(
        self, conn: psycopg.AsyncConnection[dict[str, Any]], run_id: UUID
    ) -> Decimal:
        cur = await conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) AS total
            FROM spend_ledger
            WHERE run_id = %s AND status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')
            """,
            (run_id,),
        )
        row = await cur.fetchone()
        assert row is not None
        return Decimal(row["total"])

    async def _execute_drafting(
        self,
        *,
        run_id: UUID,
        request: RunCreateRequest,
        recorded_payload: CompilationPayload | None,
        matched_preset: PresetResponse | None,
        lease_owner: str,
        attempt: int,
    ) -> RunResponse:
        use_recorded = request.use_cached_preset
        async with self.db.transaction() as conn:
            await self._assert_drafting_lease(conn, run_id=run_id, lease_owner=lease_owner, attempt=attempt)
            if use_recorded and recorded_payload is None:
                # A reclaimed recorded draft must not become a live model call.
                cur = await conn.execute(
                    """
                    UPDATE runs SET status = 'FAILED', lease_owner = NULL, lease_expires_at = NULL, updated_at = NOW()
                    WHERE id = %s RETURNING *
                    """,
                    (run_id,),
                )
                failed = await cur.fetchone()
                assert failed is not None
                await append_run_step(
                    conn, run_id=run_id, step_type=StepType.ERROR.value, status=StepStatus.FAILED.value,
                    error_text=_CACHED_PRESET_MISS_MESSAGE, payload={"reason": _CACHED_PRESET_MISS},
                )
                return row_to_run_response(failed)
            await append_run_step(
                conn,
                run_id=run_id,
                step_type=StepType.INDEX_SENTENCES.value,
                status=StepStatus.COMPLETE.value,
                payload={"source_count": len(request.sources), "rule_text_bytes": len(request.rule_text.encode("utf-8"))},
            )

        if use_recorded:
            assert recorded_payload is not None
            payload = recorded_payload
            provider = "recorded_trace"
            model_id = "recorded_preset"
            in_tok = 0
            out_tok = 0
            cost_usd = Decimal("0")
            latency_ms = 0
        else:
            system_prompt, user_prompt = self.core.build_compile_prompt(request)
            try:
                outcome = await self.model_router.compile_rule(
                    run_id=run_id,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                )
            except SpendCapExceededError as exc:
                async with self.db.transaction() as conn:
                    total_cost = await self._sync_run_total_cost(conn, run_id)
                    upd = await conn.execute(
                        """
                        UPDATE runs
                        SET status = 'HALTED_SPEND_CAP',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            total_cost_usd = %s,
                            updated_at = NOW()
                        WHERE id = %s AND status = 'DRAFTING' AND lease_owner = %s AND attempt = %s
                        RETURNING id
                        """,
                        (total_cost, run_id, lease_owner, attempt),
                    )
                    if await upd.fetchone() is None:
                        raise LeaseLostError(
                            f"Lost drafting lease on run {run_id} before HALTED_SPEND_CAP"
                        ) from exc
                    await append_run_step(
                        conn,
                        run_id=run_id,
                        step_type=StepType.ERROR.value,
                        status=StepStatus.FAILED.value,
                        error_text=f"{exc.code}: {exc.message}"[:1000],
                        payload={"reason": exc.reason},
                    )
                raise
            except Exception as exc:
                async with self.db.transaction() as conn:
                    total_cost = await self._sync_run_total_cost(conn, run_id)
                    upd = await conn.execute(
                        """
                        UPDATE runs
                        SET status = 'FAILED',
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            total_cost_usd = %s,
                            updated_at = NOW()
                        WHERE id = %s AND status = 'DRAFTING' AND lease_owner = %s AND attempt = %s
                        RETURNING id
                        """,
                        (total_cost, run_id, lease_owner, attempt),
                    )
                    if await upd.fetchone() is None:
                        raise LeaseLostError(f"Lost drafting lease on run {run_id} before FAILED") from exc
                    await append_run_step(
                        conn,
                        run_id=run_id,
                        step_type=StepType.ERROR.value,
                        status=StepStatus.FAILED.value,
                        error_text=str(exc)[:1000],
                    )
                raise

            payload = outcome.payload
            provider = outcome.provider
            model_id = outcome.model_id
            in_tok = outcome.input_tokens
            out_tok = outcome.output_tokens
            cost_usd = outcome.cost_usd
            latency_ms = outcome.latency_ms

        compilation_source_origin = SourceOrigin.LLM_DRAFT
        if use_recorded and matched_preset is not None:
            origin_getter = getattr(self.presets, "get_recorded_compilation_source_origin", None)
            declared_origin = origin_getter(matched_preset.case_id) if callable(origin_getter) else None
            if declared_origin is not None:
                compilation_source_origin = SourceOrigin(declared_origin)

        surfaced_questions = (
            list(payload.open_questions)
            if payload.abstain
            else self.core.surface_open_questions(payload.rule, payload.clauses, payload.open_questions)
        )
        checked_payload = payload.model_copy(update={"open_questions": surfaced_questions})
        unmapped, checker_valid, warnings = self._run_checker(checked_payload, request.sources, request)
        comp_id = uuid.uuid4()

        async with self.db.transaction() as conn:
            await self._assert_drafting_lease(conn, run_id=run_id, lease_owner=lease_owner, attempt=attempt)
            total_cost = await self._sync_run_total_cost(conn, run_id)
            await append_run_step(
                conn,
                run_id=run_id,
                step_type=StepType.DRAFT_LLM.value,
                status=StepStatus.COMPLETE.value,
                model_id=model_id,
                provider=provider,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                payload=_bounded_step_payload(
                    {
                        "compilation_id": str(comp_id),
                        "abstain": payload.abstain,
                        "clause_count": len(payload.clauses),
                        "cached_preset": matched_preset.case_id if (use_recorded and matched_preset) else None,
                    }
                ),
            )
            await conn.execute(
                """
                INSERT INTO compilations (
                    id, run_id, revision, source_origin, abstain, abstain_reason,
                    clauses_json, rule_ast_json, unmapped_json, open_questions_json,
                    notes, checker_valid, checker_warnings_json
                )
                VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    comp_id,
                    run_id,
                    compilation_source_origin.value,
                    payload.abstain,
                    payload.abstain_reason,
                    Jsonb([c.model_dump(mode="json") for c in payload.clauses]),
                    Jsonb(payload.rule) if payload.rule is not None else None,
                    Jsonb([u.model_dump(mode="json") for u in unmapped]),
                    Jsonb([q.model_dump(mode="json") for q in surfaced_questions]),
                    payload.notes,
                    checker_valid,
                    Jsonb(warnings),
                ),
            )
            await append_run_step(
                conn,
                run_id=run_id,
                step_type=StepType.CHECK_AST.value,
                status=StepStatus.COMPLETE.value,
                payload=_bounded_step_payload(
                    {
                        "compilation_id": str(comp_id),
                        "checker_valid": checker_valid,
                        "warnings": warnings,
                        "unmapped_count": len(unmapped),
                    }
                ),
            )
            cur = await conn.execute(
                """
                UPDATE runs
                SET status = 'AWAITING_APPROVAL',
                    active_compilation_id = %s,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    total_cost_usd = %s,
                    updated_at = NOW()
                WHERE id = %s AND status = 'DRAFTING' AND lease_owner = %s AND attempt = %s
                RETURNING *
                """,
                (comp_id, total_cost, run_id, lease_owner, attempt),
            )
            updated = await cur.fetchone()
            assert updated is not None
        return row_to_run_response(updated)

    async def resume_drafting_run(
        self,
        run_id: UUID,
        *,
        lease_owner: str | None = None,
        attempt: int | None = None,
    ) -> RunResponse:
        """Resume a crashed DRAFTING run reclaimed by the reaper."""
        async with self.db.connection() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
        if row is None:
            raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
        if row["status"] != RunStatus.DRAFTING.value:
            raise LeaseLostError(f"Run {run_id} is in status {row['status']}, not DRAFTING")
        actual_owner = row["lease_owner"]
        actual_attempt = int(row["attempt"])
        if actual_owner is None:
            raise LeaseLostError(f"Run {run_id} has no drafting lease_owner")
        if lease_owner is not None and actual_owner != lease_owner:
            raise LeaseLostError(f"Run {run_id} lease_owner mismatch ({actual_owner} != {lease_owner})")
        if attempt is not None and actual_attempt != attempt:
            raise LeaseLostError(f"Run {run_id} attempt mismatch ({actual_attempt} != {attempt})")

        request = RunCreateRequest(
            case_id=row["case_id"],
            rule_text=row["rule_text"],
            sources=[SourceExcerpt.model_validate(s) for s in _loads_if_str(row["sources_json"])],
            output_variable=OutputVariableSpec.model_validate(_loads_if_str(row["output_var_json"])),
            input_fields=[InputFieldSpec.model_validate(f) for f in _loads_if_str(row["input_fields_json"])],
            jurisdiction=row["jurisdiction"],
            period=row["period"],
            use_cached_preset=(row["data_origin"] == DataOrigin.RECORDED_TRACE.value),
        )
        matched_preset = self.presets.match_preset(request, row["request_hash"])
        recorded_payload = (
            self.presets.get_recorded_compilation(matched_preset.case_id)
            if (row["data_origin"] == DataOrigin.RECORDED_TRACE.value and matched_preset is not None)
            else None
        )
        return await self._execute_drafting(
            run_id=run_id,
            request=request,
            recorded_payload=recorded_payload,
            matched_preset=matched_preset,
            lease_owner=actual_owner,
            attempt=actual_attempt,
        )

    async def get_run(self, run_id: UUID) -> RunResponse:
        async with self.db.connection() as conn:
            cur = await conn.execute(
                """
                SELECT r.*,
                       COALESCE(
                           (
                               SELECT SUM(COALESCE(s.actual_usd, s.estimated_usd))
                               FROM spend_ledger s
                               WHERE s.run_id = r.id
                                 AND s.status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')
                           ),
                           r.total_cost_usd
                       ) AS total_cost_usd
                FROM runs r
                WHERE r.id = %s
                """,
                (run_id,),
            )
            row = await cur.fetchone()
        if row is None:
            raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
        return row_to_run_response(row)

    async def get_compilation(self, run_id: UUID, compilation_id: UUID) -> CompilationResponse:
        async with self.db.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                (run_id, compilation_id),
            )
            row = await cur.fetchone()
        if row is None:
            raise ApiError(404, "NOT_FOUND", f"Compilation {compilation_id} for run {run_id} not found.")
        return row_to_compilation_response(row)

    async def list_steps(self, run_id: UUID, *, after_step: int | None = None) -> tuple[RunStatus, list[RunStepEvent]]:
        async with self.db.connection() as conn:
            run_cur = await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            if after_step is not None:
                cur = await conn.execute(
                    "SELECT * FROM run_steps WHERE run_id = %s AND step_index > %s ORDER BY step_index ASC",
                    (run_id, after_step),
                )
            else:
                cur = await conn.execute(
                    "SELECT * FROM run_steps WHERE run_id = %s ORDER BY step_index ASC",
                    (run_id,),
                )
            rows = await cur.fetchall()
        return RunStatus(run_row["status"]), [row_to_step_event(r) for r in rows]

    async def create_revision(
        self,
        run_id: UUID,
        body: RevisionCreateRequest,
        *,
        client_ip: str = "unknown",
    ) -> CompilationResponse:
        self.revision_rate_limiter.check_and_record(client_ip)

        async with self.db.transaction() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (run_id,))
            run_row = await cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            if run_row["status"] in (
                RunStatus.QUEUED_ENGINE.value,
                RunStatus.RUNNING_ENGINE.value,
                RunStatus.COMPLETE.value,
            ):
                raise ApiError(409, "CONFLICT", "Cannot revise a run while engine execution is queued, running, or complete.")
            if run_row["active_compilation_id"] != body.base_compilation_id:
                raise ApiError(
                    409,
                    "STALE_BASE_COMPILATION",
                    "base_compilation_id does not match the run's active compilation.",
                )

            sources = [SourceExcerpt.model_validate(s) for s in _loads_if_str(run_row["sources_json"])]
            pseudo_req = RunCreateRequest(
                case_id=run_row["case_id"],
                rule_text=run_row["rule_text"],
                sources=sources,
                output_variable=OutputVariableSpec.model_validate(_loads_if_str(run_row["output_var_json"])),
                input_fields=[InputFieldSpec.model_validate(f) for f in _loads_if_str(run_row["input_fields_json"])],
                jurisdiction=run_row["jurisdiction"],
                period=run_row["period"],
            )
            surfaced_questions = self.core.surface_open_questions(body.rule, body.clauses, body.open_questions)
            if len(surfaced_questions) > MAX_OPEN_QUESTIONS:
                raise ApiError(
                    422,
                    "VALIDATION_ERROR",
                    f"This rule requires {len(surfaced_questions)} open questions, over the limit of {MAX_OPEN_QUESTIONS}.",
                )
            payload = CompilationPayload(
                clauses=body.clauses,
                rule=body.rule,
                open_questions=surfaced_questions,
            )
            unmapped, checker_valid, warnings = self._run_checker(payload, sources, pseudo_req)

            rev_cur = await conn.execute(
                "SELECT COALESCE(MAX(revision), 0) + 1 AS next_rev FROM compilations WHERE run_id = %s",
                (run_id,),
            )
            rev_row = await rev_cur.fetchone()
            assert rev_row is not None
            next_rev = int(rev_row["next_rev"])
            comp_id = uuid.uuid4()

            comp_cur = await conn.execute(
                """
                INSERT INTO compilations (
                    id, run_id, revision, source_origin, abstain, abstain_reason,
                    clauses_json, rule_ast_json, unmapped_json, open_questions_json,
                    notes, checker_valid, checker_warnings_json
                )
                VALUES (%s, %s, %s, 'HUMAN_REVISION', FALSE, '', %s, %s, %s, %s, '', %s, %s)
                RETURNING *
                """,
                (
                    comp_id,
                    run_id,
                    next_rev,
                    Jsonb([c.model_dump(mode="json") for c in body.clauses]),
                    Jsonb(body.rule) if body.rule is not None else None,
                    Jsonb([u.model_dump(mode="json") for u in unmapped]),
                    Jsonb([q.model_dump(mode="json") for q in surfaced_questions]),
                    checker_valid,
                    Jsonb(warnings),
                ),
            )
            comp_row = await comp_cur.fetchone()
            assert comp_row is not None

            await conn.execute(
                """
                UPDATE runs
                SET active_compilation_id = %s,
                    approved_hash = NULL,
                    status = 'AWAITING_APPROVAL',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (comp_id, run_id),
            )
            await append_run_step(
                conn,
                run_id=run_id,
                step_type=StepType.REVISION.value,
                status=StepStatus.COMPLETE.value,
                payload=_bounded_step_payload(
                    {
                        "compilation_id": str(comp_id),
                        "revision": next_rev,
                        "base_compilation_id": str(body.base_compilation_id),
                        "checker_valid": checker_valid,
                    }
                ),
            )
        return row_to_compilation_response(comp_row)

    def _validate_compilation_for_approval(
        self, comp_row: dict[str, Any], run_row: dict[str, Any], state_code: str
    ) -> None:
        pseudo = RunCreateRequest(
            case_id=run_row["case_id"],
            rule_text=run_row["rule_text"],
            sources=[SourceExcerpt.model_validate(s) for s in _loads_if_str(run_row["sources_json"])],
            output_variable=OutputVariableSpec.model_validate(_loads_if_str(run_row["output_var_json"])),
            input_fields=[InputFieldSpec.model_validate(f) for f in _loads_if_str(run_row["input_fields_json"])],
            jurisdiction=run_row["jurisdiction"],
            period=run_row["period"],
        )
        _validate_evaluation_scope(pseudo.input_fields, pseudo.output_variable.name, state_code)
        rule = comp_row["rule_ast_json"]
        if rule is None:
            raise ApiError(422, "VALIDATION_ERROR", "A non-null compiled rule is required before approval.")
        if not comp_row["checker_valid"]:
            raise ApiError(422, "VALIDATION_ERROR", "Compilation checker errors must be resolved before approval.")
        try:
            invoke_compile_expression(self.core, rule, pseudo)
        except Exception as exc:
            raise ApiError(422, "VALIDATION_ERROR", f"Compiled rule failed validation: {exc}") from exc

    async def preview_approval(self, run_id: UUID, body: ApprovalPreviewRequest) -> ApprovalPreviewResponse:
        async with self.db.connection() as conn:
            run_cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            comp_cur = await conn.execute(
                "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                (run_id, body.compilation_id),
            )
            comp_row = await comp_cur.fetchone()
            if comp_row is None:
                raise ApiError(404, "NOT_FOUND", f"Compilation {body.compilation_id} not found.")

        if run_row["active_compilation_id"] != body.compilation_id:
            raise ApiError(409, "STALE_COMPILATION", "compilation_id is not the active compilation for this run.")

        self._validate_compilation_for_approval(comp_row, run_row, body.context_defaults["state_code"])
        target = build_approval_target_from_rows(run_row, comp_row, body.context_defaults)
        approval_hash = compute_approval_hash(target)
        return ApprovalPreviewResponse(approval_hash=approval_hash, target=target)

    async def get_approval(self, run_id: UUID) -> ApprovalPreviewResponse:
        async with self.db.connection() as conn:
            run_cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            if not run_row["approved_hash"] or not run_row["active_compilation_id"]:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} has no active approval.")

            comp_cur = await conn.execute(
                "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                (run_id, run_row["active_compilation_id"]),
            )
            comp_row = await comp_cur.fetchone()
            app_cur = await conn.execute(
                "SELECT * FROM approvals WHERE run_id = %s AND approval_hash = %s AND compilation_id = %s",
                (run_id, run_row["approved_hash"], run_row["active_compilation_id"]),
            )
            app_row = await app_cur.fetchone()
            if comp_row is None or app_row is None:
                raise ApiError(404, "NOT_FOUND", f"Approval artifacts for run {run_id} not found.")

        target = build_approval_target_from_rows(
            run_row, comp_row, _loads_if_str(app_row["context_defaults_json"])
        )
        approval_hash = compute_approval_hash(target)
        if approval_hash != run_row["approved_hash"]:
            raise ApiError(404, "NOT_FOUND", f"Stored approval for run {run_id} no longer matches current target.")
        return ApprovalPreviewResponse(approval_hash=approval_hash, target=target)

    async def approve_run(self, run_id: UUID, body: ApprovalRequest) -> RunResponse:
        async with self.db.transaction() as conn:
            run_cur = await conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (run_id,))
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            if run_row["status"] in (
                RunStatus.QUEUED_ENGINE.value,
                RunStatus.RUNNING_ENGINE.value,
                RunStatus.COMPLETE.value,
            ):
                raise ApiError(409, "CONFLICT", "Cannot change approval while engine execution is queued, running, or complete.")

            comp_cur = await conn.execute(
                "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                (run_id, body.compilation_id),
            )
            comp_row = await comp_cur.fetchone()
            if comp_row is None:
                raise ApiError(404, "NOT_FOUND", f"Compilation {body.compilation_id} not found.")

            if run_row["active_compilation_id"] != body.compilation_id:
                raise ApiError(409, "STALE_APPROVAL_HASH", "compilation_id is not the active compilation.")

            self._validate_compilation_for_approval(comp_row, run_row, body.context_defaults["state_code"])
            target = build_approval_target_from_rows(run_row, comp_row, body.context_defaults)
            server_hash = compute_approval_hash(target)
            if server_hash != body.approval_hash:
                raise ApiError(
                    409,
                    "STALE_APPROVAL_HASH",
                    "Provided approval_hash does not match the current active compilation and defaults.",
                )

            await conn.execute(
                """
                INSERT INTO approvals (id, run_id, compilation_id, approval_hash, context_defaults_json, reviewer_label)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, approval_hash) DO NOTHING
                """,
                (
                    uuid.uuid4(),
                    run_id,
                    body.compilation_id,
                    server_hash,
                    Jsonb(target.context_defaults),
                    body.reviewer_label,
                ),
            )
            updated_cur = await conn.execute(
                """
                UPDATE runs
                SET approved_hash = %s,
                    status = 'AWAITING_APPROVAL',
                    updated_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (server_hash, run_id),
            )
            updated = await updated_cur.fetchone()
            assert updated is not None
            await append_run_step(
                conn,
                run_id=run_id,
                step_type=StepType.APPROVAL_GATE.value,
                status=StepStatus.COMPLETE.value,
                payload={"approval_hash": server_hash, "compilation_id": str(body.compilation_id)},
            )
        return row_to_run_response(updated)

    async def execute_run(
        self,
        run_id: UUID,
        body: ExecuteRequest,
        *,
        client_ip: str = "unknown",
    ) -> EngineJobResponse:
        notify_queued = False
        try:
            async with self.db.transaction() as conn:
                run_cur = await conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (run_id,))
                run_row = await run_cur.fetchone()
                if run_row is None:
                    raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")

                if not run_row["approved_hash"] or not run_row["active_compilation_id"]:
                    raise ApiError(409, "STALE_APPROVAL_HASH", "Run must be approved before execution.")

                comp_cur = await conn.execute(
                    "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                    (run_id, run_row["active_compilation_id"]),
                )
                comp_row = await comp_cur.fetchone()
                app_cur = await conn.execute(
                    "SELECT * FROM approvals WHERE run_id = %s AND approval_hash = %s",
                    (run_id, run_row["approved_hash"]),
                )
                app_row = await app_cur.fetchone()
                if comp_row is None or app_row is None:
                    raise ApiError(409, "STALE_APPROVAL_HASH", "Stored approval record is missing.")

                target = build_approval_target_from_rows(
                    run_row, comp_row, _loads_if_str(app_row["context_defaults_json"])
                )
                recomputed = compute_approval_hash(target)
                if recomputed != body.approval_hash or run_row["approved_hash"] != body.approval_hash:
                    raise ApiError(
                        409,
                        "STALE_APPROVAL_HASH",
                        "Requested approval_hash does not match the current approved target.",
                    )

                _validate_evaluation_scope(
                    target.input_fields, target.output_variable.name, target.context_defaults["state_code"]
                )
                existing_cur = await conn.execute(
                    """
                    SELECT * FROM engine_jobs
                    WHERE run_id = %s AND approval_hash = %s AND engine_version = %s
                    FOR UPDATE
                    """,
                    (run_id, body.approval_hash, LIVE_ENGINE_VERSION),
                )
                existing_job = await existing_cur.fetchone()

                if existing_job is not None and existing_job["status"] in (
                    EngineJobStatus.QUEUED.value,
                    EngineJobStatus.LEASED.value,
                    EngineJobStatus.COMPLETE.value,
                ):
                    job_row = existing_job
                    notify_queued = existing_job["status"] in (
                        EngineJobStatus.QUEUED.value,
                        EngineJobStatus.LEASED.value,
                    )
                else:
                    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (EXECUTE_QUEUE_LOCK_ID,))
                    q_cur = await conn.execute(
                        "SELECT COUNT(*) AS cnt FROM engine_jobs WHERE status IN ('QUEUED', 'LEASED')"
                    )
                    q_row = await q_cur.fetchone()
                    if q_row is not None and int(q_row["cnt"]) >= MAX_QUEUED_JOBS:
                        raise ApiError(
                            429,
                            "MAX_QUEUED_JOBS_EXCEEDED",
                            f"Maximum queued/running jobs ({MAX_QUEUED_JOBS}) reached.",
                            headers={"Retry-After": "10"},
                        )
                    self.execute_rate_limiter.check_and_record(client_ip)

                    pseudo_req = RunCreateRequest(
                        case_id=run_row["case_id"],
                        rule_text=run_row["rule_text"],
                        sources=[SourceExcerpt.model_validate(s) for s in _loads_if_str(run_row["sources_json"])],
                        output_variable=OutputVariableSpec.model_validate(_loads_if_str(run_row["output_var_json"])),
                        input_fields=[InputFieldSpec.model_validate(f) for f in _loads_if_str(run_row["input_fields_json"])],
                        jurisdiction=run_row["jurisdiction"],
                        period=run_row["period"],
                    )
                    matched_preset = self.presets.match_preset(pseudo_req, run_row["request_hash"])
                    honored_historical = bool(
                        body.include_seeded_historical and self._preset_has_seeded_historical(matched_preset)
                    )

                    if existing_job is not None and existing_job["status"] == EngineJobStatus.FAILED.value:
                        job_cur = await conn.execute(
                            """
                            UPDATE engine_jobs
                            SET status = 'QUEUED',
                                attempt = 0,
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                error_text = NULL,
                                updated_at = NOW()
                            WHERE id = %s
                            RETURNING *
                            """,
                            (existing_job["id"],),
                        )
                        job_row = await job_cur.fetchone()
                    else:
                        job_cur = await conn.execute(
                            """
                            INSERT INTO engine_jobs (id, run_id, approval_hash, engine_version, status, attempt)
                            VALUES (%s, %s, %s, %s, 'QUEUED', 0)
                            RETURNING *
                            """,
                            (uuid.uuid4(), run_id, body.approval_hash, LIVE_ENGINE_VERSION),
                        )
                        job_row = await job_cur.fetchone()
                    assert job_row is not None

                    await conn.execute(
                        "UPDATE runs SET status = 'QUEUED_ENGINE', updated_at = NOW() WHERE id = %s",
                        (run_id,),
                    )
                    await append_run_step(
                        conn,
                        run_id=run_id,
                        step_type=StepType.APPROVAL_GATE.value,
                        status=StepStatus.COMPLETE.value,
                        payload={
                            "action": "execute_queued",
                            "approval_hash": body.approval_hash,
                            "include_seeded_historical": honored_historical,
                        },
                    )
                    notify_queued = True

                pos = await self._compute_queue_position(conn, job_row)
        finally:
            if notify_queued and self.on_job_queued is not None:
                self.on_job_queued()
        return self._row_to_job_response(job_row, pos)

    async def _compute_queue_position(
        self, conn: psycopg.AsyncConnection[dict[str, Any]], job_row: dict[str, Any]
    ) -> int | None:
        status = job_row["status"]
        if status == EngineJobStatus.LEASED.value:
            return 0
        if status != EngineJobStatus.QUEUED.value:
            return None
        cur = await conn.execute(
            """
            SELECT COUNT(*) AS ahead
            FROM engine_jobs
            WHERE status = 'QUEUED'
              AND (created_at < %s OR (created_at = %s AND id < %s))
            """,
            (job_row["created_at"], job_row["created_at"], job_row["id"]),
        )
        row = await cur.fetchone()
        return int(row["ahead"]) + 1 if row is not None else 1

    def _row_to_job_response(self, job_row: dict[str, Any], queue_position: int | None) -> EngineJobResponse:
        return EngineJobResponse(
            job_id=job_row["id"],
            status=EngineJobStatus(job_row["status"]),
            engine_version=job_row["engine_version"],
            queue_position=queue_position,
            attempt=job_row["attempt"],
            heartbeat_at=_iso(job_row["heartbeat_at"]) if job_row["heartbeat_at"] is not None else None,
            progress_done=job_row["progress_done"],
            progress_total=job_row["progress_total"],
            results_count=job_row["progress_done"],
            error_text=job_row["error_text"],
        )

    async def get_job(self, run_id: UUID) -> EngineJobResponse:
        async with self.db.connection() as conn:
            run_cur = await conn.execute("SELECT id FROM runs WHERE id = %s", (run_id,))
            if await run_cur.fetchone() is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            cur = await conn.execute(
                "SELECT * FROM engine_jobs WHERE run_id = %s ORDER BY created_at DESC LIMIT 1",
                (run_id,),
            )
            job_row = await cur.fetchone()
            if job_row is None:
                raise ApiError(404, "NOT_FOUND", f"No engine job found for run {run_id}.")
            pos = await self._compute_queue_position(conn, job_row)
        return self._row_to_job_response(job_row, pos)

    async def get_findings(self, run_id: UUID) -> list[FindingRow]:
        async with self.db.connection() as conn:
            run_cur = await conn.execute(
                "SELECT id, approved_hash, preset_disclosure FROM runs WHERE id = %s",
                (run_id,),
            )
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")

            if not run_row["approved_hash"]:
                return []

            cur = await conn.execute(
                """
                SELECT f.*, hl.inputs_json AS left_inputs_json, hr.inputs_json AS right_inputs_json
                FROM findings f
                JOIN households hl ON hl.fingerprint = f.left_fingerprint
                JOIN households hr ON hr.fingerprint = f.right_fingerprint
                WHERE f.run_id = %s AND f.approval_hash = %s
                ORDER BY f.created_at ASC, f.pair_id ASC
                """,
                (run_id, run_row["approved_hash"]),
            )
            rows = await cur.fetchall()

        disclosure = run_row["preset_disclosure"]
        result: list[FindingRow] = []
        for row in rows:
            review_label = ReviewLabel(row["review_label"])
            result.append(
                FindingRow(
                    id=row["id"],
                    pair_id=row["pair_id"],
                    changed_field=row["changed_field"],
                    left_inputs=_loads_if_str(row["left_inputs_json"]),
                    right_inputs=_loads_if_str(row["right_inputs_json"]),
                    expected_left=row["expected_left"],
                    expected_right=row["expected_right"],
                    engine_outputs=_loads_if_str(row["engine_outputs_json"]),
                    review_label=review_label,
                    data_origin=DataOrigin(row["data_origin"]),
                    preset_disclosure=disclosure if review_label is ReviewLabel.KNOWN_HISTORICAL_FIX else None,
                    clause_quote=row["clause_quote"] or "",
                )
            )
        return result

    async def _load_completed_export_context(
        self, run_id: UUID
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], ApprovalTarget, bool, bool]:
        async with self.db.connection() as conn:
            run_cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} not found.")
            if run_row["status"] != RunStatus.COMPLETE.value:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} has no completed export.")
            if not run_row["approved_hash"] or not run_row["active_compilation_id"]:
                raise ApiError(404, "NOT_FOUND", f"Run {run_id} has no active approved target to export.")

            comp_cur = await conn.execute(
                "SELECT * FROM compilations WHERE run_id = %s AND id = %s",
                (run_id, run_row["active_compilation_id"]),
            )
            comp_row = await comp_cur.fetchone()
            app_cur = await conn.execute(
                "SELECT * FROM approvals WHERE run_id = %s AND approval_hash = %s AND compilation_id = %s",
                (run_id, run_row["approved_hash"], run_row["active_compilation_id"]),
            )
            app_row = await app_cur.fetchone()
            if comp_row is None or app_row is None:
                raise ApiError(404, "NOT_FOUND", f"Approval artifacts for run {run_id} not found.")

            step_cur = await conn.execute(
                """
                SELECT payload_json
                FROM run_steps
                WHERE run_id = %s AND step_type = 'APPROVAL_GATE'
                ORDER BY step_index DESC
                LIMIT 5
                """,
                (run_id,),
            )
            gate_steps = await step_cur.fetchall()

        target = build_approval_target_from_rows(
            run_row, comp_row, _loads_if_str(app_row["context_defaults_json"])
        )
        pseudo_req = RunCreateRequest(
            case_id=run_row["case_id"],
            rule_text=target.rule_text,
            sources=target.sources,
            output_variable=target.output_variable,
            input_fields=target.input_fields,
            jurisdiction=target.jurisdiction,
            period=target.period,
        )
        matched_preset = self.presets.match_preset(pseudo_req, run_row["request_hash"])
        is_preset = matched_preset is not None
        include_historical = False
        if self._preset_has_seeded_historical(matched_preset):
            for step in gate_steps:
                payload = _loads_if_str(step["payload_json"]) or {}
                if payload.get("action") == "execute_queued":
                    include_historical = bool(payload.get("include_seeded_historical", False))
                    break
        return run_row, comp_row, app_row, target, is_preset, include_historical

    def _preset_has_seeded_historical(self, matched_preset: PresetResponse | None) -> bool:
        if matched_preset is None:
            return False
        getter = getattr(self.presets, "get_preset_document", None)
        if callable(getter):
            document = getter(matched_preset.case_id)
            if document is not None:
                return bool(getattr(document, "seeded_historical_results", None))
        return True

    async def _build_household_evidence(
        self, run_id: UUID
    ) -> tuple[dict[str, Any], ApprovalTarget, HouseholdSummaryResponse, dict[str, Any]]:
        run_row, _comp_row, _app_row, target, is_preset, include_historical = await self._load_completed_export_context(
            run_id
        )
        try:
            households = invoke_generate_households(self.core, target, is_preset=is_preset)
            evaluate_rule, _meta = invoke_compile_expression(self.core, target.rule, target)
            fingerprints = [
                compute_household_fingerprint(household.inputs, target.input_fields) for household in households
            ]
        except ValueError as exc:
            logger.warning("evidence_households_not_reproducible: run_id=%s error=%s", run_id, type(exc).__name__)
            raise _evidence_unverifiable(run_id) from exc

        recorded_versions = [LIVE_ENGINE_VERSION]
        if include_historical:
            recorded_versions.append(HISTORICAL_ENGINE_VERSION)

        async with self.db.connection() as conn:
            step_cur = await conn.execute(
                """
                SELECT payload_json
                FROM run_steps
                WHERE run_id = %s AND step_type = 'COMPLETE'
                LIMIT 2
                """,
                (run_id,),
            )
            try:
                complete_steps = await step_cur.fetchall()
            except (ValueError, psycopg.DataError) as exc:
                raise _evidence_unverifiable(run_id) from exc
        complete_payload = complete_steps[0]["payload_json"] if len(complete_steps) == 1 else None
        observed = _read_evidence_snapshot(
            complete_payload.get(EVIDENCE_SNAPSHOT_KEY) if isinstance(complete_payload, dict) else None,
            run_id=run_id,
            approval_hash=run_row["approved_hash"],
            fingerprints=fingerprints,
            versions=recorded_versions,
        )

        versions: list[tuple[str, str]] = [(LIVE_ENGINE_VERSION, "current")]
        if include_historical and any(value is not None for value in observed[HISTORICAL_ENGINE_VERSION]):
            versions.append((HISTORICAL_ENGINE_VERSION, "saved_older"))

        archive_households: list[dict[str, Any]] = []
        counters: dict[str, dict[str, int]] = {
            version: {"compared": 0, "differing": 0} for version, _role in versions
        }
        for index, household in enumerate(households):
            expected_raw = evaluate_rule(dict(household.inputs))
            expected = normalize_json(canonical_output_value(expected_raw))
            result_entries: list[dict[str, Any]] = []
            for version, role in versions:
                actual = observed[version][index]
                compared = expected is not None and actual is not None
                differs = bool(compared and not values_match(expected, actual, target.output_variable.type))
                if compared:
                    counters[version]["compared"] += 1
                if differs:
                    counters[version]["differing"] += 1
                result_entries.append(
                    {
                        "engine_version": version,
                        "role": role,
                        "engine_answer": actual,
                        "expected_answer": expected,
                        "differs": differs,
                    }
                )
            archive_households.append({"id": household.id, "inputs": household.inputs, "results": result_entries})

        version_summaries = [
            HouseholdVersionSummary(
                engine_version=version,
                role=role,
                households_compared=counters[version]["compared"],
                households_differing=counters[version]["differing"],
            )
            for version, role in versions
        ]
        summary = HouseholdSummaryResponse(
            run_id=run_id,
            households_tested=len(households),
            versions=version_summaries,
        )
        archive_payload = {
            "schema_version": "flipcheck-households/v1",
            "run_id": str(run_id),
            "approval_hash": run_row["approved_hash"],
            "households_tested": len(households),
            "versions": [item.model_dump(mode="json") for item in version_summaries],
            "households": archive_households,
        }
        return run_row, target, summary, archive_payload

    async def _build_completed_bundle_from_context(
        self, run_id: UUID, run_row: dict[str, Any], target: ApprovalTarget
    ) -> ExportBundle:
        approval_hash = compute_approval_hash(target)
        if approval_hash != run_row["approved_hash"]:
            raise ApiError(404, "NOT_FOUND", f"Stored approval for run {run_id} no longer matches current target.")
        findings = await self.get_findings(run_id)

        versions = [LIVE_ENGINE_VERSION]
        if any("2.239.12" in f.engine_outputs for f in findings):
            versions.append("2.239.12")

        return validate_bundle_payload(
            ExportBundle(
                run_id=run_id,
                approval_hash=approval_hash,
                target=target,
                case_id=run_row["case_id"],
                engine_versions=versions,
                findings=findings,
                data_origin=DataOrigin(run_row["data_origin"]),
                preset_disclosure=run_row["preset_disclosure"],
                exported_at=_iso(datetime.now(timezone.utc)),
            )
        )

    async def _get_or_build_completed_evidence(
        self, run_id: UUID
    ) -> tuple[ExportBundle, HouseholdSummaryResponse, dict[str, Any], bytes]:
        cached = self._completed_evidence_cache.get(run_id)
        if cached is not None:
            self._completed_evidence_cache.move_to_end(run_id)
            return cached

        run_row, target, summary, archive_payload = await self._build_household_evidence(run_id)
        try:
            bundle = await self._build_completed_bundle_from_context(run_id, run_row, target)
            verified = _findings_match_evidence(
                bundle.findings, archive_payload["households"], run_row["preset_disclosure"]
            )
        except (ValueError, psycopg.DataError) as exc:
            logger.warning("evidence_findings_malformed: run_id=%s error=%s", run_id, type(exc).__name__)
            raise _evidence_unverifiable(run_id) from exc
        if not verified:
            raise _evidence_unverifiable(run_id)
        zip_bytes = build_export_zip(bundle, archive_payload)

        entry = (bundle, summary, archive_payload, zip_bytes)
        self._completed_evidence_cache[run_id] = entry
        self._completed_evidence_cache.move_to_end(run_id)
        while len(self._completed_evidence_cache) > self._evidence_cache_max_entries:
            self._completed_evidence_cache.popitem(last=False)
        return entry

    async def household_summary(self, run_id: UUID, *, client_ip: str = "unknown") -> HouseholdSummaryResponse:
        self.export_rate_limiter.check_and_record(client_ip)
        _bundle, summary, _archive_payload, _zip_bytes = await self._get_or_build_completed_evidence(run_id)
        return summary

    async def household_export_payload(self, run_id: UUID) -> dict[str, Any]:
        _bundle, _summary, archive_payload, _zip_bytes = await self._get_or_build_completed_evidence(run_id)
        return archive_payload

    async def export_zip_bytes(self, run_id: UUID, *, client_ip: str = "unknown") -> bytes:
        self.export_rate_limiter.check_and_record(client_ip)
        _bundle, _summary, _archive_payload, zip_bytes = await self._get_or_build_completed_evidence(run_id)
        return zip_bytes

    async def export_bundle(self, run_id: UUID, *, client_ip: str = "unknown") -> ExportBundle:
        self.export_rate_limiter.check_and_record(client_ip)
        bundle, _summary, _archive_payload, _zip_bytes = await self._get_or_build_completed_evidence(run_id)
        return bundle
