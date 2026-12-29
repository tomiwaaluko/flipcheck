import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApprovalGatePanel } from "@/components/ApprovalGatePanel";
import { FlipcheckWorkspace } from "@/components/FlipcheckWorkspace";
import { RuleSetupPanel } from "@/components/RuleSetupPanel";
import { TransparencyBar } from "@/components/TransparencyBar";
import { findNullBranches } from "@/lib/ast";
import type { EngineVariablesResponse, ExportBundle, InputFieldSpec, PresetExtrasResponse } from "@/lib/types";
import {
  COMPILATION_ID,
  INPUT_FIELDS,
  OUTPUT_VARIABLE,
  REQUEST,
  RULE_WITH_UNDECIDED_BRANCH,
  RUN_ID,
  SOURCES,
  makeCompilation,
  makeRun,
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

import { ApiClientError, SubmissionIdempotencyTracker, hashRequestBody, isSupportedStateCode } from "@/lib/api";
import { clearPendingIdempotency, readPendingIdempotency, savePendingIdempotency } from "@/lib/runStore";
import { makeStep } from "./fixtures";

const APPROVED_HASH = "a".repeat(64);
const PENDING_IDEMPOTENCY_STORAGE_KEY = "flipcheck:pending-run-idempotency";

const STATE_CODE_FIELD: InputFieldSpec = {
  name: "state_code",
  entity: "household",
  type: "enum",
  unit: "state",
  definition: "US state or DC",
};

const ENGINE_VARS: EngineVariablesResponse = {
  engine_version: "2.239.23",
  output_variables: [OUTPUT_VARIABLE],
  input_fields: [...INPUT_FIELDS, STATE_CODE_FIELD],
};

const EXTRAS: PresetExtrasResponse = {
  case_id: "R12",
  disclosure: "Synthetic test disclosure.",
  has_saved_older_results: false,
  older_engine_version: null,
  suggested_revision: null,
};

function notFound() {
  return new ApiClientError(404, "NOT_FOUND", "Not found.");
}

function openUrl(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

type GateProps = React.ComponentProps<typeof ApprovalGatePanel>;

function renderGate(overrides: Partial<GateProps> = {}) {
  const props: GateProps = {
    run: makeRun(),
    sources: SOURCES,
    inputFields: [...INPUT_FIELDS, STATE_CODE_FIELD],
    compilation: makeCompilation(),
    approvalPreview: null,
    lastLockedHash: null,
    busy: false,
    errorMsg: null,
    onSaveRevision: vi.fn(async () => {}),
    onPreviewApproval: vi.fn(async () => {}),
    onApprove: vi.fn(async () => true),
    ...overrides,
  };
  return { props, ...render(<ApprovalGatePanel {...props} />) };
}

function readEditorJson(): unknown {
  const toggle = screen.queryByRole("button", { name: /Edit advanced rule logic/i });
  if (toggle) fireEvent.click(toggle);
  const editor = screen.getByLabelText(/Advanced rule logic JSON/i) as HTMLTextAreaElement;
  return JSON.parse(editor.value);
}

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  clearPendingIdempotency();
  openUrl("");
  for (const mock of Object.values(api)) mock.mockReset();
  subscribeRunEvents.mockReset();
  subscribeRunEvents.mockReturnValue(() => {});
  api.getSourceOffer.mockRejectedValue(new Error("not needed"));
  api.listPresets.mockResolvedValue([{ case_id: "R12", title: "R12: Example", disclosure: null, request: REQUEST }]);
  api.getEngineVariables.mockResolvedValue(ENGINE_VARS);
  api.getPresetExtras.mockResolvedValue(EXTRAS);
  api.getHouseholdSummary.mockRejectedValue(notFound());
  api.getApproval.mockRejectedValue(notFound());
  api.getCompilation.mockResolvedValue(makeCompilation());
});

afterEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  openUrl("");
});

describe("C2 approval integrity: explicit JSON edit only, no Apply shortcut", () => {
  it("never renders any Apply shortcut even when one undecided branch exists", () => {
    renderGate({ compilation: makeCompilation({ rule: RULE_WITH_UNDECIDED_BRANCH }) });
    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(screen.queryByRole("button", { name: /Apply .* undecided branch/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Use each answer for the matching undecided branch/i })).not.toBeInTheDocument();
    expect(readEditorJson()).toEqual(RULE_WITH_UNDECIDED_BRANCH);
  });

  it("findNullBranches counts only outcome positions, never operator operands or coalesce sentinels", () => {
    expect(findNullBranches(["eq", ["var", "age"], null])).toEqual([]);
    expect(findNullBranches(["if", ["eq", ["var", "age"], null], true, false])).toEqual([]);
    expect(findNullBranches(["add", ["var", "income"], null])).toEqual([]);
    expect(
      findNullBranches([
        "le",
        ["var", "ms_ccpp_countable_income"],
        ["coalesce", ["if", ["eq", ["var", "spm_unit_size"], 2], 52034.45, null], 6000],
      ])
    ).toEqual([]);
    expect(findNullBranches(RULE_WITH_UNDECIDED_BRANCH)).toHaveLength(1);
    expect(
      findNullBranches([
        "if",
        ["gt", ["var", "spm_unit_size"], 1],
        null,
        ["if", ["gt", ["var", "ms_ccpp_countable_income"], 0], null, false],
      ])
    ).toHaveLength(2);
  });

  it("keeps two unresolved branches independent so opposite answers never overwrite each other", () => {
    const twoBranchRule = [
      "if",
      ["gt", ["var", "spm_unit_size"], 1],
      null,
      ["if", ["gt", ["var", "ms_ccpp_countable_income"], 0], null, false],
    ];
    const comp = makeCompilation({
      rule: twoBranchRule,
      open_questions: [
        {
          id: "Q1",
          prompt: "What should happen when household size > 1?",
          default_assumption: "",
          resolved_value: null,
          affected_clause_ids: ["C3"],
        },
        {
          id: "Q2",
          prompt: "What should happen when size <= 1 and income > 0?",
          default_assumption: "",
          resolved_value: null,
          affected_clause_ids: ["C3"],
        },
      ],
      checker_warnings: ["2 undecided null branch(es) remain in the compiled rule", "2 open question(s) await human resolution"],
    });

    const { props } = renderGate({ compilation: comp });

    const q1Card = screen.getByText("Q1").closest("div.space-y-2")!;
    const q2Card = screen.getByText("Q2").closest("div.space-y-2")!;
    fireEvent.click(within(q1Card as HTMLElement).getByRole("button", { name: "true" }));
    fireEvent.click(within(q2Card as HTMLElement).getByRole("button", { name: "false" }));

    expect(readEditorJson()).toEqual(twoBranchRule);
    expect(screen.queryByRole("button", { name: /Apply/i })).not.toBeInTheDocument();

    const editedRule = [
      "if",
      ["gt", ["var", "spm_unit_size"], 1],
      true,
      ["if", ["gt", ["var", "ms_ccpp_countable_income"], 0], false, false],
    ];
    fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), {
      target: { value: JSON.stringify(editedRule, null, 2) },
    });

    const diff = screen.getByRole("region", { name: /Unsaved changes diff/i });
    expect(diff).toHaveTextContent("null");
    expect(diff).toHaveTextContent("true");
    expect(diff).toHaveTextContent("false");

    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
    expect(props.onSaveRevision).toHaveBeenCalledTimes(1);
    expect((props.onSaveRevision as ReturnType<typeof vi.fn>).mock.calls[0][0].rule).toEqual(editedRule);
  });

  it("does not rewrite the rule on false-to-true toggles or typing 1 then 10", () => {
    const numericComp = makeCompilation({
      rule: ["if", ["gt", ["var", "spm_unit_size"], 1], 50, null],
      open_questions: [
        {
          id: "Q_NUM",
          prompt: "Amount when household size <= 1?",
          default_assumption: "",
          resolved_value: null,
          affected_clause_ids: ["C3"],
        },
      ],
    });
    renderGate({ compilation: numericComp });

    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(readEditorJson()).toEqual(numericComp.rule);
    fireEvent.click(screen.getByRole("button", { name: "true" }));
    expect(readEditorJson()).toEqual(numericComp.rule);

    const input = screen.getByLabelText("Custom answer for Q_NUM");
    fireEvent.change(input, { target: { value: "1" } });
    expect(readEditorJson()).toEqual(numericComp.rule);
    fireEvent.change(input, { target: { value: "10" } });
    expect(readEditorJson()).toEqual(numericComp.rule);
    expect(screen.queryByRole("button", { name: /Apply/i })).not.toBeInTheDocument();
  });

  it("supports saving an unresolved revision while requiring a fresh server preview and acknowledgement before approval", async () => {
    const unresolvedComp = makeCompilation({
      rule: RULE_WITH_UNDECIDED_BRANCH,
      open_questions: [
        {
          id: "Q1",
          prompt: "Still undecided",
          default_assumption: "",
          resolved_value: null,
          affected_clause_ids: ["C3"],
        },
      ],
    });
    const rev2 = makeCompilation({
      id: "44444444-4444-4444-4444-444444444444",
      revision: 2,
      source_origin: "HUMAN_REVISION",
      rule: RULE_WITH_UNDECIDED_BRANCH,
      open_questions: [{ ...unresolvedComp.open_questions[0], resolved_value: false }],
    });
    const target: ExportBundle["target"] = {
      schema_version: "2026-12-22.v3",
      compilation_id: COMPILATION_ID,
      clauses: unresolvedComp.clauses,
      rule: unresolvedComp.rule,
      open_questions: unresolvedComp.open_questions,
      context_defaults: { state_code: "MS" },
      output_variable: OUTPUT_VARIABLE,
      input_fields: INPUT_FIELDS,
      rule_text: REQUEST.rule_text,
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "MS",
    };

    openUrl(`?run=${RUN_ID}`);
    api.getRun
      .mockResolvedValueOnce(makeRun({ status: "AWAITING_APPROVAL", approved_hash: APPROVED_HASH }))
      .mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", approved_hash: null, active_compilation_id: rev2.id }));
    api.getApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target });
    api.getCompilation.mockResolvedValue(unresolvedComp);
    api.createRevision.mockResolvedValue(rev2);

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
    await waitFor(() => expect(api.createRevision).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText(/Revision 2/)).toBeInTheDocument());

    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeDisabled();

    fireEvent.click(
      screen.getByRole("checkbox", { name: "I have read this and want to approve the rule with these parts left open" })
    );
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeEnabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
  });
});

describe("Item 5: compilation ID binding and 409 handling without losing unsaved edits", () => {
  it("blocks preview/approve and clears lock when showing a compilation that is not the run's active compilation", () => {
    const comp = makeCompilation({
      id: COMPILATION_ID,
      rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
      open_questions: [],
      checker_warnings: [],
    });
    const otherActiveId = "99999999-9999-4999-8999-999999999999";
    const preview = {
      approval_hash: APPROVED_HASH,
      target: {
        schema_version: "2026-12-22.v3",
        compilation_id: comp.id,
        clauses: comp.clauses,
        rule: comp.rule,
        open_questions: [],
        context_defaults: { state_code: "MS" },
        output_variable: OUTPUT_VARIABLE,
        input_fields: INPUT_FIELDS,
        rule_text: REQUEST.rule_text,
        sources: SOURCES,
        period: "2026-10",
        jurisdiction: "MS",
      },
    };

    renderGate({
      run: makeRun({ active_compilation_id: otherActiveId, approved_hash: APPROVED_HASH }),
      compilation: comp,
      approvalPreview: preview,
    });

    expect(screen.getByRole("alert")).toHaveTextContent(/no longer the run's active compilation/i);
    expect(screen.queryByRole("button", { name: /Approved and locked/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
  });

  it("preserves and shows unsaved edits when switching to a new compilation ID", () => {
    const rev1 = makeCompilation({ id: COMPILATION_ID, revision: 1 });
    const rev2 = makeCompilation({ id: "44444444-4444-4444-4444-444444444444", revision: 2 });
    const { props, rerender } = renderGate({ compilation: rev1 });

    fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
    const edited = '["le", ["var", "ms_ccpp_countable_income"], 7777]';
    fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), { target: { value: edited } });

    rerender(<ApprovalGatePanel {...props} compilation={rev2} />);

    const preserved = screen.getByRole("region", { name: /Preserved unsaved edits/i });
    expect(preserved).toHaveTextContent("7777");
  });

  it.each(["save", "preview", "approve", "execute"] as const)(
    "on 409 during %s clears preview/lock, refetches run, and tells the reviewer while preserving unsaved text",
    async (action) => {
      const rev1 = makeCompilation({
        id: COMPILATION_ID,
        revision: 1,
        rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
        open_questions: [],
        checker_warnings: [],
      });
      const rev2Id = "44444444-4444-4444-4444-444444444444";
      const target: ExportBundle["target"] = {
        schema_version: "2026-12-22.v3",
        compilation_id: rev1.id,
        clauses: rev1.clauses,
        rule: rev1.rule,
        open_questions: [],
        context_defaults: { state_code: "MS" },
        output_variable: OUTPUT_VARIABLE,
        input_fields: INPUT_FIELDS,
        rule_text: REQUEST.rule_text,
        sources: SOURCES,
        period: "2026-10",
        jurisdiction: "MS",
      };

      openUrl(`?run=${RUN_ID}`);
      api.getRun
        .mockResolvedValueOnce(
          makeRun({
            status: "AWAITING_APPROVAL",
            active_compilation_id: rev1.id,
            approved_hash: action === "execute" ? APPROVED_HASH : null,
          })
        )
        .mockResolvedValue(
          makeRun({
            status: "AWAITING_APPROVAL",
            active_compilation_id: rev2Id,
            approved_hash: null,
          })
        );
      api.getCompilation.mockResolvedValue(rev1);
      api.getApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target });
      api.previewApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target });

      const err409 = new ApiClientError(409, "STALE_APPROVAL_HASH", "Rule revision changed on the server.");
      if (action === "save") api.createRevision.mockRejectedValueOnce(err409);
      if (action === "approve") api.approveRun.mockRejectedValueOnce(err409);
      if (action === "execute") api.executeRun.mockRejectedValueOnce(err409);

      render(<FlipcheckWorkspace />);
      expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();

      if (action === "preview") {
        // Set rejection after recoverRunDetails finishes its initial mount preview.
        api.previewApproval.mockRejectedValueOnce(err409);
      }

      if (action === "save") {
        fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
        fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), {
          target: { value: '["le", ["var", "ms_ccpp_countable_income"], 8888]' },
        });
        fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
        await waitFor(() => expect(api.getRun).toHaveBeenCalledTimes(2));
        expect(screen.getByLabelText(/Advanced rule logic JSON/i)).toHaveValue(
          '["le", ["var", "ms_ccpp_countable_income"], 8888]'
        );
      } else if (action === "preview") {
        fireEvent.click(screen.getByRole("button", { name: /Preview approval fingerprint/i }));
        await waitFor(() => expect(api.getRun).toHaveBeenCalledTimes(2));
      } else if (action === "approve") {
        fireEvent.click(screen.getByRole("button", { name: /Preview approval fingerprint/i }));
        expect(await screen.findByText(APPROVED_HASH)).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: /Approve and lock this rule/i }));
        await waitFor(() => expect(api.getRun).toHaveBeenCalledTimes(2));
      } else {
        fireEvent.click(screen.getByRole("button", { name: /Run the tests/i }));
        await waitFor(() => expect(api.getRun).toHaveBeenCalledTimes(2));
      }

      expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Approved and locked/i })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Run the tests/i })).toBeDisabled();
      expect(screen.getByText(/no longer the run's active compilation/i)).toBeInTheDocument();
    }
  );
});

describe("C1 UI: exact state set, US jurisdiction, synthetic warning, and server validation reasons", () => {
  it("accepts node B's exact state/territory/armed-forces set and rejects unsupported codes", () => {
    const expected = [
      "AK", "AL", "AR", "AZ", "CA", "CO", "CT", "DC", "DE", "FL", "GA", "HI", "IA", "ID", "IL", "IN",
      "KS", "KY", "LA", "MA", "MD", "ME", "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE", "NH", "NJ",
      "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VA", "VT", "WA",
      "WI", "WV", "WY", "GU", "MP", "PW", "PR", "VI", "AA", "AE", "AP",
    ];
    for (const code of expected) {
      expect(isSupportedStateCode(code)).toBe(true);
    }
    expect(isSupportedStateCode("US")).toBe(false);
    expect(isSupportedStateCode("ZZ")).toBe(false);
  });

  it("allows US as rule jurisdiction in custom setup and accepts GU/PR/AA as evaluation states", async () => {
    const onStartRun = vi.fn(async () => {});
    render(
      <RuleSetupPanel
        presets={[]}
        presetsLoading={false}
        presetsError={null}
        engineVars={ENGINE_VARS}
        engineVarsLoading={false}
        engineVarsError={null}
        submitting={false}
        submitError={null}
        onRetryBootstrap={() => {}}
        onStartRun={onStartRun}
      />
    );

    fireEvent.click(screen.getByRole("tab", { name: "Paste a rule" }));
    expect(screen.getByText(/public text and synthetic facts only/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Rule jurisdiction/i), { target: { value: "US" } });
    expect(screen.getByText(/Federal rule \(US\)/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Exact official rule text/i), { target: { value: "Federal rule text." } });
    fireEvent.change(screen.getByLabelText(/Name of official source/i), { target: { value: "CFR" } });
    fireEvent.change(screen.getByLabelText(/Official web link/i), { target: { value: "https://example.com/cfr" } });
    fireEvent.change(screen.getByLabelText(/Exact excerpt from that source/i), { target: { value: "Federal rule text." } });
    fireEvent.click(screen.getByRole("button", { name: /ms_ccpp_income_eligible/i }));
    fireEvent.click(screen.getByRole("button", { name: /Add state or territory/i }));
    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses/i }));

    await waitFor(() => expect(onStartRun).toHaveBeenCalledTimes(1));
    expect((onStartRun as ReturnType<typeof vi.fn>).mock.calls[0][0].jurisdiction).toBe("US");
  });

  it("shows GU/PR/AA as valid override evaluation states in ApprovalGatePanel", () => {
    renderGate({
      run: makeRun({ jurisdiction: "US" }),
      compilation: makeCompilation({ rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2], open_questions: [], checker_warnings: [] }),
    });
    const stateInput = screen.getByLabelText(/State used in every test/i);
    for (const code of ["GU", "PR", "AA"]) {
      fireEvent.change(stateInput, { target: { value: code } });
      expect(screen.queryByText(/STATE_INVALID/)).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeEnabled();
    }
    fireEvent.change(stateInput, { target: { value: "ZZ" } });
    expect(screen.getByText(/STATE_INVALID/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
  });

  it.each([
    ["STATE_REQUIRED", /state_code/i],
    ["STATE_INVALID", /supported/i],
    ["OUTPUT_IS_INPUT", /output variable/i],
    ["DUPLICATE_FIELD", /duplicate/i],
  ])("shows server 422 details.reason %s as plain text", async (reason, pattern) => {
    api.createRun.mockRejectedValueOnce(new ApiClientError(422, "VALIDATION_ERROR", "Validation failed.", { reason }));
    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(reason);
    expect(alert).toHaveTextContent(pattern);
  });
});

describe("C4 UI: persistence across reload, double-click guard, status-code retry policy, and paid labels", () => {
  it("labels TransparencyBar re-draft action as calling a paid model", () => {
    render(<TransparencyBar run={makeRun({ data_origin: "RECORDED_TRACE" })} steps={[]} onRerunLive={() => {}} />);
    const btn = screen.getByRole("button", { name: /Run live model draft/i });
    expect(btn).toHaveTextContent(/paid model/i);
  });

  it("persists pending idempotency key + hash (no raw rule text) before sending and reuses it across reload", async () => {
    let observedStorageDuringSend: string | null = null;
    api.createRun.mockImplementationOnce(async () => {
      observedStorageDuringSend = window.localStorage.getItem(PENDING_IDEMPOTENCY_STORAGE_KEY);
      throw new TypeError("Failed to fetch");
    });

    const first = render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
    await screen.findByRole("alert");

    expect(observedStorageDuringSend).not.toBeNull();
    expect(observedStorageDuringSend!).not.toContain(REQUEST.rule_text);
    const savedList = JSON.parse(observedStorageDuringSend!) as Array<{ key: string; bodyHash: string; createdAt: number }>;
    expect(Array.isArray(savedList)).toBe(true);
    const saved = savedList[0];
    expect(saved.key).toBe(api.createRun.mock.calls[0][1]);
    expect(typeof saved.bodyHash).toBe("string");
    expect(saved.bodyHash.length).toBeGreaterThanOrEqual(32);
    expect(typeof saved.createdAt).toBe("number");

    // Simulate a full page reload (unmount + remount new component instance).
    first.unmount();
    api.createRun.mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));
    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();

    expect(api.createRun.mock.calls[1][1]).toBe(saved.key);
    // Cleared after the returned run ID is recorded.
    expect(window.localStorage.getItem(PENDING_IDEMPOTENCY_STORAGE_KEY)).toBeNull();
  });

  it("continues working in-memory if sessionStorage throws", async () => {
    const getSpy = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    const setSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    const removeSpy = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    try {
      api.createRun
        .mockRejectedValueOnce(new TypeError("Failed to fetch"))
        .mockResolvedValueOnce(makeRun());

      render(<FlipcheckWorkspace />);
      fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));
      await screen.findByRole("alert");
      fireEvent.click(screen.getByRole("button", { name: /View saved walkthrough/i }));
      expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
      expect(api.createRun.mock.calls[1][1]).toBe(api.createRun.mock.calls[0][1]);
    } finally {
      getSpy.mockRestore();
      setSpy.mockRestore();
      removeSpy.mockRestore();
    }
  });

  it("guards double-clicks synchronously with a ref so only one request is sent", async () => {
    let resolveRun!: (v: ReturnType<typeof makeRun>) => void;
    api.createRun.mockReturnValueOnce(
      new Promise<ReturnType<typeof makeRun>>((r) => {
        resolveRun = r;
      })
    );

    render(<FlipcheckWorkspace />);
    const btn = await screen.findByRole("button", { name: /Draft rule clauses live/i });
    fireEvent.click(btn);
    fireEvent.click(btn);

    expect(api.createRun).toHaveBeenCalledTimes(1);
    await act(async () => {
      resolveRun(makeRun({ data_origin: "LIVE_ENGINE" }));
      await Promise.resolve();
    });
  });

  it.each([
    [402, "SPEND_CAP_EXCEEDED"],
    [408, "TIMEOUT"],
    [409, "CONFLICT"],
    [429, "RATE_OR_QUEUE_LIMIT"],
    [500, "INTERNAL_ERROR"],
  ])("keeps the idempotency key on HTTP %s (%s)", async (status, code) => {
    api.createRun
      .mockRejectedValueOnce(new ApiClientError(status, code, "Retryable or post-admission failure."))
      .mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
    await screen.findByRole("alert");
    const firstKey = api.createRun.mock.calls[0][1];
    expect(window.localStorage.getItem(PENDING_IDEMPOTENCY_STORAGE_KEY)).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses live/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    expect(api.createRun.mock.calls[1][1]).toBe(firstKey);
  });

  it.each([
    [400, "MALFORMED_BODY"],
    [413, "BODY_TOO_LARGE"],
    [422, "VALIDATION_ERROR"],
  ])("drops the idempotency key on pre-admission HTTP %s (%s)", async (status, code) => {
    api.createRun
      .mockRejectedValueOnce(new ApiClientError(status, code, "Rejected before admission."))
      .mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
    await screen.findByRole("alert");
    const firstKey = api.createRun.mock.calls[0][1];
    expect(window.localStorage.getItem(PENDING_IDEMPOTENCY_STORAGE_KEY)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses live/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    expect(api.createRun.mock.calls[1][1]).not.toBe(firstKey);
  });

  it("after 402 spend cap explains it stopped, never auto-retries, and offers an explicit new paid call", async () => {
    api.createRun
      .mockRejectedValueOnce(new ApiClientError(402, "SPEND_CAP_EXCEEDED", "Cap reached."))
      .mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/spend cap stopped this draft/i);
    expect(api.createRun).toHaveBeenCalledTimes(1);
    const firstKey = api.createRun.mock.calls[0][1];

    fireEvent.click(screen.getByRole("button", { name: /Start new submission \(new paid model call\)/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    expect(api.createRun.mock.calls[1][1]).not.toBe(firstKey);
  });

  it("after 409 IDEMPOTENCY_KEY_CONFLICT explains it and offers an explicit new paid call", async () => {
    api.createRun
      .mockRejectedValueOnce(new ApiClientError(409, "IDEMPOTENCY_KEY_CONFLICT", "Different request body."))
      .mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("IDEMPOTENCY_KEY_CONFLICT");
    expect(alert).toHaveTextContent(/different request body/i);
    const firstKey = api.createRun.mock.calls[0][1];

    fireEvent.click(screen.getByRole("button", { name: /Start new submission \(new paid model call\)/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    expect(api.createRun.mock.calls[1][1]).not.toBe(firstKey);
  });

  it("explains 422 CACHED_PRESET_MISS without auto-retrying live and removes server-fallback copy", async () => {
    api.createRun
      .mockRejectedValueOnce(
        new ApiClientError(422, "VALIDATION_ERROR", "No matching saved preset.", {
          reason: "CACHED_PRESET_MISS",
        })
      )
      .mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("CACHED_PRESET_MISS");
    expect(api.createRun).toHaveBeenCalledTimes(1);
    const firstKey = api.createRun.mock.calls[0][1];

    fireEvent.click(screen.getByRole("button", { name: /Start live draft \(calls paid model\)/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    expect(api.createRun.mock.calls[1][0].use_cached_preset).toBe(false);
    expect(api.createRun.mock.calls[1][1]).not.toBe(firstKey);

    // Ensure removed server-fallback copy never renders when saved-example returns live unexpectedly.
    fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/i }));
    api.createRun.mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.queryByText(/No saved walkthrough was available for this example/i)).not.toBeInTheDocument();
  });
});

describe("Fix round 2: pending map in localStorage, durable run ID clear, APPROVAL_GATE, US recovery, active-run 402", () => {
  it("keeps a localStorage pending map keyed by body hash so A -> B -> A reuses A's key, caps at 10, and drops entries older than 24h", () => {
    const now = Date.now();
    const tracker = new SubmissionIdempotencyTracker({
      read: readPendingIdempotency,
      save: savePendingIdempotency,
      clear: clearPendingIdempotency,
    });
    const reqA = { ...REQUEST, use_cached_preset: false };
    const reqB = { ...REQUEST, use_cached_preset: true };

    const keyA = tracker.keyFor(reqA);
    const keyB = tracker.keyFor(reqB);
    expect(keyB).not.toBe(keyA);

    // A fresh tracker (simulating another tab) reads localStorage at submit time and reuses A's key.
    const otherTab = new SubmissionIdempotencyTracker({
      read: readPendingIdempotency,
      save: savePendingIdempotency,
      clear: clearPendingIdempotency,
    });
    expect(otherTab.keyFor(reqA)).toBe(keyA);

    // Explicit forceNew replaces only A's entry and leaves B's entry intact.
    const newKeyA = otherTab.keyFor(reqA, { forceNew: true });
    expect(newKeyA).not.toBe(keyA);
    expect(otherTab.keyFor(reqB)).toBe(keyB);

    // Stored JSON holds only hash, key, and createdAt (no rule text).
    const raw = window.localStorage.getItem("flipcheck:pending-run-idempotency")!;
    expect(raw).not.toContain(REQUEST.rule_text);

    // Cap at 10 entries.
    for (let i = 0; i < 12; i++) {
      tracker.keyFor({ ...REQUEST, period: `2025-${String((i % 12) + 1).padStart(2, "0")}` });
    }
    const storedAfterCap = JSON.parse(window.localStorage.getItem("flipcheck:pending-run-idempotency")!);
    expect(Array.isArray(storedAfterCap) ? storedAfterCap.length : Object.keys(storedAfterCap).length).toBeLessThanOrEqual(10);

    // Drop entries older than 24 hours.
    const expiredHash = hashRequestBody(reqA);
    savePendingIdempotency({
      key: "web-expired-key",
      bodyHash: expiredHash,
      createdAt: now - 25 * 60 * 60 * 1000,
    });
    expect(readPendingIdempotency(expiredHash)).toBeNull();
  });

  it("handles undefined payload in hashRequestBody without encoding the string 'undefined'", () => {
    expect(hashRequestBody(undefined)).toBe("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
  });

  it("does not discard the replay key after successful create when URL and localStorage writes both fail", async () => {
    const historySpy = vi.spyOn(window.history, "replaceState").mockImplementation(() => {
      throw new Error("Blocked");
    });
    const originalSetItem = Storage.prototype.setItem;
    const diskSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (this === window.localStorage) throw new Error("Blocked");
      originalSetItem.call(this, key, value);
    });
    try {
      api.createRun.mockResolvedValue(makeRun({ data_origin: "LIVE_ENGINE" }));
      const view = render(<FlipcheckWorkspace />);
      fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
      expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
      view.unmount();

      render(<FlipcheckWorkspace />);
      fireEvent.click(await screen.findByRole("button", { name: /Draft rule clauses live/i }));
      await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
      expect(api.createRun.mock.calls[1][1]).toBe(api.createRun.mock.calls[0][1]);
    } finally {
      diskSpy.mockRestore();
      historySpy.mockRestore();
    }
  });

  it("active-run redraft 402 shows the explicit new paid submission button while ordinary retry keeps the key", async () => {
    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ data_origin: "RECORDED_TRACE" }));
    api.createRun
      .mockRejectedValueOnce(new ApiClientError(402, "SPEND_CAP_EXCEEDED", "Cap"))
      .mockRejectedValueOnce(new ApiClientError(402, "SPEND_CAP_EXCEEDED", "Cap"))
      .mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Run live model draft \(calls paid model\)/i }));
    expect(await screen.findByText(/spend cap stopped this draft/i)).toBeVisible();
    const newPaidBtn = screen.getByRole("button", { name: /Start new submission \(new paid model call\)/i });
    expect(newPaidBtn).toBeInTheDocument();
    const firstKey = api.createRun.mock.calls[0][1];

    // Ordinary retry keeps the key.
    fireEvent.click(screen.getByRole("button", { name: /Run live model draft \(calls paid model\)/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    expect(api.createRun.mock.calls[1][1]).toBe(firstKey);

    // Explicit new paid submission replaces the key.
    fireEvent.click(screen.getByRole("button", { name: /Start new submission \(new paid model call\)/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(3));
    expect(api.createRun.mock.calls[2][1]).not.toBe(firstKey);
  });

  it("does not display another tab's approved fingerprint next to preserved dirty revision 1", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    const rev1 = makeCompilation({
      rule: ["if", ["eq", ["var", "spm_unit_size"], 2], true, false],
      open_questions: [],
      checker_warnings: [],
    });
    const rev2Id = "44444444-4444-4444-4444-444444444444";
    const rev2 = makeCompilation({ ...rev1, id: rev2Id, revision: 2, rule: ["if", true, false, true] });
    const rev2Target: ExportBundle["target"] = {
      schema_version: "2026-12-22.v3",
      compilation_id: rev2Id,
      clauses: rev2.clauses,
      rule: rev2.rule,
      open_questions: [],
      context_defaults: { state_code: "MS" },
      output_variable: OUTPUT_VARIABLE,
      input_fields: INPUT_FIELDS,
      rule_text: REQUEST.rule_text,
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "MS",
    };

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ active_compilation_id: COMPILATION_ID, approved_hash: null }));
    api.getCompilation.mockImplementation(async (_r, id) => (id === rev2Id ? rev2 : rev1));

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
    fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), {
      target: { value: '["if", true, 7777, false]' },
    });

    api.getRun.mockResolvedValue(makeRun({ active_compilation_id: rev2Id, approved_hash: APPROVED_HASH }));
    api.getApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: rev2Target });
    await act(async () => {
      capturedOnEvent!(makeStep({ step_type: "CHECK_AST", step_index: 2 }));
    });

    expect(screen.getByText(/no longer the run's active compilation/i)).toBeVisible();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
    expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
  });

  it("recovers an unapproved custom US run in a fresh browser without sending US as state_code and starts picker empty", async () => {
    const comp = makeCompilation({
      rule: ["if", ["eq", ["var", "spm_unit_size"], 2], true, false],
      open_questions: [],
      checker_warnings: [],
    });
    const recoveredTarget: ExportBundle["target"] = {
      schema_version: "2026-12-22.v3",
      compilation_id: comp.id,
      clauses: comp.clauses,
      rule: comp.rule,
      open_questions: [],
      context_defaults: { state_code: "CA" },
      output_variable: OUTPUT_VARIABLE,
      input_fields: INPUT_FIELDS,
      rule_text: REQUEST.rule_text,
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "US",
    };

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ jurisdiction: "US", case_id: null, approved_hash: null }));
    api.getCompilation.mockResolvedValue(comp);
    api.previewApproval.mockImplementation(async (_run, body) => {
      if (body.context_defaults.state_code === "US") {
        throw new ApiClientError(422, "VALIDATION_ERROR", "Not an evaluation state", { reason: "STATE_INVALID" });
      }
      return { approval_hash: APPROVED_HASH, target: recoveredTarget };
    });

    render(<FlipcheckWorkspace />);
    const stateInput = await screen.findByLabelText(/State used in every test/i);
    expect(stateInput).toHaveValue("");
    expect(api.previewApproval).toHaveBeenCalled();
    for (const call of api.previewApproval.mock.calls) {
      expect(call[1].context_defaults.state_code).not.toBe("US");
    }
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
    expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
  });

  it("refetches run on APPROVAL_GATE event and invalidates the old lock when another tab re-approves in a new state", async () => {
    let capturedOnEvent: ((ev: ReturnType<typeof makeStep>) => void) | null = null;
    subscribeRunEvents.mockImplementation((_runId, callbacks) => {
      capturedOnEvent = callbacks.onEvent;
      return () => {};
    });

    const comp = makeCompilation({
      rule: ["if", ["eq", ["var", "spm_unit_size"], 2], true, false],
      open_questions: [],
      checker_warnings: [],
    });
    const msTarget: ExportBundle["target"] = {
      schema_version: "2026-12-22.v3",
      compilation_id: comp.id,
      clauses: comp.clauses,
      rule: comp.rule,
      open_questions: [],
      context_defaults: { state_code: "MS" },
      output_variable: OUTPUT_VARIABLE,
      input_fields: INPUT_FIELDS,
      rule_text: REQUEST.rule_text,
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "MS",
    };

    openUrl(`?run=${RUN_ID}`);
    api.getRun.mockResolvedValue(makeRun({ approved_hash: APPROVED_HASH }));
    api.getCompilation.mockResolvedValue(comp);
    api.getApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target: msTarget });

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approved and locked/i })).toBeVisible();
    await waitFor(() => expect(capturedOnEvent).not.toBeNull());

    const newHash = "b".repeat(64);
    api.getRun.mockResolvedValue(makeRun({ approved_hash: newHash }));
    api.getApproval.mockResolvedValue({
      approval_hash: newHash,
      target: { ...msTarget, context_defaults: { state_code: "GU" } },
    });

    await act(async () => {
      capturedOnEvent!(
        makeStep({
          step_type: "APPROVAL_GATE",
          step_index: 5,
          payload: { approval_hash: newHash, compilation_id: COMPILATION_ID },
        })
      );
    });

    await waitFor(() => expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument());
  });
});
