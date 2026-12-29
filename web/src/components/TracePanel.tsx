"use client";

import React from "react";
import { Activity, AlertCircle, CheckCircle2, Clock, RefreshCw } from "lucide-react";
import { describeDraftStep, friendlyStepStatus } from "@/lib/copy";
import { formatUsd } from "@/lib/safety";
import type { RunStepEvent, SourceOrigin, StepType } from "@/lib/types";

interface TracePanelProps {
  steps: RunStepEvent[];
  sseState: "idle" | "connecting" | "connected" | "reconnecting" | "closed";
  lastEventId: number | null;
  onReconnect: () => void;
  /** Who wrote each saved revision, keyed by revision id, as recorded by the server. */
  compilationOrigins?: Record<string, SourceOrigin>;
}

const STEP_LABELS: Record<StepType, string> = {
  INDEX_SENTENCES: "Number the official text",
  DRAFT_LLM: "Draft quoted rule clauses",
  CHECK_AST: "Check quotes, logic, and coverage",
  REVISION: "Save the person's revision",
  APPROVAL_GATE: "Lock the approved rule",
  GENERATE_BOUNDARIES: "Create cutoff test households",
  ENGINE_CHUNK: "Run a batch in PolicyEngine",
  COMPLETE: "Finish and prepare findings",
  ERROR: "Step failed",
};

function plural(count: number, singular: string, pluralForm = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : pluralForm}`;
}

function draftStepText(step: RunStepEvent, origins: Record<string, SourceOrigin>) {
  const p = step.payload ?? {};
  const compilationId = typeof p.compilation_id === "string" ? p.compilation_id : null;
  return describeDraftStep({
    clauseCount: Number(p.clause_count ?? 0),
    abstain: Boolean(p.abstain),
    fromSavedWalkthrough: Boolean(p.cached_preset),
    modelId: step.model_id,
    origin: compilationId ? origins[compilationId] ?? null : null,
  });
}

function stepLabel(step: RunStepEvent, origins: Record<string, SourceOrigin>): string {
  if (step.step_type === "DRAFT_LLM") return draftStepText(step, origins).label;
  if (step.step_type === "APPROVAL_GATE" && step.payload?.action === "execute_queued") {
    return "Put the tests in the queue";
  }
  return STEP_LABELS[step.step_type] ?? step.step_type;
}

function summarizePayload(step: RunStepEvent, origins: Record<string, SourceOrigin>): string {
  const p = step.payload ?? {};
  if (step.step_type === "INDEX_SENTENCES") {
    const count = Number(p.source_count ?? 0);
    return count > 0 ? `${plural(count, "official source")} indexed` : "Official text indexed";
  }
  if (step.step_type === "DRAFT_LLM") {
    return draftStepText(step, origins).summary;
  }
  if (step.step_type === "CHECK_AST") {
    const valid = Boolean(p.checker_valid);
    const unmapped = Number(p.unmapped_count ?? 0);
    const coverage =
      unmapped > 0
        ? `${plural(unmapped, "part")} of the text still ${unmapped === 1 ? "needs" : "need"} review`
        : "no uncovered text reported";
    return `${valid ? "Automatic checks passed" : "Automatic checks need attention"} · ${coverage}`;
  }
  if (step.step_type === "REVISION") {
    const valid = Boolean(p.checker_valid);
    return `Revision #${p.revision ?? "?"} saved · ${valid ? "automatic checks passed" : "automatic checks need attention"}`;
  }
  if (step.step_type === "APPROVAL_GATE") {
    if (p.action === "execute_queued") {
      return Boolean(p.include_seeded_historical)
        ? "Tests queued for the approved rule · will also compare with saved results from the older engine version"
        : "Tests queued for the approved rule";
    }
    const hash = String(p.approval_hash ?? "");
    return hash ? `Approval fingerprint locked (${hash.slice(0, 12)}…)` : "Approval fingerprint locked";
  }
  if (step.step_type === "GENERATE_BOUNDARIES") {
    const count = Number(p.total_households ?? p.households_count ?? 0);
    const cached = Math.min(count, Number(p.cached_hits ?? 0));
    const created = `${plural(count, "cutoff test household")} created`;
    if (cached <= 0) return `${created} · the engine computes an answer for each one now`;
    if (cached >= count) {
      return `${created} · the engine already had a saved answer for every one, so none is recomputed`;
    }
    return `${created} · saved engine answers reused for ${cached}, the other ${count - cached} computed now`;
  }
  if (step.step_type === "ENGINE_CHUNK") {
    const evaluated = Number(p.evaluated ?? 0);
    const done = Number(p.progress_done ?? 0);
    const total = Number(p.progress_total ?? 0);
    return `Batch ${p.chunk_index ?? "?"} tested ${plural(evaluated, "household")} · ${done} of ${total} done`;
  }
  if (step.step_type === "COMPLETE") {
    const findings = Number(p.findings_count ?? 0);
    const total = Number(p.progress_total ?? 0);
    return `${plural(findings, "household pair")} ready for review across ${plural(total, "test household")}`;
  }
  return "";
}

export function TracePanel({ steps, sseState, lastEventId, onReconnect, compilationOrigins = {} }: TracePanelProps) {
  // The stream ends by itself after the final step. Without that step, "closed" is still a problem.
  const runFinished = steps.some((step) => step.step_type === "COMPLETE" && step.status === "COMPLETE");
  const sseLabel =
    sseState === "connected"
      ? "connected"
      : sseState === "connecting"
        ? "connecting"
        : sseState === "reconnecting"
          ? "reconnecting"
          : sseState === "closed"
            ? runFinished
              ? "run finished"
              : "closed"
            : "waiting";

  return (
    <section
      aria-label="Live progress of the rule check"
      className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm"
    >
      <div className="flex flex-col gap-2 border-b border-slate-200 pb-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-base font-semibold text-slate-900">2. Watch the check run</h2>
          <p className="text-xs text-slate-600">
            Each step is saved on the server as it happens. If you refresh or reopen this page, the check comes back
            from where it was.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="inline-flex items-center gap-1.5 rounded border border-slate-200 bg-slate-50 px-2.5 py-1 font-medium text-slate-700">
            <Activity
              className={`h-3.5 w-3.5 ${
                sseState === "connected"
                  ? "text-emerald-600"
                  : sseState === "reconnecting" || sseState === "connecting"
                    ? "text-amber-600"
                    : "text-slate-400"
              }`}
              aria-hidden="true"
            />
            Live feed: {sseLabel}
            {lastEventId !== null ? (
              <span className="font-mono text-[11px] text-slate-500" title="Technical event cursor">
                · event {lastEventId}
              </span>
            ) : null}
          </span>
          <button
            type="button"
            onClick={onReconnect}
            className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-50"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Reconnect live feed
          </button>
        </div>
      </div>

      {steps.length === 0 ? (
        <p className="py-6 text-center text-xs text-slate-500">Waiting for the first step…</p>
      ) : (
        <ol className="mt-4 space-y-2.5">
          {steps.map((step) => {
            const isFailed = step.status === "FAILED";
            const isComplete = step.status === "COMPLETE";
            const summary = summarizePayload(step, compilationOrigins);
            return (
              <li
                key={step.step_index}
                className={`rounded-md border p-3 text-xs ${
                  isFailed
                    ? "border-red-200 bg-red-50"
                    : isComplete
                      ? "border-slate-200 bg-slate-50"
                      : "border-blue-200 bg-blue-50/40"
                }`}
              >
                <div className="flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    {isFailed ? (
                      <AlertCircle className="h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
                    ) : isComplete ? (
                      <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
                    ) : (
                      <Clock className="h-4 w-4 shrink-0 text-blue-700" aria-hidden="true" />
                    )}
                    <span className="font-mono text-[11px] font-semibold text-slate-500">
                      #{step.step_index}
                    </span>
                    <span className="font-semibold text-slate-900">
                      {stepLabel(step, compilationOrigins)}
                    </span>
                    <span
                      title={`Technical status: ${step.status}`}
                      className="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] font-medium text-slate-700"
                    >
                      {friendlyStepStatus(step.status)}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-slate-500">
                    {step.model_id && !step.payload?.cached_preset ? <span>{step.model_id}</span> : null}
                    {Number(step.cost_usd) > 0 ? <span>{formatUsd(step.cost_usd)}</span> : null}
                    {step.latency_ms > 0 ? <span>{step.latency_ms}ms</span> : null}
                  </div>
                </div>

                {summary ? <p className="mt-1 pl-6 text-slate-700">{summary}</p> : null}
                {step.error_text ? (
                  <p className="mt-1 pl-6 text-red-800">
                    <span className="font-semibold">Technical detail:</span>{" "}
                    <span className="font-mono">{step.error_text}</span>
                  </p>
                ) : null}
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
