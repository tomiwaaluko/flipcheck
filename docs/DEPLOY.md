# Deployment Guide (`docs/DEPLOY.md`)

Flipcheck runs as three components:

1. **API + warm PolicyEngine worker** — single Docker image (`Dockerfile`, Python 3.12, `uvicorn --workers 1`, **1 replica only**, allocate **at least 2 GiB RAM**). Local Docker measurements on a 2 GiB / 2 vCPU container (not cloud numbers) recorded peak container cgroup memory of **919.41 MiB** (range 919.38–919.41 MiB) during uncached `R12`, cold start to `/health` median **1.481 s**, and engine warm-up to `/engine/variables` median **22.401 s**.
2. **PostgreSQL 15+** — stores runs, append-only steps, immutable compilations/approvals, cached engine outputs, and the atomic `spend_ledger`. Requires a **direct session DSN** (not transaction-mode pooling).
3. **Web frontend (`web/`)** — Next.js 15 App Router deployed either on **Railway** (same Hobby credit pool, avoids Vercel's non-commercial restriction) or **Vercel Hobby** (non-commercial personal use only; no `vercel.json` is needed when **Root Directory** is set to `web`).

The backend stays host-neutral (no `railway.toml`, `railway.json`, `fly.toml`, `render.yaml`, or `Procfile`).

---

> **Live contest deployment:** Railway hosts the web app, the API and PostgreSQL 18. The rest of this guide is for new installations. Neon and Azure are alternatives, not the live stack.

## Pre-deploy checklist

Before exposing the service publicly:

1. **Owner decisions:** confirm hosting choice, spend approval, and publication of a cleaned public source repository (private pre-publish audit excluded from this snapshot).
2. **AGPL source publication:** commit an authoritative `LICENSE` (AGPL-3.0) file to the published copy and set `REPO_SOURCE_URL` to that real repository URL with **no trailing slash**. Do not use a placeholder or a repository the team does not control.
   - `/api/source` builds GitHub-style links from `REPO_SOURCE_URL` and `GIT_SHA` (`/archive/<sha>.tar.gz`, `/blob/<sha>/Dockerfile`, `/blob/<sha>/requirements.lock`, `/blob/<sha>/ACKNOWLEDGMENTS.md`). Prefer GitHub unless you adapt and retest the URL builder.
   - When `REPO_SOURCE_URL` is unset, `/api/source` keeps those four fields present as empty strings (contract-compatible absence signal; it does not invent a URL or serve a tarball itself).
3. **Capped LLM key (optional for cached preset demos):** leave LLM keys unset during initial deploy and saved-mode smoke checks. Create provider key(s) with a hard provider-side spend cap before enabling custom live drafts.
4. **Build arg:** pass `--build-arg GIT_SHA=<full-public-commit-sha>` when building `Dockerfile` so `/api/source` matches the deployed public commit.

---

## Environment variables (verified from code)

Every variable below was verified against `os.environ` / `os.getenv` / `process.env` across `Dockerfile`, `src/`, `scripts/seed_cache.py`, and `web/src/`.

### Backend API, worker, engine runner, and helper scripts

| Variable | Code default | Required? | Read by | Notes |
| --- | --- | --- | --- | --- |
| `DATABASE_URL` | `None` (`""` in `seed_cache.py`) | **Required** for durable runs, `list-timeouts`, `reconcile-timeout`, and `seed_cache.py` | `flipcheck_api/app.py`, `flipcheck_api/__main__.py`, `scripts/seed_cache.py` | **Secret.** Postgres **direct session DSN** (not transaction-mode pooling; e.g. exclude `-pooler` on Neon) with `sslmode=require`. Required for `pg_try_advisory_lock(741902)` and `SET default_transaction_isolation TO 'read committed'`. Note: `/health` returns `200` even when `DATABASE_URL` is unset (`db is None`). |
| `PORT` | `8000` | Optional | `Dockerfile` `CMD`, `flipcheck_api/__main__.py` | HTTP listen port (`uvicorn ... --port "${PORT:-8000}" --workers 1`). |
| `FLIPCHECK_ENV` | `""` (treated as production) | Optional (set `production` publicly) | `flipcheck_api/app.py` | `development`, `dev`, `test`, or `local` relaxes HTTPS citation checks and disables `/runs`, `/execute`, and `/export` rate limiters. `POST /runs/{id}/revisions` limiter remains **always enabled**. |
| `RUN_MIGRATIONS` | `""` (false) | Optional | `flipcheck_api/app.py` | `1` / `true` / `yes` runs `db/migrations/001_init.sql` at startup. Preferred flow: apply migration **once** as owner role, then keep `RUN_MIGRATIONS=0` for the least-privilege runtime role. |
| `SEED_HISTORICAL_CACHE` | `""` (false) | Optional | `flipcheck_api/app.py` | `1` / `true` / `yes` idempotently seeds recorded `policyengine-us==2.239.12` rows from `data/presets` after migrations. Seed **once** (or run `scripts/seed_cache.py`), verify counts, then set `SEED_HISTORICAL_CACHE=0`. |
| `CORS_ORIGINS` | `""` | **Required** for cross-origin web UI | `flipcheck_api/app.py` | Comma-separated exact allowed browser origins with **no trailing slash** (e.g. `https://<web-host>`). When empty, `CORSMiddleware` is **not** mounted. Allows `GET`, `POST`, `OPTIONS`; `allow_headers=["*"]`; `expose_headers=["X-AGPL-Source", "Retry-After"]`; `allow_credentials` is disabled (`False`). |
| `CORS_ALLOW_ORIGINS` | `""` | Optional (alias) | `flipcheck_api/app.py` | Fallback alias checked only if `CORS_ORIGINS` is empty. |
| `FLIPCHECK_CLIENT_IP_SOURCE` | `""` (warns, uses `direct`) | Optional (recommended explicit) | `flipcheck_api/app.py` (used by `flipcheck_api/routes/runs.py`) | One of `direct`, `x-forwarded-for`, or `x-real-ip`. Any other value raises `ValueError` at startup. See [Client IP used for rate limits](#client-ip-used-for-rate-limits). |
| `TRUSTED_PROXY_HOPS` | `0` (non-int becomes `0`, clamped `>= 0`) | Optional | `flipcheck_api/app.py` (used by `flipcheck_api/routes/runs.py`) | Used only when `FLIPCHECK_CLIENT_IP_SOURCE=x-forwarded-for`. Exact count of trusted proxies appending to the right end of `X-Forwarded-For`. Ignored when `0`. |
| `GIT_SHA` | `dev` (`Dockerfile` build arg/ENV); `HEAD` in route | Optional (set via build arg for release) | `Dockerfile`, `flipcheck_api/routes/system.py` | Commit SHA reported by `/api/source`. Pass `--build-arg GIT_SHA=<full-public-commit-sha>` when building `Dockerfile`. |
| `REPO_SOURCE_URL` | `""` | **Required** for AGPL source links | `flipcheck_api/routes/system.py` | Base URL of the real published source repo, **no trailing slash** (route also calls `.rstrip("/")`). Leave empty until published. |
| `FLIPCHECK_PRESET_DIR` | `data/presets` | Optional | `flipcheck_api/presets.py` | Override directory path for preset JSON documents. |
| `ENGINE_CHUNK_TIMEOUT_SECONDS` | `240` | Optional | `flipcheck_engine/runner.py`, `flipcheck_api/worker.py` | Cooperative engine runner deadline per chunk (seconds). Outer API watchdog = `deadline + min(5.0, max(0.5, deadline * 0.05)) + 1.0`. |
| `FLIPCHECK_MAX_RSS_BYTES` | `1400000000` (1.4 GB / 1,335.1 MiB) | Optional | `flipcheck_engine/runner.py`, `flipcheck_api/worker.py` | RSS watchdog threshold before triggering graceful restart. |
| `FLIPCHECK_EXIT_ON_TIMEOUT` | `""` (false) in `worker.py`; **`1` in `Dockerfile` ENV** | Optional (set `1` outside Docker) | `flipcheck_api/worker.py` | Exits with status `1` after committing retry/failure state on an unrecoverable chunk timeout so the supervisor restarts the container. Not read by `runner.py`. |
| `FLIPCHECK_EXIT_ON_RSS` | `True` in `runner.py` and `"1"` in `worker.py` warm-up; **`""` (false) in `worker.py` chunk loop**; **`1` in `Dockerfile` ENV** | Optional (set `1` outside Docker) | `flipcheck_engine/runner.py`, `flipcheck_api/worker.py` | Exits with non-zero status after RSS watchdog breach so the supervisor restarts the container. Always set explicitly outside Docker. |
| `LLM_PRIMARY_PROVIDER` | `anthropic` | Optional (set explicitly for live AI) | `flipcheck_api/model_router.py` | Primary provider (`anthropic`, `openai`, or `google`). |
| `LLM_PRIMARY_MODEL` | `claude-sonnet-5-6` | Optional (set explicitly for live AI) | `flipcheck_api/model_router.py` | Primary model ID (must exist in `MODEL_PRICING` in `src/flipcheck_api/model_router.py`). |
| `LLM_FALLBACK_PROVIDER` | `anthropic` | Optional (set explicitly for live AI) | `flipcheck_api/model_router.py` | Fallback provider (`anthropic`, `openai`, or `google`). Set equal to `LLM_PRIMARY_PROVIDER` (and model) for single-model mode so `ModelRouter.from_env` deduplicates candidates. |
| `LLM_FALLBACK_MODEL` | `claude-haiku-5-5` | Optional (set explicitly for live AI) | `flipcheck_api/model_router.py` | Fallback model ID (must exist in `MODEL_PRICING`). Set equal to `LLM_PRIMARY_MODEL` for single-model mode. |
| `LLM_TIMEOUT_SECONDS` | `60.0` | Optional | `flipcheck_api/model_router.py` | HTTPX timeout in seconds for each network operation, not an overall drafting deadline. The hosted app uses `90.0`. |
| `ANTHROPIC_API_KEY` | `""` | Optional (secret; required for `anthropic`) | `flipcheck_api/model_router.py` | Secret manager only. Leave unset for saved-mode deploys. |
| `OPENAI_API_KEY` | `""` | Optional (secret; required for `openai`) | `flipcheck_api/model_router.py` | Secret manager only. |
| `GEMINI_API_KEY` | `""` | Optional (secret; required for `google`) | `flipcheck_api/model_router.py` | Secret manager only. |
| `GOOGLE_API_KEY` | `""` | Optional (secret alias) | `flipcheck_api/model_router.py` | Fallback alias checked only if `GEMINI_API_KEY` is empty. |
| `ANTHROPIC_API_BASE` | `https://api.anthropic.com` | Optional | `flipcheck_api/model_router.py` | Env-only API base URL override (never accepted from HTTP requests). |
| `OPENAI_API_BASE` | `https://api.openai.com` | Optional | `flipcheck_api/model_router.py` | Env-only API base URL override. |
| `GEMINI_API_BASE` | `https://generativelanguage.googleapis.com` | Optional | `flipcheck_api/model_router.py` | Env-only API base URL override. |

`Dockerfile` also sets standard Python runtime variables (`PYTHONDONTWRITEBYTECODE=1`, `PYTHONUNBUFFERED=1`, `PIP_NO_CACHE_DIR=1`, `PYTHONPATH=/app:/app/src`).

### Frontend (`web/`)

Verified from `web/src/lib/config.ts`:

| Variable | Code default | Required? | Read by | Notes |
| --- | --- | --- | --- | --- |
| `NEXT_PUBLIC_API_BASE_URL` | `http://localhost:8000` | **Required** in production | `web/src/lib/config.ts` | Public HTTPS URL of the API (trailing slashes stripped). **Build-time inlined** by Next.js; rebuild after changing. Never place provider keys in `NEXT_PUBLIC_*`. |
| `NEXT_PUBLIC_HELDOUT_URL` | unset (`null`, hidden) | Optional | `web/src/lib/config.ts` | Must be an `https://` URL pointing to the sanitized public held-out summary report; otherwise ignored. |

---

## Hosting comparison (`2026-12-29` to `2027-01-09`)

Prices and terms below were checked against official public pages on **2026-12-28**. Do **not** assume any service is free; confirm actual plan terms, credit balances, billing-cycle reset dates, and regional availability inside the account console before provisioning.

Duration math covers **11 days (264 h = 950,400 s)** through **12 calendar dates inclusive (288 h = 1,036,800 s)** for `2026-12-29` → `2027-01-09`.

### Backend + Database options

| Criterion | Option 1: Railway Hobby (API + Postgres) | Option 2: Railway Hobby (API) + Neon Free (direct) | Option 3: Azure for Students VM (Docker API + Postgres) |
| --- | --- | --- | --- |
| **Official pages (checked 2026-12-28)** | [Railway Pricing](https://railway.com/pricing), [Plan Limits](https://docs.railway.com/reference/pricing/plans), [Specs & Limits](https://docs.railway.com/reference/public-networking), [Serverless](https://docs.railway.com/reference/app-sleeping) | Railway links + [Neon Plans](https://neon.com/docs/introduction/plans), [Neon Pricing](https://neon.com/pricing), [Connection Pooling](https://neon.com/docs/connect/connection-pooling) | [Azure for Students](https://azure.microsoft.com/en-us/free/students/), [Basv2-series](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/basv2-series) |
| **Minimum viable plan / SKU** | **Railway Hobby** ($5/mo incl. $5 usage credit). Free plan caps services at **0.5 GB RAM** (OOMs); Trial caps at **1 GB RAM** (too tight for 919.41 MiB peak). | **Railway Hobby** for API + **Neon Free** Postgres (use **direct** hostname, no `-pooler`). Paid fallback: Neon Launch (`$0.106/CU-hr`, `$0.35/GB-mo`). | **`Standard_B2als_v2`** (2 vCPU, 4 GiB RAM, AMD x64) or **`Standard_B2s`** (2 vCPU, 4 GiB). Free 750 h/mo sizes (`B1s`, `B2ats_v2`, `B2pts_v2`) are **all 1 GiB RAM** and too small (`B2pts_v2` is also Arm64). |
| **Estimated cost (264–288 h)** | Usage rates: RAM `$0.00000386/GB-s`, CPU `$0.00000772/vCPU-s`, volume `$0.00000006/GB-s`, egress `$0.05/GB`. API (~1.0 GB avg RAM = `$3.67–$4.00`, low CPU ~`$0.40`) + Postgres (~0.25 GB RAM = `$0.92–$1.00`, 1–5 GB vol = `$0.06–$0.31`, low CPU ~`$0.10–$0.30`) ≈ **`$5.15–$5.61`** actual usage (up to ~`$7.50` at 1.4 GB API RSS). **Cash billed:** min **`$5.00`** for 1 billing cycle, or up to **`$10.00`** if the monthly billing cycle resets between Dec 29 and Jan 9. | API usage ≈ **`$4.07–$4.40`** (at 1.0 GB avg RAM + low CPU; up to ~`$6.00` at 1.4 GB RSS) + Neon Free **`$0.00`** within quotas (`100 CU-hr/mo`, `1 GB` storage, `5 GB` egress). Even if awake 100% of 288 h at `0.25 CU`, that is `72 CU-hr` (< `100 CU-hr`). **Cash billed:** min **`$5.00`** for 1 Railway cycle, or up to **`$10.00`** if the cycle resets mid-window. | **`Standard_B2als_v2`:** ~`$0.0376/hr` East US retail = **`$9.93–$10.83`** (`Standard_B2s` ~`$0.0416/hr` = **`$10.98–$11.98`**). Two `64 GB P6 SSD` disks included free for 12 mo under student terms (else billed). Plus minor public IPv4 / egress. **Cash:** `$0.00` *only if* drawn from active `$100` Azure for Students credit; otherwise ~`$11–$15` credit/cash. |
| **Sleep behavior** | **Always-on** on Hobby (no auto-sleep). | API **always-on** on Hobby. Neon Free has **fixed 5-minute scale-to-zero** (cannot be disabled); Flipcheck's DB-free `/health` and event-driven idle sleep allow suspend. | **Always-on** unless manually deallocated. |
| **Memory limits** | Up to **48 GB RAM / 48 vCPU** per service on Hobby (allocate ≥2 GiB for API; Railway bills *actual* RAM held). | API: up to **48 GB RAM** on Hobby. Neon Free: autoscales `0.25 CU` (~1 GB) to `2 CU` (8 GB). | **4 GiB total** shared across OS, Docker daemon, reverse proxy, Postgres, and Flipcheck (919 MiB peak; leaves ~2 GiB headroom). |
| **What could fail** | Billing-cycle reset triggers 2× `$5` minimums; Railway `X-Real-IP` spoofing resistance must be verified live; runaway egress if abused (mitigated by rate limits). | Neon Free **suspends compute** until next reset if `100 CU-hr` or `5 GB` egress is exhausted; accidental `-pooler` DSN breaks `pg_try_advisory_lock(741902)`; cold wake latency from Railway → Neon; Railway billing-cycle reset triggers 2× `$5` minimums. | **Active student credit eligibility** unverified; CPU credit exhaustion on burstable `B2als_v2` during sustained runs; **self-managed TLS** (Caddy/nginx + Let's Encrypt), NSG firewall, OS patching, container restart policy, and Postgres backups all fall on the custodian; risk of accidental 1 GiB free-SKU selection causing OOM. |

*Note on Azure Container Apps:* not chosen over the VM option here; if evaluated separately, Container Apps Consumption `1.0 vCPU / 2.0 Gi` uses `FLIPCHECK_CLIENT_IP_SOURCE=x-forwarded-for` with `TRUSTED_PROXY_HOPS=1` (documented at https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview, checked 2026-12-23).

### Web frontend options (`web/`)

| Option | Cost (Dec 29 → Jan 9) | Terms & Limits (checked 2026-12-28) | Trade-offs |
| --- | --- | --- | --- |
| **Vercel Hobby** | `$0.00` (pauses on cap, no overage bill) | [Vercel Hobby](https://vercel.com/docs/plans/hobby), [Limits](https://vercel.com/docs/limits/overview): **strictly personal, non-commercial use**. Fair use includes `100 GB` Fast Data Transfer, `1M` CDN requests/invocations, `4 CPU-hr`, `360 GB-hr`, `100` deploys/day. | Non-commercial hackathon prototypes are permitted while unmonetized, **but** any prize/commercialization intent triggers ambiguity or requires upgrading to **Vercel Pro (`$20/seat/mo`)**. Check preview deployment protection on the judge URL. |
| **Railway Hobby (web service)** | ~**`$0.60–$1.20`** usage (~0.15–0.30 GB RAM + tiny CPU over 12 days); shares same Railway Hobby `$5` credit pool | Same [Railway Pricing](https://railway.com/pricing) terms; no Hobby non-commercial restriction; always-on. | Slightly more RAM usage on Railway, **but** removes Vercel's non-commercial terms ambiguity, keeps one billing dashboard, and lets the custodian manage API + web together. |

### Recommendation and fallback

- **Recommended:** **Option 2 (Railway Hobby API + Neon Free direct Postgres)**, with **Web on Railway Hobby** (or Vercel Hobby *only* if the entrant confirms non-commercial terms apply throughout judging). Lowest out-of-pocket risk (~`$5` for one billing cycle, up to `$10` if spanning a reset), always-on warm PolicyEngine with documented `X-Real-IP`, zero self-managed TLS/VM maintenance, and Neon Free stays well inside `100 CU-hr` for a 12-day judging window thanks to event-driven idle sleep and DB-free `/health`.
- **Primary fallback (used for the live contest deployment):** **Option 1 (Railway Hobby API + Railway Postgres)**. Switch if Neon Free cold-start wake latency, direct-connection behavior, or quota limits cause trouble; adds only ~`$1.10–$1.40` over 12 days and keeps DB traffic inside Railway's private network.
- **Secondary fallback (`$0` cash only with active student credit):** **Option 3 (Azure for Students `Standard_B2als_v2` 4 GiB VM)** running Docker Compose + Caddy TLS. Only use if Railway cash spend is disallowed and active student credit is confirmed in the Azure Portal.

---

## Spend caps, rate limits, and database privileges

### LLM spend caps (as implemented)

Hard-enforced atomically inside Postgres (`reserve_spend` in `db/migrations/001_init.sql`, `pg_advisory_xact_lock(741901)`, `READ COMMITTED` required) and mirrored in `contracts/schemas.py` / `src/flipcheck_api/spend_guard.py`:

| Cap | Limit | Constant |
| --- | --- | --- |
| Per run | `$0.25` | `RUN_SPEND_CAP_USD` |
| Per UTC day | `$1.50` | `DAILY_SPEND_CAP_USD` |
| Global lifetime | `$10.00` (logs `global_spend_alert` at 80% / `$8.00`) | `GLOBAL_SPEND_CAP_USD` |

These limits apply to each estimate plus held and settled spend. They are not guaranteed provider bill limits.

Additional guards:
- `MAX_OUTPUT_TOKENS = 8000`, `DEFAULT_REASONING_EFFORT = "medium"`.
- Reservations commit **before** calling the provider. Timeouts/post-send errors become `UNKNOWN_TIMEOUT` and continue counting against caps until reconciled.
- `ESTIMATE_OVERRUN` automatically blocks a model for the rest of the UTC day if actual billed cost exceeds its reservation estimate.
- `spend_ledger` triggers refuse `DELETE` and invalid status transitions. Reconcile timed-out rows using:
  ```sh
  python -m flipcheck_api list-timeouts
  python -m flipcheck_api reconcile-timeout --id <reservation_id> --actual-usd <amount>
  ```
- Cached preset runs (`use_cached_preset=True`, matched strictly server-side against `data/presets/*.json`) bypass `reserve_spend` and incur `$0.00`.

### Rate limits and queue caps (in-memory, `--workers 1`)

- `POST /runs` (non-cached only): `3 / hour / IP`
- `POST /runs/{id}/revisions` (always enabled, even in dev): `30 / min / IP`
- `POST /runs/{id}/execute`: `5 / hour / IP`
- `GET /runs/{id}/export`, `/export.zip`, `/household-summary`: `30 / min / IP`
- SSE streams (`GET /runs/{id}/events`): `20` global / `5` per IP
- Engine queue: `MAX_QUEUED_JOBS = 5`, `MAX_CUSTOM_HOUSEHOLDS = 100` (`252` for presets), `ENGINE_CHUNK_SIZE = 40`

Because limiters live in process memory, a container restart clears counters and the API must remain **1 replica / `--workers 1`**.

### Least-privilege runtime DB role (`spend_ledger`)

Run migrations **once** as the database owner role, then run the API as a dedicated non-owner role with no `DELETE` or `TRUNCATE` on `spend_ledger` (and `RUN_MIGRATIONS=0`). Verify privileges with `psql`:

```sql
SELECT table_name, privilege_type
FROM information_schema.role_table_grants
WHERE grantee = '<APP_RUNTIME_ROLE>' AND table_name = 'spend_ledger'
ORDER BY privilege_type;
```

Confirm `DELETE` and `TRUNCATE` are **absent**. Confirm the runtime role still holds required `SELECT`/`INSERT`/`UPDATE` on application tables, `USAGE, SELECT` on `run_steps_id_seq` and `spend_ledger_id_seq`, and `EXECUTE` on `reserve_spend`.

---

## Client IP used for rate limits

The API keys per-visitor rate limits and SSE limits from `FLIPCHECK_CLIENT_IP_SOURCE`:

- `direct` (safest): use only the immediate TCP peer and ignore every forwarding header. Use this when exposed directly (or behind an unverified proxy, noting visitors will share the proxy IP).
- `x-forwarded-for`: honor `X-Forwarded-For` only when `TRUSTED_PROXY_HOPS > 0`. The value is the exact count of trusted proxies appending to the right end of the chain. With default `TRUSTED_PROXY_HOPS=0`, the header is ignored.
- `x-real-ip`: read the single `X-Real-IP` header and ignore client-supplied `X-Forwarded-For`. Use this for Railway's public edge, which documents `X-Real-IP` as the client remote IP (https://docs.railway.com/reference/public-networking, checked 2026-12-28).

Example for Railway:
```sh
FLIPCHECK_CLIENT_IP_SOURCE=x-real-ip
TRUSTED_PROXY_HOPS=0
```

Example for Azure Container Apps (rightmost `X-Forwarded-For`; https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview, checked 2026-12-23) or a single self-managed reverse proxy (Caddy/nginx) appending one hop on a VM:
```sh
FLIPCHECK_CLIENT_IP_SOURCE=x-forwarded-for
TRUSTED_PROXY_HOPS=1
```

If an extra proxy/CDN sits in front, increase `TRUSTED_PROXY_HOPS` to match the exact trusted rightmost hop count. Do not enable either forwarded-header mode when untrusted clients or private-network services can reach the listener directly.

If `FLIPCHECK_CLIENT_IP_SOURCE` is unset, startup logs `client_ip_source_unset` and falls back to `direct`. An invalid value fails startup. The first five rate-limit decisions after startup log `client_ip_resolved` with source, resolved IP, and peer IP so the live proxy behavior can be verified.

---

## Worker restart, health, and idle DB behavior

- **Timeouts & RSS exits:** `FLIPCHECK_EXIT_ON_TIMEOUT=1` and `FLIPCHECK_EXIT_ON_RSS=1` are baked into `Dockerfile` so the worker exits non-zero after committing retry/failure state and the supervisor restarts it. Always set both explicitly outside Docker because `worker.py` defaults timeout and chunk-loop RSS exits to off (`""`).
- **Health endpoint:** `/health` returns `503` if the DB pool is closed, if the required worker is not running, or if the worker is marked restart-required. It intentionally **does not** execute a periodic `SELECT 1` so probes do not keep Neon Free awake.
  - Because `/health` does not query Postgres, a `200 OK` alone does **not** verify `DATABASE_URL` is set (`db is None` still returns `200`), that migrations ran, that runtime grants are valid, or that DB firewall/TLS works.
  - **`scripts/smoke_live.py` is a required post-deploy and post-rollback DB verification gate.** Inspect startup logs for `client_ip_resolved` and zero `Error in reaper sweep` / `Error during worker warm_and_recover` / `Error in engine worker loop`.
- **Zero idle DB polling:** `Database._acquire()` validates connections on checkout only. `EngineWorker` releases `ENGINE_LOCK_ID` and sleeps on an in-process event when the queue is empty. `LeaseReaper` sweeps once on startup, runs every `30 s` only while `DRAFTING`, `QUEUED`/`LEASED`, or `RESERVED` rows exist, and otherwise sleeps on an in-process event. SSE polls every `1 s` only while a client holds an open stream on a non-terminal run (max 60 idle polls).

---

## Seeded historical engine results

The `R12` and `R05` presets compare the current engine (`2.239.23`) with real recorded `policyengine-us==2.239.12` outputs stored in `data/presets` (`252` rows for `R12`, `20` rows for `R05`, `0` rows for `CA_MEDICAID_1619B`).

Preferred one-shot startup seed (then set back to `0`):

```sh
SEED_HISTORICAL_CACHE=1
```

Or run the shipped script manually (pass `--dry-run` first to validate fingerprints without committing):

```sh
docker exec <api-container> python /app/scripts/seed_cache.py --dry-run
docker exec <api-container> python /app/scripts/seed_cache.py
```

The seeder uses `ON CONFLICT DO NOTHING`, so repeated runs are idempotent.

---

## Ordered custodian runbook

Use placeholders only in docs; enter all real credentials **solely through the host's secret manager**. Never paste keys into chat, Git, build args, or `NEXT_PUBLIC_*`.

### 1. Preflight
- Confirm written approvals for: hosting destination & spend ceiling through `2027-01-09`, public source repository URL, and (separately) whether live AI is authorized and its exact ceiling.
- Record the exact published commit SHA (`<FULL_PUBLIC_COMMIT_SHA>`) and repository URL (`<PUBLIC_REPO_URL>`, **no trailing slash**).
- Verify the clean public repo contains `LICENSE`, `ACKNOWLEDGMENTS.md`, `Dockerfile`, `requirements.lock`, `data/presets/*.json`, and `scripts/seed_cache.py`.
- Confirm billing-cycle reset date and hard provider-side spend limits before provisioning.

### 2. Database
- Provision PostgreSQL 15+ (16 or 17 preferred) with TLS required (`sslmode=require`).
- Obtain the **direct session** DSN (on Neon, confirm hostname does **not** contain `-pooler`) as `<SECRET_OWNER_DATABASE_URL>`.
- Create a dedicated non-owner runtime role `<APP_RUNTIME_ROLE>` with no superuser, no schema-DDL rights, and no `DELETE` or `TRUNCATE` on `spend_ledger`. Keep its DSN as `<SECRET_RUNTIME_DATABASE_URL>`.

### 3. Migrate (once, as owner)
- Run `db/migrations/001_init.sql` **once** against the database using `<SECRET_OWNER_DATABASE_URL>`.
- Grant runtime privileges to `<APP_RUNTIME_ROLE>`: `SELECT, INSERT, UPDATE` on app tables (no `DELETE`/`TRUNCATE` on `spend_ledger`, `run_steps`, `compilations`, or `approvals`), `USAGE, SELECT` on `run_steps_id_seq` and `spend_ledger_id_seq`, and `EXECUTE` on `reserve_spend`:
  ```sql
  -- Run as the owner. Set the password through the host's secret tooling.
  CREATE ROLE <APP_RUNTIME_ROLE> LOGIN PASSWORD '<SECRET>' NOSUPERUSER NOCREATEDB NOCREATEROLE;
  GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO <APP_RUNTIME_ROLE>;
  GRANT USAGE, SELECT ON SEQUENCE run_steps_id_seq, spend_ledger_id_seq TO <APP_RUNTIME_ROLE>;
  GRANT EXECUTE ON FUNCTION reserve_spend TO <APP_RUNTIME_ROLE>;
  ```
- Verify with `psql` that `DELETE` and `TRUNCATE` are **absent** for `<APP_RUNTIME_ROLE>` on `spend_ledger` (SQL above).
- Confirm runtime config will use `RUN_MIGRATIONS=0`.

### 4. Seed (once, verify counts, then disable)
- Run with `<SECRET_OWNER_DATABASE_URL>` (or runtime role if granted `INSERT` on `households` and `engine_results`):
  ```sh
  docker run --rm -e DATABASE_URL <IMAGE> python /app/scripts/seed_cache.py --dry-run
  docker run --rm -e DATABASE_URL <IMAGE> python /app/scripts/seed_cache.py
  ```
  Build the image first (step 5) and export `DATABASE_URL` in the shell. The `/app` path exists only inside the image, and the dry run also needs the migrated database.
  (Alternatively, set `SEED_HISTORICAL_CACHE=1` for one API boot and immediately set `SEED_HISTORICAL_CACHE=0` afterward.)
- Verify row counts in `psql`:
  - `engine_results` where `engine_version = '2.239.12'`: **`272` total** (`252` for `R12`, `20` for `R05`, `0` for `CA_MEDICAID_1619B`).

### 5. Backend (saved-mode first — no LLM keys)
- Build `Dockerfile` with `--build-arg GIT_SHA=<FULL_PUBLIC_COMMIT_SHA>`.
- Deploy with: **1 replica**, `--workers 1`, **at least 2 GiB RAM**, restart policy **on failure / non-zero exit**, healthcheck path `/health` (generous startup grace for PolicyEngine warm-up: about 22–36 s locally with a warm file cache, up to 77 s on a cold start; slower hosts may take longer).
- Store `<SECRET_RUNTIME_DATABASE_URL>` in the host secret manager as `DATABASE_URL`.
- Set non-secret environment variables:
  - `PORT=8000` (or platform-assigned port)
  - `FLIPCHECK_ENV=production`
  - `RUN_MIGRATIONS=0`
  - `SEED_HISTORICAL_CACHE=0`
  - `FLIPCHECK_CLIENT_IP_SOURCE=x-real-ip` and `TRUSTED_PROXY_HOPS=0` (Railway) — or `x-forwarded-for` / `TRUSTED_PROXY_HOPS=1` (single trusted proxy / Azure Container Apps) — or `direct`
  - `REPO_SOURCE_URL=https://github.com/<OWNER>/<CLEAN_REPO>` (no trailing slash)
  - `ENGINE_CHUNK_TIMEOUT_SECONDS=240`
  - `FLIPCHECK_MAX_RSS_BYTES=1400000000`
  - `FLIPCHECK_EXIT_ON_TIMEOUT=1`
  - `FLIPCHECK_EXIT_ON_RSS=1`
  - Leave `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, and `GOOGLE_API_KEY` **unset** for saved-mode verification.
- Record public HTTPS API origin: `https://<API_HOST>` (no trailing slash).

### 6. Web frontend
- Deploy `web/` (on Railway Hobby, or Vercel Hobby if non-commercial terms confirmed).
- Run `npm ci`, `npm test`, `npx next typegen`, `npx tsc --noEmit`, `npm run build` with:
  - `NEXT_PUBLIC_API_BASE_URL=https://<API_HOST>` (no trailing slash)
  - `NEXT_PUBLIC_HELDOUT_URL=https://<OPTIONAL_REPORT_URL>` (omit if unpublished)
- Confirm **zero** provider keys are present in `NEXT_PUBLIC_*` and preview authentication protection is disabled on the judge URL.
- Record public HTTPS web origin: `https://<WEB_HOST>` (no trailing slash).

### 7. CORS
- Set `CORS_ORIGINS=https://<WEB_HOST>` (exact origin, **no trailing slash**) on the backend service and restart/redeploy so `CORSMiddleware` mounts.
- If multiple exact origins are intentionally allowed, comma-separate them; never use `*`.
- Confirm credential-free cross-origin `OPTIONS`, `GET`, and `POST` succeed, and `Access-Control-Expose-Headers` includes `X-AGPL-Source` and `Retry-After`.

### 8. Readiness checks
- `GET https://<API_HOST>/health` → HTTP `200`, `{"status":"ok"}`, header `X-AGPL-Source: /api/source`.
- `GET https://<API_HOST>/engine/variables` → HTTP `200`, pinned engine version `2.239.23`.
- `GET https://<API_HOST>/presets` → HTTP `200`, returns `R05`, `R12`, and `CA_MEDICAID_1619B`.
- `GET https://<API_HOST>/api/source` → HTTP `200`, `git_sha` matches `<FULL_PUBLIC_COMMIT_SHA>`, all four repo URL fields non-empty.
- Inspect startup logs: confirm `client_ip_resolved` (once rate-limited endpoints are hit), no `client_ip_source_unset` warning, and zero `Error in reaper sweep`, `Error during worker warm_and_recover`, or `Error in engine worker loop`.
- On Neon Free, wait >5 minutes idle and repeat `/health` + `/presets` + a DB-backed call to verify clean compute wake.

### 9. Three smoke commands (zero LLM calls)
Each command creates a synthetic run and executes the engine (`POST /runs/{id}/execute` is capped at **5 / hour / IP**, so these three runs leave **2** executes in that hour). The script needs Python 3.12+ with `httpx`. It checks verdicts but does not print the differing counts; read those from `GET /runs/{id}/household-summary`. Run from the release checkout with `API=https://<API_HOST>` and `WEB=https://<WEB_HOST>`:

```sh
python scripts/smoke_live.py --api-url "$API" --web-origin "$WEB" --preset R12 --require-source-urls --check-source-urls --require-historical-fix
python scripts/smoke_live.py --api-url "$API" --web-origin "$WEB" --preset R05 --require-source-urls --check-source-urls --require-historical-fix
python scripts/smoke_live.py --api-url "$API" --web-origin "$WEB" --preset CA_MEDICAID_1619B --require-source-urls --check-source-urls
```

Verify every check prints `PASS` (or expected `SKIP` for `--probe-forged-x-real-ip`), `total_cost_usd == 0`, and `data_origin == "RECORDED_TRACE"`. Optionally run `--probe-forged-x-real-ip` once on Railway to confirm `429 RATE_OR_QUEUE_LIMIT` bucket sharing with numeric `Retry-After` (note: do this after the three preset runs so the `30/min` `/revisions` limiter does not block them). Do **not** pass `--allow-paid-llm`.

### 10. Enable the single live model (only when separately authorized)
- In the provider console, verify a hard spend cap **at or below** the approved allowance (product caps are `$0.25/run`, `$1.50/UTC day`, `$10.00/lifetime` — never rely on app caps alone).
- Enter the provider key via the **host secret manager only** (e.g. `ANTHROPIC_API_KEY=<SECRET_PROVIDER_API_KEY>`).
- Set primary **and** fallback variables **equal** so `ModelRouter.from_env` deduplicates to a single model candidate (example for Anthropic):
  ```sh
  LLM_PRIMARY_PROVIDER=anthropic
  LLM_PRIMARY_MODEL=claude-sonnet-5-6
  LLM_FALLBACK_PROVIDER=anthropic
  LLM_FALLBACK_MODEL=claude-sonnet-5-6
  LLM_TIMEOUT_SECONDS=90.0
  ```
- Redeploy/restart the API, verify `/health` and `/engine/variables`, then execute **one** authorized live draft through the UI (never with `--allow-paid-llm`), inspect `spend_ledger` settlement, and verify cold-browser UX. Keep provider keys completely out of `web/`.

### 11. Emergency disable (instant live-AI kill switch)
1. Remove or unset `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, and `GOOGLE_API_KEY` in the host secret manager and restart the API service.
2. Confirm in logs/provider console that no further outbound LLM calls occur; revoke the key at the provider if suspected leaked or over-budget.
3. Verify cached preset runs (`use_cached_preset=True`) are still created with `201`, reach `COMPLETE` after approval and execution, at `$0.00`.
4. List and reconcile any `UNKNOWN_TIMEOUT` rows against provider billing:
   ```sh
   python -m flipcheck_api list-timeouts
   python -m flipcheck_api reconcile-timeout --id <reservation_id> --actual-usd <amount>
   ```
5. **Never** `DELETE` or `TRUNCATE` `spend_ledger`.

### 12. Rollback
1. **API:** redeploy the previous known-good image/deployment matching the previous `<FULL_PUBLIC_COMMIT_SHA>`. Confirm `GIT_SHA` matches the rolled-back build so `/api/source` stays accurate.
2. **Database:** `db/migrations/001_init.sql` enforces append-only/immutability triggers on `run_steps`, `compilations`, `approvals`, and `spend_ledger`. Only apply additive migrations; if an incompatible change occurred, restore from a pre-deploy Postgres snapshot/PITR and reconcile `spend_ledger` against provider invoices. **Never** `DELETE` or `TRUNCATE` `spend_ledger`.
3. **Web:** promote the previous working deployment (note `NEXT_PUBLIC_API_BASE_URL` is baked at build time).
4. **Verify:** rerun the three smoke commands from step 9 (do not rely on `/health` alone).

### 13. Teardown after judging (after `2027-01-09`)
1. Confirm judging has concluded and final submission receipts, sanitized evidence summaries, and logs are archived privately.
2. Revoke LLM API keys in the provider console and remove them from the host secret manager.
3. Export any needed final sanitized `spend_ledger` totals and close out `UNKNOWN_TIMEOUT` rows.
4. Delete or scale down the API service, web service, Postgres database, persistent volumes, custom domains, and any Azure VM/IP/disk/ACR resources.
5. Inspect provider billing dashboards to confirm zero lingering billable resources, and delete any temporary deployment tokens.

---

## Unverified items to confirm in live consoles

The following could **not** be verified without live cloud access or account logins:

- Actual account eligibility, billing-cycle reset date, and remaining credit balance for Railway, Neon, Azure for Students, and Vercel.
- `X-Real-IP` spoofing on Railway: the probe passed on the contest deployment on 2026-12-29. Repeat it after any proxy or hosting change.
- Live cold-start wake latency from Railway to Neon Free and actual active CU-hours / egress during judging.
- Actual `Standard_B2als_v2` regional availability and exact billed disk/IP/egress meters in the entrant's Azure subscription.
- Whether the entrant's legal/hackathon context satisfies Vercel Hobby's non-commercial terms (hosting web on Railway avoids this question).
- Live provider API pricing against `MODEL_PRICING` in `src/flipcheck_api/model_router.py` (always enforce hard provider-side spend caps).
