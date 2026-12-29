import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FlipcheckWorkspace } from "@/components/FlipcheckWorkspace";
import type { ExportBundle, PresetExtrasResponse } from "@/lib/types";
import {
  COMPILATION_ID,
  FINDINGS,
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
  disclosure: "Synthetic test disclosure for the example.",
  has_saved_older_results: true,
  older_engine_version: "2.239.12",
  suggested_revision: null,
};

function notFound() {
  return new ApiClientError(404, "NOT_FOUND", "Run not found.");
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
  api.getSourceOffer.mockRejectedValue(new Error("not needed in this test"));
  api.listPresets.mockResolvedValue([{ case_id: "R12", title: "R12: Example", disclosure: null, request: REQUEST }]);
  api.getEngineVariables.mockResolvedValue({ engine_version: "2.239.23", output_variables: [], input_fields: [] });
  api.getPresetExtras.mockResolvedValue(EXTRAS);
  api.getHouseholdSummary.mockRejectedValue(notFound());
  api.getCompilation.mockResolvedValue(DECIDED_COMPILATION);
  api.previewApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: TARGET });
  api.getApproval.mockRejectedValue(notFound());
});

afterEach(() => {
  window.localStorage.clear();
  openUrl("");
});

describe("opening a check from its link (D1)", () => {
  it("fails gracefully on a malformed id without calling the server", async () => {
    openUrl("?run=not-a-real-id");
    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("This link does not point to a check")).toBeInTheDocument();
    expect(api.getRun).not.toHaveBeenCalled();
    expect(window.location.search).toBe("");
    // The start page is usable.
    expect(await screen.findByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();
  });

  it("fails gracefully on an unknown id and returns to the start page", async () => {
    openUrl(`?run=${RUN_ID}`);
    window.localStorage.setItem("flipcheck:last-run-id", RUN_ID);
    api.getRun.mockRejectedValue(notFound());
    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("That check could not be found")).toBeInTheDocument();
    expect(window.location.search).toBe("");
    expect(window.localStorage.getItem("flipcheck:last-run-id")).toBeNull();
    expect(screen.getByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText("That check could not be found")).not.toBeInTheDocument();
  });

  it("keeps the link and offers a retry when the server cannot be reached", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockRejectedValueOnce(new Error("Failed to fetch"));
    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("Your check could not be loaded")).toBeInTheDocument();
    expect(window.location.search).toBe(`?run=${RUN_ID}`);

    api.getRun.mockResolvedValue(makeRun());
    fireEvent.click(screen.getByRole("button", { name: "Try loading it again" }));
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.queryByText("Your check could not be loaded")).not.toBeInTheDocument();
  });

  it("restores a completed check: rule, approval, progress, findings and household counts", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
    api.getJob.mockResolvedValue(makeJob({ progress_done: 252, progress_total: 252 }));
    api.getFindings.mockResolvedValue(FINDINGS);
    api.exportBundle.mockResolvedValue({
      run_id: RUN_ID,
      approval_hash: APPROVED_HASH,
      target: { ...TARGET, context_defaults: { state_code: "NJ" } },
      case_id: "R12",
      engine_versions: ["2.239.23", "2.239.12"],
      findings: FINDINGS,
      data_origin: "RECORDED_TRACE",
      preset_disclosure: null,
      exported_at: "2026-12-22T20:05:00Z",
    } satisfies ExportBundle);
    api.getHouseholdSummary.mockResolvedValue({
      run_id: RUN_ID,
      households_tested: 252,
      versions: [{ engine_version: "2.239.23", role: "current", households_compared: 252, households_differing: 0 }],
    });

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    // Both the check and its test run report Complete.
    expect(screen.getAllByText("Complete")).toHaveLength(2);
    expect(screen.getAllByText(/Approved and locked/).length).toBeGreaterThan(0);
    // The state that was actually approved is shown, not just the run's jurisdiction.
    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("NJ");
    expect(screen.getByText("pair-0000")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Tests complete/ })).toBeDisabled();
    expect(await screen.findByText("252 households were generated")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download evidence package (.zip)" })).toBeEnabled();
    // The live feed is re-attached to the restored run from the beginning.
    expect(subscribeRunEvents).toHaveBeenCalledWith(RUN_ID, expect.anything(), expect.objectContaining({ initialLastEventId: null }));
    expect(window.localStorage.getItem("flipcheck:last-run-id")).toBe(RUN_ID);
    // The example's disclosure is shown in the workspace.
    expect(await screen.findByRole("note", { name: "About this example" })).toHaveTextContent(
      "Synthetic test disclosure for the example."
    );
  });

  it("restores a check whose tests are still running and keeps following it", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "RUNNING_ENGINE", approved_hash: APPROVED_HASH }));
    api.getJob.mockResolvedValue(makeJob({ status: "LEASED", progress_done: 80, progress_total: 252 }));

    render(<FlipcheckWorkspace />);

    expect(await screen.findByRole("button", { name: /Tests running/ })).toBeDisabled();
    expect(screen.getByText("Testing households")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Engine evaluation progress" })).toHaveAttribute("aria-valuenow", "32");
    expect(screen.getAllByText(/Approved and locked/).length).toBeGreaterThan(0);
    expect(subscribeRunEvents).toHaveBeenCalledWith(RUN_ID, expect.anything(), expect.anything());
    expect(api.getFindings).not.toHaveBeenCalled();
  });

  it("restores a check that is still drafting and says so", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "DRAFTING", active_compilation_id: null, case_id: null, data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("The rule is still being drafted")).toBeInTheDocument();
    expect(screen.getByText("Drafting clauses")).toBeInTheDocument();
    expect(screen.getByText("2. Watch the check run")).toBeInTheDocument();
    expect(subscribeRunEvents).toHaveBeenCalledWith(RUN_ID, expect.anything(), expect.anything());
    expect(api.getCompilation).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /Start over with a new rule/ })).toBeInTheDocument();
  });

  it("restores a failed check without a rule and explains it", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "FAILED", active_compilation_id: null, case_id: null, data_origin: "LIVE_ENGINE" }));
    api.getJob.mockRejectedValue(notFound());

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("This check stopped before a rule was drafted")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
  });

  it("reads the rule text back from the server when this browser never saw the request", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ case_id: null, data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("Example policy manual, rule 1")).toBeInTheDocument();
    expect(api.previewApproval).toHaveBeenCalledWith(RUN_ID, {
      compilation_id: COMPILATION_ID,
      context_defaults: { state_code: "MS" },
    });
    // Nothing is approved by loading: the person still has to preview and approve.
    expect(api.approveRun).not.toHaveBeenCalled();
    expect(screen.getByText(/Not approved yet: preview and lock before testing/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/ })).toBeDisabled();
  });
});

describe("reopening the page and starting over (D1)", () => {
  it("reopens the last check when the address has no id, and 'start over' forgets it", async () => {
    window.localStorage.setItem("flipcheck:last-run-id", RUN_ID);
    api.getRun.mockResolvedValue(makeRun());

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(api.getRun).toHaveBeenCalledWith(RUN_ID);
    expect(window.location.search).toBe(`?run=${RUN_ID}`);

    fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/ }));
    expect(await screen.findByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();
    expect(window.location.search).toBe("");
    expect(window.localStorage.getItem("flipcheck:last-run-id")).toBeNull();
  });

  it("quietly shows the start page when the remembered check is gone", async () => {
    window.localStorage.setItem("flipcheck:last-run-id", RUN_ID);
    api.getRun.mockRejectedValue(notFound());

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("Your last check is no longer on the server")).toBeInTheDocument();
    expect(window.localStorage.getItem("flipcheck:last-run-id")).toBeNull();
    expect(screen.getByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();
  });

  it("puts the id of a newly started check in the address and remembers it", async () => {
    api.createRun.mockResolvedValue(makeRun());

    render(<FlipcheckWorkspace />);

    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/ }));
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(window.location.search).toBe(`?run=${RUN_ID}`);
    expect(window.localStorage.getItem("flipcheck:last-run-id")).toBe(RUN_ID);
    expect(api.createRun).toHaveBeenCalledTimes(1);
  });
});

describe("older-version option follows the example's real data (D9)", () => {
  it("is hidden when the example has no saved older results", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH }));
    api.getPresetExtras.mockResolvedValue({ ...EXTRAS, has_saved_older_results: false, older_engine_version: null });

    render(<FlipcheckWorkspace />);

    expect(await screen.findByRole("button", { name: /Run the tests/ })).toBeEnabled();
    await waitFor(() => expect(api.getPresetExtras).toHaveBeenCalledWith("R12"));
    expect(screen.queryByRole("checkbox", { name: /Also compare with saved results/ })).not.toBeInTheDocument();
  });

  it("is offered when the example has them", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH }));

    render(<FlipcheckWorkspace />);

    expect(
      await screen.findByRole("checkbox", { name: "Also compare with saved results from the older version (2.239.12)" })
    ).toBeInTheDocument();
  });

  it("degrades to a version-neutral option when the extras route is missing", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH }));
    api.getPresetExtras.mockRejectedValue(notFound());

    render(<FlipcheckWorkspace />);

    expect(
      await screen.findByRole("checkbox", { name: /Also compare with saved results from an older engine version, if this example has any/ })
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Load the hand-written correction/ })).not.toBeInTheDocument();
  });
});

describe("engine warm-up on the custom-rule tab (F11)", () => {
  it("says the engine is starting and retries by itself instead of showing an error", async () => {
    api.getEngineVariables
      .mockRejectedValueOnce(new ApiClientError(503, "ENGINE_UNAVAILABLE", "Engine variable metadata is unavailable.", {}, 1))
      .mockResolvedValue({
        engine_version: "2.239.23",
        output_variables: [OUTPUT_VARIABLE],
        input_fields: INPUT_FIELDS,
      });

    render(<FlipcheckWorkspace />);

    fireEvent.click(await screen.findByRole("tab", { name: "Paste a rule" }));
    expect(await screen.findByText("The rules engine is starting")).toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByText("1 choices")).toBeInTheDocument(), { timeout: 4000 });
    expect(api.getEngineVariables).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("The rules engine is starting")).not.toBeInTheDocument();
  });

  it("shows an error with a manual retry for a failure that is not a warm-up", async () => {
    api.getEngineVariables.mockRejectedValue(new ApiClientError(500, "INTERNAL_ERROR", "boom"));

    render(<FlipcheckWorkspace />);

    fireEvent.click(await screen.findByRole("tab", { name: "Paste a rule" }));
    expect(await screen.findByText(/could not be loaded/)).toBeInTheDocument();
    expect(screen.queryByText("The rules engine is starting")).not.toBeInTheDocument();
    expect(api.getEngineVariables).toHaveBeenCalledTimes(1);
  });

  it("retries transient network errors during server restart with bounded backoff (R3-5)", async () => {
    api.getEngineVariables
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValue({
        engine_version: "2.239.23",
        output_variables: [OUTPUT_VARIABLE],
        input_fields: INPUT_FIELDS,
      });

    render(<FlipcheckWorkspace />);

    fireEvent.click(await screen.findByRole("tab", { name: "Paste a rule" }));
    expect(await screen.findByText("The rules engine is starting")).toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/)).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByText("1 choices")).toBeInTheDocument(), { timeout: 4000 });
    expect(api.getEngineVariables).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("The rules engine is starting")).not.toBeInTheDocument();
  });

  it("stops retrying network errors after the bounded attempt cap and shows a manual retry (R3-5)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.getEngineVariables.mockRejectedValue(new TypeError("Failed to fetch"));

      render(<FlipcheckWorkspace />);
      fireEvent.click(await screen.findByRole("tab", { name: "Paste a rule" }));
      expect(await screen.findByText("The rules engine is starting")).toBeInTheDocument();

      // Advance past 1s + 2s + 4s + 8s + 16s = 31s bounded backoff
      await vi.advanceTimersByTimeAsync(35_000);

      expect(await screen.findByText(/could not be loaded/)).toBeInTheDocument();
      expect(screen.queryByText("The rules engine is starting")).not.toBeInTheDocument();
      expect(api.getEngineVariables.mock.calls.length).toBeGreaterThan(1);
      expect(api.getEngineVariables.mock.calls.length).toBeLessThanOrEqual(6);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("reload and on-screen approval safety (R2-1)", () => {
  it("shows the server-locked non-default state_code on reload before execution", async () => {
    const nyHash = "d".repeat(64);
    const nyTarget: ExportBundle["target"] = {
      ...TARGET,
      jurisdiction: "NJ",
      context_defaults: { state_code: "NY" },
    };
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", jurisdiction: "NJ", approved_hash: nyHash }));
    api.getApproval.mockResolvedValue({ approval_hash: nyHash, target: nyTarget });
    api.previewApproval.mockResolvedValue({
      approval_hash: "e".repeat(64),
      target: { ...TARGET, jurisdiction: "NJ", context_defaults: { state_code: "NJ" } },
    });

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("NY");
    expect(screen.getAllByText(/Approved and locked/).length).toBeGreaterThan(0);
    expect(screen.getByText("Approved — ready to test")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeEnabled();

    // Changing state_code on screen immediately clears the lock and disables Run the tests
    fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "NJ" } });
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeDisabled();
    expect(screen.getByText("Waiting for approval")).toBeInTheDocument();
    expect(screen.queryByText(/Approved and locked/)).not.toBeInTheDocument();
  });

  it("never shows Approved and locked or enables Run the tests when server approval cannot be confirmed", async () => {
    const nyHash = "d".repeat(64);
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", jurisdiction: "NJ", approved_hash: nyHash }));
    api.getApproval.mockRejectedValue(notFound());
    api.previewApproval.mockResolvedValue({
      approval_hash: "e".repeat(64),
      target: { ...TARGET, jurisdiction: "NJ", context_defaults: { state_code: "NJ" } },
    });

    render(<FlipcheckWorkspace />);

    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.queryByText(/Approved and locked/)).not.toBeInTheDocument();
    expect(screen.queryByText("Approved — ready to test")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeDisabled();
  });
});

describe("stale run sync and polling guards (R2-4)", () => {
  it("ignores in-flight polling results after clicking Start over with a new rule", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let resolveStaleRun!: (val: ReturnType<typeof makeRun>) => void;
      let resolveStaleJob!: (val: ReturnType<typeof makeJob>) => void;
      const staleRunPromise = new Promise<ReturnType<typeof makeRun>>((r) => {
        resolveStaleRun = r;
      });
      const staleJobPromise = new Promise<ReturnType<typeof makeJob>>((r) => {
        resolveStaleJob = r;
      });

      openUrl(`?run=${RUN_ID}`);
      api.getRun.mockResolvedValueOnce(makeRun({ status: "RUNNING_ENGINE", approved_hash: APPROVED_HASH }));
      api.getJob.mockResolvedValueOnce(makeJob({ status: "LEASED", progress_done: 40, progress_total: 252 }));

      render(<FlipcheckWorkspace />);
      expect(await screen.findByRole("button", { name: /Tests running/ })).toBeDisabled();

      // Queue stale poll responses
      api.getRun.mockReturnValueOnce(staleRunPromise);
      api.getJob.mockReturnValueOnce(staleJobPromise);

      // Trigger the 1200ms polling tick
      await vi.advanceTimersByTimeAsync(1300);
      expect(api.getRun).toHaveBeenCalledTimes(2);

      // User resets the workspace while the poll is in flight
      fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/ }));
      expect(await screen.findByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();

      // Resolve the stale poll response -> must NOT restore the old run
      await act(async () => {
        resolveStaleJob(makeJob({ status: "COMPLETE", progress_done: 252, progress_total: 252 }));
        resolveStaleRun(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();
      expect(screen.queryByText(/Current check/)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("ignores in-flight syncRunAndArtifacts results after clicking Start over with a new rule", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    let resolveSyncRun!: (val: ReturnType<typeof makeRun>) => void;
    const syncRunPromise = new Promise<ReturnType<typeof makeRun>>((r) => {
      resolveSyncRun = r;
    });

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValueOnce(makeRun({ status: "DRAFTING", active_compilation_id: null }));

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("The rule is still being drafted")).toBeInTheDocument();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    // Trigger SSE CHECK_AST event -> kicks off syncRunAndArtifacts(RUN_ID)
    api.getRun.mockReturnValueOnce(syncRunPromise);
    act(() => {
      capturedOnEvent!(makeStep({ step_type: "CHECK_AST", step_index: 2 }));
    });

    // User clicks Start over while syncRunAndArtifacts is awaiting getRun
    fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/ }));
    expect(await screen.findByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();

    // Stale sync finishes -> must NOT overwrite the start page with the old run
    await act(async () => {
      resolveSyncRun(makeRun({ status: "AWAITING_APPROVAL", active_compilation_id: COMPILATION_ID }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByText(/1\. Start with an example, or paste an official rule/)).toBeInTheDocument();
    expect(screen.queryByText(/Current check/)).not.toBeInTheDocument();
  });

  it("keeps Run the tests disabled when an in-flight sync resolves after the user edits state_code", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    const nyHash = "d".repeat(64);
    const nyTarget: ExportBundle["target"] = {
      ...TARGET,
      jurisdiction: "NJ",
      context_defaults: { state_code: "NY" },
    };

    let resolveSyncApproval!: (val: { approval_hash: string; target: ExportBundle["target"] }) => void;
    const syncApprovalPromise = new Promise<{ approval_hash: string; target: ExportBundle["target"] }>((r) => {
      resolveSyncApproval = r;
    });

    openUrl(`?run=${RUN_ID}`);
    // Initial restore cannot confirm approval (e.g. transient miss), then SSE triggers syncRunAndArtifacts.
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", jurisdiction: "NJ", approved_hash: nyHash }));
    api.getApproval
      .mockRejectedValueOnce(notFound())
      .mockReturnValueOnce(syncApprovalPromise);
    api.previewApproval.mockResolvedValue({
      approval_hash: "e".repeat(64),
      target: { ...TARGET, jurisdiction: "NJ", context_defaults: { state_code: "NJ" } },
    });

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    // SSE triggers syncRunAndArtifacts while the user is editing state_code.
    act(() => {
      capturedOnEvent!(makeStep({ step_type: "CHECK_AST", step_index: 2 }));
    });
    await waitFor(() => expect(api.getApproval).toHaveBeenCalledTimes(2));

    const stateInput = screen.getByLabelText(/State used in every test/i);
    fireEvent.change(stateInput, { target: { value: "CA" } });
    expect(stateInput).toHaveValue("CA");
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeDisabled();

    // Now the in-flight approval sync resolves with NY -> must NOT revert input or enable Run the tests.
    await act(async () => {
      resolveSyncApproval({ approval_hash: nyHash, target: nyTarget });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(stateInput).toHaveValue("CA");
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeDisabled();
    expect(screen.queryByText(/Approved and locked/)).not.toBeInTheDocument();
  });

  it("keeps Run the tests disabled when an in-flight sync re-fetches the same compilation after unsaved edits", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    const nyHash = "d".repeat(64);
    const nyTarget: ExportBundle["target"] = {
      ...TARGET,
      jurisdiction: "NJ",
      context_defaults: { state_code: "NY" },
    };

    let resolveSyncComp!: (val: ReturnType<typeof makeCompilation>) => void;
    const syncCompPromise = new Promise<ReturnType<typeof makeCompilation>>((r) => {
      resolveSyncComp = r;
    });

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", jurisdiction: "NJ", approved_hash: nyHash }));
    api.getApproval.mockResolvedValue({ approval_hash: nyHash, target: nyTarget });
    api.getCompilation
      .mockResolvedValueOnce(DECIDED_COMPILATION)
      .mockReturnValueOnce(syncCompPromise);

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeEnabled();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    // Start an SSE sync that will return a fresh object copy of the same compilation id.
    act(() => {
      capturedOnEvent!(makeStep({ step_type: "CHECK_AST", step_index: 2 }));
    });
    await waitFor(() => expect(api.getCompilation).toHaveBeenCalledTimes(2));

    // User edits the rule JSON -> Run the tests must immediately lock.
    fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
    const editor = screen.getByLabelText(/Advanced rule logic JSON/i);
    fireEvent.change(editor, { target: { value: '["le", ["var", "income"], 123]' } });
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeDisabled();

    // Same compilation id arrives from server -> must NOT wipe edits or re-enable Run the tests.
    await act(async () => {
      resolveSyncComp({
        ...DECIDED_COMPILATION,
        clauses: [...DECIDED_COMPILATION.clauses],
        open_questions: [...DECIDED_COMPILATION.open_questions],
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(editor).toHaveValue('["le", ["var", "income"], 123]');
    expect(screen.getByRole("button", { name: /Run the tests/ })).toBeDisabled();
    expect(screen.queryByText(/Approved and locked/)).not.toBeInTheDocument();
  });

  it("keeps a local unapproved approvalPreview when SSE replays CHECK_AST for the same compilation (R3-2)", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", approved_hash: null }));
    api.getCompilation.mockResolvedValue(DECIDED_COMPILATION);
    api.previewApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: TARGET });

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: /Preview approval fingerprint/i }));
    expect(await screen.findByText(APPROVED_HASH)).toBeInTheDocument();
    const approveBtn = screen.getByRole("button", { name: /Approve and lock this rule/i });
    expect(approveBtn).toBeEnabled();

    // SSE replays CHECK_AST for the same unapproved compilation -> preview must survive.
    act(() => {
      capturedOnEvent!(makeStep({ step_type: "CHECK_AST", step_index: 2 }));
    });
    await waitFor(() => expect(api.getCompilation).toHaveBeenCalledTimes(2));

    expect(screen.getByText(APPROVED_HASH)).toBeInTheDocument();
    expect(approveBtn).toBeEnabled();
  });

  it("clears a local unapproved approvalPreview when SSE sync receives a new compilation revision (R3-2)", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    const rev2Id = "44444444-4444-4444-4444-444444444444";
    openUrl(`?run=${RUN_ID}`);
    api.getRun
      .mockResolvedValueOnce(makeRun({ status: "AWAITING_APPROVAL", approved_hash: null }))
      .mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", approved_hash: null, active_compilation_id: rev2Id }));
    api.getCompilation
      .mockResolvedValueOnce(DECIDED_COMPILATION)
      .mockResolvedValue(makeCompilation({ id: rev2Id, revision: 2, rule: TARGET.rule, open_questions: [], checker_warnings: [] }));
    api.previewApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: TARGET });

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: /Preview approval fingerprint/i }));
    expect(await screen.findByText(APPROVED_HASH)).toBeInTheDocument();

    act(() => {
      capturedOnEvent!(makeStep({ step_type: "REVISION", step_index: 3 }));
    });
    await waitFor(() => expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
  });
});
