"""HTTP ModelRouter with Anthropic primary/fallback, verified pricing, and atomic spend guard."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any
from uuid import UUID

import httpx

from contracts.schemas import (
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
ANTHROPIC_VERSION = "2023-06-01"
ONE_MILLION = Decimal("1000000")
QUANT_6 = Decimal("0.000001")

# Verified against Anthropic official pricing page (USD per 1M tokens) and HLD section 6.
# Haiku 5.5 uses <= 100k vs > 100k prompt length tiers.
MODEL_PRICING: dict[tuple[str, str], dict[str, Decimal]] = {
    ("anthropic", "claude-sonnet-5-6"): {
        "input": Decimal("2.00"),
        "output": Decimal("10.00"),
        "cache_write": Decimal("2.50"),
        "cache_read": Decimal("0.10"),
    },
    ("anthropic", "claude-haiku-5-5"): {
        "input": Decimal("0.10"),
        "output": Decimal("0.50"),
        "input_over_100k": Decimal("0.50"),
        "output_over_100k": Decimal("2.50"),
        "cache_write": Decimal("0.125"),
        "cache_read": Decimal("0.01"),
    },
    ("openai", "gpt-6-2-sol"): {
        "input": Decimal("2.00"),
        "output": Decimal("10.00"),
    },
    ("openai", "gpt-6-1-terra"): {
        "input": Decimal("1.00"),
        "output": Decimal("5.00"),
    },
    ("google", "gemini-4-hydrogen"): {
        "input": Decimal("1.50"),
        "output": Decimal("7.50"),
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


def estimate_prompt_tokens(system_prompt: str, user_prompt: str) -> int:
    """Conservative upper-bound token estimate counting system + user + source text."""
    total_chars = len(system_prompt) + len(user_prompt)
    return max(1, math.ceil(total_chars / 3) + 64)


def estimate_call_cost_usd(
    provider: str,
    model_id: str,
    system_prompt: str,
    user_prompt: str,
    max_output_tokens: int = MAX_OUTPUT_TOKENS,
) -> Decimal:
    """Compute conservative upper-bound reservation cost (HLD section 6).

    Values (prompt_tokens + max_output_tokens) at the model's output token rate so
    a billed call never exceeds its reservation and triggers spurious ESTIMATE_OVERRUN.
    """
    key = (provider.strip().lower(), model_id.strip().lower())
    rates = MODEL_PRICING.get(key)
    if rates is None:
        raise ValueError(f"Unknown model pricing for {provider}:{model_id}")
    est_prompt_tokens = estimate_prompt_tokens(system_prompt, user_prompt)
    out_rate = rates["output_over_100k"] if (est_prompt_tokens > 100_000 and "output_over_100k" in rates) else rates["output"]
    raw = (Decimal(est_prompt_tokens + max_output_tokens) * out_rate) / ONE_MILLION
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
) -> Decimal:
    key = (provider.strip().lower(), model_id.strip().lower())
    rates = MODEL_PRICING.get(key)
    if rates is None:
        raise ValueError(f"Unknown model pricing for {provider}:{model_id}")
    total_prompt = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
    over_100k = total_prompt > 100_000 and "input_over_100k" in rates
    in_rate = rates["input_over_100k"] if over_100k else rates["input"]
    out_rate = rates["output_over_100k"] if (over_100k and "output_over_100k" in rates) else rates["output"]
    cache_write_rate = rates.get("cache_write", in_rate)
    cache_read_rate = rates.get("cache_read", in_rate)

    cost = (
        Decimal(input_tokens) * in_rate
        + Decimal(output_tokens) * out_rate
        + Decimal(cache_creation_input_tokens) * cache_write_rate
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
    if isinstance(data, dict) and isinstance(data.get("rule"), str):
        rule_str = data["rule"].strip()
        if rule_str in {"true", "false", "null"} or rule_str.startswith("[") or rule_str.startswith('"'):
            try:
                data["rule"] = json.loads(rule_str)
            except json.JSONDecodeError:
                pass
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
                "thinkingConfig": {"thinkingLevel": self.reasoning_effort},
            },
        }
        return url, headers, body

    def _parse_provider_response(
        self, candidate: ModelCandidate, data: dict[str, Any]
    ) -> tuple[CompilationPayload, int, int, int, int]:
        if candidate.provider == "anthropic":
            blocks = data.get("content") or []
            text_parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            raw_text = "".join(text_parts)
            usage = data.get("usage") or {}
            in_tok = int(usage.get("input_tokens", 0))
            out_tok = int(usage.get("output_tokens", 0))
            cw_tok = int(usage.get("cache_creation_input_tokens") or 0)
            cr_tok = int(usage.get("cache_read_input_tokens") or 0)
            return _decode_compilation_payload(raw_text), in_tok, out_tok, cw_tok, cr_tok

        if candidate.provider == "openai":
            choices = data.get("choices") or []
            raw_text = choices[0]["message"]["content"] if choices else ""
            usage = data.get("usage") or {}
            in_tok = int(usage.get("prompt_tokens", 0))
            out_tok = int(usage.get("completion_tokens", 0))
            return _decode_compilation_payload(raw_text), in_tok, out_tok, 0, 0

        if candidate.provider == "google":
            cands = data.get("candidates") or []
            parts = cands[0]["content"]["parts"] if cands else []
            raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            usage = data.get("usageMetadata") or {}
            in_tok = int(usage.get("promptTokenCount", 0))
            out_tok = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
            return _decode_compilation_payload(raw_text), in_tok, out_tok, 0, 0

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
                    payload, in_tok, out_tok, cw_tok, cr_tok = self._parse_provider_response(candidate, raw_json)
                except Exception as exc:
                    # The provider responded 200 OK and likely billed us; settle conservatively.
                    fallback_cost = estimated_usd
                    try:
                        usage = resp.json().get("usage") or {}
                        if "input_tokens" in usage or "output_tokens" in usage:
                            fallback_cost = compute_actual_cost_usd(
                                candidate.provider,
                                candidate.model_id,
                                input_tokens=int(usage.get("input_tokens", 0)),
                                output_tokens=int(usage.get("output_tokens", 0)),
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
                )
                await self.spend_guard.settle_spend(reservation_id=res_id, actual_usd=actual_usd)
                return ModelCompileOutcome(
                    payload=payload,
                    provider=candidate.provider,
                    model_id=candidate.model_id,
                    input_tokens=in_tok + cw_tok + cr_tok,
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
