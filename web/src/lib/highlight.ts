import type { ClauseSpec } from "./types";

export interface TextSegment {
  text: string;
  clauseId: string | null;
}

interface MatchSpan {
  start: number;
  end: number;
  clauseId: string;
}

/**
 * Build a mapping from whitespace-compacted string indices back to original
 * character offsets in `source`, matching `checker.py:compact_ws` behavior.
 */
function compactWithMap(source: string): { compact: string; toOrigStart: number[]; toOrigEnd: number[] } {
  const chars: string[] = [];
  const toOrigStart: number[] = [];
  const toOrigEnd: number[] = [];

  let i = 0;
  // Skip leading whitespace to mirror `.strip()`
  while (i < source.length && /\s/.test(source[i])) {
    i++;
  }

  let pendingSpaceStart: number | null = null;
  while (i < source.length) {
    const ch = source[i];
    if (/\s/.test(ch)) {
      if (pendingSpaceStart === null) {
        pendingSpaceStart = i;
      }
      i++;
      continue;
    }
    if (pendingSpaceStart !== null) {
      chars.push(" ");
      toOrigStart.push(pendingSpaceStart);
      toOrigEnd.push(i);
      pendingSpaceStart = null;
    }
    chars.push(ch);
    toOrigStart.push(i);
    toOrigEnd.push(i + 1);
    i++;
  }

  return { compact: chars.join(""), toOrigStart, toOrigEnd };
}

function compactQuote(quote: string): string {
  return quote.replace(/\s+/g, " ").trim();
}

/**
 * Split `sourceText` into plain-text segments annotated with the first matching
 * clause ID. Never produces HTML; callers render plain React text nodes.
 */
export function segmentHighlightedText(sourceText: string, clauses: ClauseSpec[]): TextSegment[] {
  if (!sourceText) return [];
  if (!clauses.length) return [{ text: sourceText, clauseId: null }];

  const { compact, toOrigStart, toOrigEnd } = compactWithMap(sourceText);
  if (!compact) return [{ text: sourceText, clauseId: null }];

  const spans: MatchSpan[] = [];

  for (const clause of clauses) {
    const q = compactQuote(clause.quote);
    if (!q) continue;
    const idx = compact.indexOf(q);
    if (idx === -1) continue;
    const origStart = toOrigStart[idx];
    const origEnd = toOrigEnd[idx + q.length - 1];
    if (origStart !== undefined && origEnd !== undefined && origEnd > origStart) {
      spans.push({ start: origStart, end: origEnd, clauseId: clause.id });
    }
  }

  if (!spans.length) {
    return [{ text: sourceText, clauseId: null }];
  }

  // Sort by start offset, then prefer shorter/more specific spans first if identical start
  spans.sort((a, b) => a.start - b.start || a.end - b.end);

  // Resolve overlaps non-destructively: keep non-overlapping segments in order
  const resolved: MatchSpan[] = [];
  let cursor = 0;
  for (const span of spans) {
    if (span.start >= cursor) {
      resolved.push(span);
      cursor = span.end;
    } else if (span.end > cursor) {
      resolved.push({ start: cursor, end: span.end, clauseId: span.clauseId });
      cursor = span.end;
    }
  }

  const segments: TextSegment[] = [];
  let pos = 0;
  for (const span of resolved) {
    if (span.start > pos) {
      segments.push({ text: sourceText.slice(pos, span.start), clauseId: null });
    }
    segments.push({ text: sourceText.slice(span.start, span.end), clauseId: span.clauseId });
    pos = span.end;
  }
  if (pos < sourceText.length) {
    segments.push({ text: sourceText.slice(pos), clauseId: null });
  }
  return segments;
}
