"""Reference example, sensitivity and isolation of read-only scientific outputs."""

import asyncio
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_weather_station_archive_live_pg import archive  # noqa: F401

pytestmark = pytest.mark.unit
_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from api import field_readiness as science  # noqa: E402
from core.canonical_field_state import DecisionScopeMismatch  # noqa: E402

# FAO Irrigation and Drainage Paper 56, example 18 (Brussels, 6 July).
# RH is the daily equivalent of ea=1.409 kPa, rounded to archive resolution.
DAY = date(2025, 7, 6)
SITE = {"lat": 50.8, "lon": 4.35, "elevation_m": 100.0}
REPORT = {
    "schema": "station_daily_pm_v1",
    "obs_date": DAY.isoformat(),
    "tmin_c": 12.3,
    "tmax_c": 21.5,
    "solar_rad_mj_m2": 22.07,
    "rh_mean_pct": 70.56,
    "wind_2m_ms": 2.078,
    "calibration_id": "CAL-1",
}
NOW = datetime(2025, 7, 7, 12, tzinfo=UTC)


def _fact(unit, source="owner", **values):
    return dict(unit=unit, source=source, values=values)


def _values(analysis):
    return {o["key"]: o["value"] for o in analysis["outputs"]}


def _verify(archive, **overrides):
    importer, bind, sign = archive
    report = {**bind(str(uuid4()), "field", "station"), **REPORT, **overrides}
    return importer._station_pm_product(importer._verified_report(*sign(report)), SITE)


def _run(*, enabled=None, season="season", drop=()):
    scope = SimpleNamespace(field_id="field", season_id=season)
    inputs = SimpleNamespace(scope=scope, enabled_ids=enabled)
    observed = {
        "S8": _fact("%", sand_pct=40, clay_pct=20, silt_pct=40),
        "S1": _fact("%VWC", "auto", value=18.5),
        "S9": _fact("cm", "manual", value=60),
        "O5": _fact("ha", value=2),
        "I1": _fact("m3", "manual", value=130),
    }
    facts = {
        "field_id": "field",
        "season_id": "season",
        "facts_id": "sample",
        "observed": {k: v for k, v in observed.items() if k not in drop},
    }
    assessment = science.scientific_assessment(inputs, facts)
    return {analysis["engine"]: analysis for analysis in assessment["analyses"]}


def test_signed_fao56_example_18_is_archived_and_follows_humidity(archive):
    product = _verify(archive)
    assert product["status"] == "available"
    assert product["product"]["et0_mm"] == pytest.approx(3.9, abs=0.05)
    drier = _verify(archive, rh_mean_pct=40)
    assert drier["product"]["et0_mm"] > product["product"]["et0_mm"]


def test_each_calculation_reads_only_its_own_facts():
    result = _run()
    # The station reference waits for a calibrated, bound device (ADR-0065): no row stands for it.
    assert set(result) == {"soil_water_capacity", "irrigation_depth"}
    assert all(item["status"] == "available" for item in result.values())
    soil = _values(result["soil_water_capacity"])
    assert soil["fc_pct"] == 25 and soil["wp_pct"] == 10
    assert soil["capacity_per_m"] == 150 and soil["profile_capacity_mm"] == 90
    assert soil["vwc_minus_fc"] == -6.5
    assert _values(result["irrigation_depth"]) == {"gross_depth_mm": 6.5}

    without_volume = _run(drop={"I1"})
    assert without_volume["irrigation_depth"]["status"] != "available"
    assert without_volume["irrigation_depth"]["outputs"] == []
    assert without_volume["soil_water_capacity"] == result["soil_water_capacity"]


def test_policy_scope_and_no_silent_loam_or_percent_fallback():
    assert all(a["status"] == "disabled" for a in _run(enabled={"disease"}).values())
    with pytest.raises(DecisionScopeMismatch):
        _run(season="changed")
    missing_class = science._soil_capacity(
        {"S8": _fact("%", sand_pct=15, clay_pct=30, silt_pct=55)}
    )
    assert missing_class["status"] == "unavailable"
    assert set(_values(missing_class)) == {"texture"}
    clay = _fact("%", sand_pct=30, clay_pct=45, silt_pct=25)
    soil = science._soil_capacity(
        {"S8": clay, "S1": _fact("%", "auto", value=20), "S9": _fact("cm", "manual", value=True)}
    )
    assert _values(soil)["capacity_per_m"] == 140
    assert "profile_capacity_mm" not in _values(soil) and "vwc_minus_fc" not in _values(soil)
    assert science._soil_capacity({"S8": {**clay, "source": "manual"}})["status"] == "invalid"
    assert (
        science._irrigation({"I1": _fact("m3", "manual", value=0), "O5": _fact("ha", value=0)})[
            "outputs"
        ]
        == []
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"rh_mean_pct": True},
        {"wind_2m_ms": 1.0001},
        {"calibration_id": "bad\ncert"},
        {"wind_10m_ms": 4},
        {"rh_mean_pct": 101},
    ],
)
def test_pm_archive_rejects_uncertain_units_or_precision(archive, overrides):
    importer, _, _ = archive
    with pytest.raises(importer.ArchiveRejected):
        _verify(archive, **overrides)
