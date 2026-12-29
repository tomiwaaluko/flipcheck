"use client";

import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { AlertCircle, Info, Loader2, RotateCcw } from "lucide-react";
import { AgplFooter, AgplSourceControls } from "@/components/AgplSourceBar";
import { ApprovalGatePanel } from "@/components/ApprovalGatePanel";
import {
  ExecutionFindingsPanel,
  type CoverageFetchStatus,
  type OlderComparisonCheck,
  type ZipDownloadOutcome,
} from "@/components/ExecutionFindingsPanel";
import { HonestyBanner } from "@/components/HonestyBanner";
import { ExampleDisclosure, exampleName } from "@/components/ExampleCard";
import { RuleSetupPanel } from "@/components/RuleSetupPanel";
import { TracePanel } from "@/components/TracePanel";
import { TransparencyBar } from "@/components/TransparencyBar";
import {
  ApiClientError,
  SubmissionIdempotencyTracker,
  flipcheckApi,
  formatValidationReason,
  subscribeRunEvents,
} from "@/lib/api";
import { friendlyApiError } from "@/lib/copy";
import {
  RunSnapshotOrder,
  clearPendingIdempotency,
  isRunId,
  loadRunRequest,
  readLastRunId,
  readPendingIdempotency,
  readRunParam,
  rememberLastRunId,
  requestFromApprovalTarget,
  savePendingIdempotency,
  saveRunRequest,
  writeRunParam,
} from "@/lib/runStore";
import type {
  ApprovalPreviewResponse,
  ClauseSpec,
  CompilationResponse,
  EngineJobResponse,
  EngineVariablesResponse,
  ExportBundle,
  FindingRow,
  HouseholdSummaryResponse,
  OpenQuestion,
  PresetExtrasResponse,
  PresetResponse,
  RunCreateRequest,
  RunResponse,
  RunStepEvent,
  SourceOfferResponse,
  SourceOrigin,
} from "@/lib/types";

const TERMINAL_RUN_STATUSES = new Set(["COMPLETE", "FAILED", "HALTED_SPEND_CAP"]);
const JOB_RUN_STATUSES = new Set(["QUEUED_ENGINE", "RUNNING_ENGINE", "COMPLETE", "FAILED"]);

/** How long to wait before asking a starting engine again when the server gives no Retry-After. */
const ENGINE_RETRY_DEFAULT_SECONDS = 5;
const ENGINE_RETRY_MAX_SECONDS = 30;
/** Stop retrying by ourselves after about three minutes and show a manual retry instead. */
const ENGINE_RETRY_MAX_ATTEMPTS = 36;
/** Bounded retries (1s, 2s, 4s, 8s, 16s) for brief network drops while the server restarts. */
const ENGINE_NETWORK_RETRY_MAX_ATTEMPTS = 5;

/** How long a finished run waits for its recorded execution step before the older comparison counts as unconfirmed. */
const EXECUTE_STEP_WAIT_MS = 10_000;
/** Overlapping reads that disagree are settled by one more read, this long after the last disagreement. */
const RUN_CONFLICT_SETTLE_MS = 250;

type RestorePhase = "checking" | "restoring" | "ready";

interface WorkspaceNotice {
  title: string;
  detail: string;
  /** Set when loading failed for a reason that may pass, so the same check can be tried again. */
  retryRunId?: string;
}

interface RecoveredDetails {
  request: RunCreateRequest | null;
  preview: ApprovalPreviewResponse | null;
  stateCode: string | null;
}

function isTransientNetworkError(err: unknown): boolean {
  if (err instanceof ApiClientError) return false;
  return (
    err instanceof TypeError ||
    (err instanceof Error &&
      (err.message === "Failed to fetch" ||
        err.message.includes("NetworkError") ||
        err.message.includes("Load failed")))
  );
}

function formatError(err: unknown): string {
  if (err instanceof ApiClientError) {
    const reasonMessage = formatValidationReason(err.details?.reason);
    if (reasonMessage) return reasonMessage;
    if (err.status === 402) {
      return `The spend cap stopped this draft. No automatic retry will run. You can start a genuinely new submission below if you want to make a new paid model call. [${err.code}]`;
    }
    if (err.status === 409 && err.code === "IDEMPOTENCY_KEY_CONFLICT") {
      return "This submission key was already used with a different request body. No automatic retry will run. Use the button below to start a genuinely new submission (new paid model call). [IDEMPOTENCY_KEY_CONFLICT]";
    }
    return friendlyApiError(err.code, err.message, err.retryAfterSeconds);
  }
  if (err instanceof Error) {
    if (err.message === "Failed to fetch" || err.message.includes("NetworkError")) {
      return "The app could not reach the server. Check that the API is running, then try again.";
    }
    return err.message;
  }
  return String(err);
}

function saveBlobAs(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/**
 * The run record itself does not return the rule text, sources and fields it was created with.
 * They are read back from what the server says is (or would be) approved, and only then from
 * what this browser sent or from the example's public definition.
 */
async function recoverRunDetails(run: RunResponse, compilation: CompilationResponse | null): Promise<RecoveredDetails> {
  let request: RunCreateRequest | null = null;
  let preview: ApprovalPreviewResponse | null = null;
  let stateCode: string | null = null;

  if (run.approved_hash) {
    try {
      const approval = await flipcheckApi.getApproval(run.id);
      if (approval && approval.approval_hash === run.approved_hash) {
        request = requestFromApprovalTarget(approval.target, run);
        preview = approval;
        const approvedState = approval.target.context_defaults?.state_code;
        stateCode = typeof approvedState === "string" && approvedState ? approvedState : null;
      }
    } catch {
      // Fall through to older-server / local fallbacks.
    }
  }

  if (!preview && run.status === "COMPLETE") {
    try {
      const bundle = await flipcheckApi.exportBundle(run.id);
      request = requestFromApprovalTarget(bundle.target, run);
      if (run.approved_hash && bundle.approval_hash === run.approved_hash) {
        preview = { approval_hash: bundle.approval_hash, target: bundle.target };
        const approvedState = bundle.target.context_defaults?.state_code;
        stateCode = typeof approvedState === "string" && approvedState ? approvedState : null;
      }
    } catch {
      // Fall through to the other sources.
    }
  } else if (!preview && compilation && compilation.checker_valid && compilation.rule !== null) {
    try {
      // Never send "US" as an evaluation state_code. For an unapproved federal rule, probe with
      // a supported state only to recover the request metadata, and leave stateCode empty so the
      // reviewer must explicitly choose their own evaluation state before preview/approval.
      const isFederal = run.jurisdiction.toUpperCase() === "US";
      const probeState = isFederal ? "CA" : run.jurisdiction;
      const candidate = await flipcheckApi.previewApproval(run.id, {
        compilation_id: compilation.id,
        context_defaults: { state_code: probeState },
      });
      request = requestFromApprovalTarget(candidate.target, run);
      if (isFederal && !run.approved_hash) {
        stateCode = "";
      } else if (run.approved_hash && candidate.approval_hash === run.approved_hash) {
        preview = candidate;
        stateCode = probeState;
      }
    } catch {
      // Fall through to the other sources.
    }
  }

  if (!request) {
    request = loadRunRequest(run.id);
  }
  if (!request && run.case_id) {
    try {
      const preset = (await flipcheckApi.listPresets()).find((p) => p.case_id === run.case_id);
      if (preset) {
        request = { ...preset.request, use_cached_preset: run.data_origin === "RECORDED_TRACE" };
      }
    } catch {
      // Leave the request unknown; the workspace says so.
    }
  }
  return { request, preview, stateCode };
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
  const [engineStarting, setEngineStarting] = useState(false);

  // Which check is open, and whether it is still being loaded back from the server
  const [restorePhase, setRestorePhase] = useState<RestorePhase>("checking");
  const [notice, setNotice] = useState<WorkspaceNotice | null>(null);

  // Active run state
  const [activeRequest, setActiveRequest] = useState<RunCreateRequest | null>(null);
  const [run, setRun] = useState<RunResponse | null>(null);
  const [compilation, setCompilation] = useState<CompilationResponse | null>(null);
  const [approvalPreview, setApprovalPreview] = useState<ApprovalPreviewResponse | null>(null);
  const [approvedStateCode, setApprovedStateCode] = useState<string | null>(null);
  const [screenStateCode, setScreenStateCode] = useState<string | null>(null);
  const [screenUnsavedEdits, setScreenUnsavedEdits] = useState<boolean>(false);
  /** The last revision this tab itself saved, so its text is not reported as unsaved. */
  const [savedCompilationId, setSavedCompilationId] = useState<string | null>(null);
  const [lastLockedHash, setLastLockedHash] = useState<string | null>(null);
  const [steps, setSteps] = useState<RunStepEvent[]>([]);
  const [job, setJob] = useState<EngineJobResponse | null>(null);
  const [findings, setFindings] = useState<FindingRow[]>([]);
  const [findingsStatus, setFindingsStatus] = useState<CoverageFetchStatus>("idle");
  const [findingsError, setFindingsError] = useState<string | null>(null);
  const [householdSummary, setHouseholdSummary] = useState<HouseholdSummaryResponse | null>(null);
  const [householdSummaryStatus, setHouseholdSummaryStatus] = useState<CoverageFetchStatus>("idle");
  const [householdSummaryError, setHouseholdSummaryError] = useState<string | null>(null);
  const [householdSummaryErrorReason, setHouseholdSummaryErrorReason] = useState<string | null>(null);
  const [presetExtras, setPresetExtras] = useState<PresetExtrasResponse | null>(null);
  const [extrasState, setExtrasState] = useState<"idle" | "loading" | "ready" | "unavailable">("idle");
  const [compilationOrigins, setCompilationOrigins] = useState<Record<string, SourceOrigin>>({});

  // SSE state
  const [sseState, setSseState] = useState<"idle" | "connecting" | "connected" | "reconnecting" | "closed">("idle");
  const [lastEventId, setLastEventId] = useState<number | null>(null);
  const [sseReconnectKey, setSseReconnectKey] = useState(0);
  /** Stays set for this run, so a reconnect cannot turn a stated result back into "checking". */
  const [olderUnconfirmed, setOlderUnconfirmed] = useState(false);
  const [runConflicts, setRunConflicts] = useState(0);

  // Action busy/error states
  const [setupBusy, setSetupBusy] = useState(false);
  const [liveDraftPending, setLiveDraftPending] = useState(false);
  const waitMessage = useRef<HTMLDivElement>(null);
  const checkHeading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (run?.id && checkHeading.current) {
      checkHeading.current.focus({ preventScroll: true });
      checkHeading.current.scrollIntoView?.({ block: "start" });
    }
  }, [run?.id]);
  useEffect(() => {
    if (liveDraftPending) waitMessage.current?.scrollIntoView?.({ block: "start" });
  }, [liveDraftPending]);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [cachedMissOffer, setCachedMissOffer] = useState<RunCreateRequest | null>(null);
  const [newSubmissionOffer, setNewSubmissionOffer] = useState<RunCreateRequest | null>(null);
  const [gateBusy, setGateBusy] = useState(false);
  const [gateError, setGateError] = useState<string | null>(null);
  const [execBusy, setExecBusy] = useState(false);
  const [execError, setExecError] = useState<string | null>(null);
  const startRunInFlightRef = useRef(false);
  const idempotencyTrackerRef = useRef<SubmissionIdempotencyTracker>(
    new SubmissionIdempotencyTracker({
      read: readPendingIdempotency,
      save: savePendingIdempotency,
      clear: clearPendingIdempotency,
    })
  );

  const runStatusRef = useRef<string | null>(null);
  runStatusRef.current = run?.status ?? null;
  const activeRunIdRef = useRef<string | null>(null);
  activeRunIdRef.current = run?.id ?? null;
  const runOrderRef = useRef(new RunSnapshotOrder());
  const latestRunRef = useRef<RunResponse | null>(null);
  const jobTicketRef = useRef(0);
  const activeRequestRef = useRef<RunCreateRequest | null>(null);
  activeRequestRef.current = activeRequest;
  const compilationRef = useRef<CompilationResponse | null>(null);
  compilationRef.current = compilation;
  const approvalPreviewRef = useRef<ApprovalPreviewResponse | null>(null);
  approvalPreviewRef.current = approvalPreview;
  const screenStateEditedRef = useRef(false);
  const screenUnsavedEditsRef = useRef(false);
  const lastSyncedServerApprovalHashRef = useRef<string | null>(null);
  const restoreSeqRef = useRef(0);
  const completionGenRef = useRef(0);
  const completionInFlightRef = useRef<{ runId: string; gen: number } | null>(null);
  const completionAttemptedRef = useRef<string | null>(null);
  const requestedOriginsRef = useRef<Set<string>>(new Set());
  const engineRetryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const engineRetryAttemptsRef = useRef(0);
  const engineNetworkRetryAttemptsRef = useRef(0);

  const recordCompilation = useCallback((comp: CompilationResponse) => {
    requestedOriginsRef.current.add(comp.id);
    setCompilationOrigins((prev) =>
      prev[comp.id] === comp.source_origin ? prev : { ...prev, [comp.id]: comp.source_origin }
    );
  }, []);

  const loadSourceOffer = useCallback(async () => {
    setSourceError(null);
    try {
      const data = await flipcheckApi.getSourceOffer();
      setSourceOffer(data);
    } catch (err) {
      setSourceError(formatError(err));
    }
  }, []);

  const loadPresets = useCallback(async () => {
    setPresetsLoading(true);
    setPresetsError(null);
    try {
      setPresets(await flipcheckApi.listPresets());
    } catch (err) {
      setPresetsError(formatError(err));
    } finally {
      setPresetsLoading(false);
    }
  }, []);

  /**
   * The engine needs about half a minute after a server start. While it answers 503 the
   * list is asked for again automatically, after the wait the server asks for.
   */
  const loadEngineVars = useCallback(async () => {
    if (engineRetryTimerRef.current) {
      clearTimeout(engineRetryTimerRef.current);
      engineRetryTimerRef.current = null;
    }
    setEngineVarsLoading(true);
    setEngineVarsError(null);
    try {
      const data = await flipcheckApi.getEngineVariables();
      engineRetryAttemptsRef.current = 0;
      engineNetworkRetryAttemptsRef.current = 0;
      setEngineVars(data);
      setEngineStarting(false);
      setEngineVarsLoading(false);
    } catch (err) {
      const stillStarting = err instanceof ApiClientError && err.status === 503;
      if (stillStarting && engineRetryAttemptsRef.current < ENGINE_RETRY_MAX_ATTEMPTS) {
        engineRetryAttemptsRef.current += 1;
        const waitSeconds = Math.min(
          ENGINE_RETRY_MAX_SECONDS,
          Math.max(1, err.retryAfterSeconds ?? ENGINE_RETRY_DEFAULT_SECONDS)
        );
        setEngineStarting(true);
        engineRetryTimerRef.current = setTimeout(() => {
          engineRetryTimerRef.current = null;
          void loadEngineVars();
        }, waitSeconds * 1000);
        return;
      }
      if (
        isTransientNetworkError(err) &&
        engineNetworkRetryAttemptsRef.current < ENGINE_NETWORK_RETRY_MAX_ATTEMPTS
      ) {
        engineNetworkRetryAttemptsRef.current += 1;
        const waitSeconds = Math.min(
          ENGINE_RETRY_MAX_SECONDS,
          2 ** (engineNetworkRetryAttemptsRef.current - 1)
        );
        setEngineStarting(true);
        engineRetryTimerRef.current = setTimeout(() => {
          engineRetryTimerRef.current = null;
          void loadEngineVars();
        }, waitSeconds * 1000);
        return;
      }
      setEngineStarting(false);
      setEngineVarsError(formatError(err));
      setEngineVarsLoading(false);
    }
  }, []);

  const retryBootstrap = useCallback(() => {
    engineRetryAttemptsRef.current = 0;
    engineNetworkRetryAttemptsRef.current = 0;
    void loadPresets();
    void loadEngineVars();
  }, [loadPresets, loadEngineVars]);

  useEffect(() => {
    void loadSourceOffer();
    void loadPresets();
    void loadEngineVars();
    return () => {
      if (engineRetryTimerRef.current) {
        clearTimeout(engineRetryTimerRef.current);
        engineRetryTimerRef.current = null;
      }
    };
  }, [loadSourceOffer, loadPresets, loadEngineVars]);

  const handleScreenUnsavedEditsChange = useCallback((dirty: boolean) => {
    screenUnsavedEditsRef.current = dirty;
    setScreenUnsavedEdits(dirty);
  }, []);

  const handleScreenStateCodeChange = useCallback((nextState: string) => {
    screenStateEditedRef.current = true;
    setScreenStateCode(nextState);
  }, []);

  /** Shows a run snapshot unless a newer one is already on screen. */
  const applyRun = useCallback((next: RunResponse, ticket: number): boolean => {
    const shown = latestRunRef.current;
    if (
      shown &&
      runOrderRef.current.overlaps(ticket) &&
      (shown.active_compilation_id !== next.active_compilation_id ||
        shown.approved_hash !== next.approved_hash ||
        shown.status !== next.status)
    ) {
      setRunConflicts((count) => count + 1);
    }
    if (!runOrderRef.current.accept(next, ticket)) return false;
    latestRunRef.current = next;
    setRun(next);
    return true;
  }, []);

  /** Reads the run and its job together. Job progress is optional and never holds back the run. */
  const refreshRunAndJob = useCallback(
    async (runId: string): Promise<RunResponse | null> => {
      const seq = restoreSeqRef.current;
      const isStale = () => restoreSeqRef.current !== seq || activeRunIdRef.current !== runId;
      const ticket = runOrderRef.current.begin();
      const jobRead = flipcheckApi.getJob(runId).catch(() => null);
      const latestRun = await flipcheckApi.getRun(runId);
      if (isStale() || !applyRun(latestRun, ticket)) return null;
      void jobRead.then((latestJob) => {
        if (!latestJob || isStale() || ticket < jobTicketRef.current) return;
        jobTicketRef.current = ticket;
        setJob(latestJob);
      });
      return latestRun;
    },
    [applyRun]
  );

  const resetCompletionState = useCallback(() => {
    completionGenRef.current += 1;
    completionInFlightRef.current = null;
    completionAttemptedRef.current = null;
    setFindings([]);
    setFindingsStatus("idle");
    setFindingsError(null);
    setHouseholdSummary(null);
    setHouseholdSummaryStatus("idle");
    setHouseholdSummaryError(null);
    setHouseholdSummaryErrorReason(null);
  }, []);

  const loadCompletionEvidence = useCallback(
    async (runId: string, options: { force?: boolean; seq?: number } = {}) => {
      const seq = options.seq ?? restoreSeqRef.current;
      if (!options.force && completionInFlightRef.current?.runId === runId) return;
      if (!options.force && completionAttemptedRef.current === runId) return;

      const gen = ++completionGenRef.current;
      completionInFlightRef.current = { runId, gen };
      completionAttemptedRef.current = runId;
      const isStale = () =>
        restoreSeqRef.current !== seq ||
        activeRunIdRef.current !== runId ||
        completionGenRef.current !== gen;

      setFindingsStatus("loading");
      setFindingsError(null);
      setHouseholdSummaryStatus("loading");
      setHouseholdSummaryError(null);
      setHouseholdSummaryErrorReason(null);

      const [findingsResult, summaryResult] = await Promise.allSettled([
        flipcheckApi.getFindings(runId),
        flipcheckApi.getHouseholdSummary(runId),
      ]);

      if (isStale()) return;
      completionInFlightRef.current = null;

      if (findingsResult.status === "fulfilled") {
        setFindings(findingsResult.value);
        setFindingsStatus("ready");
      } else {
        setFindings([]);
        setFindingsStatus("error");
        setFindingsError(formatError(findingsResult.reason));
      }

      if (summaryResult.status === "fulfilled") {
        const summary = summaryResult.value;
        if (summary.run_id !== runId) {
          setHouseholdSummary(null);
          setHouseholdSummaryStatus("error");
          setHouseholdSummaryError("The server returned a household summary for a different run.");
          setHouseholdSummaryErrorReason(null);
        } else {
          setHouseholdSummary(summary);
          setHouseholdSummaryStatus("ready");
          setHouseholdSummaryError(null);
          setHouseholdSummaryErrorReason(null);
        }
      } else {
        const err = summaryResult.reason;
        const reason =
          err instanceof ApiClientError && typeof err.details?.reason === "string"
            ? err.details.reason
            : null;
        setHouseholdSummary(null);
        setHouseholdSummaryStatus("error");
        setHouseholdSummaryError(formatError(err));
        setHouseholdSummaryErrorReason(reason);
      }
    },
    []
  );

  const clearRunState = useCallback(() => {
    setActiveRequest(null);
    setRun(null);
    runOrderRef.current.reset();
    latestRunRef.current = null;
    setRunConflicts(0);
    setOlderUnconfirmed(false);
    activeRunIdRef.current = null;
    runStatusRef.current = null;
    setCompilation(null);
    setApprovalPreview(null);
    setApprovedStateCode(null);
    setScreenStateCode(null);
    setScreenUnsavedEdits(false);
    screenStateEditedRef.current = false;
    screenUnsavedEditsRef.current = false;
    lastSyncedServerApprovalHashRef.current = null;
    setLastLockedHash(null);
    setSteps([]);
    setJob(null);
    resetCompletionState();
    setCompilationOrigins({});
    requestedOriginsRef.current = new Set();
    setSseState("idle");
    setLastEventId(null);
    setSetupError(null);
    setCachedMissOffer(null);
    setNewSubmissionOffer(null);
    setGateError(null);
    setExecError(null);
  }, [resetCompletionState]);

  /** Loads a whole check back from the API: status, rule draft, approval, progress and results. */
  const restoreRun = useCallback(
    async (runId: string, source: "url" | "remembered") => {
      const seq = ++restoreSeqRef.current;
      setRestorePhase("restoring");
      setNotice(null);
      try {
        const latestRun = await flipcheckApi.getRun(runId);
        const comp = latestRun.active_compilation_id
          ? await flipcheckApi.getCompilation(runId, latestRun.active_compilation_id)
          : null;
        const latestJob = JOB_RUN_STATUSES.has(latestRun.status)
          ? await flipcheckApi.getJob(runId).catch(() => null)
          : null;
        const details = await recoverRunDetails(latestRun, comp);
        if (seq !== restoreSeqRef.current) return;

        clearRunState();
        if (comp) recordCompilation(comp);
        setActiveRequest(details.request);
        setCompilation(comp);
        setApprovalPreview(details.preview);
        setApprovedStateCode(details.stateCode);
        setScreenStateCode(
          details.stateCode !== null
            ? details.stateCode
            : latestRun.jurisdiction.toUpperCase() === "US"
              ? ""
              : latestRun.jurisdiction
        );
        setScreenUnsavedEdits(false);
        screenStateEditedRef.current = false;
        screenUnsavedEditsRef.current = false;
        lastSyncedServerApprovalHashRef.current = details.preview?.approval_hash ?? null;
        setJob(latestJob);
        activeRunIdRef.current = runId;
        runStatusRef.current = latestRun.status;
        applyRun(latestRun, runOrderRef.current.begin());
        writeRunParam(runId);
        rememberLastRunId(runId);
        if (latestRun.status === "COMPLETE") {
          void loadCompletionEvidence(runId, { force: true, seq });
        }
      } catch (err) {
        if (seq !== restoreSeqRef.current) return;
        const missing = err instanceof ApiClientError && (err.status === 404 || err.status === 422);
        if (missing) {
          writeRunParam(null);
          if (readLastRunId() === runId) rememberLastRunId(null);
          setNotice(
            source === "url"
              ? {
                  title: "That check could not be found",
                  detail:
                    "The server has no check with the ID in this link. It may have been removed, or the link may be incomplete. You can start a new check below.",
                }
              : {
                  title: "Your last check is no longer on the server",
                  detail: "It may have been removed since your last visit, so the start page is shown instead.",
                }
          );
        } else {
          setNotice({
            title: "Your check could not be loaded",
            detail: `${formatError(err)} The check is still saved on the server; nothing was lost.`,
            retryRunId: runId,
          });
        }
      } finally {
        if (seq === restoreSeqRef.current) setRestorePhase("ready");
      }
    },
    [applyRun, clearRunState, loadCompletionEvidence, recordCompilation]
  );

  // On load: open the check named in the address bar, or else the last one this browser had open.
  useEffect(() => {
    const param = readRunParam();
    if (param) {
      if (!isRunId(param)) {
        writeRunParam(null);
        setNotice({
          title: "This link does not point to a check",
          detail:
            "The check ID in the address is not valid, so there is nothing to load. You can start a new check below.",
        });
        setRestorePhase("ready");
        return;
      }
      void restoreRun(param, "url");
      return;
    }
    const remembered = readLastRunId();
    if (remembered) {
      void restoreRun(remembered, "remembered");
      return;
    }
    setRestorePhase("ready");
  }, [restoreRun]);

  const syncRunAndArtifacts = useCallback(
    async (runId: string) => {
      const seq = restoreSeqRef.current;
      const ticket = runOrderRef.current.begin();
      const latestRun = await flipcheckApi.getRun(runId);
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== runId || !applyRun(latestRun, ticket)) return;
      // The reads below belong to this snapshot, so they are dropped once a newer one names another rule or approval.
      const isStale = () =>
        restoreSeqRef.current !== seq ||
        activeRunIdRef.current !== runId ||
        latestRunRef.current?.active_compilation_id !== latestRun.active_compilation_id ||
        latestRunRef.current?.approved_hash !== latestRun.approved_hash;

      let comp: CompilationResponse | null = null;
      let compilationChanged = false;
      let skipApprovalSync = false;
      if (latestRun.active_compilation_id) {
        if (
          screenUnsavedEditsRef.current &&
          compilationRef.current &&
          latestRun.active_compilation_id !== compilationRef.current.id
        ) {
          // Do not discard unsaved edits or show another tab's approved fingerprint beside them.
          skipApprovalSync = true;
          lastSyncedServerApprovalHashRef.current = null;
          setApprovalPreview(null);
          setApprovedStateCode(null);
        } else {
          comp = await flipcheckApi.getCompilation(runId, latestRun.active_compilation_id);
          if (isStale()) return;
          recordCompilation(comp);
          if (comp.id !== compilationRef.current?.id || comp.revision !== compilationRef.current?.revision) {
            compilationChanged = true;
            setCompilation(comp);
          }
        }
      }
      if (JOB_RUN_STATUSES.has(latestRun.status)) {
        try {
          const latestJob = await flipcheckApi.getJob(runId);
          if (isStale()) return;
          setJob(latestJob);
        } catch {
          // Job may not exist if run failed during drafting
        }
      }
      if (skipApprovalSync) {
        return;
      }
      if (!latestRun.approved_hash) {
        if (lastSyncedServerApprovalHashRef.current !== null || compilationChanged) {
          lastSyncedServerApprovalHashRef.current = null;
          setApprovalPreview(null);
          setApprovedStateCode(null);
        }
      } else if (lastSyncedServerApprovalHashRef.current !== latestRun.approved_hash) {
        // Clear any previous tab's fingerprint immediately so stale hashes are never shown.
        if (approvalPreviewRef.current && approvalPreviewRef.current.approval_hash !== latestRun.approved_hash) {
          setApprovalPreview(null);
        }
        setApprovedStateCode(null);
        const details = await recoverRunDetails(latestRun, comp ?? compilationRef.current);
        if (isStale()) return;
        if (details.request && !activeRequestRef.current) setActiveRequest(details.request);
        if (details.preview) {
          lastSyncedServerApprovalHashRef.current = details.preview.approval_hash;
          setApprovalPreview(details.preview);
          setApprovedStateCode(details.stateCode);
          if (!screenStateEditedRef.current && !screenUnsavedEditsRef.current) {
            setScreenStateCode(details.stateCode ?? latestRun.jurisdiction);
          }
        }
      } else if (!activeRequestRef.current && comp) {
        const details = await recoverRunDetails(latestRun, comp);
        if (isStale()) return;
        if (details.request && !activeRequestRef.current) setActiveRequest(details.request);
      }
    },
    [applyRun, recordCompilation]
  );

  // When overlapping reads disagreed, one of them may have been wrongly preferred. This read
  // starts after both, so it is always the newer one.
  useEffect(() => {
    const runId = activeRunIdRef.current;
    if (runConflicts === 0 || !runId) return;
    const timer = setTimeout(() => {
      if (activeRunIdRef.current !== runId) return;
      void syncRunAndArtifacts(runId).catch(() => {
        // The next event or poll tries again.
      });
    }, RUN_CONFLICT_SETTLE_MS);
    return () => clearTimeout(timer);
  }, [runConflicts, syncRunAndArtifacts]);

  // Whichever path saw the run finish, its results are loaded once. A layout effect starts
  // before the finished run is painted, so it is never shown without a loading state.
  useLayoutEffect(() => {
    if (run?.id && run.status === "COMPLETE") void loadCompletionEvidence(run.id);
  }, [run?.id, run?.status, loadCompletionEvidence]);

  // SSE subscription with Last-Event-ID reconnect
  useEffect(() => {
    if (!run?.id) return;
    const runId = run.id;
    let cancelled = false;

    const unsubscribe = subscribeRunEvents(
      runId,
      {
        onEvent: (ev) => {
          if (cancelled || activeRunIdRef.current !== runId) return;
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
            ev.step_type === "APPROVAL_GATE" ||
            ev.step_type === "ENGINE_CHUNK" ||
            ev.step_type === "COMPLETE" ||
            ev.step_type === "ERROR"
          ) {
            void syncRunAndArtifacts(runId).catch(() => {
              // The next event or poll tries again.
            });
          }
        },
        onStatusChange: (status, evId) => {
          if (cancelled || activeRunIdRef.current !== runId) return;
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
      cancelled = true;
      unsubscribe();
    };
    // Intentionally re-subscribe only when run.id or manual reconnect key changes
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run?.id, sseReconnectKey, syncRunAndArtifacts]);

  // Poll while the server is working by itself: drafting, or queued/running tests
  useEffect(() => {
    if (!run?.id) return;
    const drafting = run.status === "DRAFTING";
    if (!drafting && run.status !== "QUEUED_ENGINE" && run.status !== "RUNNING_ENGINE") return;
    const runId = run.id;
    const seq = restoreSeqRef.current;
    let cancelled = false;
    const isStale = () => cancelled || restoreSeqRef.current !== seq || activeRunIdRef.current !== runId;

    const timer = setInterval(
      () => {
        void (async () => {
          try {
            if (drafting) {
              const latestRun = await flipcheckApi.getRun(runId);
              if (isStale()) return;
              if (latestRun.status !== "DRAFTING") {
                await syncRunAndArtifacts(runId);
              }
              return;
            }
            await refreshRunAndJob(runId);
          } catch {
            // Ignore transient polling error; SSE/next tick retries
          }
        })();
      },
      drafting ? 2000 : 1200
    );

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [run?.id, run?.status, refreshRunAndJob, syncRunAndArtifacts]);

  // Who wrote the first draft: read the drafted revision itself, so the live feed never guesses.
  useEffect(() => {
    if (!run?.id) return;
    const runId = run.id;
    let cancelled = false;
    for (const step of steps) {
      if (step.step_type !== "DRAFT_LLM") continue;
      const compilationId = step.payload?.compilation_id;
      if (typeof compilationId !== "string" || requestedOriginsRef.current.has(compilationId)) continue;
      requestedOriginsRef.current.add(compilationId);
      flipcheckApi
        .getCompilation(runId, compilationId)
        .then((comp) => {
          if (!cancelled && activeRunIdRef.current === runId) recordCompilation(comp);
        })
        .catch(() => {
          // Wording stays neutral ("saved walkthrough data") when the origin cannot be read.
        });
    }
    return () => {
      cancelled = true;
    };
  }, [run?.id, steps, recordCompilation]);

  const runComplete = run?.status === "COMPLETE";
  useEffect(() => {
    if (!run?.id || !runComplete) return;
    const timer = setTimeout(() => setOlderUnconfirmed(true), EXECUTE_STEP_WAIT_MS);
    return () => clearTimeout(timer);
  }, [run?.id, runComplete]);

  // Extra facts about an example: its disclosure, whether older saved results exist, and any suggested correction
  const runCaseId = run?.case_id ?? null;
  useLayoutEffect(() => {
    setPresetExtras(null);
    if (!runCaseId) {
      setExtrasState("idle");
      return;
    }
    let cancelled = false;
    setExtrasState("loading");
    flipcheckApi
      .getPresetExtras(runCaseId)
      .then((extras) => {
        if (cancelled) return;
        setPresetExtras(extras);
        setExtrasState("ready");
      })
      .catch(() => {
        if (!cancelled) setExtrasState("unavailable");
      });
    return () => {
      cancelled = true;
    };
  }, [runCaseId]);

  async function handleStartRun(
    request: RunCreateRequest,
    mode: "tour" | "live",
    options: { forceNewKey?: boolean } = {}
  ) {
    if (startRunInFlightRef.current) return;
    startRunInFlightRef.current = true;
    setSetupBusy(true);
    setLiveDraftPending(mode === "live");
    setSetupError(null);
    setCachedMissOffer(null);
    setNewSubmissionOffer(null);
    setGateError(null);
    setExecError(null);

    try {
      const idempotencyKey = idempotencyTrackerRef.current.keyFor(request, {
        forceNew: options.forceNewKey,
      });
      const created = await flipcheckApi.createRun(request, idempotencyKey);
      const seq = ++restoreSeqRef.current;
      clearRunState();
      setNotice(null);
      const savedRequest = saveRunRequest(created.id, request);
      const savedInUrl = writeRunParam(created.id);
      const savedInStorage = rememberLastRunId(created.id);
      // Clear this body's pending entry only once the run ID is durably recoverable.
      if (savedInUrl || savedInStorage || savedRequest) {
        idempotencyTrackerRef.current.reset(request);
      }
      setActiveRequest(request);
      applyRun(created, runOrderRef.current.begin());

      if (created.active_compilation_id) {
        const comp = await flipcheckApi.getCompilation(created.id, created.active_compilation_id);
        if (restoreSeqRef.current !== seq) return;
        recordCompilation(comp);
        setCompilation(comp);
      }
    } catch (err) {
      // Drop the key only on known pre-admission rejections (400, 413, 422).
      // Keep it on 402, 408, 409, 429, 5xx, and transport failures.
      if (
        err instanceof ApiClientError &&
        (err.status === 400 || err.status === 413 || err.status === 422)
      ) {
        idempotencyTrackerRef.current.reset(request);
      }
      if (
        err instanceof ApiClientError &&
        err.status === 422 &&
        err.details?.reason === "CACHED_PRESET_MISS" &&
        request.use_cached_preset
      ) {
        setCachedMissOffer({ ...request, use_cached_preset: false });
      }
      if (
        err instanceof ApiClientError &&
        (err.status === 402 || (err.status === 409 && err.code === "IDEMPOTENCY_KEY_CONFLICT"))
      ) {
        setNewSubmissionOffer({ ...request });
      }
      setSetupError(formatError(err));
    } finally {
      startRunInFlightRef.current = false;
      setSetupBusy(false);
      setLiveDraftPending(false);
    }
  }

  async function handleStartLiveAfterMiss() {
    if (!cachedMissOffer) return;
    await handleStartRun(cachedMissOffer, "live");
  }

  async function handleStartNewPaidSubmission() {
    if (!newSubmissionOffer) return;
    await handleStartRun(newSubmissionOffer, "live", { forceNewKey: true });
  }

  async function handleConflictRecovery(targetRunId: string, seq: number, err: unknown, channel: "gate" | "exec") {
    lastSyncedServerApprovalHashRef.current = null;
    setApprovalPreview(null);
    setApprovedStateCode(null);
    try {
      const ticket = runOrderRef.current.begin();
      const latestRun = await flipcheckApi.getRun(targetRunId);
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      applyRun(latestRun, ticket);
    } catch {
      // Still report the conflict message below.
    }
    if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
      const message = `${formatError(err)} The approval preview and lock were cleared and the run status was refreshed from the server.`;
      if (channel === "gate") setGateError(message);
      else setExecError(message);
    }
  }

  async function handleLoadLatestRevision() {
    if (!run || !run.active_compilation_id) return;
    const targetRunId = run.id;
    const targetCompilationId = run.active_compilation_id;
    const seq = restoreSeqRef.current;
    setGateBusy(true);
    setGateError(null);
    try {
      const latestComp = await flipcheckApi.getCompilation(targetRunId, targetCompilationId);
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      if (latestRunRef.current?.active_compilation_id !== targetCompilationId) return;
      recordCompilation(latestComp);
      setApprovalPreview(null);
      setApprovedStateCode(null);
      lastSyncedServerApprovalHashRef.current = null;
      setCompilation(latestComp);
      if (run.status === "COMPLETE") {
        // The editor is replaced now, so the completed run's approval can be read back for it.
        screenUnsavedEditsRef.current = false;
        compilationRef.current = latestComp;
        await syncRunAndArtifacts(targetRunId);
      }
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        setGateError(formatError(err));
      }
    } finally {
      setGateBusy(false);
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
    const targetRunId = run.id;
    const seq = restoreSeqRef.current;
    setGateBusy(true);
    setGateError(null);
    try {
      const updatedComp = await flipcheckApi.createRevision(targetRunId, payload);
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      recordCompilation(updatedComp);
      if (latestRunRef.current) {
        // Saving clears the approval, so reads still under way for the previous revision are out of date.
        latestRunRef.current = {
          ...latestRunRef.current,
          active_compilation_id: updatedComp.id,
          approved_hash: null,
        };
      }
      setCompilation(updatedComp);
      setSavedCompilationId(updatedComp.id);
      setApprovalPreview(null);
      setApprovedStateCode(null);
      lastSyncedServerApprovalHashRef.current = null;
      screenUnsavedEditsRef.current = false;
      setScreenUnsavedEdits(false);
      const ticket = runOrderRef.current.begin();
      const updatedRun = await flipcheckApi.getRun(targetRunId);
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      applyRun(updatedRun, ticket);
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        if (err instanceof ApiClientError && err.status === 409) {
          await handleConflictRecovery(targetRunId, seq, err, "gate");
        } else {
          setGateError(formatError(err));
        }
      }
    } finally {
      setGateBusy(false);
    }
  }

  async function handlePreviewApproval(compilationId: string, stateCode: string) {
    if (!run) return;
    const targetRunId = run.id;
    const seq = restoreSeqRef.current;
    setGateBusy(true);
    setGateError(null);
    try {
      const prev = await flipcheckApi.previewApproval(targetRunId, {
        compilation_id: compilationId,
        context_defaults: { state_code: stateCode },
      });
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      setApprovalPreview(prev);
      setScreenStateCode(stateCode);
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        if (err instanceof ApiClientError && err.status === 409) {
          await handleConflictRecovery(targetRunId, seq, err, "gate");
        } else {
          setGateError(formatError(err));
        }
      }
    } finally {
      setGateBusy(false);
    }
  }

  async function handleApprove(
    compilationId: string,
    approvalHash: string,
    stateCode: string,
    reviewerLabel: string
  ): Promise<boolean> {
    if (!run) return false;
    const targetRunId = run.id;
    const seq = restoreSeqRef.current;
    setGateBusy(true);
    setGateError(null);
    try {
      const ticket = runOrderRef.current.begin();
      const approvedRun = await flipcheckApi.approveRun(targetRunId, {
        compilation_id: compilationId,
        approval_hash: approvalHash,
        context_defaults: { state_code: stateCode },
        reviewer_label: reviewerLabel,
      });
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return false;
      // The event stream can report this same approval first; that still counts as approved.
      if (!applyRun(approvedRun, ticket) && latestRunRef.current?.approved_hash !== approvedRun.approved_hash) {
        return false;
      }
      setLastLockedHash(approvedRun.approved_hash);
      lastSyncedServerApprovalHashRef.current = approvedRun.approved_hash;
      screenStateEditedRef.current = false;
      setApprovedStateCode(stateCode);
      setScreenStateCode(stateCode);
      return true;
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        if (err instanceof ApiClientError && err.status === 409) {
          await handleConflictRecovery(targetRunId, seq, err, "gate");
        } else {
          setGateError(formatError(err));
        }
      }
      return false;
    } finally {
      setGateBusy(false);
    }
  }

  async function handleTestStaleExecute(staleHash: string) {
    if (!run) return;
    const targetRunId = run.id;
    const seq = restoreSeqRef.current;
    setGateBusy(true);
    setGateError(null);
    try {
      await flipcheckApi.executeRun(targetRunId, {
        approval_hash: staleHash,
        include_seeded_historical: false,
      });
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        if (err instanceof ApiClientError && err.status === 409) {
          await handleConflictRecovery(targetRunId, seq, err, "gate");
        } else {
          setGateError(formatError(err));
        }
      }
    } finally {
      setGateBusy(false);
    }
  }

  async function handleExecute(includeSeededHistorical: boolean) {
    if (!run || !run.approved_hash || !approvedMatchesScreen) return;
    const targetRunId = run.id;
    const seq = restoreSeqRef.current;
    setExecBusy(true);
    setExecError(null);
    try {
      const startedJob = await flipcheckApi.executeRun(targetRunId, {
        approval_hash: run.approved_hash,
        include_seeded_historical: includeSeededHistorical,
      });
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      setJob(startedJob);
      const ticket = runOrderRef.current.begin();
      const latestRun = await flipcheckApi.getRun(targetRunId);
      if (restoreSeqRef.current !== seq || activeRunIdRef.current !== targetRunId) return;
      applyRun(latestRun, ticket);
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        if (err instanceof ApiClientError && err.status === 409) {
          await handleConflictRecovery(targetRunId, seq, err, "exec");
        } else {
          setExecError(formatError(err));
        }
      }
    } finally {
      setExecBusy(false);
    }
  }

  async function handleRefreshJob() {
    if (!run) return;
    const targetRunId = run.id;
    const seq = restoreSeqRef.current;
    const evidenceFailed = findingsStatus === "error" || householdSummaryStatus === "error";
    try {
      const latestRun = await refreshRunAndJob(targetRunId);
      if (latestRun?.status === "COMPLETE" && evidenceFailed && !completionInFlightRef.current) {
        await loadCompletionEvidence(targetRunId, { force: true, seq });
      }
    } catch (err) {
      if (restoreSeqRef.current === seq && activeRunIdRef.current === targetRunId) {
        setExecError(formatError(err));
      }
    }
  }

  /** Only a click gets here: the summary shares a rate limit with the downloads, so it never repeats by itself. */
  function handleRetryEvidence() {
    if (!run || completionInFlightRef.current?.runId === run.id) return;
    void loadCompletionEvidence(run.id, { force: true });
  }

  async function handleDownloadBundle(): Promise<ExportBundle | null> {
    if (!run) return null;
    setExecBusy(true);
    setExecError(null);
    try {
      const bundle = await flipcheckApi.exportBundle(run.id);
      const jsonStr = JSON.stringify(bundle, null, 2);
      saveBlobAs(new Blob([jsonStr], { type: "application/json" }), `flipcheck-bundle-${run.id.slice(0, 8)}.json`);
      return bundle;
    } catch (err) {
      setExecError(formatError(err));
      return null;
    } finally {
      setExecBusy(false);
    }
  }

  async function handleDownloadZip(): Promise<ZipDownloadOutcome> {
    if (!run) return "failed";
    setExecBusy(true);
    setExecError(null);
    try {
      const blob = await flipcheckApi.exportZip(run.id);
      saveBlobAs(blob, `flipcheck-evidence-${run.id}.zip`);
      return "downloaded";
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 404) {
        return "unavailable";
      }
      setExecError(formatError(err));
      return "failed";
    } finally {
      setExecBusy(false);
    }
  }

  function handleResetWorkspace() {
    restoreSeqRef.current += 1;
    writeRunParam(null);
    rememberLastRunId(null);
    clearRunState();
    setNotice(null);
    setRestorePhase("ready");
  }

  const disclosure = run ? run.preset_disclosure ?? presetExtras?.disclosure ?? null : null;
  // Until an example's details are known, ask for the comparison anyway: the server only makes it
  // when saved older results exist.
  const olderComparison = !run?.case_id
    ? null
    : extrasState === "ready"
      ? presetExtras?.has_saved_older_results
        ? { version: presetExtras.older_engine_version }
        : null
      : { version: null, details: extrasState === "unavailable" ? ("unavailable" as const) : ("loading" as const) };
  // The server only compares with an older version when the example has saved older results.
  const olderComparisonPossible =
    Boolean(run?.case_id) && !(extrasState === "ready" && !presetExtras?.has_saved_older_results);
  const executeStepKnown = steps.some(
    (step) => step.step_type === "APPROVAL_GATE" && step.payload?.action === "execute_queued"
  );
  const executeStepMissing =
    olderUnconfirmed || sseState === "closed" || steps.some((step) => step.step_type === "COMPLETE");
  const olderComparisonCheck: OlderComparisonCheck =
    executeStepKnown || !olderComparisonPossible ? "settled" : executeStepMissing ? "unconfirmed" : "waiting";
  useEffect(() => {
    if (runComplete && olderComparisonCheck === "unconfirmed") setOlderUnconfirmed(true);
  }, [runComplete, olderComparisonCheck]);
  const runStopped = run ? run.status === "FAILED" || run.status === "HALTED_SPEND_CAP" : false;
  // A finished run shows the state it was tested with, even if this reviewer had typed another one.
  const testedState = runComplete && !screenUnsavedEdits ? approvedStateCode : null;
  const effectiveScreenState = (testedState || (screenStateCode ?? approvedStateCode ?? run?.jurisdiction ?? ""))
    .trim()
    .toUpperCase();
  const approvedMatchesScreen = Boolean(
    run?.approved_hash &&
      compilation &&
      run.active_compilation_id === compilation.id &&
      !screenUnsavedEdits &&
      approvalPreview &&
      approvalPreview.approval_hash === run.approved_hash &&
      approvalPreview.target.compilation_id === compilation.id &&
      String(approvalPreview.target.context_defaults.state_code ?? "") === effectiveScreenState
  );

  return (
    <div className="flex min-h-screen flex-col">
      <a className="skip-link" href="#workspace">Skip to workspace</a>
      <header className="site-header">
        <div className="page-width site-nav">
          <div className="wordmark">
            <svg width="34" height="34" viewBox="0 0 32 32" aria-hidden="true">
              <rect width="32" height="32" rx="8" fill="currentColor" />
              <path d="M7 11h17l-4-4M25 21H8l4 4" fill="none" stroke="white" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
            Flipcheck
          </div>
          <HonestyBanner />
          <div className="site-actions">
            {run ? (
              <button
                type="button"
                onClick={handleResetWorkspace}
                className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-800 hover:bg-slate-50"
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

      <main id="workspace" className="page-width flex-1 space-y-6 py-6" tabIndex={-1}>
        {notice ? (
          <div
            role="alert"
            className="flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 p-3.5 text-sm text-amber-950"
          >
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
            <div className="min-w-0">
              <p className="font-semibold">{notice.title}</p>
              <p className="mt-0.5 [overflow-wrap:anywhere]">{notice.detail}</p>
              <div className="mt-2 flex flex-wrap gap-2">
                {notice.retryRunId ? (
                  <button
                    type="button"
                    onClick={() => void restoreRun(notice.retryRunId!, "url")}
                    className="rounded border border-amber-400 bg-white px-2.5 py-1 font-medium text-amber-950 hover:bg-amber-100"
                  >
                    Try loading it again
                  </button>
                ) : null}
                <button
                  type="button"
                  onClick={notice.retryRunId ? handleResetWorkspace : () => setNotice(null)}
                  className="rounded border border-amber-300 bg-white px-2.5 py-1 font-medium text-amber-950 hover:bg-amber-100"
                >
                  {notice.retryRunId ? "Start a new check instead" : "Dismiss"}
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {restorePhase !== "ready" ? (
          <div
            role="status"
            className="flex items-center justify-center gap-2 rounded-lg border border-slate-200 bg-white p-8 text-sm text-slate-600"
          >
            <Loader2 className="h-4 w-4 animate-spin text-slate-600" aria-hidden="true" />
            {restorePhase === "restoring" ? "Loading your check from the server…" : "Loading…"}
          </div>
        ) : (
          <>
            {liveDraftPending && (
              <div ref={waitMessage} className="draft-wait" role="status" aria-live="polite">
                <Loader2 className="animate-spin shrink-0" size={24} aria-hidden="true" />
                <div>
                  <p className="text-lg font-semibold">Waiting for the paid model draft</p>
                  <p>The demo draft took about 30 seconds. This one may take longer.</p>
                  <p className="mt-1 text-sm">Keep this page open. No need to click again.</p>
                </div>
              </div>
            )}
            {!run ? (
              <>
                <RuleSetupPanel
                  presets={presets}
                  presetsLoading={presetsLoading}
                  presetsError={presetsError}
                  engineVars={engineVars}
                  engineVarsLoading={engineVarsLoading}
                  engineVarsError={engineVarsError}
                  engineStarting={engineStarting}
                  submitting={setupBusy}
                  submitError={setupError}
                  cachedMissOffer={cachedMissOffer}
                  onStartLiveAfterMiss={handleStartLiveAfterMiss}
                  newSubmissionOffer={newSubmissionOffer}
                  onStartNewPaidSubmission={handleStartNewPaidSubmission}
                  onRetryBootstrap={retryBootstrap}
                  onStartRun={handleStartRun}
                />
                <TransparencyBar run={null} steps={[]} pending={liveDraftPending} />
              </>
            ) : (
              <div className="space-y-5">
                <div className="check-title">
                  <h1 ref={checkHeading} tabIndex={-1}>{exampleName(run.case_id) ?? "Rule check"}</h1>
                  <nav aria-label="Check sections">
                    <a href="#activity">Activity</a>
                    {compilation && activeRequest && <a href="#review">Review rule</a>}
                    {compilation && activeRequest && <a href="#approval">Approval</a>}
                    {activeRequest && <a href="#testing">Tests</a>}
                    {activeRequest && <a href="#findings">Findings &amp; evidence</a>}
                  </nav>
                </div>
                <TransparencyBar
                  run={run}
                  steps={steps}
                  onRerunLive={() => void handleRerunLive()}
                  rerunDisabled={setupBusy || !activeRequest}
                  compilationOrigins={compilationOrigins}
                  approvalVerified={approvedMatchesScreen}
                />
                {setupError ? (
                  <div role="alert" className="space-y-2 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950">
                    <p>{setupError}</p>
                    {newSubmissionOffer ? (
                      <button
                        type="button"
                        disabled={setupBusy}
                        onClick={() => void handleStartNewPaidSubmission()}
                        className="rounded-md bg-teal-700 px-3 py-1.5 text-sm font-semibold text-white hover:bg-teal-800 disabled:opacity-50"
                      >
                        Start new submission (new paid model call)
                      </button>
                    ) : null}
                  </div>
                ) : null}

                {disclosure ? (
                  <section
                    role="note"
                    aria-label="About this example"
                    className="context-note"
                  >
                    <Info size={18} aria-hidden="true" />
                    <div>
                      <h2 className="font-semibold">About this example — read before you approve or test</h2>
                      <ExampleDisclosure caseId={run.case_id} text={disclosure} />
                    </div>
                  </section>
                ) : null}

                <TracePanel
                  steps={steps}
                  sseState={sseState}
                  lastEventId={lastEventId}
                  onReconnect={() => setSseReconnectKey((k) => k + 1)}
                  compilationOrigins={compilationOrigins}
                />

                {!compilation ? (
                  <section
                    aria-label="Rule draft status" role="status"
                    className="work-panel text-sm text-slate-700"
                  >
                    {runStopped ? (
                      <>
                        <h2 className="section-title">This check stopped before a rule was drafted</h2>
                        <p className="mt-1">
                          The step that failed is listed above with its reason. Nothing was approved or tested. Use
                          “Start over with a new rule” at the top to try again.
                        </p>
                      </>
                    ) : (
                      <>
                        <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900">
                          <Loader2 className="h-4 w-4 animate-spin text-slate-600" aria-hidden="true" />
                          The rule is still being drafted
                        </h2>
                        <p className="mt-1">
                          This page updates by itself when the draft is ready for your review. You can also close it
                          and come back later using this page&rsquo;s address.
                        </p>
                      </>
                    )}
                  </section>
                ) : null}

                {compilation && !activeRequest ? (
                  <section
                    aria-label="Check details unavailable"
                    className="rounded-lg border border-amber-300 bg-amber-50 p-5 text-sm text-amber-950"
                  >
                    <h2 className="text-base font-semibold">The rule text for this check cannot be shown here</h2>
                    <p className="mt-1">
                      This check was started in another browser and its rule draft has not passed the automatic checks,
                      so the server cannot yet echo back the official text and sources. Open it in the browser where
                      it was started, or start over with a new rule.
                    </p>
                  </section>
                ) : null}

                {compilation && activeRequest ? (
                  <ApprovalGatePanel
                    key={`approval-${run.id}`}
                    run={run}
                    sources={activeRequest.sources}
                    inputFields={activeRequest.input_fields}
                    compilation={compilation}
                    approvalPreview={approvalPreview}
                    lastLockedHash={lastLockedHash}
                    busy={gateBusy}
                    errorMsg={gateError}
                    savedCompilationId={savedCompilationId}
                    onSaveRevision={handleSaveRevision}
                    onPreviewApproval={handlePreviewApproval}
                    onApprove={handleApprove}
                    onTestStaleExecute={handleTestStaleExecute}
                    suggestedRevision={presetExtras?.suggested_revision ?? null}
                    initialStateCode={approvedStateCode}
                    onUnsavedEditsChange={handleScreenUnsavedEditsChange}
                    onStateCodeChange={handleScreenStateCodeChange}
                    onLoadLatestRevision={handleLoadLatestRevision}
                  />
                ) : null}

                {activeRequest ? (
                  <ExecutionFindingsPanel
                    key={`testing-${run.id}`}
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
                    onDownloadZip={handleDownloadZip}
                    householdSummary={householdSummary}
                    findingsStatus={findingsStatus}
                    findingsError={findingsError}
                    householdSummaryStatus={householdSummaryStatus}
                    householdSummaryError={householdSummaryError}
                    householdSummaryErrorReason={householdSummaryErrorReason}
                    olderComparison={olderComparison}
                    olderComparisonCheck={olderComparisonCheck}
                    onRetryEvidence={handleRetryEvidence}
                    approvalMatchesScreen={approvedMatchesScreen}
                    clauses={approvalPreview?.target.clauses ?? compilation?.clauses}
                  />
                ) : null}
              </div>
            )}
          </>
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
