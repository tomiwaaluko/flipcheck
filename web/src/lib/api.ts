import { getApiBaseUrl } from "./config";
import type {
  ApiErrorBody,
  ApprovalPreviewRequest,
  ApprovalPreviewResponse,
  ApprovalRequest,
  CompilationResponse,
  EngineJobResponse,
  EngineVariablesResponse,
  ExecuteRequest,
  ExportBundle,
  FindingRow,
  HouseholdSummaryResponse,
  PresetExtrasResponse,
  PresetResponse,
  RevisionCreateRequest,
  RunCreateRequest,
  RunResponse,
  RunStepEvent,
  SourceOfferResponse,
} from "./types";

export class ApiClientError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown>;

  retryAfterSeconds: number | null;

  constructor(
    status: number,
    code: string,
    message: string,
    details: Record<string, unknown> = {},
    retryAfterSeconds: number | null = null
  ) {
    super(message);
    this.name = "ApiClientError";
    this.status = status;
    this.code = code;
    this.details = details;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

/**
 * Reads a `Retry-After` header given in whole seconds. Browsers hide this header on
 * cross-origin responses unless the server exposes it, so callers need a fallback.
 */
export function parseRetryAfterSeconds(raw: string | null | undefined): number | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!/^\d{1,6}$/.test(trimmed)) return null;
  return Number(trimmed);
}

/** Supported two-letter evaluation state/territory/armed-forces codes matching node B's exact set. */
export const SUPPORTED_US_STATE_CODES: ReadonlySet<string> = new Set([
  "AK", "AL", "AR", "AZ", "CA", "CO", "CT", "DC", "DE", "FL",
  "GA", "HI", "IA", "ID", "IL", "IN", "KS", "KY", "LA", "MA",
  "MD", "ME", "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE",
  "NH", "NJ", "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI",
  "SC", "SD", "TN", "TX", "UT", "VA", "VT", "WA", "WI", "WV",
  "WY", "GU", "MP", "PW", "PR", "VI", "AA", "AE", "AP",
]);

export function isSupportedStateCode(code: string): boolean {
  return SUPPORTED_US_STATE_CODES.has(code.trim().toUpperCase());
}

/** Plain-text explanations for server `details.reason` validation codes. */
export function formatValidationReason(reason: unknown): string | null {
  if (typeof reason !== "string" || !reason.trim()) return null;
  const key = reason.trim();
  const messages: Record<string, string> = {
    STATE_REQUIRED:
      "A custom rule must declare state_code in its household facts with a supported state, DC, territory, or armed-forces code. [STATE_REQUIRED]",
    STATE_INVALID:
      "The selected state_code is not a supported state, DC, territory, or armed-forces code. Choose a valid two-letter code such as CA, MS, NJ, DC, PR, or GU. [STATE_INVALID]",
    OUTPUT_IS_INPUT:
      "The output variable cannot also be listed as an input field. Remove it from the household facts list and try again. [OUTPUT_IS_INPUT]",
    DUPLICATE_FIELD:
      "Each input field may only be declared once. Remove the duplicate field and try again. [DUPLICATE_FIELD]",
    CACHED_PRESET_MISS:
      "This saved example no longer matches a recorded walkthrough, so no run was created and no model was called. Use the button below to explicitly start a live paid model draft instead. [CACHED_PRESET_MISS]",
  };
  return messages[key] ?? null;
}

function canonicalizeValue(value: unknown): unknown {
  if (value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) return value.map(canonicalizeValue);
  const record = value as Record<string, unknown>;
  const sorted: Record<string, unknown> = {};
  for (const key of Object.keys(record).sort()) {
    if (record[key] !== undefined) {
      sorted[key] = canonicalizeValue(record[key]);
    }
  }
  return sorted;
}

export function stableRequestFingerprint(payload: unknown): string {
  return JSON.stringify(canonicalizeValue(payload));
}

const SHA256_K = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

function rotr(value: number, bits: number): number {
  return (value >>> bits) | (value << (32 - bits));
}

/** Synchronous SHA-256 hex digest so pending request hashes can be persisted before send with no raw rule text. */
export function hashRequestBody(payload: unknown): string {
  const bytes = new TextEncoder().encode(stableRequestFingerprint(payload) ?? "");
  const bitLen = bytes.length * 8;
  const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
  const buf = new Uint8Array(paddedLen);
  buf.set(bytes);
  buf[bytes.length] = 0x80;
  const view = new DataView(buf.buffer);
  view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(paddedLen - 4, bitLen >>> 0, false);

  let h0 = 0x6a09e667;
  let h1 = 0xbb67ae85;
  let h2 = 0x3c6ef372;
  let h3 = 0xa54ff53a;
  let h4 = 0x510e527f;
  let h5 = 0x9b05688c;
  let h6 = 0x1f83d9ab;
  let h7 = 0x5be0cd19;
  const w = new Uint32Array(64);

  for (let offset = 0; offset < paddedLen; offset += 64) {
    for (let i = 0; i < 16; i++) {
      w[i] = view.getUint32(offset + i * 4, false);
    }
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0;
    let b = h1;
    let c = h2;
    let d = h3;
    let e = h4;
    let f = h5;
    let g = h6;
    let h = h7;
    for (let i = 0; i < 64; i++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }
    h0 = (h0 + a) >>> 0;
    h1 = (h1 + b) >>> 0;
    h2 = (h2 + c) >>> 0;
    h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0;
    h5 = (h5 + f) >>> 0;
    h6 = (h6 + g) >>> 0;
    h7 = (h7 + h) >>> 0;
  }

  return [h0, h1, h2, h3, h4, h5, h6, h7].map((n) => n.toString(16).padStart(8, "0")).join("");
}

export interface IdempotencyPersistence {
  read: (bodyHash?: string) => { key: string; bodyHash: string; createdAt?: number } | null;
  save: (entry: { key: string; bodyHash: string; createdAt: number }) => void;
  clear: (bodyHash?: string) => void;
}

const MAX_MEMORY_IDEMPOTENCY = 10;
const MEMORY_IDEMPOTENCY_TTL_MS = 24 * 60 * 60 * 1000;

/**
 * Maintains a bounded map of idempotency keys keyed by body hash (max 10 entries, 24h TTL):
 * reads from persistence at submit time so another tab sees the same key, persists before send,
 * keeps entries across reload/transport/402/408/409/429/5xx retries, and clears only the matching
 * body's entry after durable run-ID recording or pre-admission 400/413/422 rejection.
 */
export class SubmissionIdempotencyTracker {
  private readonly memoryEntries = new Map<string, { key: string; bodyHash: string; createdAt: number }>();
  private readonly persistence?: IdempotencyPersistence;

  constructor(persistence?: IdempotencyPersistence) {
    this.persistence = persistence;
  }

  private pruneMemory(now: number): void {
    for (const [hash, entry] of this.memoryEntries.entries()) {
      if (now - entry.createdAt > MEMORY_IDEMPOTENCY_TTL_MS) {
        this.memoryEntries.delete(hash);
      }
    }
    if (this.memoryEntries.size > MAX_MEMORY_IDEMPOTENCY) {
      const sorted = Array.from(this.memoryEntries.values()).sort((a, b) => b.createdAt - a.createdAt);
      this.memoryEntries.clear();
      for (const entry of sorted.slice(0, MAX_MEMORY_IDEMPOTENCY)) {
        this.memoryEntries.set(entry.bodyHash, entry);
      }
    }
  }

  keyFor(payload: unknown, options: { forceNew?: boolean } = {}): string {
    const now = Date.now();
    this.pruneMemory(now);
    const bodyHash = hashRequestBody(payload);
    if (!options.forceNew) {
      // Read from persistence at submit time (not from a cached copy) so another tab's entry is seen.
      const persisted = this.persistence?.read(bodyHash) ?? null;
      if (
        persisted &&
        persisted.bodyHash === bodyHash &&
        (persisted.createdAt === undefined || now - persisted.createdAt <= MEMORY_IDEMPOTENCY_TTL_MS)
      ) {
        const entry = {
          key: persisted.key,
          bodyHash,
          createdAt: persisted.createdAt ?? now,
        };
        this.memoryEntries.set(bodyHash, entry);
        this.pruneMemory(now);
        return entry.key;
      }
      const inMem = this.memoryEntries.get(bodyHash);
      if (inMem && now - inMem.createdAt <= MEMORY_IDEMPOTENCY_TTL_MS) {
        return inMem.key;
      }
    }
    const nextEntry = {
      key: `web-${crypto.randomUUID()}`,
      bodyHash,
      createdAt: now,
    };
    this.memoryEntries.set(bodyHash, nextEntry);
    this.pruneMemory(now);
    this.persistence?.save(nextEntry);
    return nextEntry.key;
  }

  reset(payload?: unknown): void {
    if (payload === undefined) {
      this.memoryEntries.clear();
      this.persistence?.clear();
      return;
    }
    const bodyHash = hashRequestBody(payload);
    this.memoryEntries.delete(bodyHash);
    this.persistence?.clear(bodyHash);
  }
}

async function toApiError(res: Response): Promise<ApiClientError> {
  let parsed: Partial<ApiErrorBody> | null = null;
  try {
    parsed = (await res.json()) as Partial<ApiErrorBody>;
  } catch {
    parsed = null;
  }
  return new ApiClientError(
    res.status,
    parsed?.code || `HTTP_${res.status}`,
    parsed?.message || `Request failed with status ${res.status}`,
    parsed?.details || {},
    parseRetryAfterSeconds(res.headers?.get?.("Retry-After"))
  );
}

async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const baseUrl = getApiBaseUrl();
  const res = await fetch(`${baseUrl}${path}`, {
    ...init,
    headers: {
      Accept: "application/json",
      ...(init.body ? { "Content-Type": "application/json" } : {}),
      ...(init.headers ?? {}),
    },
  });

  if (!res.ok) {
    throw await toApiError(res);
  }

  return (await res.json()) as T;
}

/** Resolves to `null` when the server answers 404, so optional data can be left out cleanly. */
export async function nullIfNotFound<T>(request: Promise<T>): Promise<T | null> {
  try {
    return await request;
  } catch (err) {
    if (err instanceof ApiClientError && err.status === 404) return null;
    throw err;
  }
}

export const flipcheckApi = {
  health(): Promise<{ status: string }> {
    return apiFetch<{ status: string }>("/health");
  },

  getSourceOffer(): Promise<SourceOfferResponse> {
    return apiFetch<SourceOfferResponse>("/api/source");
  },

  listPresets(): Promise<PresetResponse[]> {
    return apiFetch<PresetResponse[]>("/presets");
  },

  getEngineVariables(): Promise<EngineVariablesResponse> {
    return apiFetch<EngineVariablesResponse>("/engine/variables");
  },

  createRun(payload: RunCreateRequest, idempotencyKey: string): Promise<RunResponse> {
    return apiFetch<RunResponse>("/runs", {
      method: "POST",
      headers: {
        "Idempotency-Key": idempotencyKey,
      },
      body: JSON.stringify(payload),
    });
  },

  getRun(runId: string): Promise<RunResponse> {
    return apiFetch<RunResponse>(`/runs/${encodeURIComponent(runId)}`);
  },

  getCompilation(runId: string, compilationId: string): Promise<CompilationResponse> {
    return apiFetch<CompilationResponse>(
      `/runs/${encodeURIComponent(runId)}/compilations/${encodeURIComponent(compilationId)}`
    );
  },

  createRevision(runId: string, body: RevisionCreateRequest): Promise<CompilationResponse> {
    return apiFetch<CompilationResponse>(`/runs/${encodeURIComponent(runId)}/revisions`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  previewApproval(runId: string, body: ApprovalPreviewRequest): Promise<ApprovalPreviewResponse> {
    return apiFetch<ApprovalPreviewResponse>(`/runs/${encodeURIComponent(runId)}/approval-preview`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  approveRun(runId: string, body: ApprovalRequest): Promise<RunResponse> {
    return apiFetch<RunResponse>(`/runs/${encodeURIComponent(runId)}/approve`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  getApproval(runId: string): Promise<ApprovalPreviewResponse> {
    return apiFetch<ApprovalPreviewResponse>(`/runs/${encodeURIComponent(runId)}/approval`);
  },

  executeRun(runId: string, body: ExecuteRequest): Promise<EngineJobResponse> {
    return apiFetch<EngineJobResponse>(`/runs/${encodeURIComponent(runId)}/execute`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  getJob(runId: string): Promise<EngineJobResponse> {
    return apiFetch<EngineJobResponse>(`/runs/${encodeURIComponent(runId)}/job`);
  },

  getFindings(runId: string): Promise<FindingRow[]> {
    return apiFetch<FindingRow[]>(`/runs/${encodeURIComponent(runId)}/findings`);
  },

  exportBundle(runId: string): Promise<ExportBundle> {
    return apiFetch<ExportBundle>(`/runs/${encodeURIComponent(runId)}/export`);
  },

  async exportZip(runId: string): Promise<Blob> {
    const res = await fetch(`${getApiBaseUrl()}/runs/${encodeURIComponent(runId)}/export.zip`, {
      headers: { Accept: "application/zip" },
    });
    if (!res.ok) {
      throw await toApiError(res);
    }
    return res.blob();
  },

  getHouseholdSummary(runId: string): Promise<HouseholdSummaryResponse> {
    return apiFetch<HouseholdSummaryResponse>(`/runs/${encodeURIComponent(runId)}/household-summary`);
  },

  getPresetExtras(caseId: string): Promise<PresetExtrasResponse> {
    return apiFetch<PresetExtrasResponse>(`/presets/${encodeURIComponent(caseId)}/extras`);
  },
};

export interface SseStreamCallbacks {
  onEvent: (event: RunStepEvent) => void;
  onStatusChange?: (status: "connecting" | "connected" | "reconnecting" | "closed", lastEventId: number | null) => void;
  onError?: (err: Error) => void;
}

const TERMINAL_RUN_STATUSES = new Set(["COMPLETE", "FAILED", "HALTED_SPEND_CAP"]);

/**
 * Subscribe to `GET /runs/{id}/events` with explicit `Last-Event-ID` header
 * support so reconnects replay missed steps cleanly without gaps.
 */
export function subscribeRunEvents(
  runId: string,
  callbacks: SseStreamCallbacks,
  options: { initialLastEventId?: number | null; isRunTerminal?: () => boolean } = {}
): () => void {
  let stopped = false;
  let lastEventId: number | null = options.initialLastEventId ?? null;
  let controller: AbortController | null = null;

  async function pump() {
    let attempt = 0;
    while (!stopped) {
      controller = new AbortController();
      callbacks.onStatusChange?.(attempt === 0 ? "connecting" : "reconnecting", lastEventId);

      try {
        const headers: Record<string, string> = {
          Accept: "text/event-stream",
        };
        if (lastEventId !== null) {
          headers["Last-Event-ID"] = String(lastEventId);
        }

        const res = await fetch(`${getApiBaseUrl()}/runs/${encodeURIComponent(runId)}/events`, {
          method: "GET",
          headers,
          signal: controller.signal,
        });

        if (!res.ok || !res.body) {
          throw new Error(`SSE stream failed (${res.status})`);
        }

        callbacks.onStatusChange?.("connected", lastEventId);
        attempt = 0;

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let curId: number | null = null;
        let curDataLines: string[] = [];

        const flushFrame = () => {
          if (curDataLines.length === 0) return;
          const rawJson = curDataLines.join("\n");
          try {
            const parsed = JSON.parse(rawJson) as RunStepEvent;
            const effectiveId = curId !== null ? curId : parsed.step_index;
            if (lastEventId === null || effectiveId > lastEventId) {
              lastEventId = effectiveId;
            }
            callbacks.onEvent(parsed);
            if (parsed.step_type === "COMPLETE" && parsed.status === "COMPLETE") {
              stopped = true;
            }
          } catch {
            // Ignore malformed SSE comment/keepalive frames
          }
          curId = null;
          curDataLines = [];
        };

        while (!stopped) {
          const { done, value } = await reader.read();
          if (done) {
            flushFrame();
            break;
          }
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split(/\r?\n/);
          buffer = lines.pop() ?? "";
          for (const line of lines) {
            if (line === "") {
              flushFrame();
            } else if (line.startsWith("id:")) {
              const idVal = Number(line.slice(3).trim());
              if (Number.isInteger(idVal) && idVal >= 0) {
                curId = idVal;
              }
            } else if (line.startsWith("data:")) {
              curDataLines.push(line.slice(5).trimStart());
            }
          }
        }
      } catch (err) {
        if (stopped || (err instanceof Error && err.name === "AbortError")) {
          break;
        }
        callbacks.onError?.(err instanceof Error ? err : new Error(String(err)));
      }

      if (stopped || options.isRunTerminal?.()) {
        break;
      }

      attempt += 1;
      // Check run status before reconnecting so we do not loop on terminal runs
      try {
        const latest = await flipcheckApi.getRun(runId);
        if (TERMINAL_RUN_STATUSES.has(latest.status)) {
          break;
        }
      } catch {
        // Proceed to backoff retry
      }

      const delayMs = Math.min(5000, 800 * Math.pow(1.5, Math.min(attempt, 5)));
      await new Promise((resolve) => setTimeout(resolve, delayMs));
    }

    callbacks.onStatusChange?.("closed", lastEventId);
  }

  void pump();

  return () => {
    stopped = true;
    controller?.abort();
  };
}
