"""Compilation checker: exact quotations, field/type validity, and coverage reporting."""

from __future__ import annotations

import re
from typing import Any

from .expr import CompileError, compile_expression
from .schema import field_map, normalize_type

CLAUSE_TYPES = {
    "condition",
    "exception",
    "threshold",
    "calculation",
    "definition",
    "exclusion",
    "cross_reference",
    "effective_date",
    "output",
}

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


def indexed_sentences(case_public: dict) -> list[dict]:
    rows = []
    index = 0
    for source_index, source in enumerate(case_public.get("sources", [])):
        for sentence in split_sentences(str(source.get("text", ""))):
            rows.append({"index": index, "source": source_index, "text": sentence})
            index += 1
    return rows


def compact_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def sentence_covered(sentence: str, quotes: list[str]) -> bool:
    target = compact_ws(sentence)
    if len(target) < 12:
        return True
    for quote in quotes:
        q = compact_ws(quote)
        # A quote can either cover the sentence or be a substantial exact part
        # of it.  Short overlap is deliberately not enough.
        if target in q or (len(q) >= max(24, int(len(target) * 0.55)) and q in target):
            return True
    return False


def validate_compilation(payload: Any, case_public: dict) -> dict:
    """Validate one F compilation.

    Returns a dictionary with fatal ``errors``, non-fatal ``warnings``, the
    compiled evaluator/metadata when valid, and all unmapped sentences.  Exact
    means exact: a quote must be a substring of one official source text.
    """

    errors: list[str] = []
    warnings: list[str] = []
    evaluate = None
    metadata = None
    fields = field_map(case_public)
    output_type = normalize_type(case_public.get("output_variable", {}).get("type"))
    source_texts = [str(source.get("text", "")) for source in case_public.get("sources", [])]

    if not isinstance(payload, dict):
        return {"valid": False, "errors": ["compilation is not a JSON object"], "warnings": [], "unmapped_sentences": indexed_sentences(case_public)}

    abstain = bool(payload.get("abstain", False))
    clauses = payload.get("clauses")
    if not isinstance(clauses, list) or (not clauses and not abstain):
        errors.append("clauses must be a non-empty list unless abstain is true")
        clauses = clauses if isinstance(clauses, list) else []

    quotes: list[str] = []
    clause_fields: set[str] = set()
    seen_ids = set()
    for index, clause in enumerate(clauses):
        if not isinstance(clause, dict):
            errors.append(f"clause {index} is not an object")
            continue
        cid = clause.get("id")
        ctype = clause.get("type")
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
        if not isinstance(quote, str) or len(quote.strip()) < 12:
            errors.append(f"clause {cid or index} needs a substantive quote")
        elif not any(quote in text for text in source_texts):
            errors.append(f"clause {cid or index} quote is not an exact substring of a source")
        else:
            quotes.append(quote)
        if not isinstance(cfields, list) or any(not isinstance(name, str) for name in cfields or []):
            errors.append(f"clause {cid or index} fields must be a list of field names")
        else:
            for name in cfields:
                if name not in fields:
                    errors.append(f"clause {cid or index} references unknown field {name}")
                else:
                    clause_fields.add(name)

    if abstain:
        if not isinstance(payload.get("abstain_reason"), str) or not payload.get("abstain_reason").strip():
            warnings.append("abstain is true without a reason")
    else:
        try:
            evaluate, metadata = compile_expression(payload.get("rule"), fields, output_type)
        except CompileError as exc:
            errors.append(f"rule compile error: {exc}")
        except Exception as exc:  # defensive boundary around untrusted model output
            errors.append(f"rule compile failure: {exc}")

    if metadata:
        missing_clause_support = sorted(set(metadata["variables"]) - clause_fields)
        if missing_clause_support:
            errors.append("rule fields not supported by any quoted clause: " + ", ".join(missing_clause_support))

    rows = indexed_sentences(case_public)
    explained_indexes = set()
    declared = payload.get("unmapped_sentences", [])
    if declared is None:
        declared = []
    if not isinstance(declared, list):
        errors.append("unmapped_sentences must be a list")
        declared = []
    for item in declared:
        if isinstance(item, dict) and type(item.get("index")) is int:
            explained_indexes.add(item["index"])
            if not isinstance(item.get("reason"), str) or not item.get("reason").strip():
                warnings.append(f"unmapped sentence {item.get('index')} has no reason")
        elif type(item) is int:
            explained_indexes.add(item)
            warnings.append(f"unmapped sentence {item} uses the bare-index form without a reason")
        else:
            errors.append("each unmapped sentence needs an integer index and reason")

    unmapped = []
    substantive_unexplained = []
    for row in rows:
        if sentence_covered(row["text"], quotes):
            continue
        unmapped.append(row)
        if row["index"] not in explained_indexes and len(row["text"]) >= 30 and SUBSTANTIVE_RE.search(row["text"]):
            substantive_unexplained.append(row)

    # Coverage failure is a repairable error before the repair budget and a
    # fatal error after it.  This is intentionally conservative: missing an
    # exception is exactly the failure mode the checker exists to catch.
    for row in substantive_unexplained:
        errors.append(f"operative sentence {row['index']} is neither covered nor explained: {row['text'][:160]}")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "evaluate": evaluate,
        "metadata": metadata,
        "clauses": clauses,
        "unmapped_sentences": unmapped,
        "substantive_unexplained": substantive_unexplained,
        "abstain": abstain,
    }
