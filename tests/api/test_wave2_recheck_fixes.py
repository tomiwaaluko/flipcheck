"""Regression tests for the additive evidence API and Wave-2 server defects."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import zipfile
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from contracts.schemas import EngineVariablesResponse
import flipcheck_api.worker as worker_module
from flipcheck_api.model_router import ModelCandidate, ModelRouter
from flipcheck_api.app import create_app
from flipcheck_api.ports import LazyCoreAdapter, OptionalPresetAdapter
from flipcheck_api.presets import get_preset_document
from flipcheck_api.spend_guard import SpendGuard
from scripts.seed_cache import seed_historical_cache
from flipcheck_engine.runner import EngineMemoryError

from tests.api.conftest import (
    CLAUSES,
    FIELDS,
    QUESTION,
    RULE,
    SOURCE,
    FakeCore,
    FakeEngine,
    FakeEngineVariables,
    FakePresets,
    build_test_app,
    make_run_request_dict,
)
from tests.api.test_wave1_recheck_fixes import approve_and_queue, client_for, create_run


def _extract_zip(payload: bytes, destination: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        archive.extractall(destination)


def _run_exported_pytest(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(directory / "test_flipcheck_bundle.py")],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.asyncio
async def test_d6_execute_queued_step_is_complete_and_attempt_marks_checkpoint_resume(db):
    app = build_test_app(db, core=FakeCore(household_count=2), engine=FakeEngine())
    worker = app.state.worker

    async with client_for(app) as client:
        normal_created = await create_run(client, "w2-d6-normal")
        assert normal_created.status_code == 201, normal_created.text
        normal_run_id, _normal_hash = await approve_and_queue(client, normal_created.json())
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with client_for(app) as client:
        normal_job = (await client.get(f"/runs/{normal_run_id}/job")).json()
        crash_created = await create_run(client, "w2-d6-crash")
        assert crash_created.status_code == 201, crash_created.text
        crash_run_id, _crash_hash = await approve_and_queue(client, crash_created.json())
    assert normal_job["status"] == "COMPLETE"
    assert normal_job["attempt"] == 1

    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE engine_jobs
            SET status = 'LEASED', lease_owner = 'dead-worker', attempt = 1,
                lease_expires_at = NOW() - interval '1 second'
            WHERE run_id = %s
            """,
            (crash_run_id,),
        )
        await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id = %s", (crash_run_id,))
    report = await app.state.reaper.reap_once()
    assert len(report.reclaimed_engine_jobs) == 1
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with client_for(app) as client:
        resumed = (await client.get(f"/runs/{crash_run_id}/job")).json()
    assert resumed["status"] == "COMPLETE"
    assert resumed["attempt"] == 2

    async with db.connection() as conn:
        cur = await conn.execute(
            """
            SELECT status FROM run_steps
            WHERE run_id IN (%s, %s) AND step_type = 'APPROVAL_GATE'
              AND payload_json->>'action' = 'execute_queued'
            """,
            (normal_run_id, crash_run_id),
        )
        rows = await cur.fetchall()
    assert len(rows) == 2
    assert all(row["status"] == "COMPLETE" for row in rows)


@pytest.mark.asyncio
async def test_f1_coalesce_null_sentinel_does_not_create_unanswerable_questions(db):
    text = (
        "Reside with a family whose income does not exceed 4336.2 monthly; "
        "in MS use 4336.2, otherwise use 5000."
    )
    clause = {
        "id": "C1",
        "type": "calculation",
        "quote": "income does not exceed 4336.2 monthly; in MS use 4336.2, otherwise use 5000",
        "fields": ["ms_ccpp_countable_income", "state_code"],
    }
    coalesce_rule = [
        "le",
        ["var", "ms_ccpp_countable_income"],
        ["coalesce", ["if", ["eq", ["var", "state_code"], "MS"], 4336.2, None], 5000],
    ]
    app = build_test_app(db)
    async with client_for(app) as client:
        created = await create_run(
            client,
            "w2-f1",
            rule_text=text,
            sources=[{**SOURCE, "text": text}],
        )
        assert created.status_code == 201, created.text
        run = created.json()
        base_id = run["active_compilation_id"]
        compilation_id = base_id
        for index in range(2):
            revision = await client.post(
                f"/runs/{run['id']}/revisions",
                json={
                    "base_compilation_id": compilation_id,
                    "clauses": [clause],
                    "rule": coalesce_rule,
                    "open_questions": [],
                },
            )
            assert revision.status_code == 201, revision.text
            assert revision.json()["open_questions"] == []
            compilation_id = revision.json()["id"]
            assert index == 0 or revision.json()["open_questions"] == []

        preview = await client.post(
            f"/runs/{run['id']}/approval-preview",
            json={"compilation_id": compilation_id, "context_defaults": {"state_code": "MS"}},
        )
        assert preview.status_code == 200, preview.text
        approved = await client.post(
            f"/runs/{run['id']}/approve",
            json={
                "compilation_id": compilation_id,
                "approval_hash": preview.json()["approval_hash"],
                "context_defaults": {"state_code": "MS"},
            },
        )
        assert approved.status_code == 200, approved.text


@pytest.mark.asyncio
async def test_f3_unanswered_null_branch_question_is_reused_not_duplicated(db):
    null_rule = ["if", ["le", ["var", "ms_ccpp_countable_income"], 1], True, None]
    clause_without_fields = [{**CLAUSES[0], "fields": []}]
    app = build_test_app(db)
    async with client_for(app) as client:
        created = await create_run(client, "w2-f3")
        assert created.status_code == 201, created.text
        run = created.json()
        first = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": run["active_compilation_id"],
                "clauses": clause_without_fields,
                "rule": null_rule,
                "open_questions": [],
            },
        )
        assert first.status_code == 201, first.text
        assert len(first.json()["open_questions"]) == 1
        question = first.json()["open_questions"][0]

        second = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": first.json()["id"],
                "clauses": clause_without_fields,
                "rule": null_rule,
                "open_questions": [question],
            },
        )
        assert second.status_code == 201, second.text
        assert [q["id"] for q in second.json()["open_questions"]] == [question["id"]]


@pytest.mark.asyncio
async def test_f3_more_than_64_required_questions_is_a_validation_error_not_a_500(db):
    many_nulls_rule = ["and", *([None] * 65)]
    app = build_test_app(db)
    async with client_for(app, raise_app_exceptions=False) as client:
        created = await create_run(client, "w2-f3-cap")
        assert created.status_code == 201, created.text
        run = created.json()
        response = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": run["active_compilation_id"],
                "clauses": CLAUSES,
                "rule": many_nulls_rule,
                "open_questions": [],
            },
        )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"


class PausingDb:
    def __init__(self, real, markers, reached: asyncio.Event, release: asyncio.Event):
        self._real = real
        self._markers = markers
        self._reached = reached
        self._release = release
        self._done = False

    def __getattr__(self, name):
        return getattr(self._real, name)

    @asynccontextmanager
    async def transaction(self, **kw):
        outer = self
        async with self._real.transaction(**kw) as conn:
            class Conn:
                def __getattr__(self, name):
                    return getattr(conn, name)

                async def execute(self, sql, params=None):
                    cursor = await (conn.execute(sql, params) if params is not None else conn.execute(sql))
                    normalized = " ".join(str(sql).split())
                    if not outer._done and all(marker in normalized for marker in outer._markers):
                        outer._done = True
                        outer._reached.set()
                        await outer._release.wait()
                    return cursor

            yield Conn()


@pytest.mark.asyncio
async def test_f4_reaper_and_execute_use_one_lock_order_without_deadlock(db):
    app = build_test_app(db)
    async with client_for(app, raise_app_exceptions=False) as client:
        created = await create_run(client, "w2-f4")
        assert created.status_code == 201, created.text
        run_id, approval_hash = await approve_and_queue(client, created.json())

        async with db.transaction() as conn:
            await conn.execute(
                """
                UPDATE engine_jobs
                SET status = 'LEASED', lease_owner = 'dead-process', attempt = 1,
                    lease_expires_at = NOW() - interval '1 second'
                WHERE run_id = %s
                """,
                (run_id,),
            )
            await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id = %s", (run_id,))

        reached = asyncio.Event()
        release = asyncio.Event()
        app.state.reaper.db = PausingDb(
            db,
            ["FROM engine_jobs", "status = 'LEASED'"],
            reached,
            release,
        )
        reaper_task = asyncio.create_task(app.state.reaper.reap_once())
        await asyncio.wait_for(reached.wait(), 5)
        execute_task = asyncio.create_task(
            client.post(f"/runs/{run_id}/execute", json={"approval_hash": approval_hash})
        )
        await asyncio.sleep(0.2)
        release.set()
        execute_response = await asyncio.wait_for(execute_task, 10)
        report = await asyncio.wait_for(reaper_task, 10)

    assert execute_response.status_code == 202, execute_response.text
    assert len(report.reclaimed_engine_jobs) == 1
    async with db.connection() as conn:
        job = await (await conn.execute("SELECT status FROM engine_jobs WHERE run_id = %s", (run_id,))).fetchone()
        run = await (await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))).fetchone()
    assert job["status"] == "QUEUED"
    assert run["status"] == "QUEUED_ENGINE"


@pytest.mark.asyncio
async def test_f5_warmup_memory_watchdog_exits_nonzero(db, monkeypatch):
    monkeypatch.setenv("FLIPCHECK_EXIT_ON_RSS", "1")
    exit_codes: list[int] = []

    def fake_exit(code: int) -> None:
        exit_codes.append(code)

    class MemoryHotEngine(FakeEngine):
        def warm(self) -> None:
            raise EngineMemoryError("process RSS 1500 MB exceeds watchdog limit 600 MB")

    monkeypatch.setattr(worker_module.os, "_exit", fake_exit)
    app = build_test_app(db, engine=MemoryHotEngine())
    with pytest.raises(EngineMemoryError):
        await app.state.worker.warm_and_recover()
    assert exit_codes == [1]


@pytest.mark.asyncio
async def test_f6_outer_worker_timer_covers_runner_deadline_grace_and_margin(db, monkeypatch):
    monkeypatch.setenv("ENGINE_CHUNK_TIMEOUT_SECONDS", "1.0")
    app = build_test_app(db)
    assert app.state.worker.chunk_timeout_seconds == 2.5


@pytest.mark.asyncio
async def test_f7_every_x_forwarded_for_header_line_is_joined(db, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("FLIPCHECK_CLIENT_IP_SOURCE", "x-forwarded-for")
    app = build_test_app(db, enable_rate_limits=True, run_rate_limit=1)
    proxy_peer = ("100.64.0.3", 41000)
    async with client_for(app, peer=proxy_peer) as client:
        first = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="W2F7A"),
            headers=[
                ("Idempotency-Key", "w2-f7-a"),
                ("X-Forwarded-For", "203.0.113.10"),
                ("X-Forwarded-For", "198.51.100.30"),
            ],
        )
        second = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="W2F7B"),
            headers=[
                ("Idempotency-Key", "w2-f7-b"),
                ("X-Forwarded-For", "203.0.113.11"),
                ("X-Forwarded-For", "198.51.100.30"),
            ],
        )
    assert first.status_code == 201, first.text
    assert second.status_code == 429, second.text


@pytest.mark.asyncio
async def test_f8_connection_reset_after_request_is_held_as_unknown_timeout(db):
    def reset_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("simulated connection reset after request was sent", request=request)

    guard = SpendGuard(db)
    router = ModelRouter(
        guard,
        [
            ModelCandidate("anthropic", "claude-sonnet-5-6", "key", "https://api.anthropic.com"),
            ModelCandidate("google", "gemini-4-hydrogen", "key", "https://generativelanguage.googleapis.com"),
        ],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(reset_handler)),
    )
    app = create_app(
        db=db,
        core=FakeCore(),
        engine=FakeEngine(),
        presets=FakePresets(),
        engine_variables=FakeEngineVariables(),
        spend_guard=guard,
        model_router=router,
        strict_https_citations=False,
        enable_rate_limits=False,
        start_background_tasks=False,
    )
    async with client_for(app, raise_app_exceptions=False) as client:
        response = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="W2F8"),
            headers={"Idempotency-Key": "w2-f8"},
        )
    assert response.status_code in {500, 502, 503}

    async with db.connection() as conn:
        cur = await conn.execute("SELECT status, estimated_usd, actual_usd FROM spend_ledger ORDER BY id")
        rows = await cur.fetchall()
    assert len(rows) == 2
    assert [row["status"] for row in rows] == ["UNKNOWN_TIMEOUT", "UNKNOWN_TIMEOUT"]
    assert all(row["estimated_usd"] > Decimal("0") and row["actual_usd"] is None for row in rows)


def test_f2_flipcheck_info_logs_are_configured_in_a_fresh_process():
    repo = Path(__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": f"{repo / 'src'}{os.pathsep}{repo}",
        "FLIPCHECK_CLIENT_IP_SOURCE": "direct",
    }
    script = (
        "import logging;"
        "from flipcheck_api.app import create_app;"
        "create_app();"
        "logging.getLogger('flipcheck.routes').info('probe-client-ip-info-visible')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "probe-client-ip-info-visible" in result.stderr


@pytest.mark.asyncio
async def test_f2_unset_client_ip_source_warns_and_defaults_to_direct(db, monkeypatch, caplog):
    monkeypatch.delenv("FLIPCHECK_CLIENT_IP_SOURCE", raising=False)
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    caplog.set_level(logging.WARNING, logger="flipcheck.app")
    app = build_test_app(db)
    assert app.state.client_ip_source == "direct"
    assert any("client_ip_source_unset" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a1_a2_a3_export_zip_household_summary_and_suggested_revision_flow(db, tmp_path):
    document = get_preset_document("R12")
    assert document is not None
    seed_summary = await asyncio.to_thread(
        seed_historical_cache,
        os.environ["TEST_DATABASE_URL"],
        schema=db.schema,
    )
    assert seed_summary["rows_seen"] == 272

    engine_variables = FakeEngineVariables(
        EngineVariablesResponse(
            engine_version="2.239.23",
            output_variables=[document.request.output_variable],
            input_fields=list(document.request.input_fields),
        )
    )
    app = build_test_app(
        db,
        core=LazyCoreAdapter(),
        engine=FakeEngine(),
        presets=OptionalPresetAdapter(),
        engine_variables=engine_variables,
    )
    async with client_for(app) as client:
        extras = await client.get("/presets/R12/extras")
        assert extras.status_code == 200, extras.text
        extras_body = extras.json()
        assert extras_body["case_id"] == "R12"
        assert extras_body["has_saved_older_results"] is True
        assert extras_body["older_engine_version"] == "2.239.12"
        suggested = extras_body["suggested_revision"]
        assert suggested is not None
        assert "by an AI coding agent" in suggested["note"]
        assert "not output from the app's drafting model" in suggested["note"]
        assert "no independent expert has checked it" in suggested["note"]
        assert "by a person" not in suggested["note"]
        unknown = await client.get("/presets/UNKNOWN/extras")
        assert unknown.status_code == 404

        request_payload = document.request.model_dump(mode="json")
        request_payload["use_cached_preset"] = True
        created = await client.post("/runs", json=request_payload, headers={"Idempotency-Key": "w2-a-r12"})
        assert created.status_code == 201, created.text
        run = created.json()
        compilation = await client.get(f"/runs/{run['id']}/compilations/{run['active_compilation_id']}")
        assert compilation.status_code == 200, compilation.text

        revision = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": run["active_compilation_id"],
                "clauses": compilation.json()["clauses"],
                "rule": suggested["rule"],
                "open_questions": [],
            },
        )
        assert revision.status_code == 201, revision.text
        assert revision.json()["open_questions"] == []
        preview = await client.post(
            f"/runs/{run['id']}/approval-preview",
            json={"compilation_id": revision.json()["id"], "context_defaults": {"state_code": "MS"}},
        )
        assert preview.status_code == 200, preview.text
        approval_hash = preview.json()["approval_hash"]
        approved = await client.post(
            f"/runs/{run['id']}/approve",
            json={
                "compilation_id": revision.json()["id"],
                "approval_hash": approval_hash,
                "context_defaults": {"state_code": "MS"},
            },
        )
        assert approved.status_code == 200, approved.text
        queued = await client.post(
            f"/runs/{run['id']}/execute",
            json={"approval_hash": approval_hash, "include_seeded_historical": True},
        )
        assert queued.status_code == 202, queued.text

    worker = app.state.worker
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with client_for(app) as client:
        summary_response = await client.get(f"/runs/{run['id']}/household-summary")
        assert summary_response.status_code == 200, summary_response.text
        summary = summary_response.json()
        assert summary["run_id"] == run["id"]
        assert summary["households_tested"] == 252
        by_role = {item["role"]: item for item in summary["versions"]}
        assert by_role["current"]["engine_version"] == "2.239.23"
        assert by_role["current"]["households_compared"] == 252
        assert by_role["saved_older"] == {
            "engine_version": "2.239.12",
            "role": "saved_older",
            "households_compared": 252,
            "households_differing": 39,
        }

        zip_response = await client.get(f"/runs/{run['id']}/export.zip")
        assert zip_response.status_code == 200, zip_response.text
        assert zip_response.headers["content-type"].startswith("application/zip")
        assert "attachment" in zip_response.headers["content-disposition"]
        assert "flipcheck-evidence-" in zip_response.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(zip_response.content)) as archive:
        assert sorted(archive.namelist()) == [
            "README.txt",
            "bundle.json",
            "households.json",
            "test_flipcheck_bundle.py",
        ]
        households_payload = json.loads(archive.read("households.json").decode("utf-8"))
        readme = archive.read("README.txt").decode("utf-8")
    assert "does not prove" in readme
    assert households_payload["households_tested"] == 252
    assert len(households_payload["households"]) == 252
    older = next(item for item in households_payload["versions"] if item["role"] == "saved_older")
    assert older["households_compared"] == 252
    assert older["households_differing"] == 39

    extraction = tmp_path / "fresh-export"
    _extract_zip(zip_response.content, extraction)
    offline = _run_exported_pytest(extraction)
    assert offline.returncode == 0, offline.stdout + offline.stderr
    assert "7 passed" in offline.stdout

    async with client_for(app) as client:
        incomplete = await create_run(client, "w2-a-incomplete")
        assert incomplete.status_code == 201, incomplete.text
        incomplete_id = incomplete.json()["id"]
        for suffix in ("export", "export.zip", "household-summary"):
            response = await client.get(f"/runs/{incomplete_id}/{suffix}")
            assert response.status_code == 404, suffix


@pytest.mark.asyncio
async def test_a2_r05_seeded_older_count_is_one_of_twenty(db):
    document = get_preset_document("R05")
    assert document is not None
    await asyncio.to_thread(seed_historical_cache, os.environ["TEST_DATABASE_URL"], schema=db.schema)

    class NumericR05Engine(FakeEngine):
        def evaluate_chunk(self, request, households):
            from flipcheck_engine.runner import HouseholdResult

            return [HouseholdResult(household_id=row.id, value=0.0, error=None) for row in households]

    engine_variables = FakeEngineVariables(
        EngineVariablesResponse(
            engine_version="2.239.23",
            output_variables=[document.request.output_variable],
            input_fields=list(document.request.input_fields),
        )
    )
    app = build_test_app(
        db,
        core=LazyCoreAdapter(),
        engine=NumericR05Engine(),
        presets=OptionalPresetAdapter(),
        engine_variables=engine_variables,
    )
    async with client_for(app) as client:
        extras = await client.get("/presets/R05/extras")
        assert extras.status_code == 200, extras.text
        suggested = extras.json()["suggested_revision"]
        assert suggested is not None

        request_payload = document.request.model_dump(mode="json")
        request_payload["use_cached_preset"] = True
        created = await client.post("/runs", json=request_payload, headers={"Idempotency-Key": "w2-a-r05"})
        assert created.status_code == 201, created.text
        run = created.json()
        compilation = await client.get(f"/runs/{run['id']}/compilations/{run['active_compilation_id']}")
        assert compilation.status_code == 200, compilation.text
        revision = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": run["active_compilation_id"],
                "clauses": compilation.json()["clauses"],
                "rule": suggested["rule"],
                "open_questions": [],
            },
        )
        assert revision.status_code == 201, revision.text
        preview = await client.post(
            f"/runs/{run['id']}/approval-preview",
            json={"compilation_id": revision.json()["id"], "context_defaults": {"state_code": "NJ"}},
        )
        assert preview.status_code == 200, preview.text
        approval_hash = preview.json()["approval_hash"]
        approved = await client.post(
            f"/runs/{run['id']}/approve",
            json={
                "compilation_id": revision.json()["id"],
                "approval_hash": approval_hash,
                "context_defaults": {"state_code": "NJ"},
            },
        )
        assert approved.status_code == 200, approved.text
        queued = await client.post(
            f"/runs/{run['id']}/execute",
            json={"approval_hash": approval_hash, "include_seeded_historical": True},
        )
        assert queued.status_code == 202, queued.text

    worker = app.state.worker
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with client_for(app) as client:
        response = await client.get(f"/runs/{run['id']}/household-summary")
    assert response.status_code == 200, response.text
    summary = response.json()
    assert summary["households_tested"] == 20
    by_role = {item["role"]: item for item in summary["versions"]}
    assert by_role["saved_older"] == {
        "engine_version": "2.239.12",
        "role": "saved_older",
        "households_compared": 20,
        "households_differing": 1,
    }


@pytest.mark.asyncio
async def test_r2_6_cors_exposes_retry_after_and_429_sends_retry_after(db, monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "http://127.0.0.1:3212")
    app = build_test_app(
        db,
        enable_rate_limits=True,
        run_rate_limit=1,
        revision_rate_limit=1,
        execute_rate_limit=1,
    )
    async with client_for(app) as client:
        first = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="R26A"),
            headers={"Idempotency-Key": "r26-a", "Origin": "http://127.0.0.1:3212"},
        )
        assert first.status_code == 201, first.text
        exposed = {
            h.strip().lower()
            for h in first.headers.get("access-control-expose-headers", "").split(",")
            if h.strip()
        }
        assert "x-agpl-source" in exposed
        assert "retry-after" in exposed

        limited_run = await client.post(
            "/runs",
            json=make_run_request_dict(case_id="R26B"),
            headers={"Idempotency-Key": "r26-b", "Origin": "http://127.0.0.1:3212"},
        )
        assert limited_run.status_code == 429
        retry_after = limited_run.headers.get("retry-after")
        assert retry_after is not None and retry_after.isdigit() and 1 <= int(retry_after) <= 3600
        limited_exposed = {
            h.strip().lower()
            for h in limited_run.headers.get("access-control-expose-headers", "").split(",")
            if h.strip()
        }
        assert "retry-after" in limited_exposed

        run = first.json()
        rev1 = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": run["active_compilation_id"],
                "clauses": CLAUSES,
                "rule": RULE,
                "open_questions": [QUESTION],
            },
        )
        assert rev1.status_code == 201
        rev2 = await client.post(
            f"/runs/{run['id']}/revisions",
            json={
                "base_compilation_id": rev1.json()["id"],
                "clauses": CLAUSES,
                "rule": RULE,
                "open_questions": [QUESTION],
            },
        )
        assert rev2.status_code == 429
        rev_retry = rev2.headers.get("retry-after")
        assert rev_retry is not None and rev_retry.isdigit() and 1 <= int(rev_retry) <= 60


@pytest.mark.asyncio
async def test_r2_6_queue_full_and_sse_limit_429_include_retry_after(db):
    from contracts.schemas import MAX_QUEUED_JOBS

    app = build_test_app(db, enable_rate_limits=False, max_sse_connections=1, max_sse_per_ip=1)
    async with client_for(app) as client:
        queued_runs = []
        for idx in range(MAX_QUEUED_JOBS):
            created = await create_run(client, f"r26-q-{idx}")
            assert created.status_code == 201
            run_id, _ = await approve_and_queue(client, created.json())
            queued_runs.append(run_id)

        extra = await create_run(client, "r26-q-extra")
        assert extra.status_code == 201
        extra_run = extra.json()
        comp_id = extra_run["active_compilation_id"]
        preview = await client.post(
            f"/runs/{extra_run['id']}/approval-preview",
            json={"compilation_id": comp_id, "context_defaults": {"state_code": "MS"}},
        )
        h = preview.json()["approval_hash"]
        await client.post(
            f"/runs/{extra_run['id']}/approve",
            json={"compilation_id": comp_id, "approval_hash": h, "context_defaults": {"state_code": "MS"}},
        )
        over_q = await client.post(f"/runs/{extra_run['id']}/execute", json={"approval_hash": h})
        assert over_q.status_code == 429
        assert over_q.json()["code"] == "MAX_QUEUED_JOBS_EXCEEDED"
        q_retry = over_q.headers.get("retry-after")
        assert q_retry is not None and q_retry.isdigit() and int(q_retry) >= 1

        # SSE tracker 429
        app.state.sse_tracker.acquire("127.0.0.1")
        try:
            sse_over = await client.get(f"/runs/{queued_runs[0]}/events")
            assert sse_over.status_code == 429
            sse_retry = sse_over.headers.get("retry-after")
            assert sse_retry is not None and sse_retry.isdigit() and int(sse_retry) >= 1
        finally:
            app.state.sse_tracker.release("127.0.0.1")


@pytest.mark.asyncio
async def test_r2_8_reaper_queries_order_candidates_deterministically(db):
    import uuid as _uuid

    app = build_test_app(db)
    async with client_for(app) as client:
        r_a = await create_run(client, "r28-a")
        r_b = await create_run(client, "r28-b")
        id_a, _ = await approve_and_queue(client, r_a.json())
        id_b, _ = await approve_and_queue(client, r_b.json())

    # Determine expected run_id order
    ordered_runs = sorted([_uuid.UUID(id_a), _uuid.UUID(id_b)])
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE engine_jobs
            SET status = 'LEASED', lease_owner = 'dead-worker', attempt = 1,
                lease_expires_at = NOW() - interval '10 seconds'
            WHERE run_id IN (%s, %s)
            """,
            (id_a, id_b),
        )
        await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id IN (%s, %s)", (id_a, id_b))

    locked_run_order: list[_uuid.UUID] = []
    real_db = app.state.reaper.db

    class RecordingDb:
        def __getattr__(self, name):
            return getattr(real_db, name)

        @asynccontextmanager
        async def transaction(self, **kw):
            async with real_db.transaction(**kw) as conn:
                class Conn:
                    def __getattr__(self, name):
                        return getattr(conn, name)

                    async def execute(self, sql, params=None):
                        normalized = " ".join(str(sql).split())
                        if "SELECT id FROM runs WHERE id = %s FOR UPDATE" in normalized and params:
                            locked_run_order.append(_uuid.UUID(str(params[0])))
                        return await (conn.execute(sql, params) if params is not None else conn.execute(sql))

                yield Conn()

    app.state.reaper.db = RecordingDb()
    report = await app.state.reaper.reap_once()
    assert len(report.reclaimed_engine_jobs) == 2
    assert locked_run_order == ordered_runs

    # Also verify startup reclamation locks in deterministic (run_id, id) order
    locked_run_order.clear()
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE engine_jobs
            SET status = 'LEASED', lease_owner = 'other-dead-worker', attempt = 1,
                lease_expires_at = NOW() - interval '10 seconds'
            WHERE run_id IN (%s, %s)
            """,
            (id_a, id_b),
        )
        await conn.execute("UPDATE runs SET status = 'RUNNING_ENGINE' WHERE id IN (%s, %s)", (id_a, id_b))
    startup_report = await app.state.reaper.reclaim_startup_leases()
    assert len(startup_report.reclaimed_engine_jobs) == 2
    assert locked_run_order == ordered_runs

    # Verify SQL text explicitly specifies ORDER BY run_id, id
    reaper_src = (Path(__file__).resolve().parents[2] / "src" / "flipcheck_api" / "reaper.py").read_text(encoding="utf-8")
    assert reaper_src.count("ORDER BY run_id ASC, id ASC") >= 2 or reaper_src.count("ORDER BY run_id, id") >= 2


@pytest.mark.asyncio
async def test_r2_7_ca_preset_with_include_seeded_historical_does_not_emit_phantom_older_version(db):
    document = get_preset_document("CA_MEDICAID_1619B")
    assert document is not None
    assert document.seeded_historical_results == []
    await asyncio.to_thread(seed_historical_cache, os.environ["TEST_DATABASE_URL"], schema=db.schema)

    class CaBoolEngine(FakeEngine):
        def evaluate_chunk(self, request, households):
            from flipcheck_engine.runner import HouseholdResult

            return [
                HouseholdResult(
                    household_id=row.id,
                    value=bool(float(row.inputs.get("ssi", 0)) > 0 or row.inputs.get("receives_ssi")),
                    error=None,
                )
                for row in households
            ]

    engine_variables = FakeEngineVariables(
        EngineVariablesResponse(
            engine_version="2.239.23",
            output_variables=[document.request.output_variable],
            input_fields=list(document.request.input_fields),
        )
    )
    app = build_test_app(
        db,
        core=LazyCoreAdapter(),
        engine=CaBoolEngine(),
        presets=OptionalPresetAdapter(),
        engine_variables=engine_variables,
    )
    async with client_for(app) as client:
        req = document.request.model_dump(mode="json")
        req["use_cached_preset"] = True
        created = await client.post("/runs", json=req, headers={"Idempotency-Key": "r27-ca"})
        assert created.status_code == 201, created.text
        run = created.json()

        preview = await client.post(
            f"/runs/{run['id']}/approval-preview",
            json={"compilation_id": run["active_compilation_id"], "context_defaults": {"state_code": "CA"}},
        )
        assert preview.status_code == 200, preview.text
        approval_hash = preview.json()["approval_hash"]

        approved = await client.post(
            f"/runs/{run['id']}/approve",
            json={
                "compilation_id": run["active_compilation_id"],
                "approval_hash": approval_hash,
                "context_defaults": {"state_code": "CA"},
            },
        )
        assert approved.status_code == 200, approved.text

        queued = await client.post(
            f"/runs/{run['id']}/execute",
            json={"approval_hash": approval_hash, "include_seeded_historical": True},
        )
        assert queued.status_code == 202, queued.text

    worker = app.state.worker
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    async with client_for(app) as client:
        summary_resp = await client.get(f"/runs/{run['id']}/household-summary")
        assert summary_resp.status_code == 200, summary_resp.text
        summary = summary_resp.json()
        assert [v["engine_version"] for v in summary["versions"]] == ["2.239.23"]
        assert all(v["role"] != "saved_older" for v in summary["versions"])

        zip_resp = await client.get(f"/runs/{run['id']}/export.zip")
        assert zip_resp.status_code == 200, zip_resp.text

    with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as archive:
        households_payload = json.loads(archive.read("households.json").decode("utf-8"))
        bundle_payload = json.loads(archive.read("bundle.json").decode("utf-8"))

    assert bundle_payload["engine_versions"] == ["2.239.23"]
    assert [v["engine_version"] for v in households_payload["versions"]] == ["2.239.23"]
    for hh in households_payload["households"]:
        assert [r["engine_version"] for r in hh["results"]] == ["2.239.23"]


@pytest.mark.asyncio
async def test_r2_5_completed_exports_are_cached_and_rate_limited(db):
    class CountingCore(FakeCore):
        def __init__(self) -> None:
            super().__init__(household_count=4)
            self.generate_calls = 0

        def generate_households(self, target, *, is_preset: bool = False):
            self.generate_calls += 1
            return super().generate_households(target, is_preset=is_preset)

    core = CountingCore()
    app = build_test_app(db, core=core, engine=FakeEngine(), enable_rate_limits=True, export_rate_limit=4)
    async with client_for(app) as client:
        incomplete = await create_run(client, "r25-incomplete")
        assert incomplete.status_code == 201
        inc_id = incomplete.json()["id"]

        created = await create_run(client, "r25-complete")
        assert created.status_code == 201
        run_id, _ = await approve_and_queue(client, created.json())

    worker = app.state.worker
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    calls_before_reads = core.generate_calls
    async with client_for(app) as client:
        # Incomplete run still returns 404 (not cached) and counts against rate limit
        r_inc = await client.get(f"/runs/{inc_id}/household-summary")
        assert r_inc.status_code == 404

        # First completed summary builds once; repeat summary + export.zip + export JSON hit cache (no regeneration)
        s1 = await client.get(f"/runs/{run_id}/household-summary")
        assert s1.status_code == 200
        z1 = await client.get(f"/runs/{run_id}/export.zip")
        assert z1.status_code == 200
        e1 = await client.get(f"/runs/{run_id}/export")
        assert e1.status_code == 200
        with zipfile.ZipFile(io.BytesIO(z1.content)) as archive:
            zip_bundle = json.loads(archive.read("bundle.json").decode("utf-8"))
        assert e1.json() == zip_bundle
        assert core.generate_calls - calls_before_reads == 1

        # 5th export/summary request within window triggers 429 with Retry-After (on JSON export too)
        e2 = await client.get(f"/runs/{run_id}/export")
        assert e2.status_code == 429
        assert e2.json()["code"] == "RATE_OR_QUEUE_LIMIT"
        retry = e2.headers.get("retry-after")
        assert retry is not None and retry.isdigit() and 1 <= int(retry) <= 60


@pytest.mark.asyncio
async def test_r2_1_server_exposes_locked_approval_target_before_execution(db):
    app = build_test_app(db)
    async with client_for(app) as client:
        created = await create_run(client, "r21-srv", jurisdiction="NJ")
        assert created.status_code == 201, created.text
        run = created.json()
        run_id = run["id"]
        comp_id = run["active_compilation_id"]

        before_approve = await client.get(f"/runs/{run_id}/approval")
        assert before_approve.status_code == 404

        preview = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": comp_id, "context_defaults": {"state_code": "NY"}},
        )
        assert preview.status_code == 200
        approval_hash = preview.json()["approval_hash"]

        approved = await client.post(
            f"/runs/{run_id}/approve",
            json={
                "compilation_id": comp_id,
                "approval_hash": approval_hash,
                "context_defaults": {"state_code": "NY"},
            },
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "AWAITING_APPROVAL"

        locked = await client.get(f"/runs/{run_id}/approval")
        assert locked.status_code == 200, locked.text
        assert locked.json()["approval_hash"] == approval_hash
        assert locked.json()["target"]["jurisdiction"] == "NJ"
        assert locked.json()["target"]["context_defaults"]["state_code"] == "NY"

        rev = await client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": comp_id,
                "clauses": CLAUSES,
                "rule": RULE,
                "open_questions": [QUESTION],
            },
        )
        assert rev.status_code == 201
        after_rev = await client.get(f"/runs/{run_id}/approval")
        assert after_rev.status_code == 404


@pytest.mark.asyncio
async def test_r3_get_approval_fails_closed_on_mismatched_stored_approval_hash(db, monkeypatch):
    import flipcheck_api.workflow as wf_module

    app = build_test_app(db)
    async with client_for(app) as client:
        created = await create_run(client, "r3-mismatch", jurisdiction="NJ")
        assert created.status_code == 201, created.text
        run = created.json()
        run_id = run["id"]
        comp_id = run["active_compilation_id"]

        preview = await client.post(
            f"/runs/{run_id}/approval-preview",
            json={"compilation_id": comp_id, "context_defaults": {"state_code": "NY"}},
        )
        assert preview.status_code == 200
        approval_hash = preview.json()["approval_hash"]

        approved = await client.post(
            f"/runs/{run_id}/approve",
            json={
                "compilation_id": comp_id,
                "approval_hash": approval_hash,
                "context_defaults": {"state_code": "NY"},
            },
        )
        assert approved.status_code == 200

        # Simulate schema/target drift where recomputed hash differs from runs.approved_hash
        # (both approvals and runs target columns are protected by DB immutability triggers).
        monkeypatch.setattr(wf_module, "compute_approval_hash", lambda _target: "f" * 64)

        locked = await client.get(f"/runs/{run_id}/approval")
        assert locked.status_code == 404


@pytest.mark.asyncio
async def test_r4_export_fails_closed_on_mismatched_stored_approval_hash(db, monkeypatch):
    import flipcheck_api.workflow as wf_module

    app = build_test_app(db, core=FakeCore(household_count=2), engine=FakeEngine())
    async with client_for(app) as client:
        created = await create_run(client, "r4-export-mismatch")
        assert created.status_code == 201, created.text
        run_id, _approval_hash = await approve_and_queue(client, created.json())

    worker = app.state.worker
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()

    real_build_target = wf_module.build_approval_target_from_rows

    def drifted_target(run_row, comp_row, context_defaults):
        target = real_build_target(run_row, comp_row, context_defaults)
        return target.model_copy(update={"jurisdiction": "NY"})

    monkeypatch.setattr(wf_module, "build_approval_target_from_rows", drifted_target)

    async with client_for(app) as client:
        export = await client.get(f"/runs/{run_id}/export")
        assert export.status_code == 404
        assert export.json()["code"] == "NOT_FOUND"
