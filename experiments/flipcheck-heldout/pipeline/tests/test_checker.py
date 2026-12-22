import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.checker import indexed_sentences, validate_compilation
from pipeline.expr import compile_expression


def mini_case():
    first = "A person is eligible if the person works at least 30 hours weekly."
    second = "A sanctioned person is not eligible."
    return {
        "case_id": "T1",
        "period": "2026-01",
        "jurisdiction": "US",
        "sources": [{"citation": "test", "url": "", "accessed": "2026-12-22", "text": first + " " + second}],
        "output_variable": {"name": "eligible", "entity": "person", "type": "bool", "definition": "test output"},
        "input_fields": [
            {"name": "weekly_hours", "entity": "person", "type": "int", "unit": "hours/week", "definition": "weekly work hours"},
            {"name": "sanctioned", "entity": "person", "type": "bool", "unit": "", "definition": "whether sanctioned"},
            {"name": "unrelated_income", "entity": "person", "type": "float", "unit": "dollars/year", "definition": "irrelevant income"},
        ],
        "_sentences": (first, second),
    }


def valid_payload(case):
    first, second = case["_sentences"]
    return {
        "abstain": False,
        "clauses": [
            {"id": "C1", "type": "threshold", "quote": first, "fields": ["weekly_hours"]},
            {"id": "C2", "type": "exception", "quote": second, "fields": ["sanctioned"]},
        ],
        "rule": ["and", ["ge", ["var", "weekly_hours"], 30], ["not", ["var", "sanctioned"]]],
        "unmapped_sentences": [],
    }


class CheckerTests(unittest.TestCase):
    def test_valid_compilation_passes_and_reports_no_unmapped(self):
        case = mini_case()
        result = validate_compilation(valid_payload(case), case)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["unmapped_sentences"], [])
        self.assertEqual(result["metadata"]["anchors"], {"weekly_hours": [30.0]})

    def test_exact_quote_is_enforced(self):
        case = mini_case()
        payload = valid_payload(case)
        payload["clauses"][0]["quote"] = "works at least thirty hours weekly"
        result = validate_compilation(payload, case)
        self.assertFalse(result["valid"])
        self.assertTrue(any("exact substring" in error for error in result["errors"]))

    def test_unknown_field_and_type_errors_are_rejected(self):
        case = mini_case()
        payload = valid_payload(case)
        payload["rule"] = ["ge", ["var", "missing_field"], 30]
        result = validate_compilation(payload, case)
        self.assertFalse(result["valid"])
        self.assertTrue(any("unknown input field" in error for error in result["errors"]))
        payload = valid_payload(case)
        payload["rule"] = ["ge", ["var", "sanctioned"], 30]
        result = validate_compilation(payload, case)
        self.assertFalse(result["valid"])
        self.assertTrue(any("compile error" in error for error in result["errors"]))

    def test_unmapped_operative_sentence_is_reported_as_error(self):
        case = mini_case()
        payload = valid_payload(case)
        payload["clauses"] = payload["clauses"][:1]
        payload["rule"] = ["ge", ["var", "weekly_hours"], 30]
        result = validate_compilation(payload, case)
        self.assertFalse(result["valid"])
        self.assertEqual(len(result["unmapped_sentences"]), 1)
        self.assertTrue(any("operative sentence" in error for error in result["errors"]))

    def test_explained_nonoperative_sentence_is_not_an_error(self):
        case = mini_case()
        payload = valid_payload(case)
        payload["clauses"] = payload["clauses"][:1]
        payload["rule"] = ["ge", ["var", "weekly_hours"], 30]
        index = [row for row in indexed_sentences(case) if "sanctioned" in row["text"]][0]["index"]
        payload["unmapped_sentences"] = [{"index": index, "reason": "not used because the test deliberately covers only the positive route"}]
        result = validate_compilation(payload, case)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(len(result["unmapped_sentences"]), 1)

    def test_iso_date_fields_can_use_ordering_comparisons(self):
        evaluate, metadata = compile_expression(
            ["ge", ["var", "application_date"], "2026-01-01"],
            {"application_date": {"type": "date"}},
            "bool",
        )
        self.assertTrue(evaluate({"application_date": "2026-01-01"}))
        self.assertFalse(evaluate({"application_date": "2025-12-31"}))
        self.assertEqual(metadata["variables"], ["application_date"])

    def test_rounding_uses_legal_half_away_from_zero(self):
        evaluate, _metadata = compile_expression(["round", ["var", "amount"]], {"amount": {"type": "float"}}, "int")
        self.assertEqual(evaluate({"amount": 2.5}), 3)
        self.assertEqual(evaluate({"amount": 3.5}), 4)
        self.assertEqual(evaluate({"amount": -2.5}), -3)

    def test_rounding_functions_have_integer_type(self):
        case = mini_case()
        fields = {row["name"]: row for row in case["input_fields"]}
        evaluate, metadata = compile_expression(["floor", ["var", "unrelated_income"]], fields, "int")
        self.assertEqual(metadata["type"], "int")
        self.assertEqual(evaluate({"unrelated_income": 12.75}), 12)

    def test_rule_field_must_be_supported_by_quoted_clause(self):
        case = mini_case()
        payload = valid_payload(case)
        payload["clauses"][1]["fields"] = []
        result = validate_compilation(payload, case)
        self.assertFalse(result["valid"])
        self.assertTrue(any("not supported by any quoted clause" in error for error in result["errors"]))

    def test_null_propagates_conservatively(self):
        case = mini_case()
        fields = {row["name"]: row for row in case["input_fields"]}
        evaluate, _metadata = compile_expression(
            ["if", ["ge", ["var", "weekly_hours"], 30], ["not", ["var", "sanctioned"]], None], fields, "bool"
        )
        self.assertIsNone(evaluate({"weekly_hours": 29, "sanctioned": False}))
        self.assertIs(evaluate({"weekly_hours": 30, "sanctioned": False}), True)
        self.assertIs(evaluate({"weekly_hours": 30, "sanctioned": True}), False)


if __name__ == "__main__":
    unittest.main()
