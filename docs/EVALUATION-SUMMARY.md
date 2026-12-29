# Flipcheck Public Evaluation Summary

> **Headline verdict: No accuracy claim.** On the pre-registered held-out benchmark, the original frozen run ended **INCONCLUSIVE**. On the repaired run (**not pre-registered, not adjudicated**; independent replay re-ran engine evaluation and scoring only, not model calls), the structured-reader arm (`F`) exposed **1 of 12** defects in each of 3 runs (gate required **8 of 12** in at least 2 runs), while a single prompt (`O`) exposed **4, 6, and 7 of 12** (median **6.0**) and the code-only baseline (`N`) exposed **0 of 12**. All **346 candidate flags** remain **unadjudicated** (not confirmed false alarms).

---

## 1. Held-Out Benchmark Design

- **Corpus size:** 24 cases (12 real merged upstream `policyengine-us` defect fixes and 12 cases with no known defect).
- **Only reviewed test fixture shipped:** This public snapshot retains only `experiments/flipcheck-heldout/corpus/public/R16.json` for unit testing. Preset cases `R05` and `R12` load from `data/presets/`; cases `R10` and `R23` are excluded and replaced in unit tests by synthetic fixtures under `tests/fixtures/`. The remaining corpus files, sealed answer key, raw run outputs, and checkpoints are intentionally excluded from this snapshot.
- **Role isolation:** Curator, builder, runner, and adjudicator roles were procedurally separated (not OS-sandboxed).
- **Arms:**
  - `F`: structured reader + automatic repair loop (3 runs).
  - `O`: single-prompt baseline (3 runs).
  - `N`: code-only baseline (1 run).

## 2. Original Frozen Pre-Registered Run: `INCONCLUSIVE`

- **Outcome:** **`INCONCLUSIVE`**.
- **Reason:** Positive controls failed on all 12 defect cases, so scoring stopped before producing `scores.json`.
- **Root cause:** A mechanical fault in the benchmark's engine worker rejected witness input formatting and allowed one household's fields to leak into another household's answer during batched simulations.

## 3. Repaired Run (**Not Pre-Registered, Not Adjudicated**)

After the frozen run ended `INCONCLUSIVE`, the engine worker fault was fixed and evaluation was re-run using the frozen arm checkpoints (no new model calls). An independent replay re-ran engine evaluation and scoring on those same frozen checkpoints and matched all checked figures with 0 mismatches; **it did not re-run the model calls**.

- **Positive controls passing:** `12 / 12`.
- **Dropped rejected households:** `0` across all arms and runs.
- **Blind adjudication:** **Not performed.** All `346` candidate flags are **unadjudicated candidates**, not confirmed false positives.

| Arm | Run | Defects Exposed (`/12`) | Exposed Defect IDs | Defect-Case Abstentions (`/12`) | All-Case Abstentions (`/24`) | Unadjudicated Flagged Rule-Runs | Unadjudicated Flagged Items | Dropped Households |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| **F** (structured reader + repair) | 1 | **1** | `R13` | 11 | 16 | 5 | 48 | 0 |
| **F** | 2 | **1** | `R13` | 11 | 16 | 5 | 48 | 0 |
| **F** | 3 | **1** | `R13` | 11 | 19 | 3 | 22 | 0 |
| **N** (code-only baseline) | 1 | **0** | *(none)* | 2 | 6 | 18 | 124 | 0 |
| **O** (single prompt) | 1 | **4** | `R05, R09, R13, R18` | 1 | 2 | 6 | 59 | 0 |
| **O** | 2 | **6** | `R01, R09, R12, R13, R17, R18` | 0 | 3 | 2 | 15 | 0 |
| **O** | 3 | **7** | `R01, R05, R09, R13, R17, R18, R24` | 1 | 4 | 3 | 30 | 0 |

Total unadjudicated candidate items: `48 + 48 + 22 + 124 + 59 + 15 + 30 = 346`.

### Gate Status (Before Adjudication)

| Gate Criterion | Result | Observed |
| --- | --- | --- |
| 1. `F` exposes `>= 8/12` in at least 2 of 3 runs | **FAIL** | `F = [1, 1, 1]` |
| 2. `F` median `>= N + 4` | **FAIL** | `F_median = 1.0`, `N = 0` |
| 3. `F` median `>= O + 3` (or equal with `>= 3` fewer false flags) | **FAIL** | `F_median = 1.0`, `O_median = 6.0` |
| 4. `F` false flags `0` in run 1 and `<= 1` across 72 rule-runs | **`pending_adjudication`** | 5 flagged rule-runs (run 1), 13 across 3 runs (unadjudicated) |

## 4. Exploratory Post-Hoc Findings (Diagnostic Only)

These observations were recorded after seeing scores and cannot alter the benchmark verdict:

- **Automatic repair loop added zero semantic gain:** Across 51 `F` abstentions (33 defect, 18 clean), `F` issued `39` automatic repair calls and produced `0` semantic rule changes. Flipcheck therefore uses one drafting stage followed by human review, with no automatic repair loop. If the first model fails, a configured fallback can send a second, separately budgeted request.
- **Missing `state_code` flaw:** `118 / 118` flagged `F` households and `97 / 104` flagged `O` households omitted `state_code`, causing the engine to default to California. Flipcheck now requires explicit `state_code` confirmation before approval and execution.

## 5. Presets Are NOT Accuracy Evidence

| Preset | Nature | Counts (Walkthrough Only) |
| --- | --- | --- |
| `R12` | Known, already-fixed historical defect (`PolicyEngine/policyengine-us` PR #11539, `2.239.12` -> `2.239.23`); post-hoc correction written by an AI coding agent during development | `252` households (`39` differ on seeded `2.239.12`, `0` on `2.239.23`) |
| `R05` | Known, already-fixed historical defect (`PolicyEngine/policyengine-us` PR #10654, `2.239.12` -> `2.239.23`); post-hoc correction written by an AI coding agent during development | `20` households (`1` differs on seeded `2.239.12`, `0` on `2.239.23`) |
| `CA_MEDICAID_1619B` | Already reported upstream (`PolicyEngine/policyengine-us#12528`), **not a Flipcheck discovery**; rule and compilation written by an AI coding agent during development, after testing the calculator (not output from the app's drafting model) | `12` households (`2` differ from that rule on `2.239.23`; pairs that include them are labeled `NEEDS_REVIEW`) |

No independent expert has checked these rules.

## 6. What Has Not Been Established

- No accuracy claim on unseen rules.
- No blind adjudication of the `346` candidate flags.
- The benchmark did not measure hosted model latency, billing or how often live drafts are valid. Separately, one hosted draft finished in 29.4 seconds with a recorded cost of $0.053. That is one working example, not a benchmark or a checked invoice.
- No external user study or customer validation.

Public link: <https://github.com/tomiwaaluko/flipcheck/blob/main/docs/EVALUATION-SUMMARY.md>
