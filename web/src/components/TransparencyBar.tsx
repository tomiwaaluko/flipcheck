"use client";

import React from "react";
import { Cpu, DollarSign, RefreshCw, ShieldCheck } from "lucide-react";
import { DAILY_SPEND_CAP_USD, GLOBAL_SPEND_CAP_USD, MAX_OUTPUT_TOKENS, RUN_SPEND_CAP_USD } from "@/lib/config";
import { friendlyRunStatus } from "@/lib/copy";
import { formatUsd } from "@/lib/safety";
import type { RunResponse, RunStepEvent, SourceOrigin } from "@/lib/types";

interface TransparencyBarProps {
  run: RunResponse | null;
  steps: RunStepEvent[];
  onRerunLive?: () => void;
  rerunDisabled?: boolean;
  /** Who wrote each saved revision, keyed by revision id, as recorded by the server. */
  compilationOrigins?: Record<string, SourceOrigin>;
  /** False when the rule or state on screen does not match the server's approved_hash. */
  approvalVerified?: boolean;
}

/**
 * Says where this run's engine answers came from, using the server's own count of
 * answers it reused from saved results. Returns null until the tests have started.
 */
export function describeEngineAnswerSource(steps: RunStepEvent[]): string | null {
  const genStep = [...steps].reverse().find((s) => s.step_type === "GENERATE_BOUNDARIES");
  if (!genStep) return null;
  const total = Number(genStep.payload?.total_households ?? 0);
  const reused = Math.min(total, Number(genStep.payload?.cached_hits ?? 0));
  if (total <= 0) return null;
  if (reused <= 0) return "engine answers computed live in this run";
  if (reused >= total) return "every engine answer reused from saved results, none recomputed";
  return `${reused} of ${total} engine answers reused from saved results, the rest computed live`;
}

export function TransparencyBar({
  run,
  steps,
  onRerunLive,
  rerunDisabled,
  compilationOrigins = {},
  approvalVerified = true,
}: TransparencyBarProps) {
  const draftStep = [...steps].reverse().find((s) => s.step_type === "DRAFT_LLM");
  // A step that only loaded saved data carries a placeholder in model_id, not a model that ran.
  const llmStep = draftStep && !draftStep.payload?.cached_preset ? draftStep : undefined;
  const draftCompilationId =
    typeof draftStep?.payload?.compilation_id === "string" ? draftStep.payload.compilation_id : null;
  const draftOrigin = draftCompilationId ? compilationOrigins[draftCompilationId] ?? null : null;
  const fromSavedWalkthrough = run?.data_origin === "RECORDED_TRACE";
  const answerSource = describeEngineAnswerSource(steps);
  const testsNotStarted = run?.status === "DRAFTING" || run?.status === "AWAITING_APPROVAL";
  const testingText = answerSource ?? (testsNotStarted ? "tests not run yet" : null);
  const draftText = fromSavedWalkthrough
    ? draftOrigin === "HUMAN_REVISION"
      ? "Saved walkthrough · rule written by an AI coding agent"
      : draftOrigin === "LLM_DRAFT"
        ? "Saved walkthrough · saved model draft"
        : "Saved walkthrough"
    : llmStep?.model_id
      ? "Drafted live by the model"
      : "Live mode";
  const modelText = llmStep?.model_id
    ? llmStep.model_id
    : fromSavedWalkthrough
      ? draftOrigin === "HUMAN_REVISION"
        ? "none called in this run (an AI coding agent wrote this rule during development)"
        : draftOrigin === "LLM_DRAFT"
          ? "none called now — saved model draft"
          : "none called for this saved walkthrough"
      : "not used yet";
  const approved = Boolean(run?.approved_hash) && approvalVerified;
  const spendNum = run ? Number(run.total_cost_usd) : 0;
  const spendPct = Math.min(100, Math.round(((Number.isFinite(spendNum) ? spendNum : 0) / RUN_SPEND_CAP_USD) * 100));

  if (!run) {
    return (
      <section aria-label="Model transparency and spend meter" className="idle-spend">
        <span className="inline-flex items-center gap-2">
          <Cpu size={17} aria-hidden="true" />
          No check is running yet.
          <span className="sr-only">Start with an example rule above, or paste official rule text.</span>
        </span>
        <span>Model: {modelText}</span>
        <span>Model spend: {formatUsd(spendNum)} / ${RUN_SPEND_CAP_USD.toFixed(2)} cap for this check</span>
        <span>(${DAILY_SPEND_CAP_USD.toFixed(2)}/day ? ${GLOBAL_SPEND_CAP_USD.toFixed(2)} total)</span>
      </section>
    );
  }

  const statusTone: Record<string, string> = {
    DRAFTING: "bg-blue-100 text-blue-900 border-blue-200",
    AWAITING_APPROVAL: "bg-amber-100 text-amber-900 border-amber-200",
    QUEUED_ENGINE: "bg-indigo-100 text-indigo-900 border-indigo-200",
    RUNNING_ENGINE: "bg-indigo-100 text-indigo-900 border-indigo-200",
    COMPLETE: "bg-emerald-100 text-emerald-900 border-emerald-200",
    FAILED: "bg-red-100 text-red-900 border-red-200",
    HALTED_SPEND_CAP: "bg-red-100 text-red-900 border-red-200",
  };

  return (
    <section
      aria-label="Model transparency and spend meter"
      className="rounded-lg border border-slate-200 bg-white px-4 py-3 shadow-sm"
    >
      <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap items-center gap-2 text-xs">
              <span
                title={`Technical status: ${run.status}`}
                className={`inline-flex items-center rounded border px-2 py-0.5 font-semibold ${
                  run.status === "AWAITING_APPROVAL" && approved
                    ? "bg-emerald-100 text-emerald-900 border-emerald-200"
                    : statusTone[run.status] ?? "bg-slate-100 text-slate-800 border-slate-200"
                }`}
              >
                {friendlyRunStatus(run.status, approved)}
              </span>
              <span className="text-slate-600" title={`Check ID: ${run.id}`}>
                Current check <span className="font-mono text-[11px] text-slate-500">{run.id.slice(0, 8)}</span>
              </span>
              <span className="rounded border border-slate-200 bg-slate-50 px-2 py-0.5 font-medium text-slate-700">
                {run.jurisdiction} · {run.period}
              </span>
              {fromSavedWalkthrough ? (
                <span className="inline-flex items-center gap-1.5 rounded border border-sky-200 bg-sky-50 px-2 py-0.5 font-medium text-sky-900">
                  {draftText}
                  {testingText ? ` · ${testingText}` : ""}
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 rounded border border-emerald-200 bg-emerald-50 px-2 py-0.5 font-medium text-emerald-900">
                  <ShieldCheck className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  {draftText}
                  {testingText ? ` · ${testingText}` : ""}
                </span>
              )}
        </div>

        <div className="flex flex-wrap items-center gap-4 text-xs">
          <div className="flex items-center gap-1.5 text-slate-700">
            <Cpu className="h-3.5 w-3.5 text-slate-500" aria-hidden="true" />
            <span>
              Model:{" "}
              <strong className={llmStep?.model_id ? "font-mono text-slate-900" : "text-slate-900"}>{modelText}</strong>
              {llmStep?.provider ? <span className="text-slate-500"> ({llmStep.provider})</span> : null}
            </span>
            {llmStep?.model_id ? (
              <span className="text-slate-500">
                · {llmStep.input_tokens} in / {llmStep.output_tokens} out (max {MAX_OUTPUT_TOKENS}) ·{" "}
                {llmStep.latency_ms}ms
              </span>
            ) : null}
          </div>

          <div className="flex items-center gap-2">
            <DollarSign className="h-3.5 w-3.5 text-slate-500" aria-hidden="true" />
            <div>
              <div className="flex items-center gap-2">
                <span className="font-medium text-slate-800">
                  Model spend: <span className="font-mono">{formatUsd(spendNum)}</span> /{" "}
                  <span className="font-mono">${RUN_SPEND_CAP_USD.toFixed(2)}</span> cap for this check
                </span>
                <span className="hidden text-[11px] text-slate-500 sm:inline">
                  (${DAILY_SPEND_CAP_USD.toFixed(2)}/day · ${GLOBAL_SPEND_CAP_USD.toFixed(2)} total)
                </span>
              </div>
              <div
                className="mt-1 h-1.5 w-36 overflow-hidden rounded-full bg-slate-100"
                role="progressbar"
                aria-valuenow={spendPct}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-label="Model spend against the 25 cent run cap"
              >
                <div
                  className={`h-full transition-all ${spendPct >= 80 ? "bg-red-600" : "bg-blue-600"}`}
                  style={{ width: `${spendPct}%` }}
                />
              </div>
            </div>
          </div>

          {run?.data_origin === "RECORDED_TRACE" && onRerunLive ? (
            <button
              type="button"
              onClick={onRerunLive}
              disabled={rerunDisabled}
              className="inline-flex items-center gap-1.5 rounded-md border border-blue-700 bg-blue-700 px-3 py-1.5 text-xs font-medium text-white shadow-sm hover:bg-blue-800 disabled:opacity-50"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Run live model draft (calls paid model)
            </button>
          ) : null}
        </div>
      </div>
    </section>
  );
}
