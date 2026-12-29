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

export function friendlyRunStatus(status: RunStatus | string, approved = false): string {
  // The server keeps the status at AWAITING_APPROVAL until testing starts, even after approval is locked.
  if (status === "AWAITING_APPROVAL" && approved) return "Approved — ready to test";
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
    HUMAN_REVISION: "saved revision",
  };
  return labels[origin] ?? humanizeIdentifier(origin);
}

/**
 * Says who wrote a given revision, using only what the server recorded:
 * the revision's origin, its number, and whether the run loaded saved data.
 * The stored origin of a saved example's first revision is HUMAN_REVISION even though
 * an AI coding agent wrote it: the schema has no separate label for that.
 */
export function describeRevisionOrigin(
  origin: SourceOrigin | string,
  revision: number,
  fromSavedWalkthrough: boolean,
  matchesSuggestedRule = false
): string {
  if (origin === "HUMAN_REVISION") {
    if (fromSavedWalkthrough && revision <= 1) return "written by an AI coding agent during development";
    return matchesSuggestedRule
      ? "suggested rule written by an AI coding agent, accepted and saved by a person"
      : "edited and saved by a person";
  }
  if (origin === "LLM_DRAFT") {
    return fromSavedWalkthrough ? "saved model draft, recorded earlier" : "model draft";
  }
  return humanizeIdentifier(origin);
}

function countLabel(count: number, singular: string, pluralForm = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : pluralForm}`;
}

export interface DraftStepFacts {
  clauseCount: number;
  abstain: boolean;
  /** True when the server loaded saved walkthrough data instead of calling a model. */
  fromSavedWalkthrough: boolean;
  modelId: string | null;
  /** Origin of the drafted revision as stored by the server; null while unknown. */
  origin: SourceOrigin | string | null;
}

/** Heading and detail line for the drafting step of the live feed, derived from recorded provenance. */
export function describeDraftStep(facts: DraftStepFacts): { label: string; summary: string } {
  const clauses = countLabel(facts.clauseCount, "quoted clause");
  if (facts.fromSavedWalkthrough) {
    const label = "Load the saved rule clauses";
    if (facts.origin === "HUMAN_REVISION") {
      return {
        label,
        summary: `${clauses} loaded from a saved rule written by an AI coding agent during development · no model call was made in this run`,
      };
    }
    if (facts.origin === "LLM_DRAFT") {
      return {
        label,
        summary: `${clauses} loaded from a saved model draft recorded earlier · no model was called for this check`,
      };
    }
    return { label, summary: `${clauses} loaded from saved walkthrough data · no model was called for this check` };
  }
  const label = "Draft quoted rule clauses with the model";
  const model = facts.modelId ? `the model (${facts.modelId})` : "the model";
  if (facts.abstain) {
    return { label, summary: `${model} declined to draft a complete rule` };
  }
  return { label, summary: `${model} drafted ${clauses}` };
}

/** "1 hour", "5 minutes", "30 seconds" — rounded up so the wait is never understated. */
export function formatDuration(totalSeconds: number): string {
  const seconds = Math.max(1, Math.ceil(totalSeconds));
  if (seconds >= 3600) {
    const hours = Math.ceil(seconds / 3600);
    return countLabel(hours, "hour");
  }
  if (seconds >= 60) {
    const minutes = Math.ceil(seconds / 60);
    return countLabel(minutes, "minute");
  }
  return countLabel(seconds, "second");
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
export function friendlyApiError(code: string, serverMessage: string, retryAfterSeconds: number | null = null): string {
  const message = serverMessage?.trim() ?? "";
  if (code === "RATE_OR_QUEUE_LIMIT") {
    // The server states its real limit, e.g. "max 3 requests per 3600s". Never promise a shorter wait than that.
    const limit = /max (\d+) requests? per (\d+)\s*s\b/i.exec(message);
    if (limit) {
      const max = Number(limit[1]);
      const windowText = formatDuration(Number(limit[2]));
      const wait =
        retryAfterSeconds !== null
          ? `Try again in about ${formatDuration(retryAfterSeconds)}.`
          : `It can take up to ${windowText} before you can try again.`;
      return `This server lets one visitor do this at most ${max} ${max === 1 ? "time" : "times"} per ${windowText.replace(/^1 /, "")}, and that limit has been reached. ${wait} [${code}]`;
    }
    const wait = retryAfterSeconds !== null ? ` Try again in about ${formatDuration(retryAfterSeconds)}.` : "";
    return `The server refused this because a limit was reached.${message ? ` ${message}` : ""}${wait} [${code}]`;
  }
  if (code === "ENGINE_UNAVAILABLE") {
    const wait = formatDuration(retryAfterSeconds ?? 5);
    return `The benefit rules engine is still starting up. This usually takes 30 to 90 seconds after the server starts. Try again in ${wait}. [${code}]`;
  }
  const plain: Record<string, string> = {
    BODY_TOO_LARGE: "The request was too large for the server. Try a shorter rule text.",
    CONFLICT: "This action conflicts with the current state of the check — for example, the rule cannot be edited while tests are running.",
    IDEMPOTENCY_KEY_CONFLICT: "A duplicate of this action was already sent with different content. Refresh and try again.",
    MALFORMED_BODY: "The app sent a malformed request. This is a bug in the app, not something you did wrong.",
    MAX_QUEUED_JOBS_EXCEEDED: "Too many test runs are already waiting in line. Try again once one finishes.",
    MODEL_PROVIDER_ERROR: "The model provider failed while drafting. You can retry — nothing has been approved or tested yet.",
    NOT_FOUND: "The requested item no longer exists. It may have been reset or never created.",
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
