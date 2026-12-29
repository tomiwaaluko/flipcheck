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
const MAX_PENDING_IDEMPOTENCY = 10;
const PENDING_IDEMPOTENCY_TTL_MS = 24 * 60 * 60 * 1000;

/** Sortable form of the server's UTC timestamps, which omit the fraction when it is zero. */
function sortableTimestamp(value: string): string {
  return value.replace(/(?:\.(\d+))?Z$/, (_match, fraction: string = "") => `.${fraction.padEnd(6, "0")}Z`);
}

/**
 * Decides whether a run snapshot may replace the one on screen. `updated_at` alone is not safe:
 * Postgres NOW() is the transaction start, so a later commit can carry an earlier time. A read
 * that started after the last accepted answer arrived is therefore always newer. Only reads
 * that overlapped are compared, by `updated_at` and then by the order they were sent.
 */
export class RunSnapshotOrder {
  private clock = 0;
  private last: { ticket: number; acceptedAt: number; updatedAt: string } | null = null;

  /** Call right before sending the request. */
  begin(): number {
    return ++this.clock;
  }

  /** True when this read was under way as the last accepted answer arrived, so their order is only a best guess. */
  overlaps(ticket: number): boolean {
    return this.last !== null && ticket < this.last.acceptedAt;
  }

  accept(run: RunResponse, ticket: number): boolean {
    const updatedAt = sortableTimestamp(run.updated_at);
    if (this.last && this.overlaps(ticket)) {
      if (updatedAt < this.last.updatedAt) return false;
      if (updatedAt === this.last.updatedAt && ticket < this.last.ticket) return false;
    }
    this.last = { ticket, acceptedAt: ++this.clock, updatedAt };
    return true;
  }

  reset(): void {
    this.last = null;
  }
}

export interface PendingIdempotency {
  key: string;
  bodyHash: string;
  createdAt: number;
}

const memoryPendingMap = new Map<string, PendingIdempotency>();

function sessionStore(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.sessionStorage;
  } catch {
    return null;
  }
}

function prunePendingEntries(entries: PendingIdempotency[], now = Date.now()): PendingIdempotency[] {
  const byHash = new Map<string, PendingIdempotency>();
  for (const entry of entries) {
    if (
      typeof entry !== "object" ||
      entry === null ||
      typeof entry.key !== "string" ||
      !entry.key ||
      typeof entry.bodyHash !== "string" ||
      !entry.bodyHash ||
      typeof entry.createdAt !== "number" ||
      !Number.isFinite(entry.createdAt)
    ) {
      continue;
    }
    if (now - entry.createdAt > PENDING_IDEMPOTENCY_TTL_MS) continue;
    const existing = byHash.get(entry.bodyHash);
    if (!existing || entry.createdAt >= existing.createdAt) {
      byHash.set(entry.bodyHash, {
        bodyHash: entry.bodyHash,
        key: entry.key,
        createdAt: entry.createdAt,
      });
    }
  }
  return Array.from(byHash.values())
    .sort((a, b) => b.createdAt - a.createdAt)
    .slice(0, MAX_PENDING_IDEMPOTENCY);
}

function parsePendingRaw(raw: string | null | undefined): PendingIdempotency[] {
  if (!raw) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (Array.isArray(parsed)) return prunePendingEntries(parsed as PendingIdempotency[]);
    if (typeof parsed === "object" && parsed !== null) {
      const obj = parsed as Partial<PendingIdempotency>;
      if (typeof obj.key === "string" && typeof obj.bodyHash === "string") {
        return prunePendingEntries([
          {
            key: obj.key,
            bodyHash: obj.bodyHash,
            createdAt: typeof obj.createdAt === "number" ? obj.createdAt : Date.now(),
          },
        ]);
      }
      return prunePendingEntries(Object.values(parsed as Record<string, PendingIdempotency>));
    }
    return [];
  } catch {
    return [];
  }
}

function readPendingList(): PendingIdempotency[] {
  const now = Date.now();
  const candidates: PendingIdempotency[] = [...memoryPendingMap.values()];
  try {
    const localRaw = storage()?.getItem(PENDING_IDEMPOTENCY_KEY);
    candidates.push(...parsePendingRaw(localRaw));
  } catch {
    // localStorage unavailable: continue with sessionStorage/memory fallback.
  }
  try {
    const sessRaw = sessionStore()?.getItem(PENDING_IDEMPOTENCY_KEY);
    candidates.push(...parsePendingRaw(sessRaw));
  } catch {
    // sessionStorage unavailable: continue with memory fallback.
  }
  const pruned = prunePendingEntries(candidates, now);
  memoryPendingMap.clear();
  for (const e of pruned) memoryPendingMap.set(e.bodyHash, e);
  return pruned;
}

function writePendingList(entries: PendingIdempotency[]): void {
  const pruned = prunePendingEntries(entries);
  memoryPendingMap.clear();
  for (const e of pruned) memoryPendingMap.set(e.bodyHash, e);
  const serialized = JSON.stringify(pruned);

  let wroteLocal = false;
  try {
    const ls = storage();
    if (ls) {
      if (pruned.length === 0) ls.removeItem(PENDING_IDEMPOTENCY_KEY);
      else ls.setItem(PENDING_IDEMPOTENCY_KEY, serialized);
      wroteLocal = true;
    }
  } catch {
    wroteLocal = false;
  }

  // Fall back to sessionStorage when localStorage cannot be written (keeps same-tab replay alive).
  if (!wroteLocal) {
    try {
      const ss = sessionStore();
      if (ss) {
        if (pruned.length === 0) ss.removeItem(PENDING_IDEMPOTENCY_KEY);
        else ss.setItem(PENDING_IDEMPOTENCY_KEY, serialized);
      }
    } catch {
      // Both web storages unavailable: memoryPendingMap still serves this session.
    }
  } else {
    try {
      sessionStore()?.removeItem(PENDING_IDEMPOTENCY_KEY);
    } catch {
      // Ignore cleanup failure on fallback store.
    }
  }
}

/** Reads the pending idempotency entry for `bodyHash` (or the newest live entry if omitted). */
export function readPendingIdempotency(bodyHash?: string): PendingIdempotency | null {
  const list = readPendingList();
  if (bodyHash) {
    return list.find((e) => e.bodyHash === bodyHash) ?? null;
  }
  return list[0] ?? null;
}

/** Persists a pending idempotency entry (hash, key, and createdAt only — no rule text). */
export function savePendingIdempotency(entry: { key: string; bodyHash: string; createdAt?: number }): void {
  const nextEntry: PendingIdempotency = {
    bodyHash: entry.bodyHash,
    key: entry.key,
    createdAt: typeof entry.createdAt === "number" ? entry.createdAt : Date.now(),
  };
  const list = readPendingList().filter((e) => e.bodyHash !== nextEntry.bodyHash);
  writePendingList([nextEntry, ...list]);
}

/** Removes the pending entry for `bodyHash`, or clears the entire map when omitted. */
export function clearPendingIdempotency(bodyHash?: string): void {
  if (!bodyHash) {
    memoryPendingMap.clear();
    try {
      storage()?.removeItem(PENDING_IDEMPOTENCY_KEY);
    } catch {
      // Ignore.
    }
    try {
      sessionStore()?.removeItem(PENDING_IDEMPOTENCY_KEY);
    } catch {
      // Ignore.
    }
    return;
  }
  const next = readPendingList().filter((e) => e.bodyHash !== bodyHash);
  writePendingList(next);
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
export function writeRunParam(runId: string | null): boolean {
  if (typeof window === "undefined") return false;
  try {
    const url = new URL(window.location.href);
    if (runId) url.searchParams.set(RUN_PARAM, runId);
    else url.searchParams.delete(RUN_PARAM);
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    return true;
  } catch {
    // The address bar is a convenience; the check itself is unaffected.
    return false;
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

export function rememberLastRunId(runId: string | null): boolean {
  try {
    const store = storage();
    if (!store) return false;
    if (runId) store.setItem(LAST_RUN_KEY, runId);
    else store.removeItem(LAST_RUN_KEY);
    return true;
  } catch {
    // Private browsing or a full disk: the URL still carries the run id.
    return false;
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
export function saveRunRequest(runId: string, request: RunCreateRequest): boolean {
  try {
    const store = storage();
    if (!store) return false;
    const others = readSavedRequests().filter((entry) => entry.runId !== runId);
    const next = [{ runId, request }, ...others].slice(0, MAX_SAVED_REQUESTS);
    store.setItem(REQUESTS_KEY, JSON.stringify(next));
    return true;
  } catch {
    // Optional convenience only.
    return false;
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
