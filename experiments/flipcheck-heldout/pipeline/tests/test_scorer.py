import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.schema import household_fingerprint
from pipeline.scorer import release_rows_for_adjudication, score_households, score_positive_control, values_match


def engine_row(inputs, output, status="ok"):
    return {household_fingerprint(inputs): {"status": status, "output": output, "message": ""}}


class ScorerTests(unittest.TestCase):
    def test_match_rules(self):
        self.assertTrue(values_match(True, True, "bool"))
        self.assertFalse(values_match(True, 1, "bool"))
        self.assertTrue(values_match("CA", "CA", "enum"))
        self.assertFalse(values_match("CA", "NY", "enum"))
        self.assertTrue(values_match(100, 101, "float"))
        self.assertTrue(values_match(100, 99, "int"))
        self.assertFalse(values_match(100, 101.1, "float"))

    def test_defect_exposure_and_fixed_false_candidate(self):
        good = {"inputs": {"hours": 30}, "expected": True, "quote": "q"}
        bad = {"inputs": {"hours": 29}, "expected": True, "quote": "q"}
        buggy = {}
        fixed = {}
        buggy.update(engine_row(good["inputs"], False))
        buggy.update(engine_row(bad["inputs"], False))
        fixed.update(engine_row(good["inputs"], True))
        fixed.update(engine_row(bad["inputs"], False))
        scored = score_households([good, bad], {"buggy": buggy, "fixed": fixed}, "bool")
        self.assertTrue(scored["defect_exposed"])
        self.assertEqual(len(scored["false_flag_candidates"]), 1)
        rows = release_rows_for_adjudication(scored, case_id="R", run_index=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["release"], "fixed")
        self.assertNotIn("arm", rows[0])

    def test_rejected_engine_household_is_dropped_not_flagged(self):
        household = {"inputs": {"hours": 30}, "expected": True, "quote": "q"}
        pinned = engine_row(household["inputs"], None, status="rejected")
        scored = score_households([household], {"pinned": pinned}, "bool")
        self.assertEqual(scored["counts"]["dropped_rejected"], 1)
        self.assertEqual(scored["counts"]["pinned_flags"], 0)
        self.assertEqual(scored["false_flag_candidates"], [])

    def test_rejection_in_one_release_drops_whole_comparison(self):
        household = {"inputs": {"hours": 30}, "expected": True, "quote": "q"}
        buggy = engine_row(household["inputs"], None, status="rejected")
        fixed = engine_row(household["inputs"], False)
        scored = score_households([household], {"buggy": buggy, "fixed": fixed}, "bool")
        self.assertEqual(scored["counts"]["dropped_rejected"], 1)
        self.assertEqual(scored["counts"]["fixed_flags"], 0)
        self.assertFalse(scored["defect_exposed"])
        self.assertEqual(scored["false_flag_candidates"], [])

    def test_expected_null_is_not_scored_as_flag(self):
        household = {"inputs": {"hours": 30}, "expected": None, "quote": "q"}
        pinned = engine_row(household["inputs"], False)
        scored = score_households([household], {"pinned": pinned}, "bool")
        self.assertEqual(scored["counts"]["expected_unknown"], 1)
        self.assertEqual(scored["counts"]["pinned_flags"], 0)

    def test_positive_control_uses_fake_engine_outputs(self):
        inputs = {"hours": 80}
        buggy = engine_row(inputs, False)
        fixed = engine_row(inputs, True)
        result = score_positive_control(inputs, {"buggy": False, "fixed": True}, {"buggy": buggy, "fixed": fixed}, "bool")
        self.assertTrue(result["ok"], result)
        result = score_positive_control(inputs, {"buggy": False, "fixed": True}, {"buggy": buggy, "fixed": buggy}, "bool")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
