import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApprovalGatePanel } from "@/components/ApprovalGatePanel";
import { FlipcheckWorkspace } from "@/components/FlipcheckWorkspace";
import { RuleSetupPanel } from "@/components/RuleSetupPanel";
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

import { ApiClientError } from "@/lib/api";

const APPROVED_HASH = "a".repeat(64);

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
  openUrl("");
});

describe("C2 approval integrity: no global autofill", () => {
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

    // No global autofill checkbox or apply action when more than one null outcome exists.
    expect(screen.queryByRole("checkbox", { name: /Use each answer for the matching undecided branch/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Apply .* to the single undecided branch/i })).not.toBeInTheDocument();

    const q1Card = screen.getByText("Q1").closest("div.space-y-2")!;
    const q2Card = screen.getByText("Q2").closest("div.space-y-2")!;
    fireEvent.click(within(q1Card as HTMLElement).getByRole("button", { name: "true" }));
    fireEvent.click(within(q2Card as HTMLElement).getByRole("button", { name: "false" }));

    // Rule AST MUST remain completely untouched with both null branches intact.
    expect(readEditorJson()).toEqual(twoBranchRule);
    expect(screen.getByText(/Multiple branches are undecided/i)).toBeInTheDocument();

    // Reviewer explicitly edits both branches with opposite decisions and sees a diff before saving.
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

    // Unsaved edits block preview and approval until saved.
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
    expect(props.onSaveRevision).toHaveBeenCalledTimes(1);
    expect((props.onSaveRevision as ReturnType<typeof vi.fn>).mock.calls[0][0].rule).toEqual(editedRule);
  });

  it("never touches coalesce sentinels when applying to one unambiguous outer null branch", () => {
    const coalesceRule = [
      "if",
      [
        "le",
        ["var", "ms_ccpp_countable_income"],
        [
          "div",
          [
            "coalesce",
            ["if", ["eq", ["var", "spm_unit_size"], 2], 52034.45, null],
            ["if", ["eq", ["var", "spm_unit_size"], 3], 64277.85, null],
          ],
          12,
        ],
      ],
      true,
      null,
    ];
    expect(findNullBranches(coalesceRule)).toHaveLength(1);

    renderGate({ compilation: makeCompilation({ rule: coalesceRule }) });

    // Answering false does NOT mutate the rule by itself.
    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(readEditorJson()).toEqual(coalesceRule);

    // Explicit single-path apply button appears because there is exactly one unambiguous outcome path.
    const applyBtn = screen.getByRole("button", { name: /Apply false to the single undecided branch/i });
    fireEvent.click(applyBtn);

    const updated = readEditorJson() as unknown[];
    expect(updated[3]).toBe(false);
    // Coalesce sentinels remain strictly null!
    const condition = updated[1] as unknown[];
    const divNode = condition[2] as unknown[];
    const coalesceNode = divNode[1] as unknown[];
    expect((coalesceNode[1] as unknown[])[3]).toBeNull();
    expect((coalesceNode[2] as unknown[])[3]).toBeNull();
    expect(findNullBranches(updated)).toHaveLength(0);
    // Once resolved, no apply button remains.
    expect(screen.queryByRole("button", { name: /Apply .* to the single undecided branch/i })).not.toBeInTheDocument();
  });

  it("does not rewrite the rule on false-to-true answer toggles or overwrite an explicit false branch", () => {
    renderGate({ compilation: makeCompilation({ rule: RULE_WITH_UNDECIDED_BRANCH }) });

    // Click false, then true: rule stays untouched until explicit apply or edit.
    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(readEditorJson()).toEqual(RULE_WITH_UNDECIDED_BRANCH);

    fireEvent.click(screen.getByRole("button", { name: "true" }));
    expect(readEditorJson()).toEqual(RULE_WITH_UNDECIDED_BRANCH);

    // Explicit single-path apply now applies true (not the earlier false).
    fireEvent.click(screen.getByRole("button", { name: /Apply true to the single undecided branch/i }));
    const afterApply = readEditorJson() as unknown[];
    expect(afterApply[3]).toBe(true);

    // Changing the answer back to false afterwards must NOT overwrite the resolved rule branch.
    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect((readEditorJson() as unknown[])[3]).toBe(true);
  });

  it("does not leak first keystroke when typing 1 then 10 into a custom answer", () => {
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

    const input = screen.getByLabelText("Custom answer for Q_NUM");
    fireEvent.change(input, { target: { value: "1" } });
    expect(readEditorJson()).toEqual(numericComp.rule);

    fireEvent.change(input, { target: { value: "10" } });
    expect(readEditorJson()).toEqual(numericComp.rule);

    // Explicit apply uses the full value 10, never the first keystroke 1.
    fireEvent.click(screen.getByRole("button", { name: /Apply 10 to the single undecided branch/i }));
    const updated = readEditorJson() as unknown[];
    expect(updated[3]).toBe(10);

    // Further typing (e.g. 20) must not silently overwrite 10 in the rule.
    fireEvent.change(input, { target: { value: "20" } });
    expect((readEditorJson() as unknown[])[3]).toBe(10);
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
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", approved_hash: APPROVED_HASH }));
    api.getApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target });
    api.getCompilation.mockResolvedValue(unresolvedComp);
    api.createRevision.mockResolvedValue(rev2);
    api.getRun
      .mockResolvedValueOnce(makeRun({ status: "AWAITING_APPROVAL", approved_hash: APPROVED_HASH }))
      .mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", approved_hash: null, active_compilation_id: rev2.id }));

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeEnabled();

    // Editing an answer marks unsaved edits and immediately blocks execution.
    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();

    // Save the still-unresolved revision: allowed, but clears preview and keeps approve/execute disabled.
    fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
    await waitFor(() => expect(api.createRevision).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText(/Revision 2/)).toBeInTheDocument());

    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeDisabled();

    // Checking the acknowledgement enables preview, still requiring a fresh server preview before approve.
    fireEvent.click(
      screen.getByRole("checkbox", { name: "I have read this and want to approve the rule with these parts left open" })
    );
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeEnabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/i })).toBeDisabled();
  });

  it("handles 409 STALE_APPROVAL_HASH on approve without locking or starting execution and clears stale preview", async () => {
    const decided = makeCompilation({
      rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
      open_questions: [],
      checker_warnings: [],
    });
    const target: ExportBundle["target"] = {
      schema_version: "2026-12-22.v3",
      compilation_id: decided.id,
      clauses: decided.clauses,
      rule: decided.rule,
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
    api.getRun.mockResolvedValue(makeRun({ status: "AWAITING_APPROVAL", approved_hash: null }));
    api.getCompilation.mockResolvedValue(decided);
    api.previewApproval.mockResolvedValue({ approval_hash: APPROVED_HASH, target });
    api.approveRun.mockRejectedValue(
      new ApiClientError(409, "STALE_APPROVAL_HASH", "Provided approval_hash does not match the current target.")
    );

    render(<FlipcheckWorkspace />);
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Preview approval fingerprint/i }));
    expect(await screen.findByText(APPROVED_HASH)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Approve and lock this rule/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("STALE_APPROVAL_HASH");
    expect(screen.queryByText(/Approved and locked/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Run the tests/i })).toBeDisabled();
    // Stale preview cleared so the reviewer must request a fresh server preview.
    expect(screen.queryByText(APPROVED_HASH)).not.toBeInTheDocument();
  });
});

describe("C1 UI: evaluation state, synthetic warning, and server validation reasons", () => {
  it("shows the public-text and synthetic-facts warning and validates required state_code on custom setup", async () => {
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

    fireEvent.change(screen.getByLabelText(/Exact official rule text/i), { target: { value: "Rule text here." } });
    fireEvent.change(screen.getByLabelText(/Name of official source/i), { target: { value: "Manual 1" } });
    fireEvent.change(screen.getByLabelText(/Official web link/i), { target: { value: "https://example.com/rule" } });
    fireEvent.change(screen.getByLabelText(/Exact excerpt from that source/i), { target: { value: "Rule text here." } });

    // Select output variable and a non-state input field (no state_code yet).
    fireEvent.click(screen.getByRole("button", { name: /ms_ccpp_income_eligible/i }));
    fireEvent.click(screen.getByRole("button", { name: /ms_ccpp_countable_income/i }));

    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("STATE_REQUIRED");
    expect(onStartRun).not.toHaveBeenCalled();

    // Unsupported jurisdiction code is rejected with STATE_INVALID.
    fireEvent.click(screen.getByRole("button", { name: /Add state or territory/i }));
    fireEvent.change(screen.getByLabelText(/Rule jurisdiction/i), { target: { value: "ZZ" } });
    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("STATE_INVALID");
    expect(onStartRun).not.toHaveBeenCalled();
  });

  it("explains when the evaluation state differs from jurisdiction and rejects unsupported codes", () => {
    renderGate({
      run: makeRun({ jurisdiction: "MS" }),
      compilation: makeCompilation({ rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2], open_questions: [], checker_warnings: [] }),
    });

    const stateInput = screen.getByLabelText(/State used in every test/i);
    fireEvent.change(stateInput, { target: { value: "NJ" } });
    expect(screen.getByText(/differs from rule jurisdiction \(MS\)/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeEnabled();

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
    api.createRun.mockRejectedValueOnce(
      new ApiClientError(422, "VALIDATION_ERROR", "Validation failed.", { reason })
    );

    render(<FlipcheckWorkspace />);
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(reason);
    expect(alert).toHaveTextContent(pattern);
  });
});

describe("C4 UI: saved vs paid live actions, cached miss, and idempotency key reuse", () => {
  it("distinguishes saved walkthrough from live draft and states the live action calls a paid model", async () => {
    render(<FlipcheckWorkspace />);
    const savedBtn = await screen.findByRole("button", { name: /View saved walkthrough/i });
    const liveBtn = screen.getByRole("button", { name: /Draft rule clauses live.*paid model/i });
    expect(savedBtn).toBeInTheDocument();
    expect(liveBtn).toBeInTheDocument();
    expect(savedBtn.className).not.toBe(liveBtn.className);
    expect(liveBtn).toHaveTextContent(/paid model/i);
  });

  it("explains 422 CACHED_PRESET_MISS without auto-retrying live and offers an explicit live draft with a new key", async () => {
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
    expect(alert).toHaveTextContent(/no run was created/i);
    // Must NEVER retry live automatically!
    expect(api.createRun).toHaveBeenCalledTimes(1);
    const firstKey = api.createRun.mock.calls[0][1];
    expect(api.createRun.mock.calls[0][0].use_cached_preset).toBe(true);

    // Clicking the explicit live draft button sends use_cached_preset=false with a NEW idempotency key.
    fireEvent.click(screen.getByRole("button", { name: /Start live draft \(calls paid model\)/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(2));
    const secondPayload = api.createRun.mock.calls[1][0];
    const secondKey = api.createRun.mock.calls[1][1];
    expect(secondPayload.use_cached_preset).toBe(false);
    expect(secondKey).not.toBe(firstKey);
  });

  it("reuses the same idempotency key across transport retries and replaces it on changed body or new submission", async () => {
    api.createRun
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(makeRun());

    render(<FlipcheckWorkspace />);
    const savedBtn = await screen.findByRole("button", { name: /View saved walkthrough/i });
    fireEvent.click(savedBtn);

    await screen.findByRole("alert");
    expect(api.createRun).toHaveBeenCalledTimes(1);
    const retryKey1 = api.createRun.mock.calls[0][1];

    // Retry with identical payload after transport failure -> SAME key!
    fireEvent.click(screen.getByRole("button", { name: /View saved walkthrough/i }));
    expect(await screen.findByText("3. Review the rule, then approve it")).toBeInTheDocument();
    expect(api.createRun).toHaveBeenCalledTimes(2);
    const retryKey2 = api.createRun.mock.calls[1][1];
    expect(retryKey2).toBe(retryKey1);

    // Start over and submit the same example as a brand-new submission -> NEW key!
    api.createRun.mockResolvedValueOnce(makeRun());
    fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/i }));
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(3));
    const newSubmissionKey = api.createRun.mock.calls[2][1];
    expect(newSubmissionKey).not.toBe(retryKey1);

    // Transport failure followed by changed body (switching saved -> live) -> NEW key!
    api.createRun.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    api.createRun.mockResolvedValueOnce(makeRun({ data_origin: "LIVE_ENGINE" }));
    fireEvent.click(screen.getByRole("button", { name: /Start over with a new rule/i }));
    fireEvent.click(await screen.findByRole("button", { name: /View saved walkthrough/i }));
    await screen.findByRole("alert");
    const savedFailKey = api.createRun.mock.calls[3][1];

    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses live/i }));
    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(5));
    const changedBodyKey = api.createRun.mock.calls[4][1];
    expect(changedBodyKey).not.toBe(savedFailKey);
  });
});
