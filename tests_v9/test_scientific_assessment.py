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

from api import measurement_science as science  # noqa: E402
from api import station_reference  # noqa: E402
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


def _case(archive, **overrides):
    importer, bind, sign = archive
    tenant, field, station = str(uuid4()), "field", "station"
    report = {**bind(tenant, field, station), **REPORT, **overrides}
    verified = importer._verified_report(*sign(report))
    row = {
        **SITE,
        "station_id": station,
        "obs_date": DAY,
        "tmin_c": report["tmin_c"],
        "tmax_c": report["tmax_c"],
        "solar_rad_mj": report["solar_rad_mj_m2"],
        "station_pm_product": importer._station_pm_product(verified, SITE),
    }
    values = {
        "C1": {"min": report["tmin_c"], "max": report["tmax_c"]},
        "C4": {"value": report["solar_rad_mj_m2"]},
    }
    readings = {
        k: dict(
            status="available",
            mode="auto",
            source="auto",
            source_ref="weather_observations:7",
            values=v,
            observed_at="2025-07-07T00:00:00+00:00",
        )
        for k, v in values.items()
    }
    readings["C4"].update(bound=True, bound_device_id=station, bound_certificate="CAL-1")
    # Missing independent instantaneous sources need not suppress the certified day.
    readings.update(
        C2=dict(status="unavailable", mode="auto"), C3=dict(status="missing", mode="auto")
    )
    scope = SimpleNamespace(tenant_id=tenant, field_id=field, season_id="season")
    return row, readings, scope


def _run(monkeypatch, row, readings, scope, *, crop="wheat", age=40, enabled=None):
    async def one_row(conn, name, limitations, reader, bound, row_id, day, now):
        assert bound is scope and day == DAY and row_id == 7
        return row

    monkeypatch.setattr(station_reference, "optional_source", one_row)
    sown = DAY - timedelta(days=age)
    inputs = SimpleNamespace(scope=scope, crop=crop, sowing_date=sown, enabled_ids=enabled)
    facts = {
        "field_id": "field",
        "season_id": "season",
        "facts_id": "sample",
        "observed": {
            "C1": _fact("°C", "auto", **readings["C1"]["values"]),
            "C4": _fact("MJ/m2", "auto", **readings["C4"]["values"]),
            "O2": _fact("date", value=sown.isoformat()),
            "S8": _fact("%", sand_pct=40, clay_pct=20, silt_pct=40),
            "S1": _fact("%VWC", "auto", value=18.5),
            "S9": _fact("cm", "manual", value=60),
            "O5": _fact("ha", value=2),
            "I1": _fact("m3", "manual", value=130),
        },
    }
    assessment = asyncio.run(science.scientific_assessment(None, inputs, facts, readings, NOW, []))
    return {analysis["engine"]: analysis for analysis in assessment["analyses"]}


def test_signed_fao56_example_18_and_independent_reference_branches(monkeypatch, archive):
    result = _run(monkeypatch, *_case(archive))
    assert all(item["status"] == "available" for item in result.values())
    station = _values(result["station_et0"])
    assert station["et0_mm"] == pytest.approx(3.9, abs=0.05)
    crop = _values(result["crop_etc"])
    assert crop["kc"] == pytest.approx(1.15)
    assert crop["etc_mm"] == pytest.approx(1.15 * 3.9, abs=0.06)
    soil = _values(result["soil_water_capacity"])
    assert soil["fc_pct"] == 25 and soil["wp_pct"] == 10
    assert soil["capacity_per_m"] == 150 and soil["profile_capacity_mm"] == 90
    assert soil["vwc_minus_fc"] == -6.5
    assert _values(result["irrigation_depth"]) == {"gross_depth_mm": 6.5}

    drier = _run(monkeypatch, *_case(archive, rh_mean_pct=40))
    assert _values(drier["station_et0"])["et0_mm"] > station["et0_mm"]
    assert _values(drier["crop_etc"])["etc_mm"] > crop["etc_mm"]
    for key in ("soil_water_capacity", "irrigation_depth"):
        assert result[key] == drier[key]


@pytest.mark.parametrize("issue", ["product", "point_sensor", "time", "solar_cap", "legacy"])
def test_bad_weather_lineage_only_suppresses_dependent_outputs(monkeypatch, archive, issue):
    row, readings, scope = _case(
        archive, **({"solar_rad_mj_m2": 88} if issue == "solar_cap" else {})
    )
    if issue == "product":
        row["station_pm_product"]["product"]["et0_mm"] = 4.2
    if issue == "point_sensor":
        readings["C2"].update(bound=True, bound_device_id="different")
    if issue == "time":
        readings["C1"]["observed_at"] = "2025-07-06T00:00:00+00:00"
    if issue == "legacy":
        row["station_pm_product"] = None
    result = _run(monkeypatch, row, readings, scope)
    for key in ("station_et0", "crop_etc"):
        assert result[key]["status"] == "invalid" and result[key]["outputs"] == []
    for key in ("soil_water_capacity", "irrigation_depth"):
        assert result[key]["status"] == "available"


@pytest.mark.parametrize("crop,age", [("wheat", -1), ("wheat", 120), ("unrecognized", 4)])
def test_kc_is_not_extrapolated_or_guessed(monkeypatch, archive, crop, age):
    result = _run(monkeypatch, *_case(archive), crop=crop, age=age)
    assert result["station_et0"]["status"] == "available"
    assert result["crop_etc"]["status"] == "missing"


def test_policy_scope_and_no_silent_loam_or_percent_fallback(monkeypatch, archive):
    case = _case(archive)
    assert all(
        a["status"] == "disabled" for a in _run(monkeypatch, *case, enabled={"disease"}).values()
    )
    case[2].season_id = "changed"
    with pytest.raises(DecisionScopeMismatch):
        _run(monkeypatch, *case)
    missing_class = science._soil({"S8": _fact("%", sand_pct=15, clay_pct=30, silt_pct=55)})
    assert missing_class["status"] == "unavailable"
    assert set(_values(missing_class)) == {"texture"}
    clay = _fact("%", sand_pct=30, clay_pct=45, silt_pct=25)
    soil = science._soil(
        {"S8": clay, "S1": _fact("%", "auto", value=20), "S9": _fact("cm", "manual", value=True)}
    )
    assert _values(soil)["capacity_per_m"] == 140
    assert "profile_capacity_mm" not in _values(soil) and "vwc_minus_fc" not in _values(soil)
    assert science._soil({"S8": {**clay, "source": "manual"}})["status"] == "invalid"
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
        _case(archive, **overrides)
