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


METRE = 1 / 111_320


def test_a_slip_the_map_lets_through_does_not_hide_every_zone():
    """Saving allows two neighbours to share a square metre."""
    east = (44.01, 15.01)
    for metres, told in ((0.0004, True), (0.0008, True), (0.0012, False)):
        # the field's common edge is 0.01 degrees of latitude: 1113.2 m
        shared = metres * METRE / 0.9659
        drawings = [zone("a", (44, 15, 44.005 + shared, 15.01)), zone("b", (44.005, 15, *east))]
        if not told:
            with pytest.raises(ValueError, match="overlapping"):
                run(drawings)
            continue
        parts = [shape(f["geometry"]) for f in run(drawings)["features"]]
        assert len(parts) == 2 and parts[0].intersection(parts[1]).area < 1e-15


@pytest.mark.parametrize("names", ["amc", "acm", "mac"])
def test_a_zone_may_slip_over_two_neighbours_in_any_order(names):
    slip = 0.0008 * METRE / 0.9659  # 0.9 m2 on each side
    bounds = [(44, 44.003 + slip), (44.003, 44.006), (44.006 - slip, 44.01)]
    drawings = [zone(name, (w, 15, e, 15.01)) for name, (w, e) in zip("amc", bounds, strict=True)]
    drawings.sort(key=lambda d: names.index(d["zone_id"]))
    assert len(run(drawings)["features"]) == 3


def test_an_exclusion_across_a_slanting_edge_is_no_overlap():
    edge = [(44.0031, 15), (44.0073, 15.01)]
    west = {"type": "Polygon", "coordinates": [[(44, 15), *edge, (44, 15.01), (44, 15)]]}
    east = {"type": "Polygon", "coordinates": [[*edge, (44.01, 15.01), (44.01, 15), edge[0]]]}
    for step in range(200):
        x, y = 44.003 + step * 1.3e-5, 15.001 + step * 3.1e-5
        hole = mapping(box(x, y, x + 0.0017, y + 0.0013))
        drawings = [
            zone("w", (0, 0, 1, 1)) | {"geometry": west},
            zone("e", (0, 0, 1, 1)) | {"geometry": east},
            zone("x", (0, 0, 1, 1), "exclusion-zone") | {"geometry": hole},
        ]
        kinds = [f["properties"]["kind"] for f in run(drawings)["features"]]
        assert kinds.count("management-zone") == 2, step


@pytest.mark.parametrize("bare", [0, 1])  # one point of the ring without its height
def test_a_boundary_with_heights_is_read_flat(bare):
    ring = [[*p, 2300.0] for p in FIELD["coordinates"][0]]
    ring[2] = ring[2][: 3 - bare]
    high = {"type": "Polygon", "coordinates": [ring]}
    out = run([zone("a", (44, 15, 44.005, 15.01))], field_geometry=high)
    assert len(out["features"]) == 2
    assert all(len(p) == 2 for f in out["features"] for p in f["geometry"]["coordinates"][0])


def test_touch_only_drawing_cannot_emit_a_zone():
    out = run([zone("touch", (44.01, 15, 44.02, 15.01))])
    assert len(out["features"]) == 1 and out["features"][0]["properties"]["kind"] == "unassigned"
