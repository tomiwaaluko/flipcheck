"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Edit3,
  ExternalLink,
  HelpCircle,
  Lock,
  ShieldAlert,
  Unlock,
} from "lucide-react";
import { isSupportedStateCode } from "@/lib/api";
import {
  diffLines,
  findNullBranches,
  formatAstInline,
  summarizeClauseCompilation,
} from "@/lib/ast";
import { LinkifiedText } from "@/components/LinkifiedText";
import { describeRevisionOrigin, friendlyClauseType, friendlyFieldLabel, humanizeIdentifier } from "@/lib/copy";
import { segmentHighlightedText } from "@/lib/highlight";
import { formatScalar, safeHttpsHref } from "@/lib/safety";
import type {
  ApprovalPreviewResponse,
  ClauseSpec,
  ClauseType,
  CompilationResponse,
  InputFieldSpec,
  OpenQuestion,
  RunResponse,
  Scalar,
  SourceExcerpt,
  SuggestedPresetRevision,
} from "@/lib/types";

/** Longest text the API accepts as the answer to an open question. */
const MAX_ANSWER_CHARS = 500;

/**
 * Checker notes that this panel already states in its own words (counts of
 * undecided branches, unanswered questions and unmatched sentences).
 */
function isRestatedCheckerWarning(warning: string): boolean {
  return (
    /^\d+ undecided null branch/i.test(warning) ||
    /^\d+ open question\(s\) await/i.test(warning) ||
    /^\d+ unmapped sentence/i.test(warning) ||
    /^unmapped operative sentence/i.test(warning)
  );
}

/** Content of a draft, so a preserved copy can be recognised once the same content is saved. */
function draftKey(clauses: ClauseSpec[], questions: OpenQuestion[], ruleJsonText: string): string {
  let rule: unknown = ruleJsonText;
  try {
    rule = JSON.parse(ruleJsonText);
  } catch {
    // Text that is not valid JSON is compared as typed.
  }
  return JSON.stringify([clauses, questions, rule]);
}

interface ApprovalGatePanelProps {
  run: RunResponse;
  sources: SourceExcerpt[];
  inputFields: InputFieldSpec[];
  compilation: CompilationResponse;
  approvalPreview: ApprovalPreviewResponse | null;
  lastLockedHash: string | null;
  busy: boolean;
  errorMsg: string | null;
  /** Revision most recently saved from this tab. */
  savedCompilationId?: string | null;
  onSaveRevision: (payload: {
    base_compilation_id: string;
    clauses: ClauseSpec[];
    rule: unknown;
    open_questions: OpenQuestion[];
  }) => Promise<void>;
  onPreviewApproval: (compilationId: string, stateCode: string) => Promise<void>;
  onApprove: (
    compilationId: string,
    approvalHash: string,
    stateCode: string,
    reviewerLabel: string
  ) => Promise<boolean | void>;
  onTestStaleExecute?: (staleHash: string) => Promise<void>;
  /**
   * A correction for this example that an AI coding agent wrote during development, after
   * testing the calculator (not output from the app's drafting model). Offered as a button that only fills the editor.
   */
  suggestedRevision?: SuggestedPresetRevision | null;
  /** State that was confirmed when this run was approved, when the page was reloaded afterwards. */
  initialStateCode?: string | null;
  onUnsavedEditsChange?: (dirty: boolean) => void;
  onStateCodeChange?: (stateCode: string) => void;
  onLoadLatestRevision?: () => Promise<void>;
}

const CLAUSE_TYPES: ClauseType[] = [
  "condition",
  "exception",
  "threshold",
  "calculation",
  "definition",
  "exclusion",
  "cross_reference",
  "effective_date",
  "output",
];

function parseScalarInput(raw: string): Scalar {
  const trimmed = raw.trim();
  if (trimmed === "" || trimmed.toLowerCase() === "null") return null;
  if (trimmed.toLowerCase() === "true") return true;
  if (trimmed.toLowerCase() === "false") return false;
  const num = Number(trimmed);
  if (Number.isFinite(num) && /^-?\d+(\.\d+)?$/.test(trimmed)) return num;
  return trimmed;
}

export function ApprovalGatePanel({
  run,
  sources,
  inputFields,
  compilation,
  approvalPreview,
  lastLockedHash,
  busy,
  errorMsg,
  savedCompilationId = null,
  onSaveRevision,
  onPreviewApproval,
  onApprove,
  onTestStaleExecute,
  suggestedRevision = null,
  initialStateCode = null,
  onUnsavedEditsChange,
  onStateCodeChange,
  onLoadLatestRevision,
}: ApprovalGatePanelProps) {
  const [draftClauses, setDraftClauses] = useState<ClauseSpec[]>(compilation.clauses);
  const [draftQuestions, setDraftQuestions] = useState<OpenQuestion[]>(compilation.open_questions);
  const [ruleJsonText, setRuleJsonText] = useState<string>(
    JSON.stringify(compilation.rule, null, 2) ?? "null"
  );
  const [ruleParseError, setRuleParseError] = useState<string | null>(null);
  const [selectedClauseId, setSelectedClauseId] = useState<string | null>(null);
  const [editingClauseIdx, setEditingClauseIdx] = useState<number | null>(null);
  const [showAstEditor, setShowAstEditor] = useState<boolean>(false);
  const [showAblation, setShowAblation] = useState<boolean>(false);

  const [draftStateCode, setDraftStateCode] = useState<string>(
    initialStateCode !== null
      ? initialStateCode
      : run.jurisdiction.toUpperCase() === "US"
        ? ""
        : run.jurisdiction
  );
  const [reviewerLabel, setReviewerLabel] = useState<string>("human_reviewer");
  const [hasUnsavedEdits, setHasUnsavedEdits] = useState<boolean>(false);
  const [acceptOpenItems, setAcceptOpenItems] = useState<boolean>(false);
  const [suggestionLoaded, setSuggestionLoaded] = useState<boolean>(false);
  const [preservedUnsaved, setPreservedUnsaved] = useState<{
    previousRevision: number;
    previousCompilationId: string;
    ruleJsonText: string;
    key: string;
  } | null>(null);
  const draftKeyRef = useRef<() => string>(() => "");
  draftKeyRef.current = () => draftKey(draftClauses, draftQuestions, ruleJsonText);
  const submittedDraftKeyRef = useRef<string | null>(null);
  const syncedCompilationIdRef = useRef<string>(compilation.id);
  const syncedRevisionRef = useRef<number>(compilation.revision);
  const ruleJsonTextRef = useRef<string>(ruleJsonText);
  ruleJsonTextRef.current = ruleJsonText;
  const syncedInitialStateRef = useRef<string | null>(initialStateCode);
  const userEditedStateRef = useRef<boolean>(false);
  const hasUnsavedEditsRef = useRef<boolean>(false);

  // Only reset draft editor state when the server switches to a different compilation id.
  // Never wipe unsaved edits on initial mount or when a re-fetch returns a copy of the same id.
  // If switching compilation IDs while edits are unsaved, preserve and show the unsaved text.
  useEffect(() => {
    if (syncedCompilationIdRef.current === compilation.id) return;
    const savedHere =
      compilation.id === savedCompilationId && draftKeyRef.current() === submittedDraftKeyRef.current;
    if (hasUnsavedEditsRef.current && !savedHere) {
      setPreservedUnsaved({
        previousRevision: syncedRevisionRef.current,
        previousCompilationId: syncedCompilationIdRef.current,
        ruleJsonText: ruleJsonTextRef.current,
        key: draftKeyRef.current(),
      });
    }
    syncedCompilationIdRef.current = compilation.id;
    syncedRevisionRef.current = compilation.revision;
    setDraftClauses(compilation.clauses);
    setDraftQuestions(compilation.open_questions);
    setRuleJsonText(JSON.stringify(compilation.rule, null, 2) ?? "null");
    setRuleParseError(null);
    setEditingClauseIdx(null);
    setHasUnsavedEdits(false);
    hasUnsavedEditsRef.current = false;
    setAcceptOpenItems(false);
    setSuggestionLoaded(false);
    onUnsavedEditsChange?.(false);
  }, [compilation, onUnsavedEditsChange, savedCompilationId]);

  // This tab's own save succeeded, so a copy of that same draft preserved earlier is not unsaved.
  useEffect(() => {
    if (savedCompilationId === null) return;
    const submitted = submittedDraftKeyRef.current;
    setPreservedUnsaved((prev) => (prev && prev.key === submitted ? null : prev));
  }, [savedCompilationId]);

  // Only sync a newly confirmed server state_code when the user has not edited the field
  // and there are no unsaved rule/clause edits (matching FlipcheckWorkspace's guard).
  // Never call onStateCodeChange from an effect, so a delayed effect cannot overwrite a user edit.
  useEffect(() => {
    if (initialStateCode === syncedInitialStateRef.current) return;
    syncedInitialStateRef.current = initialStateCode;
    if (initialStateCode !== null && !userEditedStateRef.current && !hasUnsavedEditsRef.current) {
      setDraftStateCode(initialStateCode);
    }
  }, [initialStateCode]);

  const parsedDraftRule = useMemo(() => {
    try {
      const parsed = JSON.parse(ruleJsonText);
      return { ok: true as const, value: parsed };
    } catch (err) {
      return { ok: false as const, error: err instanceof Error ? err.message : "Invalid JSON" };
    }
  }, [ruleJsonText]);

  const nullBranches = useMemo(() => {
    if (!parsedDraftRule.ok) return [];
    return findNullBranches(parsedDraftRule.value);
  }, [parsedDraftRule]);

  const inputLabelByName = useMemo(
    () => new Map(inputFields.map((field) => [field.name, friendlyFieldLabel(field.name, field.definition)])),
    [inputFields]
  );

  const isStaleCompilation = Boolean(run.active_compilation_id && run.active_compilation_id !== compilation.id);
  // A finished run shows the state it was tested with, not a choice this reviewer never approved.
  const testedState =
    run.status === "COMPLETE" && !isStaleCompilation && !hasUnsavedEdits ? initialStateCode : null;
  const stateCode = testedState || draftStateCode;
  const untestedState =
    testedState && userEditedStateRef.current && draftStateCode.trim().toUpperCase() !== testedState.toUpperCase()
      ? draftStateCode.trim()
      : null;
  const previewMatchesCompilation =
    Boolean(approvalPreview) &&
    !isStaleCompilation &&
    approvalPreview?.target.compilation_id === compilation.id;
  const previewMatchesState =
    previewMatchesCompilation &&
    String(approvalPreview?.target.context_defaults.state_code ?? "") === stateCode.trim().toUpperCase();
  const showPreviewFingerprint =
    Boolean(approvalPreview) &&
    !isStaleCompilation &&
    !hasUnsavedEdits &&
    previewMatchesState;
  const previewIsPending =
    showPreviewFingerprint && Boolean(run.approved_hash) && approvalPreview?.approval_hash !== run.approved_hash;

  // Never claim the rule is locked unless we have the server's verified approval target
  // matching the exact active revision and state currently displayed on screen.
  const isLocked =
    !isStaleCompilation &&
    Boolean(run.approved_hash) &&
    !hasUnsavedEdits &&
    Boolean(approvalPreview) &&
    previewMatchesState &&
    approvalPreview?.approval_hash === run.approved_hash;

  const isRunImmutable =
    run.status === "QUEUED_ENGINE" || run.status === "RUNNING_ENGINE" || run.status === "COMPLETE";

  const editsWereNotTested = hasUnsavedEdits && isRunImmutable;
  const isCompletedElsewhere = isStaleCompilation && run.status === "COMPLETE";

  function markUnsavedEdits(dirty: boolean) {
    hasUnsavedEditsRef.current = dirty;
    setHasUnsavedEdits(dirty);
    onUnsavedEditsChange?.(dirty);
  }

  function handleAnswerQuestion(qIdx: number, val: Scalar) {
    setDraftQuestions((prev) => prev.map((q, idx) => (idx === qIdx ? { ...q, resolved_value: val } : q)));
    markUnsavedEdits(true);
  }

  function handleClauseChange(idx: number, patch: Partial<ClauseSpec>) {
    setDraftClauses((prev) => prev.map((c, i) => (i === idx ? { ...c, ...patch } : c)));
    markUnsavedEdits(true);
  }

  /**
   * Puts the suggested correction into the editor. It never saves or approves:
   * the person still has to press "Save my revision" and then approve.
   */
  function handleLoadSuggestedRevision() {
    if (!suggestedRevision) return;
    setRuleJsonText(JSON.stringify(suggestedRevision.rule, null, 2) ?? "null");
    setRuleParseError(null);
    setShowAstEditor(true);
    // When the correction leaves no branch undecided, it is the answer to the open questions.
    if (findNullBranches(suggestedRevision.rule).length === 0) {
      const answer = suggestedRevision.approval_text.trim().slice(0, MAX_ANSWER_CHARS);
      if (answer) {
        setDraftQuestions((prev) => prev.map((q) => (q.resolved_value === null ? { ...q, resolved_value: answer } : q)));
      }
    }
    setSuggestionLoaded(true);
    markUnsavedEdits(true);
  }

  async function handleSaveRevisionClick() {
    setRuleParseError(null);
    if (!parsedDraftRule.ok) {
      setRuleParseError(`The advanced rule logic is not valid JSON: ${parsedDraftRule.error}`);
      return;
    }
    submittedDraftKeyRef.current = draftKeyRef.current();
    await onSaveRevision({
      base_compilation_id: compilation.id,
      clauses: draftClauses,
      rule: parsedDraftRule.value,
      open_questions: draftQuestions,
    });
  }

  const normalizedState = stateCode.trim().toUpperCase();
  const stateValid = /^[A-Z]{2}$/.test(normalizedState) && isSupportedStateCode(normalizedState);
  const stateDiffersFromJurisdiction =
    stateValid && normalizedState !== run.jurisdiction.trim().toUpperCase();
  const unresolvedQuestions = draftQuestions.filter((q) => q.resolved_value === null);
  const savedRuleText = useMemo(() => JSON.stringify(compilation.rule, null, 2) ?? "null", [compilation.rule]);
  const draftRuleDiff = useMemo(() => {
    if (!hasUnsavedEdits || !parsedDraftRule.ok) return [];
    const nextText = JSON.stringify(parsedDraftRule.value, null, 2) ?? "null";
    if (nextText === savedRuleText) return [];
    return diffLines(savedRuleText, nextText);
  }, [hasUnsavedEdits, parsedDraftRule, savedRuleText]);
  const changedQuestions = useMemo(() => {
    if (!hasUnsavedEdits) return [];
    return draftQuestions
      .map((q, idx) => {
        const prev = compilation.open_questions[idx];
        if (!prev || prev.resolved_value === q.resolved_value) return null;
        return { id: q.id, before: prev.resolved_value, after: q.resolved_value };
      })
      .filter((item): item is { id: string; before: Scalar; after: Scalar } => item !== null);
  }, [hasUnsavedEdits, draftQuestions, compilation.open_questions]);
  const changedClauses = useMemo(() => {
    if (!hasUnsavedEdits) return [];
    return draftClauses
      .map((c, idx) => {
        const prev = compilation.clauses[idx];
        if (!prev || (prev.type === c.type && prev.quote === c.quote)) return null;
        return { id: c.id, typeChanged: prev.type !== c.type, quoteChanged: prev.quote !== c.quote };
      })
      .filter((item): item is { id: string; typeChanged: boolean; quoteChanged: boolean } => item !== null);
  }, [hasUnsavedEdits, draftClauses, compilation.clauses]);
  const otherCheckerWarnings = compilation.checker_warnings.filter((w) => !isRestatedCheckerWarning(w));
  const fromSavedWalkthrough = run.data_origin === "RECORDED_TRACE";
  const matchesSuggestedRule =
    suggestedRevision != null && JSON.stringify(compilation.rule) === JSON.stringify(suggestedRevision.rule);
  // Approval needs the automatic checks to pass (the server refuses otherwise). Unanswered
  // questions and undecided branches do not make approval impossible: the person can accept
  // them knowingly, so nobody is left stuck with a rule they cannot approve.
  const hasOpenItems = unresolvedQuestions.length > 0 || nullBranches.length > 0;
  const approvalInputsReady = compilation.checker_valid && (!hasOpenItems || acceptOpenItems);

  return (
    <section aria-label="Clause-by-clause human approval gate" className="space-y-4">
      {/* Header & Lock Banner */}
      <div className="rounded-lg border border-slate-200 bg-white p-4 shadow-sm">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-base font-semibold text-slate-900">
                3. Review the rule, then approve it
              </h2>
              <span className="rounded bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-700">
                Revision {compilation.revision} ·{" "}
                {describeRevisionOrigin(
                  compilation.source_origin,
                  compilation.revision,
                  fromSavedWalkthrough,
                  matchesSuggestedRule
                )}
              </span>
              {compilation.checker_valid ? (
                <span className="inline-flex items-center gap-1 rounded border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-900">
                  <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                  Quotes and logic passed automatic checks
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 rounded border border-amber-300 bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-950">
                  <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
                  Needs attention before approval
                </span>
              )}
            </div>
            <p className="mt-1 max-w-3xl text-xs leading-relaxed text-slate-600">
              Compare each quote with the numbers and branches Flipcheck compiled. Answer the open questions,
              then lock your approval. Any later edit breaks the lock and must be approved again before testing.
            </p>
            {compilation.notes.trim() ? (
              <p className="mt-1.5 max-w-3xl text-xs leading-relaxed text-slate-700 [overflow-wrap:anywhere]">
                <span className="font-semibold">
                  {compilation.source_origin === "HUMAN_REVISION"
                    ? "Note saved with this rule: "
                    : "Note written by the model with this draft: "}
                </span>
                <LinkifiedText text={compilation.notes.trim()} />
              </p>
            ) : null}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {isLocked ? (
              <span className="inline-flex items-center gap-1.5 rounded-md border border-emerald-300 bg-emerald-50 px-3 py-1.5 text-xs font-semibold text-emerald-950">
                <Lock className="h-3.5 w-3.5 text-emerald-700" aria-hidden="true" />
                Approved and locked
                <span className="font-mono text-[11px] text-emerald-800">fingerprint {run.approved_hash?.slice(0, 12)}…</span>
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 rounded-md border border-amber-300 bg-amber-50 px-3 py-1.5 text-xs font-semibold text-amber-950">
                <Unlock className="h-3.5 w-3.5 text-amber-700" aria-hidden="true" />
                {editsWereNotTested
                  ? "Unsaved edits kept, but not tested"
                  : hasUnsavedEdits
                    ? "Unsaved edits: save your revision, then approve again"
                    : isRunImmutable
                      ? "Could not confirm the approved state from the server"
                      : previewIsPending
                        ? "New fingerprint is pending approval"
                        : run.approved_hash
                          ? approvalPreview
                            ? "Approval no longer matches this rule: preview and approve again"
                            : "Could not confirm the approved state from the server: preview and approve again"
                          : lastLockedHash
                            ? "Approval cleared by an edit: approval required"
                            : "Not approved yet: preview and lock before testing"}
              </span>
            )}
          </div>
        </div>
      </div>

      {isStaleCompilation ? (
        <div role="alert" className="space-y-2 rounded-lg border-2 border-red-300 bg-red-50 p-3.5 text-xs text-red-950">
          <p className="font-semibold">
            This editor is showing Revision {compilation.revision} ({compilation.id.slice(0, 8)}), which is no longer
            the run's active compilation ({run.active_compilation_id?.slice(0, 8)}).
          </p>
          {isCompletedElsewhere ? (
            <p>
              The results below belong to the completed revision ({run.active_compilation_id?.slice(0, 8)}).
              {hasUnsavedEdits ? " Your unsaved edits were kept, but they were not tested." : ""}
            </p>
          ) : (
            <p>
              Approval and preview are cleared and blocked until you review the latest active revision. Any unsaved
              edits you typed remain preserved in the editor below.
            </p>
          )}
          {onLoadLatestRevision ? (
            <button
              type="button"
              disabled={busy}
              onClick={() => void onLoadLatestRevision()}
              className="rounded border border-red-400 bg-white px-3 py-1.5 font-semibold text-red-950 hover:bg-red-100 disabled:opacity-50"
            >
              {isCompletedElsewhere ? "Load the completed revision" : "Load latest active revision"}
            </button>
          ) : null}
        </div>
      ) : null}

      {preservedUnsaved ? (
        <div
          role="region"
          aria-label="Preserved unsaved edits"
          className="space-y-2 rounded-lg border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-950"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="font-semibold">
              Preserved unsaved edits from Revision {preservedUnsaved.previousRevision} (
              {preservedUnsaved.previousCompilationId.slice(0, 8)})
            </p>
            <button
              type="button"
              onClick={() => setPreservedUnsaved(null)}
              className="rounded border border-amber-400 bg-white px-2.5 py-1 text-[11px] font-medium text-amber-950 hover:bg-amber-100"
            >
              Dismiss preserved edits
            </button>
          </div>
          <details>
            <summary className="cursor-pointer font-medium">Show the unsaved rule JSON</summary>
            <pre className="mt-2 max-h-40 overflow-auto rounded border border-amber-200 bg-slate-950 p-2 font-mono text-[11px] text-slate-100">
              {preservedUnsaved.ruleJsonText}
            </pre>
          </details>
        </div>
      ) : null}

      {errorMsg ? (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-900">
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
          <div>
            <p className="font-semibold">The approval step could not continue</p>
            <p>{errorMsg}</p>
          </div>
        </div>
      ) : null}

      {compilation.abstain ? (
        <div className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-xs text-amber-950">
          <p className="font-semibold">
            {compilation.source_origin === "HUMAN_REVISION"
              ? "This saved rule is not complete"
              : "The model did not draft a complete rule"}
          </p>
          <p className="mt-1">{compilation.abstain_reason || "No abstain reason provided."}</p>
          <p className="mt-1 text-amber-900">
            You can answer the unresolved questions or edit the clauses and structured rule logic, then save your revision.
          </p>
        </div>
      ) : null}

      {/* Two-Pane Workspace */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        {/* LEFT PANE: Highlighted Official Regulatory Text + Unmapped Sentence Warnings */}
        <div className="space-y-4">
          <div className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2.5">
              <h3 className="text-sm font-semibold text-slate-900">
                Official text and matched quotes
              </h3>
              <span className="text-[11px] text-slate-500">Select a highlighted quote to inspect its clause</span>
            </div>

            <div className="mt-4 space-y-5">
              {sources.map((src, sIdx) => {
                const segments = segmentHighlightedText(src.text, draftClauses);
                const safeHref = safeHttpsHref(src.url);
                return (
                  <div key={sIdx} className="space-y-2 rounded-md border border-slate-200 bg-slate-50 p-3.5">
                    <div className="flex flex-col gap-1 border-b border-slate-200 pb-2 sm:flex-row sm:items-center sm:justify-between">
                      <span className="text-xs font-semibold text-slate-900">{src.citation}</span>
                      <div className="flex items-center gap-2 text-[11px] text-slate-500">
                        <span>Checked {src.accessed}</span>
                        {safeHref ? (
                          <a
                            href={safeHref}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-0.5 font-medium text-blue-700 underline"
                          >
                            Source
                            <ExternalLink className="h-3 w-3" aria-hidden="true" />
                          </a>
                        ) : (
                          <span className="text-amber-800">Non-HTTPS URL (not linked)</span>
                        )}
                      </div>
                    </div>

                    <div className="whitespace-pre-wrap font-sans text-xs leading-relaxed text-slate-800">
                      {segments.map((seg, segIdx) =>
                        seg.clauseId ? (
                          <button
                            key={segIdx}
                            type="button"
                            onClick={() => setSelectedClauseId(seg.clauseId)}
                            className={`inline cursor-pointer rounded px-1 py-0.5 text-left transition ${
                              selectedClauseId === seg.clauseId
                                ? "bg-amber-300 text-slate-950 ring-2 ring-amber-600"
                                : "bg-amber-100 text-slate-950 hover:bg-amber-200"
                            }`}
                          >
                            <span className="mr-1 inline-block rounded bg-slate-900 px-1 py-0 font-mono text-[10px] font-semibold text-white">
                              {seg.clauseId}
                            </span>
                            {seg.text}
                          </button>
                        ) : (
                          <React.Fragment key={segIdx}>{seg.text}</React.Fragment>
                        )
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Unmapped Sentences & Checker Warnings */}
          <div className="rounded-lg border border-amber-200 bg-amber-50/70 p-4 shadow-sm">
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
              <h3 className="text-xs font-semibold uppercase tracking-wide text-amber-950">
                Parts of the official text not yet matched ({compilation.unmapped_sentences.length})
              </h3>
            </div>
            <p className="mt-1 text-[11px] text-amber-900">
              These gaps are shown so no part of the official text is silently skipped.
            </p>

            {compilation.unmapped_sentences.length === 0 ? (
              <p className="mt-2 rounded bg-white/80 px-3 py-2 text-xs text-emerald-900">
                Every official sentence is matched to a quoted clause.
              </p>
            ) : (
              <div className="mt-2 space-y-2 text-xs">
                {compilation.unmapped_sentences.map((u) => (
                  <div key={u.index} className="rounded border border-amber-200 bg-white p-2.5 text-slate-800">
                    <span className="mr-1.5 font-mono text-[11px] font-semibold text-amber-900">
                      Sentence #{u.index}
                    </span>
                    {u.reason}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>

        {/* RIGHT PANE: Compiled Clauses + Thresholds + Open Questions + Approval Lock */}
        <div className="space-y-4">
          {/* Open Questions Panel */}
          <div className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2.5">
              <div className="flex items-center gap-2">
                <HelpCircle className="h-4 w-4 text-blue-700" aria-hidden="true" />
                <h3 className="text-sm font-semibold text-slate-900">
                  Questions a person must answer ({draftQuestions.length})
                </h3>
              </div>
              <span className="text-[11px] text-slate-500">
                {draftQuestions.filter((q) => q.resolved_value === null).length} unresolved
              </span>
            </div>

            {draftQuestions.length === 0 ? (
              <p className="mt-3 text-xs text-slate-600">
                No unresolved branches were flagged. Check the numbers below, then preview approval.
              </p>
            ) : (
              <div className="mt-3 space-y-3">
                {nullBranches.length > 0 ? (
                  <p className="rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950">
                    {nullBranches.length === 1
                      ? "1 undecided outcome branch remains."
                      : `${nullBranches.length} undecided outcome branches remain.`}{" "}
                    Answers above never change the rule automatically; edit the rule explicitly in the advanced rule
                    logic JSON editor below, review the diff, save a revision, and preview again.
                  </p>
                ) : null}

                {draftQuestions.map((q, qIdx) => (
                  <div key={q.id} className="space-y-2 rounded-md border border-slate-200 bg-slate-50 p-3 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono font-semibold text-slate-900">{q.id}</span>
                      <div className="flex flex-wrap gap-1">
                        {q.affected_clause_ids.map((cid) => (
                          <span
                            key={cid}
                            className="rounded bg-slate-200 px-1.5 py-0.5 font-mono text-[10px] text-slate-800"
                          >
                            {cid}
                          </span>
                        ))}
                      </div>
                    </div>
                    <p className="text-slate-800">{q.prompt}</p>
                    {q.default_assumption ? (
                      <p className="text-[11px] text-slate-600">
                        Default assumption: <code className="font-mono">{q.default_assumption}</code>
                      </p>
                    ) : null}

                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      <span className="font-medium text-slate-700">Answer:</span>
                      <button
                        type="button"
                        disabled={isRunImmutable || busy}
                        onClick={() => handleAnswerQuestion(qIdx, false)}
                        className={`rounded border px-2.5 py-1 font-mono text-xs ${
                          q.resolved_value === false
                            ? "border-blue-700 bg-blue-700 text-white"
                            : "border-slate-300 bg-white text-slate-800 hover:bg-slate-100"
                        }`}
                      >
                        false
                      </button>
                      <button
                        type="button"
                        disabled={isRunImmutable || busy}
                        onClick={() => handleAnswerQuestion(qIdx, true)}
                        className={`rounded border px-2.5 py-1 font-mono text-xs ${
                          q.resolved_value === true
                            ? "border-blue-700 bg-blue-700 text-white"
                            : "border-slate-300 bg-white text-slate-800 hover:bg-slate-100"
                        }`}
                      >
                        true
                      </button>
                      <input
                        type="text"
                        aria-label={`Custom answer for ${q.id}`}
                        disabled={isRunImmutable || busy}
                        value={q.resolved_value === null ? "" : String(q.resolved_value)}
                        onChange={(e) => handleAnswerQuestion(qIdx, parseScalarInput(e.target.value))}
                        placeholder="or type another answer…"
                        className="w-40 rounded border border-slate-300 bg-white px-2 py-1 font-mono text-xs"
                      />
                      <span className="ml-auto font-mono text-[11px] text-slate-600">
                        Current: <strong>{formatScalar(q.resolved_value)}</strong>
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {suggestedRevision && !isRunImmutable ? (
            <div
              role="region"
              aria-label="Suggested correction for this example"
              className="rounded-lg border border-indigo-200 bg-indigo-50 p-4 text-xs text-indigo-950 shadow-sm"
            >
              <h3 className="text-sm font-semibold">
                Suggested correction (written by an AI coding agent during development)
              </h3>
              <p className="mt-1 leading-relaxed [overflow-wrap:anywhere]">
                <LinkifiedText text={suggestedRevision.note} />
              </p>
              <p className="mt-1.5 leading-relaxed">
                <span className="font-semibold">What the correction says: </span>
                {suggestedRevision.approval_text}
              </p>
              <p className="mt-1.5 leading-relaxed text-indigo-900">
                Some corrections cannot be given as a single true/false or number answer above, so you can load this
                one into the rule editor instead. Loading only fills the editor. Nothing is saved or approved until
                you press “Save my revision” and then approve the rule yourself.
              </p>
              <div className="mt-2.5 flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={busy}
                  onClick={handleLoadSuggestedRevision}
                  className="rounded-md border border-indigo-700 bg-white px-3 py-1.5 text-xs font-semibold text-indigo-900 hover:bg-indigo-100 disabled:opacity-50"
                >
                  Load the suggested correction into the editor
                </button>
                {suggestionLoaded && hasUnsavedEdits ? (
                  <span role="status" className="font-medium text-indigo-900">
                    Loaded into the editor below — not saved and not approved yet.
                  </span>
                ) : null}
              </div>
            </div>
          ) : null}

          {/* Compiled Clauses + Thresholds beside Quotes */}
          <div className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2.5">
              <h3 className="text-sm font-semibold text-slate-900">
                Rule clauses and the numbers they produce ({draftClauses.length})
              </h3>
              <button
                type="button"
                onClick={() => setShowAstEditor((v) => !v)}
                className="text-xs font-medium text-blue-700 underline"
              >
                {showAstEditor ? "Hide advanced rule logic" : "Edit advanced rule logic"}
              </button>
            </div>

            {parsedDraftRule.ok ? (
              <details className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-2.5 text-[11px] text-slate-800">
                <summary className="cursor-pointer font-semibold text-slate-700">
                  Technical rule logic (advanced)
                </summary>
                <code className="mt-2 block font-mono break-all">{formatAstInline(parsedDraftRule.value)}</code>
              </details>
            ) : null}

            {showAstEditor ? (
              <div className="mt-3 space-y-1.5">
                <label htmlFor="rule-ast-editor" className="block text-xs font-medium text-slate-700">
                  Advanced rule logic JSON{isRunImmutable ? "" : " (edit a number or branch, then save your revision)"}
                </label>
                <textarea
                  id="rule-ast-editor"
                  rows={8}
                  disabled={isRunImmutable || busy}
                  value={ruleJsonText}
                  onChange={(e) => {
                    setRuleJsonText(e.target.value);
                    markUnsavedEdits(true);
                  }}
                  className="w-full rounded-md border border-slate-300 bg-slate-950 p-2.5 font-mono text-xs text-slate-100"
                />
                {ruleParseError ? <p className="text-xs text-red-700">{ruleParseError}</p> : null}
              </div>
            ) : null}

            <div className="mt-3 space-y-2.5">
              {draftClauses.map((clause, idx) => {
                const compiledLines = summarizeClauseCompilation(
                  clause,
                  parsedDraftRule.ok ? parsedDraftRule.value : null,
                  inputFields
                );
                const isSelected = selectedClauseId === clause.id;
                const isEditing = editingClauseIdx === idx;
                return (
                  <div
                    key={clause.id}
                    onClick={() => setSelectedClauseId(clause.id)}
                    className={`rounded-md border p-3 text-xs transition ${
                      isSelected ? "border-blue-600 bg-blue-50/40 ring-1 ring-blue-600" : "border-slate-200 bg-white"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="rounded bg-slate-900 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-white">
                          {clause.id}
                        </span>
                        <span className="rounded border border-slate-200 bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-700">
                          {friendlyClauseType(clause.type)}
                        </span>
                        {clause.fields.map((f) => (
                          <span
                            key={f}
                            title={`Technical field: ${f}`}
                            className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-700"
                          >
                            {inputLabelByName.get(f) ?? humanizeIdentifier(f)}
                          </span>
                        ))}
                      </div>
                      {!isRunImmutable ? (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            setEditingClauseIdx(isEditing ? null : idx);
                          }}
                          className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-600 hover:text-slate-900"
                        >
                          <Edit3 className="h-3 w-3" aria-hidden="true" />
                          {isEditing ? "Done" : "Edit"}
                        </button>
                      ) : null}
                    </div>

                    {isEditing ? (
                      <div className="mt-2 space-y-2 border-t border-slate-200 pt-2">
                        <div>
                          <label className="block text-[11px] font-medium text-slate-700">Clause role</label>
                          <select
                            value={clause.type}
                            onChange={(e) =>
                              handleClauseChange(idx, { type: e.target.value as ClauseType })
                            }
                            className="mt-0.5 rounded border border-slate-300 bg-white px-2 py-1 text-xs"
                          >
                            {CLAUSE_TYPES.map((ct) => (
                              <option key={ct} value={ct}>
                                {friendlyClauseType(ct)}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="block text-[11px] font-medium text-slate-700">Exact quote</label>
                          <textarea
                            rows={2}
                            value={clause.quote}
                            onChange={(e) => handleClauseChange(idx, { quote: e.target.value })}
                            className="mt-0.5 w-full rounded border border-slate-300 p-1.5 text-xs"
                          />
                        </div>
                      </div>
                    ) : (
                      <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <blockquote className="rounded border border-slate-100 bg-slate-50 p-2 text-slate-800">
                          “{clause.quote}”
                        </blockquote>
                        <div className="rounded border border-blue-100 bg-blue-50/70 p-2">
                          <p className="text-[10px] font-semibold uppercase tracking-wide text-blue-900">
                            Numbers and branches compiled from this quote
                          </p>
                          {compiledLines.length > 0 ? (
                            <ul className="mt-1 space-y-1 font-mono text-[11px] text-blue-950">
                              {compiledLines.map((line, lIdx) => (
                                <li key={lIdx}>{line}</li>
                              ))}
                            </ul>
                          ) : (
                            <p className="mt-1 text-[11px] text-slate-600">
                              This clause carries context or provenance rather than a numeric limit ({friendlyClauseType(clause.type)})
                            </p>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>

            {hasUnsavedEdits ? (
              <div
                role="region"
                aria-label="Unsaved changes diff"
                className="mt-3 space-y-2 rounded-md border border-amber-300 bg-amber-50/50 p-3 text-xs"
              >
                <p className="font-semibold text-amber-950">
                  {editsWereNotTested
                    ? "Unsaved changes diff (kept, but not tested)"
                    : "Unsaved changes diff (save your revision, then request a fresh server preview)"}
                </p>
                {changedQuestions.length > 0 ? (
                  <ul className="space-y-0.5 font-mono text-[11px] text-slate-800">
                    {changedQuestions.map((ch) => (
                      <li key={ch.id}>
                        {ch.id}: <span className="rounded bg-red-100 px-1 text-red-900">{formatScalar(ch.before)}</span>{" "}
                        → <span className="rounded bg-emerald-100 px-1 text-emerald-900">{formatScalar(ch.after)}</span>
                      </li>
                    ))}
                  </ul>
                ) : null}
                {changedClauses.length > 0 ? (
                  <ul className="space-y-0.5 text-[11px] text-slate-800">
                    {changedClauses.map((ch) => (
                      <li key={ch.id}>
                        Clause <span className="font-mono font-semibold">{ch.id}</span> edited (
                        {[ch.typeChanged ? "role" : null, ch.quoteChanged ? "quote" : null].filter(Boolean).join(", ")})
                      </li>
                    ))}
                  </ul>
                ) : null}
                {draftRuleDiff.length > 0 ? (
                  <pre className="max-h-48 overflow-auto rounded border border-slate-200 bg-slate-950 p-2 font-mono text-[11px] leading-relaxed text-slate-100">
                    {draftRuleDiff.map((line, idx) => (
                      <div
                        key={idx}
                        className={
                          line.kind === "remove"
                            ? "bg-red-950/80 text-red-200"
                            : line.kind === "add"
                              ? "bg-emerald-950/80 text-emerald-200"
                              : "text-slate-300"
                        }
                      >
                        {line.kind === "remove" ? "- " : line.kind === "add" ? "+ " : "  "}
                        {line.text}
                      </div>
                    ))}
                  </pre>
                ) : !parsedDraftRule.ok ? (
                  <p className="text-[11px] text-red-700">Rule JSON cannot be diffed until syntax errors are fixed.</p>
                ) : (
                  <p className="text-[11px] text-slate-600">Rule logic JSON is unchanged from the saved revision.</p>
                )}
              </div>
            ) : null}

            {!isRunImmutable ? (
              <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-3">
                <span className="text-[11px] text-slate-600">
                  {hasUnsavedEdits
                    ? "Changes are not saved yet. Save your revision before previewing approval."
                    : "This revision matches what the server has saved."}
                </span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleSaveRevisionClick()}
                  className="rounded-md border border-slate-800 bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  Save my revision
                </button>
              </div>
            ) : null}
          </div>

          {/* Ablation Comparison Toggle */}
          <div className="rounded-lg border border-slate-200 bg-white p-4 shadow-sm">
            <button
              type="button"
              aria-expanded={showAblation}
              onClick={() => setShowAblation((v) => !v)}
              className="flex w-full items-center justify-between text-left text-xs font-semibold text-slate-800"
            >
              <span>Why the fully automatic approach was not trusted</span>
              {showAblation ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
            </button>
            {showAblation ? (
              <div className="mt-3 space-y-2 border-t border-slate-200 pt-3 text-xs text-slate-700">
                <p>
                  In the post-hoc analysis of the repaired run, the fully automatic structured reader refused to decide
                  example R12 (Mississippi child care) because the official text referred to priority groups that were not defined in the
                  available household facts. Across 39 automatic repair calls, 0 rules changed semantically.
                </p>
                <p>
                  A separate one-prompt approach flagged 104 of 712 households. Once the state was supplied, 97 of
                  those 104 flags disappeared; the remaining 7 were never adjudicated, so the experiment did not
                  decide whether they were real problems. Flipcheck's fallback is separate and narrower: a person
                  answers missing facts and approves every clause before any engine test.
                </p>
                <p className="text-[11px] text-slate-500">
                  Technical names in the report: structured reader arm F; one-prompt baseline arm O.
                </p>
              </div>
            ) : null}
          </div>

          {/* Context Defaults & Hash-Bound Approval Controls */}
          <div className="rounded-lg border border-slate-300 bg-white p-5 shadow-sm">
            <h3 className="text-sm font-semibold text-slate-900">
              Confirm the state and lock your approval
            </h3>
            <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label htmlFor="approve-state-code" className="block text-xs font-medium text-slate-700">
                  Evaluation state used in every test{" "}
                  <span className="font-mono text-[10px] text-slate-500">(state_code)</span>
                </label>
                <input
                  id="approve-state-code"
                  type="text"
                  maxLength={2}
                  disabled={isRunImmutable || busy}
                  value={stateCode}
                  onChange={(e) => {
                    const next = e.target.value.toUpperCase();
                    userEditedStateRef.current = true;
                    setDraftStateCode(next);
                    onStateCodeChange?.(next);
                  }}
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 font-mono text-xs uppercase"
                />
                {normalizedState && !stateValid ? (
                  <p className="mt-1 text-[11px] text-red-700">
                    Enter a supported two-letter state, DC, territory, or armed-forces code (STATE_INVALID).
                  </p>
                ) : null}
                {untestedState ? (
                  <p className="mt-1 text-[11px] text-amber-900">
                    Your unsaved state choice ({untestedState}) was not tested.
                  </p>
                ) : null}
                {stateDiffersFromJurisdiction ? (
                  <p className="mt-1 rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[11px] text-amber-950">
                    Evaluation state ({normalizedState}) differs from rule jurisdiction (
                    {run.jurisdiction.toUpperCase()}). This override is allowed and will be pinned in the approval
                    fingerprint and carried on every generated test household.
                  </p>
                ) : null}
              </div>
              <div>
                <label htmlFor="approve-reviewer-label" className="block text-xs font-medium text-slate-700">
                  Your reviewer name or label
                </label>
                <input
                  id="approve-reviewer-label"
                  type="text"
                  disabled={isRunImmutable || busy}
                  value={reviewerLabel}
                  onChange={(e) => setReviewerLabel(e.target.value)}
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs"
                />
              </div>
            </div>

            {previewIsPending ? (
              <div
                role="group"
                aria-label="Locked approval"
                className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-3 text-xs"
              >
                <p className="font-semibold text-slate-800">Locked now</p>
                <p className="mt-1 break-all font-mono text-[11px] text-slate-900">{run.approved_hash}</p>
              </div>
            ) : null}

            {showPreviewFingerprint && approvalPreview ? (
              <div
                role="group"
                aria-label={previewIsPending ? "Pending approval" : "Approval fingerprint"}
                className={`mt-3 rounded-md border p-3 text-xs ${
                  previewIsPending ? "border-amber-300 bg-amber-50" : "border-slate-200 bg-slate-50"
                }`}
              >
                <p className="font-semibold text-slate-800">
                  {previewIsPending ? "Pending approval" : "Approval fingerprint"}
                </p>
                <p className="mt-1 break-all font-mono text-[11px] text-slate-900">
                  {approvalPreview.approval_hash}
                </p>
                <p className="mt-1 text-[11px] text-slate-600">
                  This fingerprint covers the quoted clauses, rule logic, answers, state, effective period, rule text,
                  sources, and test target. If any of them change, the rule must be approved again.
                </p>
                <details className="mt-1 text-[11px] text-slate-600">
                  <summary className="cursor-pointer font-medium">Technical fingerprint details</summary>
                  <p className="mt-1">
                    schema <code className="font-mono">{approvalPreview.target.schema_version}</code> · revision{" "}
                    <code className="font-mono">{approvalPreview.target.compilation_id.slice(0, 8)}</code> ·{" "}
                    {approvalPreview.target.clauses.length} clauses · {approvalPreview.target.open_questions.length}{" "}
                    questions · state_code={String(approvalPreview.target.context_defaults.state_code)}
                  </p>
                </details>
              </div>
            ) : null}

            {!isRunImmutable ? (
              <div className="mt-4 space-y-2">
                {!compilation.checker_valid ? (
                  <div
                    role="alert"
                    className="rounded border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900"
                  >
                    <p className="font-semibold">This rule cannot be approved yet</p>
                    <p className="mt-0.5">
                      The automatic quote and logic checks have not passed. Fix the rule or its quotes, save your
                      revision, and the checks run again.
                    </p>
                    {otherCheckerWarnings.length > 0 ? (
                      <ul className="mt-1 list-disc space-y-0.5 pl-4 [overflow-wrap:anywhere]">
                        {otherCheckerWarnings.map((w, idx) => (
                          <li key={idx}>{w}</li>
                        ))}
                      </ul>
                    ) : null}
                  </div>
                ) : null}

                {compilation.checker_valid &&
                (hasOpenItems || otherCheckerWarnings.length > 0 || compilation.unmapped_sentences.length > 0) ? (
                  <div
                    role="note"
                    aria-label="Warnings to read before approving"
                    className="rounded border-2 border-amber-400 bg-amber-50 px-3 py-2.5 text-xs text-amber-950"
                  >
                    <p className="flex items-center gap-1.5 font-semibold">
                      <AlertTriangle className="h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
                      Read this before you approve
                    </p>
                    <ul className="mt-1.5 list-disc space-y-1 pl-5 [overflow-wrap:anywhere]">
                      {nullBranches.length > 0 ? (
                        <li>
                          <strong>
                            {nullBranches.length} part{nullBranches.length === 1 ? "" : "s"} of this rule{" "}
                            {nullBranches.length === 1 ? "is" : "are"} still undecided.
                          </strong>{" "}
                          A household that lands on an undecided part gets no expected answer, so it is left out of
                          the comparison with the engine instead of being tested.
                        </li>
                      ) : null}
                      {unresolvedQuestions.length > 0 ? (
                        <li>
                          <strong>
                            {unresolvedQuestions.length} question{unresolvedQuestions.length === 1 ? "" : "s"} above{" "}
                            {unresolvedQuestions.length === 1 ? "is" : "are"} still unanswered.
                          </strong>{" "}
                          The approval will record {unresolvedQuestions.length === 1 ? "it" : "them"} as unanswered.
                        </li>
                      ) : null}
                      {compilation.unmapped_sentences.length > 0 ? (
                        <li>
                          {compilation.unmapped_sentences.length} part
                          {compilation.unmapped_sentences.length === 1 ? "" : "s"} of the official text{" "}
                          {compilation.unmapped_sentences.length === 1 ? "is" : "are"} not matched to any clause of
                          this rule. {compilation.unmapped_sentences.length === 1 ? "It is" : "They are"} listed under
                          “Parts of the official text not yet matched”.
                        </li>
                      ) : null}
                      {otherCheckerWarnings.map((w, idx) => (
                        <li key={idx}>The automatic checks also reported: {w}</li>
                      ))}
                    </ul>
                    {hasOpenItems ? (
                      <>
                        <p className="mt-1.5">
                          You can answer the questions and save your revision first. Or, if you want to approve the
                          rule exactly as it is, tick the box.
                        </p>
                        <label className="mt-1.5 flex items-start gap-2 font-medium">
                          <input
                            type="checkbox"
                            checked={acceptOpenItems}
                            disabled={busy || hasUnsavedEdits}
                            onChange={(e) => setAcceptOpenItems(e.target.checked)}
                            className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-slate-300"
                          />
                          <span>I have read this and want to approve the rule with these parts left open</span>
                        </label>
                      </>
                    ) : null}
                  </div>
                ) : null}
                <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={busy || hasUnsavedEdits || isStaleCompilation || !stateValid || !approvalInputsReady}
                  onClick={() => void onPreviewApproval(compilation.id, normalizedState)}
                  className="rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                >
                  Preview approval fingerprint
                </button>
                <button
                  type="button"
                  disabled={
                    busy ||
                    hasUnsavedEdits ||
                    isStaleCompilation ||
                    !stateValid ||
                    !approvalPreview ||
                    !previewMatchesState ||
                    !approvalInputsReady ||
                    isLocked
                  }
                  onClick={() => {
                    if (!approvalPreview) return;
                    void Promise.resolve(
                      onApprove(
                        compilation.id,
                        approvalPreview.approval_hash,
                        normalizedState,
                        reviewerLabel.trim() || "human_reviewer"
                      )
                    ).then(
                      (approved) => {
                        if (approved === true) {
                          userEditedStateRef.current = false;
                        }
                      },
                      () => {
                        // Keep userEditedStateRef set if approval fails so later syncs cannot overwrite the edit.
                      }
                    );
                  }}
                  className="inline-flex items-center gap-1.5 rounded-md bg-emerald-700 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-emerald-800 disabled:opacity-50"
                >
                  <Lock className="h-3.5 w-3.5" aria-hidden="true" />
                  {isLocked ? "Approved and locked" : "Approve and lock this rule"}
                </button>

                {lastLockedHash && !run.approved_hash && onTestStaleExecute ? (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void onTestStaleExecute(lastLockedHash)}
                    className="ml-auto rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-950 hover:bg-amber-100"
                  >
                    Test that edits break the lock
                  </button>
                ) : null}
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </div>
    </section>
  );
}
