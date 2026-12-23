"use client";

import React from "react";
import { Activity, AlertCircle, CheckCircle2, Clock, RefreshCw } from "lucide-react";
import { formatUsd } from "@/lib/safety";
import type { RunStepEvent, StepType } from "@/lib/types";

interface TracePanelProps {
  steps: RunStepEvent[];
  sseState: "idle" | "connecting" | "connected" | "reconnecting" | "closed";
  lastEventId: number | null;
  onReconnect: () => void;
}

const STEP_LABELS: Record<StepType, string> = {
  INDEX_SENTENCES: "Index Official Text into Numbered Sentences",
  DRAFT_LLM: "Single-Call Structured Clause & AST Compilation",
  CHECK_AST: "Deterministic AST, Quote & Coverage Verification",
  REVISION: "Human Revision Recorded",
  APPROVAL_GATE: "Cryptographic Human Approval Gate",
  GENERATE_BOUNDARIES: "Deterministic Boundary Household Synthesis",
  ENGINE_CHUNK: "PolicyEngine 2.239.23 Chunk Evaluation",
  COMPLETE: "Run & Findings Complete",
  ERROR: "Step Error",
};

function summarizePayload(step: RunStepEvent): string {
  const p = step.payload ?? {};
  if (step.step_type === "INDEX_SENTENCES") {
    return `${p.source_count ?? "?"} source(s), ${p.rule_text_bytes ?? "?"} bytes indexed`;
  }
  if (step.step_type === "DRAFT_LLM") {
    const cached = p.cached_preset ? ` · cached tour (${String(p.cached_preset)})` : "";
    return `${p.clause_count ?? 0} clauses drafted · abstain=${String(Boolean(p.abstain))}${cached}`;
  }
  if (step.step_type === "CHECK_AST") {
    return `checker_valid=${String(p.checker_valid)} · unmapped=${p.unmapped_count ?? 0}`;
  }
  if (step.step_type === "REVISION") {
    return `Revision #${p.revision ?? "?"} saved · checker_valid=${String(p.checker_valid)}`;
  }
  if (step.step_type === "APPROVAL_GATE") {
    if (p.action === "execute_queued") {
      return `Execution queued (historical=${String(Boolean(p.include_seeded_historical))})`;
    }
    return `Locked hash ${String(p.approval_hash ?? "").slice(0, 12)}...`;
  }
  if (step.step_type === "GENERATE_BOUNDARIES") {
    return `${p.households_count ?? "?"} boundary households · cached_hits=${p.cached_hits ?? 0}`;
  }
  if (step.step_type === "ENGINE_CHUNK") {
    return `Chunk #${p.chunk_index ?? "?"}: evaluated ${p.evaluated ?? 0}, progress ${p.progress_done ?? 0}/${p.progress_total ?? 0}`;
  }
  if (step.step_type === "COMPLETE") {
    return `${p.findings_count ?? 0} counterexample pair(s) recorded across ${p.progress_total ?? 0} households`;
  }
  return "";
}

export function TracePanel({ steps, sseState, lastEventId, onReconnect }: TracePanelProps) {
  return (
    <section
      aria-label="Live SSE compilation and execution trace"
      className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm"
    >
      <div className="flex flex-col gap-2 border-b border-slate-200 pb-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-base font-semibold text-slate-900">2. Live Event Trace (SSE)</h2>
          <p className="text-xs text-slate-600">
            Streams durable Postgres <code className="font-mono">run_steps</code> with{" "}
            <code className="font-mono">Last-Event-ID</code> resume so reconnects never miss a step.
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
            SSE: {sseState}
            {lastEventId !== null ? (
              <span className="font-mono text-[11px] text-slate-500">· Last-Event-ID={lastEventId}</span>
            ) : null}
          </span>
          <button
            type="button"
            onClick={onReconnect}
            className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-50"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Reconnect SSE
          </button>
        </div>
      </div>

      {steps.length === 0 ? (
        <p className="py-6 text-center text-xs text-slate-500">Waiting for first run step event...</p>
      ) : (
        <ol className="mt-4 space-y-2.5">
          {steps.map((step) => {
            const isFailed = step.status === "FAILED";
            const isComplete = step.status === "COMPLETE";
            const summary = summarizePayload(step);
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
                  <div className="flex items-center gap-2">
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
                      {STEP_LABELS[step.step_type] ?? step.step_type}
                    </span>
                    <span className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-700 border border-slate-200">
                      {step.status}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-slate-500">
                    {step.model_id ? <span>{step.model_id}</span> : null}
                    {Number(step.cost_usd) > 0 ? <span>{formatUsd(step.cost_usd)}</span> : null}
                    {step.latency_ms > 0 ? <span>{step.latency_ms}ms</span> : null}
                  </div>
                </div>

                {summary ? <p className="mt-1 pl-6 text-slate-700">{summary}</p> : null}
                {step.error_text ? (
                  <p className="mt-1 pl-6 font-mono text-red-800">{step.error_text}</p>
                ) : null}
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
