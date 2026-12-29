"""Shared local Docker stack helper for WP21 E2E verification.

All Docker resources use the ``zyx-wp21-`` prefix so they never collide with
other sessions' containers, networks, or images. Cleanup removes only resources
created with that prefix.
"""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
PREFIX = "zyx-wp21-"
NETWORK_NAME = f"{PREFIX}net"
PG_CONTAINER = f"{PREFIX}pg"
APP_IMAGE = f"{PREFIX}app:local"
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
    {"id": "C3", "type": "threshold", "quote": "$52,034.45", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C4", "type": "threshold", "quote": "$64,277.85", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C5", "type": "threshold", "quote": "$76,521.25", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C6", "type": "threshold", "quote": "$88,764.65", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C7", "type": "threshold", "quote": "$101,008.05", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C8", "type": "threshold", "quote": "$103,303.69", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C9", "type": "threshold", "quote": "$105,599.33", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C10", "type": "threshold", "quote": "$107,894.96", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
    {"id": "C11", "type": "threshold", "quote": "$110,190.60", "fields": ["ms_ccpp_countable_income", "spm_unit_size"]},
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


def build_r12_rule(*, false_branch: Any = False, size2_annual: float = 52034.45) -> list[Any]:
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


def default_r12_payload() -> dict[str, Any]:
    return {
        "abstain": False,
        "abstain_reason": "",
        "clauses": R12_CLAUSES,
        "rule": json.dumps(build_r12_rule(false_branch=None)),
        "unmapped_sentences": [],
        "open_questions": [R12_QUESTION],
        "notes": "Compiled from Mississippi CCPP Rule 5.1(2) and FFY 2027 copayment chart.",
    }


def run_cmd(cmd: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(REPO_ROOT), text=True, capture_output=capture, check=check)


def git_sha_short() -> str:
    return run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False).stdout.strip() or "dev"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def psql(sql: str, *, db_name: str = "flipcheck", pg_container: str = PG_CONTAINER) -> str:
    res = run_cmd(
        ["docker", "exec", pg_container, "psql", "-U", "postgres", "-d", db_name, "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    )
    return res.stdout.strip()


def wait_pg_ready(pg_container: str = PG_CONTAINER, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = run_cmd(["docker", "exec", pg_container, "pg_isready", "-U", "postgres"], check=False)
        if res.returncode == 0:
            return
        time.sleep(0.3)
    raise RuntimeError(f"Postgres container {pg_container} failed to become ready in time")


def wait_app_health(client: httpx.Client, app_container: str, timeout_s: float = 60.0) -> float:
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    last_err: str | None = None
    while time.monotonic() < deadline:
        try:
            r = client.get("/health", timeout=5.0)
            if r.status_code == 200:
                return time.monotonic() - t0
            last_err = f"status={r.status_code} body={r.text[:200]}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.25)
    logs = run_cmd(["docker", "logs", app_container, "--tail", "80"], check=False)
    raise RuntimeError(f"App {app_container} failed healthcheck ({last_err}).\n{logs.stdout}\n{logs.stderr}")


def wait_engine_warm(client: httpx.Client, timeout_s: float = 120.0) -> float:
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    while time.monotonic() < deadline:
        try:
            r = client.get("/engine/variables", timeout=10.0)
            if r.status_code == 200:
                return time.monotonic() - t0
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("Engine variables did not warm in time")


_IMAGE_BUILD_LOCK = threading.Lock()
_IMAGE_BUILT_IN_PROCESS = False


def ensure_image_built(image_tag: str = APP_IMAGE) -> str:
    """Build the image once per pytest process so a stale tagged image cannot be reused."""

    global _IMAGE_BUILT_IN_PROCESS
    sha = git_sha_short()
    with _IMAGE_BUILD_LOCK:
        if not _IMAGE_BUILT_IN_PROCESS:
            run_cmd(["docker", "build", "--build-arg", f"GIT_SHA={sha}", "-t", image_tag, "."], capture=False)
            _IMAGE_BUILT_IN_PROCESS = True
    return sha


def remove_wp21_containers() -> None:
    res = run_cmd(["docker", "ps", "-aq", "--filter", f"name={PREFIX}"], check=False)
    for container_id in [line.strip() for line in res.stdout.splitlines() if line.strip()]:
        run_cmd(["docker", "rm", "-f", "-v", container_id], check=False)


def cleanup_wp21_resources(*, include_image: bool = False) -> None:
    """Remove only resources carrying this work package's required prefix."""

    remove_wp21_containers()
    remove_wp21_network(NETWORK_NAME)
    if include_image:
        remove_wp21_image(APP_IMAGE)


def remove_wp21_container(name: str) -> None:
    if not name.startswith(PREFIX):
        raise ValueError(f"Refusing to remove non-wp21 container: {name}")
    run_cmd(["docker", "rm", "-f", "-v", name], check=False)


def remove_wp21_network(name: str = NETWORK_NAME) -> None:
    if not name.startswith(PREFIX):
        raise ValueError(f"Refusing to remove non-wp21 network: {name}")
    run_cmd(["docker", "network", "rm", name], check=False)


def remove_wp21_image(tag: str = APP_IMAGE) -> None:
    if not tag.startswith(PREFIX):
        raise ValueError(f"Refusing to remove non-wp21 image: {tag}")
    run_cmd(["docker", "rmi", "-f", tag], check=False)


@dataclass
class StubResponse:
    status_code: int = 200
    payload: dict[str, Any] = field(default_factory=default_r12_payload)
    usage: dict[str, int] = field(default_factory=lambda: {"input_tokens": 1200, "output_tokens": 350})
    delay_s: float = 0.0
    drop_connection: bool = False
    raw_text: str | None = None


class FakeAnthropicStub:
    """Thread-safe local Anthropic Messages API stub (zero external calls, zero spend)."""

    def __init__(self, handler: Callable[[dict[str, Any], dict[str, str], int], StubResponse] | None = None) -> None:
        self.handler = handler
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server = self._build_server()
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def reset(self) -> None:
        with self._lock:
            self.requests.clear()

    def _build_server(self) -> ThreadingHTTPServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw)
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with parent._lock:
                    idx = len(parent.requests)
                    parent.requests.append({"path": self.path, "headers": hdrs, "body": body})

                if self.path != "/v1/messages":
                    self.send_response(404)
                    self.end_headers()
                    return

                spec = parent.handler(body, hdrs, idx) if parent.handler else StubResponse()
                if spec.delay_s > 0:
                    time.sleep(spec.delay_s)
                if spec.drop_connection:
                    self.connection.close()
                    return

                if spec.status_code != 200:
                    encoded = json.dumps({"error": {"type": "stub_error", "message": f"HTTP {spec.status_code}"}}).encode(
                        "utf-8"
                    )
                    self.send_response(spec.status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return

                text_body = spec.raw_text if spec.raw_text is not None else json.dumps(spec.payload)
                resp = {
                    "id": f"msg_wp21_{uuid.uuid4().hex[:8]}",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model", "claude-sonnet-5-6"),
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": text_body}],
                    "usage": spec.usage,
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


class DockerStack:
    """Manages zyx-wp21-pg and one or more zyx-wp21-app-* containers."""

    def __init__(self) -> None:
        self.git_sha = ensure_image_built(APP_IMAGE)
        self.stub = FakeAnthropicStub()
        self.pg_port = free_port()
        self.pg_dsn = f"postgresql://postgres:postgres@127.0.0.1:{self.pg_port}/flipcheck"
        self.apps: list[str] = []

    def start_base(self) -> None:
        cleanup_wp21_resources()
        run_cmd(["docker", "network", "create", NETWORK_NAME])
        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                PG_CONTAINER,
                "--network",
                NETWORK_NAME,
                "-p",
                f"127.0.0.1:{self.pg_port}:5432",
                "-e",
                "POSTGRES_USER=postgres",
                "-e",
                "POSTGRES_PASSWORD=postgres",
                "-e",
                "POSTGRES_DB=flipcheck",
                "postgres:17-alpine",
            ]
        )
        wait_pg_ready(PG_CONTAINER)
        self.stub.start()

    def start_app(
        self,
        suffix: str,
        *,
        flipcheck_env: str = "production",
        seed_historical_cache: bool = False,
        extra_env: dict[str, str] | None = None,
        fallback_model: str = "claude-haiku-5-5",
    ) -> tuple[str, str]:
        name = f"{PREFIX}app-{suffix}"
        remove_wp21_container(name)
        port = free_port()
        env = {
            "PORT": "8000",
            "FLIPCHECK_ENV": flipcheck_env,
            "DATABASE_URL": f"postgresql://postgres:postgres@{PG_CONTAINER}:5432/flipcheck",
            "RUN_MIGRATIONS": "1",
            "LLM_PRIMARY_PROVIDER": "anthropic",
            "LLM_PRIMARY_MODEL": "claude-sonnet-5-6",
            "LLM_FALLBACK_PROVIDER": "anthropic",
            "LLM_FALLBACK_MODEL": fallback_model,
            "ANTHROPIC_API_KEY": "fake-local-wp21-key",
            "ANTHROPIC_API_BASE": f"http://host.docker.internal:{self.stub.port}",
            "GIT_SHA": self.git_sha,
            "FLIPCHECK_MAX_RSS_BYTES": str(RSS_WATCHDOG_BYTES),
            "FLIPCHECK_EXIT_ON_RSS": "1",
            "FLIPCHECK_EXIT_ON_TIMEOUT": "1",
            "FLIPCHECK_CLIENT_IP_SOURCE": "direct",
            "SEED_HISTORICAL_CACHE": "1" if seed_historical_cache else "0",
        }
        if extra_env:
            env.update(extra_env)
        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--network",
            NETWORK_NAME,
            "--memory=2g",
            "--cpus=2",
            "--add-host=host.docker.internal:host-gateway",
            "-p",
            f"127.0.0.1:{port}:8000",
        ]
        for k, v in env.items():
            cmd.extend(["-e", f"{k}={v}"])
        cmd.append(APP_IMAGE)
        run_cmd(cmd)
        self.apps.append(name)
        base_url = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            wait_app_health(client, name, timeout_s=60.0)
        return name, base_url

    def stop_all(self) -> None:
        try:
            self.stub.stop()
        finally:
            cleanup_wp21_resources()
            self.apps.clear()


def parse_sse_events(text: str) -> list[tuple[int, dict[str, Any]]]:
    events: list[tuple[int, dict[str, Any]]] = []
    cur_id: int | None = None
    cur_data: list[str] = []
    for line in text.splitlines():
        if line == "":
            if cur_id is not None and cur_data:
                events.append((cur_id, json.loads("\n".join(cur_data))))
            cur_id = None
            cur_data = []
        elif line.startswith("id: "):
            cur_id = int(line[4:].strip())
        elif line.startswith("data: "):
            cur_data.append(line[6:])
    if cur_id is not None and cur_data:
        events.append((cur_id, json.loads("\n".join(cur_data))))
    return events
