"use client";

import React, { useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  Info,
  Play,
  RefreshCw,
  ServerCrash,
  ShieldCheck,
} from "lucide-react";
import { LinkifiedText } from "@/components/LinkifiedText";
import { LIVE_ENGINE_VERSION } from "@/lib/config";
import { friendlyDataOrigin, friendlyFieldLabel, friendlyJobStatus, humanizeIdentifier } from "@/lib/copy";
import { formatFieldValue, formatScalar } from "@/lib/safety";
import type {
  ClauseSpec,
  EngineJobResponse,
  EngineVersionPairOutput,
  ExportBundle,
  FindingRow,
  HouseholdSummaryResponse,
  InputFieldSpec,
  OutputVariableSpec,
  ReviewLabel,
  RunResponse,
  RunStepEvent,
} from "@/lib/types";

export const QUOTE_PAIR_SEPARATOR = " \u2016 ";
const QUOTE_PAIR_SEPARATORS = [QUOTE_PAIR_SEPARATOR, " /// ", "\n\u2016\n"] as const;

export function splitClauseQuote(clauseQuote: string, clauses?: readonly ClauseSpec[]): string[] {
  if (!clauseQuote) return [];
  if (clauses && clauses.length > 0) {
    if (clauses.some((clause) => clause.quote === clauseQuote)) {
      return [clauseQuote];
    }
    for (const sep of QUOTE_PAIR_SEPARATORS) {
      for (const left of clauses) {
        const prefix = left.quote + sep;
        if (!clauseQuote.startsWith(prefix)) continue;
        const rightQuote = clauseQuote.slice(prefix.length);
        if (clauses.some((right) => right.quote === rightQuote)) {
          return [left.quote, rightQuote];
        }
      }
    }
  }
  if (clauseQuote.includes("\n\u2016\n") && clauseQuote.includes(" /// ") && clauseQuote.includes(QUOTE_PAIR_SEPARATOR)) {
    return clauseQuote.split("\n\u2016\n");
  }
  if (clauseQuote.includes(" /// ") && clauseQuote.includes(QUOTE_PAIR_SEPARATOR)) {
    return clauseQuote.split(" /// ");
  }
  if (clauseQuote.includes(QUOTE_PAIR_SEPARATOR)) {
    return clauseQuote.split(QUOTE_PAIR_SEPARATOR);
  }
  return [clauseQuote];
}

/** Result of asking for the evidence package: saved, not offered by this server, or failed. */
export type ZipDownloadOutcome = "downloaded" | "unavailable" | "failed";

/** Fetch state for findings and household-summary requests. */
export type CoverageFetchStatus = "idle" | "loading" | "ready" | "error";

/**
 * Whether it is known if this run asked for older-version results: settled, still being read,
 * or not readable.
 */
export type OlderComparisonCheck = "settled" | "waiting" | "unconfirmed";

interface ExecutionFindingsPanelProps {
  run: RunResponse;
  outputVariable: OutputVariableSpec;
  inputFields: InputFieldSpec[];
  job: EngineJobResponse | null;
  findings: FindingRow[];
  steps: RunStepEvent[];
  busy: boolean;
  errorMsg: string | null;
  onExecute: (includeSeededHistorical: boolean) => Promise<void>;
  onRefreshJob: () => Promise<void>;
  onDownloadBundle: () => Promise<ExportBundle | null>;
  /** Downloads the evidence package (.zip). When absent, only the JSON download is offered. */
  onDownloadZip?: () => Promise<ZipDownloadOutcome>;
  /** Household-level counts from the server; null when not loaded or not offered by the server. */
  householdSummary?: HouseholdSummaryResponse | null;
  /** Optional fetch state for findings. Defaults safely from error/run status when omitted. */
  findingsStatus?: CoverageFetchStatus;
  /** Optional error detail when fetching findings failed (rendered as plain text). */
  findingsError?: string | null;
  /** Optional fetch state for household-summary. Defaults safely from summary/error when omitted. */
  householdSummaryStatus?: CoverageFetchStatus;
  /** Optional error detail when fetching household-summary failed (rendered as plain text). */
  householdSummaryError?: string | null;
  /** Optional machine reason from household-summary error response (e.g. "EVIDENCE_UNVERIFIABLE"). */
  householdSummaryErrorReason?: string | null;
  /**
   * Set only when this example really has saved results from an older engine version
   * (or when that is not known yet, or could not be read). Null hides the comparison option.
   */
  olderComparison?: { version: string | null; details?: "loading" | "unavailable" } | null;
  olderComparisonCheck?: OlderComparisonCheck;
  /** Loads the findings and household summary again, without the job. Runs only on a click. */
  onRetryEvidence?: () => void;
  /** False when the rule or state on screen does not match the server's approved_hash. */
  approvalMatchesScreen?: boolean;
  /** Compiled clauses for the run so a single verbatim quote is never mis-split. */
  clauses?: readonly ClauseSpec[];
}

function householdsLabel(count: number): string {
  return `${count.toLocaleString("en-US")} ${count === 1 ? "household" : "households"}`;
}

function isValidNonNegativeInt(value: number): boolean {
  return typeof value === "number" && Number.isFinite(value) && Number.isInteger(value) && value >= 0;
}

function getGeneratedFromSteps(steps: readonly RunStepEvent[]): number | null {
  const latestGen = [...steps].reverse().find((s) => s.step_type === "GENERATE_BOUNDARIES");
  const raw = latestGen?.payload?.total_households;
  return typeof raw === "number" && isValidNonNegativeInt(raw) ? raw : null;
}

/**
 * Returns the summed rejected_count from ENGINE_CHUNK steps only when there is
 * exactly one GENERATE_BOUNDARIES step, every chunk follows it, and chunk indices
 * are unique valid integers (no ambiguous retries).
 */
function getUnambiguousRejectedCount(steps: readonly RunStepEvent[]): number | null {
  const genSteps = steps.filter((s) => s.step_type === "GENERATE_BOUNDARIES");
  if (genSteps.length !== 1) return null;
  const genStepIndex = genSteps[0].step_index;

  const chunks = steps.filter((s) => s.step_type === "ENGINE_CHUNK");
  if (chunks.length === 0) return null;

  const seenIndices = new Set<number>();
  let totalRejected = 0;
  for (const chunk of chunks) {
    if (chunk.step_index <= genStepIndex) return null;
    const chunkIndex = chunk.payload?.chunk_index;
    const rejectedCount = chunk.payload?.rejected_count;
    if (typeof chunkIndex !== "number" || !isValidNonNegativeInt(chunkIndex)) return null;
    if (seenIndices.has(chunkIndex)) return null;
    seenIndices.add(chunkIndex);
    if (typeof rejectedCount !== "number" || !isValidNonNegativeInt(rejectedCount)) return null;
    totalRejected += rejectedCount;
  }
  return totalRejected;
}

function valuesMatch(expected: unknown, actual: unknown, outputType: OutputVariableSpec["type"]): boolean {
  if (expected === null || expected === undefined || actual === null || actual === undefined) {
    return false;
  }
  if (outputType === "int" || outputType === "float") {
    if (typeof expected === "boolean" || typeof actual === "boolean") return false;
    const left = Number(expected);
    const right = Number(actual);
    if (!Number.isFinite(left) || !Number.isFinite(right)) return false;
    return Math.abs(left - right) <= 1.0;
  }
  if (outputType === "enum") {
    return typeof expected === "string" && typeof actual === "string" && expected === actual;
  }
  if (outputType === "bool") {
    return typeof expected === "boolean" && typeof actual === "boolean" && expected === actual;
  }
  return typeof expected === typeof actual && expected === actual;
}

function findingDiffersForVersion(
  finding: FindingRow,
  engineVersion: string,
  outputType: OutputVariableSpec["type"]
): boolean {
  const entry = finding.engine_outputs[engineVersion];
  if (entry === null || entry === undefined) return false;
  if (typeof entry === "object" && ("left" in entry || "right" in entry)) {
    const leftDiffers =
      entry.left !== null &&
      entry.left !== undefined &&
      finding.expected_left !== null &&
      finding.expected_left !== undefined &&
      !valuesMatch(finding.expected_left, entry.left, outputType);
    const rightDiffers =
      entry.right !== null &&
      entry.right !== undefined &&
      finding.expected_right !== null &&
      finding.expected_right !== undefined &&
      !valuesMatch(finding.expected_right, entry.right, outputType);
    return leftDiffers || rightDiffers;
  }
  const leftDiffers =
    finding.expected_left !== null &&
    finding.expected_left !== undefined &&
    !valuesMatch(finding.expected_left, entry, outputType);
  const rightDiffers =
    finding.expected_right !== null &&
    finding.expected_right !== undefined &&
    !valuesMatch(finding.expected_right, entry, outputType);
  return leftDiffers || rightDiffers;
}

function findingsCountSummary(pairCount: number, singletonCount: number): string {
  const total = pairCount + singletonCount;
  const totalLabel = `${total.toLocaleString("en-US")} ${total === 1 ? "finding" : "findings"}`;
  if (total === 0) return "0 findings.";
  if (singletonCount === 0) {
    return `${totalLabel}: ${pairCount.toLocaleString("en-US")} ${pairCount === 1 ? "pair" : "pairs"}.`;
  }
  if (pairCount === 0) {
    return `${totalLabel}: ${singletonCount.toLocaleString("en-US")} ${singletonCount === 1 ? "single-household check" : "single-household checks"}.`;
  }
  return `${totalLabel}: ${pairCount.toLocaleString("en-US")} ${pairCount === 1 ? "pair" : "pairs"}, ${singletonCount.toLocaleString("en-US")} ${singletonCount === 1 ? "single-household check" : "single-household checks"}.`;
}

type CoverageKind =
  | "not_complete"
  | "loading"
  | "unconfirmed"
  | "integrity_failure"
  | "missing_current_version"
  | "fetch_error"
  | "summary_unavailable"
  | "inconclusive_zero"
  | "evidence_gap"
  | "missing_older_comparison"
  | "older_comparison_waiting"
  | "older_comparison_unconfirmed"
  | "partial_coverage"
  | "differences_found"
  | "findings_mismatch"
  | "full_match";

function MobileCellLabel({ children }: { children: React.ReactNode }) {
  return (
    <span className="mb-0.5 block font-sans text-[10px] font-semibold uppercase tracking-wide text-slate-500 md:hidden">
      {children}
    </span>
  );
}

function renderEngineOutputPair(
  entry: EngineVersionPairOutput | boolean | number | string | null | undefined,
  unit?: string
): string {
  if (entry === null || entry === undefined) return "—";
  if (typeof entry === "object" && ("left" in entry || "right" in entry)) {
    const leftStr = formatFieldValue(entry.left, unit);
    const rightStr = formatFieldValue(entry.right, unit);
    return `${leftStr} → ${rightStr}`;
  }
  return formatScalar(entry);
}

function ReviewBadge({ label }: { label: ReviewLabel }) {
  if (label === "NEEDS_REVIEW") {
    return (
      <span className="inline-flex items-center gap-1 rounded border border-amber-300 bg-amber-100 px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide text-amber-950">
        NEEDS REVIEW
      </span>
    );
  }
  if (label === "KNOWN_HISTORICAL_FIX") {
    return (
      <span className="inline-flex items-center gap-1 rounded border border-sky-300 bg-sky-100 px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide text-sky-950">
        KNOWN HISTORICAL FIX (matches {LIVE_ENGINE_VERSION})
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded border border-emerald-300 bg-emerald-100 px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-emerald-950">
      MATCH
    </span>
  );
}

export function ExecutionFindingsPanel({
  run,
  outputVariable,
  inputFields,
  job,
  findings,
  steps,
  busy,
  errorMsg,
  onExecute,
  onRefreshJob,
  onDownloadBundle,
  onDownloadZip,
  householdSummary = null,
  findingsStatus,
  findingsError = null,
  householdSummaryStatus,
  householdSummaryError = null,
  householdSummaryErrorReason = null,
  olderComparison = null,
  olderComparisonCheck = "settled",
  onRetryEvidence,
  approvalMatchesScreen = true,
  clauses,
}: ExecutionFindingsPanelProps) {
  const [includeHistorical, setIncludeHistorical] = useState<boolean>(true);
  const [filterLabel, setFilterLabel] = useState<"ALL" | ReviewLabel>("ALL");
  const [lastExportMeta, setLastExportMeta] = useState<ExportBundle | null>(null);
  const [zipOutcome, setZipOutcome] = useState<ZipDownloadOutcome | null>(null);

  const unitByField = useMemo(
    () => new Map(inputFields.map((f) => [f.name, f.unit])),
    [inputFields]
  );

  const latestGenStep = useMemo(
    () => [...steps].reverse().find((s) => s.step_type === "GENERATE_BOUNDARIES"),
    [steps]
  );

  // The older engine version is whichever extra version the findings actually carry answers for.
  const olderVersionInFindings = useMemo(() => {
    for (const f of findings) {
      const other = Object.keys(f.engine_outputs).find((version) => version !== LIVE_ENGINE_VERSION);
      if (other) return other;
    }
    return null;
  }, [findings]);
  const hasHistoricalColumn = olderVersionInFindings !== null;

  const cachedHits = Math.max(0, Number(latestGenStep?.payload?.cached_hits ?? 0));
  const canDownload = Boolean(run.approved_hash) && run.status === "COMPLETE" && !busy;
  const zipOffered = Boolean(onDownloadZip) && zipOutcome !== "unavailable";

  const hasKnownHistoricalFix = useMemo(
    () => findings.some((f) => f.review_label === "KNOWN_HISTORICAL_FIX"),
    [findings]
  );

  const hasNeedsReview = useMemo(
    () => findings.some((f) => f.review_label === "NEEDS_REVIEW"),
    [findings]
  );

  const counts = useMemo(() => {
    let needsReview = 0;
    let knownFix = 0;
    let match = 0;
    let singletons = 0;
    for (const f of findings) {
      if (f.review_label === "NEEDS_REVIEW") needsReview++;
      else if (f.review_label === "KNOWN_HISTORICAL_FIX") knownFix++;
      else match++;
      if (f.changed_field === "(single)") singletons++;
    }
    return {
      total: findings.length,
      needsReview,
      knownFix,
      match,
      singletons,
      pairs: findings.length - singletons,
    };
  }, [findings]);

  // Omitted or idle status always means unconfirmed, never ready.
  const effectiveFindingsStatus: CoverageFetchStatus =
    findingsStatus ?? (findingsError ? "error" : "idle");

  const effectiveSummaryStatus: CoverageFetchStatus =
    householdSummaryStatus ?? (householdSummaryError ? "error" : "idle");

  const isEvidenceUnverifiable =
    householdSummaryErrorReason === "EVIDENCE_UNVERIFIABLE" ||
    (householdSummaryError ?? "").includes("EVIDENCE_UNVERIFIABLE");

  const generatedFromSteps = useMemo(() => getGeneratedFromSteps(steps), [steps]);
  const unambiguousRejectedCount = useMemo(() => getUnambiguousRejectedCount(steps), [steps]);
  const olderComparisonRequested = useMemo(() => {
    const latestExecuteQueued = [...steps]
      .reverse()
      .find((s) => s.step_type === "APPROVAL_GATE" && s.payload?.action === "execute_queued");
    return Boolean(latestExecuteQueued?.payload?.include_seeded_historical);
  }, [steps]);

  const summaryRunMismatch = householdSummary !== null && householdSummary.run_id !== run.id;
  const usableSummary = householdSummary !== null && !summaryRunMismatch ? householdSummary : null;

  const coverage = useMemo(() => {
    const isComplete = run.status === "COMPLETE";
    const bothReady = effectiveFindingsStatus === "ready" && effectiveSummaryStatus === "ready";
    const generated = usableSummary ? usableSummary.households_tested : null;
    const generatedValid = generated !== null && isValidNonNegativeInt(generated);
    const versionMetrics = (usableSummary?.versions ?? []).map((version) => {
      const compared = version.households_compared;
      const differing = version.households_differing;
      const invariantValid =
        generatedValid &&
        isValidNonNegativeInt(compared) &&
        isValidNonNegativeInt(differing) &&
        differing <= compared &&
        compared <= generated;
      const notComparable = invariantValid ? generated - compared : null;
      const hasInspectableDiffFinding = findings.some((finding) =>
        findingDiffersForVersion(finding, version.engine_version, outputVariable.type)
      );
      return {
        version,
        generated,
        compared,
        differing,
        notComparable,
        invariantValid,
        hasInspectableDiffFinding,
      };
    });

    const hasInvalidCounts =
      usableSummary !== null && (!generatedValid || versionMetrics.some((v) => !v.invariantValid));
    const hasCurrentEngine = versionMetrics.some(
      (v) => v.version.role === "current" && v.version.engine_version === LIVE_ENGINE_VERSION
    );
    const hasOlderEngine = versionMetrics.some((v) => v.version.role === "saved_older");
    const missingRequestedOlder =
      usableSummary !== null && olderComparisonRequested && !hasOlderEngine;
    const hasAnyDiffering = versionMetrics.some(
      (v) => isValidNonNegativeInt(v.differing) && v.differing > 0
    );
    const currentHasDifferences = versionMetrics.some(
      (v) => v.version.role === "current" && isValidNonNegativeInt(v.differing) && v.differing > 0
    );
    const olderHasDifferences = versionMetrics.some(
      (v) => v.version.role === "saved_older" && isValidNonNegativeInt(v.differing) && v.differing > 0
    );
    const currentVersionsMissingFindings =
      isComplete && bothReady
        ? versionMetrics.filter(
            (v) =>
              v.invariantValid &&
              v.version.role === "current" &&
              v.differing > 0 &&
              !v.hasInspectableDiffFinding
          )
        : [];
    const olderVersionsMissingFindings =
      isComplete && bothReady
        ? versionMetrics.filter(
            (v) =>
              v.invariantValid &&
              v.version.role === "saved_older" &&
              v.differing > 0 &&
              !v.hasInspectableDiffFinding
          )
        : [];
    const isZeroComparisons =
      usableSummary !== null &&
      generatedValid &&
      (generated === 0 ||
        versionMetrics.length === 0 ||
        versionMetrics.every((v) => v.invariantValid && v.compared === 0));
    const isPartialCoverage =
      usableSummary !== null &&
      generatedValid &&
      !isZeroComparisons &&
      versionMetrics.some((v) => v.invariantValid && v.compared < generated);

    let kind: CoverageKind;
    if (!isComplete) {
      kind = "not_complete";
    } else if (effectiveFindingsStatus === "loading" || effectiveSummaryStatus === "loading") {
      kind = "loading";
    } else if (effectiveFindingsStatus === "error" || effectiveSummaryStatus === "error") {
      kind = "fetch_error";
    } else if (!bothReady) {
      kind = "unconfirmed";
    } else if (summaryRunMismatch) {
      kind = "integrity_failure";
    } else if (usableSummary === null) {
      kind = "summary_unavailable";
    } else if (hasInvalidCounts || currentVersionsMissingFindings.length > 0) {
      kind = "integrity_failure";
    } else if (isZeroComparisons) {
      kind = "inconclusive_zero";
    } else if (!hasCurrentEngine) {
      kind = "missing_current_version";
    } else if (olderVersionsMissingFindings.length > 0 && !isPartialCoverage) {
      kind = "evidence_gap";
    } else if (missingRequestedOlder) {
      kind = "missing_older_comparison";
    } else if (isPartialCoverage) {
      kind = "partial_coverage";
    } else if (hasAnyDiffering) {
      kind = "differences_found";
    } else if (hasNeedsReview || hasKnownHistoricalFix) {
      kind = "findings_mismatch";
    } else if (!hasOlderEngine && olderComparisonCheck !== "settled") {
      kind = olderComparisonCheck === "waiting" ? "older_comparison_waiting" : "older_comparison_unconfirmed";
    } else {
      kind = "full_match";
    }

    return {
      kind,
      bothReady,
      generated,
      generatedValid,
      versionMetrics,
      hasInvalidCounts,
      hasCurrentEngine,
      missingRequestedOlder,
      hasAnyDiffering,
      currentHasDifferences,
      olderHasDifferences,
      currentVersionsMissingFindings,
      olderVersionsMissingFindings,
      isZeroComparisons,
      isPartialCoverage,
    };
  }, [
    run.status,
    usableSummary,
    summaryRunMismatch,
    effectiveFindingsStatus,
    effectiveSummaryStatus,
    findings,
    outputVariable.type,
    olderComparisonRequested,
    olderComparisonCheck,
    hasNeedsReview,
    hasKnownHistoricalFix,
  ]);

  const knownFixDisclosure =
    run.preset_disclosure ??
    findings.find((f) => f.review_label === "KNOWN_HISTORICAL_FIX")?.preset_disclosure ??
    "Known, already-fixed defect · not an accuracy result";

  const filteredFindings = useMemo(() => {
    if (filterLabel === "ALL") return findings;
    return findings.filter((f) => f.review_label === filterLabel);
  }, [findings, filterLabel]);

  const progressPct =
    job && job.progress_total > 0
      ? Math.min(100, Math.round((job.progress_done / job.progress_total) * 100))
      : 0;

  const canExecute =
    Boolean(run.approved_hash) &&
    approvalMatchesScreen &&
    run.status !== "QUEUED_ENGINE" &&
    run.status !== "RUNNING_ENGINE" &&
    run.status !== "COMPLETE";

  async function handleExportClick() {
    const bundle = await onDownloadBundle();
    if (bundle) {
      setLastExportMeta(bundle);
    }
  }

  async function handleZipClick() {
    if (!onDownloadZip) return;
    setZipOutcome(await onDownloadZip());
  }

  return (
    <div className="space-y-6">
      {/* Screen 4: Durable Engine Execution */}
      <section
        aria-label="Testing households around rule cutoffs"
        className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm"
      >
        <div className="flex flex-col gap-3 border-b border-slate-200 pb-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-900">
              4. Test households around the cutoffs
            </h2>
            <p className="mt-1 max-w-2xl text-xs leading-relaxed text-slate-600">
              Flipcheck builds test households, giving priority to pairs that differ by a single fact near a cutoff in
              the approved rule, and computes the answer for each in PolicyEngine, an independent open-source benefit
              rules engine. If the run is interrupted, saved answers are reused instead of starting over.
            </p>
            <p className="mt-1 text-[11px] text-slate-500">
              Engine version <code className="font-mono">policyengine-us {LIVE_ENGINE_VERSION}</code>
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            {olderComparison ? (
              <label className="inline-flex items-start gap-1.5 text-xs text-slate-700">
                <input
                  type="checkbox"
                  checked={includeHistorical}
                  onChange={(e) => setIncludeHistorical(e.target.checked)}
                  disabled={!canExecute || busy}
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-slate-300"
                />
                <span>
                  {olderComparison.version
                    ? `Also compare with saved results from the older version (${olderComparison.version})`
                    : "Also compare with saved results from an older engine version, if this example has any"}
                </span>
              </label>
            ) : null}

            <button
              type="button"
              disabled={!canExecute || busy}
              onClick={() => void onExecute(Boolean(olderComparison && includeHistorical))}
              className="inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-blue-800 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              {run.status === "COMPLETE"
                ? "Tests complete"
                : run.status === "QUEUED_ENGINE" || run.status === "RUNNING_ENGINE"
                  ? "Tests running…"
                  : "Run the tests"}
            </button>
          </div>
        </div>

        {canExecute && olderComparison?.details ? (
          <p role="status" className="mt-3 text-xs text-slate-600">
            {olderComparison.details === "loading"
              ? "Details for this example are still loading."
              : "Details for this example could not be loaded."}{" "}
            {includeHistorical
              ? "Older results will be compared if this example has any saved."
              : "This run will not compare with an older version."}
          </p>
        ) : null}

        {!run.approved_hash && run.status === "AWAITING_APPROVAL" ? (
          <p className="mt-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950">
            Testing is locked until a person approves the rule in step 3.
          </p>
        ) : null}

        {run.approved_hash && !approvalMatchesScreen && run.status === "AWAITING_APPROVAL" ? (
          <p className="mt-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950">
            Testing is locked because the rule or state shown on screen does not match the server&rsquo;s current approval. Preview and approve what is on screen first.
          </p>
        ) : null}

        {errorMsg ? (
          <div role="alert" className="mt-3 rounded border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900">
            {errorMsg}
          </div>
        ) : null}

        {job ? (
          <div className="mt-4 space-y-3 rounded-md border border-slate-200 bg-slate-50 p-4 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-slate-900">Test run:</span>
                <span
                  title={`Technical status: ${job.status}`}
                  className="rounded border border-slate-300 bg-white px-2 py-0.5 font-semibold text-slate-900"
                >
                  {friendlyJobStatus(job.status)}
                </span>
                <span className="text-slate-600">Engine {job.engine_version}</span>
                {job.queue_position !== null && job.status === "QUEUED" ? (
                  <span className="rounded bg-indigo-100 px-2 py-0.5 font-medium text-indigo-900">
                    #{job.queue_position} in line
                  </span>
                ) : null}
                {job.attempt > 1 ? (
                  <span className="inline-flex items-center gap-1 rounded border border-amber-300 bg-amber-100 px-2 py-0.5 font-medium text-amber-950">
                    <ServerCrash className="h-3.5 w-3.5" aria-hidden="true" />
                    Resumed after interruption · try {job.attempt}
                  </span>
                ) : null}
              </div>

              <button
                type="button"
                onClick={() => void onRefreshJob()}
                className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-100"
              >
                <RefreshCw className="h-3 w-3" aria-hidden="true" />
                Refresh progress
              </button>
            </div>

            <div>
              <div className="mb-1 flex items-center justify-between text-[11px] text-slate-700">
                <span>
                  Processed <strong>{job.progress_done}</strong> of <strong>{job.progress_total}</strong> cutoff
                  households
                  {cachedHits > 0
                    ? ` — ${cachedHits} of these answers were reused from saved engine results instead of being recomputed`
                    : ""}
                </span>
                <span className="font-mono">{progressPct}%</span>
              </div>
              <div
                className="h-2.5 w-full overflow-hidden rounded-full bg-slate-200"
                role="progressbar"
                aria-valuenow={progressPct}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-label="Engine evaluation progress"
              >
                <div
                  className={`h-full transition-all ${
                    job.status === "FAILED"
                      ? "bg-red-600"
                      : job.status === "COMPLETE"
                        ? "bg-emerald-600"
                        : "bg-blue-700"
                  }`}
                  style={{ width: `${progressPct}%` }}
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-4 text-[11px] text-slate-600">
              <span>
                Testing: <strong className="text-slate-800">{friendlyFieldLabel(outputVariable.name, outputVariable.definition)}</strong>
              </span>
              <details>
                <summary className="cursor-pointer font-medium">Technical details</summary>
                <p className="mt-1 font-mono">
                  job={job.job_id.slice(0, 8)} · heartbeat={job.heartbeat_at ?? "pending"} · target={outputVariable.name}
                  {job.attempt > 1 ? ` · attempt=${job.attempt}` : ""}
                </p>
              </details>
            </div>

            {job.error_text ? (
              <div className="rounded border border-red-200 bg-red-50 p-2 text-red-900">
                <p className="font-semibold">The test run reported an error:</p>
                <p className="mt-0.5 font-mono">{job.error_text}</p>
              </div>
            ) : null}
          </div>
        ) : (
          <p className="mt-3 text-xs text-slate-500">Tests have not started yet. When the rule is approved, press “Run the tests” above.</p>
        )}
      </section>

      {/* Screen 5: Findings Table & Safe Export */}
      <section
        aria-label="Review findings and regression export"
        className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm"
      >
        <div className="flex flex-col gap-3 border-b border-slate-200 pb-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-900">
              5. What did the tests find?
            </h2>
            <p className="mt-1 max-w-2xl text-xs leading-relaxed text-slate-600">
              When the engine&rsquo;s answer differs from the approved rule, the row is marked{" "}
              <strong>NEEDS REVIEW</strong>. That means a person should investigate — it is{" "}
              <strong>not</strong> proof of a bug in the engine, the rule reading, or the household setup. Other
              rows match, sometimes because a defect in an older engine version was already fixed.
            </p>
          </div>

          <div className="flex shrink-0 flex-col items-start gap-1.5 sm:items-end">
            {zipOffered ? (
              <button
                type="button"
                disabled={!canDownload}
                onClick={() => void handleZipClick()}
                className="inline-flex items-center gap-1.5 rounded-md border border-slate-800 bg-slate-900 px-3.5 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
              >
                <Download className="h-3.5 w-3.5" aria-hidden="true" />
                Download evidence package (.zip)
              </button>
            ) : null}
            <button
              type="button"
              disabled={!canDownload}
              onClick={() => void handleExportClick()}
              className={
                zipOffered
                  ? "text-xs font-medium text-slate-700 underline underline-offset-2 hover:text-slate-900 disabled:opacity-50"
                  : "inline-flex items-center gap-1.5 rounded-md border border-slate-800 bg-slate-900 px-3.5 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
              }
            >
              {zipOffered ? "or download only the findings as JSON" : "Download the findings as JSON"}
            </button>
          </div>
        </div>

        {(hasKnownHistoricalFix || run.preset_disclosure) && findings.length > 0 ? (
          <div
            role="note"
            className="mt-4 flex items-start gap-2.5 rounded-lg border-2 border-amber-400 bg-amber-50 p-3.5 text-xs text-amber-950"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
            <div className="min-w-0 space-y-1">
              <p className="font-semibold">Read this before the results</p>
              <p className="leading-relaxed [overflow-wrap:anywhere]">
                <LinkifiedText text={knownFixDisclosure} />
              </p>
            </div>
          </div>
        ) : null}

        {zipOutcome === "downloaded" ? (
          <div className="mt-4 flex items-start gap-2 rounded-md border border-emerald-200 bg-emerald-50 p-3 text-xs text-emerald-950">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
            <div className="min-w-0">
              <p className="font-semibold">The evidence package was downloaded</p>
              <p className="mt-0.5 text-[11px] leading-relaxed">
                The zip holds four files: <code className="font-mono">README.txt</code> (how to run the check and
                what it does and does not prove), <code className="font-mono">bundle.json</code> (the approved rule,
                its fingerprint and the findings), <code className="font-mono">households.json</code> (every
                household that was tested, with each engine answer) and{" "}
                <code className="font-mono">test_flipcheck_bundle.py</code> (a check anyone can run offline with
                pytest). It does not prove that the rule reading is legally correct.
              </p>
            </div>
          </div>
        ) : null}

        {zipOutcome === "unavailable" ? (
          <p className="mt-4 rounded-md border border-amber-200 bg-amber-50 p-3 text-xs text-amber-950">
            This server does not offer the evidence package for this check. You can still download the findings as
            JSON.
          </p>
        ) : null}

        {lastExportMeta ? (
          <div className="mt-4 flex items-start gap-2 rounded-md border border-emerald-200 bg-emerald-50 p-3 text-xs text-emerald-950">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
            <div className="min-w-0">
              <p className="font-semibold">
                Downloaded the findings as JSON, covering {lastExportMeta.findings.length}{" "}
                {lastExportMeta.findings.length === 1 ? "finding" : "findings"}
              </p>
              <p className="text-[11px]">
                This file contains the approved rule, the approval fingerprint, and the findings listed below with
                their engine answers. It does not list every tested household{zipOffered ? "; the evidence package does" : ""}.
              </p>
              <details className="mt-1 text-[11px] [overflow-wrap:anywhere]">
                <summary className="cursor-pointer font-medium">Technical details</summary>
                <p className="mt-0.5 font-mono">
                  approval_hash={lastExportMeta.approval_hash.slice(0, 16)}… · engines=
                  {lastExportMeta.engine_versions.join(", ")} · exported_at={lastExportMeta.exported_at}
                </p>
                <p className="mt-0.5 text-slate-700">
                  When a pair spans two distinct governing clauses, <code className="font-mono">clause_quote</code> in
                  the JSON joins the left and right verbatim quotes from{" "}
                  <code className="font-mono">target.clauses</code> with <code className="font-mono"> ‖ </code> (U+2016;
                  or <code className="font-mono"> /// </code> if a source quote contains{" "}
                  <code className="font-mono"> ‖ </code>).
                </p>
              </details>
            </div>
          </div>
        ) : null}

        {run.status === "COMPLETE" &&
        (coverage.kind === "integrity_failure" || coverage.kind === "missing_current_version") ? (
          <div
            role="alert"
            className="mt-4 flex items-start gap-2 rounded-md border-2 border-red-400 bg-red-50 p-3.5 text-xs text-red-950"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
            <div className="min-w-0 space-y-1">
              {coverage.kind === "missing_current_version" ? (
                <>
                  <p className="font-semibold">Summary is missing the current engine version</p>
                  <p>
                    The household summary does not include the current engine version ({LIVE_ENGINE_VERSION}), so
                    coverage cannot be confirmed or treated as a match.
                  </p>
                </>
              ) : (
                <>
                  <p className="font-semibold">Integrity failure in comparison coverage</p>
                  {summaryRunMismatch ? (
                    <p>
                      The household summary returned run_id{" "}
                      <code className="font-mono">{householdSummary?.run_id}</code>, which belongs to a different run
                      than <code className="font-mono">{run.id}</code>. Its counts were rejected.
                    </p>
                  ) : null}
                  {coverage.hasInvalidCounts ? (
                    <p>
                      Comparison counts violate the invariant 0 ≤ differing ≤ compared ≤ generated. Do not treat this
                      run as clean.
                    </p>
                  ) : null}
                  {coverage.currentVersionsMissingFindings.length > 0 ? (
                    <p>
                      The current engine version (
                      {coverage.currentVersionsMissingFindings.map((v) => v.version.engine_version).join(", ")}) reports
                      differing households, but no inspectable finding shows a mismatch on that version. Do not treat
                      this run as clean.
                    </p>
                  ) : null}
                </>
              )}
            </div>
          </div>
        ) : null}

        {run.status === "COMPLETE" && coverage.kind === "fetch_error" ? (
          <div
            role="alert"
            className="mt-4 flex items-start gap-2 rounded-md border border-red-300 bg-red-50 p-3.5 text-xs text-red-950"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
            <div className="min-w-0 space-y-1">
              {effectiveFindingsStatus === "error" && effectiveSummaryStatus === "error" ? (
                <p className="font-semibold">
                  Comparison findings and household comparison summary could not be loaded.
                </p>
              ) : effectiveFindingsStatus === "error" ? (
                <p className="font-semibold">
                  Comparison findings could not be loaded. Coverage cannot be treated as an all-clear.
                </p>
              ) : isEvidenceUnverifiable ? (
                <p className="font-semibold">
                  This completed run&rsquo;s evidence could not be verified (EVIDENCE_UNVERIFIABLE)
                </p>
              ) : (
                <p className="font-semibold">
                  Household comparison summary could not be loaded. Coverage cannot be confirmed from the findings
                  table alone.
                </p>
              )}
              {effectiveSummaryStatus === "error" && isEvidenceUnverifiable ? (
                <p>
                  The server could not verify the household summary against this run&rsquo;s saved evidence, so this
                  run cannot be reported as a match or all-clear.
                </p>
              ) : null}
              {effectiveFindingsStatus === "error" && findingsError ? (
                <p className="font-mono text-[11px] [overflow-wrap:anywhere]">{findingsError}</p>
              ) : null}
              {effectiveSummaryStatus === "error" && householdSummaryError ? (
                <p className="font-mono text-[11px] [overflow-wrap:anywhere]">{householdSummaryError}</p>
              ) : null}
              {effectiveFindingsStatus === "error" && coverage.hasAnyDiffering ? (
                <p>
                  The household summary reports differing households that cannot be inspected while findings are
                  unavailable.
                </p>
              ) : null}
              {effectiveSummaryStatus === "error" && !isEvidenceUnverifiable && generatedFromSteps !== null ? (
                <p>
                  Generated households recorded in step log: {generatedFromSteps.toLocaleString("en-US")}. Compared,
                  differing, and not-comparable counts are unavailable.
                </p>
              ) : null}
              {onRetryEvidence ? (
                <button
                  type="button"
                  onClick={onRetryEvidence}
                  className="inline-flex items-center gap-1 rounded border border-red-400 bg-white px-2.5 py-1 font-semibold text-red-950 hover:bg-red-100"
                >
                  <RefreshCw className="h-3 w-3" aria-hidden="true" />
                  Retry loading the evidence
                </button>
              ) : null}
            </div>
          </div>
        ) : null}

        {run.status === "COMPLETE" &&
        coverage.kind !== "integrity_failure" &&
        coverage.kind !== "missing_current_version" &&
        coverage.kind !== "fetch_error" ? (
          <div
            role="status"
            aria-live="polite"
            aria-atomic="true"
            aria-label="Coverage status"
            className={`mt-4 flex items-center gap-2 rounded-md border p-3.5 text-xs font-semibold ${
              coverage.kind === "full_match"
                ? "border-emerald-200 bg-emerald-50 text-emerald-950"
                : coverage.kind === "loading" ||
                    coverage.kind === "unconfirmed" ||
                    coverage.kind === "older_comparison_waiting"
                  ? "border-slate-200 bg-slate-50 text-slate-800"
                  : coverage.kind === "inconclusive_zero" ||
                      coverage.kind === "partial_coverage" ||
                      coverage.kind === "missing_older_comparison" ||
                      coverage.kind === "older_comparison_unconfirmed" ||
                      coverage.kind === "evidence_gap" ||
                      coverage.kind === "findings_mismatch"
                    ? "border-amber-300 bg-amber-50 text-amber-950"
                    : "border-slate-200 bg-slate-50 text-slate-900"
            }`}
          >
            {coverage.kind === "full_match" ? (
              <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
            ) : coverage.kind === "loading" ||
              coverage.kind === "unconfirmed" ||
              coverage.kind === "older_comparison_waiting" ? null : coverage.kind === "differences_found" &&
              !coverage.currentHasDifferences ? (
              <Info className="h-4 w-4 shrink-0 text-blue-700" aria-hidden="true" />
            ) : (
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
            )}
            <span>
              {coverage.kind === "loading"
                ? effectiveFindingsStatus === "loading" && effectiveSummaryStatus === "loading"
                  ? "Loading comparison findings and household coverage summary…"
                  : effectiveFindingsStatus === "loading"
                    ? "Loading comparison findings…"
                    : "Loading household comparison summary…"
                : coverage.kind === "unconfirmed"
                  ? summaryRunMismatch
                    ? "Coverage unconfirmed — the received summary belongs to a different run and was ignored."
                    : "Coverage unconfirmed — waiting for both findings and household summary for this run."
                  : coverage.kind === "summary_unavailable"
                    ? "Household comparison summary is unavailable — coverage cannot be confirmed."
                    : coverage.kind === "inconclusive_zero" && usableSummary
                      ? usableSummary.households_tested === 0
                        ? "Inconclusive — 0 households were generated, so no comparisons were performed. This is not an all-clear."
                        : coverage.versionMetrics.length === 0
                          ? "Inconclusive — no engine version comparison counts were returned. This is not an all-clear."
                          : `Inconclusive — 0 of ${usableSummary.households_tested.toLocaleString("en-US")} generated households were comparable. This is not an all-clear.`
                      : coverage.kind === "evidence_gap"
                        ? `Evidence gap — no inspectable findings show the differing households in the saved older version (${coverage.olderVersionsMissingFindings.map((v) => v.version.engine_version).join(", ")}); the scorer builds findings from current results.`
                        : coverage.kind === "missing_older_comparison"
                          ? "Older engine comparison is missing — this run requested saved older-version results, but the summary omits the older engine version."
                          : coverage.kind === "partial_coverage"
                            ? "Partial coverage — some generated households could not be compared. Do not treat uncompared households as passing."
                            : coverage.kind === "differences_found"
                              ? coverage.currentHasDifferences
                                ? "Differences found — review required."
                                : coverage.olderHasDifferences
                                  ? "Full coverage — differences reported in saved older version (0 differing in current engine)."
                                  : "Differences found — review required."
                              : coverage.kind === "findings_mismatch"
                                ? "Review required — flagged findings appear below even though the summary reports 0 differing households."
                                : coverage.kind === "older_comparison_waiting"
                                  ? "Checking whether this run also asked for an older-version comparison…"
                                  : coverage.kind === "older_comparison_unconfirmed" && usableSummary
                                    ? `Current version: all ${householdsLabel(usableSummary.households_tested)} were compared with 0 differing. The older-version comparison could not be confirmed.`
                                    : usableSummary
                                      ? `Full match — all ${householdsLabel(usableSummary.households_tested)} were compared with 0 differing.`
                                      : "Coverage unconfirmed."}
            </span>
          </div>
        ) : null}

        {run.status === "COMPLETE" &&
        coverage.kind === "summary_unavailable" &&
        usableSummary === null ? (
          <div
            role="note"
            aria-label="Comparison coverage"
            className="mt-3 rounded-md border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-950"
          >
            <p className="font-semibold">Household comparison summary is unavailable</p>
            <p className="mt-1">
              Coverage cannot be confirmed from the findings table alone, so this run cannot be reported as an
              all-clear.
              {generatedFromSteps !== null
                ? ` Step log recorded ${generatedFromSteps.toLocaleString("en-US")} generated ${generatedFromSteps === 1 ? "household" : "households"}; compared, differing, and not-comparable counts are unavailable.`
                : ""}
            </p>
          </div>
        ) : null}

        {usableSummary ? (
          <div
            role="note"
            aria-label="Household counts"
            className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-3.5 text-xs text-slate-800"
          >
            <p className="text-sm font-semibold text-slate-900">
              {householdsLabel(usableSummary.households_tested)}{" "}
              {usableSummary.households_tested === 1 ? "was" : "were"} generated
            </p>
            {coverage.versionMetrics.length > 0 ? (
              <ul className="mt-1.5 space-y-1.5">
                {coverage.versionMetrics.map(({ version, generated, compared, differing, notComparable, invariantValid }) => (
                  <li key={`${version.role}-${version.engine_version}`}>
                    <div>
                      <strong>
                        {differing.toLocaleString("en-US")} of {householdsLabel(compared)}
                      </strong>{" "}
                      got a different answer from the approved rule in{" "}
                      {version.role === "saved_older"
                        ? `the older version (${version.engine_version}), using saved results`
                        : `the current engine version (${version.engine_version})`}
                      .
                      {invariantValid && notComparable !== null && notComparable > 0
                        ? ` The other ${notComparable.toLocaleString("en-US")} could not be compared (not comparable — skip reason unavailable).`
                        : null}
                      {!invariantValid
                        ? " Counts for this version fail 0 ≤ differing ≤ compared ≤ generated."
                        : null}
                    </div>
                    <div className="mt-0.5 font-mono text-[11px] text-slate-600">
                      Generated: {generated === null ? "unavailable" : generated.toLocaleString("en-US")} · Compared:{" "}
                      {compared.toLocaleString("en-US")} · Differing: {differing.toLocaleString("en-US")} · Not
                      comparable: {invariantValid && notComparable !== null ? notComparable.toLocaleString("en-US") : "invalid"}
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-1.5 font-mono text-[11px] text-slate-600">
                Generated: {usableSummary.households_tested.toLocaleString("en-US")} · Compared: 0 · Differing: 0 · Not
                comparable: {usableSummary.households_tested.toLocaleString("en-US")}
              </p>
            )}
            {coverage.olderVersionsMissingFindings.length > 0 && coverage.kind !== "evidence_gap" ? (
              <p className="mt-1.5 text-[11px] text-amber-900">
                No inspectable findings show the differing households in the saved older version (
                {coverage.olderVersionsMissingFindings.map((v) => v.version.engine_version).join(", ")}) — the scorer
                builds findings from current results.
              </p>
            ) : null}
            {unambiguousRejectedCount !== null &&
            unambiguousRejectedCount > 0 &&
            coverage.versionMetrics.some((v) => v.invariantValid && v.notComparable !== null && v.notComparable > 0) ? (
              <p className="mt-1.5 text-[11px] text-slate-700">
                Engine steps recorded {unambiguousRejectedCount.toLocaleString("en-US")} rejected{" "}
                {unambiguousRejectedCount === 1 ? "row" : "rows"}; individual skip reasons for uncompared households are
                not provided by the summary.
              </p>
            ) : null}
            <p className="mt-2 text-[11px] leading-relaxed text-slate-600">
              Each row is a <strong>pair</strong> of households that differ by one fact, or a{" "}
              <strong>single-household check</strong>. {findingsCountSummary(counts.pairs, counts.singletons)} Counted
              separately from household counts above.
            </p>
          </div>
        ) : null}

        {findings.length === 0 ? (
          <p className="py-8 text-center text-xs text-slate-600">
            {run.status !== "COMPLETE"
              ? "Results will appear here when the tests finish."
              : coverage.kind === "loading"
                ? "Loading comparison results…"
                : coverage.kind === "unconfirmed"
                  ? "Comparison results are unconfirmed until both findings and household summary finish loading for this run."
                  : effectiveFindingsStatus === "error"
                    ? "Findings could not be loaded. Do not treat this run as clean."
                    : coverage.kind === "integrity_failure" || coverage.kind === "missing_current_version"
                      ? "No finding rows are accessible to inspect the issue reported above."
                      : coverage.kind === "summary_unavailable" || coverage.kind === "fetch_error"
                        ? "Household comparison summary is unavailable — coverage cannot be confirmed."
                        : coverage.kind === "inconclusive_zero"
                          ? "Inconclusive: 0 comparable households were evaluated, so there are no findings to review. This is not an all-clear."
                          : coverage.kind === "evidence_gap"
                            ? "Evidence gap: no inspectable findings show the differing households reported for the saved older version."
                            : coverage.kind === "missing_older_comparison"
                              ? "Older engine comparison is missing, so this run cannot be reported as a full match."
                              : coverage.kind === "partial_coverage"
                                ? "Partial coverage: some generated households were not comparable. Do not treat uncompared households as passing."
                                : coverage.kind === "older_comparison_waiting" ||
                                    coverage.kind === "older_comparison_unconfirmed"
                                  ? "The current version has no findings to review."
                                  : "Full match: 0 findings were flagged across all compared households."}
          </p>
        ) : (
          <div className="mt-4 space-y-4">

            {/* Summary & Filters */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap gap-1.5 text-xs">
                <button
                  type="button"
                  onClick={() => setFilterLabel("ALL")}
                  className={`rounded-md border px-2.5 py-1 font-medium ${
                    filterLabel === "ALL"
                      ? "border-slate-900 bg-slate-900 text-white"
                      : "border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                  }`}
                >
                  All findings ({counts.total})
                </button>
                <button
                  type="button"
                  onClick={() => setFilterLabel("NEEDS_REVIEW")}
                  className={`rounded-md border px-2.5 py-1 font-medium ${
                    filterLabel === "NEEDS_REVIEW"
                      ? "border-amber-700 bg-amber-700 text-white"
                      : "border-amber-300 bg-amber-50 text-amber-950 hover:bg-amber-100"
                  }`}
                >
                  NEEDS REVIEW ({counts.needsReview})
                </button>
                <button
                  type="button"
                  onClick={() => setFilterLabel("KNOWN_HISTORICAL_FIX")}
                  className={`rounded-md border px-2.5 py-1 font-medium ${
                    filterLabel === "KNOWN_HISTORICAL_FIX"
                      ? "border-sky-700 bg-sky-700 text-white"
                      : "border-sky-300 bg-sky-50 text-sky-950 hover:bg-sky-100"
                  }`}
                >
                  KNOWN HISTORICAL FIX ({counts.knownFix})
                </button>
                <button
                  type="button"
                  onClick={() => setFilterLabel("MATCH")}
                  className={`rounded-md border px-2.5 py-1 font-medium ${
                    filterLabel === "MATCH"
                      ? "border-emerald-700 bg-emerald-700 text-white"
                      : "border-emerald-300 bg-emerald-50 text-emerald-950 hover:bg-emerald-100"
                  }`}
                >
                  MATCH ({counts.match})
                </button>
              </div>
            </div>

            {/* Counterexample Pairs Table */}
            {/* On narrow screens each pair is a stacked card; from the md breakpoint it is a table. */}
            <div className="rounded-md border border-slate-200 md:overflow-x-auto">
              <table className="block w-full text-left text-xs md:table md:min-w-full md:divide-y md:divide-slate-200">
                <thead className="hidden bg-slate-50 text-[11px] font-semibold uppercase tracking-wide text-slate-600 md:table-header-group">
                  <tr>
                    <th className="px-3 py-2.5">Result</th>
                    <th className="px-3 py-2.5">What changed</th>
                    <th className="px-3 py-2.5">The two households</th>
                    <th className="px-3 py-2.5">What the approved rule says</th>
                    <th className="px-3 py-2.5">What the engine computed</th>
                    {hasHistoricalColumn ? (
                      <th className="px-3 py-2.5">Older version {olderVersionInFindings} (saved)</th>
                    ) : null}
                    <th className="px-3 py-2.5">Official quote</th>
                  </tr>
                </thead>
                <tbody className="block divide-y divide-slate-200 bg-white md:table-row-group">
                  {filteredFindings.map((row) => {
                    const changedUnit = unitByField.get(row.changed_field);
                    const leftChanged = formatFieldValue(row.left_inputs[row.changed_field], changedUnit);
                    const rightChanged = formatFieldValue(row.right_inputs[row.changed_field], changedUnit);
                    const otherInputs = Object.entries(row.left_inputs)
                      .filter(([k]) => k !== row.changed_field)
                      .map(([k, v]) => `${humanizeIdentifier(k)}: ${formatScalar(v)}`)
                      .join(", ");

                    return (
                      <tr key={row.id} className="block py-1.5 align-top hover:bg-slate-50/70 md:table-row md:py-0">
                        <td className="block px-3 py-1.5 md:table-cell md:py-3">
                          <div className="space-y-1">
                            <ReviewBadge label={row.review_label} />
                            <div className="text-[10px] text-slate-500">{friendlyDataOrigin(row.data_origin)}</div>
                          </div>
                        </td>
                        <td className="block px-3 py-1.5 md:table-cell md:py-3">
                          <MobileCellLabel>What changed</MobileCellLabel>
                          <div className="font-mono font-semibold text-slate-900">{row.pair_id}</div>
                          <div className="text-[11px] text-slate-700" title={`Technical field: ${row.changed_field}`}>
                            {humanizeIdentifier(row.changed_field)}
                          </div>
                        </td>
                        <td className="block px-3 py-1.5 md:table-cell md:py-3">
                          <MobileCellLabel>The two households</MobileCellLabel>
                          <div className="font-mono font-semibold text-slate-900">
                            {leftChanged} <span className="text-slate-600">vs</span> {rightChanged}
                          </div>
                          {otherInputs ? (
                            <div className="mt-1 font-mono text-[11px] text-slate-600 [overflow-wrap:anywhere]">{otherInputs}</div>
                          ) : null}
                        </td>
                        <td className="block px-3 py-1.5 font-mono text-slate-900 md:table-cell md:py-3">
                          <MobileCellLabel>What the approved rule says</MobileCellLabel>
                          {formatScalar(row.expected_left)} → {formatScalar(row.expected_right)}
                        </td>
                        <td className="block px-3 py-1.5 font-mono text-slate-900 md:table-cell md:py-3">
                          <MobileCellLabel>What the engine computed</MobileCellLabel>
                          {renderEngineOutputPair(row.engine_outputs[LIVE_ENGINE_VERSION])}
                        </td>
                        {hasHistoricalColumn && olderVersionInFindings ? (
                          <td className="block px-3 py-1.5 font-mono text-slate-800 md:table-cell md:py-3">
                            <MobileCellLabel>Older version {olderVersionInFindings} (saved)</MobileCellLabel>
                            {renderEngineOutputPair(row.engine_outputs[olderVersionInFindings])}
                          </td>
                        ) : null}
                        <td className="block px-3 py-1.5 text-slate-700 [overflow-wrap:anywhere] md:table-cell md:max-w-xs md:py-3">
                          <MobileCellLabel>Official quote</MobileCellLabel>
                          {(() => {
                            const parts = splitClauseQuote(row.clause_quote, clauses);
                            if (parts.length === 0) return "—";
                            if (parts.length === 1) return `“${parts[0]}”`;
                            return (
                              <div className="space-y-1">
                                {parts.map((part, idx) => (
                                  <div key={idx}>“{part}”</div>
                                ))}
                              </div>
                            );
                          })()}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
