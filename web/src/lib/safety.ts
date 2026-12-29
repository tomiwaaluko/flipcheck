/**
 * Strict URL and display safety helpers.
 * Only https:// URLs are ever rendered as clickable links.
 */

export function isHttpsUrl(raw: string | null | undefined): boolean {
  if (!raw || typeof raw !== "string") return false;
  const trimmed = raw.trim();
  if (!trimmed || /\s/.test(trimmed) || trimmed.includes("\\")) {
    return false;
  }
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" && Boolean(parsed.hostname) && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
}

export function safeHttpsHref(raw: string | null | undefined): string | null {
  if (!isHttpsUrl(raw)) return null;
  return raw!.trim();
}

export interface LinkSegment {
  text: string;
  /** Set only for a validated https:// URL; plain text otherwise. */
  href: string | null;
}

/**
 * Splits free text into plain pieces and https:// links so a caller can render
 * each piece as a React text node or an anchor. Nothing is ever parsed as HTML,
 * and anything that is not a valid https URL stays plain text.
 */
export function splitHttpsLinks(text: string): LinkSegment[] {
  const segments: LinkSegment[] = [];
  const pattern = /https:\/\/[^\s<>"'`]+/g;
  let cursor = 0;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text)) !== null) {
    // Sentence punctuation and closing brackets directly after a URL belong to the sentence.
    const candidate = match[0].replace(/[.,;:!?)\]}]+$/, "");
    if (!isHttpsUrl(candidate)) continue;
    const start = match.index;
    if (start > cursor) segments.push({ text: text.slice(cursor, start), href: null });
    segments.push({ text: candidate, href: candidate });
    cursor = start + candidate.length;
  }
  if (cursor < text.length) segments.push({ text: text.slice(cursor), href: null });
  return segments;
}

export function formatUsd(value: string | number | null | undefined, digits = 4): string {
  const num = typeof value === "number" ? value : Number(value ?? 0);
  if (!Number.isFinite(num)) return "$0.0000";
  return `$${num.toFixed(digits)}`;
}

export function formatScalar(value: unknown): string {
  if (value === null || value === undefined) return "null (undecided)";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return String(value);
    return Number.isInteger(value) ? value.toLocaleString("en-US") : value.toLocaleString("en-US", { maximumFractionDigits: 4 });
  }
  return String(value);
}

export function formatFieldValue(value: unknown, unit?: string): string {
  if (value === null || value === undefined) return "null";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number" && unit && unit.toUpperCase().includes("USD")) {
    const formatted = value.toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const suffix = unit.toLowerCase().includes("month")
      ? "/mo"
      : unit.toLowerCase().includes("year")
        ? "/yr"
        : "";
    return `$${formatted}${suffix}`;
  }
  return formatScalar(value);
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}
