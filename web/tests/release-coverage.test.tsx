import React from "react";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ExecutionFindingsPanel } from "@/components/ExecutionFindingsPanel";
import type { FindingRow, HouseholdSummaryResponse, HouseholdVersionSummary } from "@/lib/types";
import { FINDINGS, INPUT_FIELDS, OUTPUT_VARIABLE, RUN_ID, makeJob, makeRun, makeStep } from "./fixtures";

type PanelProps = React.ComponentProps<typeof ExecutionFindingsPanel>;

const currentVersion = (c: number, d: number): HouseholdVersionSummary => ({
  role: "current",
  engine_version: "2.239.23",
  households_compared: c,
  households_differing: d,
});

const olderVersion = (c: number, d: number): HouseholdVersionSummary => ({
  role: "saved_older",
  engine_version: "2.239.12",
  households_compared: c,
  households_differing: d,
});

const makeSummary = (
  households_tested: number,
  versions: HouseholdVersionSummary[],
  run_id = RUN_ID
): HouseholdSummaryResponse => ({
  run_id,
  households_tested,
  versions,
});

function renderPanel(overrides: Partial<PanelProps> = {}) {
  const props: PanelProps = {
    run: makeRun({ status: "COMPLETE", approved_hash: "b".repeat(64) }),
    outputVariable: OUTPUT_VARIABLE,
    inputFields: INPUT_FIELDS,
    job: makeJob(),
    findings: [],
    steps: [],
    busy: false,
    errorMsg: null,
    onExecute: async () => {},
    onRefreshJob: async () => {},
    onDownloadBundle: async () => null,
    ...overrides,
  };
  return { props, ...render(<ExecutionFindingsPanel {...props} />) };
}

function makeMatchFinding(id = "f-match", pairId = "pair-0000"): FindingRow {
  return {
    id,
    pair_id: pairId,
    changed_field: "ms_ccpp_countable_income",
    left_inputs: { ms_ccpp_countable_income: 4336.2, spm_unit_size: 2, state_code: "MS" },
    right_inputs: { ms_ccpp_countable_income: 4337.2, spm_unit_size: 2, state_code: "MS" },
    expected_left: true,
    expected_right: false,
    engine_outputs: {
      "2.239.23": { left: true, right: false },
    },
    review_label: "MATCH",
    data_origin: "LIVE_ENGINE",
    preset_disclosure: null,
    clause_quote: "$52,034.45",
  };
}

function makeCurrentMismatchFinding(overrides: Partial<FindingRow> = {}): FindingRow {
  return {
    ...FINDINGS[0],
    id: "f-current-diff",
    review_label: "NEEDS_REVIEW",
    expected_left: true,
    expected_right: false,
    engine_outputs: {
      "2.239.23": { left: false, right: false },
    },
    ...overrides,
  };
}

function expectNoAllClear() {
  expect(screen.queryByText(/nothing needs review/i)).not.toBeInTheDocument();
  expect(screen.queryByText(/Every household pair was consistent/i)).not.toBeInTheDocument();
  expect(screen.queryByText(/Full match|0 pairs were flagged/i)).not.toBeInTheDocument();
}

function expectNoIntegrityFailure() {
  expect(screen.queryByText(/integrity failure in comparison coverage/i)).not.toBeInTheDocument();
}

describe("honest coverage states (C3 / A3 / interface 5)", () => {
  it("treats an empty generator (0 generated, 0 compared) as inconclusive and keeps coverage visible", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(0, [currentVersion(0, 0)]),
      householdSummaryStatus: "ready",
      job: makeJob({ progress_done: 0, progress_total: 0, results_count: 0 }),
      steps: [makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 0, cached_hits: 0 } })],
    });

    expectNoAllClear();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/0 households were generated/i);
    expect(coverage).toHaveTextContent(/Generated:\s*0/);
    expect(coverage).toHaveTextContent(/Compared:\s*0/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*0/);
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/inconclusive/i);
    expect(coverage).toHaveTextContent(/0 findings/i);
  });

  it("treats all rows rejected (G=12, C=0, D=0) as inconclusive with 12 not comparable", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(12, [currentVersion(0, 0)]),
      householdSummaryStatus: "ready",
      steps: [
        makeStep({ step_index: 1, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 0 } }),
        makeStep({
          step_index: 2,
          step_type: "ENGINE_CHUNK",
          payload: {
            chunk_index: 0,
            evaluated: 0,
            rejected_count: 12,
            rejected: [{ household_id: "h-0", error: "ValueError: unsupported state" }],
            progress_done: 12,
            progress_total: 12,
          },
        }),
      ],
    });

    expectNoAllClear();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/12 households were generated/i);
    expect(coverage).toHaveTextContent(/Generated:\s*12/);
    expect(coverage).toHaveTextContent(/Compared:\s*0/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*12/);
    expect(coverage).toHaveTextContent(/12 rejected/i);
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/inconclusive/i);
  });

  it("treats all unknown expectations (G=20, C=0, D=0) as inconclusive without inventing rejection reasons", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(0, 0)]),
      householdSummaryStatus: "ready",
      steps: [
        makeStep({ step_index: 1, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 20, cached_hits: 0 } }),
        makeStep({
          step_index: 2,
          step_type: "ENGINE_CHUNK",
          payload: { chunk_index: 0, evaluated: 20, rejected_count: 0, rejected: [], progress_done: 20, progress_total: 20 },
        }),
      ],
    });

    expectNoAllClear();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/Generated:\s*20/);
    expect(coverage).toHaveTextContent(/Compared:\s*0/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*20/);
    expect(coverage).not.toHaveTextContent(/because the rule gave no expected answer/i);
    expect(coverage).not.toHaveTextContent(/rejected row/i);
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/inconclusive/i);
  });

  it("shows partial coverage and stays visible when findings are empty (G=12, C=9, D=0)", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(12, [currentVersion(9, 0)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/partial coverage/i);
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/Generated:\s*12/);
    expect(coverage).toHaveTextContent(/Compared:\s*9/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*3/);
    expect(coverage).not.toHaveTextContent(/because the rule gave no expected answer/i);
  });

  it("shows partial failure counts with findings kept separate from households", () => {
    renderPanel({
      findings: [makeCurrentMismatchFinding()],
      findingsStatus: "ready",
      householdSummary: makeSummary(252, [currentVersion(240, 4)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/partial coverage/i);
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/Generated:\s*252/);
    expect(coverage).toHaveTextContent(/Compared:\s*240/);
    expect(coverage).toHaveTextContent(/Differing:\s*4/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*12/);
    expect(coverage).toHaveTextContent(/pairs? .*single-household/i);
  });

  it("suppresses rejected totals across retried chunks even when visible chunk indices differ", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(17, 0)]),
      householdSummaryStatus: "ready",
      steps: [
        makeStep({ step_index: 1, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 20 } }),
        makeStep({ step_index: 2, step_type: "ENGINE_CHUNK", payload: { chunk_index: 2, rejected_count: 2 } }),
        makeStep({ step_index: 3, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 20 } }),
        makeStep({ step_index: 4, step_type: "ENGINE_CHUNK", payload: { chunk_index: 0, rejected_count: 3 } }),
      ],
    });

    expect(screen.queryByText(/steps recorded .* rejected/i)).not.toBeInTheDocument();
    expect(screen.getByRole("note", { name: "Household counts" })).toHaveTextContent(/Not comparable:\s*3/);
  });

  it("does not double-count rejected_count when a chunk_index repeats", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(12, [currentVersion(9, 0)]),
      householdSummaryStatus: "ready",
      steps: [
        makeStep({ step_index: 1, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 0 } }),
        makeStep({ step_index: 2, step_type: "ENGINE_CHUNK", payload: { chunk_index: 0, evaluated: 9, rejected_count: 3 } }),
        makeStep({ step_index: 3, step_type: "ENGINE_CHUNK", payload: { chunk_index: 0, evaluated: 9, rejected_count: 3 } }),
      ],
    });

    expect(screen.queryByText(/6 rejected/i)).not.toBeInTheDocument();
    expect(screen.getByRole("note", { name: "Household counts" })).toHaveTextContent(/Not comparable:\s*3/);
  });

  it("shows distinct loading copy while findings or summary are loading", () => {
    renderPanel({
      findings: [],
      householdSummary: null,
      findingsStatus: "loading",
      householdSummaryStatus: "loading",
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    const status = screen.getByRole("status", { name: "Coverage status" });
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toHaveTextContent(/loading comparison findings and household coverage summary/i);
  });

  it("shows findings unavailable with fetch error copy while keeping household summary visible", () => {
    const { container } = renderPanel({
      findings: [],
      findingsStatus: "error",
      findingsError: "Server returned 503 <img src=x onerror=alert(1)>",
      householdSummary: makeSummary(20, [currentVersion(20, 2)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(/findings could not be loaded/i);
    expect(screen.getByRole("alert")).toHaveTextContent("Server returned 503 <img src=x onerror=alert(1)>");
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/Generated:\s*20/);
    expect(coverage).toHaveTextContent(/Differing:\s*2/);
  });

  it("shows summary unavailable and never implies missing findings were returned when summary is absent", () => {
    renderPanel({
      findings: [],
      householdSummary: null,
      steps: [makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 16, cached_hits: 0 } })],
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    expect(screen.queryByRole("note", { name: "Household counts" })).not.toBeInTheDocument();
    expect(screen.queryByText(/0 pairs were returned/i)).not.toBeInTheDocument();
  });

  it("shows summary unavailable when summaryStatus is ready with null summary and findings are ready", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: null,
      householdSummaryStatus: "ready",
      steps: [makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 16, cached_hits: 0 } })],
    });

    expectNoAllClear();
    const unavailable = screen.getByRole("note", { name: "Comparison coverage" });
    expect(unavailable).toHaveTextContent(/summary is unavailable/i);
    expect(unavailable).toHaveTextContent(/16/);
  });

  it("shows explicit summary fetch error copy when summary fetch fails", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: null,
      householdSummaryStatus: "error",
      householdSummaryError: "Network timeout",
    });

    expectNoAllClear();
    expect(screen.getByRole("alert")).toHaveTextContent(/household comparison summary could not be loaded/i);
    expect(screen.getByRole("alert")).toHaveTextContent(/Network timeout/);
  });

  it("shows a plain explanation for EVIDENCE_UNVERIFIABLE (404 or 409) and never treats it as a match", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: null,
      householdSummaryStatus: "error",
      householdSummaryError: "Evidence cannot be verified against saved results. [NOT_FOUND]",
      householdSummaryErrorReason: "EVIDENCE_UNVERIFIABLE",
    });

    expectNoAllClear();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/EVIDENCE_UNVERIFIABLE/);
    expect(alert).toHaveTextContent(/could not be verified/i);
    expect(alert).not.toHaveTextContent(/409/);
  });

  it("shows full match only when both requests are explicitly ready with full coverage and zero differing", () => {
    const summary = makeSummary(24, [currentVersion(24, 0)]);
    const { rerender } = renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: summary,
      householdSummaryStatus: "ready",
    });

    const status = screen.getByRole("status", { name: "Coverage status" });
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toHaveTextContent(/full match/i);
    const coverageEmpty = screen.getByRole("note", { name: "Household counts" });
    expect(coverageEmpty).toHaveTextContent(/24 households were generated/i);
    expect(coverageEmpty).toHaveTextContent(/Generated:\s*24/);
    expect(coverageEmpty).toHaveTextContent(/Compared:\s*24/);
    expect(coverageEmpty).toHaveTextContent(/Differing:\s*0/);
    expect(coverageEmpty).toHaveTextContent(/Not comparable:\s*0/);

    rerender(
      <ExecutionFindingsPanel
        run={makeRun({ status: "COMPLETE", approved_hash: "b".repeat(64) })}
        outputVariable={OUTPUT_VARIABLE}
        inputFields={INPUT_FIELDS}
        job={makeJob()}
        findings={[makeMatchFinding()]}
        findingsStatus="ready"
        steps={[]}
        busy={false}
        errorMsg={null}
        onExecute={async () => {}}
        onRefreshJob={async () => {}}
        onDownloadBundle={async () => null}
        householdSummary={summary}
        householdSummaryStatus="ready"
      />
    );

    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/full match/i);
    expect(screen.getByRole("button", { name: "All findings (1)" })).toBeInTheDocument();
  });

  it("displays R12 39/252 (saved older) vs 0/252 (current) accurately with findings separate", () => {
    renderPanel({
      findings: FINDINGS,
      findingsStatus: "ready",
      householdSummary: makeSummary(252, [currentVersion(252, 0), olderVersion(252, 39)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    const items = within(coverage).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent(/2\.239\.23/);
    expect(items[0]).toHaveTextContent(/Generated:\s*252/);
    expect(items[0]).toHaveTextContent(/Compared:\s*252/);
    expect(items[0]).toHaveTextContent(/Differing:\s*0/);
    expect(items[0]).toHaveTextContent(/Not comparable:\s*0/);
    expect(items[1]).toHaveTextContent(/2\.239\.12/);
    expect(items[1]).toHaveTextContent(/Generated:\s*252/);
    expect(items[1]).toHaveTextContent(/Compared:\s*252/);
    expect(items[1]).toHaveTextContent(/Differing:\s*39/);
    expect(items[1]).toHaveTextContent(/Not comparable:\s*0/);
  });

  it("reports an integrity failure when the current version differs with no inspectable finding", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(252, [currentVersion(252, 3)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/integrity failure in comparison coverage/i);
    expect(alert).toHaveTextContent(/2\.239\.23/);
  });

  it("reports an integrity failure when a match row exists for current but no finding differs on current", () => {
    renderPanel({
      findings: [makeMatchFinding()],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 2)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(screen.getByRole("alert")).toHaveTextContent(/integrity failure in comparison coverage/i);
  });

  it("treats older-only mismatch without an inspectable finding as a plain evidence gap, not integrity failure", () => {
    renderPanel({
      findings: [makeMatchFinding()],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 0), olderVersion(20, 1)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    expect(screen.getByText(/no .*findings? .*older|no .*older.*findings?/i)).toBeInTheDocument();
  });

  it("does not imply an older-only mismatch has a current finding when every current output was rejected", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(0, 0), olderVersion(20, 1)]),
      householdSummaryStatus: "ready",
    });

    expectNoIntegrityFailure();
    expectNoAllClear();
    expect(screen.getByText(/no .*findings? .*older|no .*older.*findings?/i)).toBeInTheDocument();
  });

  it("can show a CA-like current-only mismatch with a single-household finding", () => {
    const singleton = makeCurrentMismatchFinding({
      changed_field: "(single)",
      right_inputs: FINDINGS[0].left_inputs,
      expected_left: true,
      expected_right: true,
      engine_outputs: { "2.239.23": { left: false, right: false } },
    });

    renderPanel({
      findings: [singleton],
      findingsStatus: "ready",
      householdSummary: makeSummary(12, [currentVersion(12, 2)]),
      householdSummaryStatus: "ready",
    });

    expect(screen.getByText("2 of 12 households")).toBeInTheDocument();
    expect(screen.getByRole("note", { name: "Household counts" })).toHaveTextContent(/single-household/i);
    expectNoIntegrityFailure();
    expectNoAllClear();
  });

  it("shows both R05 household denominators independently of finding count", () => {
    renderPanel({
      findings: FINDINGS,
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 0), olderVersion(20, 1)]),
      householdSummaryStatus: "ready",
    });

    expect(screen.getByText("0 of 20 households")).toBeInTheDocument();
    expect(screen.getByText("1 of 20 households")).toBeInTheDocument();
    expectNoIntegrityFailure();
    expectNoAllClear();
  });

  it("reports an integrity failure when summary counts violate 0 <= D <= C <= G", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(10, [currentVersion(5, 6)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(screen.getByRole("alert")).toHaveTextContent(/integrity failure/i);
  });

  it("treats a summary with zero engine versions as inconclusive", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(0, []),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/inconclusive/i);
  });

  it("does not give an all-clear for a summary without the current engine", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [olderVersion(20, 0)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(screen.getByRole("alert")).toHaveTextContent(/current engine version/i);
  });

  it("does not give an all-clear if the API omits a requested older engine comparison", () => {
    renderPanel({
      findings: [makeMatchFinding()],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 0)]),
      householdSummaryStatus: "ready",
      steps: [
        makeStep({
          step_type: "APPROVAL_GATE",
          payload: { action: "execute_queued", include_seeded_historical: true },
        }),
      ],
    });

    expectNoAllClear();
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/older .*comparison is missing/i);
  });

  it("never requires an older engine version for a current-only run", () => {
    renderPanel({
      findings: [makeMatchFinding()],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 0)]),
      householdSummaryStatus: "ready",
      steps: [
        makeStep({
          step_type: "APPROVAL_GATE",
          payload: { action: "execute_queued", include_seeded_historical: false },
        }),
      ],
    });

    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/full match/i);
  });

  it("rejects a summary whose run_id differs from the displayed run", () => {
    renderPanel({
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 0)], "other-run"),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expect(screen.queryByRole("note", { name: "Household counts" })).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/different run|run_id/i);
  });

  it("does not give an all-clear with idle findings or omitted summary status", () => {
    renderPanel({
      findings: [],
      findingsStatus: "idle",
      householdSummary: makeSummary(20, [currentVersion(20, 0)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/unconfirmed/i);
  });

  it("does not call missing yet-unconfirmed findings an integrity failure", () => {
    renderPanel({
      findings: [],
      householdSummary: makeSummary(12, [currentVersion(12, 2)]),
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/unconfirmed/i);
  });

  it("never gives an all-clear on a noncomplete run, even with a ready summary", () => {
    renderPanel({
      run: makeRun({ status: "RUNNING_ENGINE" }),
      findings: [],
      findingsStatus: "ready",
      householdSummary: makeSummary(20, [currentVersion(20, 0)]),
      householdSummaryStatus: "ready",
    });

    expectNoAllClear();
    expectNoIntegrityFailure();
  });
});
