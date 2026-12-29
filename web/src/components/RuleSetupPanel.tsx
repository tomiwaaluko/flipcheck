"use client";

import React, { useMemo, useState } from "react";
import { AlertCircle, BookOpen, Check, Loader2, Play, Plus, Search, Sparkles, Trash2 } from "lucide-react";
import { LinkifiedText } from "@/components/LinkifiedText";
import { isSupportedStateCode } from "@/lib/api";
import { LIVE_ENGINE_VERSION, MAX_RULE_TEXT_BYTES } from "@/lib/config";
import { friendlyEntityLabel, friendlyFieldLabel } from "@/lib/copy";
import { isHttpsUrl, utf8ByteLength } from "@/lib/safety";
import type {
  EngineVariablesResponse,
  InputFieldSpec,
  OutputVariableSpec,
  PresetResponse,
  RunCreateRequest,
  SourceExcerpt,
} from "@/lib/types";

interface RuleSetupPanelProps {
  presets: PresetResponse[];
  presetsLoading: boolean;
  presetsError: string | null;
  engineVars: EngineVariablesResponse | null;
  engineVarsLoading: boolean;
  engineVarsError: string | null;
  /** True while the rules engine is still warming up and the list is being asked for again automatically. */
  engineStarting?: boolean;
  submitting: boolean;
  submitError: string | null;
  cachedMissOffer?: RunCreateRequest | null;
  onStartLiveAfterMiss?: () => Promise<void>;
  newSubmissionOffer?: RunCreateRequest | null;
  onStartNewPaidSubmission?: () => Promise<void>;
  onRetryBootstrap: () => void;
  onStartRun: (request: RunCreateRequest, mode: "tour" | "live") => Promise<void>;
}

function todayIsoDate(): string {
  return new Date().toISOString().slice(0, 10);
}

export function RuleSetupPanel({
  presets,
  presetsLoading,
  presetsError,
  engineVars,
  engineVarsLoading,
  engineVarsError,
  engineStarting = false,
  submitting,
  submitError,
  cachedMissOffer = null,
  onStartLiveAfterMiss,
  newSubmissionOffer = null,
  onStartNewPaidSubmission,
  onRetryBootstrap,
  onStartRun,
}: RuleSetupPanelProps) {
  const [mode, setMode] = useState<"presets" | "custom">("presets");

  // Custom rule state
  const [ruleText, setRuleText] = useState("");
  const [jurisdiction, setJurisdiction] = useState("MS");
  const [period, setPeriod] = useState("2026-10");
  const [sources, setSources] = useState<SourceExcerpt[]>([
    {
      citation: "",
      url: "https://",
      accessed: todayIsoDate(),
      text: "",
    },
  ]);

  const [selectedOutputVar, setSelectedOutputVar] = useState<OutputVariableSpec | null>(null);
  const [selectedInputs, setSelectedInputs] = useState<InputFieldSpec[]>([]);
  const [outputQuery, setOutputQuery] = useState("");
  const [inputQuery, setInputQuery] = useState("");
  const [formValidationError, setFormValidationError] = useState<string | null>(null);

  const ruleTextBytes = useMemo(() => utf8ByteLength(ruleText), [ruleText]);

  const filteredOutputs = useMemo(() => {
    const all = engineVars?.output_variables ?? [];
    const q = outputQuery.trim().toLowerCase();
    const list = q
      ? all.filter(
          (v) =>
            v.name.toLowerCase().includes(q) ||
            v.definition.toLowerCase().includes(q) ||
            v.entity.toLowerCase().includes(q)
        )
      : all;
    return list.slice(0, 50);
  }, [engineVars, outputQuery]);

  const selectedInputNames = useMemo(() => new Set(selectedInputs.map((f) => f.name)), [selectedInputs]);

  const filteredInputs = useMemo(() => {
    const all = engineVars?.input_fields ?? [];
    const q = inputQuery.trim().toLowerCase();
    const list = q
      ? all.filter(
          (f) =>
            f.name.toLowerCase().includes(q) ||
            f.definition.toLowerCase().includes(q) ||
            f.entity.toLowerCase().includes(q)
        )
      : all;
    return list.slice(0, 40);
  }, [engineVars, inputQuery]);

  const stateCodeSpec = useMemo(
    () => (engineVars?.input_fields ?? []).find((f) => f.name === "state_code") ?? null,
    [engineVars]
  );

  function loadPresetIntoCustom(preset: PresetResponse) {
    setRuleText(preset.request.rule_text);
    setJurisdiction(preset.request.jurisdiction);
    setPeriod(preset.request.period);
    setSources(preset.request.sources.map((s) => ({ ...s })));
    setSelectedOutputVar(preset.request.output_variable);
    setSelectedInputs(preset.request.input_fields.map((f) => ({ ...f })));
    setFormValidationError(null);
    setMode("custom");
  }

  function addSource() {
    setSources((prev) => [
      ...prev,
      { citation: "", url: "https://", accessed: todayIsoDate(), text: "" },
    ]);
  }

  function updateSource(index: number, patch: Partial<SourceExcerpt>) {
    setSources((prev) => prev.map((s, idx) => (idx === index ? { ...s, ...patch } : s)));
  }

  function removeSource(index: number) {
    setSources((prev) => (prev.length > 1 ? prev.filter((_, idx) => idx !== index) : prev));
  }

  function toggleInputField(spec: InputFieldSpec) {
    setSelectedInputs((prev) =>
      prev.some((f) => f.name === spec.name) ? prev.filter((f) => f.name !== spec.name) : [...prev, spec]
    );
  }

  async function handleCustomSubmit(e: React.FormEvent) {
    e.preventDefault();
    setFormValidationError(null);

    const trimmedRule = ruleText.trim();
    if (!trimmedRule) {
      setFormValidationError("Paste the exact official rule text first.");
      return;
    }
    if (ruleTextBytes > MAX_RULE_TEXT_BYTES) {
      setFormValidationError(`Rule text exceeds the ${MAX_RULE_TEXT_BYTES.toLocaleString()} byte limit.`);
      return;
    }
    const jur = jurisdiction.trim().toUpperCase();
    if (!/^[A-Z]{2}$/.test(jur) || (jur !== "US" && !isSupportedStateCode(jur))) {
      setFormValidationError(
        `Unsupported code "${jur || ""}". Enter a supported state, DC, territory, or armed-forces code, or US for a federal rule. [STATE_INVALID]`
      );
      return;
    }
    const per = period.trim();
    if (!/^(19|20)[0-9]{2}(-(0[1-9]|1[0-2]))?$/.test(per)) {
      setFormValidationError("Enter the effective period as YYYY or YYYY-MM, such as 2026-10 or 2023.");
      return;
    }
    for (let i = 0; i < sources.length; i++) {
      const s = sources[i];
      if (!s.citation.trim() || !s.text.trim()) {
        setFormValidationError(`Source #${i + 1} needs both a source name and exact excerpt text.`);
        return;
      }
      if (!isHttpsUrl(s.url)) {
        setFormValidationError(`Source #${i + 1} needs a valid https:// link.`);
        return;
      }
      if (!/^\d{4}-\d{2}-\d{2}$/.test(s.accessed.trim())) {
        setFormValidationError(`Source #${i + 1} needs the date you checked it, in YYYY-MM-DD format.`);
        return;
      }
    }
    if (!selectedOutputVar) {
      setFormValidationError("Choose the benefit or tax answer you want to test.");
      return;
    }
    if (selectedInputs.length === 0) {
      setFormValidationError("Choose at least one household fact Flipcheck may use.");
      return;
    }
    const seenInputNames = new Set<string>();
    for (const f of selectedInputs) {
      if (seenInputNames.has(f.name)) {
        setFormValidationError(
          `Duplicate input field "${f.name}". Each household fact may only be declared once. [DUPLICATE_FIELD]`
        );
        return;
      }
      seenInputNames.add(f.name);
    }
    if (!seenInputNames.has("state_code")) {
      setFormValidationError(
        "Custom rules must include state_code in the household facts Flipcheck may use so every test row carries a supported evaluation state. [STATE_REQUIRED]"
      );
      return;
    }
    if (seenInputNames.has(selectedOutputVar.name)) {
      setFormValidationError(
        `The output variable "${selectedOutputVar.name}" cannot also be listed as an input field. Remove it from household facts. [OUTPUT_IS_INPUT]`
      );
      return;
    }

    const req: RunCreateRequest = {
      case_id: null,
      rule_text: trimmedRule,
      sources: sources.map((s) => ({
        citation: s.citation.trim(),
        url: s.url.trim(),
        accessed: s.accessed.trim(),
        text: s.text.trim(),
      })),
      output_variable: selectedOutputVar,
      input_fields: selectedInputs,
      jurisdiction: jur,
      period: per,
      use_cached_preset: false,
    };
    await onStartRun(req, "live");
  }

  return (
    <div className="space-y-4">
      <div className="rounded-lg border border-slate-200 bg-white p-4 shadow-sm">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-900">
              1. Start with an example, or paste an official rule
            </h2>
            <p className="mt-1 max-w-3xl text-xs leading-relaxed text-slate-600">
              Benefit and tax rules can change a household&rsquo;s answer at a single dollar or fact. Flipcheck reads
              the official text, shows where every number came from, asks a person to approve unclear parts, and then
              tests households just above and below each cutoff in PolicyEngine{" "}
              <span className="font-mono text-[11px] text-slate-500">
                {engineVars?.engine_version ?? LIVE_ENGINE_VERSION}
              </span>
              . A mismatch means <strong>NEEDS REVIEW</strong>; it is not proof of a bug.
            </p>
            <p className="mt-1.5 text-xs font-medium text-slate-800">
              First step: choose an example below. If none are available, open “Paste a rule” and enter an official
              rule with its HTTPS source.
            </p>
          </div>
          <div role="tablist" aria-label="Rule input mode" className="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "presets"}
              onClick={() => setMode("presets")}
              className={`rounded px-3 py-1.5 text-xs font-medium transition ${
                mode === "presets" ? "bg-white text-slate-900 shadow-sm" : "text-slate-600 hover:text-slate-900"
              }`}
            >
              Example rules ({presets.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "custom"}
              onClick={() => setMode("custom")}
              className={`rounded px-3 py-1.5 text-xs font-medium transition ${
                mode === "custom" ? "bg-white text-slate-900 shadow-sm" : "text-slate-600 hover:text-slate-900"
              }`}
            >
              Paste a rule
            </button>
          </div>
        </div>
      </div>

      {submitError ? (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-900">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
          <div className="space-y-2">
            <div>
              <p className="font-semibold">Could not start the check</p>
              <p>{submitError}</p>
            </div>
            {cachedMissOffer && onStartLiveAfterMiss ? (
              <button
                type="button"
                disabled={submitting}
                onClick={() => void onStartLiveAfterMiss()}
                className="inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-800 disabled:opacity-50"
              >
                <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                Start live draft (calls paid model)
              </button>
            ) : null}
            {newSubmissionOffer && onStartNewPaidSubmission ? (
              <button
                type="button"
                disabled={submitting}
                onClick={() => void onStartNewPaidSubmission()}
                className="inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-800 disabled:opacity-50"
              >
                <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                Start new submission (new paid model call)
              </button>
            ) : null}
          </div>
        </div>
      ) : null}

      {mode === "presets" ? (
        <div className="space-y-4">
          {presetsLoading ? (
            <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-sm text-slate-600">
              Loading example rules…
            </div>
          ) : presetsError ? (
            <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-xs text-red-900">
              <p className="font-semibold">The example rules could not be loaded.</p>
              <details className="mt-1 text-red-800">
                <summary className="cursor-pointer font-medium">Technical detail</summary>
                <p className="mt-1 font-mono">{presetsError}</p>
              </details>
              <div className="mt-3 flex gap-2">
                <button
                  type="button"
                  onClick={onRetryBootstrap}
                  className="rounded border border-red-300 bg-white px-3 py-1.5 font-medium text-red-800 hover:bg-red-100"
                >
                  Try again
                </button>
                <button
                  type="button"
                  onClick={() => setMode("custom")}
                  className="rounded bg-slate-900 px-3 py-1.5 font-medium text-white hover:bg-slate-800"
                >
                  Paste a rule instead
                </button>
              </div>
            </div>
          ) : presets.length === 0 ? (
            <div className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-700 shadow-sm">
              <p className="font-semibold text-slate-900">No example rules are available yet</p>
              <p className="mt-1 text-xs text-slate-600">
                Flipcheck does not invent examples or hide an empty response. You can still paste any official rule
                text and its source link right now.
              </p>
              <button
                type="button"
                onClick={() => setMode("custom")}
                className="mt-4 inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-3.5 py-2 text-xs font-medium text-white hover:bg-blue-800"
              >
                Paste an official rule
              </button>
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              {presets.map((preset) => (
                <article
                  key={preset.case_id}
                  className="flex flex-col justify-between rounded-lg border border-slate-200 bg-white p-5 shadow-sm"
                >
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="inline-flex items-center rounded bg-slate-100 px-2 py-0.5 text-xs font-semibold text-slate-800">
                        Example <span className="ml-1 font-mono">{preset.case_id}</span>
                      </span>
                      <span className="text-xs font-medium text-slate-600">
                        {preset.request.jurisdiction} · effective {preset.request.period}
                      </span>
                    </div>
                    <h3 className="text-sm font-semibold text-slate-900">
                      {preset.title.replace(/^[A-Z]\d+:\s*/, "")}
                    </h3>
                    <div className="text-xs text-slate-600">
                      <p>
                        Checks:{" "}
                        <span className="font-medium text-slate-800">
                          {friendlyFieldLabel(
                            preset.request.output_variable.name,
                            preset.request.output_variable.definition
                          )}
                        </span>
                      </p>
                      <details className="mt-0.5">
                        <summary className="cursor-pointer text-[11px] font-medium text-slate-500">
                          Technical target details
                        </summary>
                        <p className="mt-1 font-mono text-[11px] text-slate-600">
                          {preset.request.output_variable.name} · {preset.request.output_variable.type} ·{" "}
                          {friendlyEntityLabel(preset.request.output_variable.entity)} ·{" "}
                          {preset.request.input_fields.length} input fields
                        </p>
                      </details>
                    </div>
                    <p className="line-clamp-3 rounded border border-slate-100 bg-slate-50 p-2.5 text-xs text-slate-700">
                      {preset.request.rule_text}
                    </p>
                    {preset.disclosure ? (
                      <p className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] font-medium text-amber-950 [overflow-wrap:anywhere]">
                        <LinkifiedText text={preset.disclosure} />
                      </p>
                    ) : null}
                  </div>

                  <div className="mt-4 flex flex-wrap gap-2 border-t border-slate-100 pt-3">
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() =>
                        void onStartRun({ ...preset.request, use_cached_preset: true }, "tour")
                      }
                      className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                    >
                      <BookOpen className="h-3.5 w-3.5 text-sky-700" aria-hidden="true" />
                      View saved walkthrough (no new model cost)
                    </button>
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() =>
                        void onStartRun({ ...preset.request, use_cached_preset: false }, "live")
                      }
                      className="inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-800 disabled:opacity-50"
                    >
                      <Play className="h-3.5 w-3.5" aria-hidden="true" />
                      Draft rule clauses live (calls paid model)
                    </button>
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => loadPresetIntoCustom(preset)}
                      className="ml-auto text-xs font-medium text-slate-600 underline underline-offset-2 hover:text-slate-900"
                    >
                      Edit a copy
                    </button>
                  </div>
                </article>
              ))}
            </div>
          )}
        </div>
      ) : (
        <form noValidate onSubmit={handleCustomSubmit} className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          {/* Left Pane: Official Text, Sources, Jurisdiction & Period */}
          <div className="space-y-4 rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div>
              <h3 className="text-sm font-semibold text-slate-900">Official rule and proof of source</h3>
              <p className="mt-0.5 text-xs text-slate-600">
                Paste the exact legal or policy text and link to the official page it came from.
              </p>
              <p className="mt-2 rounded border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] font-medium text-amber-950">
                Public text and synthetic facts only. Do not submit private, personal, or regulated household data.
              </p>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label htmlFor="jurisdiction-input" className="block text-xs font-medium text-slate-700">
                  Rule jurisdiction <span className="font-mono text-[10px] text-slate-500">(jurisdiction)</span>
                </label>
                <input
                  id="jurisdiction-input"
                  type="text"
                  maxLength={2}
                  value={jurisdiction}
                  onChange={(e) => setJurisdiction(e.target.value.toUpperCase())}
                  placeholder="MS"
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 font-mono text-sm text-slate-900 uppercase"
                />
                {jurisdiction.trim().toUpperCase() === "US" ? (
                  <p className="mt-1 text-[11px] text-slate-600">
                    Federal rule (US): pick a specific supported evaluation state (such as CA, MS, or NJ) in step 3
                    before approval.
                  </p>
                ) : null}
              </div>
              <div>
                <label htmlFor="period-input" className="block text-xs font-medium text-slate-700">
                  Rule effective period <span className="text-[10px] text-slate-500">(YYYY or YYYY-MM)</span>
                </label>
                <input
                  id="period-input"
                  type="text"
                  value={period}
                  onChange={(e) => setPeriod(e.target.value)}
                  placeholder="2026-10"
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 font-mono text-sm text-slate-900"
                />
              </div>
            </div>

            <div>
              <div className="flex items-center justify-between">
                <label htmlFor="rule-text-input" className="block text-xs font-medium text-slate-700">
                  Exact official rule text
                </label>
                <span
                  className={`font-mono text-[11px] ${
                    ruleTextBytes > MAX_RULE_TEXT_BYTES ? "font-semibold text-red-700" : "text-slate-500"
                  }`}
                >
                  size {ruleTextBytes.toLocaleString()} / {MAX_RULE_TEXT_BYTES.toLocaleString()} bytes
                </span>
              </div>
              <textarea
                id="rule-text-input"
                rows={7}
                value={ruleText}
                onChange={(e) => setRuleText(e.target.value)}
                placeholder="Paste the exact statute, regulation, or official manual text here…"
                className="mt-1 w-full rounded-md border border-slate-300 p-2.5 text-xs leading-relaxed text-slate-900"
              />
            </div>

            <div className="space-y-3 border-t border-slate-200 pt-3">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold text-slate-800">
                  Where this text came from ({sources.length})
                </span>
                <button
                  type="button"
                  onClick={addSource}
                  className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  Add another source
                </button>
              </div>

              {sources.map((src, idx) => (
                <div key={idx} className="space-y-2 rounded-md border border-slate-200 bg-slate-50 p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-slate-700">Source #{idx + 1}</span>
                    {sources.length > 1 ? (
                      <button
                        type="button"
                        onClick={() => removeSource(idx)}
                        aria-label={`Remove source ${idx + 1}`}
                        className="text-xs text-red-700 hover:text-red-900"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    ) : null}
                  </div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <div>
                      <label htmlFor={`src-citation-${idx}`} className="block text-[11px] font-medium text-slate-700">
                        Name of official source
                      </label>
                      <input
                        id={`src-citation-${idx}`}
                        type="text"
                        value={src.citation}
                        onChange={(e) => updateSource(idx, { citation: e.target.value })}
                        placeholder="e.g., MS CCPP Policy Manual, rule 5.1(2)"
                        className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2.5 py-1 text-xs"
                      />
                    </div>
                    <div>
                      <label htmlFor={`src-accessed-${idx}`} className="block text-[11px] font-medium text-slate-700">
                        Date you checked it
                      </label>
                      <input
                        id={`src-accessed-${idx}`}
                        type="text"
                        value={src.accessed}
                        onChange={(e) => updateSource(idx, { accessed: e.target.value })}
                        placeholder="2026-12-22"
                        className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2.5 py-1 font-mono text-xs"
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor={`src-url-${idx}`} className="block text-[11px] font-medium text-slate-700">
                      Official web link (HTTPS only)
                    </label>
                    <input
                      id={`src-url-${idx}`}
                      type="url"
                      value={src.url}
                      onChange={(e) => updateSource(idx, { url: e.target.value })}
                      placeholder="https://..."
                      className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2.5 py-1 font-mono text-xs"
                    />
                    {src.url && src.url !== "https://" && !isHttpsUrl(src.url) ? (
                      <p className="mt-0.5 text-[11px] text-amber-800">
                        Use a secure https:// link with no spaces or sign-in credentials.
                      </p>
                    ) : null}
                  </div>
                  <div>
                    <div className="flex items-center justify-between">
                      <label htmlFor={`src-text-${idx}`} className="block text-[11px] font-medium text-slate-700">
                        Exact excerpt from that source
                      </label>
                      {ruleText.trim() && !src.text.trim() ? (
                        <button
                          type="button"
                          onClick={() => updateSource(idx, { text: ruleText })}
                          className="text-[11px] font-medium text-blue-700 hover:underline"
                        >
                          Copy the rule text here
                        </button>
                      ) : null}
                    </div>
                    <textarea
                      id={`src-text-${idx}`}
                      rows={3}
                      value={src.text}
                      onChange={(e) => updateSource(idx, { text: e.target.value })}
                      placeholder="Paste the exact quoted passage so Flipcheck can prove where each clause came from…"
                      className="mt-0.5 w-full rounded border border-slate-300 bg-white p-2 text-xs"
                    />
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Right Pane: Engine Target Output Variable & Input Fields */}
          <div className="flex flex-col justify-between space-y-4 rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="text-sm font-semibold text-slate-900">Choose what Flipcheck should test</h3>
                  <p className="mt-0.5 text-xs text-slate-600">
                    Pick the benefit or tax answer to check, then choose the household facts Flipcheck may vary.
                  </p>
                </div>
                <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                  {engineVars
                    ? `${engineVars.output_variables.length} choices`
                    : engineStarting
                      ? "engine starting…"
                      : engineVarsError
                        ? "not loaded"
                        : "loading…"}
                </span>
              </div>

              {engineStarting && !engineVars ? (
                <div
                  role="status"
                  className="flex items-start gap-2 rounded border border-blue-200 bg-blue-50 p-3 text-xs text-blue-950"
                >
                  <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-blue-700" aria-hidden="true" />
                  <div>
                    <p className="font-semibold">The rules engine is starting</p>
                    <p className="mt-0.5">
                      This takes about half a minute after the server starts. The lists below fill in by
                      themselves as soon as it is ready — there is no need to reload the page. The example rules
                      already work.
                    </p>
                  </div>
                </div>
              ) : null}

              {engineVarsError && !engineStarting ? (
                <div className="rounded border border-red-200 bg-red-50 p-3 text-xs text-red-900">
                  <p>The list of testable answers and household facts could not be loaded.</p>
                  <details className="mt-1 text-red-800">
                    <summary className="cursor-pointer font-medium">Technical detail</summary>
                    <p className="mt-1 font-mono">{engineVarsError}</p>
                  </details>
                  <button
                    type="button"
                    onClick={onRetryBootstrap}
                    className="mt-1.5 rounded border border-red-300 bg-white px-2.5 py-1 font-medium text-red-800"
                  >
                    Try again
                  </button>
                </div>
              ) : null}

              {/* Output variable selector */}
              <div className="space-y-2">
                <label htmlFor="output-var-search" className="block text-xs font-medium text-slate-700">
                  Benefit or tax answer to test <span className="font-mono text-[10px] text-slate-500">(output_variable)</span>
                </label>
                {selectedOutputVar ? (
                  <div className="flex items-start justify-between gap-2 rounded-md border border-blue-200 bg-blue-50 p-2.5 text-xs">
                    <div>
                      <p className="font-semibold text-blue-950">
                        {friendlyFieldLabel(selectedOutputVar.name, selectedOutputVar.definition)}
                      </p>
                      <p className="text-blue-900">
                        {friendlyEntityLabel(selectedOutputVar.entity)} · {selectedOutputVar.type}
                      </p>
                      <p className="mt-0.5 font-mono text-[11px] text-blue-800">{selectedOutputVar.name}</p>
                    </div>
                    <button
                      type="button"
                      onClick={() => setSelectedOutputVar(null)}
                      className="text-xs font-medium text-blue-800 underline"
                    >
                      Change
                    </button>
                  </div>
                ) : (
                  <>
                    <div className="relative">
                      <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400" />
                      <input
                        id="output-var-search"
                        type="text"
                        value={outputQuery}
                        onChange={(e) => setOutputQuery(e.target.value)}
                        placeholder="Search by plain name or technical variable…"
                        className="w-full rounded-md border border-slate-300 py-1.5 pl-8 pr-3 text-xs"
                      />
                    </div>
                    <div className="max-h-40 overflow-y-auto rounded-md border border-slate-200 divide-y divide-slate-100">
                      {engineStarting && !engineVars ? (
                        <p className="p-3 text-xs text-slate-500">Waiting for the rules engine to start…</p>
                      ) : engineVarsLoading ? (
                        <p className="p-3 text-xs text-slate-500">Loading testable answers…</p>
                      ) : filteredOutputs.length === 0 ? (
                        <p className="p-3 text-xs text-slate-500">No matching answers.</p>
                      ) : (
                        filteredOutputs.map((v) => (
                          <button
                            key={v.name}
                            type="button"
                            onClick={() => setSelectedOutputVar(v)}
                            className="flex w-full items-start justify-between gap-2 px-3 py-2 text-left text-xs hover:bg-slate-50"
                          >
                            <div>
                              <span className="font-medium text-slate-900">{friendlyFieldLabel(v.name, v.definition)}</span>
                              <p className="font-mono text-[10px] text-slate-500">{v.name}</p>
                            </div>
                            <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-700">
                              {v.type}
                            </span>
                          </button>
                        ))
                      )}
                    </div>
                  </>
                )}
              </div>

              {/* Input fields selector */}
              <div className="space-y-2 border-t border-slate-200 pt-3">
                <div className="flex items-center justify-between">
                  <label htmlFor="input-field-search" className="block text-xs font-medium text-slate-700">
                    Household facts Flipcheck may use ({selectedInputs.length} selected)
                  </label>
                  {stateCodeSpec && !selectedInputNames.has("state_code") ? (
                    <button
                      type="button"
                      onClick={() => toggleInputField(stateCodeSpec)}
                      className="rounded border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-900 hover:bg-amber-100"
                    >
                      + Add state or territory (recommended)
                    </button>
                  ) : null}
                </div>

                {!selectedInputNames.has("state_code") ? (
                  <p className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900">
                    Required: include <code className="font-mono">state_code</code> so every generated test household
                    carries a supported evaluation state (STATE_REQUIRED).
                  </p>
                ) : null}

                {selectedInputs.length > 0 ? (
                  <div className="flex flex-wrap gap-1.5">
                    {selectedInputs.map((f) => (
                      <button
                        key={f.name}
                        type="button"
                        onClick={() => toggleInputField(f)}
                        title="Click to remove"
                        className="inline-flex items-center gap-1 rounded border border-slate-300 bg-slate-100 px-2 py-0.5 text-[11px] text-slate-800 hover:bg-red-50 hover:text-red-900"
                      >
                        <span className="font-medium">{friendlyFieldLabel(f.name, f.definition)}</span>
                        <span className="font-mono text-[10px] text-slate-500">{f.name}</span>
                        <span aria-hidden="true">×</span>
                      </button>
                    ))}
                  </div>
                ) : null}

                <div className="relative">
                  <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400" />
                  <input
                    id="input-field-search"
                    type="text"
                    value={inputQuery}
                    onChange={(e) => setInputQuery(e.target.value)}
                    placeholder="Search household facts by plain or technical name…"
                    className="w-full rounded-md border border-slate-300 py-1.5 pl-8 pr-3 text-xs"
                  />
                </div>
                <div className="max-h-44 overflow-y-auto rounded-md border border-slate-200 divide-y divide-slate-100">
                  {filteredInputs.map((f) => {
                    const checked = selectedInputNames.has(f.name);
                    return (
                      <button
                        key={f.name}
                        type="button"
                        onClick={() => toggleInputField(f)}
                        className={`flex w-full items-center justify-between gap-2 px-3 py-1.5 text-left text-xs ${
                          checked ? "bg-blue-50 text-blue-950" : "hover:bg-slate-50"
                        }`}
                      >
                        <div className="min-w-0">
                          <span className="font-medium">{friendlyFieldLabel(f.name, f.definition)}</span>
                          <span className="ml-1.5 text-[11px] text-slate-500">
                            {friendlyEntityLabel(f.entity)} · {f.type} · {f.unit}
                          </span>
                          <span className="block font-mono text-[10px] text-slate-500">{f.name}</span>
                        </div>
                        {checked ? <Check className="h-3.5 w-3.5 shrink-0 text-blue-700" /> : null}
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>

            <div className="space-y-2 border-t border-slate-200 pt-4">
              {formValidationError ? (
                <p role="alert" className="rounded border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900">
                  {formValidationError}
                </p>
              ) : null}
              <p className="text-center text-[11px] text-slate-600">
                Submits a live request to a paid model (subject to the run spend cap).
              </p>
              <button
                type="submit"
                disabled={submitting}
                className="inline-flex w-full items-center justify-center gap-2 rounded-md bg-blue-700 px-4 py-2.5 text-sm font-semibold text-white shadow-sm hover:bg-blue-800 disabled:opacity-50"
              >
                <Sparkles className="h-4 w-4" aria-hidden="true" />
                {submitting ? "Drafting quoted rule clauses…" : "Draft rule clauses (calls paid model)"}
              </button>
            </div>
          </div>
        </form>
      )}
    </div>
  );
}
