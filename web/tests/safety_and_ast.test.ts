import { describe, expect, it } from "vitest";
import {
  findNullBranches,
  resolveNullBranchesInAst,
  summarizeClauseCompilation,
} from "@/lib/ast";
import { segmentHighlightedText } from "@/lib/highlight";
import { isHttpsUrl, safeHttpsHref } from "@/lib/safety";
import type { ClauseSpec, InputFieldSpec } from "@/lib/types";

describe("safety URL helpers", () => {
  it("allows only clean https URLs and rejects javascript/http/data/credentials", () => {
    expect(isHttpsUrl("https://www.mdhs.ms.gov/file.pdf")).toBe(true);
    expect(safeHttpsHref("https://example.org/a?b=1")).toBe("https://example.org/a?b=1");

    expect(isHttpsUrl("http://example.org/file.pdf")).toBe(false);
    expect(isHttpsUrl("javascript:alert(1)")).toBe(false);
    expect(isHttpsUrl("data:text/html,<script>alert(1)</script>")).toBe(false);
    expect(isHttpsUrl("https://user:pass@example.org")).toBe(false);
    expect(isHttpsUrl("https://example.org/with space")).toBe(false);
    expect(safeHttpsHref("javascript:alert(1)")).toBeNull();
  });
});

describe("whitespace-normalized quote highlighting", () => {
  it("matches quotes across collapsed whitespace without HTML injection", () => {
    const sourceText = "2   $61,217.00\n   $52,034.45   $52,000.00";
    const clauses: ClauseSpec[] = [
      {
        id: "C3",
        type: "threshold",
        quote: "$52,034.45",
        fields: ["ms_ccpp_countable_income", "spm_unit_size"],
      },
    ];
    const segments = segmentHighlightedText(sourceText, clauses);
    const matched = segments.filter((s) => s.clauseId === "C3");
    expect(matched).toHaveLength(1);
    expect(matched[0].text).toBe("$52,034.45");
    expect(segments.map((s) => s.text).join("")).toBe(sourceText);
  });
});

describe("AST threshold extraction and null branch resolution", () => {
  const r12Rule = [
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

  const inputFields: InputFieldSpec[] = [
    {
      name: "ms_ccpp_countable_income",
      entity: "spm_unit",
      type: "float",
      unit: "USD/month",
      definition: "Mississippi CCPP countable income",
    },
    {
      name: "spm_unit_size",
      entity: "spm_unit",
      type: "int",
      unit: "count",
      definition: "SPM unit size",
    },
  ];

  it("displays monthly computed threshold beside quote", () => {
    const clause: ClauseSpec = {
      id: "C3",
      type: "threshold",
      quote: "$52,034.45",
      fields: ["ms_ccpp_countable_income", "spm_unit_size"],
    };
    const lines = summarizeClauseCompilation(clause, r12Rule, inputFields);
    expect(lines.some((l) => l.includes("$52,034.45 / 12 = $4,336.20/mo"))).toBe(true);
    // Field names are shown with their plain-language definitions instead of raw identifiers.
    expect(lines.some((l) => l.includes("SPM unit size == 2"))).toBe(true);
    expect(lines.some((l) => l.includes("spm_unit_size"))).toBe(false);
  });

  it("finds and resolves only top-level undecided null branches without touching coalesce sentinels", () => {
    const nulls = findNullBranches(r12Rule);
    expect(nulls).toHaveLength(1);
    expect(nulls[0].branchSide).toBe("else");

    const resolved = resolveNullBranchesInAst(r12Rule, false) as unknown[];
    expect(resolved[3]).toBe(false);
    // coalesce sentinel inside condition remains untouched
    expect(findNullBranches(resolved)).toHaveLength(0);
  });
});
