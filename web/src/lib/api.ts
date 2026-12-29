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

/** Supported two-letter US evaluation state codes (50 states plus DC). */
export const SUPPORTED_US_STATE_CODES: ReadonlySet<string> = new Set([
  "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
  "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
  "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
  "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
  "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
  "WY",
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
      "A custom rule must declare state_code in its household facts with a supported US state or DC. [STATE_REQUIRED]",
    STATE_INVALID:
      "The selected state_code is not a supported US state or DC. Choose a valid two-letter code such as CA, MS, or NJ. [STATE_INVALID]",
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

/**
 * Maintains one idempotency key per submission body: kept across transport retries,
 * replaced when the body changes or when explicitly reset for a new submission.
 */
export class SubmissionIdempotencyTracker {
  private currentFingerprint: string | null = null;
  private currentKey: string | null = null;

  keyFor(payload: unknown, options: { forceNew?: boolean } = {}): string {
    const fp = stableRequestFingerprint(payload);
    if (options.forceNew || this.currentKey === null || this.currentFingerprint !== fp) {
      this.currentFingerprint = fp;
      this.currentKey = `web-${crypto.randomUUID()}`;
    }
    return this.currentKey;
  }

  reset(): void {
    this.currentFingerprint = null;
    this.currentKey = null;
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
