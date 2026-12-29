import React from "react";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ExecutionFindingsPanel } from "@/components/ExecutionFindingsPanel";
import type { FindingRow, HouseholdSummaryResponse } from "@/lib/types";
import { FINDINGS, INPUT_FIELDS, OUTPUT_VARIABLE, RUN_ID, makeJob, makeRun, makeStep } from "./fixtures";

type PanelProps = React.ComponentProps<typeof ExecutionFindingsPanel>;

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

function expectNoAllClear() {
  expect(screen.queryByText(/nothing needs review/i)).not.toBeInTheDocument();
  expect(screen.queryByText(/Every household pair was consistent/i)).not.toBeInTheDocument();
  expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();
}

describe("honest coverage states (C3 / A3 / interface 5)", () => {
  it("treats an empty generator (0 generated, 0 compared) as inconclusive and keeps coverage visible", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 0,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 0, households_differing: 0 }],
    };

    renderPanel({
      findings: [],
      householdSummary: summary,
      job: makeJob({ progress_done: 0, progress_total: 0, results_count: 0 }),
      steps: [makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 0, cached_hits: 0 } })],
    });

    expectNoAllClear();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/inconclusive/i);
    expect(coverage).toHaveTextContent(/Generated:\s*0/);
    expect(coverage).toHaveTextContent(/Compared:\s*0/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*0/);
    expect(coverage).toHaveTextContent(/0 pairs/i);
  });

  it("treats all rows rejected (G=12, C=0, D=0) as inconclusive with 12 not comparable", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 12,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 0, households_differing: 0 }],
    };

    renderPanel({
      findings: [],
      householdSummary: summary,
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
    expect(coverage).toHaveTextContent(/inconclusive/i);
    expect(coverage).toHaveTextContent(/Generated:\s*12/);
    expect(coverage).toHaveTextContent(/Compared:\s*0/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*12/);
    expect(coverage).toHaveTextContent(/not comparable/i);
    expect(coverage).toHaveTextContent(/12 rejected/i);
    expect(coverage).toHaveTextContent(/0 pairs/i);
  });

  it("treats all unknown expectations (G=20, C=0, D=0) as inconclusive without inventing rejection reasons", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 20,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 0, households_differing: 0 }],
    };

    renderPanel({
      findings: [],
      householdSummary: summary,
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
    expect(coverage).toHaveTextContent(/inconclusive/i);
    expect(coverage).toHaveTextContent(/Generated:\s*20/);
    expect(coverage).toHaveTextContent(/Compared:\s*0/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*20/);
    expect(coverage).toHaveTextContent(/not comparable/i);
    expect(coverage).not.toHaveTextContent(/because the rule gave no expected answer/i);
    expect(coverage).not.toHaveTextContent(/rejected row/i);
  });

  it("shows partial coverage and stays visible when findings are empty (G=12, C=9, D=0)", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 12,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 9, households_differing: 0 }],
    };

    renderPanel({ findings: [], householdSummary: summary });

    expectNoAllClear();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/partial coverage/i);
    expect(coverage).toHaveTextContent(/Generated:\s*12/);
    expect(coverage).toHaveTextContent(/Compared:\s*9/);
    expect(coverage).toHaveTextContent(/Differing:\s*0/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*3/);
    expect(coverage).toHaveTextContent(/0 pairs/i);
    expect(coverage).not.toHaveTextContent(/because the rule gave no expected answer/i);
  });

  it("shows partial failure counts with pairs kept separate from households", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 252,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 240, households_differing: 4 }],
    };
    const needsReviewFinding: FindingRow = {
      ...FINDINGS[0],
      review_label: "NEEDS_REVIEW",
      engine_outputs: { "2.239.23": { left: false, right: false } },
    };

    renderPanel({ findings: [needsReviewFinding], householdSummary: summary });

    expectNoAllClear();
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/partial coverage/i);
    expect(coverage).toHaveTextContent(/Generated:\s*252/);
    expect(coverage).toHaveTextContent(/Compared:\s*240/);
    expect(coverage).toHaveTextContent(/Differing:\s*4/);
    expect(coverage).toHaveTextContent(/Not comparable:\s*12/);
    expect(screen.getByRole("button", { name: "All pairs (1)" })).toBeInTheDocument();
  });

  it("does not double-count rejected_count across retried chunks with duplicate chunk_index", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 12,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 9, households_differing: 0 }],
    };

    renderPanel({
      findings: [],
      householdSummary: summary,
      steps: [
        makeStep({ step_index: 1, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 0 } }),
        makeStep({
          step_index: 2,
          step_type: "ENGINE_CHUNK",
          payload: { chunk_index: 0, evaluated: 9, rejected_count: 3, rejected: [], progress_done: 12, progress_total: 12 },
        }),
        makeStep({
          step_index: 3,
          step_type: "ENGINE_CHUNK",
          payload: { chunk_index: 0, evaluated: 9, rejected_count: 3, rejected: [], progress_done: 12, progress_total: 12 },
        }),
      ],
    });

    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).not.toHaveTextContent(/6 rejected/i);
    expect(coverage).toHaveTextContent(/Not comparable:\s*3/);
  });

  it("shows distinct loading copy while findings or summary are loading", () => {
    const propsWithLoading = {
      findings: [],
      householdSummary: null,
      findingsStatus: "loading" as const,
      householdSummaryStatus: "loading" as const,
    };

    renderPanel(propsWithLoading as Partial<PanelProps>);

    expectNoAllClear();
    expect(screen.getByText(/loading/i)).toBeInTheDocument();
  });

  it("shows findings unavailable with fetch error copy while keeping household summary visible", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 20,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 20, households_differing: 2 }],
    };

    const propsWithError = {
      findings: [],
      householdSummary: summary,
      findingsStatus: "error" as const,
      findingsError: "Server returned 503 <img src=x onerror=alert(1)>",
      householdSummaryStatus: "ready" as const,
    };

    const { container } = renderPanel(propsWithError as Partial<PanelProps>);

    expectNoAllClear();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(/findings could not be loaded/i);
    expect(screen.getByRole("alert")).toHaveTextContent("Server returned 503 <img src=x onerror=alert(1)>");
    const coverage = screen.getByRole("note", { name: "Household counts" });
    expect(coverage).toHaveTextContent(/Generated:\s*20/);
    expect(coverage).toHaveTextContent(/Differing:\s*2/);
  });

  it("shows summary unavailable and never gives an all-clear when summary is missing on COMPLETE", () => {
    renderPanel({
      findings: [],
      householdSummary: null,
      steps: [makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 16, cached_hits: 0 } })],
    });

    expectNoAllClear();
    expect(screen.queryByRole("note", { name: "Household counts" })).not.toBeInTheDocument();
    const unavailable = screen.getByRole("note", { name: "Comparison coverage" });
    expect(unavailable).toHaveTextContent(/summary is unavailable/i);
    expect(unavailable).toHaveTextContent(/16/);
  });

  it("shows explicit summary fetch error copy when summary fetch fails", () => {
    const propsWithSummaryError = {
      findings: [],
      householdSummary: null,
      householdSummaryStatus: "error" as const,
      householdSummaryError: "Network timeout",
    };

    renderPanel(propsWithSummaryError as Partial<PanelProps>);

    expectNoAllClear();
    expect(screen.getByRole("alert")).toHaveTextContent(/household comparison summary could not be loaded/i);
    expect(screen.getByRole("alert")).toHaveTextContent(/Network timeout/);
  });

  it("shows full match only when summary confirms full coverage and zero differing households", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 24,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 24, households_differing: 0 }],
    };

    const { rerender } = renderPanel({ findings: [], householdSummary: summary });

    const coverageEmpty = screen.getByRole("note", { name: "Household counts" });
    expect(coverageEmpty).toHaveTextContent(/full match/i);
    expect(coverageEmpty).toHaveTextContent(/Generated:\s*24/);
    expect(coverageEmpty).toHaveTextContent(/Compared:\s*24/);
    expect(coverageEmpty).toHaveTextContent(/Differing:\s*0/);
    expect(coverageEmpty).toHaveTextContent(/Not comparable:\s*0/);
    expect(coverageEmpty).toHaveTextContent(/0 pairs/i);

    rerender(
      <ExecutionFindingsPanel
        run={makeRun({ status: "COMPLETE", approved_hash: "b".repeat(64) })}
        outputVariable={OUTPUT_VARIABLE}
        inputFields={INPUT_FIELDS}
        job={makeJob()}
        findings={[makeMatchFinding()]}
        steps={[]}
        busy={false}
        errorMsg={null}
        onExecute={async () => {}}
        onRefreshJob={async () => {}}
        onDownloadBundle={async () => null}
        householdSummary={summary}
      />
    );

    const coverageWithPair = screen.getByRole("note", { name: "Household counts" });
    expect(coverageWithPair).toHaveTextContent(/full match/i);
    expect(screen.getByRole("button", { name: "All pairs (1)" })).toBeInTheDocument();
  });

  it("displays R12 39/252 (saved older) vs 0/252 (current) accurately with pairs separate", () => {
    const r12Summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 252,
      versions: [
        { engine_version: "2.239.23", role: "current", households_compared: 252, households_differing: 0 },
        { engine_version: "2.239.12", role: "saved_older", households_compared: 252, households_differing: 39 },
      ],
    };

    renderPanel({ findings: FINDINGS, householdSummary: r12Summary });

    expectNoAllClear();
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
    expect(screen.getByRole("button", { name: "All pairs (1)" })).toBeInTheDocument();
  });

  it("reports an integrity failure when a version has nonzero differing households but no finding rows", () => {
    const summary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 252,
      versions: [
        { engine_version: "2.239.23", role: "current", households_compared: 252, households_differing: 0 },
        { engine_version: "2.239.12", role: "saved_older", households_compared: 252, households_differing: 39 },
      ],
    };

    renderPanel({ findings: [], householdSummary: summary });

    expectNoAllClear();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/integrity failure/i);
    expect(alert).toHaveTextContent(/differing/i);
    expect(alert).toHaveTextContent(/no finding/i);
  });

  it("reports an integrity failure when summary counts violate 0 <= D <= C <= G", () => {
    const badSummary: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 10,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 5, households_differing: 6 }],
    };

    renderPanel({ findings: [], householdSummary: badSummary });

    expectNoAllClear();
    expect(screen.getByRole("alert")).toHaveTextContent(/integrity failure/i);
  });

  it("treats a summary with zero engine versions as inconclusive", () => {
    const emptyVersions: HouseholdSummaryResponse = {
      run_id: RUN_ID,
      households_tested: 0,
      versions: [],
    };

    renderPanel({ findings: [], householdSummary: emptyVersions });

    expectNoAllClear();
    expect(screen.getByRole("note", { name: "Household counts" })).toHaveTextContent(/inconclusive/i);
  });
});
