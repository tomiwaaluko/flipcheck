import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.engine_worker import build_multi_situation, build_situation, jsonable, period_for_definition, scalar_output


class EngineWorkerTests(unittest.TestCase):
    def case(self):
        return {
            "case_id": "EW",
            "period": "2026-01",
            "input_fields": [
                {"name": "age", "entity": "person", "type": "int"},
                {"name": "state_code", "entity": "household", "type": "enum"},
                {"name": "filing_status", "entity": "tax unit", "type": "enum"},
            ],
            "output_variable": {"name": "age", "entity": "person", "type": "int"},
        }

    def test_period_matching_definition_units(self):
        self.assertEqual(period_for_definition("2026-01-15", "year"), "2026")
        self.assertEqual(period_for_definition("2026-01-15", "month"), "2026-01")
        self.assertEqual(period_for_definition("2026-01-15", "day"), "2026-01-15")
        self.assertEqual(period_for_definition("2026", "month"), "2026")

    def test_situation_places_values_on_normalized_entities(self):
        definitions = {name: SimpleNamespace(definition_period="year") for name in ("age", "state_code", "filing_status")}
        situation = build_situation(self.case(), {"age": 17, "state_code": "CA", "filing_status": "SINGLE"}, definitions)
        self.assertEqual(situation["people"]["p1"]["age"], {"2026": 17})
        self.assertEqual(situation["households"]["household"]["state_code"], {"2026": "CA"})
        self.assertEqual(situation["tax_units"]["tax_unit"]["filing_status"], {"2026": "SINGLE"})

    def test_multi_situation_gives_each_person_independent_groups(self):
        rows = [{"inputs": {"age": 17}}, {"inputs": {"age": 18}}]
        situation = build_multi_situation(self.case(), rows)
        self.assertEqual(set(situation["people"]), {"p0", "p1"})
        self.assertEqual(len(situation["households"]), 2)
        self.assertEqual(len(situation["tax_units"]), 2)
        self.assertEqual(situation["households"]["household0"]["members"], ["p0"])
        self.assertEqual(situation["households"]["household1"]["members"], ["p1"])

    def test_enum_array_like_values_decode_before_json(self):
        class FakeEnumArray:
            possible_values = object()

            def decode_to_str(self):
                return ["SINGLE"]

        self.assertEqual(jsonable(FakeEnumArray()), ["SINGLE"])
        self.assertEqual(scalar_output(jsonable(FakeEnumArray())), "SINGLE")


if __name__ == "__main__":
    unittest.main()
