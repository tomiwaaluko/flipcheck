"""Deterministic compilation checker: whitespace-normalized quotes and warning-only coverage."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from contracts.schemas import (
    MIN_NUMERIC_QUOTE_CHARS,
    MIN_PROSE_QUOTE_CHARS,
    ClauseType,
    CompilationPayload,
    InputFieldSpec,
    OutputVarType,
    SourceExcerpt,
    UnmappedSentence,
)

from .expr import CompileError, compile_expression
from .schema import field_map, normalize_type

CLAUSE_TYPES = {item.value for item in ClauseType}

SUBSTANTIVE_RE = re.compile(
    r"\b(shall|must|except|unless|if|when|eligible|ineligible|qualif|exempt|excluded|"
    r"amount|rate|percent|threshold|at least|not less|more than|less than|under|"
    r"requirement|disqualif|income|hours|age|receive|means|equal|multiply|multiplied)\b",
    re.IGNORECASE,
)


def split_sentences(text: str) -> list[str]:
    """Legal-text-oriented sentence splitter used identically in prompts and checks."""

    normalized = re.sub(r"\s+", " ", text.strip())
    if not normalized:
        return []
    pieces = re.split(r"(?<=[.!?])\s+(?=(?:\(?[A-Z0-9]|\d+\)))", normalized)
    return [piece.strip() for piece in pieces if piece.strip()]


def _source_text(source: SourceExcerpt | Mapping[str, Any]) -> str:
    if isinstance(source, SourceExcerpt):
        return source.text
    return str(source.get("text", ""))


def indexed_sentences(sources: Sequence[SourceExcerpt | Mapping[str, Any]] | Mapping[str, Any]) -> list[dict[str, Any]]:
    source_list = sources.get("sources", []) if isinstance(sources, Mapping) else sources
    rows: list[dict[str, Any]] = []
    index = 0
    for source_index, source in enumerate(source_list):
        for sentence in split_sentences(_source_text(source)):
            rows.append({"index": index, "source": source_index, "text": sentence})
            index += 1
    return rows


def compact_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def is_numeric_quote(text: str) -> bool:
    """Return True when ``text`` is a short numeric or currency table cell."""

    q = compact_ws(text)
    return bool(q) and any(ch.isdigit() for ch in q) and not re.search(r"[A-Za-z]{2,}", q)


def min_quote_length(quote: str) -> int:
    return MIN_NUMERIC_QUOTE_CHARS if is_numeric_quote(quote) else MIN_PROSE_QUOTE_CHARS


def quote_matches_sources(quote: str, source_texts: Sequence[str]) -> bool:
    q = compact_ws(quote)
    if len(q) < min_quote_length(q):
        return False
    return any(q in compact_ws(text) for text in source_texts)


def _merge_intervals(intervals: list[tuple[int, int]]) -> int:
    if not intervals:
        return 0
    intervals.sort()
    total = 0
    cur_start, cur_end = intervals[0]
    for start, end in intervals[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return total


def sentence_covered(sentence: str, quotes: Sequence[str]) -> bool:
    """Check whether the union of ``quotes`` covers at least 55% of ``sentence``."""

    target = compact_ws(sentence)
    if len(target) < MIN_PROSE_QUOTE_CHARS:
        return True

    intervals: list[tuple[int, int]] = []
    for quote in quotes:
        q = compact_ws(quote)
        if not q:
            continue
        if target in q:
            return True

        found_inside = False
        pos = 0
        while True:
            idx = target.find(q, pos)
            if idx == -1:
                break
            found_inside = True
            intervals.append((idx, idx + len(q)))
            pos = idx + 1

        if not found_inside and len(q) >= MIN_PROSE_QUOTE_CHARS:
            max_overlap = min(len(target), len(q))
            for overlap in range(max_overlap, MIN_PROSE_QUOTE_CHARS - 1, -1):
                if target.startswith(q[-overlap:]):
                    intervals.append((0, overlap))
                    break
            for overlap in range(max_overlap, MIN_PROSE_QUOTE_CHARS - 1, -1):
                if target.endswith(q[:overlap]):
                    intervals.append((len(target) - overlap, len(target)))
                    break

    covered_chars = _merge_intervals(intervals)
    return covered_chars >= max(1, int(len(target) * 0.55))


def check_compilation(payload: CompilationPayload, sources: list[SourceExcerpt]) -> list[UnmappedSentence]:
    """Report uncovered sentences as warnings only; never blocks human review."""

    parsed_payload = payload if isinstance(payload, CompilationPayload) else CompilationPayload.model_validate(payload)
    parsed_sources = [s if isinstance(s, SourceExcerpt) else SourceExcerpt.model_validate(s) for s in sources]
    source_texts = [source.text for source in parsed_sources]

    valid_quotes = [clause.quote for clause in parsed_payload.clauses if quote_matches_sources(clause.quote, source_texts)]
    declared_reasons = {item.index: item.reason for item in parsed_payload.unmapped_sentences}

    unmapped: list[UnmappedSentence] = []
    for row in indexed_sentences(parsed_sources):
        if sentence_covered(row["text"], valid_quotes):
            continue
        idx = row["index"]
        if idx in declared_reasons:
            reason = declared_reasons[idx]
        elif len(row["text"]) >= 30 and SUBSTANTIVE_RE.search(row["text"]):
            reason = f"Operative sentence not covered by quoted clauses: {row['text'][:160]}"
        else:
            reason = f"Sentence not covered by quoted clauses: {row['text'][:160]}"
        unmapped.append(UnmappedSentence(index=idx, reason=reason))
    return unmapped


def validate_compilation(
    payload: CompilationPayload | Mapping[str, Any],
    sources_or_case: Sequence[SourceExcerpt | Mapping[str, Any]] | Mapping[str, Any],
    input_fields: Sequence[InputFieldSpec | Mapping[str, Any]] | Mapping[str, Any] | None = None,
    output_type: str | OutputVarType | None = None,
) -> dict[str, Any]:
    """Full deterministic checker returning errors, warnings, evaluator, and unmapped sentences.

    Quote-spacing normalization, short numeric cells (min_len=4), and union-of-quotes
    coverage are applied. Coverage gaps emit warnings only and never mark a compilation
    invalid.
    """

    if isinstance(sources_or_case, Mapping):
        raw_sources = sources_or_case.get("sources", [])
        if input_fields is None:
            input_fields = sources_or_case.get("input_fields", [])
        if output_type is None:
            output_type = sources_or_case.get("output_variable", {}).get("type")
    else:
        raw_sources = sources_or_case

    source_texts = [_source_text(src) for src in raw_sources]
    fields = field_map(input_fields) if input_fields is not None else {}
    resolved_output_type = normalize_type(output_type) if output_type is not None else "unknown"

    errors: list[str] = []
    warnings: list[str] = []
    evaluate = None
    metadata = None

    if isinstance(payload, CompilationPayload):
        payload_dict = payload.model_dump(mode="python")
    elif isinstance(payload, Mapping):
        payload_dict = dict(payload)
    else:
        return {
            "valid": False,
            "errors": ["compilation is not a JSON object"],
            "warnings": [],
            "evaluate": None,
            "metadata": None,
            "clauses": [],
            "unmapped_sentences": [
                UnmappedSentence(index=row["index"], reason=f"Sentence not covered: {row['text'][:160]}")
                for row in indexed_sentences(raw_sources)
            ],
            "abstain": False,
        }

    abstain = bool(payload_dict.get("abstain", False))
    clauses = payload_dict.get("clauses")
    if not isinstance(clauses, list) or (not clauses and not abstain):
        errors.append("clauses must be a non-empty list unless abstain is true")
        clauses = clauses if isinstance(clauses, list) else []

    valid_quotes: list[str] = []
    clause_fields: set[str] = set()
    seen_ids: set[str] = set()
    for index, clause in enumerate(clauses):
        if not isinstance(clause, Mapping):
            errors.append(f"clause {index} is not an object")
            continue
        cid = clause.get("id")
        ctype = clause.get("type")
        if hasattr(ctype, "value"):
            ctype = ctype.value
        quote = clause.get("quote")
        cfields = clause.get("fields")

        if not isinstance(cid, str) or not cid:
            errors.append(f"clause {index} needs a non-empty id")
        elif cid in seen_ids:
            errors.append(f"duplicate clause id {cid}")
        else:
            seen_ids.add(cid)

        if ctype not in CLAUSE_TYPES:
            errors.append(f"clause {cid or index} has unknown type {ctype!r}")

        if not isinstance(quote, str) or len(compact_ws(quote)) < min_quote_length(quote):
            errors.append(f"clause {cid or index} needs a substantive quote")
        elif not quote_matches_sources(quote, source_texts):
            errors.append(f"clause {cid or index} quote is not an exact substring of a source")
        else:
            valid_quotes.append(quote)

        if not isinstance(cfields, list) or any(not isinstance(name, str) for name in cfields):
            errors.append(f"clause {cid or index} fields must be a list of field names")
        else:
            for name in cfields:
                if fields and name not in fields:
                    errors.append(f"clause {cid or index} references unknown field {name}")
                else:
                    clause_fields.add(name)

    if abstain:
        if not isinstance(payload_dict.get("abstain_reason"), str) or not payload_dict.get("abstain_reason", "").strip():
            warnings.append("abstain is true without a reason")
    else:
        try:
            evaluate, metadata = compile_expression(
                payload_dict.get("rule"),
                fields if fields else None,
                resolved_output_type if resolved_output_type != "unknown" else None,
            )
        except CompileError as exc:
            errors.append(f"rule compile error: {exc}")

    if metadata and fields:
        missing_clause_support = sorted(set(metadata["variables"]) - clause_fields)
        if missing_clause_support:
            warnings.append("rule fields not listed in any clause.fields: " + ", ".join(missing_clause_support))

    declared_reasons: dict[int, str] = {}
    declared = payload_dict.get("unmapped_sentences") or []
    if not isinstance(declared, list):
        warnings.append("unmapped_sentences should be a list")
    else:
        for item in declared:
            if isinstance(item, Mapping) and type(item.get("index")) is int:
                reason = str(item.get("reason", "")).strip()
                declared_reasons[item["index"]] = reason
                if not reason:
                    warnings.append(f"unmapped sentence {item['index']} has no reason")

    unmapped: list[UnmappedSentence] = []
    for row in indexed_sentences(raw_sources):
        if sentence_covered(row["text"], valid_quotes):
            continue
        idx = row["index"]
        if idx in declared_reasons and declared_reasons[idx]:
            unmapped.append(UnmappedSentence(index=idx, reason=declared_reasons[idx]))
        else:
            is_substantive = len(row["text"]) >= 30 and bool(SUBSTANTIVE_RE.search(row["text"]))
            prefix = "Operative sentence not covered by quoted clauses" if is_substantive else "Sentence not covered by quoted clauses"
            reason = f"{prefix}: {row['text'][:160]}"
            unmapped.append(UnmappedSentence(index=idx, reason=reason))
            if is_substantive:
                warnings.append(f"unmapped operative sentence {idx}: {row['text'][:120]}")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "evaluate": evaluate,
        "metadata": metadata,
        "clauses": clauses,
        "unmapped_sentences": unmapped,
        "abstain": abstain,
    }
