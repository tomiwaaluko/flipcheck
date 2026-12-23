"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { RotateCcw, ShieldCheck } from "lucide-react";
import { AgplFooter, AgplSourceControls } from "@/components/AgplSourceBar";
import { ApprovalGatePanel } from "@/components/ApprovalGatePanel";
import { ExecutionFindingsPanel } from "@/components/ExecutionFindingsPanel";
import { HonestyBanner } from "@/components/HonestyBanner";
import { RuleSetupPanel } from "@/components/RuleSetupPanel";
import { TracePanel } from "@/components/TracePanel";
import { TransparencyBar } from "@/components/TransparencyBar";
import { ApiClientError, flipcheckApi, subscribeRunEvents } from "@/lib/api";
import { friendlyApiError } from "@/lib/copy";
import type {
  ApprovalPreviewResponse,
  ClauseSpec,
  CompilationResponse,
  EngineJobResponse,
  EngineVariablesResponse,
  ExportBundle,
  FindingRow,
  OpenQuestion,
  PresetResponse,
  RunCreateRequest,
  RunResponse,
  RunStepEvent,
  SourceOfferResponse,
} from "@/lib/types";

const TERMINAL_RUN_STATUSES = new Set(["COMPLETE", "FAILED", "HALTED_SPEND_CAP"]);

function formatError(err: unknown): string {
  if (err instanceof ApiClientError) {
    return friendlyApiError(err.code, err.message);
  }
  if (err instanceof Error) {
    if (err.message === "Failed to fetch" || err.message.includes("NetworkError")) {
      return "The app could not reach the server. Check that the API is running, then try again.";
    }
    return err.message;
  }
  return String(err);
}

export function FlipcheckWorkspace() {
  // Bootstrap metadata
  const [sourceOffer, setSourceOffer] = useState<SourceOfferResponse | null>(null);
  const [sourceError, setSourceError] = useState<string | null>(null);
  const [presets, setPresets] = useState<PresetResponse[]>([]);
  const [presetsLoading, setPresetsLoading] = useState(true);
  const [presetsError, setPresetsError] = useState<string | null>(null);
  const [engineVars, setEngineVars] = useState<EngineVariablesResponse | null>(null);
  const [engineVarsLoading, setEngineVarsLoading] = useState(true);
  const [engineVarsError, setEngineVarsError] = useState<string | null>(null);

  // Active run state
  const [activeRequest, setActiveRequest] = useState<RunCreateRequest | null>(null);
  const [run, setRun] = useState<RunResponse | null>(null);
  const [compilation, setCompilation] = useState<CompilationResponse | null>(null);
  const [approvalPreview, setApprovalPreview] = useState<ApprovalPreviewResponse | null>(null);
  const [lastLockedHash, setLastLockedHash] = useState<string | null>(null);
  const [steps, setSteps] = useState<RunStepEvent[]>([]);
  const [job, setJob] = useState<EngineJobResponse | null>(null);
  const [findings, setFindings] = useState<FindingRow[]>([]);

  // SSE state
  const [sseState, setSseState] = useState<"idle" | "connecting" | "connected" | "reconnecting" | "closed">("idle");
  const [lastEventId, setLastEventId] = useState<number | null>(null);
  const [sseReconnectKey, setSseReconnectKey] = useState(0);

  // Action busy/error states
  const [setupBusy, setSetupBusy] = useState(false);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [gateBusy, setGateBusy] = useState(false);
  const [gateError, setGateError] = useState<string | null>(null);
  const [execBusy, setExecBusy] = useState(false);
  const [execError, setExecError] = useState<string | null>(null);

  const runStatusRef = useRef<string | null>(null);
  runStatusRef.current = run?.status ?? null;

  const loadSourceOffer = useCallback(async () => {
    setSourceError(null);
    try {
      const data = await flipcheckApi.getSourceOffer();
      setSourceOffer(data);
    } catch (err) {
      setSourceError(formatError(err));
    }
  }, []);

  const loadBootstrap = useCallback(async () => {
    setPresetsLoading(true);
    setPresetsError(null);
    setEngineVarsLoading(true);
    setEngineVarsError(null);

    await Promise.all([
      flipcheckApi
        .listPresets()
        .then((data) => setPresets(data))
        .catch((err) => setPresetsError(formatError(err)))
        .finally(() => setPresetsLoading(false)),
      flipcheckApi
        .getEngineVariables()
        .then((data) => setEngineVars(data))
        .catch((err) => setEngineVarsError(formatError(err)))
        .finally(() => setEngineVarsLoading(false)),
    ]);
  }, []);

  useEffect(() => {
    void loadSourceOffer();
    void loadBootstrap();
  }, [loadSourceOffer, loadBootstrap]);

  const syncRunAndArtifacts = useCallback(async (runId: string) => {
    const latestRun = await flipcheckApi.getRun(runId);
    setRun(latestRun);
    if (latestRun.active_compilation_id) {
      const comp = await flipcheckApi.getCompilation(runId, latestRun.active_compilation_id);
      setCompilation(comp);
    }
    if (
      latestRun.status === "QUEUED_ENGINE" ||
      latestRun.status === "RUNNING_ENGINE" ||
      latestRun.status === "COMPLETE" ||
      latestRun.status === "FAILED"
    ) {
      try {
        const latestJob = await flipcheckApi.getJob(runId);
        setJob(latestJob);
      } catch {
        // Job may not exist if run failed during drafting
      }
    }
    if (latestRun.status === "COMPLETE") {
      const f = await flipcheckApi.getFindings(runId);
      setFindings(f);
    }
  }, []);

  // SSE subscription with Last-Event-ID reconnect
  useEffect(() => {
    if (!run?.id) return;
    const runId = run.id;

    const unsubscribe = subscribeRunEvents(
      runId,
      {
        onEvent: (ev) => {
          setSteps((prev) => {
            if (prev.some((s) => s.step_index === ev.step_index)) {
              return prev.map((s) => (s.step_index === ev.step_index ? ev : s));
            }
            return [...prev, ev].sort((a, b) => a.step_index - b.step_index);
          });
          setLastEventId((prev) => (prev === null || ev.step_index > prev ? ev.step_index : prev));

          if (
            ev.step_type === "CHECK_AST" ||
            ev.step_type === "REVISION" ||
            ev.step_type === "ENGINE_CHUNK" ||
            ev.step_type === "COMPLETE" ||
            ev.step_type === "ERROR"
          ) {
            void syncRunAndArtifacts(runId);
          }
        },
        onStatusChange: (status, evId) => {
          setSseState(status);
          if (evId !== null) setLastEventId(evId);
        },
      },
      {
        initialLastEventId: sseReconnectKey > 0 ? lastEventId : null,
        isRunTerminal: () => TERMINAL_RUN_STATUSES.has(runStatusRef.current ?? ""),
      }
    );

    return () => {
      unsubscribe();
    };
    // Intentionally re-subscribe only when run.id or manual reconnect key changes
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run?.id, sseReconnectKey, syncRunAndArtifacts]);

  // Poll job progress while engine execution is active
  useEffect(() => {
    if (!run?.id) return;
    if (run.status !== "QUEUED_ENGINE" && run.status !== "RUNNING_ENGINE") return;
    const runId = run.id;

    const timer = setInterval(() => {
      void (async () => {
        try {
          const [latestJob, latestRun] = await Promise.all([
            flipcheckApi.getJob(runId),
            flipcheckApi.getRun(runId),
          ]);
          setJob(latestJob);
          setRun(latestRun);
          if (latestRun.status === "COMPLETE") {
            const f = await flipcheckApi.getFindings(runId);
            setFindings(f);
          }
        } catch {
          // Ignore transient polling error; SSE/next tick retries
        }
      })();
    }, 1200);

    return () => clearInterval(timer);
  }, [run?.id, run?.status]);

  async function handleStartRun(request: RunCreateRequest, mode: "tour" | "live") {
    setSetupBusy(true);
    setSetupError(null);
    setGateError(null);
    setExecError(null);

    try {
      const idempotencyKey = `web-${crypto.randomUUID()}`;
      const created = await flipcheckApi.createRun(request, idempotencyKey);
      setActiveRequest(request);
      setRun(created);
      setSteps([]);
      setLastEventId(null);
      setApprovalPreview(null);
      setLastLockedHash(null);
      setJob(null);
      setFindings([]);
      setCompilation(null);

      if (mode === "tour" && created.data_origin !== "RECORDED_TRACE") {
        setSetupError(
          "No saved walkthrough was available for this example, so Flipcheck drafted it live with the model instead. The status bar labels this honestly."
        );
      }

      if (created.active_compilation_id) {
        const comp = await flipcheckApi.getCompilation(created.id, created.active_compilation_id);
        setCompilation(comp);
      }
    } catch (err) {
      setSetupError(formatError(err));
    } finally {
      setSetupBusy(false);
    }
  }

  async function handleRerunLive() {
    if (!activeRequest) return;
    await handleStartRun({ ...activeRequest, use_cached_preset: false }, "live");
  }

  async function handleSaveRevision(payload: {
    base_compilation_id: string;
    clauses: ClauseSpec[];
    rule: unknown;
    open_questions: OpenQuestion[];
  }) {
    if (!run) return;
    setGateBusy(true);
    setGateError(null);
    try {
      const updatedComp = await flipcheckApi.createRevision(run.id, payload);
      setCompilation(updatedComp);
      setApprovalPreview(null);
      const updatedRun = await flipcheckApi.getRun(run.id);
      setRun(updatedRun);
    } catch (err) {
      setGateError(formatError(err));
    } finally {
      setGateBusy(false);
    }
  }

  async function handlePreviewApproval(compilationId: string, stateCode: string) {
    if (!run) return;
    setGateBusy(true);
    setGateError(null);
    try {
      const prev = await flipcheckApi.previewApproval(run.id, {
        compilation_id: compilationId,
        context_defaults: { state_code: stateCode },
      });
      setApprovalPreview(prev);
    } catch (err) {
      setGateError(formatError(err));
    } finally {
      setGateBusy(false);
    }
  }

  async function handleApprove(
    compilationId: string,
    approvalHash: string,
    stateCode: string,
    reviewerLabel: string
  ) {
    if (!run) return;
    setGateBusy(true);
    setGateError(null);
    try {
      const approvedRun = await flipcheckApi.approveRun(run.id, {
        compilation_id: compilationId,
        approval_hash: approvalHash,
        context_defaults: { state_code: stateCode },
        reviewer_label: reviewerLabel,
      });
      setRun(approvedRun);
      setLastLockedHash(approvedRun.approved_hash);
    } catch (err) {
      setGateError(formatError(err));
    } finally {
      setGateBusy(false);
    }
  }

  async function handleTestStaleExecute(staleHash: string) {
    if (!run) return;
    setGateBusy(true);
    setGateError(null);
    try {
      await flipcheckApi.executeRun(run.id, {
        approval_hash: staleHash,
        include_seeded_historical: false,
      });
    } catch (err) {
      setGateError(formatError(err));
    } finally {
      setGateBusy(false);
    }
  }

  async function handleExecute(includeSeededHistorical: boolean) {
    if (!run || !run.approved_hash) return;
    setExecBusy(true);
    setExecError(null);
    try {
      const startedJob = await flipcheckApi.executeRun(run.id, {
        approval_hash: run.approved_hash,
        include_seeded_historical: includeSeededHistorical,
      });
      setJob(startedJob);
      const latestRun = await flipcheckApi.getRun(run.id);
      setRun(latestRun);
    } catch (err) {
      setExecError(formatError(err));
    } finally {
      setExecBusy(false);
    }
  }

  async function handleRefreshJob() {
    if (!run) return;
    try {
      const [latestJob, latestRun] = await Promise.all([
        flipcheckApi.getJob(run.id),
        flipcheckApi.getRun(run.id),
      ]);
      setJob(latestJob);
      setRun(latestRun);
      if (latestRun.status === "COMPLETE") {
        const f = await flipcheckApi.getFindings(run.id);
        setFindings(f);
      }
    } catch (err) {
      setExecError(formatError(err));
    }
  }

  async function handleDownloadBundle(): Promise<ExportBundle | null> {
    if (!run) return null;
    setExecBusy(true);
    setExecError(null);
    try {
      const bundle = await flipcheckApi.exportBundle(run.id);
      const jsonStr = JSON.stringify(bundle, null, 2);
      const blob = new Blob([jsonStr], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `flipcheck-bundle-${run.id.slice(0, 8)}.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      return bundle;
    } catch (err) {
      setExecError(formatError(err));
      return null;
    } finally {
      setExecBusy(false);
    }
  }

  function handleResetWorkspace() {
    setActiveRequest(null);
    setRun(null);
    setCompilation(null);
    setApprovalPreview(null);
    setLastLockedHash(null);
    setSteps([]);
    setJob(null);
    setFindings([]);
    setSseState("idle");
    setLastEventId(null);
    setSetupError(null);
    setGateError(null);
    setExecError(null);
  }

  return (
    <div className="flex min-h-screen flex-col">
      <HonestyBanner />

      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-col gap-3 px-4 py-4 sm:flex-row sm:items-center sm:justify-between sm:px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-slate-900 text-white">
              <ShieldCheck className="h-5 w-5" aria-hidden="true" />
            </div>
            <div>
              <h1 className="text-lg font-bold tracking-tight text-slate-900">Flipcheck</h1>
              <p className="text-xs text-slate-600">
                Tests benefit and tax rules against an independent engine — a person approves every rule first
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {run ? (
              <button
                type="button"
                onClick={handleResetWorkspace}
                className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50"
              >
                <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                Start over with a new rule
              </button>
            ) : null}
            <AgplSourceControls
              sourceOffer={sourceOffer}
              sourceError={sourceError}
              onRetry={() => void loadSourceOffer()}
            />
          </div>
        </div>
      </header>

      <main className="mx-auto w-full max-w-7xl flex-1 space-y-6 px-4 py-6 sm:px-6">
        <TransparencyBar
          run={run}
          steps={steps}
          onRerunLive={() => void handleRerunLive()}
          rerunDisabled={setupBusy}
        />

        {!run ? (
          <RuleSetupPanel
            presets={presets}
            presetsLoading={presetsLoading}
            presetsError={presetsError}
            engineVars={engineVars}
            engineVarsLoading={engineVarsLoading}
            engineVarsError={engineVarsError}
            submitting={setupBusy}
            submitError={setupError}
            onRetryBootstrap={() => void loadBootstrap()}
            onStartRun={handleStartRun}
          />
        ) : (
          <div className="space-y-6">
            <TracePanel
              steps={steps}
              sseState={sseState}
              lastEventId={lastEventId}
              onReconnect={() => setSseReconnectKey((k) => k + 1)}
            />

            {compilation && activeRequest ? (
              <ApprovalGatePanel
                run={run}
                sources={activeRequest.sources}
                inputFields={activeRequest.input_fields}
                compilation={compilation}
                approvalPreview={approvalPreview}
                lastLockedHash={lastLockedHash}
                busy={gateBusy}
                errorMsg={gateError}
                onSaveRevision={handleSaveRevision}
                onPreviewApproval={handlePreviewApproval}
                onApprove={handleApprove}
                onTestStaleExecute={handleTestStaleExecute}
              />
            ) : null}

            {activeRequest ? (
              <ExecutionFindingsPanel
                run={run}
                outputVariable={activeRequest.output_variable}
                inputFields={activeRequest.input_fields}
                job={job}
                findings={findings}
                steps={steps}
                busy={execBusy}
                errorMsg={execError}
                onExecute={handleExecute}
                onRefreshJob={handleRefreshJob}
                onDownloadBundle={handleDownloadBundle}
              />
            ) : null}
          </div>
        )}
      </main>

      <AgplFooter
        sourceOffer={sourceOffer}
        sourceError={sourceError}
        onRetry={() => void loadSourceOffer()}
      />
    </div>
  );
}
