"""اختبارات اختيار/تشكيل أحدث قراءة رطوبة تربة (api.soil_telemetry) — offline.

يغطّي: اختيار الأحدث بـrecorded_at بصرف النظر عن ترتيب الإدخال، تجاهل القيم خارج
النطاق المعقول (٪) و NaN و recorded_at المفقود، إرجاع None على دفعة فارغة/بلا قراءة
صالحة، وتشكيل JSON (as_dict). لا قاعدة/لا شبكة.
"""

from datetime import UTC, datetime

from api.soil_telemetry import (
    SOIL_MOISTURE_MAX_PCT,
    SoilMoistureReading,
    pick_latest_soil_moisture,
    pick_root_zone_soil_moisture,
)


def _row(value, when, device_id="dev_x", unit="%"):
    return {"value": value, "recorded_at": when, "device_id": device_id, "unit": unit}


def _t(year, month, day, hour=0):
    return datetime(year, month, day, hour, tzinfo=UTC)


class TestPickLatest:
    def test_empty_returns_none(self):
        assert pick_latest_soil_moisture([]) is None

    def test_single_reading(self):
        r = pick_latest_soil_moisture([_row(42.5, _t(2026, 6, 1))])
        assert r is not None
        assert r.value_pct == 42.5
        assert r.recorded_at == _t(2026, 6, 1)

    def test_picks_most_recent_regardless_of_order(self):
        rows = [
            _row(20.0, _t(2026, 6, 1)),
            _row(55.0, _t(2026, 6, 5)),  # الأحدث
            _row(33.0, _t(2026, 6, 3)),
        ]
        r = pick_latest_soil_moisture(rows)
        assert r is not None
        assert r.value_pct == 55.0
        assert r.recorded_at == _t(2026, 6, 5)

    def test_ignores_out_of_range_values(self):
        # 150٪ و -5٪ خاطئتان؛ تُتجاهَلان فتبقى 30٪ رغم أنّها أقدم.
        rows = [
            _row(30.0, _t(2026, 6, 1)),
            _row(150.0, _t(2026, 6, 9)),
            _row(-5.0, _t(2026, 6, 8)),
        ]
        r = pick_latest_soil_moisture(rows)
        assert r is not None
        assert r.value_pct == 30.0

    def test_boundary_values_are_valid(self):
        r0 = pick_latest_soil_moisture([_row(0.0, _t(2026, 6, 1))])
        r100 = pick_latest_soil_moisture([_row(SOIL_MOISTURE_MAX_PCT, _t(2026, 6, 2))])
        assert r0 is not None and r0.value_pct == 0.0
        assert r100 is not None and r100.value_pct == 100.0

    def test_ignores_missing_recorded_at(self):
        rows = [_row(40.0, None), _row(35.0, _t(2026, 6, 1))]
        r = pick_latest_soil_moisture(rows)
        assert r is not None
        assert r.value_pct == 35.0

    def test_ignores_non_numeric_and_nan(self):
        rows = [
            _row("not-a-number", _t(2026, 6, 9)),
            _row(float("nan"), _t(2026, 6, 8)),
            _row(48.0, _t(2026, 6, 1)),
        ]
        r = pick_latest_soil_moisture(rows)
        assert r is not None
        assert r.value_pct == 48.0

    def test_all_invalid_returns_none(self):
        rows = [_row(200.0, _t(2026, 6, 1)), _row(None, _t(2026, 6, 2))]
        assert pick_latest_soil_moisture(rows) is None


class TestShaping:
    def test_as_dict_iso_timestamp(self):
        reading = SoilMoistureReading(
            value_pct=44.0, recorded_at=_t(2026, 6, 11, 9), device_id="dev_42", unit="%"
        )
        d = reading.as_dict()
        assert d["soil_moisture_pct"] == 44.0
        assert d["device_id"] == "dev_42"
        assert d["unit"] == "%"
        assert d["recorded_at"] == "2026-06-11T09:00:00+00:00"


def _band(value, when, top, bottom, unit="available_pct"):
    return {**_row(value, when, unit=unit), "depth_from_cm": top, "depth_to_cm": bottom}


class TestPickRootZone:
    def test_wet_surface_does_not_hide_a_dry_deep_layer(self):
        rows = [
            _band(85.0, _t(2026, 6, 5, 10), 0, 10),  # newest, after a light irrigation
            _band(22.0, _t(2026, 6, 5, 9), 40, 60),
            _band(60.0, _t(2026, 6, 4), 40, 60),  # older reading of the same band
        ]
        assert pick_latest_soil_moisture(rows).value_pct == 85.0
        r = pick_root_zone_soil_moisture(rows)
        assert (r.value_pct, r.depth_from_cm, r.depth_to_cm) == (22.0, 40.0, 60.0)

    def test_single_depth_is_unchanged(self):
        rows = [_row(20.0, _t(2026, 6, 1)), _row(55.0, _t(2026, 6, 5)), _row(33.0, _t(2026, 6, 3))]
        assert pick_root_zone_soil_moisture(rows) == pick_latest_soil_moisture(rows)
        assert pick_root_zone_soil_moisture([]) is None

    def test_a_stale_band_and_other_units_do_not_decide(self):
        rows = [
            _band(70.0, _t(2026, 6, 5, 10), 0, 10),
            _band(10.0, _t(2026, 5, 1), 40, 60),  # a retired sensor, a month old
            _band(5.0, _t(2026, 6, 5, 9), 20, 30, unit="vwc_pct"),  # not comparable
        ]
        r = pick_root_zone_soil_moisture(rows, max_age_s=3 * 3600)
        assert r.value_pct == 70.0


def test_daily_display_preserves_depth_identity_zero_and_declared_units():
    import asyncio
    from unittest.mock import AsyncMock

    from api.soil_telemetry import soil_moisture_day

    at = datetime(2024, 1, 3, 10, tzinfo=UTC)
    row = {
        "device_id": "d",
        "zone_id": "north",
        "observation_id": "a",
        "recorded_at": at,
        "received_at": at,
        "quality_status": "accepted",
        "calibration_id": "C",
        "value": 0,
        "unit": "vwc",
        "depth_from_cm": 0,
        "depth_to_cm": 10,
    }
    conn = AsyncMock()
    conn.fetch.return_value = [
        dict(
            row,
            observation_id="b",
            depth_declared=True,
            value=0.25,
            unit="m3/m3",
            depth_from_cm=20,
            depth_to_cm=40,
        ),
        dict(row, observation_id="other", calibration_id=" "),
        dict(row, unit="%"),
        dict(row, device_id=None),
        dict(row, depth_to_cm=0),
        dict(row, value=True),
        row,
    ]
    result = asyncio.run(soil_moisture_day(conn, "tenant", "field", at.date()))
    assert [s["depth_declared"] for s in result["samples"]] == [False, True]
    assert result["truncated"] is False
    assert [(s["depth_from_cm"], s["soil_moisture_pct"]) for s in result["samples"]] == [
        (0, 0),
        (20, 25),
    ]
    assert conn.fetch.await_args.args[1:3] == ("tenant", "field")
