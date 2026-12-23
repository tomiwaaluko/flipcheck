"use client";

import React, { useMemo, useState } from "react";
import { AlertCircle, BookOpen, Check, Play, Plus, Search, Sparkles, Trash2 } from "lucide-react";
import { LIVE_ENGINE_VERSION, MAX_RULE_TEXT_BYTES } from "@/lib/config";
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
  submitting: boolean;
  submitError: string | null;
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
  submitting,
  submitError,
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
      setFormValidationError("Please enter official policy rule text.");
      return;
    }
    if (ruleTextBytes > MAX_RULE_TEXT_BYTES) {
      setFormValidationError(`Rule text exceeds the ${MAX_RULE_TEXT_BYTES.toLocaleString()} byte limit.`);
      return;
    }
    const jur = jurisdiction.trim().toUpperCase();
    if (!/^[A-Z]{2}$/.test(jur)) {
      setFormValidationError("Jurisdiction must be a two-letter state or federal code (e.g., MS, NJ, US).");
      return;
    }
    const per = period.trim();
    if (!/^(19|20)[0-9]{2}(-(0[1-9]|1[0-2]))?$/.test(per)) {
      setFormValidationError("Period must be YYYY or YYYY-MM (e.g., 2026-10 or 2023).");
      return;
    }
    for (let i = 0; i < sources.length; i++) {
      const s = sources[i];
      if (!s.citation.trim() || !s.text.trim()) {
        setFormValidationError(`Source #${i + 1} requires both a citation label and excerpt text.`);
        return;
      }
      if (!isHttpsUrl(s.url)) {
        setFormValidationError(`Source #${i + 1} URL must be a valid https:// citation link.`);
        return;
      }
      if (!/^\d{4}-\d{2}-\d{2}$/.test(s.accessed.trim())) {
        setFormValidationError(`Source #${i + 1} accessed date must be YYYY-MM-DD.`);
        return;
      }
    }
    if (!selectedOutputVar) {
      setFormValidationError("Please select a target output variable from the right-hand engine contract panel.");
      return;
    }
    if (selectedInputs.length === 0) {
      setFormValidationError("Please select at least one input field from the right-hand panel.");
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
              1. Choose a Policy Preset or Paste an Official Rule
            </h2>
            <p className="mt-0.5 text-xs text-slate-600">
              Flipcheck reads plain policy text, cites exact quotes, asks a human to confirm every threshold and
              undecided branch, and tests adjacent households against{" "}
              <code className="rounded bg-slate-100 px-1 py-0.5 font-mono">
                policyengine-us=={engineVars?.engine_version ?? LIVE_ENGINE_VERSION}
              </code>
              .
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
              Curated Presets ({presets.length})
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
              Custom Rule Form
            </button>
          </div>
        </div>
      </div>

      {submitError ? (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-900">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-700" aria-hidden="true" />
          <div>
            <p className="font-semibold">Could not create run</p>
            <p>{submitError}</p>
          </div>
        </div>
      ) : null}

      {mode === "presets" ? (
        <div className="space-y-4">
          {presetsLoading ? (
            <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-sm text-slate-600">
              Loading curated presets from <code className="font-mono">GET /presets</code>...
            </div>
          ) : presetsError ? (
            <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-xs text-red-900">
              <p className="font-semibold">Failed to load presets from API: {presetsError}</p>
              <div className="mt-3 flex gap-2">
                <button
                  type="button"
                  onClick={onRetryBootstrap}
                  className="rounded border border-red-300 bg-white px-3 py-1.5 font-medium text-red-800 hover:bg-red-100"
                >
                  Retry
                </button>
                <button
                  type="button"
                  onClick={() => setMode("custom")}
                  className="rounded bg-slate-900 px-3 py-1.5 font-medium text-white hover:bg-slate-800"
                >
                  Use Custom Rule Form
                </button>
              </div>
            </div>
          ) : presets.length === 0 ? (
            <div className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-700 shadow-sm">
              <p className="font-semibold text-slate-900">No recorded presets returned by the API yet</p>
              <p className="mt-1 text-xs text-slate-600">
                <code className="font-mono">GET /presets</code> returned an empty list (0 presets). Flipcheck never
                invents or hardcodes trace data—you can enter any official rule in the Custom Rule Form right now.
              </p>
              <button
                type="button"
                onClick={() => setMode("custom")}
                className="mt-4 inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-3.5 py-2 text-xs font-medium text-white hover:bg-blue-800"
              >
                Open Custom Rule Form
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
                      <span className="inline-flex items-center rounded bg-slate-100 px-2 py-0.5 font-mono text-xs font-semibold text-slate-800">
                        {preset.case_id}
                      </span>
                      <span className="text-xs font-medium text-slate-600">
                        {preset.request.jurisdiction} · Period {preset.request.period}
                      </span>
                    </div>
                    <h3 className="text-sm font-semibold text-slate-900">{preset.title}</h3>
                    <p className="text-xs text-slate-600">
                      Target variable:{" "}
                      <code className="rounded bg-slate-100 px-1 py-0.5 font-mono text-slate-800">
                        {preset.request.output_variable.name}
                      </code>{" "}
                      ({preset.request.output_variable.type}, {preset.request.output_variable.entity}) ·{" "}
                      {preset.request.input_fields.length} input fields
                    </p>
                    <p className="line-clamp-3 rounded border border-slate-100 bg-slate-50 p-2.5 text-xs text-slate-700">
                      {preset.request.rule_text}
                    </p>
                    {preset.disclosure ? (
                      <p className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] font-medium text-amber-950">
                        {preset.disclosure}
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
                      Recorded Tour (if cached · $0 LLM)
                    </button>
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() =>
                        void onStartRun({ ...preset.request, use_cached_preset: false }, "live")
                      }
                      className="inline-flex items-center gap-1.5 rounded-md bg-blue-700 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-800 disabled:opacity-50"
                    >
                      <Play className="h-3.5 w-3.5" aria-hidden="true" />
                      Draft Clauses Live
                    </button>
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => loadPresetIntoCustom(preset)}
                      className="ml-auto text-xs font-medium text-slate-600 underline underline-offset-2 hover:text-slate-900"
                    >
                      Customize
                    </button>
                  </div>
                </article>
              ))}
            </div>
          )}
        </div>
      ) : (
        <form onSubmit={handleCustomSubmit} className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          {/* Left Pane: Official Text, Sources, Jurisdiction & Period */}
          <div className="space-y-4 rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <h3 className="text-sm font-semibold text-slate-900">Left Pane · Official Rule &amp; Citations</h3>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label htmlFor="jurisdiction-input" className="block text-xs font-medium text-slate-700">
                  Jurisdiction (<code className="font-mono">state_code</code>)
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
              </div>
              <div>
                <label htmlFor="period-input" className="block text-xs font-medium text-slate-700">
                  Effective Period (<code className="font-mono">YYYY</code> or <code className="font-mono">YYYY-MM</code>)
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
                  Official Policy Rule Text
                </label>
                <span
                  className={`font-mono text-[11px] ${
                    ruleTextBytes > MAX_RULE_TEXT_BYTES ? "font-semibold text-red-700" : "text-slate-500"
                  }`}
                >
                  {ruleTextBytes.toLocaleString()} / {MAX_RULE_TEXT_BYTES.toLocaleString()} bytes
                </span>
              </div>
              <textarea
                id="rule-text-input"
                rows={7}
                value={ruleText}
                onChange={(e) => setRuleText(e.target.value)}
                placeholder="Paste the statutory or regulatory text to compile into quoted clauses..."
                className="mt-1 w-full rounded-md border border-slate-300 p-2.5 text-xs leading-relaxed text-slate-900"
              />
            </div>

            <div className="space-y-3 border-t border-slate-200 pt-3">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold text-slate-800">
                  Official Sources ({sources.length})
                </span>
                <button
                  type="button"
                  onClick={addSource}
                  className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  Add Source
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
                        Citation Label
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
                        Accessed Date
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
                      Official HTTPS URL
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
                        Must start with https:// (no spaces or credentials).
                      </p>
                    ) : null}
                  </div>
                  <div>
                    <div className="flex items-center justify-between">
                      <label htmlFor={`src-text-${idx}`} className="block text-[11px] font-medium text-slate-700">
                        Source Excerpt Text
                      </label>
                      {ruleText.trim() && !src.text.trim() ? (
                        <button
                          type="button"
                          onClick={() => updateSource(idx, { text: ruleText })}
                          className="text-[11px] font-medium text-blue-700 hover:underline"
                        >
                          Copy rule text here
                        </button>
                      ) : null}
                    </div>
                    <textarea
                      id={`src-text-${idx}`}
                      rows={3}
                      value={src.text}
                      onChange={(e) => updateSource(idx, { text: e.target.value })}
                      placeholder="Exact quoted source text for clause provenance checks..."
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
                <h3 className="text-sm font-semibold text-slate-900">
                  Right Pane · Engine Target Contract
                </h3>
                <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                  {engineVars ? `${engineVars.output_variables.length} vars` : "loading..."}
                </span>
              </div>

              {engineVarsError ? (
                <div className="rounded border border-red-200 bg-red-50 p-3 text-xs text-red-900">
                  <p>Could not load engine variables: {engineVarsError}</p>
                  <button
                    type="button"
                    onClick={onRetryBootstrap}
                    className="mt-1.5 rounded border border-red-300 bg-white px-2.5 py-1 font-medium text-red-800"
                  >
                    Retry
                  </button>
                </div>
              ) : null}

              {/* Output variable selector */}
              <div className="space-y-2">
                <label htmlFor="output-var-search" className="block text-xs font-medium text-slate-700">
                  Target Output Variable (<code className="font-mono">output_variable</code>)
                </label>
                {selectedOutputVar ? (
                  <div className="flex items-start justify-between gap-2 rounded-md border border-blue-200 bg-blue-50 p-2.5 text-xs">
                    <div>
                      <p className="font-mono font-semibold text-blue-950">{selectedOutputVar.name}</p>
                      <p className="text-blue-900">
                        {selectedOutputVar.entity} · {selectedOutputVar.type} — {selectedOutputVar.definition}
                      </p>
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
                        placeholder="Search output variables (e.g., ms_ccpp_income_eligible)..."
                        className="w-full rounded-md border border-slate-300 py-1.5 pl-8 pr-3 text-xs"
                      />
                    </div>
                    <div className="max-h-40 overflow-y-auto rounded-md border border-slate-200 divide-y divide-slate-100">
                      {engineVarsLoading ? (
                        <p className="p-3 text-xs text-slate-500">Loading engine variables...</p>
                      ) : filteredOutputs.length === 0 ? (
                        <p className="p-3 text-xs text-slate-500">No matching output variables.</p>
                      ) : (
                        filteredOutputs.map((v) => (
                          <button
                            key={v.name}
                            type="button"
                            onClick={() => setSelectedOutputVar(v)}
                            className="flex w-full items-start justify-between gap-2 px-3 py-2 text-left text-xs hover:bg-slate-50"
                          >
                            <div>
                              <span className="font-mono font-medium text-slate-900">{v.name}</span>
                              <p className="text-[11px] text-slate-600">{v.definition}</p>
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
                    Allowed Input Fields ({selectedInputs.length} selected)
                  </label>
                  {stateCodeSpec && !selectedInputNames.has("state_code") ? (
                    <button
                      type="button"
                      onClick={() => toggleInputField(stateCodeSpec)}
                      className="rounded border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-900 hover:bg-amber-100"
                    >
                      + Add state_code (recommended)
                    </button>
                  ) : null}
                </div>

                {!selectedInputNames.has("state_code") ? (
                  <p className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900">
                    Tip: In our held-out ablation, omitting <code className="font-mono">state_code</code> caused 97 of
                    104 false flags because the engine defaulted to California.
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
                        className="inline-flex items-center gap-1 rounded border border-slate-300 bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-800 hover:bg-red-50 hover:text-red-900"
                      >
                        {f.name}
                        <span className="text-slate-500">({f.unit || f.type})</span>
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
                    placeholder="Search input fields (e.g., ms_ccpp_countable_income, spm_unit_size)..."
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
                          <span className="font-mono font-medium">{f.name}</span>
                          <span className="ml-1.5 text-[11px] text-slate-500">
                            {f.entity} · {f.type} · {f.unit}
                          </span>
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
              <button
                type="submit"
                disabled={submitting}
                className="inline-flex w-full items-center justify-center gap-2 rounded-md bg-blue-700 px-4 py-2.5 text-sm font-semibold text-white shadow-sm hover:bg-blue-800 disabled:opacity-50"
              >
                <Sparkles className="h-4 w-4" aria-hidden="true" />
                {submitting ? "Creating Run & Compiling Clauses..." : "Draft Clauses"}
              </button>
            </div>
          </div>
        </form>
      )}
    </div>
  );
}
