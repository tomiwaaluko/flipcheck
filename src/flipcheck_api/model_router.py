"""HTTP ModelRouter with Anthropic primary/fallback, verified pricing, and atomic spend guard."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any
from uuid import UUID

import httpx

from contracts.schemas import (
    ClauseType,
    CompilationPayload,
    DEFAULT_REASONING_EFFORT,
    MAX_OUTPUT_TOKENS,
)
from flipcheck_api.errors import ApiError, SpendCapExceededError
from flipcheck_api.ports import ModelCompileOutcome
from flipcheck_api.spend_guard import SpendGuard

logger = logging.getLogger("flipcheck.model_router")

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
ANTHROPIC_VERSION = "2026-10-21"
ONE_MILLION = Decimal("1000000")
QUANT_6 = Decimal("0.000001")

# Verified against official Anthropic, OpenAI, and Google documentation (USD per 1M tokens).
# Haiku 5.5 uses <= 100k vs > 100k prompt length tiers; OpenAI Sol/Terra use <= 272k vs > 272k.
MODEL_PRICING: dict[tuple[str, str], dict[str, Decimal]] = {
    ("anthropic", "claude-sonnet-5-6"): {
        "input": Decimal("2.00"),
        "output": Decimal("10.00"),
        "cache_write": Decimal("2.50"),
        "cache_write_1h": Decimal("4.00"),
        "cache_read": Decimal("0.10"),
    },
    ("anthropic", "claude-haiku-5-5"): {
        "input": Decimal("0.10"),
        "output": Decimal("0.50"),
        "input_over_100k": Decimal("0.50"),
        "output_over_100k": Decimal("2.50"),
        "cache_write": Decimal("0.125"),
        "cache_write_1h": Decimal("0.20"),
        "cache_read": Decimal("0.01"),
        "cache_write_over_100k": Decimal("0.625"),
        "cache_write_1h_over_100k": Decimal("1.00"),
        "cache_read_over_100k": Decimal("0.05"),
    },
    ("openai", "gpt-6.2-sol"): {
        "input": Decimal("2.00"),
        "output": Decimal("10.00"),
        "input_over_272k": Decimal("4.00"),
        "output_over_272k": Decimal("15.00"),
        "cache_write": Decimal("2.50"),
        "cache_read": Decimal("0.10"),
        "cache_read_over_272k": Decimal("0.20"),
    },
    ("openai", "gpt-6.1-terra"): {
        "input": Decimal("1.00"),
        "output": Decimal("5.00"),
        "input_over_272k": Decimal("2.00"),
        "output_over_272k": Decimal("7.50"),
        "cache_write": Decimal("1.25"),
        "cache_write_over_272k": Decimal("2.50"),
        "cache_read": Decimal("0.05"),
        "cache_read_over_272k": Decimal("0.10"),
    },
    ("google", "gemini-4-hydrogen"): {
        "input": Decimal("1.50"),
        "output": Decimal("7.50"),
        "cache_read": Decimal("0.075"),
    },
}

# Anthropic Messages API structured output schema (output_config.format.schema):
# - additionalProperties: false on every object
# - all properties listed in required
# - no recursive $ref (rule is emitted as JSON-encoded EXPR string or null)
# - <= 16 union parameters (only 2 unions: resolved_value and rule)
ANTHROPIC_COMPILATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "abstain",
        "abstain_reason",
        "clauses",
        "rule",
        "unmapped_sentences",
        "open_questions",
        "notes",
    ],
    "properties": {
        "abstain": {"type": "boolean"},
        "abstain_reason": {"type": "string"},
        "clauses": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "type", "quote", "fields"],
                "properties": {
                    "id": {"type": "string"},
                    "type": {
                        "type": "string",
                        "enum": [
                            "condition",
                            "exception",
                            "threshold",
                            "calculation",
                            "definition",
                            "exclusion",
                            "cross_reference",
                            "effective_date",
                            "output",
                        ],
                    },
                    "quote": {"type": "string"},
                    "fields": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "rule": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": "JSON-serialized EXPR S-expression array/scalar (e.g. '[\"if\",[\"le\",[\"var\",\"x\"],100],true,false]') or null.",
        },
        "unmapped_sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["index", "reason"],
                "properties": {
                    "index": {"type": "integer"},
                    "reason": {"type": "string"},
                },
            },
        },
        "open_questions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "prompt",
                    "default_assumption",
                    "resolved_value",
                    "affected_clause_ids",
                ],
                "properties": {
                    "id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "default_assumption": {"type": "string"},
                    "resolved_value": {
                        "anyOf": [
                            {"type": "boolean"},
                            {"type": "number"},
                            {"type": "string"},
                            {"type": "null"},
                        ]
                    },
                    "affected_clause_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "notes": {"type": "string"},
    },
}


@dataclass(frozen=True)
class ModelCandidate:
    provider: str
    model_id: str
    api_key: str
    base_url: str


class ModelCallError(ApiError):
    """Raised when all configured model candidates fail without a spend-cap block."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(status_code=502, code="MODEL_PROVIDER_ERROR", message=message, details=details)


_SCHEMA_OVERHEAD_BYTES = len(
    json.dumps(ANTHROPIC_COMPILATION_SCHEMA, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
)


def estimate_prompt_tokens(system_prompt: str, user_prompt: str) -> int:
    """Conservative upper-bound token estimate counting system, user, and schema overhead."""
    total_bytes = (
        len(system_prompt.encode("utf-8"))
        + len(user_prompt.encode("utf-8"))
        + _SCHEMA_OVERHEAD_BYTES
    )
    return max(1, total_bytes + 1024)


def estimate_call_cost_usd(
    provider: str,
    model_id: str,
    system_prompt: str,
    user_prompt: str,
    max_output_tokens: int = MAX_OUTPUT_TOKENS,
) -> Decimal:
    """Compute conservative upper-bound reservation cost (HLD section 6).

    Input and maximum-output tokens are priced separately at their tiered rates;
    prompt tokens remain an upper-bound estimate and output is reserved at the
    configured maximum, so a billed call never exceeds its reservation.
    """
    key = (provider.strip().lower(), model_id.strip().lower())
    rates = MODEL_PRICING.get(key)
    if rates is None:
        raise ValueError(f"Unknown model pricing for {provider}:{model_id}")
    est_prompt_tokens = estimate_prompt_tokens(system_prompt, user_prompt)
    total_chars = len(system_prompt) + len(user_prompt)
    if (est_prompt_tokens > 200_000 or total_chars > 220_000) and "output_over_272k" in rates:
        in_rate = rates.get("input_over_272k", rates["input"])
        out_rate = rates["output_over_272k"]
    elif (est_prompt_tokens > 60_000 or total_chars > 80_000) and "output_over_100k" in rates:
        in_rate = rates.get("input_over_100k", rates["input"])
        out_rate = rates["output_over_100k"]
    else:
        in_rate = rates["input"]
        out_rate = rates["output"]
    raw = (Decimal(est_prompt_tokens) * in_rate + Decimal(max_output_tokens) * out_rate) / ONE_MILLION
    quantized = raw.quantize(QUANT_6, rounding=ROUND_CEILING)
    return max(QUANT_6, quantized)


def compute_actual_cost_usd(
    provider: str,
    model_id: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    cache_creation_1h_input_tokens: int = 0,
) -> Decimal:
    key = (provider.strip().lower(), model_id.strip().lower())
    rates = MODEL_PRICING.get(key)
    if rates is None:
        raise ValueError(f"Unknown model pricing for {provider}:{model_id}")
    total_prompt = (
        input_tokens
        + cache_creation_input_tokens
        + cache_creation_1h_input_tokens
        + cache_read_input_tokens
    )
    over_272k = total_prompt > 272_000 and "input_over_272k" in rates
    over_100k = total_prompt > 100_000 and "input_over_100k" in rates
    if over_272k:
        in_rate = rates["input_over_272k"]
        out_rate = rates.get("output_over_272k", rates["output"])
        cache_write_rate = rates.get("cache_write_over_272k", rates.get("cache_write", in_rate))
        cache_write_1h_rate = rates.get("cache_write_1h_over_272k", cache_write_rate)
        cache_read_rate = rates.get("cache_read_over_272k", rates.get("cache_read", in_rate))
    elif over_100k:
        in_rate = rates["input_over_100k"]
        out_rate = rates.get("output_over_100k", rates["output"])
        cache_write_rate = rates.get("cache_write_over_100k", rates.get("cache_write", in_rate))
        cache_write_1h_rate = rates.get("cache_write_1h_over_100k", rates.get("cache_write_1h", cache_write_rate))
        cache_read_rate = rates.get("cache_read_over_100k", rates.get("cache_read", in_rate))
    else:
        in_rate = rates["input"]
        out_rate = rates["output"]
        cache_write_rate = rates.get("cache_write", in_rate)
        cache_write_1h_rate = rates.get("cache_write_1h", cache_write_rate)
        cache_read_rate = rates.get("cache_read", in_rate)

    cost = (
        Decimal(input_tokens) * in_rate
        + Decimal(output_tokens) * out_rate
        + Decimal(cache_creation_input_tokens) * cache_write_rate
        + Decimal(cache_creation_1h_input_tokens) * cache_write_1h_rate
        + Decimal(cache_read_input_tokens) * cache_read_rate
    ) / ONE_MILLION
    return cost.quantize(QUANT_6, rounding=ROUND_HALF_UP)


def _decode_compilation_payload(raw_text: str) -> CompilationPayload:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get("clauses"), list):
        clause_types = {item.value.casefold(): item.value for item in ClauseType}
        for clause in data["clauses"]:
            if isinstance(clause, dict) and isinstance(clause.get("type"), str):
                clause["type"] = clause_types.get(clause["type"].casefold(), clause["type"])
    if isinstance(data, dict) and isinstance(data.get("rule"), str):
        rule_str = data["rule"].strip()
        if rule_str in {"true", "false", "null"} or rule_str.startswith(("[", "{", '"')):
            # Malformed JSON rule strings starting with [ or { must raise rather than pass as raw strings (M7).
            data["rule"] = json.loads(rule_str)
        else:
            try:
                parsed = json.loads(rule_str)
                if isinstance(parsed, (int, float)):
                    data["rule"] = parsed
            except json.JSONDecodeError:
                pass
    return CompilationPayload.model_validate(data)


class ModelRouter:
    """Single-call structured rule compiler with HTTP provider routing, fallback, and spend caps."""

    def __init__(
        self,
        spend_guard: SpendGuard,
        candidates: list[ModelCandidate],
        *,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.spend_guard = spend_guard
        self.candidates = list(candidates)
        self.max_output_tokens = max_output_tokens
        self.reasoning_effort = reasoning_effort
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client

    @classmethod
    def from_env(
        cls,
        spend_guard: SpendGuard,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> "ModelRouter":
        primary_provider = os.environ.get("LLM_PRIMARY_PROVIDER", "anthropic").strip().lower()
        primary_model = os.environ.get("LLM_PRIMARY_MODEL", "claude-sonnet-5-6").strip()
        fallback_provider = os.environ.get("LLM_FALLBACK_PROVIDER", "anthropic").strip().lower()
        fallback_model = os.environ.get("LLM_FALLBACK_MODEL", "claude-haiku-5-5").strip()

        keys = {
            "anthropic": os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            "openai": os.environ.get("OPENAI_API_KEY", "").strip(),
            "google": (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip(),
        }
        bases = {
            "anthropic": os.environ.get("ANTHROPIC_API_BASE", DEFAULT_ANTHROPIC_BASE_URL).rstrip("/"),
            "openai": os.environ.get("OPENAI_API_BASE", DEFAULT_OPENAI_BASE_URL).rstrip("/"),
            "google": os.environ.get("GEMINI_API_BASE", DEFAULT_GEMINI_BASE_URL).rstrip("/"),
        }

        candidates: list[ModelCandidate] = []
        seen: set[tuple[str, str]] = set()
        for provider, model in ((primary_provider, primary_model), (fallback_provider, fallback_model)):
            api_key = keys.get(provider, "")
            if api_key and model and (provider, model) not in seen:
                seen.add((provider, model))
                candidates.append(
                    ModelCandidate(
                        provider=provider,
                        model_id=model,
                        api_key=api_key,
                        base_url=bases[provider],
                    )
                )

        timeout_s = float(os.environ.get("LLM_TIMEOUT_SECONDS", "60.0"))
        return cls(
            spend_guard=spend_guard,
            candidates=candidates,
            timeout_seconds=timeout_s,
            http_client=http_client,
        )

    def _build_anthropic_request(
        self, candidate: ModelCandidate, system_prompt: str, user_prompt: str
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = f"{candidate.base_url}/v1/messages"
        headers = {
            "x-api-key": candidate.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "model": candidate.model_id,
            "max_tokens": self.max_output_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "output_config": {
                "effort": self.reasoning_effort,
                "format": {
                    "type": "json_schema",
                    "schema": ANTHROPIC_COMPILATION_SCHEMA,
                },
            },
        }
        return url, headers, body

    def _build_openai_request(
        self, candidate: ModelCandidate, system_prompt: str, user_prompt: str
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = f"{candidate.base_url}/v1/chat/completions"
        headers = {
            "authorization": f"Bearer {candidate.api_key}",
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "model": candidate.model_id,
            "max_completion_tokens": self.max_output_tokens,
            "reasoning_effort": self.reasoning_effort,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        return url, headers, body

    def _build_google_request(
        self, candidate: ModelCandidate, system_prompt: str, user_prompt: str
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = f"{candidate.base_url}/v1beta/models/{candidate.model_id}:generateContent"
        headers = {
            "x-goog-api-key": candidate.api_key,
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "maxOutputTokens": self.max_output_tokens,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": self.reasoning_effort.strip().upper()},
            },
        }
        return url, headers, body

    def _extract_usage_tokens(self, provider: str, data: dict[str, Any]) -> tuple[int, int, int, int, int] | None:
        if provider == "anthropic":
            usage = data.get("usage")
            if not isinstance(usage, dict):
                return None
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            cw_total = int(usage.get("cache_creation_input_tokens") or 0)
            cw_detail = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
            cw_1h = int((cw_detail or {}).get("ephemeral_1h_input_tokens") or 0)
            cw_5m = max(0, cw_total - cw_1h) if cw_total >= cw_1h else cw_total
            cr_tok = int(usage.get("cache_read_input_tokens") or 0)
            return in_tok, out_tok, cw_5m, cr_tok, cw_1h

        if provider == "openai":
            usage = data.get("usage")
            if not isinstance(usage, dict):
                return None
            prompt_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
            details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
            cr_tok = int((details or {}).get("cached_tokens") or 0)
            in_tok = max(0, prompt_tok - cr_tok)
            return in_tok, out_tok, 0, cr_tok, 0

        if provider == "google":
            usage = data.get("usageMetadata")
            if not isinstance(usage, dict):
                return None
            prompt_tok = int(usage.get("promptTokenCount") or 0)
            out_tok = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
            cr_tok = int(usage.get("cachedContentTokenCount") or 0)
            in_tok = max(0, prompt_tok - cr_tok)
            return in_tok, out_tok, 0, cr_tok, 0

        return None

    def _parse_provider_response(
        self, candidate: ModelCandidate, data: dict[str, Any]
    ) -> tuple[CompilationPayload, int, int, int, int, int]:
        if candidate.provider == "anthropic":
            stop_reason = data.get("stop_reason")
            if stop_reason is not None and stop_reason != "end_turn":
                raise ValueError(f"Anthropic response stopped with stop_reason={stop_reason!r}")
            blocks = data.get("content") or []
            text_parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            if not text_parts:
                raise ValueError("Anthropic response missing text content")
            raw_text = text_parts[-1]
            in_tok, out_tok, cw_tok, cr_tok, cw_1h = self._extract_usage_tokens("anthropic", data) or (0, 0, 0, 0, 0)
            return _decode_compilation_payload(raw_text), in_tok, out_tok, cw_tok, cr_tok, cw_1h

        if candidate.provider == "openai":
            choices = data.get("choices") or []
            if not choices:
                raise ValueError("OpenAI response missing choices")
            finish_reason = choices[0].get("finish_reason")
            if finish_reason is not None and finish_reason != "stop":
                raise ValueError(f"OpenAI response stopped with finish_reason={finish_reason!r}")
            raw_text = choices[0]["message"]["content"]
            in_tok, out_tok, cw_tok, cr_tok, cw_1h = self._extract_usage_tokens("openai", data) or (0, 0, 0, 0, 0)
            return _decode_compilation_payload(raw_text), in_tok, out_tok, cw_tok, cr_tok, cw_1h

        if candidate.provider == "google":
            cands = data.get("candidates") or []
            if not cands:
                raise ValueError("Google response missing candidates")
            finish_reason = cands[0].get("finishReason")
            if finish_reason is not None and finish_reason != "STOP":
                raise ValueError(f"Google response stopped with finishReason={finish_reason!r}")
            parts = cands[0].get("content", {}).get("parts", [])
            raw_text = "".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
            )
            in_tok, out_tok, cw_tok, cr_tok, cw_1h = self._extract_usage_tokens("google", data) or (0, 0, 0, 0, 0)
            return _decode_compilation_payload(raw_text), in_tok, out_tok, cw_tok, cr_tok, cw_1h

        raise ValueError(f"Unsupported provider {candidate.provider!r}")

    async def compile_rule(
        self,
        *,
        run_id: UUID,
        system_prompt: str,
        user_prompt: str,
    ) -> ModelCompileOutcome:
        if not self.candidates:
            raise ModelCallError("No model provider API keys are configured.")

        last_spend_reason: str | None = None
        last_error: str | None = None
        client_owned = self._external_client is None
        client = self._external_client or httpx.AsyncClient(timeout=self.timeout_seconds)

        try:
            for index, candidate in enumerate(self.candidates):
                estimated_usd = estimate_call_cost_usd(
                    candidate.provider,
                    candidate.model_id,
                    system_prompt,
                    user_prompt,
                    self.max_output_tokens,
                )
                reservation = await self.spend_guard.reserve_spend(
                    run_id=run_id,
                    provider=candidate.provider,
                    model_id=candidate.model_id,
                    estimated_usd=estimated_usd,
                )
                if not reservation.accepted:
                    last_spend_reason = reservation.rejection_reason
                    logger.warning(
                        "spend_reservation_rejected: run_id=%s provider=%s model=%s reason=%s",
                        run_id,
                        candidate.provider,
                        candidate.model_id,
                        reservation.rejection_reason,
                    )
                    continue

                assert reservation.reservation_id is not None
                res_id = reservation.reservation_id
                started = time.monotonic()

                if candidate.provider == "anthropic":
                    url, headers, body = self._build_anthropic_request(candidate, system_prompt, user_prompt)
                elif candidate.provider == "openai":
                    url, headers, body = self._build_openai_request(candidate, system_prompt, user_prompt)
                elif candidate.provider == "google":
                    url, headers, body = self._build_google_request(candidate, system_prompt, user_prompt)
                else:
                    await self.spend_guard.release_spend(reservation_id=res_id)
                    last_error = f"Unsupported provider {candidate.provider}"
                    continue

                try:
                    resp = await client.post(url, headers=headers, json=body, timeout=self.timeout_seconds)
                except httpx.TimeoutException as exc:
                    await self.spend_guard.mark_unknown_timeout(reservation_id=res_id)
                    last_error = f"{candidate.provider}/{candidate.model_id} timeout: {exc}"
                    logger.warning("model_call_timeout: %s", last_error)
                    continue
                except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
                    await self.spend_guard.mark_unknown_timeout(reservation_id=res_id)
                    last_error = f"{candidate.provider}/{candidate.model_id} transport error after request was sent: {exc}"
                    logger.warning("model_call_transport_error_unknown_outcome: %s", last_error)
                    continue
                except httpx.HTTPError as exc:
                    await self.spend_guard.release_spend(reservation_id=res_id)
                    last_error = f"{candidate.provider}/{candidate.model_id} transport error: {exc}"
                    logger.warning("model_call_transport_error: %s", last_error)
                    continue

                latency_ms = max(0, int((time.monotonic() - started) * 1000))

                if resp.status_code == 429 or resp.status_code >= 500:
                    await self.spend_guard.release_spend(reservation_id=res_id)
                    last_error = f"{candidate.provider}/{candidate.model_id} HTTP {resp.status_code}"
                    logger.warning("model_call_retryable_status: %s", last_error)
                    continue

                if resp.status_code >= 400:
                    await self.spend_guard.release_spend(reservation_id=res_id)
                    last_error = f"{candidate.provider}/{candidate.model_id} HTTP {resp.status_code}: {resp.text[:300]}"
                    logger.error("model_call_client_error: %s", last_error)
                    continue

                try:
                    raw_json = resp.json()
                    payload, in_tok, out_tok, cw_tok, cr_tok, cw_1h = self._parse_provider_response(candidate, raw_json)
                except Exception as exc:
                    # The provider responded 200 OK and likely billed us; settle conservatively.
                    fallback_cost = estimated_usd
                    try:
                        parsed_json = resp.json()
                        usage_tuple = self._extract_usage_tokens(candidate.provider, parsed_json)
                        if usage_tuple is not None:
                            u_in, u_out, u_cw, u_cr, u_cw1h = usage_tuple
                            if u_in or u_out or u_cw or u_cr or u_cw1h:
                                fallback_cost = compute_actual_cost_usd(
                                    candidate.provider,
                                    candidate.model_id,
                                    input_tokens=u_in,
                                    output_tokens=u_out,
                                    cache_creation_input_tokens=u_cw,
                                    cache_read_input_tokens=u_cr,
                                    cache_creation_1h_input_tokens=u_cw1h,
                                )
                    except Exception:
                        pass
                    await self.spend_guard.settle_spend(reservation_id=res_id, actual_usd=fallback_cost)
                    last_error = f"{candidate.provider}/{candidate.model_id} invalid JSON payload: {exc}"
                    logger.warning("model_call_invalid_payload: %s", last_error)
                    continue

                actual_usd = compute_actual_cost_usd(
                    candidate.provider,
                    candidate.model_id,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cache_creation_input_tokens=cw_tok,
                    cache_read_input_tokens=cr_tok,
                    cache_creation_1h_input_tokens=cw_1h,
                )
                await self.spend_guard.settle_spend(reservation_id=res_id, actual_usd=actual_usd)
                return ModelCompileOutcome(
                    payload=payload,
                    provider=candidate.provider,
                    model_id=candidate.model_id,
                    input_tokens=in_tok + cw_tok + cw_1h + cr_tok,
                    output_tokens=out_tok,
                    cost_usd=actual_usd,
                    latency_ms=latency_ms,
                    fallback_used=index > 0,
                )

            if last_spend_reason is not None and last_error is None:
                raise SpendCapExceededError(last_spend_reason)
            if last_spend_reason is not None and last_error is not None:
                raise SpendCapExceededError(
                    last_spend_reason,
                    message=f"Model call failed ({last_error}) and fallback hit spend cap ({last_spend_reason})",
                )
            raise ModelCallError(last_error or "All model providers failed.")
        finally:
            if client_owned:
                await client.aclose()
