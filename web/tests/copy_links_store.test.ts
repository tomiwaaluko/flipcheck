import { afterEach, describe, expect, it } from "vitest";
import { parseRetryAfterSeconds } from "@/lib/api";
import { describeDraftStep, describeRevisionOrigin, formatDuration, friendlyApiError, friendlyRunStatus } from "@/lib/copy";
import {
  isRunId,
  loadRunRequest,
  readLastRunId,
  readRunParam,
  rememberLastRunId,
  saveRunRequest,
  writeRunParam,
} from "@/lib/runStore";
import { splitHttpsLinks } from "@/lib/safety";
import { REQUEST, RUN_ID } from "./fixtures";

describe("splitHttpsLinks (D11)", () => {
  it("turns an https URL into a link and keeps closing punctuation as text", () => {
    const segments = splitHttpsLinks(
      "reported upstream (open, https://github.com/PolicyEngine/policyengine-us/issues/12528); it is not new."
    );
    expect(segments).toEqual([
      { text: "reported upstream (open, ", href: null },
      {
        text: "https://github.com/PolicyEngine/policyengine-us/issues/12528",
        href: "https://github.com/PolicyEngine/policyengine-us/issues/12528",
      },
      { text: "); it is not new.", href: null },
    ]);
  });

  it("never links http, javascript or credentialed URLs and leaves markup as plain text", () => {
    const text = 'see http://example.com javascript:alert(1) https://user:pw@example.com/x <a href="https://evil.example">x</a>';
    const segments = splitHttpsLinks(text);
    const links = segments.filter((s) => s.href !== null).map((s) => s.href);
    expect(links).toEqual(["https://evil.example"]);
    expect(segments.map((s) => s.text).join("")).toBe(text);
  });
});

describe("friendlyApiError (D10, F11)", () => {
  it("states the server's real rate-limit window instead of 'wait a moment'", () => {
    const text = friendlyApiError("RATE_OR_QUEUE_LIMIT", "Rate limit exceeded: max 3 requests per 3600s.");
    expect(text).toContain("at most 3 times per hour");
    expect(text).toContain("up to 1 hour");
    expect(text).not.toMatch(/moment/i);
  });

  it("uses Retry-After when the server sends it", () => {
    const text = friendlyApiError("RATE_OR_QUEUE_LIMIT", "Rate limit exceeded: max 30 requests per 60s.", 42);
    expect(text).toContain("at most 30 times per minute");
    expect(text).toContain("Try again in about 42 seconds");
  });

  it("passes through a limit message it cannot parse rather than inventing a wait", () => {
    const text = friendlyApiError("RATE_OR_QUEUE_LIMIT", "Too many concurrent SSE event streams.");
    expect(text).toContain("Too many concurrent SSE event streams.");
    expect(text).not.toMatch(/moment|hour|minute/i);
  });

  it("explains that the engine is starting", () => {
    expect(friendlyApiError("ENGINE_UNAVAILABLE", "Engine variable metadata is unavailable.", 5)).toMatch(
      /engine is still starting up.*Try again in 5 seconds/
    );
  });
});

describe("formatDuration and parseRetryAfterSeconds", () => {
  it("rounds up and names the unit", () => {
    expect(formatDuration(3600)).toBe("1 hour");
    expect(formatDuration(3601)).toBe("2 hours");
    expect(formatDuration(61)).toBe("2 minutes");
    expect(formatDuration(5)).toBe("5 seconds");
  });

  it("accepts whole seconds only", () => {
    expect(parseRetryAfterSeconds("5")).toBe(5);
    expect(parseRetryAfterSeconds(" 3600 ")).toBe(3600);
    expect(parseRetryAfterSeconds("Wed, 21 Oct 2026 07:28:00 GMT")).toBeNull();
    expect(parseRetryAfterSeconds(null)).toBeNull();
  });
});

describe("provenance wording (D2, D8)", () => {
  it("says an AI coding agent wrote a saved rule that the drafting model did not produce", () => {
    const text = describeDraftStep({
      clauseCount: 2,
      abstain: false,
      fromSavedWalkthrough: true,
      modelId: null,
      origin: "HUMAN_REVISION",
    });
    expect(text.summary).toBe("2 quoted clauses loaded from a saved rule written by an AI coding agent during development · no model call was made in this run");
    expect(text.label).toBe("Load the saved rule clauses");
    expect(`${text.label} ${text.summary}`).not.toMatch(/model produced|drafted/i);
  });

  it("says a saved model draft was recorded earlier and not called now", () => {
    const text = describeDraftStep({
      clauseCount: 12,
      abstain: false,
      fromSavedWalkthrough: true,
      modelId: null,
      origin: "LLM_DRAFT",
    });
    expect(text.summary).toContain("saved model draft recorded earlier");
    expect(text.summary).toContain("no model was called for this check");
  });

  it("stays neutral while the origin of saved data is unknown", () => {
    const text = describeDraftStep({
      clauseCount: 1,
      abstain: false,
      fromSavedWalkthrough: true,
      modelId: null,
      origin: null,
    });
    expect(text.summary).toBe("1 quoted clause loaded from saved walkthrough data · no model was called for this check");
  });

  it("names the model only for a live draft", () => {
    const text = describeDraftStep({
      clauseCount: 3,
      abstain: false,
      fromSavedWalkthrough: false,
      modelId: "example-model",
      origin: "LLM_DRAFT",
    });
    expect(text.summary).toBe("the model (example-model) drafted 3 quoted clauses");
  });

  it("labels revisions by who wrote them", () => {
    expect(describeRevisionOrigin("HUMAN_REVISION", 1, true)).toBe("written by an AI coding agent during development");
    expect(describeRevisionOrigin("HUMAN_REVISION", 2, true, true)).toBe(
      "suggested rule written by an AI coding agent, accepted and saved by a person"
    );
    expect(describeRevisionOrigin("HUMAN_REVISION", 2, true)).toBe("edited and saved by a person");
    expect(describeRevisionOrigin("LLM_DRAFT", 1, true)).toBe("saved model draft, recorded earlier");
    expect(describeRevisionOrigin("LLM_DRAFT", 1, false)).toBe("model draft");
  });

  it("stops saying 'waiting for approval' once approval is locked", () => {
    expect(friendlyRunStatus("AWAITING_APPROVAL", false)).toBe("Waiting for approval");
    expect(friendlyRunStatus("AWAITING_APPROVAL", true)).toBe("Approved — ready to test");
    expect(friendlyRunStatus("COMPLETE", true)).toBe("Complete");
  });
});

describe("runStore (D1)", () => {
  afterEach(() => {
    window.localStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  it("accepts only UUIDs as run ids", () => {
    expect(isRunId(RUN_ID)).toBe(true);
    expect(isRunId("not-a-run")).toBe(false);
    expect(isRunId("11111111-1111-4111-8111-11111111111")).toBe(false);
    expect(isRunId(null)).toBe(false);
  });

  it("writes the run id to the address bar and reads it back, keeping other parameters", () => {
    window.history.replaceState(null, "", "/?tab=a");
    writeRunParam(RUN_ID);
    expect(window.location.search).toBe(`?tab=a&run=${RUN_ID}`);
    expect(readRunParam()).toBe(RUN_ID);
    writeRunParam(null);
    expect(window.location.search).toBe("?tab=a");
    expect(readRunParam()).toBeNull();
  });

  it("remembers the last run id and ignores a corrupted value", () => {
    rememberLastRunId(RUN_ID);
    expect(readLastRunId()).toBe(RUN_ID);
    window.localStorage.setItem("flipcheck:last-run-id", "<script>");
    expect(readLastRunId()).toBeNull();
    rememberLastRunId(null);
    expect(window.localStorage.getItem("flipcheck:last-run-id")).toBeNull();
  });

  it("keeps the request this browser sent and survives corrupted storage", () => {
    saveRunRequest(RUN_ID, REQUEST);
    expect(loadRunRequest(RUN_ID)).toEqual(REQUEST);
    expect(loadRunRequest("99999999-9999-4999-8999-999999999999")).toBeNull();
    window.localStorage.setItem("flipcheck:run-requests", "{not json");
    expect(loadRunRequest(RUN_ID)).toBeNull();
  });
});
