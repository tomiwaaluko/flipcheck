import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { TracePanel } from "@/components/TracePanel";
import { TransparencyBar } from "@/components/TransparencyBar";
import { COMPILATION_ID, makeRun, makeStep } from "./fixtures";

function renderTrace(steps: Parameters<typeof TracePanel>[0]["steps"], origins = {}) {
  return render(
    <TracePanel steps={steps} sseState="connected" lastEventId={null} onReconnect={() => {}} compilationOrigins={origins} />
  );
}

describe("TracePanel wording comes from recorded provenance (D2, D6)", () => {
  // The server stores these placeholder strings on a step that only loaded saved data.
  const draftStep = makeStep({
    step_type: "DRAFT_LLM",
    model_id: "recorded_preset",
    provider: "recorded_trace",
    payload: { compilation_id: COMPILATION_ID, abstain: false, clause_count: 2, cached_preset: "CA_MEDICAID_1619B" },
  });

  it("does not say a model produced a draft for a saved rule written by an AI coding agent", () => {
    renderTrace([draftStep], { [COMPILATION_ID]: "HUMAN_REVISION" });
    expect(
      screen.getByText("2 quoted clauses loaded from a saved rule written by an AI coding agent during development · no model call was made in this run")
    ).toBeInTheDocument();
    expect(screen.getByText("Load the saved rule clauses")).toBeInTheDocument();
    expect(screen.queryByText(/model produced a draft/i)).not.toBeInTheDocument();
    // The placeholder is not shown as if it were a model name.
    expect(screen.queryByText("recorded_preset")).not.toBeInTheDocument();
  });

  it("stays neutral until the origin of the saved draft is known", () => {
    renderTrace([draftStep]);
    expect(screen.getByText(/loaded from saved walkthrough data · no model was called/)).toBeInTheDocument();
    expect(screen.queryByText(/model produced a draft/i)).not.toBeInTheDocument();
  });

  it("reads the household count from total_households and describes cache reuse without calling it a resume", () => {
    renderTrace([
      makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 12 } }),
    ]);
    expect(
      screen.getByText(
        "12 cutoff test households created · the engine already had a saved answer for every one, so none is recomputed"
      )
    ).toBeInTheDocument();
    expect(screen.queryByText(/0 cutoff test household/)).not.toBeInTheDocument();
    expect(screen.queryByText(/checkpoint|resum/i)).not.toBeInTheDocument();
  });

  it("describes a partly cached and an uncached run", () => {
    renderTrace([
      makeStep({ step_index: 1, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 252, cached_hits: 40 } }),
      makeStep({ step_index: 2, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 20, cached_hits: 0 } }),
    ]);
    expect(screen.getByText(/saved engine answers reused for 40, the other 212 computed now/)).toBeInTheDocument();
    expect(screen.getByText(/20 cutoff test households created · the engine computes an answer for each one now/)).toBeInTheDocument();
  });

  it("labels the queueing step as queueing, not as locking the rule", () => {
    renderTrace([
      makeStep({
        step_type: "APPROVAL_GATE",
        payload: { action: "execute_queued", approval_hash: "a".repeat(64), include_seeded_historical: true },
      }),
    ]);
    expect(screen.getByText("Put the tests in the queue")).toBeInTheDocument();
    expect(screen.queryByText("Lock the approved rule")).not.toBeInTheDocument();
    expect(screen.getByText(/Tests queued for the approved rule/)).toBeInTheDocument();
  });

  it("still labels the approval step as locking the rule", () => {
    renderTrace([makeStep({ step_type: "APPROVAL_GATE", payload: { approval_hash: "b".repeat(64) } })]);
    expect(screen.getByText("Lock the approved rule")).toBeInTheDocument();
  });
});

describe("TransparencyBar status and testing badge (D6, D8)", () => {
  it("shows the approved state instead of 'Waiting for approval' once approval is locked", () => {
    render(<TransparencyBar run={makeRun({ approved_hash: "a".repeat(64) })} steps={[]} />);
    expect(screen.getByText("Approved — ready to test")).toBeInTheDocument();
    expect(screen.queryByText("Waiting for approval")).not.toBeInTheDocument();
  });

  it("keeps 'Waiting for approval' before approval and says tests have not run", () => {
    render(<TransparencyBar run={makeRun()} steps={[]} />);
    expect(screen.getByText("Waiting for approval")).toBeInTheDocument();
    expect(screen.getByText(/Saved walkthrough · tests not run yet/)).toBeInTheDocument();
  });

  it("does not claim testing ran live when every answer came from saved results", () => {
    render(
      <TransparencyBar
        run={makeRun({ status: "COMPLETE", approved_hash: "a".repeat(64) })}
        steps={[
          makeStep({
            step_index: 1,
            step_type: "DRAFT_LLM",
            model_id: "recorded_preset",
            provider: "recorded_trace",
            payload: { compilation_id: COMPILATION_ID, cached_preset: "CA_MEDICAID_1619B", clause_count: 2 },
          }),
          makeStep({ step_index: 5, step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 12 } }),
        ]}
        compilationOrigins={{ [COMPILATION_ID]: "HUMAN_REVISION" }}
      />
    );
    expect(
      screen.getByText(
        "Saved walkthrough · rule written by an AI coding agent · every engine answer reused from saved results, none recomputed"
      )
    ).toBeInTheDocument();
    expect(screen.queryByText(/testing still runs live/i)).not.toBeInTheDocument();
    expect(screen.getByText("none called in this run (an AI coding agent wrote this rule during development)")).toBeInTheDocument();
    expect(screen.queryByText(/recorded_preset|recorded_trace/)).not.toBeInTheDocument();
  });

  it("says answers were computed live when none were reused", () => {
    render(
      <TransparencyBar
        run={makeRun({ status: "COMPLETE" })}
        steps={[makeStep({ step_type: "GENERATE_BOUNDARIES", payload: { total_households: 12, cached_hits: 0 } })]}
      />
    );
    expect(screen.getByText(/engine answers computed live in this run/)).toBeInTheDocument();
  });
});

it.each([
  ["COMPLETE", "COMPLETE", /Live feed: run finished/],
  ["ENGINE_CHUNK", "COMPLETE", /Live feed: closed/],
  ["ERROR", "FAILED", /Live feed: closed/],
] as const)("closed feed whose last step is %s %s", (step_type, status, label) => {
  render(<TracePanel steps={[makeStep({ step_type, status })]} sseState="closed" lastEventId={9} onReconnect={() => {}} />);
  expect(screen.getByText(label)).toBeVisible();
});
