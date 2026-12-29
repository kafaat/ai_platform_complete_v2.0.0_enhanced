"""AGR-003: a supported spelling must not change a soil's evaporation profile."""

from dataclasses import asdict

import pytest
from core.engines.fao56 import (
    CropKcProfile,
    WeatherDay,
    canonical_texture,
    compute_etc_dual,
    tew_rew_for_texture,
)

pytestmark = pytest.mark.unit


def _result(texture, **overrides):
    return compute_etc_dual(
        WeatherDay(34, 18, 55, 2, 24, 15.5, 1800, 180),
        CropKcProfile("sorghum", 0.30, 1.05, 0.55, [20, 35, 40, 30], 6.8, 16.0),
        days_after_planting=5,
        de_mm=10.0,
        texture=texture,
        et0_override=6.0,
        **overrides,
    )


@pytest.mark.parametrize(
    "alias,canonical",
    [
        ("sandy_loam", "sandy loam"),
        ("sandy-loam", "sandy loam"),
        ("  SANDY   LOAM  ", "sandy loam"),
        ("طمي-رملي", "sandy loam"),
        ("طميي-رملي", "sandy loam"),
        ("طمية رملية", "sandy loam"),
        ("رملي", "sand"),
        ("رملية", "sand"),
        ("طيني", "clay"),
        ("طينية", "clay"),
        ("طميي", "loam"),
        ("طمية", "loam"),
        ("loamy", "loam"),
        ("silt_loam", "silt loam"),
        ("loamy-sand", "loamy sand"),
        ("clay_loam", "clay loam"),
        ("silty-clay", "silty clay"),
        ("رمليّة", "sand"),
        ("طميّة رمليّة", "sandy loam"),
        ("رملية طمية", "loamy sand"),
        ("طميّة غرينيّة", "silt loam"),
        ("غرينية", "silt"),
        ("طينيّة طميّة", "clay loam"),
        ("طميّة طينيّة", "clay loam"),
        ("طميّة-طينيّة", "clay loam"),
        ("طمية_طينية", "clay loam"),
        ("طمية  طينية", "clay loam"),
        ("رمـلية", "sand"),
        ("طمي-رملي", "sandy loam"),
        ("طمي رملي", "sandy loam"),
        ("طميي_رملي", "sandy loam"),
        ("LOAMY", "loam"),
        ("Sandy Loam", "sandy loam"),
        ("طينية غرينية", "silty clay"),
    ],
)
def test_supported_aliases_have_identical_parameters_and_etc(alias, canonical):
    assert canonical_texture(alias) == canonical
    assert canonical_texture(canonical_texture(alias)) == canonical
    assert tew_rew_for_texture(alias) == tew_rew_for_texture(canonical)
    actual = asdict(_result(alias))
    expected = asdict(_result(canonical))
    actual.pop("assumptions")
    expected.pop("assumptions")
    assert actual == expected


@pytest.mark.parametrize(
    "unknown", ["unknown_texture", "silty clay loam", "طينيّة طميّة غرينيّة", "", "تربة مجهولة"]
)
def test_unknown_texture_keeps_loam_fallback_but_declares_it(unknown):
    assert canonical_texture(unknown) is None
    assert tew_rew_for_texture(unknown) == tew_rew_for_texture("loam")
    result = _result(unknown)
    assert result.etc_dual_mm == _result("loam").etc_dual_mm
    assert "assumed_texture=loam" in " ".join(result.assumptions)


def test_known_texture_and_explicit_parameters_do_not_claim_a_fallback():
    assert "assumed_texture=loam" not in " ".join(_result("sandy_loam").assumptions)
    result = _result("unknown_texture", tew_mm=14.0, rew_mm=7.0)
    assert "assumed_texture=loam" not in " ".join(result.assumptions)


def test_canonical_textures_remain_distinct_with_existing_numeric_parameters():
    # Parameter provenance/field calibration is a separate review, not an alias fix.
    assert tew_rew_for_texture("sandy loam") == (12.0, 6.0)
    assert tew_rew_for_texture("loam") == (16.0, 8.0)
    assert _result("sandy loam").etc_dual_mm != _result("loam").etc_dual_mm
