"""SD-R2 field-context contract. No synthetic evidence is called live acceptance."""

import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))

from api.seed_and_practices import (  # noqa: E402
    DEPTH_PROCEDURE,
    FIELD_SQL,
    HOLD_REASONS_AR,
    MAX_AGE_S,
    OBSERVATION_SQL,
    SEASON_SQL,
    SURFACE_REFERENCE,
    _crop_from_season,
    evaluate_observation,
)

NOW = datetime(2026, 12, 27, tzinfo=UTC)
TENANT = "0b6d2d50-6374-4db4-b755-292ee8c47e15"
FIELD = "field-1"
SEASON = "season-1"


def sample(**changes):
    return {
        "observation_id": "ob-1",
        "tenant_id": TENANT,
        "field_id": FIELD,
        "zone_id": None,
        "property": "soil_moisture",
        "value_json": "0.21",
        "unit": "m3/m3",
        "depth_from_cm": 0,
        "depth_to_cm": 5,
        "observed_at": NOW - timedelta(minutes=10),
        "received_at": NOW - timedelta(minutes=5),
        "source_type": "sensor",
        "source_id": "sensor-1",
        "procedure_id": None,
        "calibration_id": "cal-1",
        "quality_status": "accepted",
        "confidence": 0.9,
        "quality_flags_json": "[]",
        "season_id": None,
        "surface_reference": None,
        **changes,
    }


def evaluate(row):
    return evaluate_observation(row, now=NOW, tenant_id=TENANT, field_id=FIELD, season_id=SEASON)


def test_what_the_soil_service_stores_is_what_this_reader_takes_as_a_record(monkeypatch):
    """The writer and the reader live in two services and share no code: one row through both."""
    from shared.contracts.soil import SoilObservation

    soil = Path(__file__).resolve().parents[1] / "services/soil-service"
    monkeypatch.syspath_prepend(str(soil))
    for name in ("seed_placement", "soil_store", "profile_composer"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import seed_placement

    try:
        stored = seed_placement.placement_record(
            SoilObservation(
                tenant_id=TENANT,
                field_id=FIELD,
                property="sowing_depth",
                value=3.1,
                unit="cm",
                depth_from_cm=0,
                depth_to_cm=10,
                observed_at=NOW - timedelta(days=9),
                source_type="field",
                source_id="row 4",
                procedure_id=DEPTH_PROCEDURE,
                idempotency_key="k",
                provenance={"season_id": SEASON, "surface_reference": SURFACE_REFERENCE},
            ),
            "u-1",
            now=NOW,
        )
    finally:
        for name in ("seed_placement", "soil_store", "profile_composer"):
            sys.modules.pop(name, None)
    row = stored.model_dump(mode="python") | {
        "source_type": stored.source_type.value,
        "quality_status": stored.quality_status.value,
        "value_json": json.dumps(stored.value),
        "quality_flags_json": json.dumps(stored.quality_flags),
        **{
            k: stored.provenance.get(k)
            for k in ("season_id", "surface_reference", "custody_status")
        },
    }
    told = evaluate(row)
    assert (told["value"], told["status"], told["reasons"]) == (31.0, "recorded_context", [])
    assert told["custody_status"] == "authenticated_operator_report_unverified"
    assert told["physical_verification"] is False
    # A seed at the very bottom of the hole: 0.57 cm * 10 is a hair below 5.7 mm.
    bottom = evaluate(row | {"value_json": "5.7", "depth_to_cm": 0.57})
    assert (bottom["status"], bottom["reasons"]) == ("recorded_context", [])
    # Whatever an older record says of itself, nobody is named and nothing is verified.
    for claim in (None, "verified", ["authenticated_operator_report_unverified"]):
        old = evaluate(row | {"custody_status": claim, "physical_verification": True})
        assert old["custody_status"] == "legacy_report_unverified"
        assert old["physical_verification"] is False
    assert "custody_status" not in evaluate(sample())


class ObservationTests(unittest.TestCase):
    def test_fraction_to_vwc_and_no_decision(self):
        record = evaluate(sample())
        self.assertEqual((record["value"], record["unit"]), (21.0, "vwc_pct"))
        self.assertEqual((record["depth_from_mm"], record["depth_to_mm"]), (0.0, 50.0))
        self.assertEqual(record["status"], "recorded_context")
        self.assertFalse(record["decision_eligible"])
        self.assertEqual(record["valid_until"], (NOW + timedelta(hours=3, minutes=50)).isoformat())

    def test_a_share_is_told_without_the_machines_tail(self):
        self.assertEqual(evaluate(sample(value_json="0.29"))["value"], 29.0)

    def test_available_water_is_not_suitability(self):
        record = evaluate(sample(unit="available_pct", value_json="66"))
        self.assertEqual(record["unit"], "available_pct")
        self.assertFalse(record["decision_eligible"])

    def test_quality_age_units_depth_and_calibration(self):
        for changes, reason in [
            ({"unit": "%"}, "value_or_unit_unproven"),
            ({"value_json": "true"}, "value_or_unit_unproven"),
            ({"value_json": "1.1"}, "value_or_unit_unproven"),
            ({"value_json": "NaN"}, "value_or_unit_unproven"),
            ({"depth_to_cm": 30}, "depth_band_not_seedbed"),
            ({"calibration_id": None}, "calibration_missing"),
            ({"confidence": 0}, "confidence_unproven"),
            ({"source_id": None}, "direct_source_unproven"),
            ({"source_id": " "}, "direct_source_unproven"),
            ({"calibration_id": " "}, "calibration_missing"),
            ({"source_type": "model"}, "direct_source_unproven"),
            ({"quality_status": "uncalibrated"}, "quality_not_accepted"),
            ({"quality_flags_json": '["suspected_drift"]'}, "quality_flags_present_or_unknown"),
            ({"observed_at": NOW - timedelta(hours=5)}, "stale"),
            ({"observed_at": NOW + timedelta(seconds=301)}, "timestamp_inconsistent"),
            ({"received_at": NOW + timedelta(seconds=301)}, "timestamp_inconsistent"),
            ({"received_at": NOW - timedelta(minutes=16)}, "timestamp_inconsistent"),
            ({"source_type": "field", "procedure_id": None}, "procedure_missing"),
            ({"source_type": "laboratory", "procedure_id": " "}, "procedure_missing"),
            ({"observed_at": NOW.replace(tzinfo=None)}, "timestamp_unproven"),
        ]:
            with self.subTest(changes=changes):
                record = evaluate(sample(**changes))
                self.assertIn(reason, record["reasons"])
                self.assertEqual(record["status"], "unverified_context")
                self.assertFalse(record["decision_eligible"])
                json.dumps(record, allow_nan=False)

    def test_two_clocks_may_differ_a_little(self):
        for changes in (
            {"observed_at": NOW + timedelta(seconds=299), "received_at": NOW},
            {"received_at": NOW + timedelta(seconds=299)},
            {"received_at": NOW - timedelta(minutes=14)},
        ):
            record = evaluate(sample(**changes))
            self.assertEqual((record["status"], record["reasons"]), ("recorded_context", []))
            self.assertGreaterEqual(record["age_s"], 0)

    def test_rejected_foreign_rows_excluded(self):
        for changes in (
            {"quality_status": "rejected"},
            {"tenant_id": "foreign"},
            {"field_id": "other"},
        ):
            self.assertIsNone(evaluate(sample(**changes)))

    def test_actual_placement_record_convention(self):
        row = sample(
            property="sowing_depth",
            value_json="3.0",
            unit="cm",
            source_type="field",
            procedure_id=DEPTH_PROCEDURE,
            season_id=SEASON,
            surface_reference=SURFACE_REFERENCE,
            calibration_id=None,
        )
        result = evaluate(row)
        self.assertEqual((result["value"], result["unit"]), (30.0, "mm"))
        self.assertEqual(result["status"], "recorded_context")
        self.assertFalse(result["decision_eligible"])
        for change in (
            {"season_id": "old"},
            {"surface_reference": "canopy"},
            {"procedure_id": None},
            {"source_type": "sensor"},
            {"value_json": "0.3", "unit": "%"},
            {"value_json": "8.0"},
        ):
            self.assertEqual(evaluate({**row, **change})["status"], "unverified_context")

    def test_conductivity_not_conflated(self):
        sensor = evaluate(sample(property="ec", unit="dS/m", value_json="1.5"))
        self.assertEqual(sensor["property"], "bulk_ec")
        laboratory = sample(
            property="ec",
            source_type="laboratory",
            procedure_id="lab",
            unit="dS/m",
            value_json="1.5",
        )
        self.assertIn("ece_extraction_method_unproven", evaluate(laboratory)["reasons"])
        saturated = evaluate({**laboratory, "method_code": "saturated_paste"})
        self.assertEqual(saturated["status"], "recorded_context")
        self.assertEqual(saturated["property"], "ec")
        self.assertFalse(saturated["decision_eligible"])


class AgeTests(unittest.TestCase):
    """A sensor speaks for hours; what does not change in a season is not stale by evening."""

    placed = {
        "property": "sowing_depth",
        "value_json": "3.0",
        "unit": "cm",
        "source_type": "field",
        "procedure_id": DEPTH_PROCEDURE,
        "season_id": SEASON,
        "surface_reference": SURFACE_REFERENCE,
    }
    texture = {
        "property": "texture",
        "value_json": '"loam"',
        "unit": "class",
        "source_type": "laboratory",
        "procedure_id": "lab",
    }
    ece = {
        "property": "ec",
        "value_json": "1.5",
        "unit": "dS/m",
        "source_type": "laboratory",
        "procedure_id": "lab",
        "method_code": "saturated_paste",
    }

    def aged(self, changes, days):
        when = {"observed_at": NOW - timedelta(days=days), "received_at": NOW - timedelta(days=1)}
        return evaluate(sample(**changes, **when))

    def test_what_does_not_change_stays(self):
        for changes in (self.placed, self.texture):
            record = self.aged(changes, 90)
            self.assertEqual((record["status"], record["valid_until"]), ("recorded_context", None))

    def test_laboratory_salinity_lasts_a_year(self):
        self.assertEqual(self.aged(self.ece, 364)["status"], "recorded_context")
        self.assertEqual(self.aged(self.ece, 366)["reasons"], ["stale"])
        self.assertEqual(MAX_AGE_S["ec"], 365 * 86400)


class SeasonResolutionTests(unittest.TestCase):
    def test_exact_single_resolved_crop(self):
        self.assertEqual(_crop_from_season([{"crops": '["wheat"]'}]), ("wheat", None))

    def test_missing_ambiguous_or_unresolved_season(self):
        for seasons in (
            [],
            [{"crops": ["wheat", "maize"]}],
            [{"crops": ["unknown"]}],
            [{"crops": ["wheat"]}] * 2,
        ):
            crop_id, issue = _crop_from_season(seasons)
            self.assertIsNone(crop_id)
            self.assertIsNotNone(issue)

    def test_sql_shape_is_not_db_enforcement_proof(self):
        for sql in (FIELD_SQL, SEASON_SQL, OBSERVATION_SQL):
            self.assertIn("field_id = $1", sql)
            self.assertIn("tenant_id = $2::uuid", sql)
        self.assertIn("NOT EXISTS", OBSERVATION_SQL)


if __name__ == "__main__":
    unittest.main()
