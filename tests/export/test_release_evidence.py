"""Release evidence checks with synthetic engine outputs and local Postgres."""

from __future__ import annotations

import io
import json
import zipfile
from contextlib import asynccontextmanager

import httpx
import pytest

from flipcheck_api.exporter import BUNDLE_JSON_NAME, HOUSEHOLDS_JSON_NAME
from flipcheck_api.reaper import LeaseReaper
from flipcheck_api.worker import EngineWorker
from tests.api.conftest import FakeCore, FakeEngine, FakePresets, build_test_app, db
from tests.api.test_reaper_and_worker import _create_approved_and_queued


@asynccontextmanager
async def _client(db, core, engine):
    app = build_test_app(db, core=core, engine=engine)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _complete_job(db, core, engine, worker_id):
    worker = EngineWorker(
        db, core=core, engine=engine, presets=FakePresets(),
        reaper=LeaseReaper(db, instance_id=worker_id), instance_id=worker_id,
    )
    try:
        assert await worker.process_one_job() is True
    finally:
        await worker.release_advisory_lock()


async def _export(client, run_id):
    response = await client.get(f"/runs/{run_id}/export.zip")
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return tuple(
            json.loads(archive.read(name)) for name in (BUNDLE_JSON_NAME, HOUSEHOLDS_JSON_NAME)
        )


def _current_answer(households, household_id):
    row = next(row for row in households["households"] if row["id"] == household_id)
    return next(result["engine_answer"] for result in row["results"] if result["role"] == "current")


class EvidenceDrift(AssertionError):
    """Only the run-evidence comparison can trigger the expected failure."""


@pytest.mark.asyncio
async def test_completed_export_does_not_gain_observations_after_restart(db):
    core = FakeCore(household_count=4)
    rejected = FakeEngine(reject_ids={"hh-3"})
    accepting = FakeEngine()
    async with _client(db, core, rejected) as client:
        first_run, approval_hash, first_job = await _create_approved_and_queued(client, "evidence-first")
        await _complete_job(db, core, rejected, "evidence-rejecting")
        first_bundle, first_households = await _export(client, first_run)
        assert first_bundle["approval_hash"] == approval_hash
        assert first_households["versions"][0]["households_compared"] == 3
        assert _current_answer(first_households, "hh-3") is None

        second_run, _, second_job = await _create_approved_and_queued(client, "evidence-second")
        assert (first_run != second_run) and (first_job != second_job)
        await _complete_job(db, core, accepting, "evidence-accepting")
        assert accepting.calls == [["hh-3"]]
        _, second_households = await _export(client, second_run)
        assert second_households["versions"][0]["households_compared"] == 4
        assert _current_answer(second_households, "hh-3") is False

        warm_bundle, warm_households = await _export(client, first_run)

    restarted_engine = FakeEngine()
    async with _client(db, FakeCore(household_count=4), restarted_engine) as restarted_client:
        cold_bundle, cold_households = await _export(restarted_client, first_run)
    assert restarted_engine.calls == []

    # Download time is not a run observation.
    stable_bundle = lambda bundle: {key: value for key, value in bundle.items() if key != "exported_at"}
    assert stable_bundle(warm_bundle) == stable_bundle(cold_bundle) == stable_bundle(first_bundle)
    assert warm_households == first_households, "same-instance export changed after the cache fill"
    if cold_households != first_households:
        raise EvidenceDrift(
            f"fresh app, original run: hh-3 engine_answer "
            f"{_current_answer(first_households, 'hh-3')!r} -> {_current_answer(cold_households, 'hh-3')!r}; "
            f"coverage {first_households['versions']} -> {cold_households['versions']}"
        )
