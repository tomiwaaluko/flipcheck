import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgplFooter } from "@/components/AgplSourceBar";
import { ApprovalGatePanel } from "@/components/ApprovalGatePanel";
import { ExecutionFindingsPanel } from "@/components/ExecutionFindingsPanel";
import { HonestyBanner } from "@/components/HonestyBanner";
import { RuleSetupPanel } from "@/components/RuleSetupPanel";
import type {
  CompilationResponse,
  FindingRow,
  RunResponse,
  SourceExcerpt,
  SourceOfferResponse,
} from "@/lib/types";

const BASE_RUN: RunResponse = {
  id: "11111111-1111-1111-1111-111111111111",
  status: "AWAITING_APPROVAL",
  case_id: "R12",
  jurisdiction: "MS",
  period: "2026-10",
  active_compilation_id: "22222222-2222-2222-2222-222222222222",
  approved_hash: null,
  total_cost_usd: "0.015000",
  data_origin: "LIVE_ENGINE",
  preset_disclosure: "Known, already-fixed defect · 1 post-hoc correction written by an AI coding agent · not an accuracy result",
  created_at: "2026-12-22T20:00:00Z",
  updated_at: "2026-12-22T20:00:00Z",
};

const BASE_SOURCES: SourceExcerpt[] = [
  {
    citation: "MS CCPP Policy Manual <script>alert(1)</script>",
    url: "javascript:alert('xss')",
    accessed: "2026-12-22",
    text: "Income limit for size 2 is $52,034.45. <img src=x onerror=alert(1)>",
  },
];

const BASE_COMPILATION: CompilationResponse = {
  id: "22222222-2222-2222-2222-222222222222",
  run_id: BASE_RUN.id,
  revision: 1,
  source_origin: "LLM_DRAFT",
  abstain: false,
  abstain_reason: "",
  clauses: [
    {
      id: "C3",
      type: "threshold",
      quote: "$52,034.45",
      fields: ["ms_ccpp_countable_income", "spm_unit_size"],
    },
  ],
  rule: [
    "if",
    [
      "le",
      ["var", "ms_ccpp_countable_income"],
      ["div", ["coalesce", ["if", ["eq", ["var", "spm_unit_size"], 2], 52034.45, null]], 12],
    ],
    true,
    null,
  ],
  open_questions: [
    {
      id: "Q_AUTO_1",
      prompt: "Rule leaves outcome undecided (when condition does not hold) involving ms_ccpp_countable_income, spm_unit_size. What should it return?",
      default_assumption: "Specify the expected value (e.g., false or 0) for this branch.",
      resolved_value: null,
      affected_clause_ids: ["C3"],
    },
  ],
  unmapped_sentences: [
    {
      index: 1,
      reason: "Operative sentence not covered by quoted clauses",
    },
  ],
  notes: "",
  checker_valid: true,
  checker_warnings: ["1 open question(s) await human resolution"],
  created_at: "2026-12-22T20:00:00Z",
};

describe("HonestyBanner and AGPL Source Offer", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("says the benchmark report link is not published yet when no URL is configured", () => {
    vi.stubEnv("NEXT_PUBLIC_HELDOUT_URL", "");
    render(<HonestyBanner />);
    expect(screen.getByText(/No accuracy claim/i)).toBeInTheDocument();
    expect(screen.getByText(/Held-out benchmark report link is not published yet/i)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /held-out benchmark report/i })).not.toBeInTheDocument();
  });

  it("renders the benchmark report link only when a safe https URL is configured", () => {
    const configuredUrl = "https://example.com/published/heldout-report";
    vi.stubEnv("NEXT_PUBLIC_HELDOUT_URL", configuredUrl);
    render(<HonestyBanner />);
    const link = screen.getByRole("link", { name: /held-out benchmark report/i });
    expect(link).toHaveAttribute("href", configuredUrl);
    expect(screen.queryByText(/link is not published yet/i)).not.toBeInTheDocument();
  });

  it("opens AGPL-3.0 source offer modal with only https links", () => {
    const offer: SourceOfferResponse = {
      license: "AGPL-3.0-only",
      git_sha: "abc1234",
      repo_archive_url: "https://source.example/flipcheck/archive/abc1234.tar.gz",
      dockerfile_url: "https://source.example/flipcheck/blob/abc1234/Dockerfile",
      requirements_lock_url: "https://source.example/flipcheck/blob/abc1234/requirements.lock",
      acknowledgments_url: "https://source.example/flipcheck/blob/abc1234/ACKNOWLEDGMENTS.md",
      upstream_packages: [
        {
          name: "policyengine-us",
          version: "2.239.23",
          license: "AGPL-3.0-only",
          source_archive_url: "https://github.com/PolicyEngine/policyengine-us/archive/test.tar.gz",
        },
      ],
    };

    render(<AgplFooter sourceOffer={offer} sourceError={null} onRetry={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /License & source code/i }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("abc1234")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Repository Source Archive/i })).toHaveAttribute(
      "href",
      offer.repo_archive_url
    );
    const upstreamArchiveLink = screen.getByRole("link", { name: /^Source Archive$/i });
    expect(upstreamArchiveLink).toHaveClass("shrink-0", "whitespace-nowrap");
    expect(upstreamArchiveLink).not.toHaveClass("break-all");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: /Close source offer dialog/i }));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says deployment source links are not published yet when the API returns empty fields", () => {
    const offer: SourceOfferResponse = {
      license: "AGPL-3.0-only",
      git_sha: "abc1234",
      repo_archive_url: "",
      dockerfile_url: "",
      requirements_lock_url: "",
      acknowledgments_url: "",
      upstream_packages: [
        {
          name: "policyengine-us",
          version: "2.239.23",
          license: "AGPL-3.0-only",
          source_archive_url: "https://github.com/PolicyEngine/policyengine-us/archive/test.tar.gz",
        },
      ],
    };

    render(<AgplFooter sourceOffer={offer} sourceError={null} onRetry={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /License & source code/i }));
    expect(screen.getAllByText(/source link is not published yet/i)).toHaveLength(4);
    expect(screen.queryByRole("link", { name: /Repository Source Archive/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Dockerfile/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /requirements\.lock/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /ACKNOWLEDGMENTS\.md/i })).not.toBeInTheDocument();
  });
});

describe("RuleSetupPanel honest empty presets state", () => {
  it("shows honest message when API returns zero presets instead of inventing traces", () => {
    render(
      <RuleSetupPanel
        presets={[]}
        presetsLoading={false}
        presetsError={null}
        engineVars={null}
        engineVarsLoading={false}
        engineVarsError={null}
        submitting={false}
        submitError={null}
        onRetryBootstrap={() => {}}
        onStartRun={async () => {}}
      />
    );
    expect(screen.getByText(/No example rules are available yet/i)).toBeInTheDocument();
  });

  it("disables native HTML validation on the custom rule form so inline alert renders with default https:// URL (R3-1)", () => {
    const { container } = render(
      <RuleSetupPanel
        presets={[]}
        presetsLoading={false}
        presetsError={null}
        engineVars={null}
        engineVarsLoading={false}
        engineVarsError={null}
        submitting={false}
        submitError={null}
        onRetryBootstrap={() => {}}
        onStartRun={async () => {}}
      />
    );
    fireEvent.click(screen.getByRole("tab", { name: "Paste a rule" }));
    const form = container.querySelector("form");
    expect(form).not.toBeNull();
    expect(form).toHaveAttribute("novalidate");

    fireEvent.click(screen.getByRole("button", { name: /Draft rule clauses/i }));
    expect(screen.getByRole("alert")).toHaveTextContent("Paste the exact official rule text first.");
  });
});

describe("ApprovalGatePanel security, thresholds, and stale-edit lock", () => {
  it("renders untrusted text safely as plain text, blocks javascript URLs, and shows compiled thresholds", () => {
    const { container } = render(
      <ApprovalGatePanel
        run={BASE_RUN}
        sources={BASE_SOURCES}
        inputFields={[
          {
            name: "ms_ccpp_countable_income",
            entity: "spm_unit",
            type: "float",
            unit: "USD/month",
            definition: "Income",
          },
          {
            name: "spm_unit_size",
            entity: "spm_unit",
            type: "int",
            unit: "count",
            definition: "Size",
          },
        ]}
        compilation={BASE_COMPILATION}
        approvalPreview={null}
        lastLockedHash={null}
        busy={false}
        errorMsg={null}
        onSaveRevision={async () => {}}
        onPreviewApproval={async () => {}}
        onApprove={async () => {}}
      />
    );

    // No <script> or <img> injected into DOM
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    // javascript: URL is NOT rendered as an anchor link
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(screen.getByText(/Non-HTTPS URL \(not linked\)/i)).toBeInTheDocument();

    // Threshold displayed beside quote
    expect(screen.getByText(/\$52,034\.45 \/ 12 = \$4,336\.20\/mo/i)).toBeInTheDocument();
    // Unmapped sentence warning visible
    expect(screen.getByText(/Sentence #1/i)).toBeInTheDocument();
    // Highlight is a real keyboard-focusable button, not a click-only mark/div
    expect(screen.getByRole("button", { name: /C3 \$52,034\.45/i })).toBeInTheDocument();
    // An unanswered question keeps approval locked until the person answers it or knowingly accepts it
    expect(screen.getByRole("note", { name: "Warnings to read before approving" })).toHaveTextContent(
      "1 question above is still unanswered."
    );
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
  });

  it("allows approval preview once every open question is resolved and the checker is valid", () => {
    const resolvedRule = JSON.parse(JSON.stringify(BASE_COMPILATION.rule)) as unknown[];
    resolvedRule[3] = false;
    const resolvedCompilation: CompilationResponse = {
      ...BASE_COMPILATION,
      revision: 2,
      source_origin: "HUMAN_REVISION",
      rule: resolvedRule,
      open_questions: [{ ...BASE_COMPILATION.open_questions[0], resolved_value: false }],
    };

    render(
      <ApprovalGatePanel
        run={BASE_RUN}
        sources={BASE_SOURCES}
        inputFields={[]}
        compilation={resolvedCompilation}
        approvalPreview={null}
        lastLockedHash={null}
        busy={false}
        errorMsg={null}
        onSaveRevision={async () => {}}
        onPreviewApproval={async () => {}}
        onApprove={async () => {}}
      />
    );

    // Nothing is left open, so no acknowledgement is asked for; the unmatched sentence is still pointed out.
    expect(screen.queryByRole("checkbox", { name: /approve the rule with these parts left open/ })).not.toBeInTheDocument();
    expect(screen.getByRole("note", { name: "Warnings to read before approving" })).toHaveTextContent(
      "1 part of the official text is not matched to any clause of this rule."
    );
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeEnabled();
  });

  it("marks unsaved edits after approval and blocks re-approval until saved", () => {
    const lockedHash = "a".repeat(64);
    const lockedRun: RunResponse = { ...BASE_RUN, approved_hash: lockedHash };
    const preview = {
      approval_hash: lockedHash,
      target: {
        schema_version: "2026-12-22.v3",
        compilation_id: BASE_COMPILATION.id,
        clauses: BASE_COMPILATION.clauses,
        rule: BASE_COMPILATION.rule,
        open_questions: BASE_COMPILATION.open_questions,
        context_defaults: { state_code: "MS" },
        output_variable: {
          name: "ms_ccpp_income_eligible",
          entity: "spm_unit",
          type: "bool" as const,
          definition: "Eligible",
        },
        input_fields: [],
        rule_text: "test",
        sources: BASE_SOURCES,
        period: "2026-10",
        jurisdiction: "MS",
      },
    };

    render(
      <ApprovalGatePanel
        run={lockedRun}
        sources={BASE_SOURCES}
        inputFields={[]}
        compilation={BASE_COMPILATION}
        approvalPreview={preview}
        lastLockedHash={lockedHash}
        busy={false}
        errorMsg={null}
        onSaveRevision={async () => {}}
        onPreviewApproval={async () => {}}
        onApprove={async () => {}}
      />
    );

    expect(screen.getAllByText(/Approved and locked/i).length).toBeGreaterThan(0);
    expect(screen.getByText(/fingerprint aaaaaaaaaaaa/i)).toBeInTheDocument();
    // Changing the locked state context makes the visible lock stale even before clause edits.
    fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "NJ" } });
    expect(screen.getByText(/Approval no longer matches this rule/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/State used in every test/i), { target: { value: "MS" } });
    expect(screen.getAllByText(/Approved and locked/i).length).toBeGreaterThan(0);
    // Answer the generated question -> triggers unsaved edit state and disables approval preview until the revision is saved
    fireEvent.click(screen.getByRole("button", { name: "false" }));
    expect(screen.getByText(/Unsaved edits: save your revision/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Preview approval fingerprint/i })).toBeDisabled();
  });
});

describe("ExecutionFindingsPanel badges and disclosures", () => {
  it("renders NEEDS REVIEW, KNOWN HISTORICAL FIX badges and preset disclosure", () => {
    const findings: FindingRow[] = [
      {
        id: "f1",
        pair_id: "pair-0000",
        changed_field: "ms_ccpp_countable_income",
        left_inputs: { ms_ccpp_countable_income: 4336.2, spm_unit_size: 2, state_code: "MS" },
        right_inputs: { ms_ccpp_countable_income: 4337.2, spm_unit_size: 2, state_code: "MS" },
        expected_left: true,
        expected_right: false,
        engine_outputs: {
          "2.239.23": { left: true, right: false },
          "2.239.12": { left: false, right: false },
        },
        review_label: "KNOWN_HISTORICAL_FIX",
        data_origin: "LIVE_ENGINE",
        preset_disclosure: "Known, already-fixed defect · 1 post-hoc correction written by an AI coding agent",
        clause_quote: "$52,034.45",
      },
      {
        id: "f2",
        pair_id: "pair-0001",
        changed_field: "age",
        left_inputs: { age: 12, state_code: "MS" },
        right_inputs: { age: 13, state_code: "MS" },
        expected_left: true,
        expected_right: false,
        engine_outputs: {
          "2.239.23": { left: true, right: true },
        },
        review_label: "NEEDS_REVIEW",
        data_origin: "LIVE_ENGINE",
        preset_disclosure: null,
        clause_quote: "under the age of 13",
      },
    ];

    render(
      <ExecutionFindingsPanel
        run={{ ...BASE_RUN, status: "COMPLETE", approved_hash: "b".repeat(64) }}
        outputVariable={{
          name: "ms_ccpp_income_eligible",
          entity: "spm_unit",
          type: "bool",
          definition: "Eligible",
        }}
        inputFields={[
          {
            name: "ms_ccpp_countable_income",
            entity: "spm_unit",
            type: "float",
            unit: "USD/month",
            definition: "Income",
          },
        ]}
        job={{
          job_id: "j1",
          status: "COMPLETE",
          engine_version: "2.239.23",
          queue_position: null,
          attempt: 2,
          heartbeat_at: "2026-12-22T20:01:00Z",
          progress_done: 252,
          progress_total: 252,
          results_count: 252,
          error_text: null,
        }}
        findings={findings}
        steps={[]}
        busy={false}
        errorMsg={null}
        onExecute={async () => {}}
        onRefreshJob={async () => {}}
        onDownloadBundle={async () => null}
      />
    );

    expect(
      screen.getByText(/KNOWN, ALREADY-FIXED DEFECT · 1 post-hoc correction written by an AI coding agent · not an accuracy result/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/Resumed after interruption · try 2/i)).toBeInTheDocument();
    expect(screen.getByText(/\$4,336\.20\/mo/i)).toBeInTheDocument();
    expect(screen.getByText(/\$4,337\.20\/mo/i)).toBeInTheDocument();
    expect(screen.getAllByText("NEEDS REVIEW").length).toBeGreaterThan(0);
    expect(screen.getByText(/KNOWN HISTORICAL FIX \(matches 2\.239\.23\)/i)).toBeInTheDocument();
  });
});
