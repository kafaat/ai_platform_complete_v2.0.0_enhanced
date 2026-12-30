"""Saturation in the sensor advisor: VWC near θs is "waterlogged", never "safe".

``api/soil_moisture_advisor`` declared θs per texture and used it nowhere, so a reading at
saturation fell through to the RWC ≥ 80 % branch and was reported "safe — no irrigation
needed". Waterlogging is a root-zone hazard of its own (oxygen starvation, root rot), not a
synonym for "plenty of water". The decision now has a fourth state, ``waterlogged``, above
θFC + k·(θs − θFC) with k = 0.5; between θFC and that threshold the decision stays "safe".
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from api.soil_moisture_advisor import (  # noqa: E402
    _SOIL_DISPLAY,
    _soil_params,
    compute_rwc,
    irrigation_amount_mm,
    irrigation_guidance,
    list_soil_types,
    waterlogged_threshold,
)


@pytest.mark.parametrize("soil_type", sorted(_SOIL_DISPLAY))
def test_vwc_at_saturation_is_waterlogged(soil_type):
    theta_s = _SOIL_DISPLAY[soil_type]["theta_s"]
    out = compute_rwc(theta_s, soil_type)
    assert out["decision"] == "waterlogged"
    assert out["irrigation_allowed"] is False
    assert "غدق" in out["decision_ar"]
    assert "لا تروِ" in out["decision_ar"]
    assert out["theta_s"] == pytest.approx(theta_s)


@pytest.mark.parametrize("soil_type", sorted(_SOIL_DISPLAY))
def test_threshold_is_midway_between_fc_and_saturation(soil_type):
    p = _soil_params(soil_type)
    expected = p["theta_fc"] + 0.5 * (p["theta_s"] - p["theta_fc"])
    assert waterlogged_threshold(p["theta_fc"], p["theta_s"]) == pytest.approx(expected)
    assert compute_rwc(expected, soil_type)["decision"] == "waterlogged"
    just_below = expected - 0.005
    assert just_below >= p["theta_fc"]
    below = compute_rwc(just_below, soil_type)
    assert below["decision"] == "safe"
    assert below["irrigation_allowed"] is False


def test_a_texture_of_the_table_is_judged_by_its_own_values():
    """Every texture but three was judged as loam: sandy loam was told to irrigate while moist,
    clay loam to wait while dry."""
    moist = compute_rwc(0.16, "sandy_loam")
    assert (moist["theta_fc"], moist["theta_wp"]) == (0.18, 0.07)
    assert moist["decision"] == "safe" and moist["soil_type_ar"] == "طميّة رمليّة"
    dry = irrigation_guidance(0.20, "clay loam", root_depth_m=1.0)
    assert dry["decision"] == "irrigate"
    assert dry["irrigation_amount"]["irrigation_mm"] == pytest.approx(120.0)
    assert compute_rwc(0.16, "sandy")["theta_fc"] == compute_rwc(0.16, "sand")["theta_fc"]
    assert set(list_soil_types()["soil_types"]) == set(_SOIL_DISPLAY)


@pytest.mark.parametrize("soil_type", ["silty clay loam", "granite", "", None])
def test_an_unknown_texture_gets_no_decision(soil_type):
    out = irrigation_guidance(0.15, soil_type)
    assert out["ok"] is False and "قوام التربة" in out["error_ar"]
    assert "decision" not in out and "irrigation_amount" not in out
    assert irrigation_guidance(0.15, soil_type, theta_fc=0.3)["ok"] is False
    with pytest.raises(ValueError):
        irrigation_amount_mm(0.15, soil_type)


def test_every_texture_of_the_table_is_offered_with_its_own_row():
    from core.engines.fao56 import _THETA_FC_WP_BY_TEXTURE

    rows = {
        key: (row["name_ar"], row["theta_fc"], row["theta_wp"], row["theta_s"])
        for key, row in list_soil_types()["soil_types"].items()
    }
    assert rows == {
        "sand": ("رمليّة", 0.10, 0.04, 0.33),
        "loamy sand": ("رمليّة طميّة", 0.12, 0.05, 0.47),
        "sandy loam": ("طميّة رمليّة", 0.18, 0.07, 0.47),
        "loam": ("طميّة", 0.25, 0.10, 0.47),
        "silt loam": ("طميّة غرينيّة", 0.28, 0.11, 0.47),
        "silt": ("غرينيّة", 0.30, 0.12, 0.47),
        "clay loam": ("طميّة طينيّة", 0.32, 0.16, 0.47),
        "silty clay": ("طينيّة غرينيّة", 0.36, 0.21, 0.55),
        "clay": ("طينيّة", 0.38, 0.24, 0.55),
    }
    for key in _THETA_FC_WP_BY_TEXTURE:
        assert compute_rwc(0.2, key)["ok"] is True, key
    assert compute_rwc(0.2, "mixed")["theta_fc"] == 0.25


def test_a_borrowed_saturation_still_warns_above_a_measured_field_capacity():
    """Every texture but three had the saturation of loam before it had a row of its own."""
    for soil_type in set(_SOIL_DISPLAY) - {"sand", "loam", "clay"}:
        assert compute_rwc(0.6, soil_type, theta_fc=0.40)["decision"] == "waterlogged", soil_type


def test_the_ends_of_the_range_are_readings():
    assert compute_rwc(0.0, "loam")["decision"] == "irrigate"
    assert compute_rwc(1.0, "loam")["decision"] == "waterlogged"
    assert compute_rwc(20.0, "loam")["ok"] is False


def test_measured_limits_replace_the_name_of_the_texture():
    out = irrigation_guidance(0.15, "granite", theta_fc=0.30, theta_wp=0.10, root_depth_m=1.0)
    assert out["decision"] == "irrigate" and out["soil_type_ar"] is None
    assert out["irrigation_amount"]["irrigation_mm"] == pytest.approx(150.0)
    assert compute_rwc(0.45, "granite", 0.30, 0.10)["decision"] == "waterlogged"


@pytest.mark.parametrize(
    "bad",
    [
        {"vwc": 20.0},  # percent
        {"vwc": -0.1},
        {"vwc": float("nan")},
        {"theta_fc": 35.0},
        {"theta_wp": float("inf")},
        {"root_depth_m": 0.0},
        {"root_depth_m": -1.0},
        {"root_depth_m": float("nan")},
        {"root_depth_m": float("inf")},
    ],
)
def test_a_value_out_of_range_gets_no_decision(bad):
    out = irrigation_guidance(**{"vwc": 0.15, **bad})
    assert out["ok"] is False and out["error_ar"] and "decision" not in out


def test_field_capacity_band_stays_safe_and_dry_still_irrigates():
    p = _soil_params("loam")
    assert compute_rwc(p["theta_fc"], "loam")["decision"] == "safe"
    dry = compute_rwc(p["theta_wp"], "loam")
    assert dry["decision"] == "irrigate"
    assert dry["irrigation_allowed"] is True


def test_waterlogged_guidance_never_suggests_water_or_priority():
    theta_s = _SOIL_DISPLAY["loam"]["theta_s"]
    g = irrigation_guidance(theta_s, "loam", crop="ذرة", growth_stage="الإزهار")
    assert g["decision"] == "waterlogged"
    assert "irrigation_amount" not in g
    # A sensitive stage must not turn a waterlogged field into "give irrigation priority".
    assert g["stage_sensitivity_note_ar"] is None


def test_calibrated_fc_above_texture_saturation_has_no_waterlogged_reference():
    # θFC calibrated above the texture's θs ⇒ no valid saturation reference ⇒ no invented
    # waterlogging verdict; the reading stays in the no-irrigation "safe" band.
    out = compute_rwc(0.52, "loam", theta_fc=0.50, theta_wp=0.20)
    assert out["waterlogged_threshold_vwc"] is None
    assert out["decision"] == "safe"
    assert waterlogged_threshold(0.50, 0.47) is None


def test_every_name_the_soil_list_shows_is_read_back_as_that_soil():
    for key, row in list_soil_types()["soil_types"].items():
        assert _soil_params(row["name_ar"]) == row, key


def _route_app():
    from api.routers.irrigation import router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_the_route_asks_for_the_soil_and_passes_the_one_named():
    client, path = _route_app(), "/api/v1/irrigation/moisture-decision"
    unnamed = client.get(path, params={"vwc": 0.15}).json()
    assert unnamed["ok"] is False and "decision" not in unnamed
    assert "لم يُذكر قوام التربة" in str(unnamed) and "«" not in str(unnamed)
    blank = client.get(path, params={"vwc": 0.15, "soil_type": "  "}).json()
    assert blank == unnamed
    unknown = client.get(path, params={"vwc": 0.15, "soil_type": "قوام غريب"}).json()
    assert unknown["ok"] is False and "«قوام غريب» غير معروف" in str(unknown)
    measured = {"vwc": 0.15, "theta_fc": 0.3, "theta_wp": 0.1}
    assert client.get(path, params=measured).json()["decision"] == "irrigate"
    for soil, name in (("sand", "رمليّة"), ("طينيّة", "طينيّة")):
        answer = client.get(path, params={"vwc": 0.15, "soil_type": soil}).json()
        assert answer["soil_type_ar"] == name
