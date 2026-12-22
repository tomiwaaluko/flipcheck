"""Frozen prompt construction for arms O and F."""

from __future__ import annotations

import json

from .checker import indexed_sentences

COMMON_RULES = """You are reasoning only from the public rule excerpts and field contract in this prompt.
Do not use tools, files, network access, external knowledge, or memory of implementations. Answer only from this prompt.
The output variable is one scoped engine output, not a complete benefits eligibility decision.
Many listed input fields are irrelevant distractors. Use only fields the text clearly connects to the rule.
Use values in exactly the units declared in the field contract. Household input objects may omit irrelevant fields; omitted fields take engine defaults.
Where the text does not clearly decide the output for a household, do not guess: use null in a one-shot household or null in the compiled expression, or omit that household.
"""


def _case_json(case_public: dict) -> str:
    return json.dumps(case_public, ensure_ascii=True, indent=2, sort_keys=True)


def _sentences_json(case_public: dict) -> str:
    return json.dumps(indexed_sentences(case_public), ensure_ascii=True, indent=2)


def oneshot_prompt(case_public: dict) -> str:
    output = case_public["output_variable"]
    return f"""{COMMON_RULES}

Task: write up to 40 labelled synthetic test households for the scoped output.
Prioritize one-fact boundary pairs: two households should differ in one input and, when the rule says so, have different expected outputs. Cover exceptions, cross-references, and interactions, plus controls that should not flip. Do not waste space on irrelevant distractor fields.
Every household must include enough relevant inputs to make the quoted rule decide its label. Do not include unknown fields. At most 40 households.

Return exactly one JSON object and no markdown or prose, in this shape:
{{"abstain": false, "abstain_reason": "", "households": [{{"inputs": {{"field_name": "value"}}, "expected": null, "quote": "exact substring copied from a source text"}}]}}

The output type is {output.get('type')}: expected must be that type or null. Every quote must be copied exactly, character-for-character including punctuation, from one source text. If the excerpts cannot support any confident labelled boundary test, set abstain true and return an empty list.

SENTENCE INDEX (for your navigation only; quotes must come from the unmodified source text):
{_sentences_json(case_public)}

PUBLIC CASE:
{_case_json(case_public)}
"""


EXPRESSION_GRAMMAR = """Allowed EXPR grammar:
- JSON literals: true, false, null, integers, finite numbers, strings
- ["var","field_name"]
- ["not", expr]
- ["and", expr, expr, ...] and ["or", expr, expr, ...]
- ["if", condition, when_true, when_false]
- ["coalesce", expr, expr, ...]
- ["eq", a, b], ["ne", a, b], ["lt", a, b], ["le", a, b], ["gt", a, b], ["ge", a, b]
- ["add", a, b, ...], ["sub", a, b, ...], ["mul", a, b, ...], ["div", a, b, ...]
- ["min", a, b, ...], ["max", a, b, ...], ["abs", x], ["round", x], ["floor", x], ["ceil", x]

Typing rules: logical arguments are Boolean/null; comparisons compare numeric with numeric or the same string-like type; ISO date fields may be ordered against ISO date strings; arithmetic is numeric. round means nearest integer with halves away from zero. Null means unknown. Null propagates through comparisons and arithmetic. In and/or, a known decisive operand wins (false decides and; true decides or); otherwise null propagates. An if with a null condition returns null.
"""


def reader_prompt(case_public: dict) -> str:
    output = case_public["output_variable"]
    return f"""{COMMON_RULES}

Task: compile the rule into a typed expression for the scoped output. You are a reader/compiler, not a test-case writer. Separate deterministic code will enumerate boundary households and evaluate your expression.

{EXPRESSION_GRAMMAR}

Return exactly one JSON object and no markdown or prose, in this shape:
{{"abstain": false, "abstain_reason": "",
  "clauses": [{{"id": "C1", "type": "condition", "quote": "exact substring copied from a source text", "fields": ["field_name"]}}],
  "rule": ["var", "some_boolean_field"],
  "unmapped_sentences": [{{"index": 0, "reason": "why this sentence is irrelevant or non-operative"}}],
  "notes": ""}}

Requirements:
1. The rule must evaluate the output variable named {output.get('name')} with type {output.get('type')}, in the output's stated meaning and input units.
2. Use only input field names supplied in the public case. Never invent fields. Do not use irrelevant distractors.
3. Every clause quote must be copied exactly, character-for-character including punctuation and capitalization, from one source text. Quote every operative condition, exception, threshold, formula, cross-reference, and effective limitation you use.
4. Clause type must be one of: condition, exception, threshold, calculation, definition, exclusion, cross_reference, effective_date, output. The fields array names the input fields supported by that quote.
5. Every operative sentence must either be covered by a quote or listed in unmapped_sentences with a specific reason. Sentence numbers below are global. If a cross-reference is not supplied and the outcome depends on it, make that branch null or abstain.
6. Encode numeric constants in the exact units of the input contract. If a textual product is required, encode the multiplication explicitly. Do not silently convert units unless the field unit makes the conversion exact and explicit.
7. Be conservative. If a fact pattern is outside the text, an exception is unresolved, or a cross-reference is missing, use null rather than guessing. If the rule cannot be compiled confidently enough to produce any useful boundary, set abstain true.

SENTENCE INDEX (the index labels are not part of the official text and must not appear in quotes):
{_sentences_json(case_public)}

PUBLIC CASE:
{_case_json(case_public)}
"""


def repair_prompt(case_public: dict, previous_payload: dict, validation: dict, repair_number: int) -> str:
    problems = validation.get("errors", []) + validation.get("warnings", [])
    problem_text = "\n".join(f"- {problem}" for problem in problems) or "- unspecified validation failure"
    unmapped = validation.get("unmapped_sentences", [])
    unmapped_text = "\n".join(
        f"- sentence {row['index']}: {row['text']}" for row in unmapped[:30]
    ) or "- none"
    return f"""{COMMON_RULES}

Your prior compilation failed the deterministic checker. This is repair {repair_number} of at most 2. Correct the compilation; do not defend it. You receive no engine execution feedback and no hidden answer.

Checker findings:
{problem_text}

Currently unmapped sentences:
{unmapped_text}

Prior JSON:
{json.dumps(previous_payload, ensure_ascii=True, indent=2, sort_keys=True)}

Re-read the original task below and return the complete corrected JSON object only, no markdown or prose.

{reader_prompt(case_public)}
"""
