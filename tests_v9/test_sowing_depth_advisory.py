"""SD-R1 independent unit assertions; usable with pytest or stdlib unittest."""

import json
import sys
import unittest
from pathlib import Path

# Same platform source root convention as tests_v9/test_roadmap_phase23.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
try:
    import pytest
except ModuleNotFoundError:  # standalone standard-library replay
    pass
else:
    pytestmark = pytest.mark.unit

from api.seed_and_practices import crop_sowing_depth, sowing_depth  # noqa: E402
from core.crop_cards.loader import list_crop_cards, load_crop_card, validate_crop_card  # noqa: E402
from core.mcp_tool_registry import _find_forbidden_keys  # noqa: E402

from shared.agronomy.sowing_depth import screen_depth, validate_establishment  # noqa: E402
from shared.ai.recommendation_runtime.decision_contracts import (  # noqa: E402
    DecisionContractViolation,
    assert_no_decision_keys,
)
from shared.precision_agriculture.phase6_intelligence import generate_prescription_map  # noqa: E402


class SowingDepthTests(unittest.TestCase):
    def test_legacy_compatibility_and_advisory(self):
        for precision, expected in ((False, 20), (True, 8)):
            r = sowing_depth(4, precision)
            self.assertEqual(r["recommended_depth_mm"], expected)
            self.assertEqual(r["status"], "legacy_educational")
            self.assertFalse(r["operational_eligible"])

    def test_invalid_legacy_values(self):
        for v in (0, -1, 101, float("nan"), float("inf"), -float("inf"), True, None, "bad"):
            with self.subTest(v=v):
                r = sowing_depth(v)
                self.assertFalse(r["supported"])
                self.assertFalse(r["operational_eligible"])
                json.dumps(r, allow_nan=False)

    def test_six_reference_cards(self):
        expected = {
            "wheat": (20, 40),
            "barley": (20, 30),
            "maize": (38, 51),
            "sorghum": (30, 40),
            "millet": (20, 30),
            "sesame": (13, 25),
        }
        for crop, (a, b) in expected.items():
            with self.subTest(crop=crop):
                r = crop_sowing_depth(crop)
                self.assertEqual(r["reference_range_mm"], {"min": a, "max": b})
                self.assertEqual(r["status"], "reference_only")
                self.assertIsNone(r["recommended_depth_mm"])
                self.assertTrue(r["source"])

    def test_all_existing_cards_validate(self):
        for crop in list_crop_cards():
            with self.subTest(crop=crop):
                self.assertTrue(validate_crop_card(load_crop_card(crop))["valid"])

    def test_intersection(self):
        r = crop_sowing_depth("maize", moisture_from_mm=40, moisture_to_mm=60, seedbed_risk="clear")
        self.assertEqual(r["candidate_range_mm"], {"min": 40, "max": 51})
        self.assertEqual(r["status"], "advisory_candidate")
        self.assertIsNone(r["recommended_depth_mm"])
        self.assertFalse(r["operational_eligible"])

    def test_no_intersection_or_touching(self):
        for a, b in ((60, 70), (0, 37), (51, 60), (0, 38)):
            r = crop_sowing_depth(
                "maize", moisture_from_mm=a, moisture_to_mm=b, seedbed_risk="clear"
            )
            self.assertEqual(r["status"], "no_suitable_interval")
            self.assertIsNone(r["candidate_range_mm"])

    def test_risk_blocks_candidate(self):
        for risk, status in (("adverse", "blocked"), ("unknown", "reference_only")):
            r = crop_sowing_depth(
                "wheat", moisture_from_mm=25, moisture_to_mm=40, seedbed_risk=risk
            )
            self.assertEqual(r["status"], status)
            self.assertIsNone(r["candidate_range_mm"])

    def test_invalid_moisture(self):
        for a, b in (
            (None, 40),
            (20, None),
            (40, 20),
            (20, 20),
            (-1, 30),
            (0, 1001),
            (float("nan"), 30),
            (0, float("inf")),
            (True, 30),
        ):
            r = crop_sowing_depth("wheat", moisture_from_mm=a, moisture_to_mm=b)
            self.assertEqual(r["status"], "invalid_input")
            json.dumps(r, allow_nan=False)

    def test_unknown_crop_and_path_traversal(self):
        for crop in ("unknown", "../wheat", "", "Wheat"):
            r = crop_sowing_depth(crop)
            self.assertEqual(r["status"], "unsupported_reference")
            self.assertIsNone(r["recommended_depth_mm"])

    def test_variety_missing_specific_reference(self):
        r = crop_sowing_depth(
            "wheat",
            variety_id="wheat_aziz",
            moisture_from_mm=25,
            moisture_to_mm=40,
            seedbed_risk="clear",
        )
        self.assertEqual(r["variety_status"], "crop_reference_only")
        self.assertEqual(r["status"], "reference_only")
        self.assertIsNone(r["candidate_range_mm"])

    def test_mismatched_variety_refused(self):
        r = crop_sowing_depth("maize", variety_id="wheat_aziz")
        self.assertEqual(r["variety_status"], "unknown_or_mismatched")
        self.assertFalse(r["supported"])

    def test_texture_never_applies_unvalidated_multiplier(self):
        for texture in ("sand", "loam", "silt", "clay", "unknown"):
            r = crop_sowing_depth("wheat", soil_texture=texture)
            self.assertEqual(r["reference_range_mm"], {"min": 20, "max": 40})
            self.assertIsNone(r["candidate_range_mm"])

    def test_invalid_categories(self):
        self.assertEqual(
            crop_sowing_depth("wheat", soil_texture="invented")["status"], "invalid_input"
        )
        self.assertEqual(
            crop_sowing_depth("wheat", seedbed_risk="invented")["status"], "invalid_input"
        )

    def test_invalid_reference(self):
        valid = load_crop_card("wheat")["establishment"]
        for invalid in (
            None,
            {},
            {**valid, "source": ""},
            {**valid, "scope": ""},
            {**valid, "calibration_status": "qualified"},
            {**valid, "sowing_depth_mm": {"min": True, "max": 40}},
            {**valid, "sowing_depth_mm": {"min": 60, "max": 40}},
            {**valid, "sowing_depth_mm": {"min": 10, "max": float("inf")}},
        ):
            self.assertTrue(validate_establishment(invalid))
            self.assertEqual(screen_depth(invalid)["status"], "unsupported_reference")

    def test_decision_keys_nested_refused(self):
        for key in (
            "seed_depth",
            "seed_depth_mm",
            "sowing_depth",
            "sowing_depth_mm",
            "target_depth_mm",
            "recommended_depth_mm",
        ):
            with self.assertRaises(DecisionContractViolation):
                assert_no_decision_keys({"evidence": [{key: 30}]})
            self.assertTrue(_find_forbidden_keys({"evidence": [{key: 30}]}))

    def test_no_depth_as_seed_rate(self):
        for key in (
            "seed_depth",
            "sowing_depth",
            "depth_mm",
            "seed_depth_mm",
            "sowing_depth_mm",
            "target_depth_mm",
            "recommended_depth_mm",
        ):
            with self.assertRaises(ValueError):
                generate_prescription_map([], crop="wheat", prescription_type=key)
        self.assertEqual(
            generate_prescription_map([], crop="wheat", prescription_type="seed")["unit"], "kg/ha"
        )

    def test_no_operational_result_grid(self):
        for crop in ("wheat", "barley", "maize", "sorghum", "millet", "sesame"):
            block = load_crop_card(crop)["establishment"]
            for a in range(0, 101, 5):
                for b in range(a + 5, 121, 5):
                    r = screen_depth(
                        block, moisture_from_mm=a, moisture_to_mm=b, seedbed_risk="clear"
                    )
                    self.assertFalse(r["operational_eligible"])
                    self.assertIsNone(r["recommended_depth_mm"])
                    if r["candidate_range_mm"]:
                        c = r["candidate_range_mm"]
                        ref = r["reference_range_mm"]
                        self.assertTrue(
                            max(a, ref["min"]) <= c["min"] < c["max"] <= min(b, ref["max"])
                        )


if __name__ == "__main__":
    unittest.main()
