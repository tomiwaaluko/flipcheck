import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.boundary import generate_candidates, select_labeled_households, variable_levels
from pipeline.expr import compile_expression


FIELDS = {
    "weekly_hours": {"name": "weekly_hours", "type": "int", "unit": "hours/week", "entity": "person", "definition": "hours"},
    "noncompliant": {"name": "noncompliant", "type": "bool", "unit": "", "entity": "person", "definition": "noncompliant"},
    "irrelevant_wage": {"name": "irrelevant_wage", "type": "float", "unit": "dollars/year", "entity": "person", "definition": "irrelevant"},
}


def one_fact_differences(left, right):
    return sum(left.get(name) != right.get(name) for name in set(left) | set(right))


class BoundaryTests(unittest.TestCase):
    def test_generates_and_labels_one_fact_threshold_transitions(self):
        rule = ["and", ["ge", ["var", "weekly_hours"], 30], ["not", ["var", "noncompliant"]]]
        evaluate, metadata = compile_expression(rule, FIELDS, "bool")
        candidates = generate_candidates(metadata["variables"], FIELDS, metadata["anchors"], metadata["enum_literals"])
        rows = select_labeled_households(candidates, evaluate, metadata["variables"], FIELDS, metadata["anchors"], limit=20)
        self.assertGreater(len(rows), 0)
        self.assertLessEqual(len(rows), 20)
        self.assertTrue(all("irrelevant_wage" not in row["inputs"] for row in rows))

        index = {tuple(sorted(row["inputs"].items())): row for row in rows}
        transition_found = False
        for left in rows:
            for right in rows:
                if left is right or one_fact_differences(left["inputs"], right["inputs"]) != 1:
                    continue
                if left["inputs"].get("weekly_hours") in {29, 30} and right["inputs"].get("weekly_hours") in {29, 30}:
                    if left["expected"] != right["expected"]:
                        transition_found = True
        self.assertTrue(transition_found, rows)
        self.assertTrue(all(row["expected"] in {True, False} for row in rows))

    def test_constant_rule_conservatively_produces_no_households(self):
        evaluate, metadata = compile_expression(True, FIELDS, "bool")
        candidates = generate_candidates(metadata["variables"], FIELDS, metadata["anchors"], metadata["enum_literals"])
        rows = select_labeled_households(candidates, evaluate, metadata["variables"], FIELDS, metadata["anchors"])
        self.assertEqual(rows, [])

    def test_large_grid_generation_is_deterministic(self):
        fields = dict(FIELDS)
        for index in range(8):
            fields[f"n{index}"] = {"name": f"n{index}", "type": "int", "unit": "count", "entity": "person", "definition": "numeric"}
        variables = [f"n{index}" for index in range(8)]
        anchors = {name: [5.0] for name in variables}
        first = generate_candidates(variables, fields, anchors, {}, max_full_product=10, structured_sample_size=200)
        second = generate_candidates(variables, fields, anchors, {}, max_full_product=10, structured_sample_size=200)
        self.assertEqual(first, second)
        self.assertLessEqual(len(first), 200)
        self.assertTrue(any(any(row[name] != 4 for name in variables) for row in first), "expected non-base boundary values")

    def test_sub_tolerance_numeric_transition_is_not_enough(self):
        fields = {"income": {"name": "income", "type": "float", "unit": "dollars/month", "entity": "person", "definition": "income"}}
        rule = ["if", ["ge", ["var", "income"], 100], 0.5, 0]
        evaluate, metadata = compile_expression(rule, fields, "float")
        candidates = generate_candidates(metadata["variables"], fields, metadata["anchors"], metadata["enum_literals"])
        rows = select_labeled_households(candidates, evaluate, metadata["variables"], fields, metadata["anchors"])
        self.assertEqual(rows, [])

    def test_enum_values_are_read_from_public_definition_text(self):
        spec = {"name": "living_with", "type": "enum", "unit": "", "entity": "person", "definition": "Values include 'alone', 'parent', 'parental_control', 'unknown'."}
        levels = variable_levels("living_with", spec, {}, {"living_with": ["parent"]})
        self.assertIn("alone", levels)
        self.assertIn("parental_control", levels)

    def test_rule_mentioned_enum_literals_are_not_crowded_out(self):
        definition = "Values include " + ", ".join(repr(value) for value in ["AK", "AL", "AR", "AZ", "CA", "CO"]) + "."
        spec = {"name": "state_code", "type": "enum", "unit": "", "entity": "household", "definition": definition}
        levels = variable_levels("state_code", spec, {}, {"state_code": ["NY"]})
        self.assertEqual(levels[0], "NY")

    def test_cross_reference_arithmetic_uses_constants_as_fallback_anchors(self):
        fields = {
            "hours": {"name": "hours", "type": "int", "unit": "hours/week", "entity": "person", "definition": "hours"},
            "wage": {"name": "wage", "type": "float", "unit": "dollars/hour", "entity": "person", "definition": "wage"},
        }
        rule = ["ge", ["mul", ["var", "hours"], ["var", "wage"]], 1000]
        evaluate, metadata = compile_expression(rule, fields, "bool")
        self.assertEqual(metadata["anchors"], {})
        candidates = generate_candidates(
            metadata["variables"], fields, metadata["anchors"], metadata["enum_literals"], fallback_anchors=metadata["constants"]
        )
        self.assertTrue(any(row["hours"] == 999 for row in candidates))
        rows = select_labeled_households(candidates, evaluate, metadata["variables"], fields, metadata["anchors"])
        self.assertTrue(rows)

    def test_numeric_output_boundaries_are_labelled(self):
        fields = {"income": {"name": "income", "type": "float", "unit": "dollars/month", "entity": "person", "definition": "income"}}
        rule = ["if", ["ge", ["var", "income"], 100], 25, 0]
        evaluate, metadata = compile_expression(rule, fields, "float")
        candidates = generate_candidates(metadata["variables"], fields, metadata["anchors"], metadata["enum_literals"])
        rows = select_labeled_households(candidates, evaluate, metadata["variables"], fields, metadata["anchors"])
        self.assertIn({"inputs": {"income": 100}, "expected": 25, "quote": ""}, rows)
        self.assertTrue(any(row["expected"] == 0 for row in rows))


if __name__ == "__main__":
    unittest.main()
