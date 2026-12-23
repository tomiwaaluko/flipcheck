import type { ClauseType, DataOrigin, EngineJobStatus, RunStatus, SourceOrigin, StepStatus } from "./types";

const ACRONYMS = new Set([
  "aca",
  "agpl",
  "api",
  "ccpp",
  "cdcc",
  "eitc",
  "medicaid",
  "nj",
  "ms",
  "smi",
  "snap",
  "spm",
  "ssi",
  "tanf",
  "usd",
]);

/**
 * Human-readable fallback for an engine identifier when the engine did not
 * supply a plainer definition. Display-only; the exact identifier is still
 * shown elsewhere or exposed through the element title.
 */
export function humanizeIdentifier(identifier: string): string {
  const cleaned = identifier.trim().replace(/[_-]+/g, " ").replace(/\s+/g, " ");
  if (!cleaned) return "Unnamed field";
  return cleaned
    .split(" ")
    .map((word) => {
      const lower = word.toLowerCase();
      if (ACRONYMS.has(lower)) return lower.toUpperCase();
      if (/^[A-Z0-9]{2,}$/.test(word)) return word;
      return lower;
    })
    .join(" ");
}

export function friendlyFieldLabel(name: string, definition?: string | null): string {
  const description = definition?.trim();
  if (description) return description;
  if (name === "state_code") return "State or territory";
  return humanizeIdentifier(name);
}

export function friendlyEntityLabel(entity: string): string {
  const labels: Record<string, string> = {
    household: "household",
    person: "person",
    spm_unit: "SPM household unit",
    tax_unit: "tax unit",
    family: "family",
    marital_unit: "marital unit",
  };
  return labels[entity] ?? humanizeIdentifier(entity);
}

export function friendlyRunStatus(status: RunStatus | string): string {
  const labels: Record<string, string> = {
    DRAFTING: "Drafting clauses",
    AWAITING_APPROVAL: "Waiting for approval",
    QUEUED_ENGINE: "Queued for testing",
    RUNNING_ENGINE: "Testing households",
    COMPLETE: "Complete",
    FAILED: "Failed",
    HALTED_SPEND_CAP: "Stopped at spend cap",
  };
  return labels[status] ?? status;
}

export function friendlyJobStatus(status: EngineJobStatus | string): string {
  const labels: Record<string, string> = {
    QUEUED: "Queued",
    LEASED: "Running",
    COMPLETE: "Complete",
    FAILED: "Failed",
  };
  return labels[status] ?? status;
}

export function friendlyStepStatus(status: StepStatus | string): string {
  const labels: Record<string, string> = {
    PENDING: "Waiting",
    RUNNING: "Running",
    COMPLETE: "Done",
    FAILED: "Failed",
    SKIPPED: "Skipped",
  };
  return labels[status] ?? status;
}

export function friendlyDataOrigin(origin: DataOrigin | string): string {
  const labels: Record<string, string> = {
    LIVE_ENGINE: "Live engine result",
    SEEDED_HISTORICAL_CACHE: "Saved historical comparison",
    RECORDED_TRACE: "Recorded walkthrough",
  };
  return labels[origin] ?? humanizeIdentifier(origin);
}

export function friendlySourceOrigin(origin: SourceOrigin | string): string {
  const labels: Record<string, string> = {
    LLM_DRAFT: "model draft",
    HUMAN_REVISION: "person-reviewed revision",
  };
  return labels[origin] ?? humanizeIdentifier(origin);
}

export function friendlyClauseType(type: ClauseType | string): string {
  const labels: Record<string, string> = {
    condition: "condition",
    exception: "exception",
    threshold: "limit",
    calculation: "calculation",
    definition: "definition",
    exclusion: "exclusion",
    cross_reference: "cross-reference",
    effective_date: "effective date",
    output: "output",
  };
  return labels[type] ?? humanizeIdentifier(type);
}

/**
 * Maps API error codes to plain-language explanations a non-technical
 * reader can act on. The technical code is appended by the caller.
 */
export function friendlyApiError(code: string, serverMessage: string): string {
  const plain: Record<string, string> = {
    BODY_TOO_LARGE: "The request was too large for the server. Try a shorter rule text.",
    CONFLICT: "This action conflicts with the current state of the check — for example, the rule cannot be edited while tests are running.",
    ENGINE_UNAVAILABLE: "The benefit rules engine is not available right now. Try again in a moment.",
    IDEMPOTENCY_KEY_CONFLICT: "A duplicate of this action was already sent with different content. Refresh and try again.",
    MALFORMED_BODY: "The app sent a malformed request. This is a bug in the app, not something you did wrong.",
    MAX_QUEUED_JOBS_EXCEEDED: "Too many test runs are already waiting in line. Try again once one finishes.",
    MODEL_PROVIDER_ERROR: "The model provider failed while drafting. You can retry — nothing has been approved or tested yet.",
    NOT_FOUND: "The requested item no longer exists. It may have been reset or never created.",
    RATE_OR_QUEUE_LIMIT: "The server is busy. Wait a moment and try again.",
    SPEND_CAP_EXCEEDED: "The spend cap for this check was reached, so it stopped. No further money will be spent on it.",
    STALE_APPROVAL_HASH: "The approval fingerprint no longer matches the current rule. This is the safety lock working as designed: preview and approve the rule again before testing.",
    STALE_BASE_COMPILATION: "This revision was based on an older draft. Reload the latest revision and try again.",
    STALE_COMPILATION: "The rule draft changed since this action started. Preview the approval fingerprint again.",
    VALIDATION_ERROR: "The server rejected this input.",
  };
  const friendly = plain[code] ?? "Something went wrong.";
  // Keep the server's detail when it adds information beyond the friendly line.
  const detail = serverMessage && serverMessage.trim() && !friendly.includes(serverMessage.trim())
    ? ` ${serverMessage.trim()}`
    : "";
  return `${friendly}${detail} [${code}]`;
}
