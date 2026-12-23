"""Live deployment smoke test for Flipcheck (API + warm PolicyEngine + CORS + SSE + export).

Runs zero paid LLM calls by default: it uses a curated preset with
``use_cached_preset=True`` and asserts ``data_origin == "RECORDED_TRACE"`` and
``total_cost_usd == 0``. Passing ``--allow-paid-llm`` is required to relax that
guard (the script itself still runs the cached preset flow unless extended).

Checked by default:
- ``health``: ``GET /health`` status and ``X-AGPL-Source``.
- ``source_offer``: ``GET /api/source`` license, ``git_sha``, URL format, and pinned upstream packages.
- ``engine_variables``: ``GET /engine/variables`` warm PolicyEngine check (bounded retry on ``503``).
- ``presets``: ``GET /presets`` presence of required presets and ``use_cached_preset == False``.
- ``cors``: ``OPTIONS /runs`` preflight (Origin, Methods, ``Access-Control-Allow-Headers``) and
  exposed headers (``X-AGPL-Source``, ``Retry-After``) on ``GET /api/source``.
- ``cached_preset_run``: end-to-end cached preset run, ``findings``, and ``household-summary``
  version/count validation cross-checked against ``findings``.
- ``sse_stream``: ``GET /runs/{id}/events`` SSE framing, ``COMPLETE`` event, and ``Last-Event-ID`` replay.
- ``export_download``: ``GET /runs/{id}/export`` vs ``export.zip`` (including ``Origin`` CORS check,
  ``bundle.json`` equality, ``households.json`` schema & count cross-checks, non-empty ``README.txt``,
  and static ``test_flipcheck_bundle.py`` check).

NOT checked by default (explicitly reported in output):
- ``source_url_resolution``: HTTP reachability of published source and upstream archive URLs.
  Pass ``--check-source-urls`` to perform ``HEAD`` (or streaming ``GET`` on ``405``) checks.
- ``forged_x_real_ip``: Forged ``X-Real-IP`` rate-limit bucket sharing on ``/runs/<nil>/revisions``.
  Pass ``--probe-forged-x-real-ip`` to run that probe. Even with that flag, ``X-Forwarded-For``
  and the ``/runs`` and ``/execute`` rate limiters are NOT checked.
- Executing ``test_flipcheck_bundle.py`` with ``pytest``: NOT run by this script; extract
  ``export.zip`` and run ``pytest test_flipcheck_bundle.py`` offline.
- CORS headers on ``429`` / ``503`` error responses: NOT checked (avoids triggering limits on live deployments).
- Live paid LLM drafting: NOT checked.

Example:
    python scripts/smoke_live.py \
        --api-url https://flipcheck-api.example.com \
        --web-origin https://flipcheck.vercel.app
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

Status = Literal["PASS", "FAIL", "SKIP"]

NIL_UUID = "00000000-0000-0000-0000-000000000000"
REQUIRED_PRESETS = frozenset({"R05", "R12", "CA_MEDICAID_1619B"})
REQUIRED_ZIP_MEMBERS = frozenset(
    {"bundle.json", "households.json", "test_flipcheck_bundle.py", "README.txt"}
)
TERMINAL_STATUSES = frozenset({"COMPLETE", "FAILED", "HALTED_SPEND_CAP"})
SOURCE_URL_FIELDS = (
    "repo_archive_url",
    "dockerfile_url",
    "requirements_lock_url",
    "acknowledgments_url",
)
EXPECTED_UPSTREAM = {
    ("policyengine-us", "2.239.23"),
    ("policyengine-us", "2.239.12"),
    ("policyengine-core", "3.49.42"),
}
LIVE_ENGINE_VERSION = "2.239.23"
ALLOWED_ENGINE_ROLES = frozenset({"current", "saved_older"})
REQUIRED_CORS_REQUEST_HEADERS = frozenset({"content-type", "idempotency-key"})
REQUIRED_EXPOSED_HEADERS = frozenset({"x-agpl-source", "retry-after"})
HOUSEHOLDS_TOP_KEYS = frozenset(
    {"schema_version", "run_id", "approval_hash", "households_tested", "versions", "households"}
)
HOUSEHOLD_ENTRY_KEYS = frozenset({"id", "inputs", "results"})
HOUSEHOLD_RESULT_KEYS = frozenset(
    {"engine_version", "role", "engine_answer", "expected_answer", "differs"}
)
HOUSEHOLD_VERSION_KEYS = frozenset(
    {"engine_version", "role", "households_compared", "households_differing"}
)
MAX_SSE_LINES = 2000


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str


class SmokeFailure(RuntimeError):
    """Raised when a single smoke check fails."""


def normalize_base_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Expected http(s) URL, got {url!r}")
    return cleaned


def normalize_origin(origin: str) -> str:
    cleaned = origin.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Expected http(s) origin, got {origin!r}")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"Web origin must not include a path, query, or fragment: {origin!r}")
    return f"{parsed.scheme}://{parsed.netloc}"


def _header_ci(response: httpx.Response, name: str) -> str:
    return response.headers.get(name, "").strip()


def _parse_header_set(response: httpx.Response, name: str) -> set[str]:
    return {h.strip().lower() for h in _header_ci(response, name).split(",") if h.strip()}


def _is_non_negative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _require_agpl_header(response: httpx.Response, context: str) -> None:
    value = _header_ci(response, "x-agpl-source")
    if value != "/api/source":
        raise SmokeFailure(f"{context}: expected X-AGPL-Source: /api/source, got {value!r}")


def _require_cors_response(response: httpx.Response, web_origin: str, context: str) -> tuple[str, list[str]]:
    allow_origin = _header_ci(response, "access-control-allow-origin")
    if allow_origin not in {web_origin, "*"}:
        raise SmokeFailure(
            f"{context} Access-Control-Allow-Origin={allow_origin!r} does not allow {web_origin!r}"
        )
    exposed = _parse_header_set(response, "access-control-expose-headers")
    missing_exposed = REQUIRED_EXPOSED_HEADERS - exposed
    if missing_exposed:
        raise SmokeFailure(
            f"{context} Access-Control-Expose-Headers missing {sorted(missing_exposed)} (got {sorted(exposed)})"
        )
    return allow_origin, sorted(exposed)


def _is_valid_https_or_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"https", "http"} and bool(parsed.netloc)


def build_cached_preset_request(
    preset_request: dict[str, Any], *, allow_paid_llm: bool = False
) -> dict[str, Any]:
    """Return a run-create payload guaranteed to stay on cached trace unless opted in."""
    payload = dict(preset_request)
    if not allow_paid_llm:
        payload["use_cached_preset"] = True
    if not payload.get("use_cached_preset") and not allow_paid_llm:
        raise SmokeFailure("Refusing to submit a non-cached run without --allow-paid-llm")
    return payload


def _valid_revision_probe_body() -> dict[str, Any]:
    """Syntactically valid RevisionCreateRequest for rate-limit probing on NIL_UUID.

    Hits revision_rate_limiter.check_and_record(client_ip) before the DB lookup
    returns 404 NOT_FOUND, so it performs zero DB writes and zero LLM calls.
    """
    return {
        "base_compilation_id": NIL_UUID,
        "clauses": [
            {
                "id": "C1",
                "type": "condition",
                "quote": "smoke probe placeholder clause text",
                "fields": [],
            }
        ],
        "rule": True,
        "open_questions": [],
    }


def _check_health(client: httpx.Client) -> None:
    resp = client.get("/health")
    if resp.status_code != 200:
        raise SmokeFailure(f"GET /health returned {resp.status_code}: {resp.text[:240]}")
    _require_agpl_header(resp, "GET /health")
    body = resp.json()
    if body.get("status") != "ok":
        raise SmokeFailure(f"GET /health returned unexpected body: {body!r}")


def _check_source(client: httpx.Client, *, require_source_urls: bool) -> tuple[str, list[str]]:
    resp = client.get("/api/source")
    if resp.status_code != 200:
        raise SmokeFailure(f"GET /api/source returned {resp.status_code}: {resp.text[:240]}")
    _require_agpl_header(resp, "GET /api/source")
    body = resp.json()

    if not body.get("license"):
        raise SmokeFailure("GET /api/source missing license field")
    git_sha = str(body.get("git_sha") or "").strip()
    if not git_sha:
        raise SmokeFailure("GET /api/source missing git_sha")

    url_values = [body.get(field) for field in SOURCE_URL_FIELDS]
    if any(not isinstance(val, str) for val in url_values):
        raise SmokeFailure("GET /api/source URL fields must be strings")

    non_empty = [val for val in url_values if val]
    if require_source_urls and len(non_empty) != len(SOURCE_URL_FIELDS):
        missing = [f for f in SOURCE_URL_FIELDS if not body.get(f)]
        raise SmokeFailure(f"GET /api/source missing published URL(s): {missing}")
    if non_empty and len(non_empty) != len(SOURCE_URL_FIELDS):
        raise SmokeFailure("GET /api/source has a mix of empty and populated source URL fields")
    for field in SOURCE_URL_FIELDS:
        val = body.get(field, "")
        if val:
            if not _is_valid_https_or_http_url(val):
                raise SmokeFailure(f"GET /api/source {field} is not a valid URL: {val!r}")
            if git_sha not in val:
                raise SmokeFailure(f"GET /api/source {field} does not include git_sha {git_sha!r}")

    upstream = body.get("upstream_packages")
    if not isinstance(upstream, list) or not upstream:
        raise SmokeFailure("GET /api/source missing upstream_packages")
    seen_upstream: set[tuple[str, str]] = set()
    urls_to_resolve: list[str] = list(non_empty)
    for pkg in upstream:
        name = str(pkg.get("name") or "")
        version = str(pkg.get("version") or "")
        archive_url = str(pkg.get("source_archive_url") or "")
        if not archive_url or not _is_valid_https_or_http_url(archive_url):
            raise SmokeFailure(f"GET /api/source invalid archive URL for {name}=={version}")
        seen_upstream.add((name, version))
        urls_to_resolve.append(archive_url)
    missing_upstream = EXPECTED_UPSTREAM - seen_upstream
    if missing_upstream:
        raise SmokeFailure(f"GET /api/source missing upstream packages: {sorted(missing_upstream)}")

    state = "published" if non_empty else "unpublished (empty strings)"
    detail = f"git_sha={git_sha}, source_urls={state}, upstream={len(upstream)}"
    return detail, urls_to_resolve


def _check_source_url_resolution(
    urls: list[str],
    *,
    enabled: bool,
    http_timeout_seconds: float,
    external_transport: httpx.BaseTransport | None = None,
) -> CheckResult:
    if not enabled:
        return CheckResult(
            "source_url_resolution",
            "SKIP",
            (
                "NOT CHECKED by default (only URL syntax and git_sha were validated in source_offer). "
                "Pass --check-source-urls to send HEAD/stream-GET requests to published source and upstream archive URLs."
            ),
        )
    if not urls:
        return CheckResult("source_url_resolution", "FAIL", "No source URLs available to verify.")

    checked = 0
    with httpx.Client(
        timeout=http_timeout_seconds,
        follow_redirects=True,
        transport=external_transport,
    ) as ext_client:
        for url in urls:
            resp = ext_client.head(url)
            if resp.status_code == 405:
                with ext_client.stream("GET", url) as get_resp:
                    status_code = get_resp.status_code
            else:
                status_code = resp.status_code
            if not (200 <= status_code < 300):
                return CheckResult(
                    "source_url_resolution",
                    "FAIL",
                    f"Source URL returned HTTP {status_code}: {url}",
                )
            checked += 1

    return CheckResult(
        "source_url_resolution",
        "PASS",
        f"Resolved {checked}/{len(urls)} source and upstream archive URL(s) with HTTP 2xx.",
    )


def _check_engine_variables(client: httpx.Client, *, timeout_seconds: float) -> str:
    deadline = time.monotonic() + min(timeout_seconds, 120.0)
    attempts = 0
    while True:
        attempts += 1
        resp = client.get("/engine/variables")
        if resp.status_code == 503:
            if time.monotonic() >= deadline:
                raise SmokeFailure(
                    f"GET /engine/variables still returned 503 after {attempts} attempt(s) "
                    f"within {min(timeout_seconds, 120.0):.0f}s"
                )
            raw_retry = _header_ci(resp, "retry-after")
            wait_s = int(raw_retry) if raw_retry.isdigit() else 2
            wait_s = min(15, max(1, wait_s))
            time.sleep(min(wait_s, max(0.0, deadline - time.monotonic())))
            continue
        if resp.status_code != 200:
            raise SmokeFailure(
                f"GET /engine/variables returned {resp.status_code}: {resp.text[:240]}"
            )
        _require_agpl_header(resp, "GET /engine/variables")
        body = resp.json()
        engine_version = body.get("engine_version")
        if engine_version != LIVE_ENGINE_VERSION:
            raise SmokeFailure(
                f"GET /engine/variables engine_version={engine_version!r}, expected {LIVE_ENGINE_VERSION!r}"
            )
        outputs = body.get("output_variables")
        inputs = body.get("input_fields")
        if not isinstance(outputs, list) or not outputs:
            raise SmokeFailure("GET /engine/variables returned empty or invalid output_variables")
        if not isinstance(inputs, list) or not inputs:
            raise SmokeFailure("GET /engine/variables returned empty or invalid input_fields")
        for label, entries in (("output_variables", outputs), ("input_fields", inputs)):
            sample = entries[0]
            if not isinstance(sample, dict) or not sample.get("name"):
                raise SmokeFailure(f"GET /engine/variables malformed entry in {label}: {sample!r}")
        return (
            f"engine_version={engine_version}, output_variables={len(outputs)}, "
            f"input_fields={len(inputs)}, attempts={attempts}"
        )


def _check_presets(client: httpx.Client, preset_id: str) -> dict[str, Any]:
    resp = client.get("/presets")
    if resp.status_code != 200:
        raise SmokeFailure(f"GET /presets returned {resp.status_code}: {resp.text[:240]}")
    _require_agpl_header(resp, "GET /presets")
    items = resp.json()
    if not isinstance(items, list) or not items:
        raise SmokeFailure("GET /presets returned an empty or non-list payload")

    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        cid = item.get("case_id")
        if not cid or not isinstance(item.get("request"), dict):
            raise SmokeFailure(f"GET /presets returned malformed entry: {item!r}")
        if item["request"].get("use_cached_preset") is not False:
            raise SmokeFailure(f"Preset {cid} unexpectedly exposes use_cached_preset != False")
        by_id[str(cid)] = item

    missing = REQUIRED_PRESETS - set(by_id.keys())
    if missing:
        raise SmokeFailure(f"GET /presets missing expected preset(s): {sorted(missing)}")
    if preset_id not in by_id:
        raise SmokeFailure(f"Requested preset {preset_id!r} not in {sorted(by_id.keys())}")
    return by_id[preset_id]


def _check_cors(client: httpx.Client, web_origin: str) -> str:
    preflight = client.options(
        "/runs",
        headers={
            "Origin": web_origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,idempotency-key",
        },
    )
    if not (200 <= preflight.status_code < 300):
        raise SmokeFailure(f"CORS preflight returned {preflight.status_code}: {preflight.text[:240]}")
    allow_origin = _header_ci(preflight, "access-control-allow-origin")
    if allow_origin not in {web_origin, "*"}:
        raise SmokeFailure(
            f"CORS preflight Access-Control-Allow-Origin={allow_origin!r} does not allow {web_origin!r}"
        )
    allow_methods = {m.strip().upper() for m in _header_ci(preflight, "access-control-allow-methods").split(",") if m.strip()}
    if "POST" not in allow_methods and "*" not in allow_methods:
        raise SmokeFailure(f"CORS preflight does not allow POST: {allow_methods!r}")
    allow_headers = _parse_header_set(preflight, "access-control-allow-headers")
    if "*" not in allow_headers:
        missing_headers = REQUIRED_CORS_REQUEST_HEADERS - allow_headers
        if missing_headers:
            raise SmokeFailure(
                f"CORS preflight Access-Control-Allow-Headers missing {sorted(missing_headers)} "
                f"(got {sorted(allow_headers)})"
            )

    actual = client.get("/api/source", headers={"Origin": web_origin})
    if actual.status_code != 200:
        raise SmokeFailure(f"CORS GET /api/source returned {actual.status_code}")
    actual_allow_origin, exposed = _require_cors_response(actual, web_origin, "CORS GET /api/source")
    return (
        f"origin={actual_allow_origin}, allow_headers={sorted(allow_headers)}, "
        f"exposed={exposed} (429/503 error CORS not checked)"
    )


def _check_forged_x_real_ip(client: httpx.Client, *, probe: bool) -> CheckResult:
    if not probe:
        sentinel = "203.0.113.99"
        resp = client.get("/health", headers={"X-Real-IP": sentinel})
        if resp.status_code != 200:
            return CheckResult(
                "forged_x_real_ip",
                "FAIL",
                f"GET /health with forged X-Real-IP returned {resp.status_code}",
            )
        if sentinel in resp.text or any(sentinel in v for v in resp.headers.values()):
            return CheckResult(
                "forged_x_real_ip",
                "FAIL",
                "Response unexpectedly reflected forged X-Real-IP header value",
            )
        return CheckResult(
            "forged_x_real_ip",
            "SKIP",
            (
                "NOT CHECKED by default (single GET /health returned 200 without echoing X-Real-IP). "
                "Pass --probe-forged-x-real-ip (up to 32 zero-DB-write 404/429 requests to /runs/<nil>/revisions) "
                "to prove forged X-Real-IP cannot split buckets. Even with that flag, X-Forwarded-For and "
                "the /runs and /execute limiters are NOT checked."
            ),
        )

    body = _valid_revision_probe_body()
    path = f"/runs/{NIL_UUID}/revisions"
    hit_429_at: int | None = None
    retry_after = ""
    for i in range(1, 32):
        forged_ip = f"203.0.113.{i}"
        resp = client.post(path, json=body, headers={"X-Real-IP": forged_ip})
        if resp.status_code == 429:
            err_body = resp.json()
            if err_body.get("code") != "RATE_OR_QUEUE_LIMIT":
                return CheckResult(
                    "forged_x_real_ip",
                    "FAIL",
                    f"Request {i} returned 429 with unexpected code: {err_body!r}",
                )
            retry_after = _header_ci(resp, "retry-after")
            if not retry_after.isdigit():
                return CheckResult(
                    "forged_x_real_ip",
                    "FAIL",
                    f"429 response missing numeric Retry-After header (got {retry_after!r})",
                )
            hit_429_at = i
            break
        if resp.status_code != 404:
            return CheckResult(
                "forged_x_real_ip",
                "FAIL",
                f"Request {i} with forged X-Real-IP={forged_ip} returned {resp.status_code}: {resp.text[:200]}",
            )

    if hit_429_at is None:
        return CheckResult(
            "forged_x_real_ip",
            "FAIL",
            "All 31 requests with distinct forged X-Real-IP headers returned 404; edge/config appears to honor caller-supplied X-Real-IP.",
        )

    confirm = client.post(path, json=body, headers={"X-Real-IP": "203.0.113.250"})
    if confirm.status_code != 429:
        return CheckResult(
            "forged_x_real_ip",
            "FAIL",
            f"Follow-up request with fresh forged X-Real-IP=203.0.113.250 bypassed limit (status {confirm.status_code}).",
        )
    return CheckResult(
        "forged_x_real_ip",
        "PASS",
        (
            f"Forged X-Real-IP shared one bucket (429 RATE_OR_QUEUE_LIMIT at request {hit_429_at}, "
            f"Retry-After={retry_after}s, fresh IP also 429). X-Forwarded-For and /runs or /execute "
            "limiters are NOT checked."
        ),
    )


def _validate_household_summary(
    summary: dict[str, Any],
    *,
    run_id: str,
    findings: list[dict[str, Any]],
    has_saved_older: bool,
    older_engine_version: str | None,
    require_historical_fix: bool,
) -> tuple[int, list[dict[str, Any]]]:
    if str(summary.get("run_id")) != run_id:
        raise SmokeFailure(f"household-summary run_id mismatch: {summary.get('run_id')!r} != {run_id!r}")
    tested = summary.get("households_tested")
    if not _is_non_negative_int(tested) or tested <= 0:
        raise SmokeFailure(f"household-summary reported households_tested={tested!r}")

    versions = summary.get("versions")
    if not isinstance(versions, list) or not versions:
        raise SmokeFailure("household-summary missing or empty versions list")

    by_version: dict[str, dict[str, Any]] = {}
    for entry in versions:
        if not isinstance(entry, dict) or set(entry.keys()) != HOUSEHOLD_VERSION_KEYS:
            raise SmokeFailure(f"household-summary malformed version entry: {entry!r}")
        ev = str(entry["engine_version"])
        if ev in by_version:
            raise SmokeFailure(f"household-summary contains duplicate engine_version {ev!r}")
        role = entry["role"]
        if role not in ALLOWED_ENGINE_ROLES:
            raise SmokeFailure(f"household-summary invalid role {role!r} for {ev!r}")
        compared = entry["households_compared"]
        differing = entry["households_differing"]
        if not _is_non_negative_int(compared) or not _is_non_negative_int(differing):
            raise SmokeFailure(f"household-summary non-integer counts for {ev!r}: {entry!r}")
        if differing > compared or compared > tested:
            raise SmokeFailure(
                f"household-summary inconsistent counts for {ev!r}: "
                f"differing={differing}, compared={compared}, tested={tested}"
            )
        by_version[ev] = entry

    if LIVE_ENGINE_VERSION not in by_version or by_version[LIVE_ENGINE_VERSION]["role"] != "current":
        raise SmokeFailure(
            f"household-summary missing current engine {LIVE_ENGINE_VERSION!r}: {sorted(by_version.keys())}"
        )

    if require_historical_fix and has_saved_older and older_engine_version:
        older = by_version.get(older_engine_version)
        if not older or older["role"] != "saved_older":
            raise SmokeFailure(
                f"household-summary missing saved_older version {older_engine_version!r}"
            )

    # Cross-check summary versions and differing counts against pair-level findings.
    historical_fixes = [f for f in findings if f.get("review_label") == "KNOWN_HISTORICAL_FIX"]
    needs_review = [f for f in findings if f.get("review_label") == "NEEDS_REVIEW"]
    for finding in findings:
        outputs = finding.get("engine_outputs")
        if not isinstance(outputs, dict):
            raise SmokeFailure(f"finding {finding.get('pair_id')!r} missing engine_outputs dict")
        for ev in outputs:
            if ev not in by_version:
                raise SmokeFailure(
                    f"finding {finding.get('pair_id')!r} references engine_version {ev!r} "
                    f"missing from household-summary {sorted(by_version.keys())}"
                )

    current_diff = by_version[LIVE_ENGINE_VERSION]["households_differing"]
    if needs_review and current_diff == 0:
        raise SmokeFailure(
            f"household-summary reports 0 differing households for {LIVE_ENGINE_VERSION} "
            f"but findings has {len(needs_review)} NEEDS_REVIEW pair(s)"
        )
    if not needs_review and current_diff > 0:
        raise SmokeFailure(
            f"household-summary reports {current_diff} differing households for {LIVE_ENGINE_VERSION} "
            "but findings has 0 NEEDS_REVIEW pairs"
        )
    if historical_fixes:
        older_diffs = [
            e["households_differing"] for e in versions if e["role"] == "saved_older"
        ]
        if not older_diffs or sum(older_diffs) == 0:
            raise SmokeFailure(
                f"findings has {len(historical_fixes)} KNOWN_HISTORICAL_FIX pair(s) "
                "but household-summary reports 0 differing saved_older households"
            )

    return tested, versions


def _validate_households_json(
    households_doc: Any,
    *,
    run_id: str,
    approval_hash: str,
    summary_tested: int,
    summary_versions: list[dict[str, Any]],
) -> None:
    if not isinstance(households_doc, dict) or set(households_doc.keys()) != HOUSEHOLDS_TOP_KEYS:
        raise SmokeFailure("export.zip households.json keys do not match expected schema")
    if households_doc["schema_version"] != "flipcheck-households/v1":
        raise SmokeFailure(
            f"export.zip households.json unexpected schema_version={households_doc['schema_version']!r}"
        )
    if str(households_doc["run_id"]) != run_id or households_doc["approval_hash"] != approval_hash:
        raise SmokeFailure("export.zip households.json run_id or approval_hash mismatch")

    hh_list = households_doc["households"]
    if not isinstance(hh_list, list):
        raise SmokeFailure("export.zip households.json households field must be a list")
    if not _is_non_negative_int(households_doc["households_tested"]):
        raise SmokeFailure("export.zip households.json households_tested must be a non-negative int")
    if households_doc["households_tested"] != len(hh_list):
        raise SmokeFailure(
            f"export.zip households.json households_tested={households_doc['households_tested']} "
            f"!= len(households)={len(hh_list)}"
        )
    if households_doc["households_tested"] != summary_tested:
        raise SmokeFailure(
            f"export.zip households.json households_tested={households_doc['households_tested']} "
            f"!= household-summary households_tested={summary_tested}"
        )

    versions = households_doc["versions"]
    if not isinstance(versions, list) or not versions:
        raise SmokeFailure("export.zip households.json missing or empty versions list")
    actual_counts: dict[str, dict[str, int]] = {}
    for ver in versions:
        if not isinstance(ver, dict) or set(ver.keys()) != HOUSEHOLD_VERSION_KEYS:
            raise SmokeFailure(f"export.zip households.json malformed version entry: {ver!r}")
        ev = str(ver["engine_version"])
        if ev in actual_counts:
            raise SmokeFailure(f"export.zip households.json duplicate engine_version {ev!r}")
        actual_counts[ev] = {"compared": 0, "differing": 0}

    summary_by_ver = {str(v["engine_version"]): v for v in summary_versions}
    hh_by_ver = {str(v["engine_version"]): v for v in versions}
    if hh_by_ver != summary_by_ver:
        raise SmokeFailure("export.zip households.json versions do not match household-summary")

    for hh in hh_list:
        if not isinstance(hh, dict) or set(hh.keys()) != HOUSEHOLD_ENTRY_KEYS:
            raise SmokeFailure(f"export.zip households.json malformed household entry: {hh!r}")
        if not isinstance(hh["id"], str) or not hh["id"]:
            raise SmokeFailure("export.zip households.json household id must be a non-empty string")
        if not isinstance(hh["inputs"], dict):
            raise SmokeFailure(f"export.zip households.json {hh['id']} inputs must be an object")
        results = hh["results"]
        if not isinstance(results, list) or not results:
            raise SmokeFailure(f"export.zip households.json {hh['id']} results must be a non-empty list")
        seen_versions: set[str] = set()
        for res in results:
            if not isinstance(res, dict) or set(res.keys()) != HOUSEHOLD_RESULT_KEYS:
                raise SmokeFailure(f"export.zip households.json {hh['id']} malformed result: {res!r}")
            ev = str(res["engine_version"])
            if ev not in actual_counts:
                raise SmokeFailure(f"export.zip households.json {hh['id']} unknown engine_version {ev!r}")
            if ev in seen_versions:
                raise SmokeFailure(f"export.zip households.json {hh['id']} duplicate result for {ev!r}")
            seen_versions.add(ev)
            if type(res["differs"]) is not bool:
                raise SmokeFailure(f"export.zip households.json {hh['id']} differs must be a boolean")
            if res["expected_answer"] is not None and res["engine_answer"] is not None:
                actual_counts[ev]["compared"] += 1
            if res["differs"]:
                actual_counts[ev]["differing"] += 1

    for ver in versions:
        ev = str(ver["engine_version"])
        if ver["households_compared"] != actual_counts[ev]["compared"]:
            raise SmokeFailure(
                f"export.zip households.json {ev} households_compared={ver['households_compared']} "
                f"!= counted {actual_counts[ev]['compared']}"
            )
        if ver["households_differing"] != actual_counts[ev]["differing"]:
            raise SmokeFailure(
                f"export.zip households.json {ev} households_differing={ver['households_differing']} "
                f"!= counted {actual_counts[ev]['differing']}"
            )


def _read_sse_events(
    client: httpx.Client,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    stop_on_complete: bool = True,
) -> list[tuple[int | None, dict[str, Any]]]:
    req_headers = {"Accept": "text/event-stream", **(headers or {})}
    events: list[tuple[int | None, dict[str, Any]]] = []
    with client.stream("GET", path, headers=req_headers) as resp:
        if resp.status_code != 200:
            raise SmokeFailure(f"GET {path} returned {resp.status_code}")
        _require_agpl_header(resp, f"GET {path}")
        ctype = _header_ci(resp, "content-type").lower()
        if "text/event-stream" not in ctype:
            raise SmokeFailure(f"GET {path} unexpected Content-Type: {ctype!r}")

        cur_id: int | None = None
        cur_data: list[str] = []
        lines_seen = 0

        def flush() -> bool:
            nonlocal cur_id, cur_data
            if not cur_data:
                cur_id = None
                return False
            raw = "\n".join(cur_data)
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not _is_non_negative_int(payload.get("step_index")):
                raise SmokeFailure(f"GET {path} emitted invalid RunStepEvent: {payload!r}")
            if cur_id is not None and cur_id != payload["step_index"]:
                raise SmokeFailure(
                    f"GET {path} SSE id={cur_id} does not match step_index={payload['step_index']}"
                )
            events.append((cur_id, payload))
            is_complete = payload.get("step_type") == "COMPLETE"
            cur_id = None
            cur_data = []
            return stop_on_complete and is_complete

        for line in resp.iter_lines():
            lines_seen += 1
            if lines_seen > MAX_SSE_LINES:
                raise SmokeFailure(f"GET {path} exceeded {MAX_SSE_LINES} SSE lines without ending")
            if line == "":
                if flush():
                    break
            elif line.startswith("id:"):
                raw_id = line[3:].strip()
                if not raw_id.isdigit():
                    raise SmokeFailure(f"GET {path} emitted non-numeric SSE id: {raw_id!r}")
                cur_id = int(raw_id)
            elif line.startswith("data:"):
                cur_data.append(line[5:].lstrip())
        else:
            flush()
    return events


def _check_sse_stream(client: httpx.Client, *, run_id: str) -> str:
    path = f"/runs/{run_id}/events"
    events = _read_sse_events(client, path, stop_on_complete=True)
    if not events:
        raise SmokeFailure(f"GET {path} emitted zero SSE events for completed run {run_id}")
    if not any(ev.get("step_type") == "COMPLETE" for _, ev in events):
        raise SmokeFailure(f"GET {path} did not emit a COMPLETE event for completed run {run_id}")
    last_step = max(ev["step_index"] for _, ev in events)

    replayed = _read_sse_events(
        client,
        path,
        headers={"Last-Event-ID": str(last_step)},
        stop_on_complete=False,
    )
    stale = [ev["step_index"] for _, ev in replayed if ev["step_index"] <= last_step]
    if stale:
        raise SmokeFailure(
            f"GET {path} with Last-Event-ID={last_step} replayed already-seen step_index(es): {stale}"
        )
    return f"events={len(events)}, last_step={last_step}, last_event_id_replay=clean"


def _run_cached_preset_and_export(
    client: httpx.Client,
    preset: dict[str, Any],
    *,
    web_origin: str,
    timeout_seconds: float,
    allow_paid_llm: bool,
    require_historical_fix: bool,
) -> tuple[str, str, str]:
    case_id = str(preset["case_id"])
    extras_resp = client.get(f"/presets/{case_id}/extras")
    if extras_resp.status_code != 200:
        raise SmokeFailure(f"GET /presets/{case_id}/extras returned {extras_resp.status_code}")
    _require_agpl_header(extras_resp, f"GET /presets/{case_id}/extras")
    extras = extras_resp.json()

    run_payload = build_cached_preset_request(preset["request"], allow_paid_llm=allow_paid_llm)
    idem_key = f"smoke-live-{case_id}-{uuid.uuid4()}"
    create_resp = client.post("/runs", json=run_payload, headers={"Idempotency-Key": idem_key})
    if create_resp.status_code != 201:
        raise SmokeFailure(f"POST /runs returned {create_resp.status_code}: {create_resp.text[:300]}")
    _require_agpl_header(create_resp, "POST /runs")
    run = create_resp.json()
    run_id = str(run["id"])

    if not allow_paid_llm:
        if run.get("data_origin") != "RECORDED_TRACE":
            raise SmokeFailure(f"Expected data_origin=RECORDED_TRACE, got {run.get('data_origin')!r}")
        if float(run.get("total_cost_usd", 0)) != 0.0:
            raise SmokeFailure(f"Expected zero LLM cost for cached preset, got {run.get('total_cost_usd')!r}")
    if run.get("status") != "AWAITING_APPROVAL":
        raise SmokeFailure(f"Expected AWAITING_APPROVAL after cached preset create, got {run.get('status')!r}")

    active_comp_id = str(run["active_compilation_id"])
    comp_resp = client.get(f"/runs/{run_id}/compilations/{active_comp_id}")
    if comp_resp.status_code != 200:
        raise SmokeFailure(f"GET compilation returned {comp_resp.status_code}: {comp_resp.text[:240]}")
    comp = comp_resp.json()

    suggested = extras.get("suggested_revision")
    if isinstance(suggested, dict) and suggested.get("rule") is not None:
        rev_resp = client.post(
            f"/runs/{run_id}/revisions",
            json={
                "base_compilation_id": active_comp_id,
                "clauses": comp["clauses"],
                "rule": suggested["rule"],
                "open_questions": comp.get("open_questions", []),
            },
        )
        if rev_resp.status_code != 201:
            raise SmokeFailure(f"POST /runs/{run_id}/revisions returned {rev_resp.status_code}: {rev_resp.text[:240]}")
        active_comp_id = str(rev_resp.json()["id"])

    context_defaults = {"state_code": preset["request"]["jurisdiction"]}
    preview_resp = client.post(
        f"/runs/{run_id}/approval-preview",
        json={"compilation_id": active_comp_id, "context_defaults": context_defaults},
    )
    if preview_resp.status_code != 200:
        raise SmokeFailure(
            f"POST /runs/{run_id}/approval-preview returned {preview_resp.status_code}: {preview_resp.text[:240]}"
        )
    approval_hash = str(preview_resp.json()["approval_hash"])

    approve_resp = client.post(
        f"/runs/{run_id}/approve",
        json={
            "compilation_id": active_comp_id,
            "approval_hash": approval_hash,
            "context_defaults": context_defaults,
            "reviewer_label": "smoke_live",
        },
    )
    if approve_resp.status_code != 200:
        raise SmokeFailure(f"POST /runs/{run_id}/approve returned {approve_resp.status_code}: {approve_resp.text[:240]}")
    if approve_resp.json().get("approved_hash") != approval_hash:
        raise SmokeFailure("Approved hash returned by /approve does not match preview hash")

    has_saved_older = bool(extras.get("has_saved_older_results"))
    older_engine_version = extras.get("older_engine_version")
    exec_resp = client.post(
        f"/runs/{run_id}/execute",
        json={"approval_hash": approval_hash, "include_seeded_historical": has_saved_older},
    )
    if exec_resp.status_code != 202:
        raise SmokeFailure(f"POST /runs/{run_id}/execute returned {exec_resp.status_code}: {exec_resp.text[:240]}")

    deadline = time.monotonic() + timeout_seconds
    final_run = run
    while True:
        poll = client.get(f"/runs/{run_id}")
        if poll.status_code != 200:
            raise SmokeFailure(f"GET /runs/{run_id} returned {poll.status_code}")
        final_run = poll.json()
        if final_run.get("status") in TERMINAL_STATUSES:
            break
        if time.monotonic() >= deadline:
            raise SmokeFailure(
                f"Run {run_id} did not reach terminal status within {timeout_seconds}s "
                f"(last status={final_run.get('status')!r})"
            )
        time.sleep(1.0)

    if final_run.get("status") != "COMPLETE":
        raise SmokeFailure(f"Run {run_id} ended with status {final_run.get('status')!r}")
    if not allow_paid_llm and float(final_run.get("total_cost_usd", 0)) != 0.0:
        raise SmokeFailure(f"Cached preset run incurred non-zero cost: {final_run.get('total_cost_usd')!r}")

    findings_resp = client.get(f"/runs/{run_id}/findings")
    if findings_resp.status_code != 200:
        raise SmokeFailure(f"GET /runs/{run_id}/findings returned {findings_resp.status_code}")
    findings = findings_resp.json()
    if not isinstance(findings, list) or not findings:
        raise SmokeFailure(f"GET /runs/{run_id}/findings returned empty or invalid list")

    historical_fixes = [f for f in findings if f.get("review_label") == "KNOWN_HISTORICAL_FIX"]
    needs_review = [f for f in findings if f.get("review_label") == "NEEDS_REVIEW"]
    for row in historical_fixes:
        if not row.get("preset_disclosure"):
            raise SmokeFailure("KNOWN_HISTORICAL_FIX finding is missing preset_disclosure")
    if require_historical_fix and has_saved_older and not historical_fixes:
        raise SmokeFailure(
            f"Preset {case_id} expects seeded 2.239.12 outputs, but 0 KNOWN_HISTORICAL_FIX findings were returned. "
            "Check SEED_HISTORICAL_CACHE=1."
        )

    summary_resp = client.get(f"/runs/{run_id}/household-summary")
    if summary_resp.status_code != 200:
        raise SmokeFailure(f"GET /runs/{run_id}/household-summary returned {summary_resp.status_code}")
    summary = summary_resp.json()
    tested, summary_versions = _validate_household_summary(
        summary,
        run_id=run_id,
        findings=findings,
        has_saved_older=has_saved_older,
        older_engine_version=str(older_engine_version) if older_engine_version else None,
        require_historical_fix=require_historical_fix,
    )

    export_detail = _check_exports(
        client,
        run_id=run_id,
        approval_hash=approval_hash,
        expected_origin="RECORDED_TRACE" if not allow_paid_llm else None,
        web_origin=web_origin,
        summary_tested=tested,
        summary_versions=summary_versions,
    )
    run_detail = (
        f"preset={case_id}, run_id={run_id}, households_tested={tested}, "
        f"versions={sorted(v['engine_version'] for v in summary_versions)}, "
        f"findings={len(findings)}, historical_fix={len(historical_fixes)}, "
        f"needs_review={len(needs_review)}, cost_usd={final_run.get('total_cost_usd')}"
    )
    return run_id, run_detail, export_detail


def _check_exports(
    client: httpx.Client,
    *,
    run_id: str,
    approval_hash: str,
    expected_origin: str | None,
    web_origin: str,
    summary_tested: int,
    summary_versions: list[dict[str, Any]],
) -> str:
    exp_resp = client.get(f"/runs/{run_id}/export")
    if exp_resp.status_code != 200:
        raise SmokeFailure(f"GET /runs/{run_id}/export returned {exp_resp.status_code}")
    _require_agpl_header(exp_resp, f"GET /runs/{run_id}/export")
    bundle = exp_resp.json()
    if str(bundle.get("run_id")) != run_id:
        raise SmokeFailure(f"export bundle run_id mismatch: {bundle.get('run_id')!r} != {run_id!r}")
    if bundle.get("approval_hash") != approval_hash:
        raise SmokeFailure("export bundle approval_hash mismatch")
    if expected_origin and bundle.get("data_origin") != expected_origin:
        raise SmokeFailure(
            f"export bundle data_origin={bundle.get('data_origin')!r}, expected {expected_origin!r}"
        )

    zip_resp = client.get(f"/runs/{run_id}/export.zip", headers={"Origin": web_origin})
    if zip_resp.status_code != 200:
        raise SmokeFailure(f"GET /runs/{run_id}/export.zip returned {zip_resp.status_code}")
    _require_agpl_header(zip_resp, f"GET /runs/{run_id}/export.zip")
    _require_cors_response(zip_resp, web_origin, "CORS GET /runs/{id}/export.zip")
    ctype = _header_ci(zip_resp, "content-type").lower()
    if "application/zip" not in ctype:
        raise SmokeFailure(f"export.zip unexpected Content-Type: {ctype!r}")
    cdisp = _header_ci(zip_resp, "content-disposition")
    expected_filename = f"flipcheck-evidence-{run_id}.zip"
    if expected_filename not in cdisp:
        raise SmokeFailure(f"export.zip Content-Disposition={cdisp!r} missing {expected_filename!r}")

    try:
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = set(zf.namelist())
            missing = REQUIRED_ZIP_MEMBERS - names
            if missing:
                raise SmokeFailure(f"export.zip missing member(s): {sorted(missing)}")
            zip_bundle = json.loads(zf.read("bundle.json").decode("utf-8"))
            if str(zip_bundle.get("run_id")) != run_id or zip_bundle.get("approval_hash") != approval_hash:
                raise SmokeFailure("export.zip bundle.json run_id or approval_hash mismatch")
            if zip_bundle != bundle:
                raise SmokeFailure("export.zip bundle.json does not match GET /runs/{id}/export")
            bundle_versions = bundle.get("engine_versions")
            if isinstance(bundle_versions, list) and sorted(bundle_versions) != sorted(
                str(v["engine_version"]) for v in summary_versions
            ):
                raise SmokeFailure(
                    f"export bundle engine_versions={bundle_versions!r} does not match "
                    f"household-summary {[v['engine_version'] for v in summary_versions]!r}"
                )
            households_doc = json.loads(zf.read("households.json").decode("utf-8"))
            _validate_households_json(
                households_doc,
                run_id=run_id,
                approval_hash=approval_hash,
                summary_tested=summary_tested,
                summary_versions=summary_versions,
            )
            readme = zf.read("README.txt").decode("utf-8")
            if not readme.strip():
                raise SmokeFailure("export.zip README.txt is empty")
            test_py = zf.read("test_flipcheck_bundle.py").decode("utf-8")
            if run_id in test_py or approval_hash in test_py:
                raise SmokeFailure("export.zip test_flipcheck_bundle.py unexpectedly contains run-specific identifiers")
    except zipfile.BadZipFile as exc:
        raise SmokeFailure(f"export.zip is not a valid ZIP archive: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SmokeFailure(f"export.zip contains malformed JSON: {exc}") from exc

    return (
        f"json_ok=true, zip_matches_export=true, households_ok=true, readme_ok=true, "
        f"zip_cors_ok=true, zip_bytes={len(zip_resp.content)}, members={sorted(names)} "
        "(offline pytest test_flipcheck_bundle.py not executed)"
    )


def run_smoke(
    *,
    api_url: str,
    web_origin: str,
    preset_id: str = "R05",
    timeout_seconds: float = 180.0,
    http_timeout_seconds: float = 30.0,
    require_source_urls: bool = False,
    check_source_urls: bool = False,
    require_historical_fix: bool = False,
    probe_forged_x_real_ip: bool = False,
    allow_paid_llm: bool = False,
    transport: httpx.BaseTransport | None = None,
    external_transport: httpx.BaseTransport | None = None,
) -> list[CheckResult]:
    base_url = normalize_base_url(api_url)
    origin = normalize_origin(web_origin)
    results: list[CheckResult] = []

    with httpx.Client(base_url=base_url, timeout=http_timeout_seconds, transport=transport) as client:
        def record(name: str, fn) -> Any:
            try:
                detail = fn()
            except Exception as exc:
                results.append(CheckResult(name, "FAIL", str(exc)))
                return None
            results.append(CheckResult(name, "PASS", detail if isinstance(detail, str) else "ok"))
            return detail

        record("health", lambda: _check_health(client))

        source_urls_holder: dict[str, list[str]] = {"urls": []}

        def _do_source() -> str:
            detail, urls = _check_source(client, require_source_urls=require_source_urls)
            source_urls_holder["urls"] = urls
            return detail

        record("source_offer", _do_source)

        try:
            results.append(
                _check_source_url_resolution(
                    source_urls_holder["urls"],
                    enabled=check_source_urls,
                    http_timeout_seconds=http_timeout_seconds,
                    external_transport=external_transport,
                )
            )
        except Exception as exc:
            results.append(CheckResult("source_url_resolution", "FAIL", str(exc)))

        record("engine_variables", lambda: _check_engine_variables(client, timeout_seconds=timeout_seconds))

        selected_preset_holder: dict[str, Any] = {}

        def _do_presets() -> str:
            selected_preset_holder["preset"] = _check_presets(client, preset_id)
            return f"found {sorted(REQUIRED_PRESETS)}, selected={preset_id}"

        record("presets", _do_presets)
        record("cors", lambda: _check_cors(client, origin))

        completed_run_id: str | None = None
        if "preset" in selected_preset_holder:
            try:
                completed_run_id, run_detail, export_detail = _run_cached_preset_and_export(
                    client,
                    selected_preset_holder["preset"],
                    web_origin=origin,
                    timeout_seconds=timeout_seconds,
                    allow_paid_llm=allow_paid_llm,
                    require_historical_fix=require_historical_fix,
                )
                results.append(CheckResult("cached_preset_run", "PASS", run_detail))
                results.append(CheckResult("export_download", "PASS", export_detail))
            except Exception as exc:
                results.append(CheckResult("cached_preset_run", "FAIL", str(exc)))
        else:
            results.append(
                CheckResult("cached_preset_run", "FAIL", "Skipped because /presets check failed")
            )

        if completed_run_id is not None:
            record("sse_stream", lambda: _check_sse_stream(client, run_id=completed_run_id))

        # Run forged X-Real-IP probe last so hitting 30/min /revisions never blocks preset revision above.
        try:
            results.append(_check_forged_x_real_ip(client, probe=probe_forged_x_real_ip))
        except Exception as exc:
            results.append(CheckResult("forged_x_real_ip", "FAIL", str(exc)))

    return results


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", required=True, help="API base URL (e.g. https://api.example.com)")
    parser.add_argument("--web-origin", required=True, help="Web origin for CORS check (e.g. https://app.vercel.app)")
    parser.add_argument(
        "--preset",
        default="R05",
        choices=sorted(REQUIRED_PRESETS),
        help="Cached preset to execute end-to-end (default: R05, 20 households)",
    )
    parser.add_argument("--timeout-seconds", type=float, default=180.0, help="Max wait for engine run completion")
    parser.add_argument("--http-timeout-seconds", type=float, default=30.0, help="Per-request HTTP timeout")
    parser.add_argument(
        "--require-source-urls",
        action="store_true",
        help="Fail if /api/source returns empty URL fields (use after public source repo is live)",
    )
    parser.add_argument(
        "--check-source-urls",
        action="store_true",
        help="Issue HEAD (or streaming GET on 405) requests to verify /api/source and upstream archive URLs resolve.",
    )
    parser.add_argument(
        "--require-historical-fix",
        action="store_true",
        help="Fail if a preset with saved 2.239.12 outputs does not return a KNOWN_HISTORICAL_FIX finding",
    )
    parser.add_argument(
        "--probe-forged-x-real-ip",
        action="store_true",
        help=(
            "Actively probe POST /runs/<nil>/revisions with up to 32 distinct forged X-Real-IP headers "
            "(zero DB writes, zero LLM calls) to assert 429 RATE_OR_QUEUE_LIMIT bucket sharing. "
            "Does not test X-Forwarded-For or /runs and /execute limiters."
        ),
    )
    parser.add_argument(
        "--allow-paid-llm",
        action="store_true",
        help="Explicitly allow non-cached LLM runs (default False: refuses any non-cached run).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON summary to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    results = run_smoke(
        api_url=args.api_url,
        web_origin=args.web_origin,
        preset_id=args.preset,
        timeout_seconds=args.timeout_seconds,
        http_timeout_seconds=args.http_timeout_seconds,
        require_source_urls=args.require_source_urls,
        check_source_urls=args.check_source_urls,
        require_historical_fix=args.require_historical_fix,
        probe_forged_x_real_ip=args.probe_forged_x_real_ip,
        allow_paid_llm=args.allow_paid_llm,
    )
    failed = [r for r in results if r.status == "FAIL"]
    if args.json:
        print(json.dumps({"ok": not failed, "results": [asdict(r) for r in results]}, indent=2))
    else:
        for res in results:
            print(f"[{res.status}] {res.name}: {res.detail}")
        print(f"Summary: {len(results) - len(failed)}/{len(results)} non-failing ({len(failed)} failed)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
