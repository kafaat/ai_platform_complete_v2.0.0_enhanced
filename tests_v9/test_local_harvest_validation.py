"""Scientific gates keep farms independent and compare forecasts to the same held-out harvests."""

import json
from datetime import date
from pathlib import Path

import pytest
from core.learning.calibration_loop import calibrate_zone_factor, run_calibration

from scripts.staging import local_harvest_validation as local

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 1)
HEADER = "zone_id,season_year,crop,area_ha,planting_date,harvest_date,yield_t_ha,verified,source\n"
PRED = "zone_id,season_year,crop,model_version,issued_on,forecast_t_ha\n"


def district(path, n=2):
    d = path / "districts" / "district"
    d.mkdir(parents=True)
    (d / "climate.yaml").write_text(
        f"district_id: district\ncalibration: {{farms_required: {n}}}", encoding="utf-8"
    )


def farm(path, name, first=4, last=6, issued="2025-02-28"):
    d = path / f"tenants_{name}"
    d.mkdir()
    (d / "farm_map.yaml").write_text(
        f"tenant_id: {name}\ndistrict_id: district\nzones:\n  Z1: {{area_ha: 3}}", encoding="utf-8"
    )
    (d / "yield_history.csv").write_text(
        HEADER + f"Z1,2024,wheat,2,2024-01-01,2024-03-05,{first},true,weighed_harvest\n"
        f"Z1,2025,wheat,2,2025-01-01,2025-03-05,{last},true,weighed_harvest\n"
        "Z1,2026,wheat,2,2026-01-01,2026-03-05,8,false,weighed_harvest\n",
        encoding="utf-8",
    )
    (d / "yield_forecasts.csv").write_text(
        PRED + f"Z1,2024,wheat,V1,2024-02-28,4\nZ1,2025,wheat,V1,{issued},5\n", encoding="utf-8"
    )
    return d


def test_forecasts_are_compared_to_only_prior_harvest_with_matching_coverage(tmp_path):
    district(tmp_path)
    farm(tmp_path, "first")
    farm(tmp_path, "second", first=0)
    result = local.evaluate(tmp_path, "district", "wheat", "V1", TODAY)
    assert (
        result["status"] == "MEASURED"
        and result["authority"] == "none"
        and result["zone_factor"] is None
    )
    assert result["issued_forecasts"]["pairs"] == 4 and result["excluded_harvests"] == 2
    paired = result["identical_holdout"]
    assert paired["baseline"]["pairs"] == paired["forecast"]["pairs"] == 2
    assert paired["baseline"]["mae_t_ha"] == 4 and paired["forecast"]["bias_t_ha"] == -1
    assert local.evaluate(tmp_path, "district", "wheat", "other", TODAY)["issued_forecasts"] is None
    assert local.evaluate(tmp_path, "district", "alfalfa", "V1", TODAY)["verified_harvests"] == 0


@pytest.mark.parametrize(
    "fault",
    ["aliased", "duplicate", "too_late", "nonfinite", "negative", "outside_zone", "future_date"],
)
def test_bad_harvest_pairs_never_produce_a_candidate(tmp_path, fault):
    district(tmp_path)
    d = farm(
        tmp_path,
        "first",
        last={"negative": -2, "nonfinite": "nan"}.get(fault, 6),
        issued="2025-03-05" if fault == "too_late" else "2025-03-01",
    )
    if fault == "aliased":
        duplicate = farm(tmp_path, "duplicate")
        (duplicate / "farm_map.yaml").write_bytes((d / "farm_map.yaml").read_bytes())
    if fault == "duplicate":
        with (d / "yield_forecasts.csv").open("a", encoding="utf-8") as f:
            f.write("Z1,2025,wheat,V1,2025-01-01,5\n")
    if fault == "outside_zone":
        p = d / "yield_history.csv"
        p.write_text(p.read_text(encoding="utf-8").replace("Z1", "OTHER"), encoding="utf-8")
    with pytest.raises(local.Hold):
        local.evaluate(
            tmp_path,
            "district",
            "wheat",
            "V1",
            date(2025, 1, 8) if fault == "future_date" else TODAY,
        )


def test_one_unavailable_scope_does_not_prevent_another_measurement(tmp_path, capsys):
    district(tmp_path, n=1)
    farm(tmp_path, "sample_private_id")
    assert (
        local.main(
            [
                str(tmp_path),
                "--district",
                "not_ready",
                "--district",
                "district",
                "--crop",
                "wheat",
                "--model-version",
                "V1",
            ]
        )
        == 3
    )
    out = capsys.readouterr().out
    assert "sample_private_id" not in out
    assert [x["status"] for x in json.loads(out)["groups"]] == ["HOLD", "MEASURED"]


@pytest.mark.parametrize("bad", [0, -1, True, False, None, float("inf"), float("nan")])
def test_invalid_forecast_does_not_disappear_from_the_farm_threshold(bad):
    assert calibrate_zone_factor([4, 6], [5, bad]) is None


def test_yield_targets_and_future_metadata_do_not_reach_predictor(tmp_path):
    district(tmp_path, n=1)
    f = farm(tmp_path, "single")
    views = []

    def predict(inputs):
        views.append(inputs)
        return 5

    result = run_calibration(tmp_path / "districts" / "district", [f], predict)
    assert result.zone_factor == 1
    assert len(views) == 2 and all(
        "crop" in r and "yield_t_ha" not in r and "harvest_date" not in r for r in views
    )


def test_kc_calendar_has_no_automatic_extension_for_late_harvest():
    r = local.Harvest("farm", "zone", 2025, date(2025, 1, 1), date(2025, 6, 1), 2, None)
    profile = {"phenology": {"total_cycle_days": 120}, "kc": {"stage_days": [15, 25, 50, 30]}}
    report = local.cycle_coverage(profile, [r])
    assert report["beyond_calendar"] == 1 and report["max_days_beyond_calendar"] == 31
    assert report["extended_coefficients"] is False
    assert local.cycle_coverage({"kc": profile["kc"]}, [r]) is None


@pytest.mark.parametrize("age", [119, 120, 147])
def test_advisor_and_local_audit_agree_on_wheat_card_horizon(age):
    from datetime import timedelta
    from types import SimpleNamespace

    from api.measurement_science import _crop

    planted = date(2024, 11, 12)
    weather = {"obs_date": planted + timedelta(days=age), "et0_mm": 4}
    observed = {"O2": {"source": "owner", "unit": "date", "values": {"value": planted.isoformat()}}}
    inputs = SimpleNamespace(
        crop="wheat", sowing_date=planted, scope=SimpleNamespace(season_id="season")
    )
    result = _crop(inputs, observed, "available", weather)
    if age >= 120:
        assert result["status"] == "missing" and result["outputs"] == []
        assert str(age) in result["note_ar"] and "120" in result["note_ar"]
    else:
        assert result["status"] == "available" and len(result["outputs"]) == 3
