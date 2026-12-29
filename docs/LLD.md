# Flipcheck Low-Level Design (`docs/LLD.md`)

This document describes the **implemented** system as verified against the source code through commit `e56e1bf` plus the `system.py` upstream-version fix (`contracts/schemas.py` schema version `2026-12-22.v3`, `contracts/api.py`, `db/migrations/001_init.sql`, `src/flipcheck_api/`, `src/flipcheck_core/`, `src/flipcheck_engine/`). Where behavior differs from earlier design notes (earlier design notes excluded from this snapshot), the code governs.

> **Status on 2026-12-29:** The public deployment on Railway (PostgreSQL 18) passed its smoke checks on all three saved examples. On 2026-12-29 the deployed app made its first successful live model draft (Claude Sonnet 5.6, 29 seconds, $0.053). An earlier attempt was cut off by a 2,500-token output limit, which was then raised to 8,000. The Anthropic adapter has run live; the OpenAI and Google adapters and the fallback path have been verified with tests and fakes only. Recorded costs have not been reconciled with a provider invoice.

---

## 1. Data Model (`db/migrations/001_init.sql`)

Target engine: PostgreSQL 15+ (local QA uses `postgres:17-alpine`; production uses Railway PostgreSQL 18).

| Table | Primary Key & Notable Uniqueness | Immutability / Integrity Guards |
| --- | --- | --- |
| `runs` | `id UUID PK`, `idempotency_key UNIQUE`, `request_hash CHAR(64)` | Trigger `runs_target_immutable` blocks changing `idempotency_key`, `request_hash`, `case_id`, `data_origin`, `preset_disclosure`, `rule_text`, `sources_json`, `output_var_json`, `input_fields_json`, `jurisdiction`, `period`. Trigger `runs_approved_compilation_immutable` blocks changing `active_compilation_id` while `approved_hash` is set, changing `approved_hash`/`active_compilation_id` in `QUEUED_ENGINE`/`RUNNING_ENGINE`/`COMPLETE`, or leaving `COMPLETE`. `CHECK` requires non-NULL `lease_owner`/`lease_expires_at` when `DRAFTING`, and non-NULL `approved_hash`/`active_compilation_id` when `QUEUED_ENGINE`/`RUNNING_ENGINE`/`COMPLETE`. |
| `run_steps` | `id BIGSERIAL PK`, `UNIQUE(run_id, step_index)` | Append-only via triggers `run_steps_append_only_update` and `run_steps_append_only_delete` (`reject_child_delete` allows cascade delete only when parent `runs` row is gone). |
| `compilations` | `id UUID PK`, `UNIQUE(run_id, revision)`, `UNIQUE(run_id, id)` | Immutable via `compilations_immutable` and `compilations_no_delete`. `source_origin` in `('LLM_DRAFT', 'HUMAN_REVISION')`. |
| `approvals` | `id UUID PK`, `UNIQUE(run_id, approval_hash)` | Immutable via `approvals_immutable` and `approvals_no_delete`. Foreign key `(run_id, compilation_id) -> compilations(run_id, id)`. `CHECK` enforces `context_defaults_json->>'state_code'` matches `^[A-Z]{2}$`. |
| `households` | `fingerprint CHAR(64) PK` | Computed by `contracts.schemas.compute_household_fingerprint` over `{name: [declared_entity, value]}`. |
| `engine_jobs` | `id UUID PK`, `UNIQUE(run_id, approval_hash, engine_version)` | `engine_version` restricted to `('2.239.23')`. `status` in `('QUEUED', 'LEASED', 'COMPLETE', 'FAILED')`. `attempt` `0..3`. `progress_done <= progress_total`. Trigger `engine_jobs_complete_run_immutable` blocks writes when parent run is `COMPLETE`. |
| `engine_results` | `PK (engine_version, period, output_var_name, household_fingerprint)` | `engine_version` in `('2.239.23', '2.239.12')`. `CHECK (output_json <> 'null'::jsonb)` ensures failed/null results are never cached across runs. `CHECK (engine_version = '2.239.23' OR data_origin <> 'LIVE_ENGINE')`. |
| `findings` | `id UUID PK`, `UNIQUE(run_id, approval_hash, pair_id)` | Foreign keys to `households` (`ON DELETE RESTRICT`) and `approvals`. Trigger `findings_complete_run_immutable` blocks writes when parent run is `COMPLETE`. |
| `spend_ledger` | `id BIGSERIAL PK` | Trigger `spend_ledger_guard` forbids deletes, keeps `id`, `run_id`, `provider`, `model_id`, `estimated_usd`, `expires_at`, `created_at` immutable, and allows only `RESERVED -> SETTLED | RELEASED | UNKNOWN_TIMEOUT` and `UNKNOWN_TIMEOUT -> SETTLED`. `runs(id) ON DELETE RESTRICT` prevents erasing spent runs. |

---

## 2. Run States & Transitions (`RunStatus`, `src/flipcheck_api/workflow.py`)

```mermaid
stateDiagram-v2
    [*] --> DRAFTING: POST /runs (with Idempotency-Key)
    DRAFTING --> AWAITING_APPROVAL: Recorded preset OR one drafting stage + checker
    DRAFTING --> FAILED: Lease expired >= MAX_ATTEMPTS (3) or fatal error
    DRAFTING --> HALTED_SPEND_CAP: Spend guard rejected call
    AWAITING_APPROVAL --> AWAITING_APPROVAL: POST /revisions (clears approved_hash)
    AWAITING_APPROVAL --> AWAITING_APPROVAL: POST /approve (locks approved_hash)
    AWAITING_APPROVAL --> QUEUED_ENGINE: POST /execute (valid approval_hash)
    QUEUED_ENGINE --> RUNNING_ENGINE: Worker claims job under ENGINE_LOCK_ID
    RUNNING_ENGINE --> QUEUED_ENGINE: Error / timeout / lease expiry (attempt < 3)
    RUNNING_ENGINE --> FAILED: Error / lease expiry (attempt >= 3)
    RUNNING_ENGINE --> COMPLETE: All households evaluated + findings written
```

- `DRAFTING` runs store `lease_owner` and `lease_expires_at` (`LEASE_TTL_SECONDS = 300`).
- `POST /runs` checks `idempotency_key` before validation: matching key + matching `request_hash` returns the existing run; matching key + different payload returns `409 IDEMPOTENCY_KEY_CONFLICT`.
- `use_cached_preset=true` is honored **only** when the server matches the request's `request_hash` against a server-side preset definition (`self.presets.match_preset`).
- `POST /runs/{run_id}/revisions` inserts a new `compilations` row (`source_origin = 'HUMAN_REVISION'`), updates `runs.active_compilation_id`, clears `runs.approved_hash = NULL`, and sets `status = 'AWAITING_APPROVAL'`.
- `POST /runs/{run_id}/approve` rejects `QUEUED_ENGINE`, `RUNNING_ENGINE`, and `COMPLETE` runs with `409 CONFLICT`, checks that `compilation_id` matches `active_compilation_id` and that the rule compiles with `checker_valid == True`, and verifies `approval_hash`.
- `POST /runs/{run_id}/execute` re-builds `ApprovalTarget` from stored rows, recomputes the hash, enforces `UNIQUE(run_id, approval_hash, engine_version)` (existing `QUEUED`/`LEASED`/`COMPLETE` job returns idempotently), enforces `MAX_QUEUED_JOBS = 5` under `pg_advisory_xact_lock(741903)`, and honors `include_seeded_historical` only when the matched server-side preset has seeded historical rows.

---

## 3. Canonical Approval Fingerprint (`contracts/schemas.py`)

`compute_approval_hash(target)` computes `sha256(canonical_json(ApprovalTarget.model_validate(target)))`. `canonical_json` normalizes Unicode to NFC, converts integral floats and `-0.0` to integers (`int`), rejects `NaN`/`Infinity`, NUL bytes, unpaired surrogates, bytes, and unsafe integers beyond IEEE-754 exact range (`>= 2**53`), and serializes with `sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False`.

Fields covered by `ApprovalTarget` (nothing else):

- `schema_version` (`"2026-12-22.v3"`)
- `compilation_id`
- `clauses` (non-empty list of `{id, type, quote, fields}`)
- `rule` (required non-null EXPR AST, validated against `ALLOWED_AST_OPERATORS`, `MAX_AST_DEPTH = 32`, `MAX_AST_NODES = 256`, `MAX_RULE_JSON_BYTES = 16384`)
- `open_questions` (`<= 64`, including `resolved_value`)
- `context_defaults` (must include two-letter ASCII `state_code`, uppercased)
- `output_variable`, `input_fields`
- `rule_text` (`<= 25600` UTF-8 bytes), `sources` (`1..20`, combined text `<= 25600` UTF-8 bytes)
- `period` (`YYYY` or `YYYY-MM`), `jurisdiction` (`^[A-Z]{2}$`)

Only the server computes and persists the authoritative hash. Clients call `POST /runs/{run_id}/approval-preview` (read-only), display the target, and send `approval_hash` back to `POST /runs/{run_id}/approve` and `POST /runs/{run_id}/execute`. `GET /runs/{run_id}/approval` (added in `f083db8` for R2-1; hardened in `cdbb9ba` to filter by `compilation_id = active_compilation_id` and fail closed with `404` on hash drift) returns the currently locked target and hash so reloads display the true approved `state_code`.

---

## 4. Job Execution, Leases, Fencing & Recovery (`worker.py`, `reaper.py`, `runner.py`)

- **Advisory locks:**
  - `SPEND_LOCK_ID = 741901` (`pg_advisory_xact_lock`, inside `reserve_spend`)
  - `ENGINE_LOCK_ID = 741902` (`pg_try_advisory_lock`, held on a dedicated session connection by `EngineWorker`)
  - `EXECUTE_QUEUE_LOCK_ID = 741903` (`pg_advisory_xact_lock`, serializing `MAX_QUEUED_JOBS = 5` check in `execute_run`)
- **Single-concurrency warm engine:** `flipcheck_engine/runner.py` imports `policyengine-us==2.239.23` once and holds `_ENGINE_LOCK` (`threading.Lock`). Households are grouped by identical sorted input keys (`same_fields`) into vectorized sub-chunks of up to `ENGINE_CHUNK_SIZE = 40`, falling back to individual evaluation if a vectorized sub-chunk raises.
- **Timeouts & RSS watchdog:**
  - Runner cooperative deadline: `ENGINE_CHUNK_TIMEOUT_SECONDS` (default `240` s) plus completion grace (`min(5.0, max(0.5, timeout * 0.05))`).
  - Worker outer deadline: `runner_timeout + grace + 1.0` s.
  - Wedged C/NumPy thread: `_ENGINE_TAINTED = True`, `_ENGINE_LOCK` kept held, `FLIPCHECK_EXIT_ON_TIMEOUT=1` triggers graceful restart after committing job requeue (or failure at `attempt >= 3`).
  - RSS watchdog: `DEFAULT_RSS_LIMIT_BYTES = 1_400_000_000` (`1.4 GB`); `FLIPCHECK_EXIT_ON_RSS=1` exits with status `1` so the container supervisor restarts cleanly.
- **Fencing & checkpoints:** Claiming a job increments `attempt` (`1..3`) and sets `lease_owner` + `lease_expires_at` (`300` s). Every chunk update checks `WHERE id = %s AND status = 'LEASED' AND lease_owner = %s AND attempt = %s`; `rowcount != 1` raises `LeaseLostError`. Only non-null successful outputs are written to `engine_results` (`ON CONFLICT DO NOTHING`). Rejected/null households are recorded in the run's `ENGINE_CHUNK` step and never cached.
- **Event-driven idle worker (`worker.py`):** Runs `warm_and_recover()` at startup (warms the engine, acquires `ENGINE_LOCK_ID`, calls `reaper.reclaim_startup_leases()`, and tracks `_startup_reclaimed` so startup reclamation still executes on first lock acquisition after rolling-deploy lock contention or a startup DB error). After draining any `QUEUED` jobs, the worker releases `ENGINE_LOCK_ID`, closes its dedicated lock connection (so Neon scale-to-zero drops no active session lock), and sleeps indefinitely on `_wakeup` with zero periodic DB queries. `execute_run` and `reaper` wake it via `notify()` (guarded post-commit against task cancellation). `acquire_advisory_lock()` validates `_lock_conn` with `SELECT 1` and reopens it if dropped by Postgres. `poll_interval_seconds` (default `1.0` s) is only used as the base backoff for transient DB errors or advisory-lock contention.
- **Connection pool stale-connection recovery (`db.py`):** `Database._acquire()` validates pooled connections on checkout (`SELECT 1`) and transparently discards/replaces server-dropped connections (`pg_terminate_backend` / Neon suspend) without sending periodic idle queries and without ever retrying mid-transaction writes. `Database.transaction()` catches `BaseException` (including `asyncio.CancelledError`) to roll back uncommitted work cleanly.
- **Reaper (`reaper.py`):** Serializes sweeps with `_sweep_lock`, sweeps once immediately on startup (and via `reclaim_startup_leases` once `ENGINE_LOCK_ID` is held), runs every `30.0` s **while** any `DRAFTING` run, `QUEUED`/`LEASED` engine job, or `RESERVED` spend row exists (checked inside the same sweep transaction, waking the worker if `QUEUED` jobs remain), and sleeps indefinitely on `_wakeup` when none exist. `create_run`, `execute_run`, `reserve_spend`, and worker job claims call `reaper.notify()` (including on post-commit cancellation). On restart, expired rows are reclaimed immediately. Out-of-band SQL rows inserted while idle (not possible through the single-process `--workers 1` API) are picked up on restart or the next API-initiated run/job.
  1. Reclaims expired `DRAFTING` runs (`attempt < 3` increments `attempt` and dispatches `resume_drafting_run`; `attempt >= 3` marks `FAILED`).
  2. Reclaims expired `LEASED` `engine_jobs` (`ORDER BY run_id ASC, id ASC`, locking `runs` before `engine_jobs` to avoid deadlock with `execute_run`).
  3. Moves expired `RESERVED` rows in `spend_ledger` to `UNKNOWN_TIMEOUT`.
- **Health check (`GET /health`):** Returns `503` if `db.is_closed` is true, if `worker.requires_restart` is true, or if the expected worker task is not running. It does **not** issue a periodic `SELECT 1` query so platform probes do not keep serverless Postgres awake during idle periods; because `/health` skips DB queries (and returns `200` if `DATABASE_URL` is unset or migrations/grants are missing), `scripts/smoke_live.py` is required after every deploy/rollback.
- **SSE (`GET /runs/{run_id}/events`):** Polls Postgres every `1.0` s only while a client holds an open stream on a non-terminal run (up to `60` idle polls / `60 s`); zero DB queries when no stream is active.

---

## 5. Spend Caps & Model Routing (`spend_guard.py`, `model_router.py`)

- **Hard policy ceilings (enforced inside PostgreSQL `reserve_spend`):**
  - `RUN_SPEND_CAP_USD = 0.25`
  - `DAILY_SPEND_CAP_USD = 1.50` (UTC day; `created_at >= v_today OR status = 'RESERVED'`)
  - `GLOBAL_SPEND_CAP_USD = 10.00` (80% warning log via `GLOBAL_ALERT_RATIO = 0.80`)
- **What the caps mean:** PostgreSQL enforces these limits on each estimate plus held and settled spend. They are not guaranteed provider bill limits. Long excerpts or many facts can exceed the draft budget even when they pass the form's size checks. Use a shorter excerpt and fewer facts, or a saved example.
- **Isolation requirement:** `reserve_spend` raises an exception unless `current_setting('transaction_isolation') = 'read committed'`, preventing stale snapshots across concurrent callers. Each reservation commits *before* the HTTP provider request is sent.
- **Conservative accounting:** Queries `WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')` (`RELEASED` rows excluded). Client timeouts and post-request transport errors (`httpx.ReadError`, `httpx.RemoteProtocolError`) move to `UNKNOWN_TIMEOUT` instead of releasing potentially billed calls. HTTP `429`, `503`, `529`, other `4xx` and known pre-send failures release the reservation. Other `5xx` responses keep the estimate counted as `UNKNOWN_TIMEOUT`. Invalid 200 JSON responses settle conservatively (billed usage if readable, otherwise `estimated_usd`). If `actual_usd > estimated_usd` for a provider/model today, `reserve_spend` returns `ESTIMATE_OVERRUN` for that model until the next UTC day.
- **Bounded calls:** `MAX_OUTPUT_TOKENS = 8000`, `DEFAULT_REASONING_EFFORT = "medium"`. `estimate_prompt_tokens` sums UTF-8 bytes of system prompt, user prompt, Anthropic JSON schema overhead, and `+ 1024` bytes.
- **Configured providers (`ModelRouter.from_env`):** Anthropic (`claude-sonnet-5-6`, `claude-haiku-5-5`), OpenAI (`gpt-6.2-sol`, `gpt-6.1-terra`), Google (`gemini-4-hydrogen`). Both `ModelRouter.from_env` and `.env.example` default to Anthropic primary (`claude-sonnet-5-6`) and Anthropic fallback (`claude-haiku-5-5`). Zero tools, zero shell/FS access, one drafting stage per run: one structured request, plus at most one separately reserved request to the configured fallback (no automatic repair loop). That limit is per drafting attempt: a draft reclaimed after its lease expires can try again within the same caps. The hosted app is configured for Sonnet 5.6 only, with no fallback model.

---

## 6. HTTP API & Guards (`contracts/api.py`, `src/flipcheck_api/app.py`, `routes/`)

Every HTTP response carries `X-AGPL-Source: /api/source` (injected by pure-ASGI `RequestGuardMiddleware`, which also enforces `MAX_REQUEST_BODY_BYTES = 262_144`, valid UTF-8, and duplicate JSON key rejection without buffering SSE streams). All errors return `ErrorResponse {code, message, details}`. When `CORS_ORIGINS` is set, CORS exposes `X-AGPL-Source` and `Retry-After`.

| Method & Path | Status | Rate Limit (non-dev) / Guards | Purpose |
| --- | --- | --- | --- |
| `GET /health` | 200 / 503 | DB pool open + worker alive & not poisoned (no DB query) | Liveness/worker readiness check |
| `GET /api/source` | 200 | None | AGPL-3.0 metadata (`REPO_SOURCE_URL` unset returns empty strings) |
| `GET /presets` | 200 | None | Curated preset requests (`R12`, `R05`, `CA_MEDICAID_1619B`) |
| `GET /presets/{case_id}/extras` | 200 / 404 | None | Disclosures, `has_saved_older_results`, optional post-hoc suggested revision |
| `GET /engine/variables` | 200 / 503 | `Retry-After: 5` during warm-up | Supported variable metadata from warm `policyengine-us` |
| `POST /runs` | 201 | `Idempotency-Key`, `3/3600s`/IP (bypassed for matched cached presets), SSRF/HTTPS citation check in prod | Create run (recorded preset or live drafting) |
| `GET /runs/{run_id}` | 200 / 404 | UUID | Run status, cost, active compilation, approved hash, disclosure |
| `GET /runs/{run_id}/events` | 200 / 404 / 429 | `Last-Event-ID` or `after_step`; `max_global=20`, `max_per_ip=5` | SSE stream of `RunStepEvent` |
| `GET /runs/{run_id}/compilations/{compilation_id}` | 200 / 404 | UUID | Fetch immutable compilation revision |
| `POST /runs/{run_id}/revisions` | 201 | `30/60s`/IP (always on) | Save human edit/answers, clear `approved_hash` |
| `POST /runs/{run_id}/approval-preview` | 200 | Read-only; `409 STALE_COMPILATION` | Preview `ApprovalTarget` and SHA-256 `approval_hash` |
| `GET /runs/{run_id}/approval` | 200 / 404 | UUID | Fetch locked `ApprovalTarget` and hash |
| `POST /runs/{run_id}/approve` | 200 | `409 STALE_APPROVAL_HASH` / `409 CONFLICT` | Persist immutable approval record |
| `POST /runs/{run_id}/execute` | 202 | `MAX_QUEUED_JOBS=5`, `5/3600s`/IP, hash check | Enqueue single-concurrency `2.239.23` job |
| `GET /runs/{run_id}/job` | 200 / 404 | UUID | Queue position, attempt, heartbeat, progress |
| `GET /runs/{run_id}/findings` | 200 / 404 | UUID | Adjacent comparison pairs and review labels |
| `GET /runs/{run_id}/household-summary` | 200 / 404 / 429 | `30/60s`/IP, LRU-cached per completed `run_id` | Household-level tested/compared/differing counts |
| `GET /runs/{run_id}/export` | 200 / 404 / 429 | `30/60s`/IP, LRU-cached per completed `run_id` (`cdbb9ba`) | JSON `ExportBundle` (self-checking `approval_hash`) |
| `GET /runs/{run_id}/export.zip` | 200 / 404 / 429 | `30/60s`/IP, LRU-cached per completed `run_id` | Zip of `README.txt`, `bundle.json`, `households.json`, static `test_flipcheck_bundle.py`. Observations come from the snapshot stored when the run completed, so they do not change; `exported_at` can. A run without a verifiable snapshot returns 404 with `details.reason = EVIDENCE_UNVERIFIABLE` |

*(Rate limits default to enabled unless `FLIPCHECK_ENV` is `development`, `dev`, `test`, or `local` — except `revision_rate_limiter`, which is always enabled.)*

## 7. Known Gaps in Current Code

- `src/flipcheck_api/routes/system.py` (`UPSTREAM_PACKAGES`) matches `requirements.lock` and Docker (`policyengine-core==3.49.42`, guarded by `tests/test_upstream_versions.py`) and sets `source_archive_url` to `https://github.com/PolicyEngine/policyengine-core/archive/refs/tags/3.49.42.tar.gz` (tag verified at commit `4da7e04a2e27aaf9dad70c83968c51617dd55b04`, HTTP 200). `CITATION.cff` at that tag states `AGPL-3.0-only`. `REPO_SOURCE_URL` must be set to the published source before a public deployment.
- Client-IP resolution (`_client_ip`) defaults to `direct` if `FLIPCHECK_CLIENT_IP_SOURCE` is unset (logs `client_ip_source_unset` warning). Production deploys on Railway must set `FLIPCHECK_CLIENT_IP_SOURCE=x-real-ip` and `TRUSTED_PROXY_HOPS=0` (`docs/DEPLOY.md`).
