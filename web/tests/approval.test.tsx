import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApprovalGatePanel } from "@/components/ApprovalGatePanel";
import type { SuggestedPresetRevision } from "@/lib/types";
import { INPUT_FIELDS, SOURCES, makeCompilation, makeRun } from "./fixtures";

type PanelProps = React.ComponentProps<typeof ApprovalGatePanel>;

function renderPanel(overrides: Partial<PanelProps> = {}) {
  const props: PanelProps = {
    run: makeRun(),
    sources: SOURCES,
    inputFields: INPUT_FIELDS,
    compilation: makeCompilation(),
    approvalPreview: null,
    lastLockedHash: null,
    busy: false,
    errorMsg: null,
    onSaveRevision: vi.fn(async () => {}),
    onPreviewApproval: vi.fn(async () => {}),
    onApprove: vi.fn(async () => {}),
    ...overrides,
  };
  return { props, ...render(<ApprovalGatePanel {...props} />) };
}

const previewButton = () => screen.getByRole("button", { name: /Preview approval fingerprint/i });

describe("undecided-branch warning sits beside the approve button (F9)", () => {
  it("shows the warning in the approval box, not under the 'not yet matched' heading", () => {
    renderPanel();
    const warning = screen.getByRole("note", { name: "Warnings to read before approving" });
    expect(warning).toHaveTextContent("1 part of this rule is still undecided.");
    expect(warning).toHaveTextContent(/left out of the comparison with the engine instead of being tested/);
    expect(warning).toHaveTextContent("1 question above is still unanswered.");

    const unmatchedHeading = screen.getByText(/Parts of the official text not yet matched \(0\)/);
    const unmatchedBox = unmatchedHeading.closest("div")!.parentElement!;
    expect(unmatchedBox).not.toHaveTextContent(/undecided/i);
    expect(unmatchedBox).toHaveTextContent("Every official sentence is matched to a quoted clause.");

    // The warning and the approve button are in the same box.
    const approveBox = warning.closest("div.space-y-2")!;
    expect(within(approveBox as HTMLElement).getByRole("button", { name: /Approve and lock this rule/ })).toBeInTheDocument();
  });
});

describe("a person is never left unable to approve (F1)", () => {
  it("lets the person approve with open parts after reading the warning", () => {
    const { props } = renderPanel();
    expect(previewButton()).toBeDisabled();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "I have read this and want to approve the rule with these parts left open" })
    );
    expect(previewButton()).toBeEnabled();
    fireEvent.click(previewButton());
    expect(props.onPreviewApproval).toHaveBeenCalledWith(props.compilation.id, "MS");
  });

  it("does not treat a null inside a lookup as an undecided branch", () => {
    renderPanel({
      compilation: makeCompilation({
        rule: [
          "le",
          ["var", "ms_ccpp_countable_income"],
          ["coalesce", ["if", ["eq", ["var", "spm_unit_size"], 2], 4336.2, null], 5000],
        ],
        open_questions: [],
        checker_warnings: [],
      }),
    });
    expect(screen.queryByRole("note", { name: "Warnings to read before approving" })).not.toBeInTheDocument();
    expect(previewButton()).toBeEnabled();
  });

  it("can still approve when the server keeps a question open for a lookup null the answer controls cannot fill", () => {
    renderPanel({
      compilation: makeCompilation({
        rule: [
          "le",
          ["var", "ms_ccpp_countable_income"],
          ["coalesce", ["if", ["eq", ["var", "spm_unit_size"], 2], 4336.2, null], 5000],
        ],
        open_questions: [
          { id: "Q_AUTO_1", prompt: "Answered earlier", default_assumption: "", resolved_value: false, affected_clause_ids: [] },
          { id: "Q_AUTO_2", prompt: "Asked again by the server", default_assumption: "", resolved_value: null, affected_clause_ids: [] },
        ],
        checker_warnings: ["1 open question(s) await human resolution"],
      }),
    });
    const warning = screen.getByRole("note", { name: "Warnings to read before approving" });
    expect(warning).toHaveTextContent("1 question above is still unanswered.");
    expect(warning).not.toHaveTextContent(/undecided/);
    expect(previewButton()).toBeDisabled();
    fireEvent.click(within(warning).getByRole("checkbox"));
    expect(previewButton()).toBeEnabled();
  });

  it("points to unmatched official text beside the approve button without repeating each sentence", () => {
    renderPanel({
      compilation: makeCompilation({
        rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
        open_questions: [],
        unmapped_sentences: [
          { index: 1, reason: "Not covered by a quoted clause" },
          { index: 3, reason: "Table heading" },
        ],
        checker_warnings: [
          "unmapped operative sentence 1: Be under the age of 13",
          "unmapped operative sentence 3: Income limits",
          "2 unmapped sentence(s) flagged for human review",
        ],
      }),
    });
    const warning = screen.getByRole("note", { name: "Warnings to read before approving" });
    expect(warning).toHaveTextContent("2 parts of the official text are not matched to any clause of this rule.");
    expect(warning).not.toHaveTextContent(/unmapped operative sentence/);
    // Unmatched text is information, not something to acknowledge: approval is not held back.
    expect(screen.queryByRole("checkbox", { name: /approve the rule with these parts left open/ })).not.toBeInTheDocument();
    expect(previewButton()).toBeEnabled();
  });

  it("still refuses approval while the automatic checks fail, and says why", () => {
    renderPanel({
      compilation: makeCompilation({
        checker_valid: false,
        checker_warnings: ["compile error: unknown field foo", "1 open question(s) await human resolution"],
      }),
    });
    expect(screen.getByText("This rule cannot be approved yet")).toBeInTheDocument();
    expect(screen.queryByRole("note", { name: "Warnings to read before approving" })).not.toBeInTheDocument();
    expect(screen.getByText("compile error: unknown field foo")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /approve the rule with these parts left open/ })).not.toBeInTheDocument();
    expect(previewButton()).toBeDisabled();
  });
});

describe("suggested correction button (D5)", () => {
  const suggestion: SuggestedPresetRevision = {
    note: "Written during development by an AI coding agent after testing the calculator. Post-hoc review artifact.",
    approval_text: "25 if married filing separately, otherwise 50.",
    rule: ["if", ["var", "eligible"], ["if", ["eq", ["var", "filing_status"], "SEPARATE"], 25, 50], 0],
  };

  it("is not shown when the example has no suggested correction", () => {
    renderPanel({ suggestedRevision: null });
    expect(screen.queryByRole("button", { name: /Load the suggested correction/ })).not.toBeInTheDocument();
  });

  it("loads the correction into the editor with its note, without saving or approving", () => {
    const { props } = renderPanel({ suggestedRevision: suggestion });
    const region = screen.getByRole("region", { name: "Suggested correction for this example" });
    expect(region).toHaveTextContent("Suggested correction (written by an AI coding agent during development)");
    expect(region).toHaveTextContent("Written during development by an AI coding agent after testing the calculator.");
    expect(region).not.toHaveTextContent(/hand-written|by a person/i);
    expect(region).toHaveTextContent("Nothing is saved or approved until you press “Save my revision”");

    fireEvent.click(within(region).getByRole("button", { name: "Load the suggested correction into the editor" }));

    expect(props.onSaveRevision).not.toHaveBeenCalled();
    expect(props.onPreviewApproval).not.toHaveBeenCalled();
    expect(props.onApprove).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("not saved and not approved yet");
    expect(screen.getByText(/Unsaved edits: save your revision/)).toBeInTheDocument();
    expect(JSON.parse((screen.getByLabelText(/Advanced rule logic JSON/) as HTMLTextAreaElement).value)).toEqual(
      suggestion.rule
    );
    // Approval stays locked until the person saves and approves.
    expect(previewButton()).toBeDisabled();
    expect(screen.getByRole("button", { name: /Approve and lock this rule/ })).toBeDisabled();
  });

  it("sends the correction only when the person presses save", () => {
    const { props } = renderPanel({ suggestedRevision: suggestion });
    fireEvent.click(screen.getByRole("button", { name: "Load the suggested correction into the editor" }));
    fireEvent.click(screen.getByRole("button", { name: "Save my revision" }));
    expect(props.onSaveRevision).toHaveBeenCalledTimes(1);
    const payload = (props.onSaveRevision as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(payload.rule).toEqual(suggestion.rule);
    expect(payload.base_compilation_id).toBe(props.compilation.id);
    // The correction decides the open branch, so its text is recorded as the answer to the open question.
    expect(payload.open_questions[0].resolved_value).toBe(suggestion.approval_text);
  });

  it("says who wrote the rule after a person saves the suggested correction", () => {
    renderPanel({
      suggestedRevision: suggestion,
      compilation: makeCompilation({ revision: 2, source_origin: "HUMAN_REVISION", rule: suggestion.rule }),
    });
    expect(
      screen.getByText(/Revision 2 · suggested rule written by an AI coding agent, accepted and saved by a person/)
    ).toBeInTheDocument();
  });

  it("credits the person when the saved rule differs from the suggested correction", () => {
    renderPanel({
      suggestedRevision: suggestion,
      compilation: makeCompilation({ revision: 2, source_origin: "HUMAN_REVISION", rule: ["var", "eligible"] }),
    });
    expect(screen.getByText(/Revision 2 · edited and saved by a person/)).toBeInTheDocument();
  });

  it("is hidden once the run can no longer be edited", () => {
    renderPanel({ suggestedRevision: suggestion, run: makeRun({ status: "COMPLETE", approved_hash: "a".repeat(64) }) });
    expect(screen.queryByRole("button", { name: /Load the suggested correction/ })).not.toBeInTheDocument();
  });
});

describe("approval state after a page reload (D1, R2-1)", () => {
  it("shows the lock when the server approval matches the rule and state on screen, and breaks it on state edit", () => {
    const comp = makeCompilation();
    const hash = "c".repeat(64);
    renderPanel({
      run: makeRun({ approved_hash: hash, jurisdiction: "NJ" }),
      compilation: comp,
      initialStateCode: "NY",
      approvalPreview: {
        approval_hash: hash,
        target: {
          schema_version: "2026-12-22.v3",
          compilation_id: comp.id,
          clauses: comp.clauses,
          rule: comp.rule,
          open_questions: comp.open_questions,
          context_defaults: { state_code: "NY" },
          output_variable: { name: "ms_ccpp_income_eligible", entity: "spm_unit", type: "bool", definition: "Eligible" },
          input_fields: INPUT_FIELDS,
          rule_text: "Rule text",
          sources: SOURCES,
          period: "2026-10",
          jurisdiction: "NJ",
        },
      },
    });
    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("NY");
    expect(screen.getAllByText(/Approved and locked/).length).toBeGreaterThan(0);
    expect(screen.getByText(/fingerprint cccccccccccc/)).toBeInTheDocument();
    // Changing the state afterwards means the shown state is no longer what was approved.
    fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "NJ" } });
    expect(screen.getByText(/Approval no longer matches this rule/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approved and locked/ })).not.toBeInTheDocument();
  });

  it("never shows Approved and locked when server approval cannot be confirmed for the screen state", () => {
    renderPanel({ run: makeRun({ approved_hash: "c".repeat(64) }), approvalPreview: null });
    expect(screen.queryByText(/Approved and locked/)).not.toBeInTheDocument();
    expect(screen.getByText(/Could not confirm the approved state from the server/)).toBeInTheDocument();
  });

  it("starts from the state that was approved", () => {
    renderPanel({ run: makeRun({ approved_hash: "c".repeat(64), jurisdiction: "US" }), initialStateCode: "NJ" });
    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("NJ");
  });

  it("labels who wrote the revision and shows its note", () => {
    renderPanel({
      compilation: makeCompilation({
        source_origin: "HUMAN_REVISION",
        notes: "Written during development by an AI coding agent; no model call was made in this run.",
      }),
    });
    expect(screen.getByText(/Revision 1 · written by an AI coding agent during development/)).toBeInTheDocument();
    expect(screen.getByText("Note saved with this rule:")).toBeInTheDocument();
    expect(screen.getByText(/no model call was made in this run/)).toBeInTheDocument();
  });

  it("does not overwrite a user's state_code edit when initialStateCode arrives later", () => {
    const comp = makeCompilation();
    const hash = "c".repeat(64);
    const onStateCodeChange = vi.fn();
    const target = {
      schema_version: "2026-12-22.v3",
      compilation_id: comp.id,
      clauses: comp.clauses,
      rule: comp.rule,
      open_questions: comp.open_questions,
      context_defaults: { state_code: "NY" },
      output_variable: { name: "ms_ccpp_income_eligible", entity: "spm_unit", type: "bool" as const, definition: "Eligible" },
      input_fields: INPUT_FIELDS,
      rule_text: "Rule text",
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "NJ",
    };
    const { props, rerender } = renderPanel({
      run: makeRun({ approved_hash: hash, jurisdiction: "NJ" }),
      compilation: comp,
      initialStateCode: null,
      approvalPreview: null,
      onStateCodeChange,
    });

    fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "CA" } });
    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("CA");
    onStateCodeChange.mockClear();

    // Late async server sync supplies the approved NY target after the user already edited state_code.
    rerender(
      <ApprovalGatePanel
        {...props}
        initialStateCode="NY"
        approvalPreview={{ approval_hash: hash, target }}
      />
    );

    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("CA");
    expect(onStateCodeChange).not.toHaveBeenCalledWith("NY");
    expect(screen.queryByRole("button", { name: /Approved and locked/ })).not.toBeInTheDocument();
  });

  it("does not wipe unsaved edits when the same compilation id is re-fetched", () => {
    const comp = makeCompilation();
    const hash = "c".repeat(64);
    const onUnsavedEditsChange = vi.fn();
    const { props, rerender } = renderPanel({
      run: makeRun({ approved_hash: hash }),
      compilation: comp,
      onUnsavedEditsChange,
    });

    fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
    const editor = screen.getByLabelText(/Advanced rule logic JSON/i);
    fireEvent.change(editor, { target: { value: '["le", ["var", "income"], 999]' } });
    expect(onUnsavedEditsChange).toHaveBeenLastCalledWith(true);
    onUnsavedEditsChange.mockClear();

    // Re-fetch returns a new object reference for the exact same compilation id.
    rerender(
      <ApprovalGatePanel
        {...props}
        compilation={{ ...comp, clauses: [...comp.clauses], open_questions: [...comp.open_questions] }}
      />
    );

    expect(editor).toHaveValue('["le", ["var", "income"], 999]');
    expect(onUnsavedEditsChange).not.toHaveBeenCalledWith(false);
    expect(screen.getByText(/Unsaved edits: save your revision/)).toBeInTheDocument();
  });

  it("does not overwrite state_code when initialStateCode arrives while edits are unsaved (R3-3)", () => {
    const comp = makeCompilation();
    const hash = "c".repeat(64);
    const target = {
      schema_version: "2026-12-22.v3",
      compilation_id: comp.id,
      clauses: comp.clauses,
      rule: comp.rule,
      open_questions: comp.open_questions,
      context_defaults: { state_code: "NY" },
      output_variable: { name: "ms_ccpp_income_eligible", entity: "spm_unit", type: "bool" as const, definition: "Eligible" },
      input_fields: INPUT_FIELDS,
      rule_text: "Rule text",
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "NJ",
    };
    const { props, rerender } = renderPanel({
      run: makeRun({ approved_hash: hash, jurisdiction: "NJ" }),
      compilation: comp,
      initialStateCode: null,
      approvalPreview: null,
    });

    // User edits the rule logic (unsaved edits) without touching the state_code input.
    fireEvent.click(screen.getByRole("button", { name: /Edit advanced rule logic/i }));
    fireEvent.change(screen.getByLabelText(/Advanced rule logic JSON/i), {
      target: { value: '["le", ["var", "income"], 777]' },
    });
    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("NJ");

    // Delayed server sync supplies NY while rule edits are unsaved.
    rerender(
      <ApprovalGatePanel
        {...props}
        initialStateCode="NY"
        approvalPreview={{ approval_hash: hash, target }}
      />
    );

    expect(screen.getByLabelText(/State used in every test/i)).toHaveValue("NJ");
  });

  it("keeps userEditedStateRef set when onApprove fails so later syncs cannot overwrite the edit (R3-4)", async () => {
    const comp = makeCompilation({
      rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
      open_questions: [],
      checker_warnings: [],
    });
    const caHash = "f".repeat(64);
    const onApprove = vi.fn(async () => false);
    const caTarget = {
      schema_version: "2026-12-22.v3",
      compilation_id: comp.id,
      clauses: comp.clauses,
      rule: comp.rule,
      open_questions: [],
      context_defaults: { state_code: "CA" },
      output_variable: { name: "ms_ccpp_income_eligible", entity: "spm_unit", type: "bool" as const, definition: "Eligible" },
      input_fields: INPUT_FIELDS,
      rule_text: "Rule text",
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "NJ",
    };
    const { props, rerender } = renderPanel({
      run: makeRun({ approved_hash: null, jurisdiction: "NJ" }),
      compilation: comp,
      initialStateCode: null,
      approvalPreview: { approval_hash: caHash, target: caTarget },
      onApprove,
    });

    const stateInput = screen.getByLabelText(/State used in every test/i);
    fireEvent.change(stateInput, { target: { value: "CA" } });
    expect(stateInput).toHaveValue("CA");

    const approveBtn = screen.getByRole("button", { name: /Approve and lock this rule/i });
    expect(approveBtn).toBeEnabled();
    fireEvent.click(approveBtn);
    expect(onApprove).toHaveBeenCalledWith(comp.id, caHash, "CA", "human_reviewer");
    await Promise.resolve();

    // A later initialStateCode sync must NOT overwrite the user's CA edit because approve failed.
    rerender(<ApprovalGatePanel {...props} initialStateCode="NY" />);
    expect(stateInput).toHaveValue("CA");
  });

  it("clears userEditedStateRef after onApprove resolves true (R3-4)", async () => {
    const comp = makeCompilation({
      rule: ["le", ["var", "ms_ccpp_countable_income"], 4336.2],
      open_questions: [],
      checker_warnings: [],
    });
    const caHash = "f".repeat(64);
    const onApprove = vi.fn(async () => true);
    const caTarget = {
      schema_version: "2026-12-22.v3",
      compilation_id: comp.id,
      clauses: comp.clauses,
      rule: comp.rule,
      open_questions: [],
      context_defaults: { state_code: "CA" },
      output_variable: { name: "ms_ccpp_income_eligible", entity: "spm_unit", type: "bool" as const, definition: "Eligible" },
      input_fields: INPUT_FIELDS,
      rule_text: "Rule text",
      sources: SOURCES,
      period: "2026-10",
      jurisdiction: "NJ",
    };
    const { props, rerender } = renderPanel({
      run: makeRun({ approved_hash: null, jurisdiction: "NJ" }),
      compilation: comp,
      initialStateCode: null,
      approvalPreview: { approval_hash: caHash, target: caTarget },
      onApprove,
    });

    const stateInput = screen.getByLabelText(/State used in every test/i);
    fireEvent.change(stateInput, { target: { value: "CA" } });
    fireEvent.click(screen.getByRole("button", { name: /Approve and lock this rule/i }));
    await Promise.resolve();
    await Promise.resolve();

    rerender(<ApprovalGatePanel {...props} initialStateCode="NY" />);
    expect(stateInput).toHaveValue("NY");
  });
});
