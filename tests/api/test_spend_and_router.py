"""Tests for ModelRouter, Anthropic HTTP request format, pricing, fallback, and SpendGuard."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import httpx
import pytest
from contracts.schemas import GLOBAL_SPEND_CAP_USD, MAX_OUTPUT_TOKENS
from flipcheck_api.model_router import (
    ANTHROPIC_VERSION,
    ModelCandidate,
    ModelRouter,
    compute_actual_cost_usd,
    estimate_call_cost_usd,
)
from flipcheck_api.spend_guard import SpendGuard
from tests.api.conftest import (
    CLAUSES,
    RULE,
    build_test_app,
    make_run_request_dict,
)


def _has_recursive_ref(obj: object) -> bool:
    if isinstance(obj, dict):
        if "$ref" in obj:
            return True
        return any(_has_recursive_ref(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_recursive_ref(v) for v in obj)
    return False


def test_model_router_from_env_with_only_anthropic_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-only")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("LLM_PRIMARY_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_PRIMARY_MODEL", raising=False)
    monkeypatch.delenv("LLM_FALLBACK_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_FALLBACK_MODEL", raising=False)

    router = ModelRouter.from_env(spend_guard=None)  # type: ignore[arg-type]
    assert [(c.provider, c.model_id) for c in router.candidates] == [
        ("anthropic", "claude-sonnet-5-6"),
        ("anthropic", "claude-haiku-5-5"),
    ]


def test_anthropic_pricing_and_source_token_estimation():
    # Sonnet 5.6: $2.00 / $10.00 per MTok
    assert compute_actual_cost_usd("anthropic", "claude-sonnet-5-6", input_tokens=500_000, output_tokens=100_000) == Decimal(
        "2.000000"
    )
    # Haiku 5.5 <= 100k: $0.10 / $0.50 per MTok; > 100k: $0.50 / $2.50 per MTok
    assert compute_actual_cost_usd("anthropic", "claude-haiku-5-5", input_tokens=10_000, output_tokens=2_000) == Decimal(
        "0.002000"
    )
    assert compute_actual_cost_usd("anthropic", "claude-haiku-5-5", input_tokens=150_000, output_tokens=2_000) == Decimal(
        "0.080000"
    )

    small_est = estimate_call_cost_usd("anthropic", "claude-sonnet-5-6", "sys", "short")
    large_est = estimate_call_cost_usd("anthropic", "claude-sonnet-5-6", "sys", "x" * 24_000)
    assert large_est > small_est


@pytest.mark.asyncio
async def test_anthropic_request_format_and_structured_output_schema(db):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "abstain": False,
                                "abstain_reason": "",
                                "clauses": CLAUSES,
                                "rule": json.dumps(RULE),
                                "unmapped_sentences": [],
                                "open_questions": [],
                                "notes": "",
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
        )

    router = ModelRouter(
        SpendGuard(db),
        [ModelCandidate("anthropic", "claude-sonnet-5-6", "ant-key-123", "https://api.anthropic.com")],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    run_id = uuid.uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period, lease_owner, lease_expires_at)
            VALUES (%s, %s, %s, 'DRAFTING', 't', '[]', '{}', '[]', 'MS', '2026-10', 'w', NOW() + interval '5 minutes')
            """,
            (run_id, str(run_id), "a" * 64),
        )

    outcome = await router.compile_rule(run_id=run_id, system_prompt="sys", user_prompt="usr")
    assert outcome.model_id == "claude-sonnet-5-6"
    assert outcome.payload.rule == RULE
    assert outcome.cost_usd == Decimal("0.004000")

    req = captured[0]
    assert req["url"] == "https://api.anthropic.com/v1/messages"
    assert req["headers"]["x-api-key"] == "ant-key-123"
    assert req["headers"]["anthropic-version"] == ANTHROPIC_VERSION
    body = req["body"]
    assert body["max_tokens"] == MAX_OUTPUT_TOKENS
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    schema = body["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert not _has_recursive_ref(schema)


@pytest.mark.asyncio
async def test_fallback_on_429_and_release_exclusion(db):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body["model"])
        if body["model"] == "claude-sonnet-5-6":
            return httpx.Response(429, json={"error": {"type": "rate_limit_error"}})
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "abstain": False,
                                "abstain_reason": "",
                                "clauses": CLAUSES,
                                "rule": json.dumps(RULE),
                                "unmapped_sentences": [],
                                "open_questions": [],
                                "notes": "",
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 1000, "output_tokens": 500},
            },
        )

    app = build_test_app(db, transport=httpx.MockTransport(handler))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "fb-429"})
        assert resp.status_code == 201
        assert calls == ["claude-sonnet-5-6", "claude-haiku-5-5"]

    async with db.connection() as conn:
        cur = await conn.execute("SELECT model_id, status, actual_usd FROM spend_ledger ORDER BY id ASC")
        rows = await cur.fetchall()
    assert [(r["model_id"], r["status"]) for r in rows] == [
        ("claude-sonnet-5-6", "RELEASED"),
        ("claude-haiku-5-5", "SETTLED"),
    ]
    summary = await SpendGuard(db).get_spend_summary()
    # RELEASED row excluded from daily/global spend
    assert summary["global_spent"] == Decimal("0.000350")


@pytest.mark.asyncio
async def test_timeout_marks_unknown_timeout_and_reconciles(db):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["model"] == "claude-sonnet-5-6":
            raise httpx.ReadTimeout("provider read timed out")
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "abstain": False,
                                "abstain_reason": "",
                                "clauses": CLAUSES,
                                "rule": json.dumps(RULE),
                                "unmapped_sentences": [],
                                "open_questions": [],
                                "notes": "",
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
        )

    guard = SpendGuard(db)
    app = build_test_app(db, transport=httpx.MockTransport(handler), spend_guard=guard)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "to-1"})
        assert resp.status_code == 201

    timeouts = await guard.list_unknown_timeouts()
    assert len(timeouts) == 1
    assert timeouts[0]["model_id"] == "claude-sonnet-5-6"

    reconciled = await guard.reconcile_timeout_spend(reservation_id=timeouts[0]["id"], actual_usd=Decimal("0.012345"))
    assert reconciled["status"] == "SETTLED"
    assert Decimal(reconciled["actual_usd"]) == Decimal("0.012345")


@pytest.mark.asyncio
async def test_spend_cap_halts_run_and_80_percent_alert_fires(db):
    alerts: list[tuple[Decimal, Decimal]] = []
    guard = SpendGuard(db, on_global_alert=lambda g, t: alerts.append((g, t)))

    # Seed an old run with $8.00 spend so 80% global alert triggers on next reservation,
    # then fill global cap ($10.00) to trigger HALTED_SPEND_CAP on /runs
    seed_run = uuid.uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period)
            VALUES (%s, %s, %s, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', 'MS', '2026-10')
            """,
            (seed_run, str(seed_run), "b" * 64),
        )
        await conn.execute(
            """
            INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, actual_usd, status, expires_at, created_at, settled_at)
            VALUES (%s, 'anthropic', 'claude-sonnet-5-6', 8.00, 8.00, 'SETTLED', NOW(), NOW() - interval '2 days', NOW() - interval '2 days')
            """,
            (seed_run,),
        )

    app = build_test_app(db, spend_guard=guard)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ok_resp = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "alert-1"})
        assert ok_resp.status_code == 201
        assert len(alerts) >= 1
        assert alerts[0][0] >= Decimal("8.00")
        assert alerts[0][1] == GLOBAL_SPEND_CAP_USD * Decimal("0.80")

        # Now push global spend right to $10.00 to trigger HALTED_SPEND_CAP
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, actual_usd, status, expires_at, created_at, settled_at)
                VALUES (%s, 'anthropic', 'claude-sonnet-5-6', 1.999999, 1.999999, 'SETTLED', NOW(), NOW(), NOW())
                """,
                (seed_run,),
            )

        halted = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "halt-1"})
        assert halted.status_code == 402
        assert halted.json()["code"] == "SPEND_CAP_EXCEEDED"

    async with db.connection() as conn:
        cur = await conn.execute("SELECT status FROM runs WHERE idempotency_key = 'halt-1'")
        row = await cur.fetchone()
    assert row is not None
    assert row["status"] == "HALTED_SPEND_CAP"


def test_h5_and_m7_provider_models_params_thought_parts_and_pricing():
    """H5 + M7-API: verified OpenAI/Google/Anthropic model IDs, uppercase thinkingLevel, thought filtering, stop_reason, Haiku cache scaling."""
    from flipcheck_api.model_router import MODEL_PRICING, _decode_compilation_payload

    assert ("openai", "gpt-6.2-sol") in MODEL_PRICING
    assert ("openai", "gpt-6.1-terra") in MODEL_PRICING
    assert ("openai", "gpt-6-2-sol") not in MODEL_PRICING
    assert ("openai", "gpt-6-1-terra") not in MODEL_PRICING

    # H5: Haiku 5.5 >100k scales cache_write (5x: 0.625/M) and cache_read (5x: 0.05/M)
    assert compute_actual_cost_usd(
        "anthropic",
        "claude-haiku-5-5",
        input_tokens=1,
        output_tokens=0,
        cache_creation_input_tokens=150_000,
    ) == Decimal("0.093751")
    assert compute_actual_cost_usd(
        "anthropic",
        "claude-haiku-5-5",
        input_tokens=1,
        output_tokens=0,
        cache_read_input_tokens=150_000,
    ) == Decimal("0.007501")

    router = ModelRouter(
        SpendGuard(None),  # type: ignore[arg-type]
        [ModelCandidate("google", "gemini-4-hydrogen", "g-key", "https://generativelanguage.googleapis.com")],
    )
    _url, _headers, body = router._build_google_request(router.candidates[0], "sys", "usr")
    assert body["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MEDIUM"

    # Google response with thought=True part must skip thought text and include thoughtsTokenCount
    valid_payload = {
        "abstain": False,
        "abstain_reason": "",
        "clauses": CLAUSES,
        "rule": json.dumps(RULE),
        "unmapped_sentences": [],
        "open_questions": [],
        "notes": "",
    }
    google_resp = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {"thought": True, "text": "Let me think step by step..."},
                        {"text": json.dumps(valid_payload)},
                    ]
                },
            }
        ],
        "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 100, "thoughtsTokenCount": 200},
    }
    parsed, in_tok, out_tok, _cw, _cr, _cw_1h = router._parse_provider_response(router.candidates[0], google_resp)
    assert parsed.rule == RULE
    assert in_tok == 500
    assert out_tok == 300

    # Non-STOP finishReason rejected
    with pytest.raises(ValueError, match="finishReason"):
        router._parse_provider_response(
            router.candidates[0],
            {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "{}"}]}}]},
        )

    # Anthropic non-end_turn stop_reason rejected
    ant_cand = ModelCandidate("anthropic", "claude-sonnet-5-6", "a-key", "https://api.anthropic.com")
    with pytest.raises(ValueError, match="stop_reason"):
        router._parse_provider_response(
            ant_cand,
            {"stop_reason": "max_tokens", "content": [{"type": "text", "text": json.dumps(valid_payload)}], "usage": {}},
        )

    # M7-API: rule string starting with [ or { that fails json.loads must raise
    with pytest.raises(ValueError):
        _decode_compilation_payload(json.dumps({**valid_payload, "rule": "[1, 2"}))
    with pytest.raises(ValueError):
        _decode_compilation_payload(json.dumps({**valid_payload, "rule": "{broken"}))


@pytest.mark.asyncio
async def test_h6_haiku_100k_cliff_and_invalid_payload_cache_settlement(db):
    """H6: Haiku 5.5 100k cliff reservation safety margin and invalid 200 JSON cache usage settlement."""
    # Dense 100k-char prompt near Haiku 5.5 cliff must reserve at >100k rate so 100,001 actual never overruns
    dense_prompt = "x" * 100_000
    est_usd = estimate_call_cost_usd("anthropic", "claude-haiku-5-5", "sys", dense_prompt, max_output_tokens=2500)
    actual_over_cliff = compute_actual_cost_usd(
        "anthropic", "claude-haiku-5-5", input_tokens=100_001, output_tokens=2500
    )
    assert est_usd >= actual_over_cliff

    # Invalid 200 JSON response with cache_creation_input_tokens settles full cache cost
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "not valid json"}],
                "usage": {
                    "input_tokens": 200,
                    "output_tokens": 100,
                    "cache_creation_input_tokens": 50_000,
                },
            },
        )

    run_id = uuid.uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period, lease_owner, lease_expires_at)
            VALUES (%s, %s, %s, 'DRAFTING', 't', '[]', '{}', '[]', 'MS', '2026-10', 'w', NOW() + interval '5 minutes')
            """,
            (run_id, str(run_id), "e" * 64),
        )

    router = ModelRouter(
        SpendGuard(db),
        [ModelCandidate("anthropic", "claude-sonnet-5-6", "k", "https://api.anthropic.com")],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(Exception):
        await router.compile_rule(run_id=run_id, system_prompt="sys", user_prompt="usr")

    async with db.connection() as conn:
        row = await (await conn.execute("SELECT status, actual_usd FROM spend_ledger WHERE run_id = %s", (run_id,))).fetchone()
    assert row["status"] == "SETTLED"
    # 50k cache write ($2.50/M = $0.125) + 200 in ($0.0004) + 100 out ($0.001) = $0.126400
    assert Decimal(row["actual_usd"]) == Decimal("0.126400")


@pytest.mark.asyncio
async def test_h11_and_l4_spend_guard_alert_isolation_and_reconcile(db, caplog):
    """H11: on_global_alert failure must not roll back SETTLED; L4: reconcile_timeout_spend logs overrun & alerts."""
    seed_run_id = uuid.uuid4()
    run_id = uuid.uuid4()
    async with db.transaction() as conn:
        for rid, key, h in ((seed_run_id, "seed-h11", "f" * 64), (run_id, "run-h11", "0" * 64)):
            await conn.execute(
                """
                INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                                  output_var_json, input_fields_json, jurisdiction, period)
                VALUES (%s, %s, %s, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', 'MS', '2026-10')
                """,
                (rid, key, h),
            )
        await conn.execute(
            """
            INSERT INTO spend_ledger (run_id, provider, model_id, estimated_usd, actual_usd, status, expires_at, created_at, settled_at)
            VALUES (%s, 'anthropic', 'claude-sonnet-5-6', 8.00, 8.00, 'SETTLED', NOW(), NOW() - interval '2 days', NOW() - interval '2 days')
            """,
            (seed_run_id,),
        )

    def broken_alert(_g: Decimal, _t: Decimal) -> None:
        raise RuntimeError("alert webhook down")

    guard_broken = SpendGuard(db, on_global_alert=broken_alert)
    res = await guard_broken.reserve_spend(
        run_id=run_id, provider="anthropic", model_id="claude-sonnet-5-6", estimated_usd=Decimal("0.05")
    )
    assert res.accepted
    await guard_broken.settle_spend(reservation_id=res.reservation_id, actual_usd=Decimal("0.04"))
    async with db.connection() as conn:
        s_row = await (await conn.execute("SELECT status, actual_usd FROM spend_ledger WHERE id = %s", (res.reservation_id,))).fetchone()
    assert s_row["status"] == "SETTLED"
    assert Decimal(s_row["actual_usd"]) == Decimal("0.040000")

    # L4: reconcile_timeout_spend logs overrun and fires global alert
    alerts: list[tuple[Decimal, Decimal]] = []
    guard_ok = SpendGuard(db, on_global_alert=lambda g, t: alerts.append((g, t)))
    res_to = await guard_ok.reserve_spend(
        run_id=run_id, provider="anthropic", model_id="claude-sonnet-5-6", estimated_usd=Decimal("0.01")
    )
    assert res_to.accepted
    await guard_ok.mark_unknown_timeout(reservation_id=res_to.reservation_id)
    alerts.clear()
    with caplog.at_level("WARNING"):
        rec = await guard_ok.reconcile_timeout_spend(reservation_id=res_to.reservation_id, actual_usd=Decimal("0.02"))
    assert rec["status"] == "SETTLED"
    assert any("spend_estimate_overrun" in m for m in caplog.messages)
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_m5_run_total_cost_includes_timed_out_and_failed_attempts(db):
    """M5: runs.total_cost_usd must include UNKNOWN_TIMEOUT and failed billed attempts."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["model"] == "claude-sonnet-5-6":
            raise httpx.ReadTimeout("timeout on primary")
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "abstain": False,
                                "abstain_reason": "",
                                "clauses": CLAUSES,
                                "rule": json.dumps(RULE),
                                "unmapped_sentences": [],
                                "open_questions": [],
                                "notes": "",
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
        )

    app = build_test_app(db, transport=httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "m5-1"})
        assert resp.status_code == 201
        run_data = resp.json()
        run_id = run_data["id"]

        async with db.connection() as conn:
            summary = await conn.execute(
                "SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) AS s FROM spend_ledger WHERE run_id = %s AND status IN ('RESERVED','SETTLED','UNKNOWN_TIMEOUT')",
                (run_id,),
            )
            expected_total = Decimal(str((await summary.fetchone())["s"]))
        assert Decimal(str(run_data["total_cost_usd"])) == expected_total
        assert expected_total > Decimal("0.01")
        fetched = (await client.get(f"/runs/{run_id}")).json()
        assert Decimal(str(fetched["total_cost_usd"])) == expected_total
