# Flipcheck

Flipcheck checks benefit-calculation software against the written policy it is supposed to follow, and gives the reviewer a reproducible example when the two disagree.

An AI model drafts a rule and quotes the policy text it relied on. A person checks and approves that rule. Once the person clicks **Run the tests**, the app works on its own: it builds test households, runs the real PolicyEngine calculator as its tool, resumes if it is interrupted, compares the answers and packages the evidence for download. The model itself has no tools and does nothing after drafting.

## One example

Some people with disabilities work and stop receiving Supplemental Security Income (SSI) cash, but keep a protected status under section 1619(b). A federal Medicaid rule, [42 CFR 435.120](https://www.govinfo.gov/content/pkg/CFR-2025-title42-vol4/xhtml/CFR-2025-title42-vol4-sec435-120.html), includes people "in section 1619(b) status" in the group that counts as receiving SSI.

Take two test people in California in June 2025 who differ by that one fact:

| | Person A | Person B |
| --- | --- | --- |
| Monthly SSI cash | $0 | $0 |
| Marked as receiving SSI | No | No |
| **Section 1619(b) status** | **No** | **Yes** |
| Approved rule: counts as an SSI recipient for Medicaid? | No | **Yes** |
| PolicyEngine 2.239.23: counts as an SSI recipient for Medicaid? | No | **No** |

- **What is tested:** an internal Medicaid classification. It is not cash, and it does not decide whether anyone is eligible.
- **Who wrote the rule:** an AI coding agent, during development, after testing the calculator. The app's drafting model did not write it, and no independent expert has checked it.

The approved rule says the answer should flip. The calculator's answer does not. A reviewer can download the evidence and hand it to a maintainer. This gap was reported upstream before us as [PolicyEngine issue #12528](https://github.com/PolicyEngine/policyengine-us/issues/12528), which was open when checked on 2026-12-29.

## Links

- Try it: https://flipcheck-web.up.railway.app
- Video: https://youtu.be/ro50pgx9C2w
- Source: https://github.com/tomiwaaluko/flipcheck
- API reference: https://flipcheck-api.up.railway.app/docs
- Evaluation: [summary in this repository](docs/EVALUATION-SUMMARY.md)

**Status on 2026-12-29:** the public deployment on Railway passed its smoke checks on all three saved examples. On 2026-12-29 the deployed app made its first successful live model draft (Claude Sonnet 5.6, 29 seconds, $0.053 recorded from reported token counts). An earlier attempt was cut off by a 2,500-token output limit, which was then raised to 8,000. This shows that the drafting step runs; it is not an accuracy result.

## Two-minute tour

No account or model key is needed.

1. Open the app and find the example `CA_MEDICAID_1619B`.
2. Click **View saved walkthrough (no new model cost)**.
3. Read the quoted regulation beside the rule. Check that the state is `CA`.
4. Click **Preview approval fingerprint**, then **Approve and lock this rule**.
5. Click **Run the tests**. PolicyEngine evaluates each household, or the app reuses a stored result from an earlier run.
6. Look at the first row of the results, `pair-0000`. It is the example above. In the full example, 2 of 12 test households differ from the approved rule.
7. Click **Download evidence package (.zip)**.

The other two examples show defects that PolicyEngine has already fixed:

| Example | What it checks | Older version 2.239.12 | Current version 2.239.23 | Upstream fix |
| --- | --- | --- | --- | --- |
| `R12` | Mississippi child care income limit | 39 of 252 households differ | 0 of 252 | [#11539](https://github.com/PolicyEngine/policyengine-us/pull/11539) |
| `R05` | New Jersey property tax credit | 1 of 20 differs | 0 of 20 | [#10654](https://github.com/PolicyEngine/policyengine-us/pull/10654) |

Their first drafts are saved model output. The counts use suggested corrections that an AI coding agent wrote during development, after testing the calculator. They are not accuracy results. To reproduce them, load and save the suggested correction before approving.

## How it works

1. **Draft.** The reviewer pastes a policy excerpt with its official link and chooses a state, a period and the value to check. The model drafts a rule with quotes. If the first model fails, a configured fallback can send a second, separately budgeted request.
2. **Check.** Code confirms that each quote appears in the pasted excerpt and that the rule uses only allowed operations. This does not prove that the excerpt came from the link or that the quote supports the rule.
3. **Approve.** A person edits the rule if needed, answers open questions and approves it. Nothing is tested before this.
4. **Test.** The app builds households, giving priority to pairs that differ by one fact, and runs PolicyEngine on them. It reports how many cases it could compare. It does not guarantee a pair on both sides of every cutoff.
5. **Hand over.** Disagreements are marked "needs review", which is not proof of a bug. The app exports a package only when it can verify the run's recorded results.

## Architecture

```mermaid
flowchart LR
    UI["Web app (Next.js)"] -->|"REST and live progress"| API["API and worker (FastAPI)"]
    API -->|"one drafting stage, budget checked first"| LLM["AI model"]
    API -->|"check rule, build households, compare"| CORE["Rule checker and test builder (plain Python)"]
    API -->|"approved rules only"| ENG["PolicyEngine 2.239.23"]
    API <-->|"runs, approvals, results, spend"| DB[("PostgreSQL")]
```

The web app is in `web/` and the Python code is in `src/`. Run states, limits, endpoints and database guards are in the [design document](docs/LLD.md).

## Why the controls matter

| What could go wrong | What Flipcheck does |
| --- | --- |
| The rule changes after someone approves it | Approval is tied to a SHA-256 fingerprint of the rule, source text, state and period. Any saved edit clears it, and the server refuses the old fingerprint. |
| A test silently uses the wrong state | A custom check must name a state, and every test household carries the approved one. |
| Nothing could be compared, but the result looks clean | Zero comparisons is reported as inconclusive. |
| A saved example quietly turns into a paid call | A saved example never falls back to a live model. If it no longer matches, the app says so and asks before starting a paid draft. |
| Model spending runs away | Before each request, the app checks that its estimated cost fits the remaining budget: $0.25 per run, $1.50 per day, $10 in total. A fallback needs its own reservation. If a provider does not report usage, the estimate still counts. This is a check on estimates, not a guaranteed bill limit. Long excerpts or many facts can exceed the draft budget even when they pass the form's size checks. Use a shorter excerpt and fewer facts, or a saved example. |
| The server stops partway through | Stored results are kept and not repeated. Work in flight when it stops can be repeated. |

We tested the last case on 2026-12-29 with the real calculator. A run killed at 80 of 252 households finished all 252 on its second attempt, with no duplicate findings. Resuming took about 30 seconds on a quiet local machine and 55 seconds once under load.

Threats, controls and remaining risks are in the [security notes](docs/SECURITY.md).

## Evaluation result

Flipcheck makes no accuracy claim. We tested whether our structured reader could find known PolicyEngine defects without a person, and it did poorly.

- The first test, locked in advance, was **inconclusive** because of a fault in our test harness.
- We repaired the harness and reran the scoring on the same model answers. This rerun was not pre-registered or independently judged.

| Method | Known defects exposed, out of 12 |
| --- | --- |
| Our structured reader, three runs | 1, 1, 1 |
| A single prompt, three runs | 4, 6, 7 |
| Code alone, one run | 0 |

That is why a person approves every rule. The [evaluation summary](docs/EVALUATION-SUMMARY.md) has the method, the unreviewed flags and the full results.

## Limits

- A match means the calculator agreed with the approved rule on the households compared. It does not show that the rule reads the law correctly.
- Each test household is simulated as one person, even when household size is one of the facts. Only the facts the reviewer selects are tested.
- There are no accounts, and anyone with a run's link can open it, edit it and approve it. Use public policy text and made-up households only.
- One worker runs one simulation at a time. Request limits are held in memory and reset on restart.
- We have not measured time saved or tested with customers.

## Setup

You need Docker, Node.js and Git. The API container needs about 2 GB of memory. Commands are for a POSIX shell, such as Git Bash on Windows.

```sh
git clone https://github.com/tomiwaaluko/flipcheck flipcheck
cd flipcheck

# 1. Database
docker network create flipcheck-net
docker run -d --name flipcheck-pg --network flipcheck-net -p 127.0.0.1:5432:5432 \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=flipcheck postgres:17-alpine
until docker exec flipcheck-pg pg_isready -h 127.0.0.1 -U postgres -d flipcheck; do sleep 1; done

# 2. API and PolicyEngine
docker build --build-arg GIT_SHA=$(git rev-parse --short HEAD) -t flipcheck-api .
docker run -d --name flipcheck-api --network flipcheck-net -p 127.0.0.1:8000:8000 \
  -e DATABASE_URL=postgresql://postgres:postgres@flipcheck-pg:5432/flipcheck \
  -e RUN_MIGRATIONS=1 \
  -e SEED_HISTORICAL_CACHE=1 \
  -e FLIPCHECK_CLIENT_IP_SOURCE=direct \
  -e CORS_ORIGINS=http://localhost:3000 \
  flipcheck-api
until curl -fsS http://localhost:8000/health; do sleep 2; done

# 3. Web app
cd web
npm ci
NEXT_PUBLIC_API_BASE_URL=http://localhost:8000 npm run dev
```

Open http://localhost:3000. The calculator usually needs about 30 seconds to load after the API starts, and took up to 77 seconds on a cold start in our tests. `/health` can answer before it is ready.

Saved examples work without a model key. To draft your own rule, pass one provider key to the API container (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY`) along with the matching `LLM_*` settings from [`.env.example`](.env.example). The default provider is Anthropic. Hosting instructions are in the [deployment guide](docs/DEPLOY.md).

## Tests

Python 3.12 or later, from the repository root. Tests that depend on PostgreSQL or PolicyEngine are skipped when those are missing.

```sh
python -m pip install "pydantic==2.12.5" "fastapi==0.135.1" uvicorn "psycopg[binary]" httpx pytest pytest-asyncio asyncpg
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p pytest_asyncio.plugin -q tests/core tests/test_contracts.py tests/test_upstream_versions.py tests/export tests/engine
```

Web app:

```sh
cd web
npm ci --prefer-offline --ignore-scripts
npm test
npx next typegen
npx tsc --noEmit
```

To run the database tests as well, set `TEST_DATABASE_URL` to a local PostgreSQL database and run `pytest --ignore=tests/e2e`. To check a downloaded evidence package, unzip it and run `pytest -q test_flipcheck_bundle.py` inside it. That checks the package against itself; it does not re-run PolicyEngine.

## Licence and credits

Flipcheck's own code is licensed under AGPL-3.0-only.

Flipcheck runs PolicyEngine's calculator, which has its own licence:

| Package | Licence stated by the project |
| --- | --- |
| `policyengine-us` 2.239.23 | AGPL-3.0-only |
| `policyengine-core` 3.49.42 | AGPL-3.0-only |
| `policyengine-us` 2.239.12 (source of the saved older results) | AGPL-3.0, without saying "only" or "or later" |

[`LICENSE`](LICENSE) holds the AGPL version 3 text. [`ACKNOWLEDGMENTS.md`](ACKNOWLEDGMENTS.md) credits third-party packages and the [tools, models, voice, footage, music and fonts used in the demo video and thumbnails](ACKNOWLEDGMENTS.md#demo-video-and-thumbnails), and the [notices map](docs/release/NOTICES-MAP.md) gives the evidence for each PolicyEngine licence. Every API response points to `/api/source`, which lists the exact upstream versions.

The calculator is the work of [PolicyEngine](https://github.com/PolicyEngine/policyengine-us). Flipcheck is a separate project.

AI coding agents wrote the example rules and most of the code, tests and documentation under the entrant's direction. They are separate from the drafting model inside the app.

[See how Flipcheck was built](https://github.com/tomiwaaluko/flipcheck/commits/development-history/) in a separate, filtered history of the application and its tests, with the original commit dates. Some source notes in `data/presets/` name experiment files that are not included on the `main` branch.
