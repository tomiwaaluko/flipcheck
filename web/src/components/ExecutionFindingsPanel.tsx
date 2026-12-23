"use client";

import React, { useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  Play,
  RefreshCw,
  ServerCrash,
  ShieldCheck,
} from "lucide-react";
import { LIVE_ENGINE_VERSION } from "@/lib/config";
import { friendlyDataOrigin, friendlyFieldLabel, friendlyJobStatus, humanizeIdentifier } from "@/lib/copy";
import { formatFieldValue, formatScalar } from "@/lib/safety";
import type {
  EngineJobResponse,
  EngineVersionPairOutput,
  ExportBundle,
  FindingRow,
  InputFieldSpec,
  OutputVariableSpec,
  ReviewLabel,
  RunResponse,
  RunStepEvent,
} from "@/lib/types";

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
        KNOWN HISTORICAL FIX (matches 2.239.23)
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
}: ExecutionFindingsPanelProps) {
  const [includeHistorical, setIncludeHistorical] = useState<boolean>(Boolean(run.case_id));
  const [filterLabel, setFilterLabel] = useState<"ALL" | ReviewLabel>("ALL");
  const [lastExportMeta, setLastExportMeta] = useState<ExportBundle | null>(null);

  const unitByField = useMemo(
    () => new Map(inputFields.map((f) => [f.name, f.unit])),
    [inputFields]
  );

  const latestGenStep = useMemo(
    () => [...steps].reverse().find((s) => s.step_type === "GENERATE_BOUNDARIES"),
    [steps]
  );

  const hasHistoricalColumn = useMemo(
    () => findings.some((f) => "2.239.12" in f.engine_outputs),
    [findings]
  );

  const hasKnownHistoricalFix = useMemo(
    () => findings.some((f) => f.review_label === "KNOWN_HISTORICAL_FIX"),
    [findings]
  );

  const counts = useMemo(() => {
    let needsReview = 0;
    let knownFix = 0;
    let match = 0;
    for (const f of findings) {
      if (f.review_label === "NEEDS_REVIEW") needsReview++;
      else if (f.review_label === "KNOWN_HISTORICAL_FIX") knownFix++;
      else match++;
    }
    return { total: findings.length, needsReview, knownFix, match };
  }, [findings]);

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
    run.status !== "QUEUED_ENGINE" &&
    run.status !== "RUNNING_ENGINE" &&
    run.status !== "COMPLETE";

  async function handleExportClick() {
    const bundle = await onDownloadBundle();
    if (bundle) {
      setLastExportMeta(bundle);
    }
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
              4. Test households on both sides of each cutoff
            </h2>
            <p className="mt-1 max-w-2xl text-xs leading-relaxed text-slate-600">
              Flipcheck builds pairs of households that differ by a single fact — one just below a cutoff in the
              approved rule, one just above — and computes the answer for each in PolicyEngine, an independent
              open-source benefit rules engine. If the run is interrupted, it resumes where it stopped instead of
              starting over.
            </p>
            <p className="mt-1 text-[11px] text-slate-500">
              Engine version <code className="font-mono">policyengine-us {LIVE_ENGINE_VERSION}</code>
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            {run.case_id ? (
              <label className="inline-flex items-center gap-1.5 text-xs text-slate-700">
                <input
                  type="checkbox"
                  checked={includeHistorical}
                  onChange={(e) => setIncludeHistorical(e.target.checked)}
                  disabled={!canExecute || busy}
                  className="h-3.5 w-3.5 rounded border-slate-300"
                />
                Also compare with saved results from the older version (2.239.12)
              </label>
            ) : null}

            <button
              type="button"
              disabled={!canExecute || busy}
              onClick={() => void onExecute(Boolean(run.case_id && includeHistorical))}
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

        {!run.approved_hash && run.status === "AWAITING_APPROVAL" ? (
          <p className="mt-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950">
            Testing is locked. Approve the rule in step 3 first — this makes sure the computer can only test a rule a person has read and approved.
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
                  Tested <strong>{job.progress_done}</strong> of <strong>{job.progress_total}</strong> cutoff
                  households
                  {latestGenStep && Number(latestGenStep.payload.cached_hits ?? 0) > 0
                    ? ` — ${String(latestGenStep.payload.cached_hits)} already done, resumed from checkpoint`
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
              <strong>not</strong> proof of a bug in the engine, the rule reading, or the household setup. Rows can
              also match, or match only because a defect in an older engine version was already fixed (disclosed
              below when relevant).
            </p>
          </div>

          <button
            type="button"
            disabled={!run.approved_hash || run.status !== "COMPLETE" || busy}
            onClick={() => void handleExportClick()}
            className="inline-flex items-center gap-1.5 rounded-md border border-slate-800 bg-slate-900 px-3.5 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            Download evidence file
          </button>
        </div>

        {(hasKnownHistoricalFix || run.preset_disclosure) && findings.length > 0 ? (
          <div
            role="note"
            className="mt-4 flex items-start gap-2.5 rounded-lg border-2 border-amber-400 bg-amber-50 p-3.5 text-xs text-amber-950"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
            <div className="space-y-1">
              <p className="font-bold uppercase tracking-wide">{knownFixDisclosure}</p>
            </div>
          </div>
        ) : null}

        {lastExportMeta ? (
          <div className="mt-4 flex items-start gap-2 rounded-md border border-emerald-200 bg-emerald-50 p-3 text-xs text-emerald-950">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
            <div>
              <p className="font-semibold">
                Downloaded a verified evidence file covering {lastExportMeta.findings.length} household pair(s)
              </p>
              <p className="text-[11px]">
                The file contains the approved rule, the approval fingerprint, the test households, and every engine
                answer — enough for anyone to check the results independently.
              </p>
              <details className="mt-1 text-[11px]">
                <summary className="cursor-pointer font-medium">Technical details</summary>
                <p className="mt-0.5 font-mono">
                  approval_hash={lastExportMeta.approval_hash.slice(0, 16)}… · engines=
                  {lastExportMeta.engine_versions.join(", ")} · exported_at={lastExportMeta.exported_at}
                </p>
              </details>
            </div>
          </div>
        ) : null}

        {findings.length === 0 ? (
          <p className="py-8 text-center text-xs text-slate-500">
            {run.status === "COMPLETE"
              ? "The tests finished. Every household pair was consistent with the approved rule or its labeled comparisons — nothing needs review."
              : "Results will appear here when the tests finish."}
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
                  All ({counts.total})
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
            <div className="overflow-x-auto rounded-md border border-slate-200">
              <table className="min-w-full divide-y divide-slate-200 text-left text-xs">
                <thead className="bg-slate-50 text-[11px] font-semibold uppercase tracking-wide text-slate-600">
                  <tr>
                    <th className="px-3 py-2.5">Result</th>
                    <th className="px-3 py-2.5">What changed</th>
                    <th className="px-3 py-2.5">The two households</th>
                    <th className="px-3 py-2.5">What the approved rule says</th>
                    <th className="px-3 py-2.5">What the engine computed</th>
                    {hasHistoricalColumn ? <th className="px-3 py-2.5">Older version 2.239.12 (saved)</th> : null}
                    <th className="px-3 py-2.5">Official quote</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200 bg-white">
                  {filteredFindings.map((row) => {
                    const changedUnit = unitByField.get(row.changed_field);
                    const leftChanged = formatFieldValue(row.left_inputs[row.changed_field], changedUnit);
                    const rightChanged = formatFieldValue(row.right_inputs[row.changed_field], changedUnit);
                    const otherInputs = Object.entries(row.left_inputs)
                      .filter(([k]) => k !== row.changed_field)
                      .map(([k, v]) => `${humanizeIdentifier(k)}: ${formatScalar(v)}`)
                      .join(", ");

                    return (
                      <tr key={row.id} className="align-top hover:bg-slate-50/70">
                        <td className="px-3 py-3">
                          <div className="space-y-1">
                            <ReviewBadge label={row.review_label} />
                            <div className="text-[10px] text-slate-500">{friendlyDataOrigin(row.data_origin)}</div>
                          </div>
                        </td>
                        <td className="px-3 py-3">
                          <div className="font-mono font-semibold text-slate-900">{row.pair_id}</div>
                          <div className="text-[11px] text-slate-700" title={`Technical field: ${row.changed_field}`}>
                            {humanizeIdentifier(row.changed_field)}
                          </div>
                        </td>
                        <td className="px-3 py-3">
                          <div className="font-mono font-semibold text-slate-900">
                            {leftChanged} <span className="text-slate-400">vs</span> {rightChanged}
                          </div>
                          {otherInputs ? (
                            <div className="mt-1 font-mono text-[11px] text-slate-600 break-all">{otherInputs}</div>
                          ) : null}
                        </td>
                        <td className="px-3 py-3 font-mono text-slate-900">
                          {formatScalar(row.expected_left)} → {formatScalar(row.expected_right)}
                        </td>
                        <td className="px-3 py-3 font-mono text-slate-900">
                          {renderEngineOutputPair(row.engine_outputs[LIVE_ENGINE_VERSION])}
                        </td>
                        {hasHistoricalColumn ? (
                          <td className="px-3 py-3 font-mono text-slate-800">
                            {renderEngineOutputPair(row.engine_outputs["2.239.12"])}
                          </td>
                        ) : null}
                        <td className="max-w-xs px-3 py-3 text-slate-700">
                          {row.clause_quote ? `“${row.clause_quote}”` : "—"}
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
