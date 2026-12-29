import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FlipcheckWorkspace } from "@/components/FlipcheckWorkspace";
import type { ExportBundle, FindingRow, HouseholdSummaryResponse, PresetExtrasResponse } from "@/lib/types";
import {
  COMPILATION_ID,
  INPUT_FIELDS,
  OUTPUT_VARIABLE,
  REQUEST,
  RUN_ID,
  SOURCES,
  makeCompilation,
  makeJob,
  makeRun,
  makeStep,
} from "./fixtures";

const api = vi.hoisted(() => ({
  getSourceOffer: vi.fn(),
  listPresets: vi.fn(),
  getEngineVariables: vi.fn(),
  createRun: vi.fn(),
  getRun: vi.fn(),
  getCompilation: vi.fn(),
  createRevision: vi.fn(),
  previewApproval: vi.fn(),
  approveRun: vi.fn(),
  getApproval: vi.fn(),
  executeRun: vi.fn(),
  getJob: vi.fn(),
  getFindings: vi.fn(),
  exportBundle: vi.fn(),
  exportZip: vi.fn(),
  getHouseholdSummary: vi.fn(),
  getPresetExtras: vi.fn(),
}));
const subscribeRunEvents = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, flipcheckApi: api, subscribeRunEvents };
});

import { ApiClientError } from "@/lib/api";

const APPROVED_HASH = "a".repeat(64);
const OTHER_RUN_ID = "99999999-9999-4999-8999-999999999999";

const TARGET: ExportBundle["target"] = {
  schema_version: "test",
  compilation_id: COMPILATION_ID,
  clauses: makeCompilation().clauses,
  rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
  open_questions: [],
  context_defaults: { state_code: "MS" },
  output_variable: OUTPUT_VARIABLE,
  input_fields: INPUT_FIELDS,
  rule_text: REQUEST.rule_text,
  sources: SOURCES,
  period: "2026-10",
  jurisdiction: "MS",
};

const DECIDED_COMPILATION = makeCompilation({
  rule: TARGET.rule,
  open_questions: [],
  checker_warnings: [],
});

const EXTRAS: PresetExtrasResponse = {
  case_id: "R12",
  disclosure: "Synthetic test disclosure for loader tests.",
  has_saved_older_results: false,
  older_engine_version: null,
  suggested_revision: null,
};

const MATCH_FINDING: FindingRow = {
  id: "f-match",
  pair_id: "pair-0000",
  changed_field: "ms_ccpp_countable_income",
  left_inputs: { ms_ccpp_countable_income: 4336.2, spm_unit_size: 2, state_code: "MS" },
  right_inputs: { ms_ccpp_countable_income: 4337.2, spm_unit_size: 2, state_code: "MS" },
  expected_left: true,
  expected_right: false,
  engine_outputs: { "2.239.23": { left: true, right: false } },
  review_label: "MATCH",
  data_origin: "LIVE_ENGINE",
  preset_disclosure: null,
  clause_quote: "$52,034.45",
};

function makeCleanSummary(runId = RUN_ID, count = 24): HouseholdSummaryResponse {
  return {
    run_id: runId,
    households_tested: count,
    versions: [{ engine_version: "2.239.23", role: "current", households_compared: count, households_differing: 0 }],
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function openUrl(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

beforeEach(() => {
  window.localStorage.clear();
  openUrl("");
  for (const mock of Object.values(api)) mock.mockReset();
  subscribeRunEvents.mockReset();
  subscribeRunEvents.mockReturnValue(() => {});
  api.getSourceOffer.mockRejectedValue(new Error("not needed"));
  api.listPresets.mockResolvedValue([{ case_id: "R12", title: "R12: Example", disclosure: null, request: REQUEST }]);
  api.getEngineVariables.mockResolvedValue({ engine_version: "2.239.23", output_variables: [], input_fields: [] });
  api.getPresetExtras.mockResolvedValue(EXTRAS);
  api.getCompilation.mockResolvedValue(DECIDED_COMPILATION);
  api.getApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: TARGET });
  api.previewApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: TARGET });
  api.getJob.mockResolvedValue(makeJob({ status: "COMPLETE", progress_done: 24, progress_total: 24 }));
  api.getFindings.mockResolvedValue([]);
  api.getHouseholdSummary.mockResolvedValue(makeCleanSummary());
});

afterEach(() => {
  window.localStorage.clear();
  openUrl("");
});

describe("shared completion loader (node D wiring)", () => {
  it("loads findings and summary when polling transitions to COMPLETE and survives effect cleanup", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const findingsDef = deferred<FindingRow[]>();
      const summaryDef = deferred<HouseholdSummaryResponse>();

      openUrl(`?run=${RUN_ID}`);
      api.getRun
        .mockResolvedValueOnce(makeRun({ status: "RUNNING_ENGINE", approved_hash: APPROVED_HASH }))
        .mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
      api.getJob
        .mockResolvedValueOnce(makeJob({ status: "LEASED", progress_done: 12, progress_total: 24 }))
        .mockResolvedValue(makeJob({ status: "COMPLETE", progress_done: 24, progress_total: 24 }));
      api.getFindings.mockReturnValueOnce(findingsDef.promise);
      api.getHouseholdSummary.mockReturnValueOnce(summaryDef.promise);

      render(<FlipcheckWorkspace />);
      expect(await screen.findByRole("button", { name: /Tests running/ })).toBeDisabled();

      // Advance past the 1200ms poll tick so run transitions RUNNING_ENGINE -> COMPLETE
      // and the polling effect cleans up while findings/summary are still in flight.
      await vi.advanceTimersByTimeAsync(1300);
      expect(await screen.findByRole("button", { name: /Tests complete/ })).toBeDisabled();
      expect(api.getFindings).toHaveBeenCalledTimes(1);
      expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
      expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();

      await act(async () => {
        findingsDef.resolve([MATCH_FINDING]);
        summaryDef.resolve(makeCleanSummary(RUN_ID, 24));
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(await screen.findByText("pair-0000")).toBeInTheDocument();
      expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/full match/i);
      expect(api.getFindings).toHaveBeenCalledTimes(1);
      expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the run on screen when restore gets a findings 500 and still displays the summary", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockRejectedValueOnce(new ApiClientError(500, "INTERNAL_ERROR", "Findings DB exploded"));
    api.getHouseholdSummary.mockResolvedValueOnce(makeCleanSummary(RUN_ID, 24));

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.queryByText("Your check could not be loaded")).not.toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent(/findings could not be loaded/i);
    expect(screen.getByRole("alert")).toHaveTextContent(/Findings DB exploded/);
    expect(screen.getByRole("note", { name: "Household counts" })).toHaveTextContent(/24 households were generated/i);
    expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();
  });

  it("drops stale completion results when switching runs while a load is pending", async () => {
    const oldFindings = deferred<FindingRow[]>();
    const oldSummary = deferred<HouseholdSummaryResponse>();

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockImplementation(async (id: string) =>
      makeRun({ id, status: "COMPLETE", approved_hash: APPROVED_HASH })
    );
    api.getFindings
      .mockReturnValueOnce(oldFindings.promise)
      .mockResolvedValueOnce([]);
    api.getHouseholdSummary
      .mockReturnValueOnce(oldSummary.promise)
      .mockResolvedValueOnce(makeCleanSummary(OTHER_RUN_ID, 8));

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(api.getFindings).toHaveBeenCalledWith(RUN_ID);

    // Switch away to start over (simulates leaving the pending run before it resolves).
    fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/ }));
    expect(await screen.findByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();

    // Start a new check for OTHER_RUN_ID.
    api.createRun.mockResolvedValueOnce(makeRun({ id: OTHER_RUN_ID, status: "COMPLETE", approved_hash: APPROVED_HASH }));
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/ }));
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();

    // Resolve the old run's in-flight responses — must NOT overwrite the new run.
    await act(async () => {
      oldFindings.resolve([{ ...MATCH_FINDING, pair_id: "stale-pair" }]);
      oldSummary.resolve(makeCleanSummary(RUN_ID, 999));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByText("stale-pair")).not.toBeInTheDocument();
    expect(screen.queryByText(/999 households were generated/i)).not.toBeInTheDocument();
  });

  it("shows summary 404 EVIDENCE_UNVERIFIABLE as unverifiable explanation, never as an empty match", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockResolvedValue([]);
    api.getHouseholdSummary.mockRejectedValueOnce(
      new ApiClientError(404, "NOT_FOUND", "Cannot verify evidence.", { reason: "EVIDENCE_UNVERIFIABLE" })
    );

    render(<FlipcheckWorkspace />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/EVIDENCE_UNVERIFIABLE/);
    expect(alert).toHaveTextContent(/could not be verified/i);
    expect(alert).not.toHaveTextContent(/409/);
    expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();
  });

  it("shows summary 409 EVIDENCE_UNVERIFIABLE as unverifiable explanation, never as an empty match", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockResolvedValue([]);
    api.getHouseholdSummary.mockRejectedValueOnce(
      new ApiClientError(409, "CONFLICT", "Cannot verify evidence.", { reason: "EVIDENCE_UNVERIFIABLE" })
    );

    render(<FlipcheckWorkspace />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/EVIDENCE_UNVERIFIABLE/);
    expect(alert).toHaveTextContent(/could not be verified/i);
    expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();
  });

  it("shows summary 404 as unavailable, never as an empty match", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockResolvedValue([]);
    api.getHouseholdSummary.mockRejectedValueOnce(new ApiClientError(404, "NOT_FOUND", "Summary missing."));

    render(<FlipcheckWorkspace />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/household comparison summary could not be loaded/i);
    expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();
  });

  it("retries after a summary failure when the user clicks Refresh progress and succeeds", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockResolvedValue([]);
    api.getHouseholdSummary
      .mockRejectedValueOnce(new ApiClientError(503, "INTERNAL_ERROR", "Temporary outage"))
      .mockResolvedValueOnce(makeCleanSummary(RUN_ID, 24));

    render(<FlipcheckWorkspace />);

    expect(await screen.findByRole("alert")).toHaveTextContent(/Temporary outage/);
    expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /Refresh progress/ }));

    expect(await screen.findByRole("status", { name: "Coverage status" })).toHaveTextContent(/full match/i);
    expect(screen.queryByText(/Temporary outage/)).not.toBeInTheDocument();
    expect(api.getHouseholdSummary).toHaveBeenCalledTimes(2);
    expect(api.getFindings).toHaveBeenCalledTimes(2);
  });

  it("shows Full match only after BOTH findings and summary are ready", async () => {
    const findingsDef = deferred<FindingRow[]>();
    const summaryDef = deferred<HouseholdSummaryResponse>();

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockReturnValueOnce(findingsDef.promise);
    api.getHouseholdSummary.mockReturnValueOnce(summaryDef.promise);

    render(<FlipcheckWorkspace />);

    expect(await screen.findByRole("status", { name: "Coverage status" })).toHaveTextContent(/loading/i);
    expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();

    // Resolve summary first while findings is still pending -> still NO Full match!
    await act(async () => {
      summaryDef.resolve(makeCleanSummary(RUN_ID, 24));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/loading/i);
    expect(screen.queryByText(/Full match/i)).not.toBeInTheDocument();

    // Now resolve findings -> Full match appears!
    await act(async () => {
      findingsDef.resolve([]);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(await screen.findByRole("status", { name: "Coverage status" })).toHaveTextContent(/full match/i);
  });

  it("sends each completion request once per completion even when SSE replays COMPLETE", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getFindings.mockResolvedValue([]);
    api.getHouseholdSummary.mockResolvedValue(makeCleanSummary(RUN_ID, 24));

    render(<FlipcheckWorkspace />);

    expect(await screen.findByRole("status", { name: "Coverage status" })).toHaveTextContent(/full match/i);
    expect(api.getFindings).toHaveBeenCalledTimes(1);
    expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);

    await waitFor(() => expect(capturedOnEvent).not.toBeNull());
    act(() => {
      capturedOnEvent!(makeStep({ step_type: "COMPLETE", step_index: 5 }));
      capturedOnEvent!(makeStep({ step_type: "COMPLETE", step_index: 6 }));
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(api.getFindings).toHaveBeenCalledTimes(1);
    expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
  });
});
