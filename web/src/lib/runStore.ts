import type { ApprovalTarget, RunCreateRequest, RunResponse } from "./types";

/**
 * Keeps track of which check the browser is looking at, so a refresh or a
 * reopened tab can load it again from the API. Only the run id (in the URL and
 * in localStorage) and the request this browser itself sent are kept here;
 * everything else is always re-read from the server.
 */

const RUN_PARAM = "run";
const LAST_RUN_KEY = "flipcheck:last-run-id";
const REQUESTS_KEY = "flipcheck:run-requests";
const PENDING_IDEMPOTENCY_KEY = "flipcheck:pending-run-idempotency";
const MAX_SAVED_REQUESTS = 5;

export interface PendingIdempotency {
  key: string;
  bodyHash: string;
}

function sessionStore(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.sessionStorage;
  } catch {
    return null;
  }
}

/** Reads the pending run-creation idempotency key and body hash (no rule text is stored here). */
export function readPendingIdempotency(): PendingIdempotency | null {
  try {
    const raw = sessionStore()?.getItem(PENDING_IDEMPOTENCY_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (
      typeof parsed === "object" &&
      parsed !== null &&
      typeof (parsed as PendingIdempotency).key === "string" &&
      (parsed as PendingIdempotency).key.length > 0 &&
      typeof (parsed as PendingIdempotency).bodyHash === "string" &&
      (parsed as PendingIdempotency).bodyHash.length > 0
    ) {
      return {
        key: (parsed as PendingIdempotency).key,
        bodyHash: (parsed as PendingIdempotency).bodyHash,
      };
    }
    return null;
  } catch {
    return null;
  }
}

/** Persists the pending run-creation idempotency key and body hash before sending. */
export function savePendingIdempotency(entry: PendingIdempotency): void {
  try {
    sessionStore()?.setItem(PENDING_IDEMPOTENCY_KEY, JSON.stringify({ key: entry.key, bodyHash: entry.bodyHash }));
  } catch {
    // Storage unavailable: caller continues with in-memory tracking.
  }
}

/** Clears the persisted pending idempotency key after run admission or pre-admission rejection. */
export function clearPendingIdempotency(): void {
  try {
    sessionStore()?.removeItem(PENDING_IDEMPOTENCY_KEY);
  } catch {
    // Storage unavailable: ignore.
  }
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isRunId(value: string | null | undefined): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

/** Raw `?run=` value from the address bar; may be malformed. Null when absent. */
export function readRunParam(): string | null {
  if (typeof window === "undefined") return null;
  try {
    const value = new URLSearchParams(window.location.search).get(RUN_PARAM);
    return value === null ? null : value.trim();
  } catch {
    return null;
  }
}

/** Puts the run id in the address bar (or removes it) without reloading the page. */
export function writeRunParam(runId: string | null): void {
  if (typeof window === "undefined") return;
  try {
    const url = new URL(window.location.href);
    if (runId) url.searchParams.set(RUN_PARAM, runId);
    else url.searchParams.delete(RUN_PARAM);
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  } catch {
    // The address bar is a convenience; the check itself is unaffected.
  }
}

function storage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

export function readLastRunId(): string | null {
  try {
    const value = storage()?.getItem(LAST_RUN_KEY) ?? null;
    return isRunId(value) ? value : null;
  } catch {
    return null;
  }
}

export function rememberLastRunId(runId: string | null): void {
  try {
    const store = storage();
    if (!store) return;
    if (runId) store.setItem(LAST_RUN_KEY, runId);
    else store.removeItem(LAST_RUN_KEY);
  } catch {
    // Private browsing or a full disk: the URL still carries the run id.
  }
}

interface SavedRequest {
  runId: string;
  request: RunCreateRequest;
}

function readSavedRequests(): SavedRequest[] {
  try {
    const raw = storage()?.getItem(REQUESTS_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is SavedRequest =>
        typeof entry === "object" &&
        entry !== null &&
        isRunId((entry as SavedRequest).runId) &&
        isRunCreateRequest((entry as SavedRequest).request)
    );
  } catch {
    return [];
  }
}

function isRunCreateRequest(value: unknown): value is RunCreateRequest {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Partial<RunCreateRequest>;
  return (
    typeof v.rule_text === "string" &&
    Array.isArray(v.sources) &&
    Array.isArray(v.input_fields) &&
    typeof v.output_variable === "object" &&
    v.output_variable !== null &&
    typeof v.output_variable.name === "string" &&
    typeof v.jurisdiction === "string" &&
    typeof v.period === "string"
  );
}

/** Remembers the request this browser sent for a run, for the short time before the server can echo it back. */
export function saveRunRequest(runId: string, request: RunCreateRequest): void {
  try {
    const store = storage();
    if (!store) return;
    const others = readSavedRequests().filter((entry) => entry.runId !== runId);
    const next = [{ runId, request }, ...others].slice(0, MAX_SAVED_REQUESTS);
    store.setItem(REQUESTS_KEY, JSON.stringify(next));
  } catch {
    // Optional convenience only.
  }
}

export function loadRunRequest(runId: string): RunCreateRequest | null {
  return readSavedRequests().find((entry) => entry.runId === runId)?.request ?? null;
}

/** Rebuilds the original request from what the server says would be (or was) approved. */
export function requestFromApprovalTarget(target: ApprovalTarget, run: RunResponse): RunCreateRequest {
  return {
    case_id: run.case_id,
    rule_text: target.rule_text,
    sources: target.sources,
    output_variable: target.output_variable,
    input_fields: target.input_fields,
    jurisdiction: target.jurisdiction,
    period: target.period,
    use_cached_preset: run.data_origin === "RECORDED_TRACE",
  };
}
