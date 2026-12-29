"""Release gate A4: model billing safeguards against stubbed providers. No real provider call."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from decimal import Decimal
from typing import Any, Callable

import httpx
import pytest
from flipcheck_api.errors import SpendCapExceededError
from flipcheck_api.model_router import (
    ModelCallError,
    ModelCandidate,
    ModelRouter,
    compute_actual_cost_usd,
    estimate_call_cost_usd,
)
from flipcheck_api.spend_guard import SpendGuard
from tests.api.conftest import CLAUSES, RULE, build_test_app, make_run_request_dict

SONNET = ("anthropic", "claude-sonnet-5-6")
HAIKU = ("anthropic", "claude-haiku-5-5")
SOL = ("openai", "gpt-6.2-sol")
GEMINI = ("google", "gemini-4-hydrogen")
LEAK = "PROVIDER-BODY-MARKER-7f3a"
DRAFT = json.dumps(
    {
        "abstain": False,
        "abstain_reason": "",
        "clauses": CLAUSES,
        "rule": json.dumps(RULE),
        "unmapped_sentences": [],
        "open_questions": [],
        "notes": "",
    }
)
GOOD_USAGE = {"input_tokens": 1000, "output_tokens": 200}
MISSING = object()

Handler = Callable[[httpx.Request], httpx.Response]


def anthropic_body(text: str = DRAFT, usage: Any = MISSING, stop_reason: str = "end_turn") -> dict[str, Any]:
    body: dict[str, Any] = {"stop_reason": stop_reason, "content": [{"type": "text", "text": text}]}
    if usage is not MISSING:
        body["usage"] = usage
    return body


def openai_body(usage: Any = MISSING) -> dict[str, Any]:
    body: dict[str, Any] = {"choices": [{"finish_reason": "stop", "message": {"content": DRAFT}}]}
    if usage is not MISSING:
        body["usage"] = usage
    return body


def google_body(usage: Any = MISSING) -> dict[str, Any]:
    body: dict[str, Any] = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": DRAFT}]}}]}
    if usage is not MISSING:
        body["usageMetadata"] = usage
    return body


def make_router(guard: Any, handler: Handler, *models: tuple[str, str]) -> ModelRouter:
    return ModelRouter(
        guard,
        [ModelCandidate(provider, model, "stub-key", "https://provider.invalid") for provider, model in models],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def by_model(responses: dict[str, Any], calls: list[str]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        response = responses[model]
        if isinstance(response, Exception):
            raise response
        return response

    return handler


async def add_run(db) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO runs (id, idempotency_key, request_hash, status, rule_text, sources_json,
                              output_var_json, input_fields_json, jurisdiction, period)
            VALUES (%s, %s, %s, 'AWAITING_APPROVAL', 't', '[]', '{}', '[]', 'MS', '2026-10')
            """,
            (run_id, str(run_id), "a" * 64),
        )
    return run_id


async def ledger(db) -> list[tuple[str, str, Decimal, Decimal | None]]:
    async with db.connection() as conn:
        cur = await conn.execute("SELECT model_id, status, estimated_usd, actual_usd FROM spend_ledger ORDER BY id")
        return [(r["model_id"], r["status"], r["estimated_usd"], r["actual_usd"]) for r in await cur.fetchall()]


async def compile_stub(router: ModelRouter, run_id: uuid.UUID):
    return await router.compile_rule(run_id=run_id, system_prompt="sys", user_prompt="usr")


def estimate(model: tuple[str, str]) -> Decimal:
    return estimate_call_cost_usd(*model, "sys", "usr")


UNUSABLE_USAGE = [
    pytest.param(SONNET, anthropic_body(), id="anthropic-absent"),
    pytest.param(SONNET, anthropic_body(usage=None), id="anthropic-null"),
    pytest.param(SONNET, anthropic_body(usage={}), id="anthropic-empty"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": 0, "output_tokens": 0}), id="anthropic-zero"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": 1000}), id="anthropic-no-output"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": 0, "output_tokens": 200}), id="anthropic-no-input"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": -5, "output_tokens": 200}), id="anthropic-negative"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": "1000", "output_tokens": 200}), id="anthropic-string"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": True, "output_tokens": 200}), id="anthropic-bool"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": 1.5, "output_tokens": 200}), id="anthropic-fraction"),
    pytest.param(SONNET, anthropic_body(usage={"input_tokens": 10**12, "output_tokens": 200}), id="anthropic-huge"),
    pytest.param(
        SONNET, anthropic_body(usage={**GOOD_USAGE, "cache_read_input_tokens": -900}), id="anthropic-negative-cache"
    ),
    pytest.param(
        SONNET,
        anthropic_body(
            usage={
                **GOOD_USAGE,
                "cache_creation_input_tokens": 10,
                "cache_creation": {"ephemeral_1h_input_tokens": 50},
            }
        ),
        id="anthropic-cache-part-exceeds-total",
    ),
    pytest.param(SONNET, anthropic_body(usage={**GOOD_USAGE, "cache_creation": 5000}), id="anthropic-cache-not-object"),
    pytest.param(SONNET, anthropic_body(usage={**GOOD_USAGE, "cache_creation": []}), id="anthropic-cache-empty-list"),
    pytest.param(SOL, openai_body(), id="openai-absent"),
    pytest.param(SOL, openai_body({"prompt_tokens": 0, "completion_tokens": 0}), id="openai-zero"),
    pytest.param(
        SOL,
        openai_body(
            {"prompt_tokens": 10, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 50}}
        ),
        id="openai-cached-exceeds-prompt",
    ),
    pytest.param(GEMINI, google_body(), id="google-absent"),
    pytest.param(GEMINI, google_body({"promptTokenCount": 500}), id="google-no-output"),
    pytest.param(
        GEMINI,
        google_body({"promptTokenCount": 10, "candidatesTokenCount": 5, "cachedContentTokenCount": 50}),
        id="google-cached-exceeds-prompt",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "body"), UNUSABLE_USAGE)
async def test_valid_draft_without_usable_usage_keeps_the_reservation(db, model, body):
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=body)

    guard = SpendGuard(db)
    outcome = await compile_stub(make_router(guard, handler, model, HAIKU), await add_run(db))

    held = estimate(model)
    assert calls == 1, "a usable draft must not trigger a second paid call"
    assert outcome.payload.rule == RULE
    assert outcome.cost_usd == held > 0
    assert await ledger(db) == [(model[1], "UNKNOWN_TIMEOUT", held, None)]
    assert await guard.get_spend_summary() == {"daily_spent": held, "global_spent": held}


@pytest.mark.asyncio
async def test_run_and_draft_step_show_the_held_cost(db):
    app = build_test_app(db, transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=anthropic_body())))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "no-usage"})
        assert resp.status_code == 201
        replay = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "no-usage"})
        assert replay.json()["id"] == resp.json()["id"]

    rows = await ledger(db)
    assert len(rows) == 1
    held = rows[0][2]
    assert Decimal(str(resp.json()["total_cost_usd"])) == held > 0
    async with db.connection() as conn:
        step = await (await conn.execute("SELECT cost_usd FROM run_steps WHERE step_type = 'DRAFT_LLM'")).fetchone()
    assert step["cost_usd"] == held


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        GOOD_USAGE,
        {**GOOD_USAGE, "cache_creation_input_tokens": None, "cache_read_input_tokens": None, "cache_creation": None},
    ],
)
async def test_usable_usage_still_settles_at_the_billed_amount(db, usage):
    router = make_router(SpendGuard(db), lambda _r: httpx.Response(200, json=anthropic_body(usage=usage)), SONNET)
    outcome = await compile_stub(router, await add_run(db))
    billed = compute_actual_cost_usd(*SONNET, input_tokens=1000, output_tokens=200)
    assert outcome.cost_usd == billed
    assert await ledger(db) == [(SONNET[1], "SETTLED", estimate(SONNET), billed)]


BILLED = compute_actual_cost_usd(*SONNET, input_tokens=1000, output_tokens=200)
INVALID_PAID = [
    pytest.param(lambda: httpx.Response(200, text=f"<html>{LEAK}"), None, "INVALID_PAYLOAD", id="body-not-json"),
    pytest.param(lambda: httpx.Response(200, json=[LEAK]), None, "INVALID_PAYLOAD", id="body-not-object"),
    pytest.param(
        lambda: httpx.Response(200, json=anthropic_body(LEAK, GOOD_USAGE)), BILLED, "INVALID_PAYLOAD", id="draft-not-json"
    ),
    pytest.param(
        lambda: httpx.Response(200, json=anthropic_body(json.dumps({"abstain": LEAK}), GOOD_USAGE)),
        BILLED,
        "INVALID_PAYLOAD",
        id="draft-wrong-schema",
    ),
    pytest.param(
        lambda: httpx.Response(200, json=anthropic_body(LEAK)), None, "INVALID_PAYLOAD", id="draft-not-json-no-usage"
    ),
    pytest.param(
        lambda: httpx.Response(200, json=anthropic_body(DRAFT[:40], GOOD_USAGE, "max_tokens")),
        BILLED,
        "TRUNCATED_OUTPUT",
        id="truncated",
    ),
    pytest.param(
        lambda: httpx.Response(200, json=anthropic_body(DRAFT, GOOD_USAGE, LEAK)),
        BILLED,
        "INCOMPLETE_OUTPUT",
        id="unknown-stop-reason",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("respond", "billed", "reason"), INVALID_PAID)
async def test_invalid_paid_payload_stays_counted_and_is_sanitized(db, caplog, respond, billed, reason):
    caplog.set_level(logging.DEBUG)
    guard = SpendGuard(db)
    with pytest.raises(ModelCallError) as err:
        await compile_stub(make_router(guard, lambda _r: respond(), SONNET), await add_run(db))

    assert str(err.value) == f"anthropic/claude-sonnet-5-6 HTTP 200 {reason}"
    assert err.value.__cause__ is None and err.value.__context__ is None
    assert LEAK not in caplog.text
    status = "UNKNOWN_TIMEOUT" if billed is None else "SETTLED"
    assert await ledger(db) == [(SONNET[1], status, estimate(SONNET), billed)]
    assert (await guard.get_spend_summary())["global_spent"] == (billed or estimate(SONNET))


@pytest.mark.asyncio
async def test_fallback_after_invalid_paid_payload_reserves_separately(db):
    calls: list[str] = []
    responses = {
        SONNET[1]: httpx.Response(200, json=anthropic_body("nope")),
        HAIKU[1]: httpx.Response(200, json=anthropic_body(usage=GOOD_USAGE)),
    }
    outcome = await compile_stub(make_router(SpendGuard(db), by_model(responses, calls), SONNET, HAIKU), await add_run(db))
    assert calls == [SONNET[1], HAIKU[1]]
    assert outcome.fallback_used
    assert await ledger(db) == [
        (SONNET[1], "UNKNOWN_TIMEOUT", estimate(SONNET), None),
        (HAIKU[1], "SETTLED", estimate(HAIKU), outcome.cost_usd),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "reason"),
    [
        ("run_cap_usd", "RUN_CAP_EXCEEDED"),
        ("daily_cap_usd", "DAILY_CAP_EXCEEDED"),
        ("global_cap_usd", "GLOBAL_CAP_EXCEEDED"),
    ],
)
async def test_fallback_is_refused_when_held_spend_fills_a_cap(db, cap, reason):
    calls: list[str] = []
    guard = SpendGuard(db, **{cap: estimate(SONNET) + estimate(HAIKU) - Decimal("0.000001")})
    responses = {SONNET[1]: httpx.Response(200, json=anthropic_body(LEAK))}
    with pytest.raises(SpendCapExceededError) as err:
        await compile_stub(make_router(guard, by_model(responses, calls), SONNET, HAIKU), await add_run(db))
    assert err.value.reason == reason
    assert "INVALID_PAYLOAD" in str(err.value) and LEAK not in str(err.value)
    assert calls == [SONNET[1]]
    assert [row[1] for row in await ledger(db)] == ["UNKNOWN_TIMEOUT"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "status", "message"),
    [
        (httpx.Response(429, text=LEAK), "RELEASED", "HTTP 429 RATE_LIMITED"),
        (httpx.Response(503, text=LEAK), "RELEASED", "HTTP 503 PROVIDER_UNAVAILABLE"),
        (httpx.Response(529, text=LEAK), "RELEASED", "HTTP 529 PROVIDER_UNAVAILABLE"),
        (httpx.Response(500, text=LEAK), "UNKNOWN_TIMEOUT", "HTTP 500 PROVIDER_ERROR"),
        (httpx.Response(502, text=LEAK), "UNKNOWN_TIMEOUT", "HTTP 502 PROVIDER_ERROR"),
        (httpx.Response(504, text=LEAK), "UNKNOWN_TIMEOUT", "HTTP 504 PROVIDER_ERROR"),
        (httpx.InvalidURL(LEAK), "RELEASED", "not sent INVALID_URL"),
        (httpx.Response(400, text=LEAK), "RELEASED", "HTTP 400 REQUEST_REJECTED"),
        (httpx.Response(401, text=LEAK), "RELEASED", "HTTP 401 REQUEST_REJECTED"),
        (httpx.ConnectError(LEAK), "RELEASED", "no response NOT_SENT"),
        (httpx.ReadTimeout(LEAK), "UNKNOWN_TIMEOUT", "no response TIMEOUT"),
        (httpx.ReadError(LEAK), "UNKNOWN_TIMEOUT", "no response CONNECTION_LOST"),
        (httpx.WriteError(LEAK), "UNKNOWN_TIMEOUT", "no response CONNECTION_LOST"),
        (httpx.DecodingError(LEAK), "UNKNOWN_TIMEOUT", "no response CONNECTION_LOST"),
    ],
    ids=["429", "503", "529", "500", "502", "504", "invalid-url", "400", "401", "connect", "timeout", "read", "write", "undecodable-body"],
)
async def test_provider_failure_message_and_ledger_state(db, caplog, result, status, message):
    caplog.set_level(logging.DEBUG)
    router = make_router(SpendGuard(db), by_model({SONNET[1]: result}, []), SONNET)
    with pytest.raises(ModelCallError) as err:
        await compile_stub(router, await add_run(db))
    assert str(err.value) == f"anthropic/claude-sonnet-5-6 {message}"
    assert err.value.__cause__ is None and err.value.__context__ is None
    assert LEAK not in caplog.text
    assert await ledger(db) == [(SONNET[1], status, estimate(SONNET), None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "respond",
    [
        lambda: httpx.Response(400, json={"error": {"message": LEAK}}),
        lambda: httpx.Response(200, json=anthropic_body(json.dumps({"abstain": LEAK}), GOOD_USAGE)),
    ],
    ids=["client-error", "invalid-draft"],
)
async def test_provider_text_never_reaches_api_steps_or_logs(db, caplog, respond):
    caplog.set_level(logging.DEBUG)
    app = build_test_app(db, transport=httpx.MockTransport(lambda _r: respond()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/runs", json=make_run_request_dict(), headers={"Idempotency-Key": "leak"})
    assert resp.status_code == 502
    assert resp.json()["code"] == "MODEL_PROVIDER_ERROR"
    assert LEAK not in resp.text and LEAK not in caplog.text
    async with db.connection() as conn:
        steps = await (await conn.execute("SELECT error_text, payload_json::text AS payload FROM run_steps")).fetchall()
    assert any("claude-" in (step["error_text"] or "") for step in steps)
    assert LEAK not in str(steps)


@pytest.mark.asyncio
async def test_every_failed_attempt_is_named(db):
    calls: list[str] = []
    responses = {SONNET[1]: httpx.Response(429), HAIKU[1]: httpx.Response(500)}
    with pytest.raises(ModelCallError) as err:
        await compile_stub(make_router(SpendGuard(db), by_model(responses, calls), SONNET, HAIKU), await add_run(db))
    assert "claude-sonnet-5-6 HTTP 429" in str(err.value)
    assert "claude-haiku-5-5 HTTP 500" in str(err.value)


@pytest.mark.asyncio
async def test_no_key_and_unknown_price_never_reserve_or_call(db, monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request may be sent")

    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    run_id = await add_run(db)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ModelCallError, match="No model provider API keys"):
        await compile_stub(ModelRouter.from_env(SpendGuard(db), http_client=client), run_id)

    # A price-table gap is a configuration error: it stops the call instead of silently using the fallback.
    with pytest.raises(ModelCallError) as err:
        await compile_stub(make_router(SpendGuard(db), handler, ("anthropic", "unpriced"), HAIKU), run_id)
    assert str(err.value) == "anthropic/unpriced not sent UNKNOWN_PRICE"
    assert await ledger(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", ["run_cap_usd", "daily_cap_usd", "global_cap_usd"])
async def test_concurrent_calls_never_exceed_a_cap(db, cap):
    limit = estimate(SONNET) * Decimal("2.5")
    guard = SpendGuard(db, **{cap: limit})
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=anthropic_body())

    router = make_router(guard, handler, SONNET)  # type: ignore[arg-type]
    shared = await add_run(db)
    runs = [shared if cap == "run_cap_usd" else await add_run(db) for _ in range(12)]
    results = await asyncio.gather(*(compile_stub(router, run_id) for run_id in runs), return_exceptions=True)

    assert calls == 2
    assert sum(isinstance(result, SpendCapExceededError) for result in results) == 10
    assert (await guard.get_spend_summary())["global_spent"] == estimate(SONNET) * 2 <= limit


@pytest.mark.asyncio
async def test_reservation_is_committed_before_the_request(db):
    seen: list[str] = []

    async def handler(_request: httpx.Request) -> httpx.Response:
        seen.extend(row[1] for row in await ledger(db))
        return httpx.Response(200, json=anthropic_body(usage=GOOD_USAGE))

    await compile_stub(make_router(SpendGuard(db), handler, SONNET), await add_run(db))  # type: ignore[arg-type]
    assert seen == ["RESERVED"]


@pytest.mark.asyncio
async def test_draft_without_usage_survives_a_reservation_already_expired_by_the_reaper(db):
    async def handler(_request: httpx.Request) -> httpx.Response:
        async with db.transaction() as conn:
            await conn.execute("UPDATE spend_ledger SET status = 'UNKNOWN_TIMEOUT' WHERE status = 'RESERVED'")
        return httpx.Response(200, json=anthropic_body())

    outcome = await compile_stub(make_router(SpendGuard(db), handler, SONNET), await add_run(db))  # type: ignore[arg-type]
    assert outcome.cost_usd == estimate(SONNET)
    assert await ledger(db) == [(SONNET[1], "UNKNOWN_TIMEOUT", estimate(SONNET), None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", ["run_cap_usd", "daily_cap_usd", "global_cap_usd"])
@pytest.mark.parametrize("fits", [True, False])
async def test_fallback_after_a_held_5xx_counts_the_held_amount(db, cap, fits):
    calls: list[str] = []
    both = estimate(SONNET) + estimate(HAIKU)
    guard = SpendGuard(db, **{cap: both if fits else both - Decimal("0.000001")})
    responses = {
        SONNET[1]: httpx.Response(500, text=LEAK),
        HAIKU[1]: httpx.Response(200, json=anthropic_body(usage=GOOD_USAGE)),
    }
    router = make_router(guard, by_model(responses, calls), SONNET, HAIKU)
    run_id = await add_run(db)
    if fits:
        assert (await compile_stub(router, run_id)).fallback_used
        assert calls == [SONNET[1], HAIKU[1]]
        assert [row[1] for row in await ledger(db)] == ["UNKNOWN_TIMEOUT", "SETTLED"]
    else:
        with pytest.raises(SpendCapExceededError) as err:
            await compile_stub(router, run_id)
        assert LEAK not in str(err.value)
        assert calls == [SONNET[1]]
        assert [row[1] for row in await ledger(db)] == ["UNKNOWN_TIMEOUT"]


@pytest.mark.asyncio
async def test_malformed_base_url_is_released_and_sanitized(db, caplog):
    caplog.set_level(logging.DEBUG)
    router = ModelRouter(
        SpendGuard(db),
        [ModelCandidate(*SONNET, "stub-key", f"https://{LEAK}:not-a-port")],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))),
    )
    with pytest.raises(ModelCallError) as err:
        await compile_stub(router, await add_run(db))
    assert str(err.value) == "anthropic/claude-sonnet-5-6 not sent INVALID_URL"
    assert err.value.__cause__ is None and err.value.__context__ is None
    assert LEAK not in caplog.text
    assert [row[1] for row in await ledger(db)] == ["RELEASED"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 429, 503])
async def test_late_error_after_the_reaper_expired_the_reservation_stays_held(db, status):
    async def handler(_request: httpx.Request) -> httpx.Response:
        async with db.transaction() as conn:
            await conn.execute("UPDATE spend_ledger SET status = 'UNKNOWN_TIMEOUT' WHERE status = 'RESERVED'")
        return httpx.Response(status, text=LEAK)

    with pytest.raises(ModelCallError) as err:
        await compile_stub(make_router(SpendGuard(db), handler, SONNET), await add_run(db))  # type: ignore[arg-type]
    assert f"HTTP {status}" in str(err.value) and LEAK not in str(err.value)
    assert await ledger(db) == [(SONNET[1], "UNKNOWN_TIMEOUT", estimate(SONNET), None)]


@pytest.mark.asyncio
async def test_release_still_refuses_settled_or_unknown_reservations(db):
    guard = SpendGuard(db)
    reservation = await guard.reserve_spend(
        run_id=await add_run(db), provider=SONNET[0], model_id=SONNET[1], estimated_usd=Decimal("0.05")
    )
    assert reservation.reservation_id is not None
    await guard.settle_spend(reservation_id=reservation.reservation_id, actual_usd=Decimal("0.04"))
    for reservation_id in (reservation.reservation_id, 999_999):
        with pytest.raises(ValueError):
            await guard.release_spend(reservation_id=reservation_id)


@pytest.mark.asyncio
async def test_provider_name_is_normalized_for_dispatch_and_pricing(db):
    router = make_router(
        SpendGuard(db), lambda _r: httpx.Response(200, json=anthropic_body(usage=GOOD_USAGE)), (" Anthropic ", SONNET[1])
    )
    outcome = await compile_stub(router, await add_run(db))
    assert (outcome.provider, outcome.cost_usd) == ("anthropic", BILLED)
    assert await ledger(db) == [(SONNET[1], "SETTLED", estimate(SONNET), BILLED)]


def test_same_primary_and_fallback_is_one_candidate(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stub-key")
    for role in ("PRIMARY", "FALLBACK"):
        monkeypatch.setenv(f"LLM_{role}_PROVIDER", "anthropic")
        monkeypatch.setenv(f"LLM_{role}_MODEL", "claude-sonnet-5-6")
    router = ModelRouter.from_env(spend_guard=None)  # type: ignore[arg-type]
    assert [(c.provider, c.model_id) for c in router.candidates] == [SONNET]
