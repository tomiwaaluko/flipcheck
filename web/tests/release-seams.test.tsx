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
import { RunSnapshotOrder } from "@/lib/runStore";

const APPROVED_HASH = "a".repeat(64);
const NEW_HASH = "b".repeat(64);
const NEXT_COMPILATION_ID = "55555555-5555-4555-8555-555555555555";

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

it("does not restore an old approval when overlapping same-run SSE syncs finish out of order", async () => {
  const originalRun = makeRun({ approved_hash: APPROVED_HASH });
  const newRun = makeRun({ approved_hash: NEW_HASH });
  const newestApproval = {
    approval_hash: NEW_HASH,
    target: { ...TARGET, context_defaults: { state_code: "CA" } },
  };
  api.getRun.mockResolvedValue(originalRun);
  openUrl(`?run=${RUN_ID}`);
  render(<FlipcheckWorkspace />);
  expect(await screen.findByText(APPROVED_HASH)).toBeVisible();
  const { onEvent } = subscribeRunEvents.mock.calls[0][1];
  const oldRead = deferred<typeof originalRun>();
  api.getRun.mockReturnValueOnce(oldRead.promise).mockResolvedValue(newRun);
  await act(async () => onEvent(makeStep({ step_index: 3, step_type: "APPROVAL_GATE" })));
  api.getApproval.mockResolvedValue(newestApproval);
  await act(async () => onEvent(makeStep({ step_index: 4, step_type: "APPROVAL_GATE" })));
  expect(await screen.findByText(NEW_HASH)).toBeVisible();
  await act(async () => oldRead.resolve(originalRun));
  expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
  expect(screen.queryByText(NEW_HASH)).toBeVisible();
});

it("does not claim the current-only summary is a full match while execution steps are unavailable", async () => {
  openUrl(`?run=${RUN_ID}`);
  api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
  api.getPresetExtras.mockResolvedValue({ ...EXTRAS, has_saved_older_results: true, older_engine_version: "2.239.12" });
  render(<FlipcheckWorkspace />);
  await waitFor(() => expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1));
  const prematureVerdict = Boolean(screen.queryByText(/^Full match — all/));
  const { onEvent } = subscribeRunEvents.mock.calls[0][1];
  await act(async () => onEvent(makeStep({
    step_type: "APPROVAL_GATE",
    payload: { action: "execute_queued", include_seeded_historical: true },
  })));
  expect(screen.queryByText(/^Full match — all/)).not.toBeInTheDocument();
  expect(await screen.findByText(/^Older engine comparison is missing — this run requested/)).toBeVisible();
  expect(prematureVerdict).toBe(false);
});

it("fetches evidence when the execute response's follow-up run read is already COMPLETE and SSE is unavailable", async () => {
  openUrl(`?run=${RUN_ID}`);
  api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH }));
  api.executeRun.mockResolvedValue(makeJob({ status: "COMPLETE" }));
  render(<FlipcheckWorkspace />);
  const runTests = await screen.findByRole("button", { name: "Run the tests" });
  expect(runTests).toBeEnabled();
  api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH, status: "COMPLETE" }));
  fireEvent.click(runTests);
  await screen.findByRole("button", { name: "Tests complete" });
  expect(api.getFindings).toHaveBeenCalledTimes(1);
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
});

it("retains dirty edits but does not tell the reviewer to save when a different revision completes elsewhere", async () => {
  openUrl(`?run=${RUN_ID}`);
  api.getRun.mockResolvedValue(makeRun());
  render(<FlipcheckWorkspace />);
  fireEvent.click(await screen.findByRole("button", { name: /Edit advanced rule logic/i }));
  const editor = screen.getByLabelText(/Advanced rule logic JSON/i);
  fireEvent.change(editor, { target: { value: '["if", true, 7711, false]' } });
  api.getRun.mockResolvedValue(makeRun({
    status: "COMPLETE", approved_hash: APPROVED_HASH,
    active_compilation_id: NEXT_COMPILATION_ID,
  }));
  await act(async () => subscribeRunEvents.mock.calls[0][1].onEvent(makeStep({ step_type: "COMPLETE" })));
  expect(editor).toHaveValue('["if", true, 7711, false]');
  expect(screen.getByRole("button", { name: "Tests complete" })).toBeDisabled();
  expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
  await screen.findByText(/^Full match — all/);
  expect(screen.queryByText("Unsaved edits: save your revision, then approve again")).not.toBeInTheDocument();
  expect(screen.getAllByText(/kept.*not tested/i).length).toBeGreaterThan(0);
  expect(screen.getByRole("alert")).toHaveTextContent(/results.*belong to the completed revision \(55555555\)/i);
  expect(screen.queryByText(/save your revision|approve again|review the latest active revision/i)).not.toBeInTheDocument();
});

it("still offers a manual evidence retry when both job progress and summary fail during completed restore", async () => {
  openUrl(`?run=${RUN_ID}`);
  api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
  api.getJob.mockRejectedValueOnce(new Error("Temporary job read failure"));
  api.getHouseholdSummary.mockRejectedValueOnce(new ApiClientError(429, "RATE_LIMITED", "Retry later."));
  render(<FlipcheckWorkspace />);
  await screen.findByText(/Household comparison summary could not be loaded/);
  expect(screen.queryByRole("button", { name: /Retry.*evidence/i })).toBeEnabled();
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);

  const retried = deferred<HouseholdSummaryResponse>();
  api.getHouseholdSummary.mockReturnValueOnce(retried.promise);
  const retry = screen.getByRole("button", { name: /Retry.*evidence/i });
  act(() => {
    retry.click();
    retry.click();
  });
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(2);
  expect(api.getFindings).toHaveBeenCalledTimes(2);
  await act(async () => retried.resolve(makeCleanSummary()));
  expect(await screen.findByText(/^Full match — all/)).toBeVisible();
  expect(screen.queryByRole("button", { name: /Retry.*evidence/i })).not.toBeInTheDocument();
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(2);
});

it("explains EVIDENCE_UNVERIFIABLE even when findings also fail", async () => {
  openUrl(`?run=${RUN_ID}`);
  api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
  api.getFindings.mockRejectedValueOnce(new Error("Findings failed"));
  api.getHouseholdSummary.mockRejectedValueOnce(
    new ApiClientError(409, "CONFLICT", "Saved outputs don't agree.", { reason: "EVIDENCE_UNVERIFIABLE" }),
  );
  render(<FlipcheckWorkspace />);
  await screen.findByText(/Comparison findings and household comparison summary could not be loaded/);
  expect(screen.queryByText(/The server could not verify the household summary/)).toBeInTheDocument();
});

const OLDER_EXTRAS = { ...EXTRAS, has_saved_older_results: true, older_engine_version: "2.239.12" };
const approvalFor = (approval_hash: string, state_code: string, compilation_id = COMPILATION_ID) => ({
  approval_hash,
  target: { ...TARGET, compilation_id, context_defaults: { state_code } },
});
const gateEvent = (step_index: number) => makeStep({ step_index, step_type: "APPROVAL_GATE" });
const onEvent = (ev: ReturnType<typeof makeStep>) => act(async () => subscribeRunEvents.mock.calls[0][1].onEvent(ev));

async function openRun(overrides: Parameters<typeof makeRun>[0] = {}) {
  openUrl(`?run=${RUN_ID}`);
  api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH, ...overrides }));
  render(<FlipcheckWorkspace />);
  await screen.findByText("3. Review the rule, then approve it");
}

it("drops a delayed approval read that belongs to a superseded run snapshot", async () => {
  await openRun({ approved_hash: null });
  const oldApproval = deferred<ReturnType<typeof approvalFor>>();
  api.getApproval.mockReturnValueOnce(oldApproval.promise);
  api.getRun.mockResolvedValueOnce(makeRun({ approved_hash: APPROVED_HASH }));
  await onEvent(gateEvent(3));
  api.getRun.mockResolvedValue(makeRun({ approved_hash: NEW_HASH }));
  api.getApproval.mockResolvedValue(approvalFor(NEW_HASH, "CA"));
  await onEvent(gateEvent(4));
  expect(await screen.findByText(NEW_HASH)).toBeVisible();
  await act(async () => oldApproval.resolve(approvalFor(APPROVED_HASH, "MS")));
  expect(screen.getByText(NEW_HASH)).toBeVisible();
  expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
  expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("CA");
});

it("drops a delayed compilation read that belongs to a superseded run snapshot", async () => {
  await openRun({ approved_hash: null });
  const middleId = "44444444-4444-4444-8444-444444444444";
  const oldCompilation = deferred<typeof DECIDED_COMPILATION>();
  api.getCompilation.mockImplementation((_run: string, id: string) =>
    id === middleId ? oldCompilation.promise : Promise.resolve({ ...DECIDED_COMPILATION, id, revision: 3 })
  );
  api.getRun.mockResolvedValueOnce(makeRun({ active_compilation_id: middleId }));
  await onEvent(makeStep({ step_index: 3, step_type: "REVISION" }));
  api.getRun.mockResolvedValue(makeRun({ active_compilation_id: NEXT_COMPILATION_ID }));
  await onEvent(makeStep({ step_index: 4, step_type: "REVISION" }));
  expect(await screen.findByText(/^Revision 3 ·/)).toBeVisible();
  await act(async () => oldCompilation.resolve({ ...DECIDED_COMPILATION, id: middleId, revision: 2 }));
  expect(screen.getByText(/^Revision 3 ·/)).toBeVisible();
  expect(screen.queryByText(/no longer the run's active compilation/)).not.toBeInTheDocument();
});

it("orders overlapping snapshots by updated_at, but never blocks a read that started after the last one arrived", () => {
  const order = new RunSnapshotOrder();
  const at = (updated_at: string) => makeRun({ updated_at });
  const first = order.begin();
  const second = order.begin();
  expect(order.accept(at("2026-12-22T20:00:01.000001Z"), second)).toBe(true);
  expect(order.accept(at("2026-12-22T20:00:00Z"), first)).toBe(false);

  const third = order.begin();
  const fourth = order.begin();
  expect(order.accept(at("2026-12-22T20:00:02Z"), fourth)).toBe(true);
  expect(order.accept(at("2026-12-22T20:00:03Z"), third)).toBe(true);

  // Postgres NOW() is the transaction start, so a later commit can carry an earlier time.
  expect(order.accept(at("2026-12-22T20:00:02Z"), order.begin())).toBe(true);
});

it("compares the microseconds the server sends", () => {
  const order = new RunSnapshotOrder();
  const [first, second] = [order.begin(), order.begin()];
  expect(order.accept(makeRun({ updated_at: "2026-12-22T20:00:01Z" }), second)).toBe(true);
  expect(order.accept(makeRun({ updated_at: "2026-12-22T20:00:01.000200Z" }), first)).toBe(true);
});

it("reaches the final verdict for a current-only run once the execution step arrives", async () => {
  api.getPresetExtras.mockRejectedValue(new Error("Extras unavailable"));
  await openRun({ status: "COMPLETE" });
  await waitFor(() =>
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/older-version comparison/i)
  );
  expect(screen.queryByText(/Full match/)).not.toBeInTheDocument();
  await onEvent(makeStep({
    step_type: "APPROVAL_GATE",
    payload: { action: "execute_queued", include_seeded_historical: false },
  }));
  expect(await screen.findByText(/^Full match — all 24 households/)).toBeVisible();
});

it.each(["closed stream", "replay without the step"])(
  "shows the current-version result when the execution step cannot be loaded: %s",
  async (reason) => {
    api.getPresetExtras.mockResolvedValue(OLDER_EXTRAS);
    await openRun({ status: "COMPLETE" });
    if (reason === "closed stream") {
      await act(async () => subscribeRunEvents.mock.calls[0][1].onStatusChange("closed", null));
    } else {
      await onEvent(makeStep({ step_type: "COMPLETE", step_index: 9 }));
    }
    const status = await screen.findByText(/^Current version: all 24 households were compared with 0 differing/);
    expect(status).toHaveTextContent(/older-version comparison could not be confirmed/i);
    expect(screen.queryByText(/Full match/)).not.toBeInTheDocument();
  }
);

it("stops waiting for a stream that never answers", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    api.getPresetExtras.mockResolvedValue(OLDER_EXTRAS);
    await openRun({ status: "COMPLETE" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(11_000);
    });
    expect(screen.getByRole("status", { name: "Coverage status" })).toHaveTextContent(/could not be confirmed/i);
  } finally {
    vi.useRealTimers();
  }
});

it("shows a new preview as pending beside the fingerprint that is still locked", async () => {
  await openRun();
  expect(await screen.findByText("Approval fingerprint")).toBeVisible();
  api.previewApproval.mockResolvedValue(approvalFor(NEW_HASH, "CA"));
  fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "CA" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview approval fingerprint" }));
  const pending = await screen.findByRole("group", { name: "Pending approval" });
  expect(pending).toHaveTextContent(NEW_HASH);
  expect(pending).not.toHaveTextContent(APPROVED_HASH);
  expect(screen.getByRole("group", { name: "Locked approval" })).toHaveTextContent(APPROVED_HASH);
  expect(screen.getByRole("button", { name: "Run the tests" })).toBeDisabled();

  api.approveRun.mockResolvedValue(makeRun({ approved_hash: NEW_HASH }));
  fireEvent.click(screen.getByRole("button", { name: "Approve and lock this rule" }));
  await screen.findByRole("button", { name: "Approved and locked" });
  expect(screen.queryByRole("group", { name: "Pending approval" })).not.toBeInTheDocument();
  expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
});

it("restores the lock after loading the revision another tab completed", async () => {
  await openRun({ approved_hash: null });
  fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
  fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), { target: { value: "7711" } });
  api.getRun.mockResolvedValue(
    makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH, active_compilation_id: NEXT_COMPILATION_ID })
  );
  api.getCompilation.mockResolvedValue({ ...DECIDED_COMPILATION, id: NEXT_COMPILATION_ID, revision: 2 });
  api.getApproval.mockResolvedValue(approvalFor(APPROVED_HASH, "MS", NEXT_COMPILATION_ID));
  await onEvent(makeStep({ step_type: "COMPLETE" }));
  fireEvent.click(await screen.findByRole("button", { name: "Load the completed revision" }));
  expect(await screen.findByText(APPROVED_HASH)).toBeVisible();
  expect(screen.getByText("Approved and locked")).toBeVisible();
  expect(screen.getByRole("region", { name: "Preserved unsaved edits" })).toHaveTextContent("7711");
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
});

it("says processed and findings, because skipped households and single checks are counted too", async () => {
  api.getFindings.mockResolvedValue([
    MATCH_FINDING,
    { ...MATCH_FINDING, id: "single", pair_id: "single-0", changed_field: "(single)" },
  ]);
  await openRun({ status: "COMPLETE" });
  expect(await screen.findByRole("button", { name: "All findings (2)" })).toBeVisible();
  expect(screen.getByText(/^Processed/)).toHaveTextContent("Processed 24 of 24 cutoff households");
});

it("loads both the completed revision and its actual evaluation state after local edits", async () => {
  await openRun({ approved_hash: null });
  fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "CA" } });
  fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
  fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), { target: { value: "7711" } });
  api.getRun.mockResolvedValue(
    makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH, active_compilation_id: NEXT_COMPILATION_ID })
  );
  api.getCompilation.mockResolvedValue({ ...DECIDED_COMPILATION, id: NEXT_COMPILATION_ID, revision: 2 });
  api.getApproval.mockResolvedValue(approvalFor(APPROVED_HASH, "MS", NEXT_COMPILATION_ID));
  await onEvent(makeStep({ step_type: "COMPLETE" }));
  fireEvent.click(await screen.findByRole("button", { name: "Load the completed revision" }));
  await screen.findByText(/^Revision 2 ·/);
  await waitFor(() => expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("MS"));
  expect(screen.getByText("Approved and locked")).toBeVisible();
  expect(screen.getByText(/Your unsaved state choice \(CA\) was not tested/)).toBeVisible();
  expect(screen.getByRole("region", { name: "Preserved unsaved edits" })).toHaveTextContent("7711");
});

it("keeps completion evidence in flight when a progress refresh lands on the same completed run", async () => {
  const summary = deferred<HouseholdSummaryResponse>();
  api.getHouseholdSummary.mockReturnValue(summary.promise);
  await openRun({ status: "COMPLETE" });
  const refresh = screen.getByRole("button", { name: "Refresh progress" });
  await act(async () => refresh.click());
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
  expect(api.getFindings).toHaveBeenCalledTimes(1);
  await act(async () => summary.resolve(makeCleanSummary()));
  await act(async () => refresh.click());
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
  expect(api.getFindings).toHaveBeenCalledTimes(1);
});

it("recovers the authoritative revision when the newer overlapping read has an older timestamp", async () => {
  const original = makeRun({ approved_hash: APPROVED_HASH, updated_at: "2026-12-22T20:00:02Z" });
  const newer = makeRun({
    active_compilation_id: NEXT_COMPILATION_ID,
    approved_hash: null,
    updated_at: "2026-12-22T20:00:01Z",
  });
  await openRun(original);
  const staleRead = deferred<typeof original>();
  const newerRead = deferred<typeof newer>();
  api.getRun.mockReturnValueOnce(staleRead.promise).mockReturnValueOnce(newerRead.promise).mockResolvedValue(newer);
  api.getCompilation.mockImplementation((_run: string, id: string) =>
    Promise.resolve(id === NEXT_COMPILATION_ID ? { ...DECIDED_COMPILATION, id, revision: 2 } : DECIDED_COMPILATION)
  );
  await onEvent(gateEvent(3));
  await onEvent(makeStep({ step_index: 4, step_type: "REVISION" }));
  await act(async () => staleRead.resolve(original));
  await act(async () => newerRead.resolve(newer));
  expect(await screen.findByText(/^Revision 2 ·/)).toBeVisible();
  expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
});

it("does not reset an unconfirmed verdict to waiting when reconnecting", async () => {
  api.getPresetExtras.mockResolvedValue(OLDER_EXTRAS);
  await openRun({ status: "COMPLETE" });
  const callbacks = subscribeRunEvents.mock.calls[0][1];
  await act(async () => callbacks.onStatusChange("closed", null));
  const verdict = screen.getByRole("status", { name: "Coverage status" });
  expect(verdict).toHaveTextContent(/could not be confirmed/i);
  subscribeRunEvents.mockImplementation((_runId, nextCallbacks) => {
    nextCallbacks.onStatusChange("connecting", null);
    return () => {};
  });
  await act(async () => screen.getByRole("button", { name: "Reconnect live feed" }).click());
  expect(verdict).toHaveTextContent(/could not be confirmed/i);
  const next = subscribeRunEvents.mock.lastCall![1];
  await act(async () => next.onEvent(makeStep({
    step_type: "APPROVAL_GATE",
    payload: { action: "execute_queued", include_seeded_historical: false },
  })));
  expect(verdict).toHaveTextContent(/^Full match/);
});

it.each(["R12", "R05"])("does not silently skip older evidence when %s extras are slow", async (case_id) => {
  const extras = deferred<PresetExtrasResponse>();
  api.getPresetExtras.mockReturnValue(extras.promise);
  api.executeRun.mockReturnValue(new Promise(() => {}));
  await openRun({ case_id });
  const run = screen.getByRole("button", { name: "Run the tests" });
  expect(run).toBeEnabled();
  expect(screen.getByText(/still loading\. Older results will be compared if this example has any saved/)).toBeVisible();
  await act(async () => run.click());
  expect(api.executeRun).toHaveBeenCalledWith(RUN_ID, {
    approval_hash: APPROVED_HASH,
    include_seeded_historical: true,
  });
});

it("loads completion when polling sees COMPLETE even if the progress endpoint is failing", async () => {
  await openRun({ status: "RUNNING_ENGINE" });
  api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
  api.getJob.mockRejectedValue(new Error("Progress temporarily unavailable"));
  expect(await screen.findByRole("button", { name: "Tests complete" }, { timeout: 2000 })).toBeVisible();
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
});

it("corrects an accepted snapshot that only looked newer, with one follow-up read", async () => {
  const original = makeRun({ approved_hash: APPROVED_HASH, updated_at: "2026-12-22T20:00:02Z" });
  const newer = makeRun({ approved_hash: null, updated_at: "2026-12-22T20:00:01Z" });
  await openRun(original);
  const staleRead = deferred<typeof original>();
  const newerRead = deferred<typeof newer>();
  api.getRun.mockReturnValueOnce(staleRead.promise).mockReturnValueOnce(newerRead.promise).mockResolvedValue(newer);
  await onEvent(gateEvent(3));
  await onEvent(gateEvent(4));
  await act(async () => newerRead.resolve(newer));
  await act(async () => staleRead.resolve(original));
  const before = api.getRun.mock.calls.length;
  await waitFor(() => expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument());
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 1000));
  });
  expect(api.getRun).toHaveBeenCalledTimes(before + 1);
});

it("does not read again when overlapping reads agree", async () => {
  await openRun();
  const reads = [deferred<ReturnType<typeof makeRun>>(), deferred<ReturnType<typeof makeRun>>()];
  api.getRun.mockReturnValueOnce(reads[0].promise).mockReturnValueOnce(reads[1].promise);
  await onEvent(gateEvent(3));
  await onEvent(gateEvent(4));
  const before = api.getRun.mock.calls.length;
  for (const read of reads) await act(async () => read.resolve(makeRun({ approved_hash: APPROVED_HASH })));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 600));
  });
  expect(api.getRun).toHaveBeenCalledTimes(before);
});

it("applies the run from Refresh progress when the job read fails", async () => {
  await openRun({ status: "FAILED" });
  api.getRun.mockResolvedValue(makeRun({ status: "COMPLETE", approved_hash: APPROVED_HASH }));
  api.getJob.mockRejectedValue(new Error("Progress temporarily unavailable"));
  await act(async () => screen.getByRole("button", { name: "Refresh progress" }).click());
  expect(await screen.findByRole("button", { name: "Tests complete" })).toBeVisible();
  expect(api.getHouseholdSummary).toHaveBeenCalledTimes(1);
});

it("lets the reviewer run and says what is compared when the example details fail to load", async () => {
  api.getPresetExtras.mockRejectedValue(new Error("Extras unavailable"));
  api.executeRun.mockReturnValue(new Promise(() => {}));
  await openRun();
  expect(await screen.findByText(/could not be loaded\. Older results will be compared if this example has any saved/)).toBeVisible();
  fireEvent.click(screen.getByRole("checkbox", { name: /Also compare with saved results/ }));
  expect(screen.getByText(/could not be loaded\. This run will not compare with an older version/)).toBeVisible();
  await act(async () => screen.getByRole("button", { name: "Run the tests" }).click());
  expect(api.executeRun).toHaveBeenCalledWith(RUN_ID, {
    approval_hash: APPROVED_HASH,
    include_seeded_historical: false,
  });
});

it.each([["custom run", null], ["example without older results", "R12"]])(
  "never asks for older results: %s",
  async (_label, case_id) => {
    api.executeRun.mockReturnValue(new Promise(() => {}));
    await openRun({ case_id });
    await waitFor(() => expect(screen.queryByRole("checkbox", { name: /Also compare/ })).not.toBeInTheDocument());
    await act(async () => screen.getByRole("button", { name: "Run the tests" }).click());
    expect(api.executeRun).toHaveBeenCalledWith(RUN_ID, {
      approval_hash: APPROVED_HASH,
      include_seeded_historical: false,
    });
  }
);

const SUGGESTED_RULE = ["le", ["var", "ms_ccpp_countable_income"], 7788];
const SAVED_REVISION = { ...DECIDED_COMPILATION, id: NEXT_COMPILATION_ID, revision: 2, rule: SUGGESTED_RULE };
const preservedPanel = () => screen.queryByRole("region", { name: "Preserved unsaved edits" });

async function loadSuggestionAndSave() {
  api.getPresetExtras.mockResolvedValue({
    ...EXTRAS,
    suggested_revision: { note: "Synthetic note.", approval_text: "Synthetic answer.", rule: SUGGESTED_RULE },
  });
  await openRun({ approved_hash: null });
  fireEvent.click(await screen.findByRole("button", { name: "Load the suggested correction into the editor" }));
  fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
}

it.each(["save response", "SSE sync"])(
  "does not call this tab's own saved revision unsaved when the %s comes first",
  async (first) => {
    const saved = deferred<typeof SAVED_REVISION>();
    api.createRevision.mockReturnValue(saved.promise);
    await loadSuggestionAndSave();
    api.getRun.mockResolvedValue(makeRun({ active_compilation_id: NEXT_COMPILATION_ID, approved_hash: null }));
    api.getCompilation.mockResolvedValue(SAVED_REVISION);
    const revisionEvent = makeStep({ step_type: "REVISION", step_index: 3 });
    if (first === "SSE sync") await onEvent(revisionEvent);
    await act(async () => saved.resolve(SAVED_REVISION));
    if (first === "save response") await onEvent(revisionEvent);
    expect(await screen.findByText(/^Revision 2 ·/)).toBeVisible();
    expect(preservedPanel()).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview approval fingerprint" })).toBeEnabled();

    api.previewApproval.mockResolvedValue(approvalFor(NEW_HASH, "MS", NEXT_COMPILATION_ID));
    api.approveRun.mockResolvedValue(
      makeRun({ active_compilation_id: NEXT_COMPILATION_ID, approved_hash: NEW_HASH })
    );
    fireEvent.click(screen.getByRole("button", { name: "Preview approval fingerprint" }));
    await screen.findByText(NEW_HASH);
    fireEvent.click(screen.getByRole("button", { name: "Approve and lock this rule" }));
    await screen.findByRole("button", { name: "Approved and locked" });
    expect(preservedPanel()).not.toBeInTheDocument();
  }
);

it("keeps edits whose save failed, collapsed, until this tab saves them", async () => {
  api.createRevision.mockRejectedValueOnce(new ApiClientError(409, "STALE_BASE_COMPILATION", "Stale."));
  await loadSuggestionAndSave();
  const otherId = "44444444-4444-4444-8444-444444444444";
  api.getRun.mockResolvedValue(makeRun({ active_compilation_id: otherId, approved_hash: null }));
  api.getCompilation.mockResolvedValue({ ...DECIDED_COMPILATION, id: otherId, revision: 2 });
  await onEvent(makeStep({ step_type: "REVISION", step_index: 3 }));
  fireEvent.click(await screen.findByRole("button", { name: "Load latest active revision" }));
  await screen.findByText(/^Revision 2 ·/);

  await waitFor(() => expect(preservedPanel()).toBeVisible());
  const json = preservedPanel()!.querySelector("pre")!;
  expect(json).toHaveTextContent("7788");
  expect(json).not.toBeVisible();
  fireEvent.click(screen.getByText("Show the unsaved rule JSON"));
  expect(json).toBeVisible();

  api.createRevision.mockResolvedValue({ ...SAVED_REVISION, revision: 3 });
  fireEvent.click(screen.getByRole("button", { name: "Load the suggested correction into the editor" }));
  fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
  await screen.findByText(/^Revision 3 ·/);
  await waitFor(() => expect(preservedPanel()).not.toBeInTheDocument());
});

it("keeps an unsaved draft when this tab later saves a different rule", async () => {
  await openRun({ approved_hash: null });
  fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
  fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), { target: { value: "7711" } });
  const otherId = "44444444-4444-4444-8444-444444444444";
  api.getRun.mockResolvedValue(makeRun({ active_compilation_id: otherId, approved_hash: null }));
  api.getCompilation.mockResolvedValue({ ...DECIDED_COMPILATION, id: otherId, revision: 2 });
  await onEvent(makeStep({ step_type: "REVISION", step_index: 3 }));
  fireEvent.click(await screen.findByRole("button", { name: "Load latest active revision" }));
  await screen.findByText(/^Revision 2 ·/);
  api.createRevision.mockResolvedValue({ ...SAVED_REVISION, revision: 3 });
  fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), { target: { value: "7788" } });
  fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
  await screen.findByText(/^Revision 3 ·/);
  await act(async () => {});
  expect(preservedPanel()).toHaveTextContent("7711");
});

it.each([[0, "lucide-info"], [2, "lucide-triangle-alert"]])(
  "with %s current differences the coverage icon is %s",
  async (currentDiffering, icon) => {
    api.getPresetExtras.mockResolvedValue(OLDER_EXTRAS);
    api.getHouseholdSummary.mockResolvedValue({
      ...makeCleanSummary(),
      versions: [
        { ...makeCleanSummary().versions[0], households_differing: currentDiffering },
        { engine_version: "2.239.12", role: "saved_older", households_compared: 24, households_differing: 3 },
      ],
    });
    api.getFindings.mockResolvedValue([{
      ...MATCH_FINDING,
      review_label: currentDiffering ? "NEEDS_REVIEW" : "KNOWN_HISTORICAL_FIX",
      engine_outputs: {
        "2.239.23": { left: !currentDiffering, right: false },
        "2.239.12": { left: false, right: false },
      },
    }]);
    await openRun({ status: "COMPLETE" });
    await screen.findByText("pair-0000");
    const status = screen.getByRole("status", { name: "Coverage status" });
    expect(status.querySelector("svg")).toHaveClass(icon);
    expect(screen.getByText("vs")).toHaveClass("text-slate-600");
  }
);
