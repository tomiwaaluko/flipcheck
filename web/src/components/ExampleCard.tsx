import React from "react";
import { ArrowRight, BookOpen, Info, ExternalLink } from "lucide-react";
import { LinkifiedText } from "@/components/LinkifiedText";
import { friendlyEntityLabel, friendlyFieldLabel } from "@/lib/copy";
import { safeHttpsHref } from "@/lib/safety";
import type { PresetResponse, RunCreateRequest } from "@/lib/types";

const historical = "Known, already-fixed defect. This is not an accuracy result.";

// Editorial summaries only. The request and disclosure always come from the preset.
const examples: Partial<Record<string, { state: string; title: string; question: string; caveat: string; outline: string }>> = {
  CA_MEDICAID_1619B: {
    state: "California",
    title: "Medicaid and SSI status",
    question: "Does section 1619(b) count as receiving SSI when the cash benefit is zero?",
    caveat: "NEEDS REVIEW demo. No bug claim or Flipcheck discovery.",
    outline: "M8 3 23 6 21 18 39 40 37 43 39 46 36 50 25 48 24 44 21 40 17 39 15 36 11 35 11 31 8 26 9 23 6 20 6 16 4 13 6 10Z",
  },
  R05: {
    state: "New Jersey",
    title: "Property tax credit",
    question: "How much credit should a household get for property tax paid?",
    caveat: historical,
    outline: "M22 3 37 9 35 16 32 19 33 23 36 22 37 28 34 36 29 42 26 50 25 44 15 40 12 36 14 32 23 24 19 20 19 17 15 14 19 10 18 8Z",
  },
  R12: {
    state: "Mississippi",
    title: "Child care income limit",
    question: "Does income just over the limit rule out child care assistance?",
    caveat: historical,
    outline: "M17 5 39 5 38 30 41 45 35 44 30 46 27 49 26 41 5 41 7 36 11 32 13 27 10 23 12 20 11 16 15 12 14 9Z",
  },
};

function getExample(caseId: string | null) {
  return caseId && Object.prototype.hasOwnProperty.call(examples, caseId) ? examples[caseId] : null;
}

export function exampleName(caseId: string | null) {
  const example = getExample(caseId);
  return example ? `${example.state} · ${example.title}` : null;
}

/** Keep the caveat in view even when the original, longer explanation is closed. */
export function ExampleDisclosure({ caseId, text }: { caseId: string | null; text: string }) {
  const example = getExample(caseId);
  // Short or unfamiliar disclosures fit inline without a second summary.
  if (!example || text.length < 240) return <p><LinkifiedText text={text} /></p>;

  return (
    <div className="disclosure-copy">
      <span>{example.caveat} {caseId === "CA_MEDICAID_1619B"
        ? "The gap was already reported upstream. An AI coding agent wrote the saved rule after testing."
        : "An AI coding agent wrote the suggested correction after testing."} No independent expert checked it.</span>
      <details>
        <summary>Full disclosure</summary>
        <p><LinkifiedText text={text} /></p>
      </details>
    </div>
  );
}

interface ExampleCardProps {
  preset: PresetResponse;
  submitting: boolean;
  onStartRun: (request: RunCreateRequest, mode: "tour" | "live") => Promise<void>;
  onEdit: (preset: PresetResponse) => void;
}

export function ExampleCard({ preset, submitting, onStartRun, onEdit }: ExampleCardProps) {
  const { case_id, request, disclosure } = preset;
  const example = getExample(case_id);
  const featured = case_id === "CA_MEDICAID_1619B";
  const target = request.output_variable;

  return (
    <article className={featured ? "example featured" : "example"} aria-labelledby={`example-${case_id}`}>
      <div className="example-meta">
        {example && (
          <svg viewBox="0 0 48 54" width="34" height="38" fill="currentColor" aria-hidden="true">
            <path d={example.outline} />
          </svg>
        )}
        <span>{example?.state ?? request.jurisdiction}</span>
        {featured && <span className="first-choice">Start here</span>}
      </div>
      <h3 id={`example-${case_id}`}>{example?.title ?? preset.title}</h3>
      <p className="example-question">
        {example?.question ?? friendlyFieldLabel(target.name, target.definition)}
      </p>
      <div className="example-context">
        {disclosure && (
          <>
            <div className="caveat">
              <Info size={16} aria-hidden="true" />
              <p>{example ? example.caveat : <LinkifiedText text={disclosure} />}</p>
            </div>
            {example && (
              <details>
                <summary>Full disclosure</summary>
                <p><LinkifiedText text={disclosure} /></p>
              </details>
            )}
          </>
        )}
        <details>
          <summary>Rule &amp; sources</summary>
          <p className="font-semibold">{preset.title}</p>
          <p className="whitespace-pre-wrap">{request.rule_text}</p>
          {request.sources.map((source, i) => {
            const href = safeHttpsHref(source.url);
            return (
              <p key={i}>
                {href ? (
                  <a href={href} target="_blank" rel="noopener noreferrer">
                    {source.citation} <ExternalLink className="inline" size={14} aria-hidden="true" />
                  </a>
                ) : source.citation}
              </p>
            );
          })}
          <details>
            <summary>Technical target details</summary>
            <p>Checks: {friendlyFieldLabel(target.name, target.definition)}</p>
            <p className="font-mono">
              {target.name} · {target.type} · {friendlyEntityLabel(target.entity)} · {request.input_fields.length} input fields
            </p>
          </details>
        </details>
      </div>
      <div className="example-actions">
        <button type="button" disabled={submitting} className="walkthrough"
          onClick={() => void onStartRun({ ...request, use_cached_preset: true }, "tour")}>
          {featured ? <ArrowRight aria-hidden="true" size={18} /> : <BookOpen aria-hidden="true" size={17} />}
          <span>View saved walkthrough <span className="font-normal">(no new model cost)</span></span>
        </button>
        <button type="button" disabled={submitting} className="live-action"
          onClick={() => void onStartRun({ ...request, use_cached_preset: false }, "live")}>
          Draft rule clauses live (calls paid model)
        </button>
        <div className="example-id">
          <span><code>{case_id}</code> · {request.period}</span>
          <button type="button" disabled={submitting} onClick={() => onEdit(preset)}>Edit a copy</button>
        </div>
      </div>
    </article>
  );
}
