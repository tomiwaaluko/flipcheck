"""Repeatable Docker end-to-end integration test for Flipcheck Wave 1.

Starts a postgres:17-alpine container (`e2e-pg`) and the built Flipcheck
app container (`e2e-app`) on a dedicated bridge network (`e2e-net`) with
a 2 GB / 2 CPU limit and a local fake Anthropic model server (zero real API
calls or spending). Verifies the full flow:
  1. Container startup, /health, /api/source, and warm /engine/variables
  2. Custom-run variable validation rejection on unsupported fields
  3. Custom R12 run drafted via real flipcheck_core prompts & checker against
     the fake model server
  4. Human revision resolving Q1, approval-preview, and approve
  5. Stale-edit guard (editing after approval clears hash -> 409 STALE_APPROVAL_HASH)
  6. Execution on real policyengine-us==2.239.23, killing and restarting the app
     container mid-job, and verifying crash-resume with zero duplicate evaluations
  7. Findings, job status, ExportBundle validation, and SSE Last-Event-ID replay
  8. Container process RSS measurement against the 1.4 GB watchdog

Usage:
    python tests/e2e/run_docker_e2e.py
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from contracts.schemas import (  # noqa: E402
    DEFAULT_REASONING_EFFORT,
    LIVE_ENGINE_VERSION,
    MAX_OUTPUT_TOKENS,
    ExportBundle,
    RunStepEvent,
)
from flipcheck_api.presets import get_preset_document  # noqa: E402

NETWORK_NAME = "e2e-net"
PG_CONTAINER = "e2e-pg"
APP_CONTAINER = "e2e-app"
APP_IMAGE = "e2e-app:latest"
RSS_WATCHDOG_BYTES = 1_400_000_000

R12_CLAUSES = [
    {
        "id": "C1",
        "type": "condition",
        "quote": (
            "unless the child is a member of a household that falls within one of "
            "the priority populations as described in Chapter 3"
        ),
        "fields": ["ms_ccpp_countable_income"],
    },
    {
        "id": "C2",
        "type": "threshold",
        "quote": (
            "2. Reside with a family whose income does not exceed 85% of the State "
            "Median Income (SMI) for a family of the same size"
        ),
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C3",
        "type": "threshold",
        "quote": "$52,034.45",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C4",
        "type": "threshold",
        "quote": "$64,277.85",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C5",
        "type": "threshold",
        "quote": "$76,521.25",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C6",
        "type": "threshold",
        "quote": "$88,764.65",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C7",
        "type": "threshold",
        "quote": "$101,008.05",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C8",
        "type": "threshold",
        "quote": "$103,303.69",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C9",
        "type": "threshold",
        "quote": "$105,599.33",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C10",
        "type": "threshold",
        "quote": "$107,894.96",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
    {
        "id": "C11",
        "type": "threshold",
        "quote": "$110,190.60",
        "fields": ["ms_ccpp_countable_income", "spm_unit_size"],
    },
]


def build_r12_rule(*, false_branch: Any = None, size2_annual: float = 52034.45) -> list[Any]:
    return [
        "if",
        [
            "le",
            ["var", "ms_ccpp_countable_income"],
            [
                "div",
                [
                    "coalesce",
                    ["if", ["eq", ["var", "spm_unit_size"], 2], size2_annual, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 3], 64277.85, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 4], 76521.25, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 5], 88764.65, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 6], 101008.05, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 7], 103303.69, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 8], 105599.33, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 9], 107894.96, None],
                    ["if", ["eq", ["var", "spm_unit_size"], 10], 110190.60, None],
                ],
                12,
            ],
        ],
        True,
        false_branch,
    ]


R12_QUESTION = {
    "id": "Q1",
    "prompt": (
        "Rule 5.1 excepts Chapter 3 priority populations, which are not in the input fields. "
        "Assume non-priority household above 85% SMI returns false?"
    ),
    "default_assumption": "false",
    "resolved_value": None,
    "affected_clause_ids": ["C1"],
}


class FakeModelServer:
    """In-process fake Anthropic Messages API server recording all requests."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server = self._create_server()
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _create_server(self) -> ThreadingHTTPServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw)
                with parent._lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                        }
                    )

                if self.path != "/v1/messages":
                    self.send_response(404)
                    self.end_headers()
                    return

                payload = {
                    "abstain": False,
                    "abstain_reason": "",
                    "clauses": R12_CLAUSES,
                    "rule": json.dumps(build_r12_rule(false_branch=None)),
                    "unmapped_sentences": [],
                    "open_questions": [R12_QUESTION],
                    "notes": "Compiled from Mississippi CCPP Rule 5.1(2) and FFY 2027 copayment chart.",
                }
                resp = {
                    "id": f"msg_fake_{uuid.uuid4().hex[:8]}",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model", "claude-sonnet-5-6"),
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "usage": {"input_tokens": 1200, "output_tokens": 350},
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return ThreadingHTTPServer(("0.0.0.0", 0), Handler)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run(cmd: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=capture,
        check=check,
    )


def _git_sha() -> str:
    res = _run(["git", "rev-parse", "--short", "HEAD"], check=False)
    return res.stdout.strip() or "dev"


def _wait_pg_ready(timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = _run(["docker", "exec", PG_CONTAINER, "pg_isready", "-U", "postgres"], check=False)
        if res.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("Postgres container failed to become ready in time")


def _wait_app_health(client: httpx.Client, timeout_s: float = 60.0) -> httpx.Response:
    deadline = time.monotonic() + timeout_s
    last_err: str | None = None
    while time.monotonic() < deadline:
        try:
            r = client.get("/health", timeout=5.0)
            if r.status_code == 200:
                return r
            last_err = f"status={r.status_code} body={r.text[:200]}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.5)
    logs = _run(["docker", "logs", APP_CONTAINER, "--tail", "80"], check=False)
    raise RuntimeError(f"App container failed healthcheck ({last_err}). Logs:\n{logs.stdout}\n{logs.stderr}")


def _parse_sse(text: str) -> list[tuple[int, RunStepEvent]]:
    events: list[tuple[int, RunStepEvent]] = []
    cur_id: int | None = None
    cur_data: list[str] = []
    for line in text.splitlines():
        if line == "":
            if cur_id is not None and cur_data:
                events.append((cur_id, RunStepEvent.model_validate_json("\n".join(cur_data))))
            cur_id = None
            cur_data = []
        elif line.startswith("id: "):
            cur_id = int(line[4:].strip())
        elif line.startswith("data: "):
            cur_data.append(line[6:])
    if cur_id is not None and cur_data:
        events.append((cur_id, RunStepEvent.model_validate_json("\n".join(cur_data))))
    return events


def _measure_container_rss() -> dict[str, Any]:
    proc_res = _run(
        [
            "docker",
            "exec",
            APP_CONTAINER,
            "python",
            "-c",
            (
                "import json, os; "
                "pages = int(open('/proc/1/statm').read().split()[1]); "
                "rss = pages * os.sysconf('SC_PAGE_SIZE'); "
                "status = {k.strip(): v.strip() for line in open('/proc/1/status') if ':' in line for k, v in [line.split(':', 1)]}; "
                "print(json.dumps({'proc_rss_bytes': rss, 'proc_rss_mb': round(rss / 1_000_000, 2), "
                "'proc_rss_mib': round(rss / (1024 * 1024), 2), 'VmRSS': status.get('VmRSS'), 'VmHWM': status.get('VmHWM')}))"
            ),
        ]
    )
    proc_info = json.loads(proc_res.stdout.strip())
    stats_res = _run(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}\t{{.MemPerc}}\t{{.CPUPerc}}",
            APP_CONTAINER,
        ]
    )
    mem_usage, mem_perc, cpu_perc = stats_res.stdout.strip().split("\t")
    proc_info["docker_mem_usage"] = mem_usage
    proc_info["docker_mem_perc"] = mem_perc
    proc_info["docker_cpu_perc"] = cpu_perc
    return proc_info


def _cleanup(*, remove_image: bool = True) -> None:
    for name in (APP_CONTAINER, PG_CONTAINER):
        _run(["docker", "rm", "-f", "-v", name], check=False)
    _run(["docker", "network", "rm", NETWORK_NAME], check=False)
    if remove_image:
        _run(["docker", "rmi", "-f", APP_IMAGE], check=False)


def run_e2e(*, keep_image: bool = False) -> dict[str, Any]:
    _cleanup(remove_image=False)

    git_sha = _git_sha()
    host_port = _free_port()
    fake_llm = FakeModelServer()
    fake_llm.start()
    measurements: dict[str, Any] = {"git_sha": git_sha}

    try:
        print(f"[1/10] Building {APP_IMAGE} (GIT_SHA={git_sha})...")
        t_build = time.monotonic()
        _run(["docker", "build", "--build-arg", f"GIT_SHA={git_sha}", "-t", APP_IMAGE, "."], capture=False)
        measurements["build_seconds"] = round(time.monotonic() - t_build, 2)

        print(f"[2/10] Starting {NETWORK_NAME}, {PG_CONTAINER}, and {APP_CONTAINER} (2 GB / 2 CPU limit)...")
        _run(["docker", "network", "create", NETWORK_NAME])
        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                PG_CONTAINER,
                "--network",
                NETWORK_NAME,
                "-e",
                "POSTGRES_USER=postgres",
                "-e",
                "POSTGRES_PASSWORD=postgres",
                "-e",
                "POSTGRES_DB=flipcheck",
                "postgres:17-alpine",
            ]
        )
        _wait_pg_ready()

        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                APP_CONTAINER,
                "--network",
                NETWORK_NAME,
                "--memory=2g",
                "--cpus=2",
                "--add-host=host.docker.internal:host-gateway",
                "-p",
                f"127.0.0.1:{host_port}:8000",
                "-e",
                "PORT=8000",
                "-e",
                "FLIPCHECK_ENV=production",
                "-e",
                "DATABASE_URL=postgresql://postgres:postgres@e2e-pg:5432/flipcheck",
                "-e",
                "RUN_MIGRATIONS=1",
                "-e",
                "LLM_PRIMARY_PROVIDER=anthropic",
                "-e",
                "LLM_PRIMARY_MODEL=claude-sonnet-5-6",
                "-e",
                "LLM_FALLBACK_PROVIDER=anthropic",
                "-e",
                "LLM_FALLBACK_MODEL=claude-haiku-5-5",
                "-e",
                "ANTHROPIC_API_KEY=fake-local-test-key",
                "-e",
                f"ANTHROPIC_API_BASE=http://host.docker.internal:{fake_llm.port}",
                "-e",
                f"GIT_SHA={git_sha}",
                "-e",
                f"FLIPCHECK_MAX_RSS_BYTES={RSS_WATCHDOG_BYTES}",
                "-e",
                "FLIPCHECK_EXIT_ON_RSS=1",
                "-e",
                "FLIPCHECK_EXIT_ON_TIMEOUT=1",
                "-e",
                "FLIPCHECK_CLIENT_IP_SOURCE=direct",
                "-e",
                "SEED_HISTORICAL_CACHE=1",
                APP_IMAGE,
            ]
        )

        with httpx.Client(base_url=f"http://127.0.0.1:{host_port}", timeout=90.0) as client:
            print("[3/10] Checking /health, /api/source, and /engine/variables...")
            r_health = _wait_app_health(client)
            assert r_health.json() == {"status": "ok"}
            assert r_health.headers.get("x-agpl-source") == "/api/source"

            r_source = client.get("/api/source")
            assert r_source.status_code == 200
            source_json = r_source.json()
            assert source_json["license"] == "AGPL-3.0-only"
            assert source_json["git_sha"] == git_sha
            assert any(
                p["name"] == "policyengine-us" and p["version"] == LIVE_ENGINE_VERSION
                for p in source_json["upstream_packages"]
            )

            t_vars = time.monotonic()
            vars_deadline = t_vars + 120.0
            while True:
                r_vars = client.get("/engine/variables", timeout=10.0)
                if r_vars.status_code == 200:
                    break
                assert r_vars.status_code == 503, r_vars.text
                assert r_vars.json()["code"] == "ENGINE_UNAVAILABLE", r_vars.text
                if time.monotonic() >= vars_deadline:
                    raise RuntimeError(f"engine variables did not become available: {r_vars.text[:300]}")
                time.sleep(0.5)
            measurements["engine_variables_seconds"] = round(time.monotonic() - t_vars, 2)
            vars_json = r_vars.json()
            assert vars_json["engine_version"] == LIVE_ENGINE_VERSION
            assert len(vars_json["output_variables"]) > 1000
            assert len(vars_json["input_fields"]) > 1000
            out_names = {v["name"] for v in vars_json["output_variables"]}
            in_by_name = {f["name"]: f for f in vars_json["input_fields"]}
            assert "ms_ccpp_income_eligible" in out_names
            assert in_by_name["ms_ccpp_countable_income"]["unit"] == "USD/month"
            assert in_by_name["spm_unit_size"]["unit"] == "count"
            assert in_by_name["state_code"]["unit"] == "none"
            measurements["output_variables_count"] = len(vars_json["output_variables"])
            measurements["input_fields_count"] = len(vars_json["input_fields"])

            print("[4/10] Verifying custom-run field validation rejects unsupported fields...")
            r12_document = get_preset_document("R12")
            assert r12_document is not None
            custom_payload = r12_document.request.model_dump(mode="json")
            custom_payload["use_cached_preset"] = False
            bad_payload = {
                **custom_payload,
                "input_fields": [
                    {**custom_payload["input_fields"][0], "name": "nonexistent_var_xyz"},
                    *custom_payload["input_fields"][1:],
                ],
            }
            r_bad = client.post("/runs", json=bad_payload, headers={"Idempotency-Key": "e2e-bad-field"})
            assert r_bad.status_code == 422, r_bad.text
            assert r_bad.json()["code"] == "VALIDATION_ERROR"

            print("[5/10] Creating R12 custom run via real flipcheck_core prompts/checker & fake model server...")
            r_create = client.post("/runs", json=custom_payload, headers={"Idempotency-Key": f"e2e-r12-{uuid.uuid4().hex[:8]}"})
            assert r_create.status_code == 201, r_create.text
            run_json = r_create.json()
            run_id = run_json["id"]
            comp1_id = run_json["active_compilation_id"]
            assert run_json["status"] == "AWAITING_APPROVAL"
            assert run_json["data_origin"] == "LIVE_ENGINE"
            assert comp1_id is not None

            assert len(fake_llm.requests) == 1
            llm_req = fake_llm.requests[0]
            assert llm_req["headers"]["x-api-key"] == "fake-local-test-key"
            assert llm_req["body"]["max_tokens"] == MAX_OUTPUT_TOKENS
            assert llm_req["body"]["output_config"]["effort"] == DEFAULT_REASONING_EFFORT
            sys_prompt = llm_req["body"]["system"]
            usr_prompt = llm_req["body"]["messages"][0]["content"]
            nonce_match = re.search(r"<<<SOURCE_([0-9a-f]+)>>>", sys_prompt)
            assert nonce_match is not None
            nonce = nonce_match.group(1)
            assert f"<<<SOURCE_{nonce}>>>" in usr_prompt
            assert f"<<<END_SOURCE_{nonce}>>>" in usr_prompt
            assert "SENTENCE INDEX" in usr_prompt
            assert "$52,034.45" in usr_prompt

            r_comp1 = client.get(f"/runs/{run_id}/compilations/{comp1_id}")
            assert r_comp1.status_code == 200
            comp1 = r_comp1.json()
            assert comp1["checker_valid"] is True
            assert len(comp1["open_questions"]) == 1

            print("[6/10] Resolving open question, approval-preview, approve, and stale-edit rejection...")
            rev_resolve = client.post(
                f"/runs/{run_id}/revisions",
                json={
                    "base_compilation_id": comp1_id,
                    "clauses": R12_CLAUSES,
                    "rule": build_r12_rule(false_branch=False),
                    "open_questions": [{**R12_QUESTION, "resolved_value": False}],
                },
            )
            assert rev_resolve.status_code == 201, rev_resolve.text
            comp2_id = rev_resolve.json()["id"]

            r_prev = client.post(
                f"/runs/{run_id}/approval-preview",
                json={"compilation_id": comp2_id, "context_defaults": {"state_code": "MS"}},
            )
            assert r_prev.status_code == 200, r_prev.text
            hash_approved = r_prev.json()["approval_hash"]

            r_app = client.post(
                f"/runs/{run_id}/approve",
                json={
                    "compilation_id": comp2_id,
                    "approval_hash": hash_approved,
                    "context_defaults": {"state_code": "MS"},
                },
            )
            assert r_app.status_code == 200, r_app.text
            assert r_app.json()["approved_hash"] == hash_approved

            # Stale edit after approval must clear approved_hash and reject old approval/execute
            rev_stale = client.post(
                f"/runs/{run_id}/revisions",
                json={
                    "base_compilation_id": comp2_id,
                    "clauses": R12_CLAUSES,
                    "rule": build_r12_rule(false_branch=False, size2_annual=52035.45),
                    "open_questions": [{**R12_QUESTION, "resolved_value": False}],
                },
            )
            assert rev_stale.status_code == 201
            comp3_id = rev_stale.json()["id"]
            assert client.get(f"/runs/{run_id}").json()["approved_hash"] is None

            r_stale_exec = client.post(f"/runs/{run_id}/execute", json={"approval_hash": hash_approved})
            assert r_stale_exec.status_code == 409
            assert r_stale_exec.json()["code"] == "STALE_APPROVAL_HASH"

            r_stale_app = client.post(
                f"/runs/{run_id}/approve",
                json={
                    "compilation_id": comp2_id,
                    "approval_hash": hash_approved,
                    "context_defaults": {"state_code": "MS"},
                },
            )
            assert r_stale_app.status_code == 409
            assert r_stale_app.json()["code"] == "STALE_APPROVAL_HASH"

            # Revert to exact R12 rule and re-approve
            rev_revert = client.post(
                f"/runs/{run_id}/revisions",
                json={
                    "base_compilation_id": comp3_id,
                    "clauses": R12_CLAUSES,
                    "rule": build_r12_rule(false_branch=False, size2_annual=52034.45),
                    "open_questions": [{**R12_QUESTION, "resolved_value": False}],
                },
            )
            assert rev_revert.status_code == 201
            comp4_id = rev_revert.json()["id"]
            hash_final = client.post(
                f"/runs/{run_id}/approval-preview",
                json={"compilation_id": comp4_id, "context_defaults": {"state_code": "MS"}},
            ).json()["approval_hash"]
            assert hash_final != hash_approved  # new revision compilation_id yields a distinct approval_hash
            assert (
                client.post(
                    f"/runs/{run_id}/approve",
                    json={
                        "compilation_id": comp4_id,
                        "approval_hash": hash_final,
                        "context_defaults": {"state_code": "MS"},
                    },
                ).status_code
                == 200
            )

            print("[7/10] Executing on real policyengine-us==2.239.23 and killing app container mid-job...")
            r_exec = client.post(
                f"/runs/{run_id}/execute",
                json={"approval_hash": hash_final, "include_seeded_historical": True},
            )
            assert r_exec.status_code == 202, r_exec.text
            job_initial = r_exec.json()
            assert job_initial["status"] in {"QUEUED", "LEASED"}

            # Wait until first chunk commits (progress_done > 0 and < progress_total) then kill container
            killed_mid_job = False
            before_crash_done = 0
            deadline = time.monotonic() + 120.0
            while time.monotonic() < deadline:
                j = client.get(f"/runs/{run_id}/job").json()
                if j["progress_total"] > 0 and 0 < j["progress_done"] < j["progress_total"]:
                    before_crash_done = j["progress_done"]
                    _run(["docker", "kill", APP_CONTAINER])
                    killed_mid_job = True
                    break
                if j["status"] in {"COMPLETE", "FAILED"}:
                    raise RuntimeError(f"Job finished ({j['status']}) before mid-job kill could run: {j}")
                time.sleep(0.05)

            assert killed_mid_job, "Timed out waiting for first chunk checkpoint before kill"
            measurements["before_crash_progress_done"] = before_crash_done
            print(f"       Killed {APP_CONTAINER} mid-job at progress_done={before_crash_done}; restarting...")

            t_restart = time.monotonic()
            _run(["docker", "start", APP_CONTAINER])
            _wait_app_health(client, timeout_s=60.0)
            measurements["restart_health_seconds"] = round(time.monotonic() - t_restart, 2)

            print("[8/10] Waiting for crash-recovered job completion...")
            job_final: dict[str, Any] = {}
            deadline = time.monotonic() + 180.0
            while time.monotonic() < deadline:
                job_final = client.get(f"/runs/{run_id}/job").json()
                if job_final["status"] == "COMPLETE":
                    break
                if job_final["status"] == "FAILED":
                    raise RuntimeError(f"Job failed after restart: {job_final}")
                time.sleep(0.25)
            assert job_final.get("status") == "COMPLETE", f"Job did not complete: {job_final}"
            assert job_final["progress_done"] == job_final["progress_total"] > before_crash_done
            assert job_final["attempt"] >= 2
            measurements["job_total_households"] = job_final["progress_total"]
            measurements["job_attempt_after_resume"] = job_final["attempt"]

            print("[9/10] Verifying findings, export bundle, zero duplicate evaluations, and SSE Last-Event-ID...")
            r_findings = client.get(f"/runs/{run_id}/findings")
            assert r_findings.status_code == 200
            findings = r_findings.json()
            assert len(findings) >= 1
            assert all(LIVE_ENGINE_VERSION in f["engine_outputs"] for f in findings)
            assert any(
                f["changed_field"] == "ms_ccpp_countable_income"
                and f["left_inputs"].get("spm_unit_size") == 2
                and f["review_label"] in {"MATCH", "KNOWN_HISTORICAL_FIX"}
                for f in findings
            )
            assert any(f["review_label"] == "KNOWN_HISTORICAL_FIX" and f["preset_disclosure"] for f in findings)
            measurements["findings_count"] = len(findings)
            measurements["known_historical_fix_count"] = sum(
                1 for f in findings if f["review_label"] == "KNOWN_HISTORICAL_FIX"
            )

            r_export = client.get(f"/runs/{run_id}/export")
            assert r_export.status_code == 200
            bundle = ExportBundle.model_validate(r_export.json())
            assert bundle.approval_hash == hash_final

            r_extras = client.get("/presets/R12/extras")
            assert r_extras.status_code == 200, r_extras.text
            extras = r_extras.json()
            assert extras["has_saved_older_results"] is True
            assert extras["older_engine_version"] == "2.239.12"
            assert extras["suggested_revision"] is not None

            r_summary = client.get(f"/runs/{run_id}/household-summary")
            assert r_summary.status_code == 200, r_summary.text
            household_summary = r_summary.json()
            assert household_summary["households_tested"] == 252
            summary_by_role = {row["role"]: row for row in household_summary["versions"]}
            assert summary_by_role["current"]["households_compared"] == 252
            assert summary_by_role["current"]["households_differing"] == 0
            assert summary_by_role["saved_older"]["households_compared"] == 252
            assert summary_by_role["saved_older"]["households_differing"] == 39
            measurements["household_summary"] = household_summary

            r_zip = client.get(f"/runs/{run_id}/export.zip")
            assert r_zip.status_code == 200, r_zip.text
            assert r_zip.headers["content-type"].startswith("application/zip")
            assert "attachment" in r_zip.headers["content-disposition"]
            with zipfile.ZipFile(io.BytesIO(r_zip.content)) as archive:
                assert sorted(archive.namelist()) == [
                    "README.txt",
                    "bundle.json",
                    "households.json",
                    "test_flipcheck_bundle.py",
                ]
                households_payload = json.loads(archive.read("households.json").decode("utf-8"))
            assert households_payload["households_tested"] == 252
            zip_older = next(row for row in households_payload["versions"] if row["role"] == "saved_older")
            assert zip_older["households_compared"] == 252
            assert zip_older["households_differing"] == 39

            extract_dir = REPO_ROOT / ".tmp" / f"e2e-export-{uuid.uuid4().hex[:8]}"
            extract_dir.mkdir(parents=True, exist_ok=False)
            try:
                with zipfile.ZipFile(io.BytesIO(r_zip.content)) as archive:
                    archive.extractall(extract_dir)
                offline = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", str(extract_dir / "test_flipcheck_bundle.py")],
                    cwd=extract_dir,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert offline.returncode == 0, offline.stdout + offline.stderr
                assert "7 passed" in offline.stdout
            finally:
                shutil.rmtree(extract_dir, ignore_errors=True)
            measurements["export_zip_offline_test"] = "7 passed"

            # SSE full stream & Last-Event-ID replay
            r_sse_all = client.get(f"/runs/{run_id}/events")
            assert r_sse_all.status_code == 200
            all_events = _parse_sse(r_sse_all.text)
            all_ids = [ev_id for ev_id, _ev in all_events]
            assert all_ids == list(range(len(all_ids)))

            resume_from = 2
            r_sse_resume = client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": str(resume_from)})
            assert r_sse_resume.status_code == 200
            resumed_events = _parse_sse(r_sse_resume.text)
            resumed_ids = [ev_id for ev_id, _ev in resumed_events]
            assert resumed_ids == [i for i in all_ids if i > resume_from]

            # Verify zero duplicate evaluations across crash & resume
            execute_gate_steps = [
                ev
                for _id, ev in all_events
                if ev.step_type.value == "APPROVAL_GATE" and ev.payload.get("action") == "execute_queued"
            ]
            assert execute_gate_steps
            assert all(ev.status.value == "COMPLETE" for ev in execute_gate_steps)
            gen_steps = [ev for _id, ev in all_events if ev.step_type.value == "GENERATE_BOUNDARIES"]
            chunk_steps = [ev for _id, ev in all_events if ev.step_type.value == "ENGINE_CHUNK"]
            assert len(gen_steps) == 2
            assert gen_steps[0].payload["cached_hits"] == 0
            cached_on_resume = int(gen_steps[1].payload["cached_hits"])
            assert before_crash_done <= cached_on_resume < job_final["progress_total"], (
                before_crash_done,
                cached_on_resume,
                job_final["progress_total"],
            )
            total_evaluated = sum(int(ev.payload["evaluated"]) for ev in chunk_steps)
            assert total_evaluated == job_final["progress_total"], (
                total_evaluated,
                job_final["progress_total"],
                [ev.payload for ev in chunk_steps],
            )
            measurements["cached_hits_on_resume"] = cached_on_resume
            measurements["chunk_steps"] = [ev.payload for ev in chunk_steps]

            pg_count_res = _run(
                [
                    "docker",
                    "exec",
                    PG_CONTAINER,
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    "flipcheck",
                    "-tAc",
                    "SELECT COUNT(*) FROM engine_results WHERE engine_version = '2.239.23'",
                ]
            )
            pg_results_count = int(pg_count_res.stdout.strip())
            assert pg_results_count == job_final["progress_total"]
            pg_seed_count_res = _run(
                [
                    "docker",
                    "exec",
                    PG_CONTAINER,
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    "flipcheck",
                    "-tAc",
                    "SELECT COUNT(*) FROM engine_results WHERE engine_version = '2.239.12'",
                ]
            )
            assert int(pg_seed_count_res.stdout.strip()) == 272
            manual_seed = _run(["docker", "exec", APP_CONTAINER, "python", "/app/scripts/seed_cache.py"])
            manual_seed_summary = json.loads(manual_seed.stdout)
            assert manual_seed_summary["rows_seen"] == 272
            assert manual_seed_summary["engine_results_inserted"] == 0
            measurements["seeded_historical_results_count"] = 272
            measurements["manual_seed_command"] = "idempotent re-run inserted 0 rows"
            measurements["total_evaluated_across_crash"] = total_evaluated
            measurements["pg_engine_results_count"] = pg_results_count
            measurements["sse_event_count"] = len(all_events)

            print("[10/10] Measuring process RSS under 2 GB / 2 CPU limit...")
            app_logs = _run(["docker", "logs", APP_CONTAINER], check=False)
            combined_logs = app_logs.stdout + app_logs.stderr
            assert "client_ip_resolved source=direct" in combined_logs
            rss_info = _measure_container_rss()
            assert rss_info["proc_rss_bytes"] < RSS_WATCHDOG_BYTES
            measurements["rss"] = rss_info
            measurements["status"] = "PASS"
            return measurements
    finally:
        fake_llm.stop()
        _cleanup(remove_image=not keep_image)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Flipcheck Wave 1 Docker E2E suite.")
    parser.add_argument("--keep-image", action="store_true", help="Keep e2e-app image after completion")
    args = parser.parse_args()
    result = run_e2e(keep_image=args.keep_image)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
