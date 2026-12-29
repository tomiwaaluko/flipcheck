import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ExecutionFindingsPanel, QUOTE_PAIR_SEPARATOR } from "@/components/ExecutionFindingsPanel";
import type { HouseholdSummaryResponse } from "@/lib/types";
import { FINDINGS, INPUT_FIELDS, OUTPUT_VARIABLE, RUN_ID, makeJob, makeRun, makeStep } from "./fixtures";

type PanelProps = React.ComponentProps<typeof ExecutionFindingsPanel>;

function renderPanel(overrides: Partial<PanelProps> = {}) {
  const props: PanelProps = {
    run: makeRun({ status: "COMPLETE", approved_hash: "b".repeat(64) }),
    outputVariable: OUTPUT_VARIABLE,
    inputFields: INPUT_FIELDS,
    job: makeJob(),
    findings: FINDINGS,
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

// Synthetic counts shaped like the API response; not real results.
const SUMMARY: HouseholdSummaryResponse = {
  run_id: RUN_ID,
  households_tested: 252,
  versions: [
    { engine_version: "2.239.23", role: "current", households_compared: 252, households_differing: 0 },
    { engine_version: "2.239.12", role: "saved_older", households_compared: 252, households_differing: 39 },
  ],
};

describe("household counts (D4)", () => {
  it("states household counts per engine version and explains that table rows are pairs", () => {
    renderPanel({ householdSummary: SUMMARY });
    const note = screen.getByRole("note", { name: "Household counts" });
    expect(within(note).getByText("252 households were generated")).toBeInTheDocument();
    expect(note).toHaveTextContent(
      "39 of 252 households got a different answer from the approved rule in the older version (2.239.12), using saved results."
    );
    expect(note).toHaveTextContent(
      "0 of 252 households got a different answer from the approved rule in the current engine version (2.239.23)."
    );
    expect(note).toHaveTextContent(
      /Each row is a pair of households that differ by one fact, or a single-household check\./
    );
    expect(note).toHaveTextContent(/1 finding: 1 pair\./);
    expect(note).toHaveTextContent(/Counted separately from household counts above\./);
    expect(screen.getByRole("button", { name: "All findings (1)" })).toBeInTheDocument();
  });

  it("says how many households could not be compared", () => {
    renderPanel({
      householdSummary: {
        ...SUMMARY,
        versions: [{ engine_version: "2.239.23", role: "current", households_compared: 250, households_differing: 1 }],
      },
    });
    expect(screen.getByRole("note", { name: "Household counts" })).toHaveTextContent(
      "1 of 250 households got a different answer from the approved rule in the current engine version (2.239.23). The other 2 could not be compared"
    );
  });

  it("leaves the counts out cleanly when the server has no summary", () => {
    renderPanel({ householdSummary: null });
    expect(screen.queryByRole("note", { name: "Household counts" })).not.toBeInTheDocument();
    expect(screen.getByText("pair-0000")).toBeInTheDocument();
  });
});

describe("older-version comparison option (D9)", () => {
  const awaiting = makeRun({ approved_hash: "b".repeat(64) });

  it("is hidden when the example has no saved older results", () => {
    const onExecute = vi.fn(async () => {});
    renderPanel({ run: awaiting, job: null, findings: [], olderComparison: null, onExecute });
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Run the tests/ }));
    expect(onExecute).toHaveBeenCalledWith(false);
  });

  it("is offered with the real older version when saved results exist", () => {
    const onExecute = vi.fn(async () => {});
    renderPanel({ run: awaiting, job: null, findings: [], olderComparison: { version: "2.239.12" }, onExecute });
    expect(
      screen.getByRole("checkbox", { name: "Also compare with saved results from the older version (2.239.12)" })
    ).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: /Run the tests/ }));
    expect(onExecute).toHaveBeenCalledWith(true);
  });
});

describe("cache reuse is not called a resume (D6)", () => {
  it("describes reused answers on a first attempt without mentioning a checkpoint", () => {
    renderPanel({
      steps: [makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 12 } })],
    });
    expect(
      screen.getByText(/12 of these answers were reused from saved engine results instead of being recomputed/)
    ).toBeInTheDocument();
    expect(screen.queryByText(/checkpoint/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Resumed after interruption/i)).not.toBeInTheDocument();
  });

  it("shows a resume only when the job attempt is above 1", () => {
    renderPanel({ job: makeJob({ attempt: 2 }) });
    expect(screen.getByText(/Resumed after interruption · try 2/)).toBeInTheDocument();
  });
});

describe("disclosure rendering (D7, D11)", () => {
  const disclosure =
    "Already reported upstream (https://github.com/PolicyEngine/policyengine-us/issues/12528); not a Flipcheck discovery. <img src=x onerror=alert(1)>";

  it("renders https URLs as real links, in normal case, without injecting markup", () => {
    const { container } = renderPanel({ run: makeRun({ status: "COMPLETE", approved_hash: "b".repeat(64), preset_disclosure: disclosure }) });
    const link = screen.getByRole("link", { name: "https://github.com/PolicyEngine/policyengine-us/issues/12528" });
    expect(link).toHaveAttribute("href", "https://github.com/PolicyEngine/policyengine-us/issues/12528");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(link.closest(".uppercase")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
  });
});

describe("evidence downloads (D3)", () => {
  it("offers the zip as the main download and JSON as the secondary one", async () => {
    const onDownloadZip = vi.fn(async () => "downloaded" as const);
    const onDownloadBundle = vi.fn(async () => null);
    renderPanel({ onDownloadZip, onDownloadBundle });
    fireEvent.click(screen.getByRole("button", { name: "Download evidence package (.zip)" }));
    await waitFor(() => expect(screen.getByText("The evidence package was downloaded")).toBeInTheDocument());
    expect(onDownloadZip).toHaveBeenCalledTimes(1);
    expect(onDownloadBundle).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "or download only the findings as JSON" }));
    expect(onDownloadBundle).toHaveBeenCalledTimes(1);
  });

  it("falls back to the JSON download when the server has no zip route", async () => {
    const onDownloadZip = vi.fn(async () => "unavailable" as const);
    renderPanel({ onDownloadZip });
    fireEvent.click(screen.getByRole("button", { name: "Download evidence package (.zip)" }));
    await waitFor(() =>
      expect(screen.getByText(/This server does not offer the evidence package/)).toBeInTheDocument()
    );
    expect(screen.queryByRole("button", { name: "Download evidence package (.zip)" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download the findings as JSON" })).toBeEnabled();
  });

  it("keeps downloads disabled until the run is complete", () => {
    renderPanel({ run: makeRun({ status: "RUNNING_ENGINE", approved_hash: "b".repeat(64) }), onDownloadZip: async () => "downloaded" });
    expect(screen.getByRole("button", { name: "Download evidence package (.zip)" })).toBeDisabled();
  });
});

describe("findings table wrapping and multi-clause quotes", () => {
  it("wraps household secondary facts at word boundaries instead of break-all (Defect 3)", () => {
    renderPanel({
      findings: [
        {
          ...FINDINGS[0],
          changed_field: "receives_ssi",
          left_inputs: {
            ssi: 0,
            state_code: "CA",
            receives_ssi: false,
            medicaid_ltss_has_section_1619b_ssi_status: true,
          },
          right_inputs: {
            ssi: 0,
            state_code: "CA",
            receives_ssi: true,
            medicaid_ltss_has_section_1619b_ssi_status: true,
          },
        },
      ],
    });
    const secondary = screen.getByText(/MEDICAID ltss has section 1619b SSI status: true/i);
    expect(secondary).not.toHaveClass("break-all");
    expect(secondary.className).toContain("[overflow-wrap:anywhere]");
  });

  it("renders straddling multi-clause quotes cleanly", () => {
    renderPanel({
      findings: [
        {
          ...FINDINGS[0],
          changed_field: "spm_unit_size",
          clause_quote: `2 $61,217.00 $52,034.45${QUOTE_PAIR_SEPARATOR}3 $75,621.00 $64,277.85`,
        },
      ],
    });
    expect(screen.getByText("“2 $61,217.00 $52,034.45”")).toBeInTheDocument();
    expect(screen.getByText("“3 $75,621.00 $64,277.85”")).toBeInTheDocument();
  });

  it("never splits a single verbatim quote containing ' | ' or the pair separator", () => {
    const quoteWithPipe = "Income | Assets limit is $52,034.45";
    const quoteWithSep = `Section A${QUOTE_PAIR_SEPARATOR}Section B threshold`;
    const otherQuote = "Alternative deduction applies";

    renderPanel({
      clauses: [
        { id: "C1", type: "threshold", quote: quoteWithPipe, fields: ["ms_ccpp_countable_income"] },
        { id: "C2", type: "condition", quote: quoteWithSep, fields: ["spm_unit_size"] },
        { id: "C3", type: "exclusion", quote: otherQuote, fields: ["spm_unit_size"] },
      ],
      findings: [
        {
          ...FINDINGS[0],
          id: "f-pipe",
          pair_id: "pair-0000",
          clause_quote: quoteWithPipe,
        },
        {
          ...FINDINGS[0],
          id: "f-sep",
          pair_id: "pair-0001",
          clause_quote: quoteWithSep,
        },
        {
          ...FINDINGS[0],
          id: "f-fallback",
          pair_id: "pair-0002",
          clause_quote: `${quoteWithSep} /// ${otherQuote}`,
        },
      ],
    });

    expect(screen.getByText(`“${quoteWithPipe}”`)).toBeInTheDocument();
    expect(screen.getAllByText(`“${quoteWithSep}”`)).toHaveLength(2);
    expect(screen.getByText(`“${otherQuote}”`)).toBeInTheDocument();
    expect(screen.queryByText("“Income”")).not.toBeInTheDocument();
    expect(screen.queryByText("“Section A”")).not.toBeInTheDocument();
  });

  it("never splits a single quote containing ' | ' even without clauses prop", () => {
    const quoteWithPipe = "Category A | Category B threshold";
    renderPanel({
      findings: [
        {
          ...FINDINGS[0],
          clause_quote: quoteWithPipe,
        },
      ],
    });
    expect(screen.getByText(`“${quoteWithPipe}”`)).toBeInTheDocument();
    expect(screen.queryByText("“Category A”")).not.toBeInTheDocument();
  });
});
