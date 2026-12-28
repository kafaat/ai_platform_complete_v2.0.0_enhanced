"""Tests for sensor intake: validates IoT/manual sensor readings, no invention,
physical range enforcement, sensor as INDICATION not EVIDENCE (medium ceiling)."""

from datetime import datetime

import pytest
from core.sensor_intake import ingest_batch, ingest_reading


class TestValidation:
    def test_valid_reading_accepted(self):
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type="soil_moisture", value=35.5)
        assert r.accepted
        assert r.observation["confidence"] == "medium"
        assert r.observation["source"] == "sensor"

    def test_none_value_rejected_explicitly(self):
        # CRITICAL: لا اختراع — None → رفض صريح
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type="soil_moisture", value=None)
        assert not r.accepted
        assert "معطّل" in r.rejection_reason_ar or "فارغ" in r.rejection_reason_ar

    def test_out_of_range_rejected(self):
        # CRITICAL: قيمة جنونية = حسّاس معطّل، لا قياس
        r = ingest_reading(
            tenant_id="t1", field_id="f1", sensor_type="soil_temperature", value=500.0
        )
        assert not r.accepted

    def test_negative_humidity_rejected(self):
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type="air_humidity", value=-10)
        assert not r.accepted

    def test_unknown_sensor_type_rejected(self):
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type="alien_sensor", value=5)
        assert not r.accepted

    def test_sensor_ceiling_is_medium_not_high(self):
        # CRITICAL: الحسّاس قرينة قويّة، لا دليل مخبري — سقف medium
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type="soil_ec", value=2.5)
        assert r.observation["confidence"] == "medium"
        # ليس high (المختبر فقط high)

    @pytest.mark.parametrize("stamp", [None, ""])
    def test_missing_timestamp_warns(self, stamp):
        # تحذير لا رفض — ووقت الاستقبال لا يُسمّى وقت قياس، والفارغُ غائب
        r = ingest_reading(
            tenant_id="t1",
            field_id="f1",
            sensor_type="soil_moisture",
            value=40,
            timestamp_iso=stamp,
        )
        assert r.accepted
        assert any("طابع زمني" in w for w in r.warnings_ar)
        assert "measured_at" not in r.observation
        assert datetime.fromisoformat(r.observation["received_at"]).tzinfo is not None

    @pytest.mark.parametrize(
        ("stamp", "accepted"),
        [
            ("2026-12-01T06:00:00Z", True),
            ("2026-12-01T09:00:00+03:00", True),
            ("2026-12-01T06:00:00", False),
            ("أمس", False),
            ("2999-01-01T00:00:00Z", False),
        ],
    )
    def test_a_time_that_cannot_be_the_measurement_time_is_refused(self, stamp, accepted):
        r = ingest_reading(
            tenant_id="t1", field_id="f1", sensor_type="soil_ec", value=2, timestamp_iso=stamp
        )
        assert r.accepted is accepted
        if accepted:
            assert r.observation["measured_at"] == stamp and "received_at" not in r.observation
            assert r.warnings_ar == []

    @pytest.mark.parametrize(
        ("kind", "value", "unit", "stored"),
        [
            ("soil_temperature", 50.0, "°F", 10.0),
            ("air_temperature", 14.0, "F", -10.0),
            ("air_temperature", 293.15, "K", 20.0),
            ("air_temperature", 20.0, "C", 20.0),
            ("soil_ec", 2500.0, "µS/cm", 2.5),
            ("soil_ec", 2500.0, "uS/cm", 2.5),
            ("soil_ec", 2.5, "mS/cm", 2.5),
            ("soil_ec", 2.5, "ds/m", 2.5),
            ("soil_moisture", 0.3, "m3/m3", None),  # a fraction is not 0.3 %
            ("rainfall", 1.0, "inch", None),
            ("wind_speed", 20.0, "km/h", None),
            ("soil_temperature", 500.0, "°F", None),  # converted first, then out of range
        ],
    )
    def test_the_number_is_stored_in_the_unit_it_is_said_to_be_in(self, kind, value, unit, stored):
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type=kind, value=value, unit=unit)
        assert r.accepted is (stored is not None)
        if r.accepted:
            assert r.observation["value"] == pytest.approx(stored)
            assert any("حُوّلت" in w for w in r.warnings_ar) is (value != stored or unit == "mS/cm")


class TestObservationOutput:
    def test_maps_to_correct_observable_id(self):
        r = ingest_reading(tenant_id="t1", field_id="f1", sensor_type="soil_ec", value=3.0)
        assert r.observation["observable_id"] == "soil_ec_ds_m"

    def test_geo_tag_preserved(self):
        r = ingest_reading(
            tenant_id="t1", field_id="f1", sensor_type="soil_moisture", value=40, lon=44.5, lat=16.2
        )
        assert r.observation["lon"] == 44.5
        assert r.observation["lat"] == 16.2


class TestBatchIngest:
    def test_batch_separates_accepted_and_rejected(self):
        result = ingest_batch(
            [
                {"tenant_id": "t1", "field_id": "f1", "sensor_type": "soil_moisture", "value": 40},
                {"tenant_id": "t1", "field_id": "f1", "sensor_type": "soil_moisture", "value": -5},
                {"tenant_id": "t1", "field_id": "f1", "sensor_type": "air_humidity", "value": 70},
            ]
        )
        assert result["accepted_count"] == 2
        assert result["rejected_count"] == 1
        assert len(result["observations"]) == 2

    def test_missing_required_field_rejected_gracefully(self):
        # حقل ناقص لا يُسقط الدفعة كلّها
        result = ingest_batch(
            [
                {"value": 40},  # ناقص tenant_id, field_id, sensor_type
                {"tenant_id": "t1", "field_id": "f1", "sensor_type": "soil_moisture", "value": 35},
            ]
        )
        assert result["accepted_count"] == 1
        assert result["rejected_count"] == 1
