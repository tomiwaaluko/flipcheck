import { friendlyFieldLabel, humanizeIdentifier } from "./copy";
import type { ClauseSpec, InputFieldSpec } from "./types";

export interface ExtractedThreshold {
  field: string;
  operator: string;
  rawExpression: string;
  computedValues: Array<{
    condition: string | null;
    rawValue: number;
    dividedBy?: number;
    monthlyValue?: number;
    unit?: string;
  }>;
  rawNumbers: number[];
}

export interface NullBranchInfo {
  path: number[];
  pathLabel: string;
  conditionSummary: string;
  branchSide: "then" | "else" | "root";
  vars: string[];
}

export interface DiffLine {
  kind: "same" | "remove" | "add";
  text: string;
}

function isAstNode(v: unknown): v is [string, ...unknown[]] {
  return Array.isArray(v) && v.length > 0 && typeof v[0] === "string";
}

function collectVars(node: unknown, out = new Set<string>()): Set<string> {
  if (!isAstNode(node)) return out;
  if (node[0] === "var" && typeof node[1] === "string") {
    out.add(node[1]);
    return out;
  }
  for (let i = 1; i < node.length; i++) {
    collectVars(node[i], out);
  }
  return out;
}

function collectNumbers(node: unknown, out: number[] = []): number[] {
  if (typeof node === "number" && Number.isFinite(node)) {
    out.push(node);
    return out;
  }
  if (!isAstNode(node)) return out;
  for (let i = 1; i < node.length; i++) {
    collectNumbers(node[i], out);
  }
  return out;
}

const OP_SYMBOLS: Record<string, string> = {
  eq: "==",
  ne: "!=",
  lt: "<",
  le: "<=",
  gt: ">",
  ge: ">=",
  add: "+",
  sub: "-",
  mul: "*",
  div: "/",
};

export function formatAstInline(node: unknown, depth = 0): string {
  if (node === null) return "UNDECIDED (null)";
  if (typeof node === "boolean" || typeof node === "number") return String(node);
  if (typeof node === "string") return JSON.stringify(node);
  if (!isAstNode(node)) return String(node);
  if (depth > 8) return "(...)";

  const [op, ...args] = node;
  if (op === "var" && typeof args[0] === "string") return args[0];
  if (op === "not" && args.length === 1) return `NOT (${formatAstInline(args[0], depth + 1)})`;
  if ((op === "and" || op === "or") && args.length >= 2) {
    return args.map((a) => formatAstInline(a, depth + 1)).join(` ${op.toUpperCase()} `);
  }
  if (op in OP_SYMBOLS && args.length >= 2) {
    return args.map((a) => formatAstInline(a, depth + 1)).join(` ${OP_SYMBOLS[op]} `);
  }
  if (op === "if" && args.length === 3) {
    return `IF (${formatAstInline(args[0], depth + 1)}) THEN ${formatAstInline(args[1], depth + 1)} ELSE ${formatAstInline(args[2], depth + 1)}`;
  }
  if (op === "coalesce") {
    return `first_non_null(${args.map((a) => formatAstInline(a, depth + 1)).join(", ")})`;
  }
  return `${op}(${args.map((a) => formatAstInline(a, depth + 1)).join(", ")})`;
}

function evalConstNumber(node: unknown): number | null {
  if (typeof node === "number" && Number.isFinite(node)) return node;
  if (!isAstNode(node)) return null;
  const [op, ...args] = node;
  if (op === "div" && args.length === 2) {
    const a = evalConstNumber(args[0]);
    const b = evalConstNumber(args[1]);
    if (a !== null && b !== null && b !== 0) return a / b;
  }
  if (op === "mul" && args.length >= 2) {
    const nums = args.map(evalConstNumber);
    if (nums.every((n): n is number => n !== null)) return nums.reduce((acc, n) => acc * n, 1);
  }
  if (op === "add" && args.length >= 2) {
    const nums = args.map(evalConstNumber);
    if (nums.every((n): n is number => n !== null)) return nums.reduce((acc, n) => acc + n, 0);
  }
  if (op === "sub" && args.length === 2) {
    const a = evalConstNumber(args[0]);
    const b = evalConstNumber(args[1]);
    if (a !== null && b !== null) return a - b;
  }
  return null;
}

/**
 * Extract concrete branch values from expressions like `div(coalesce(if(eq(var(size), 2), 52034.45, null), ...), 12)`.
 */
function extractBranchValues(
  node: unknown,
  divisor = 1,
  unit?: string
): ExtractedThreshold["computedValues"] {
  if (typeof node === "number" && Number.isFinite(node)) {
    return [
      {
        condition: null,
        rawValue: node,
        dividedBy: divisor !== 1 ? divisor : undefined,
        monthlyValue: divisor !== 1 ? node / divisor : undefined,
        unit,
      },
    ];
  }
  if (!isAstNode(node)) return [];

  const [op, ...args] = node;
  if (op === "div" && args.length === 2) {
    const d = evalConstNumber(args[1]);
    if (d !== null && d !== 0) {
      return extractBranchValues(args[0], divisor * d, unit);
    }
  }
  if (op === "coalesce") {
    return args.flatMap((child) => extractBranchValues(child, divisor, unit));
  }
  if (op === "if" && args.length === 3) {
    const cond = formatAstInline(args[0]);
    const thenVals = extractBranchValues(args[1], divisor, unit).map((v) => ({
      ...v,
      condition: v.condition ? `${cond} & ${v.condition}` : cond,
    }));
    const elseVals = extractBranchValues(args[2], divisor, unit).map((v) => ({
      ...v,
      condition: v.condition ? `NOT (${cond}) & ${v.condition}` : `otherwise`,
    }));
    return [...thenVals, ...elseVals];
  }
  const constant = evalConstNumber(node);
  if (constant !== null) {
    return [
      {
        condition: null,
        rawValue: constant,
        dividedBy: divisor !== 1 ? divisor : undefined,
        monthlyValue: divisor !== 1 ? constant / divisor : undefined,
        unit,
      },
    ];
  }
  return [];
}

/**
 * Walk a rule AST and extract numeric/comparison thresholds per input field.
 */
export function extractThresholdsFromAst(
  rule: unknown,
  inputFields: InputFieldSpec[] = []
): ExtractedThreshold[] {
  const unitByField = new Map(inputFields.map((f) => [f.name, f.unit]));
  const found: ExtractedThreshold[] = [];

  function walk(node: unknown): void {
    if (!isAstNode(node)) return;
    const [op, ...args] = node;
    if (op in OP_SYMBOLS && ["eq", "ne", "lt", "le", "gt", "ge"].includes(op) && args.length === 2) {
      for (const [varSide, valSide] of [
        [args[0], args[1]],
        [args[1], args[0]],
      ]) {
        if (isAstNode(varSide) && varSide[0] === "var" && typeof varSide[1] === "string") {
          const field = varSide[1];
          const unit = unitByField.get(field);
          const computedValues = extractBranchValues(valSide, 1, unit);
          const rawNumbers = collectNumbers(valSide);
          if (computedValues.length > 0 || rawNumbers.length > 0) {
            found.push({
              field,
              operator: OP_SYMBOLS[op],
              rawExpression: formatAstInline(node),
              computedValues,
              rawNumbers,
            });
          }
        }
      }
    }
    for (const child of args) {
      walk(child);
    }
  }

  walk(rule);
  return found;
}

const QUOTE_CITATION_RE =
  /\b\d+\s+(?:CFR|C\.F\.R\.|U\.?S\.?C\.?|FR|F\.R\.)\s+[\d.\-a-zA-Z()]+|\b(?:P\.?\s*L\.?|Pub\.?\s*L\.?|N\.?J\.?S\.?(?:A\.?)?)\s*[\dA-Za-z:.\-]+(?:\s*,\s*c\.\s*\d+)?|§+\s*[\d.\-a-zA-Z()]+|\b(?:19|20)\d{2}-\d{2}-\d{2}\b/gi;

const QUOTE_STRUCTURAL_REF_RE =
  /\b(?:chapters?|ch\.?|sections?|secs?\.?|rules?|articles?|art\.?|parts?|subparts?|titles?|subtitles?|subchapters?|paragraphs?|paras?\.?|subparagraphs?|clauses?|subclauses?|subsections?|subsecs?\.?|items?|divisions?|div\.?|lines?|pages?|pp?\.?|forms?|schedules?|sched\.?|appendix(?:es)?|app\.?|tables?|exhibits?|figures?|figs?\.?|notes?|footnotes?|steps?)\s+\(?\d+(?:\.\d+)*(?:[a-zA-Z]|\([a-zA-Z0-9]+\))*\)?(?:\s*(?:,\s*(?:and|or)?\s*|and|or|to|through|-|–)\s*\(?\d+(?:\.\d+)*(?:[a-zA-Z]|\([a-zA-Z0-9]+\))*\)?)*/gi;

const QUOTE_OUTLINE_ITEM_RE = /(?:^|[\n:])\s*\d+\.(?!\d)|\((?!\$)\d+\)/g;

/**
 * Parse numeric literals that appear inside a clause's source quote (e.g., "$52,034.45" -> [52034.45]),
 * excluding structural references such as "Chapter 3", "Rule 5.1", "Section 1619(b)", or "42 CFR 435.120".
 */
export function extractNumbersFromQuote(quote: string): number[] {
  const cleaned = quote
    .replace(QUOTE_CITATION_RE, " ")
    .replace(QUOTE_STRUCTURAL_REF_RE, " ")
    .replace(QUOTE_OUTLINE_ITEM_RE, " ");
  const matches = cleaned.match(/\$?\d[\d,]*(?:\.\d+)?/g);
  if (!matches) return [];
  const nums: number[] = [];
  for (const m of matches) {
    const cleanedNum = m.replace(/[$,]/g, "");
    const parsed = Number(cleanedNum);
    if (Number.isFinite(parsed)) nums.push(parsed);
  }
  return nums;
}

/**
 * Match compiled AST thresholds/values directly to a specific clause so Screen 3
 * shows compiled numbers and branches right beside each source quote.
 */
export function summarizeClauseCompilation(
  clause: ClauseSpec,
  rule: unknown,
  inputFields: InputFieldSpec[] = []
): string[] {
  if (rule === null || rule === undefined) {
    return ["No structured rule logic is available yet"];
  }

  const thresholds = extractThresholdsFromAst(rule, inputFields);
  const quoteNums = extractNumbersFromQuote(clause.quote);
  const clauseFields = new Set(clause.fields);
  const summaries: string[] = [];
  const friendlyByField = new Map(
    inputFields.map((field) => [field.name, friendlyFieldLabel(field.name, field.definition)])
  );
  const fieldLabel = (name: string) => friendlyByField.get(name) ?? humanizeIdentifier(name);
  const friendlyLogic = (text: string) => {
    let display = text;
    const names = Array.from(new Set(inputFields.map((field) => field.name))).sort((a, b) => b.length - a.length);
    for (const name of names) {
      const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      display = display.replace(new RegExp(`(^|[^A-Za-z0-9_])${escaped}(?![A-Za-z0-9_])`, "g"), `$1${fieldLabel(name)}`);
    }
    return display;
  };

  for (const t of thresholds) {
    const matchesField = clauseFields.has(t.field);
    if (!matchesField) continue;

    // Look for exact matching numeric values when quote cites specific numbers
    const matchingComputed = t.computedValues.filter((cv) =>
      quoteNums.length > 0 ? quoteNums.some((qn) => Math.abs(qn - cv.rawValue) < 1e-4) : matchesField
    );

    for (const cv of matchingComputed) {
      const rawFormatted = cv.rawValue.toLocaleString("en-US", {
        minimumFractionDigits: Number.isInteger(cv.rawValue) ? 0 : 2,
        maximumFractionDigits: 2,
      });
      const prefix = cv.unit && cv.unit.toUpperCase().includes("USD") ? "$" : "";
      if (cv.monthlyValue !== undefined && cv.dividedBy) {
        const monthlyFormatted = cv.monthlyValue.toLocaleString("en-US", {
          minimumFractionDigits: 2,
          maximumFractionDigits: 2,
        });
        const condPart = cv.condition ? ` (${friendlyLogic(cv.condition)})` : "";
        summaries.push(
          `${fieldLabel(t.field)} ${t.operator} ${prefix}${rawFormatted} / ${cv.dividedBy} = ${prefix}${monthlyFormatted}/mo${condPart}`
        );
      } else {
        const condPart = cv.condition ? ` (${friendlyLogic(cv.condition)})` : "";
        summaries.push(`${fieldLabel(t.field)} ${t.operator} ${prefix}${rawFormatted}${condPart}`);
      }
    }
  }

  // Also check top-level / nested null branches touching this clause's fields
  const nulls = findNullBranches(rule);
  for (const nb of nulls) {
    if (nb.vars.some((v) => clauseFields.has(v)) || (clause.type === "exception" && clauseFields.size > 0)) {
      summaries.push(`The "${nb.branchSide}" branch is undecided when ${friendlyLogic(nb.conditionSummary)}`);
    }
  }

  // Check constant literal return values (e.g., $50 / $25 credits)
  if (summaries.length === 0 && quoteNums.length > 0) {
    const astNumbers = new Set(collectNumbers(rule));
    for (const qn of quoteNums) {
      if (astNumbers.has(qn)) {
        const formatted = qn.toLocaleString("en-US", {
          minimumFractionDigits: Number.isInteger(qn) ? 0 : 2,
          maximumFractionDigits: 2,
        });
        summaries.push(`The number ${formatted} appears in the structured rule logic`);
      }
    }
  }

  return Array.from(new Set(summaries)).slice(0, 6);
}

/**
 * Find undecided (`null`) branches inside the rule AST.
 */
export function findNullBranches(rule: unknown): NullBranchInfo[] {
  const out: NullBranchInfo[] = [];

  function walk(node: unknown, path: number[], pathParts: string[], condVars: Set<string>): void {
    if (node === null) {
      out.push({
        path,
        pathLabel: pathParts.join(" -> ") || "root",
        conditionSummary: pathParts.join(" AND ") || "entire rule",
        branchSide: "root",
        vars: Array.from(condVars),
      });
      return;
    }
    if (!isAstNode(node)) return;
    if (node[0] === "if" && node.length === 4) {
      const condStr = formatAstInline(node[1]);
      const nextVars = collectVars(node[1], new Set(condVars));
      if (node[2] === null) {
        out.push({
          path: [...path, 2],
          pathLabel: [...pathParts, `IF ${condStr}`].join(" -> "),
          conditionSummary: condStr,
          branchSide: "then",
          vars: Array.from(nextVars),
        });
      } else {
        walk(node[2], [...path, 2], [...pathParts, `IF ${condStr}`], nextVars);
      }
      if (node[3] === null) {
        out.push({
          path: [...path, 3],
          pathLabel: [...pathParts, `ELSE NOT (${condStr})`].join(" -> "),
          conditionSummary: `NOT (${condStr})`,
          branchSide: "else",
          vars: Array.from(nextVars),
        });
      } else {
        walk(node[3], [...path, 3], [...pathParts, `ELSE NOT (${condStr})`], nextVars);
      }
      return;
    }
    // Note: coalesce intentionally uses `null` as sentinel in branches like `if(eq(size,2), 52034.45, null)`,
    // so do not recurse into coalesce children as undecided rule outcomes.
    if (node[0] === "coalesce") return;
    for (let i = 1; i < node.length; i++) {
      walk(node[i], [...path, i], pathParts, condVars);
    }
  }

  walk(rule, [], [], new Set());
  return out;
}

function pathsEqual(a: readonly number[], b: readonly number[]): boolean {
  return a.length === b.length && a.every((v, idx) => v === b[idx]);
}

function replaceNullAtPath(
  node: unknown,
  path: readonly number[],
  depth: number,
  resolvedValue: boolean | number | string
): { ok: true; value: unknown } | { ok: false; reason: string } {
  if (depth === path.length) {
    if (node !== null) {
      return { ok: false, reason: "Target branch is no longer undecided (null)." };
    }
    return { ok: true, value: resolvedValue };
  }
  if (!isAstNode(node)) {
    return { ok: false, reason: "Target path does not traverse a valid AST node." };
  }
  if (node[0] === "coalesce") {
    return { ok: false, reason: "Refusing to modify a null sentinel inside coalesce." };
  }
  const childIdx = path[depth];
  if (!Number.isInteger(childIdx) || childIdx < 1 || childIdx >= node.length) {
    return { ok: false, reason: "Target path index is out of bounds." };
  }
  const childResult = replaceNullAtPath(node[childIdx], path, depth + 1, resolvedValue);
  if (!childResult.ok) return childResult;
  const cloned = [...node];
  cloned[childIdx] = childResult.value;
  return { ok: true, value: cloned };
}

/**
 * Apply a value to one unambiguous undecided outcome path (`null`) outside `coalesce`.
 * Refuses when zero or multiple undecided branches exist, when the path does not match
 * the sole undecided branch, or when the path enters a `coalesce` node.
 */
export function applySingleNullBranchInAst(
  rule: unknown,
  expectedPath: readonly number[],
  resolvedValue: boolean | number | string
): { ok: true; rule: unknown } | { ok: false; reason: string } {
  const nulls = findNullBranches(rule);
  if (nulls.length !== 1) {
    return {
      ok: false,
      reason:
        nulls.length === 0
          ? "There are no undecided outcome branches left to apply."
          : "Multiple undecided branches exist; edit each branch explicitly in the rule JSON.",
    };
  }
  if (!pathsEqual(nulls[0].path, expectedPath)) {
    return { ok: false, reason: "The undecided branch path changed before apply." };
  }
  const replaced = replaceNullAtPath(rule, expectedPath, 0, resolvedValue);
  if (!replaced.ok) return replaced;
  return { ok: true, rule: replaced.value };
}

/**
 * Compute a concise line-by-line diff between two text snapshots for reviewer inspection.
 */
export function diffLines(before: string, after: string): DiffLine[] {
  const a = before.split("\n");
  const b = after.split("\n");
  const n = a.length;
  const m = b.length;
  // Cap DP size for huge pasted JSON; fall back to block remove/add if oversized.
  if (n * m > 40_000) {
    if (before === after) return a.map((text) => ({ kind: "same", text }));
    return [
      ...a.map((text) => ({ kind: "remove" as const, text })),
      ...b.map((text) => ({ kind: "add" as const, text })),
    ];
  }
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      out.push({ kind: "same", text: a[i] });
      i += 1;
      j += 1;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ kind: "remove", text: a[i] });
      i += 1;
    } else {
      out.push({ kind: "add", text: b[j] });
      j += 1;
    }
  }
  while (i < n) {
    out.push({ kind: "remove", text: a[i++] });
  }
  while (j < m) {
    out.push({ kind: "add", text: b[j++] });
  }
  return out;
}
