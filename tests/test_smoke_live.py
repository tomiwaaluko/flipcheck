"""Unit tests for scripts/smoke_live.py using httpx.MockTransport (no network/Docker)."""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import httpx
import pytest

from scripts import smoke_live

RUN_ID = "11111111-1111-1111-1111-111111111111"
COMP_ID = "22222222-2222-2222-2222-222222222222"
REV_ID = "33333333-3333-3333-3333-333333333333"
APPROVAL_HASH = "a" * 64
WEB_ORIGIN = "https://flipcheck.vercel.app"
API_URL = "https://api.example.com"


def _make_zip_bytes(
    *,
    run_id: str = RUN_ID,
    approval_hash: str = APPROVAL_HASH,
    test_py: str = "def test_bundle():\n    assert True\n",
    extra_omit: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    members = {
        "bundle.json": json.dumps({"run_id": run_id, "approval_hash": approval_hash}),
        "households.json": "[]",
        "test_flipcheck_bundle.py": test_py,
        "README.txt": "offline evidence bundle",
    }
    if extra_omit:
        members.pop(extra_omit, None)
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _base_handler(
    *,
    agpl_header: str = "/api/source",
    expose_headers: str = "X-AGPL-Source, Retry-After",
    source_urls_populated: bool = False,
    total_cost_usd: str = "0.000000",
    data_origin: str = "RECORDED_TRACE",
    review_label: str = "KNOWN_HISTORICAL_FIX",
    honor_forged_ip: bool = False,
    zip_bytes: bytes | None = None,
) -> httpx.MockTransport:
    ip_hits: dict[str, int] = {}
    git_sha = "abcdef123456"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        headers = {"X-AGPL-Source": agpl_header} if agpl_header else {}
        if request.headers.get("origin") == WEB_ORIGIN:
            headers["Access-Control-Allow-Origin"] = WEB_ORIGIN
            headers["Access-Control-Expose-Headers"] = expose_headers

        if request.method == "OPTIONS" and path == "/runs":
            return httpx.Response(
                200,
                headers={
                    "Access-Control-Allow-Origin": WEB_ORIGIN,
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "content-type, idempotency-key",
                },
            )
        if request.method == "GET" and path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers=headers)
        if request.method == "GET" and path == "/api/source":
            base = f"https://github.com/example/flipcheck" if source_urls_populated else ""
            return httpx.Response(
                200,
                json={
                    "license": "AGPL-3.0-only",
                    "git_sha": git_sha,
                    "repo_archive_url": f"{base}/archive/{git_sha}.tar.gz" if base else "",
                    "dockerfile_url": f"{base}/blob/{git_sha}/Dockerfile" if base else "",
                    "requirements_lock_url": f"{base}/blob/{git_sha}/requirements.lock" if base else "",
                    "acknowledgments_url": f"{base}/blob/{git_sha}/ACKNOWLEDGMENTS.md" if base else "",
                    "upstream_packages": [
                        {
                            "name": "policyengine-us",
                            "version": "2.239.23",
                            "license": "AGPL-3.0-only",
                            "source_archive_url": "https://github.com/PolicyEngine/policyengine-us/archive/1e6d0101.tar.gz",
                        },
                        {
                            "name": "policyengine-us",
                            "version": "2.239.12",
                            "license": "AGPL-3.0-only",
                            "source_archive_url": "https://github.com/PolicyEngine/policyengine-us/archive/61671ded.tar.gz",
                        },
                        {
                            "name": "policyengine-core",
                            "version": "3.49.42",
                            "license": "AGPL-3.0",
                            "source_archive_url": "https://github.com/PolicyEngine/policyengine-core/archive/refs/tags/3.49.42.tar.gz",
                        },
                    ],
                },
                headers=headers,
            )
        if request.method == "GET" and path == "/presets":
            items = [
                {
                    "case_id": cid,
                    "title": cid,
                    "disclosure": "disclosure",
                    "request": {
                        "case_id": cid,
                        "jurisdiction": jur,
                        "period": "2023",
                        "use_cached_preset": False,
                    },
                }
                for cid, jur in (("R05", "NJ"), ("R12", "MS"), ("CA_MEDICAID_1619B", "CA"))
            ]
            return httpx.Response(200, json=items, headers=headers)
        if request.method == "GET" and path == "/presets/R05/extras":
            return httpx.Response(
                200,
                json={
                    "case_id": "R05",
                    "disclosure": "disclosure",
                    "has_saved_older_results": True,
                    "older_engine_version": "2.239.12",
                    "suggested_revision": {
                        "note": "post-hoc",
                        "approval_text": "approved",
                        "rule": True,
                    },
                },
                headers=headers,
            )
        if request.method == "POST" and path == "/runs":
            payload = json.loads(request.content.decode("utf-8"))
            assert payload["use_cached_preset"] is True
            return httpx.Response(
                201,
                json={
                    "id": RUN_ID,
                    "status": "AWAITING_APPROVAL",
                    "data_origin": data_origin,
                    "total_cost_usd": total_cost_usd,
                    "active_compilation_id": COMP_ID,
                },
                headers=headers,
            )
        if request.method == "GET" and path == f"/runs/{RUN_ID}/compilations/{COMP_ID}":
            return httpx.Response(
                200,
                json={"id": COMP_ID, "clauses": [{"id": "C1", "type": "condition", "quote": "q", "fields": []}], "open_questions": []},
                headers=headers,
            )
        if request.method == "POST" and path == f"/runs/{RUN_ID}/revisions":
            return httpx.Response(201, json={"id": REV_ID}, headers=headers)
        if request.method == "POST" and path == f"/runs/{RUN_ID}/approval-preview":
            return httpx.Response(200, json={"approval_hash": APPROVAL_HASH}, headers=headers)
        if request.method == "POST" and path == f"/runs/{RUN_ID}/approve":
            return httpx.Response(200, json={"id": RUN_ID, "approved_hash": APPROVAL_HASH}, headers=headers)
        if request.method == "POST" and path == f"/runs/{RUN_ID}/execute":
            return httpx.Response(202, json={"id": "job-1", "status": "QUEUED"}, headers=headers)
        if request.method == "GET" and path == f"/runs/{RUN_ID}":
            return httpx.Response(
                200,
                json={"id": RUN_ID, "status": "COMPLETE", "total_cost_usd": total_cost_usd},
                headers=headers,
            )
        if request.method == "GET" and path == f"/runs/{RUN_ID}/findings":
            return httpx.Response(
                200,
                json=[
                    {
                        "pair_id": "p1",
                        "review_label": review_label,
                        "preset_disclosure": "Known, already-fixed defect",
                    }
                ],
                headers=headers,
            )
        if request.method == "GET" and path == f"/runs/{RUN_ID}/household-summary":
            return httpx.Response(200, json={"run_id": RUN_ID, "households_tested": 20, "versions": []}, headers=headers)
        if request.method == "GET" and path == f"/runs/{RUN_ID}/export":
            return httpx.Response(
                200,
                json={"run_id": RUN_ID, "approval_hash": APPROVAL_HASH, "data_origin": data_origin, "findings": []},
                headers=headers,
            )
        if request.method == "GET" and path == f"/runs/{RUN_ID}/export.zip":
            return httpx.Response(
                200,
                content=zip_bytes if zip_bytes is not None else _make_zip_bytes(),
                headers={
                    **headers,
                    "Content-Type": "application/zip",
                    "Content-Disposition": f'attachment; filename="flipcheck-evidence-{RUN_ID}.zip"',
                },
            )
        if request.method == "POST" and path == f"/runs/{smoke_live.NIL_UUID}/revisions":
            bucket = request.headers.get("x-real-ip", "peer") if honor_forged_ip else "peer"
            ip_hits[bucket] = ip_hits.get(bucket, 0) + 1
            if ip_hits[bucket] > 30:
                return httpx.Response(
                    429,
                    json={"code": "RATE_OR_QUEUE_LIMIT", "message": "limit"},
                    headers={**headers, "Retry-After": "60"},
                )
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "nope"}, headers=headers)
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": path}, headers=headers)

    return httpx.MockTransport(handler)


def test_run_smoke_passes_without_spamming_by_default() -> None:
    results = smoke_live.run_smoke(
        api_url=API_URL,
        web_origin=WEB_ORIGIN,
        preset_id="R05",
        require_historical_fix=True,
        transport=_base_handler(),
    )
    by_name = {r.name: r for r in results}
    assert all(r.status != "FAIL" for r in results), results
    assert by_name["forged_x_real_ip"].status == "SKIP"
    assert by_name["cached_preset_run"].status == "PASS"
    assert by_name["export_download"].status == "PASS"


def test_probe_forged_x_real_ip_pass_and_fail() -> None:
    passed = smoke_live.run_smoke(
        api_url=API_URL,
        web_origin=WEB_ORIGIN,
        probe_forged_x_real_ip=True,
        transport=_base_handler(honor_forged_ip=False),
    )
    assert next(r for r in passed if r.name == "forged_x_real_ip").status == "PASS"

    failed = smoke_live.run_smoke(
        api_url=API_URL,
        web_origin=WEB_ORIGIN,
        probe_forged_x_real_ip=True,
        transport=_base_handler(honor_forged_ip=True),
    )
    assert next(r for r in failed if r.name == "forged_x_real_ip").status == "FAIL"


def test_failures_trigger_fail_results() -> None:
    # Missing X-AGPL-Source
    res1 = smoke_live.run_smoke(
        api_url=API_URL, web_origin=WEB_ORIGIN, transport=_base_handler(agpl_header="")
    )
    assert next(r for r in res1 if r.name == "health").status == "FAIL"

    # Missing Retry-After in CORS exposed headers
    res2 = smoke_live.run_smoke(
        api_url=API_URL, web_origin=WEB_ORIGIN, transport=_base_handler(expose_headers="X-AGPL-Source")
    )
    assert next(r for r in res2 if r.name == "cors").status == "FAIL"

    # --require-source-urls rejects unpublished empty URLs
    res3 = smoke_live.run_smoke(
        api_url=API_URL,
        web_origin=WEB_ORIGIN,
        require_source_urls=True,
        transport=_base_handler(source_urls_populated=False),
    )
    assert next(r for r in res3 if r.name == "source_offer").status == "FAIL"

    # Non-zero cost on cached preset fails
    res4 = smoke_live.run_smoke(
        api_url=API_URL, web_origin=WEB_ORIGIN, transport=_base_handler(total_cost_usd="0.010000")
    )
    assert next(r for r in res4 if r.name == "cached_preset_run").status == "FAIL"

    # Interpolated run_id in test_flipcheck_bundle.py fails
    bad_zip = _make_zip_bytes(test_py=f"# {RUN_ID}\n")
    res5 = smoke_live.run_smoke(
        api_url=API_URL, web_origin=WEB_ORIGIN, transport=_base_handler(zip_bytes=bad_zip)
    )
    assert next(r for r in res5 if r.name == "cached_preset_run").status == "FAIL"

    # Missing KNOWN_HISTORICAL_FIX when required fails
    res6 = smoke_live.run_smoke(
        api_url=API_URL,
        web_origin=WEB_ORIGIN,
        require_historical_fix=True,
        transport=_base_handler(review_label="MATCH"),
    )
    assert next(r for r in res6 if r.name == "cached_preset_run").status == "FAIL"


def test_build_cached_preset_request_blocks_non_cached_by_default() -> None:
    payload = smoke_live.build_cached_preset_request({"use_cached_preset": False, "case_id": "R05"})
    assert payload["use_cached_preset"] is True


def test_normalize_helpers_reject_bad_inputs() -> None:
    assert smoke_live.normalize_base_url("https://api.example.com/") == "https://api.example.com"
    assert smoke_live.normalize_origin("https://app.vercel.app/") == "https://app.vercel.app"
    with pytest.raises(ValueError):
        smoke_live.normalize_origin("https://app.vercel.app/subpath")
    with pytest.raises(ValueError):
        smoke_live.normalize_base_url("ftp://example.com")
