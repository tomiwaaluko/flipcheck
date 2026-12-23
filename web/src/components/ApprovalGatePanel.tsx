"use client";

import React, { useEffect, useMemo, useState } from "react";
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
import {
  findNullBranches,
  formatAstInline,
  resolveNullBranchesInAst,
  summarizeClauseCompilation,
} from "@/lib/ast";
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
} from "@/lib/types";

interface ApprovalGatePanelProps {
  run: RunResponse;
  sources: SourceExcerpt[];
  inputFields: InputFieldSpec[];
  compilation: CompilationResponse;
  approvalPreview: ApprovalPreviewResponse | null;
  lastLockedHash: string | null;
  busy: boolean;
  errorMsg: string | null;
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
  ) => Promise<void>;
  onTestStaleExecute?: (staleHash: string) => Promise<void>;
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
  onSaveRevision,
  onPreviewApproval,
  onApprove,
  onTestStaleExecute,
}: ApprovalGatePanelProps) {
  const [draftClauses, setDraftClauses] = useState<ClauseSpec[]>(compilation.clauses);
  const [draftQuestions, setDraftQuestions] = useState<OpenQuestion[]>(compilation.open_questions);
  const [ruleJsonText, setRuleJsonText] = useState<string>(
    JSON.stringify(compilation.rule, null, 2) ?? "null"
  );
  const [ruleParseError, setRuleParseError] = useState<string | null>(null);
  const [applyToNullBranches, setApplyToNullBranches] = useState<boolean>(true);
  const [selectedClauseId, setSelectedClauseId] = useState<string | null>(null);
  const [editingClauseIdx, setEditingClauseIdx] = useState<number | null>(null);
  const [showAstEditor, setShowAstEditor] = useState<boolean>(false);
  const [showAblation, setShowAblation] = useState<boolean>(false);

  const [stateCode, setStateCode] = useState<string>(run.jurisdiction);
  const [reviewerLabel, setReviewerLabel] = useState<string>("human_reviewer");
  const [hasUnsavedEdits, setHasUnsavedEdits] = useState<boolean>(false);

  useEffect(() => {
    setDraftClauses(compilation.clauses);
    setDraftQuestions(compilation.open_questions);
    setRuleJsonText(JSON.stringify(compilation.rule, null, 2) ?? "null");
    setRuleParseError(null);
    setEditingClauseIdx(null);
    setHasUnsavedEdits(false);
  }, [compilation]);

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

  const previewMatchesState =
    approvalPreview?.target.compilation_id === compilation.id &&
    String(approvalPreview?.target.context_defaults.state_code ?? "") === stateCode.trim().toUpperCase();

  const isLocked =
    Boolean(run.approved_hash) &&
    !hasUnsavedEdits &&
    previewMatchesState &&
    approvalPreview?.approval_hash === run.approved_hash;

  const isRunImmutable =
    run.status === "QUEUED_ENGINE" || run.status === "RUNNING_ENGINE" || run.status === "COMPLETE";

  function handleAnswerQuestion(qIdx: number, val: Scalar) {
    setDraftQuestions((prev) => prev.map((q, idx) => (idx === qIdx ? { ...q, resolved_value: val } : q)));
    if (applyToNullBranches && val !== null && parsedDraftRule.ok && nullBranches.length > 0) {
      const updatedAst = resolveNullBranchesInAst(parsedDraftRule.value, val);
      setRuleJsonText(JSON.stringify(updatedAst, null, 2));
    }
    setHasUnsavedEdits(true);
  }

  function handleClauseChange(idx: number, patch: Partial<ClauseSpec>) {
    setDraftClauses((prev) => prev.map((c, i) => (i === idx ? { ...c, ...patch } : c)));
    setHasUnsavedEdits(true);
  }

  async function handleSaveRevisionClick() {
    setRuleParseError(null);
    if (!parsedDraftRule.ok) {
      setRuleParseError(`Compiled Rule JSON error: ${parsedDraftRule.error}`);
      return;
    }
    await onSaveRevision({
      base_compilation_id: compilation.id,
      clauses: draftClauses,
      rule: parsedDraftRule.value,
      open_questions: draftQuestions,
    });
  }

  const normalizedState = stateCode.trim().toUpperCase();
  const stateValid = /^[A-Z]{2}$/.test(normalizedState);
  const unresolvedQuestions = draftQuestions.filter((q) => q.resolved_value === null);
  const approvalBlockers: string[] = [];
  if (!compilation.checker_valid) {
    approvalBlockers.push("deterministic checker is invalid; revise quotes/AST until it passes");
  }
  if (unresolvedQuestions.length > 0) {
    approvalBlockers.push(
      `${unresolvedQuestions.length} open question${unresolvedQuestions.length === 1 ? "" : "s"} still unresolved`
    );
  }
  const approvalInputsReady = approvalBlockers.length === 0;

  return (
    <section aria-label="Clause-by-clause human approval gate" className="space-y-4">
      {/* Header & Lock Banner */}
      <div className="rounded-lg border border-slate-200 bg-white p-4 shadow-sm">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-base font-semibold text-slate-900">
                3. Clause-by-Clause Human Approval Gate
              </h2>
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-700">
                Revision #{compilation.revision} ({compilation.source_origin})
              </span>
              {compilation.checker_valid ? (
                <span className="inline-flex items-center gap-1 rounded border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-900">
                  <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                  AST &amp; Quotes Valid
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 rounded border border-amber-300 bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-950">
                  <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
                  Needs Attention Before Approval
                </span>
              )}
            </div>
            <p className="mt-1 text-xs text-slate-600">
              Verify every quoted rule clause against the compiled numeric thresholds, answer any open questions, and
              lock the cryptographic <code className="font-mono">approval_hash</code>. Editing after approval clears the
              lock.
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {isLocked ? (
              <span className="inline-flex items-center gap-1.5 rounded-md border border-emerald-300 bg-emerald-50 px-3 py-1.5 font-mono text-xs font-semibold text-emerald-950">
                <Lock className="h-3.5 w-3.5 text-emerald-700" aria-hidden="true" />
                LOCKED · {run.approved_hash?.slice(0, 12)}…
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 rounded-md border border-amber-300 bg-amber-50 px-3 py-1.5 text-xs font-semibold text-amber-950">
                <Unlock className="h-3.5 w-3.5 text-amber-700" aria-hidden="true" />
                {hasUnsavedEdits
                  ? "Unsaved edits — save revision & re-approve"
                  : run.approved_hash
                    ? "Lock target changed — preview & re-approve"
                    : lastLockedHash
                      ? "Lock cleared by revision — re-approval required"
                      : "Unapproved — preview & lock to enable execution"}
              </span>
            )}
          </div>
        </div>
      </div>

      {errorMsg ? (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-900">
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
          <div>
            <p className="font-semibold">Gate Action Blocked</p>
            <p>{errorMsg}</p>
          </div>
        </div>
      ) : null}

      {compilation.abstain ? (
        <div className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-xs text-amber-950">
          <p className="font-semibold">Model Abstained on Compilation</p>
          <p className="mt-1">{compilation.abstain_reason || "No abstain reason provided."}</p>
          <p className="mt-1 text-amber-900">
            You can resolve open questions or edit the clauses and rule AST on the right to save a human revision.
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
                Left Pane · Official Source Text &amp; Highlighted Quotes
              </h3>
              <span className="text-[11px] text-slate-500">Click any highlight to focus clause</span>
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
                        <span>Accessed {src.accessed}</span>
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
                Unmapped Sentences &amp; Coverage Warnings ({compilation.unmapped_sentences.length} unmapped)
              </h3>
            </div>
            <p className="mt-1 text-[11px] text-amber-900">
              Coverage gaps are surfaced as warnings so nothing in the law is silently skipped.
            </p>

            {compilation.unmapped_sentences.length === 0 && compilation.checker_warnings.length === 0 ? (
              <p className="mt-2 rounded bg-white/80 px-3 py-2 text-xs text-emerald-900">
                All official sentences are covered by quoted clauses with zero checker warnings.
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
                {compilation.checker_warnings.map((w, idx) => (
                  <div key={idx} className="rounded border border-amber-200 bg-white p-2 text-[11px] text-amber-950">
                    Warning: {w}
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
                  Open Questions ({draftQuestions.length})
                </h3>
              </div>
              <span className="text-[11px] text-slate-500">
                {draftQuestions.filter((q) => q.resolved_value === null).length} unresolved
              </span>
            </div>

            {draftQuestions.length === 0 ? (
              <p className="mt-3 text-xs text-slate-600">
                No undecided branches flagged. Confirm thresholds below and preview approval.
              </p>
            ) : (
              <div className="mt-3 space-y-3">
                {nullBranches.length > 0 ? (
                  <label className="flex items-center gap-2 rounded border border-blue-200 bg-blue-50 px-3 py-2 text-xs text-blue-950">
                    <input
                      type="checkbox"
                      checked={applyToNullBranches}
                      onChange={(e) => setApplyToNullBranches(e.target.checked)}
                      className="h-3.5 w-3.5 rounded border-slate-300"
                    />
                    Also fill undecided (<code className="font-mono">null</code>) branch in compiled rule AST when
                    answering
                  </label>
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
                        placeholder="or type number / string..."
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

          {/* Compiled Clauses + Thresholds beside Quotes */}
          <div className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2.5">
              <h3 className="text-sm font-semibold text-slate-900">
                Right Pane · Clauses &amp; Compiled Numeric Thresholds ({draftClauses.length})
              </h3>
              <button
                type="button"
                onClick={() => setShowAstEditor((v) => !v)}
                className="text-xs font-medium text-blue-700 underline"
              >
                {showAstEditor ? "Hide Rule AST" : "Edit Rule AST / Thresholds"}
              </button>
            </div>

            {parsedDraftRule.ok ? (
              <div className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-2.5 text-[11px] text-slate-800">
                <span className="font-semibold text-slate-700">Compiled Rule Expression: </span>
                <code className="font-mono break-all">{formatAstInline(parsedDraftRule.value)}</code>
              </div>
            ) : null}

            {showAstEditor ? (
              <div className="mt-3 space-y-1.5">
                <label htmlFor="rule-ast-editor" className="block text-xs font-medium text-slate-700">
                  Rule AST JSON (edit any numeric threshold or branch, then Save Revision)
                </label>
                <textarea
                  id="rule-ast-editor"
                  rows={8}
                  disabled={isRunImmutable || busy}
                  value={ruleJsonText}
                  onChange={(e) => {
                    setRuleJsonText(e.target.value);
                    setHasUnsavedEdits(true);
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
                        <span className="rounded border border-slate-200 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] uppercase text-slate-700">
                          {clause.type}
                        </span>
                        {clause.fields.map((f) => (
                          <span
                            key={f}
                            className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600"
                          >
                            {f}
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
                          <label className="block text-[11px] font-medium text-slate-700">Type</label>
                          <select
                            value={clause.type}
                            onChange={(e) =>
                              handleClauseChange(idx, { type: e.target.value as ClauseType })
                            }
                            className="mt-0.5 rounded border border-slate-300 bg-white px-2 py-1 text-xs"
                          >
                            {CLAUSE_TYPES.map((ct) => (
                              <option key={ct} value={ct}>
                                {ct}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="block text-[11px] font-medium text-slate-700">Exact Quote</label>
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
                            Compiled Thresholds &amp; Branches
                          </p>
                          {compiledLines.length > 0 ? (
                            <ul className="mt-1 space-y-1 font-mono text-[11px] text-blue-950">
                              {compiledLines.map((line, lIdx) => (
                                <li key={lIdx}>{line}</li>
                              ))}
                            </ul>
                          ) : (
                            <p className="mt-1 text-[11px] text-slate-600">
                              Structural / provenance clause ({clause.type})
                            </p>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>

            {!isRunImmutable ? (
              <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-3">
                <span className="text-[11px] text-slate-600">
                  {hasUnsavedEdits
                    ? "Changes pending — save a human revision before previewing approval."
                    : "Revision synced with server."}
                </span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleSaveRevisionClick()}
                  className="rounded-md border border-slate-800 bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  Save Revision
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
              <span>Ablation View: Why Pure Autonomous AI Failed Held-Out R12</span>
              {showAblation ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
            </button>
            {showAblation ? (
              <div className="mt-3 space-y-2 border-t border-slate-200 pt-3 text-xs text-slate-700">
                <p>
                  <strong>Autonomous Reader (Arm F):</strong> Abstained on R12 because Chapter 3 priority populations
                  were unstated in the input schema, leaving the <code className="font-mono">else</code> branch{" "}
                  <code className="font-mono">null</code>. Across 39 automatic repair calls, 0 rules changed
                  semantically.
                </p>
                <p>
                  <strong>Single-Prompt Baseline (Arm O):</strong> Flagged 104 of 712 households; 97 of 104 vanished
                  once <code className="font-mono">state_code</code> was supplied (defaulting to CA instead of MS), and
                  the remaining 7 were never adjudicated.
                </p>
              </div>
            ) : null}
          </div>

          {/* Context Defaults & Cryptographic Lock Controls */}
          <div className="rounded-lg border border-slate-300 bg-white p-5 shadow-sm">
            <h3 className="text-sm font-semibold text-slate-900">
              Confirm Jurisdiction Lock &amp; Approve Target
            </h3>
            <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label htmlFor="approve-state-code" className="block text-xs font-medium text-slate-700">
                  Locked <code className="font-mono">state_code</code>
                </label>
                <input
                  id="approve-state-code"
                  type="text"
                  maxLength={2}
                  disabled={isRunImmutable || busy}
                  value={stateCode}
                  onChange={(e) => {
                    setStateCode(e.target.value.toUpperCase());
                  }}
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 font-mono text-xs uppercase"
                />
              </div>
              <div>
                <label htmlFor="approve-reviewer-label" className="block text-xs font-medium text-slate-700">
                  Reviewer Label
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

            {approvalPreview ? (
              <div className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-3 text-xs">
                <p className="font-semibold text-slate-800">Server-Computed Approval Hash</p>
                <p className="mt-1 break-all font-mono text-[11px] text-slate-900">
                  {approvalPreview.approval_hash}
                </p>
                <p className="mt-1 text-[11px] text-slate-600">
                  Covers schema <code className="font-mono">{approvalPreview.target.schema_version}</code> ·
                  compilation <code className="font-mono">{approvalPreview.target.compilation_id.slice(0, 8)}</code> ·{" "}
                  {approvalPreview.target.clauses.length} clauses · {approvalPreview.target.open_questions.length} open
                  questions · state_code={String(approvalPreview.target.context_defaults.state_code)}
                </p>
              </div>
            ) : null}

            {!isRunImmutable ? (
              <div className="mt-4 space-y-2">
                {approvalBlockers.length > 0 ? (
                  <p className="rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950">
                    Approval is blocked because {approvalBlockers.join(" and ")}. Answer every open question, save the
                    resulting revision, then preview the approval hash.
                  </p>
                ) : null}
                <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={busy || hasUnsavedEdits || !stateValid || !approvalInputsReady}
                  onClick={() => void onPreviewApproval(compilation.id, normalizedState)}
                  className="rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                >
                  Preview Approval Hash
                </button>
                <button
                  type="button"
                  disabled={
                    busy ||
                    hasUnsavedEdits ||
                    !stateValid ||
                    !approvalPreview ||
                    !previewMatchesState ||
                    !approvalInputsReady ||
                    isLocked
                  }
                  onClick={() =>
                    approvalPreview &&
                    void onApprove(
                      compilation.id,
                      approvalPreview.approval_hash,
                      normalizedState,
                      reviewerLabel.trim() || "human_reviewer"
                    )
                  }
                  className="inline-flex items-center gap-1.5 rounded-md bg-emerald-700 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-emerald-800 disabled:opacity-50"
                >
                  <Lock className="h-3.5 w-3.5" aria-hidden="true" />
                  {isLocked ? "Approved & Locked" : "Approve & Lock Clauses"}
                </button>

                {lastLockedHash && !run.approved_hash && onTestStaleExecute ? (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void onTestStaleExecute(lastLockedHash)}
                    className="ml-auto rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-950 hover:bg-amber-100"
                  >
                    Verify Stale Hash Lock (409)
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
