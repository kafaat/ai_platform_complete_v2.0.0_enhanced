"""SD-R2 spatial contract tests exercise GEOS geometry, never guessed rates."""

from functools import partial

import pytest
from shapely.geometry import box, mapping, shape
from shapely.ops import unary_union

from shared.agronomy.sowing_depth import screen_depth
from shared.precision_agriculture.sowing_depth_zones import build_sowing_depth_zones

pytestmark = pytest.mark.unit

REFERENCE = {
    "sowing_depth_mm": {"min": 20, "max": 50},
    "source": "test crop reference",
    "scope": "fixture",
    "calibration_status": "reference_only",
}
FIELD = mapping(box(44, 15, 44.01, 15.01))


def zone(id_, bounds, kind="management-zone", version=1):
    return {"zone_id": id_, "version": version, "kind": kind, "geometry": mapping(box(*bounds))}


def assessment(version=1, **overrides):
    return {
        "zone_version": version,
        "moisture_from_mm": 30,
        "moisture_to_mm": 60,
        "seedbed_risk": "clear",
        **overrides,
    }


def run(drawings=(), assessments=None, **kwargs):
    return build_sowing_depth_zones(
        kwargs.pop("field_geometry", FIELD),
        drawings,
        assessments or {},
        screen=partial(screen_depth, REFERENCE),
        field_id="field-1",
        season_id="season-1",
        crop_id=kwargs.pop("crop_id", "wheat"),
        **kwargs,
    )


def test_real_clipping_exclusion_no_data_and_no_rate():
    result = run(
        [
            zone("western", (43.99, 14.99, 44.005, 15.015)),
            zone("eastern", (44.005, 15, 44.008, 15.01)),
            zone("exclude", (44.001, 15.002, 44.003, 15.004), "exclusion-zone"),
        ],
        {"western": assessment()},
    )
    assert result["field_id"] == "field-1" and result["season_id"] == "season-1"
    assert result["unit"] == "mm" and result["operational_eligible"] is False
    features = result["features"]
    props = {
        f["properties"]["kind"] + (f["properties"]["zone_id"] or ""): f["properties"]
        for f in features
    }
    assert props["management-zonewestern"]["candidate_range_mm"] == {"min": 30, "max": 50}
    assert props["management-zoneeastern"]["reason"] == "missing_manual_assessment"
    assert props["management-zoneeastern"]["reference_range_mm"] is None
    assert props["exclusion-zone"]["reason"] == "excluded_area"
    assert props["unassigned"]["reason"] == "unassigned_area"
    boundary = shape(FIELD)
    geometries = [shape(f["geometry"]) for f in features]
    assert unary_union(geometries).equals(boundary)
    for i, g in enumerate(geometries):
        assert boundary.covers(g)
        assert all(g.intersection(other).area == 0 for other in geometries[:i])
    for f in features:
        p = f["properties"]
        assert p["operational_eligible"] is False and p["recommended_depth_mm"] is None
        assert not {"rate", "depth_mm", "equipment", "setpoint"} & p.keys()


@pytest.mark.parametrize(
    "drawings, assessments, error",
    [
        (
            [zone("a", (44, 15, 44.007, 15.01)), zone("b", (44.005, 15, 44.01, 15.01))],
            {},
            "overlapping",
        ),
        (
            [zone("a", (44, 15, 44.007, 15.01)), zone("a", (44.007, 15, 44.01, 15.01))],
            {},
            "duplicate",
        ),
        ([zone("a", (44, 15, 44.007, 15.01))], {"a": assessment(2)}, "stale"),
        ([zone("a", (44, 15, 44.007, 15.01))], {"a": assessment(True)}, "stale"),
        ([zone("a", (44, 15, 44.007, 15.01))], {"b": assessment()}, "unknown"),
        ([zone("a", (44.02, 15, 44.03, 15.01))], {"a": assessment()}, "outside"),
    ],
)
def test_no_ambiguous_or_stale_advisories(drawings, assessments, error):
    with pytest.raises(ValueError, match=error):
        run(drawings, assessments)


@pytest.mark.parametrize("kwargs", [{"crop_id": None}, {"context_hold": True}])
def test_missing_or_conflicting_crop_holds_even_manual_measurement(kwargs):
    result = run([zone("a", (44, 15, 44.01, 15.01))], {"a": assessment()}, **kwargs)
    p = result["features"][0]["properties"]
    assert result["status"] == "hold" and p["reason"] == "crop_context_unresolved"
    assert p["candidate_range_mm"] is None


def test_no_zones_and_missing_boundary_are_not_synthetic_candidates():
    result = run()
    assert result["features"][0]["properties"]["kind"] == "unassigned"
    assert result["features"][0]["properties"]["candidate_range_mm"] is None
    assert shape(result["features"][0]["geometry"]).equals(shape(FIELD))
    missing = run(field_geometry=None)
    assert missing["features"] == [] and missing["reason"] == "missing_field_boundary"


def test_self_intersection_and_unsupported_antimeridian_fail_closed():
    invalid = {
        "type": "Polygon",
        "coordinates": [[[44, 15], [45, 16], [44, 16], [45, 15], [44, 15]]],
    }
    for geometry in (invalid, mapping(box(-179, 15, 179, 16))):
        with pytest.raises(ValueError, match="invalid_or_unsupported"):
            run(field_geometry=geometry)


def test_touch_only_drawing_cannot_emit_a_zone():
    out = run([zone("touch", (44.01, 15, 44.02, 15.01))])
    assert len(out["features"]) == 1 and out["features"][0]["properties"]["kind"] == "unassigned"
