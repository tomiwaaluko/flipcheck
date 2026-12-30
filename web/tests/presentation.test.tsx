import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FlipcheckWorkspace } from "@/components/FlipcheckWorkspace";
import { flipcheckApi } from "@/lib/api";
import { REQUEST } from "./fixtures";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  window.localStorage.clear();
});

async function openExamples() {
  const presets = ["CA_MEDICAID_1619B", "R05", "R12"].map(case_id => ({
    case_id,
    title: "Synthetic example",
    disclosure: `Full test disclosure for ${case_id}`,
    request: { ...REQUEST, case_id },
  }));
  vi.stubEnv("NEXT_PUBLIC_HELDOUT_URL", "https://example.org/benchmark");
  vi.spyOn(flipcheckApi, "listPresets").mockResolvedValue(presets);
  vi.spyOn(flipcheckApi, "getSourceOffer").mockRejectedValue(new Error("Test fixture"));
  vi.spyOn(flipcheckApi, "getEngineVariables").mockResolvedValue({
    engine_version: "2.239.23", output_variables: [], input_fields: [],
  });
  const create = vi.spyOn(flipcheckApi, "createRun").mockReturnValue(new Promise(() => {}));
  render(<FlipcheckWorkspace />);
  const california = within(await screen.findByRole("article", { name: "Medicaid and SSI status" }));
  return { california, create };
}

describe("judge walkthrough", () => {
  it("keeps benchmark and example caveats visible with the original text one click away", async () => {
    const { california } = await openExamples();
    expect(screen.getByText("NO ACCURACY CLAIM")).toBeVisible();
    expect(screen.getByText("INCONCLUSIVE", { selector: ".benchmark-line strong" })).toBeVisible();
    expect(screen.getByRole("link", { name: /held-out benchmark report/i })).toBeVisible();
    fireEvent.click(screen.getByText("Details"));
    expect(screen.getByText("1 of 12")).toBeVisible();
    expect(california.getByText(/No bug claim or Flipcheck discovery/)).toBeVisible();
    expect(screen.getAllByText(/Known, already-fixed defect/)).toHaveLength(2);
    fireEvent.click(california.getByText("Full disclosure"));
    expect(california.getByText("Full test disclosure for CA_MEDICAID_1619B")).toBeVisible();
    fireEvent.click(california.getByText("Rule & sources"));
    expect(california.getByRole("link")).toHaveAttribute("href", REQUEST.sources[0].url);
  });

  it("offers the saved walkthrough first and never describes it as a pending paid draft", async () => {
    const { california, create } = await openExamples();
    const first = california.getAllByRole("button")[0];
    expect(first).toHaveAccessibleName("View saved walkthrough (no new model cost)");
    fireEvent.click(first);
    expect(create).toHaveBeenCalledWith(expect.objectContaining({ use_cached_preset: true }), expect.any(String));
    expect(screen.queryByText("Waiting for the paid model draft")).not.toBeInTheDocument();
  });

  it("announces a pending live request without simulating progress", async () => {
    const { california, create } = await openExamples();
    const draft = california.getByRole("button", { name: "Draft rule clauses live (calls paid model)" });
    fireEvent.click(draft);
    expect(create).toHaveBeenCalledWith(expect.objectContaining({ use_cached_preset: false }), expect.any(String));
    expect(screen.getByRole("status")).toHaveTextContent(/30 seconds/);
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(draft).toBeDisabled();
  });
});
