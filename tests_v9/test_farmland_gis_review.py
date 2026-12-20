"""Known geometry, directed access, and independent small-network haulage references."""

from dataclasses import replace
from itertools import product

import pytest
from api.earthworks import ElevationGrid, FieldBoundary, TargetPlane, cross_section
from shapely.geometry import LineString, Polygon, box

from shared.farmland_gis import HaulRoute, Layer, compare_layouts, mass_haul, section_report

pytestmark = pytest.mark.unit
CRS = "EPSG:32638"


def profile():
    return dict(
        revision="survey-3",
        surface=ElevationGrid(
            0,
            3,
            1,
            3,
            3,
            ((8, 9, 10), (10, None, 12), (5, 6, 7)),
            CRS,
            "EGM2008",
            "survey",
            0.1,
            "m",
            "m",
        ),
        plane=TargetPlane(0.5, 1.5, 9, 0, 0, 90, CRS, "EGM2008"),
        boundary=FieldBoundary([(0, 0), (3, 0), (3, 3), (0, 3)], CRS),
        start=(0.5, 1.5),
        end=(2.5, 1.5),
        interval_m=1,
        half_width_m=1,
        cross_section=cross_section,
    )


def test_same_grid_chainage_cut_fill_nodata_and_perpendicular():
    args = profile()
    report = section_report(**args)
    longitudinal = report["longitudinal"]
    assert [r["cut_fill_m"] for r in longitudinal] == [1, None, 3]
    assert [r["station_m"] for r in longitudinal] == [0, 1, 2]
    transect = report["transverse"][1]["samples"]
    assert [(r["x"], r["y"], r["offset_m"], r["existing_m"]) for r in transect] == [
        (1.5, 0.5, -1, 6),
        (1.5, 1.5, 0, None),
        (1.5, 2.5, 1, 9),
    ]
    assert report["accuracy_m"] == 0.1 and report["review_only"]
    assert section_report(**args)["digest"] == report["digest"]
    args["plane"] = replace(args["plane"], reference_elevation_m=8)
    assert section_report(**args)["digest"] != report["digest"]


def test_oblique_section_keeps_endpoint_and_orthogonality():
    args = profile()
    args.update(start=(0.5, 0.5), end=(2.5, 2.5))
    result = section_report(**args)
    assert result["longitudinal"][-1]["station_m"] == pytest.approx(8**0.5)
    assert result["transverse"][0]["samples"][0]["inside_boundary"] is False
    for line in result["transverse"]:
        a, b = line["samples"][0], line["samples"][-1]
        assert a["x"] - b["x"] + a["y"] - b["y"] == pytest.approx(0)


@pytest.mark.parametrize(
    "bad",
    [
        dict(half_width_m=0),
        dict(interval_m=0.00001),
        dict(end=(0.5, 1.5)),
        dict(start=(1, 2, 3)),
        dict(interval_m=True),
        dict(half_width_m=float("inf")),
        dict(revision=""),
    ],
)
def test_bad_transect(bad):
    with pytest.raises(ValueError):
        section_report(**(profile() | bad))


@pytest.mark.parametrize("change", [dict(crs="EPSG:32639"), dict(vertical_datum="ellipsoid")])
def test_no_implicit_frame_conversion(change):
    args = profile()
    args["plane"] = replace(args["plane"], **change)
    with pytest.raises(ValueError):
        section_report(**args)


def routes():
    return [
        HaulRoute("A", "X", 1, 2),
        HaulRoute("A", "Y", 2, 2),
        HaulRoute("B", "X", 2, 2),
        HaulRoute("B", "Y", 100, 2),
    ]


def solve(edges, **overrides):
    args = dict(
        revision="design-1", cut_m3={"A": 2, "B": 2}, fill_m3={"X": 2, "Y": 2}, routes=edges
    )
    return mass_haul(**(args | overrides))


def test_optimum_reverses_nearest_neighbour_greedy():
    result = solve(routes())
    assert result["reused_m3"] == 4 and result["transport_m3_m"] == 8
    assert [m["volume_m3"] for m in result["moves"]] == [0, 2, 2, 0]
    assert solve(routes()[::-1]) == result
    assert solve(routes()[:3])["digest"] != result["digest"]
    assert "cost" not in result


@pytest.mark.parametrize("caps", list(product(range(3), repeat=4)))
def test_optimum_vs_exhaustive_enumeration_with_capacity_limits(caps):
    edges = [replace(r, capacity_m3=q) for r, q in zip(routes(), caps, strict=True)]
    feasible = []
    for a, b, c, d in product(*(range(n + 1) for n in caps)):
        if max(a + b, c + d, a + c, b + d) <= 2:
            feasible.append((a + b + c + d, -(a + 2 * b + 2 * c + 100 * d)))
    r = solve(edges)
    assert (r["reused_m3"], -r["transport_m3_m"]) == max(feasible)
    assert sum(r["unmet_m3"].values()) == sum(r["surplus_m3"].values()) == 4 - r["reused_m3"]


def test_no_implicit_edges_or_unpriced_borrow():
    r = solve([], fill_m3={"X": 1})
    assert r["unmet_m3"] == {"X": 1} and r["surplus_m3"] == {"A": 2, "B": 2}
    assert r["moves"] == []


@pytest.mark.parametrize(
    "bad",
    [
        dict(cut_m3={"A": -1}),
        dict(fill_m3={"X": True}),
        dict(cut_m3={"A": 0.5}),
        dict(revision=" "),
    ],
)
def test_bad_haul_inputs(bad):
    with pytest.raises(ValueError):
        solve([], **bad)


@pytest.mark.parametrize(
    "invalid",
    [
        [routes()[0]] * 2,
        [HaulRoute("A", "Z", 2, 2)],
        [HaulRoute("A", "X", 2, -1)],
        [HaulRoute("A", "X", float("nan"), 1)],
    ],
)
def test_bad_route(invalid):
    with pytest.raises(ValueError):
        solve(invalid)


def layer(g):
    return Layer(CRS, g)


def layout():
    return dict(
        revision="site-1",
        field=layer(box(0, 0, 10, 10)),
        exclusions={"pond": layer(box(8, 0, 10, 10))},
        roads={"service": layer(LineString([(0, 2), (6, 2)]))},
        drains={"south": layer(LineString([(4, 8), (4, 0)]))},
        structures={"shed": layer(box(5, 1, 6, 3))},
        alternatives={
            "baseline": {"P": layer(box(0, 0, 5, 10)), "Q": layer(box(4, 0, 11, 10))},
            "proposal": {"P": layer(box(0, 0, 4, 10)), "Q": layer(box(4, 0, 8, 10))},
        },
    )


def test_union_coverage_overlaps_exclusions_access_and_crossings():
    result = compare_layouts(**layout())
    assert result["usable_m2"] == 80
    assert result["issues"] == []
    assert result["road_drain_intersections"] == [["service", "south"]]
    a, b = result["alternatives"].values()
    assert a["covered_m2"] == b["covered_m2"] == 80
    assert a["coverage_fraction"] == 1
    assert a["excluded_m2"] == 20 and a["outside_m2"] == 10
    assert a["duplicate_application_m2"] == 10
    assert a["overlapping_pairs"] == [["P", "Q"]]
    assert b["overlapping_pairs"] == [] and b["excluded_m2"] == b["outside_m2"] == 0


def test_obstructed_access_drain_outlet_and_no_structure_under_a_drain():
    data = layout()
    data["drains"]["south"] = layer(LineString([(5, 6), (5, 1)]))
    data["exclusions"]["gate"] = layer(box(1, 1, 2, 3))
    result = compare_layouts(**data)
    assert ["road", "service", "outside_or_excluded"] in result["issues"]
    assert ["drain", "south", "outlet_unconfirmed"] in result["issues"]
    assert ["structure", "shed", "no_direct_access"] in result["issues"]
    assert ["structure", "shed", "drain_intersection", "south"] in result["issues"]
    assert result["digest"] != compare_layouts(**layout())["digest"]


def test_holes_are_not_outlets_or_usable_land():
    data = layout()
    data["field"] = layer(Polygon(box(0, 0, 10, 10).exterior, [box(3, 3, 5, 5).exterior]))
    data["drains"]["south"] = layer(LineString([(4, 8), (4, 5)]))
    result = compare_layouts(**data)
    assert result["usable_m2"] == 76
    assert ["drain", "south", "outlet_unconfirmed"] in result["issues"]


@pytest.mark.parametrize(
    "bad",
    [
        dict(field=Layer("EPSG:4326", box(0, 0, 1, 1))),
        dict(roads={"r": Layer("EPSG:32639", LineString([(0, 0), (1, 1)]))}),
        dict(field=layer(Polygon([(0, 0), (1, 1), (1, 0), (0, 1)]))),
        dict(structures={"x": layer(Polygon())}),
        dict(exclusions={"flood": layer(box(0, 0, 11, 11))}),
        dict(alternatives={}),
        dict(drains={"a": layer(LineString([(1, 1, 1), (2, 2, 2)]))}),
    ],
)
def test_refuse_invalid_or_mismatched_layers(bad):
    with pytest.raises(ValueError):
        compare_layouts(**(layout() | bad))


def test_non_integral_width_includes_exact_centre_without_interpolating_the_gap():
    data = profile()
    data["half_width_m"] = 0.8
    middle = section_report(**data)["transverse"][1]["samples"]
    assert [r["offset_m"] for r in middle] == pytest.approx([-0.8, 0, 0.2, 0.8])
    assert middle[1]["existing_m"] is None
    assert middle[1]["x"] == 1.5


def test_incomplete_road_layer_cannot_supply_a_structure():
    data = layout()
    data["roads"] = {}
    result = compare_layouts(**data)
    assert ["structure", "shed", "no_direct_access"] in result["issues"]


def test_changed_geometry_is_bound_even_if_areas_and_flags_do_not_change():
    data = layout()
    before = compare_layouts(**data)
    data["roads"] = {"service": layer(LineString([(0, 2.1), (6, 2.1)]))}
    after = compare_layouts(**data)
    assert before["alternatives"] == after["alternatives"]
    assert before["road_drain_intersections"] == after["road_drain_intersections"]
    assert before["digest"] != after["digest"]


@pytest.mark.parametrize("bad", [[{}], [HaulRoute("", "X", 0, 1)], [HaulRoute(1, "X", 0, 1)]])
def test_bad_route_identifiers_fail_before_sort(bad):
    with pytest.raises(ValueError):
        solve(bad + routes())


def test_oblique_intersection_on_cell_boundary_keeps_the_longitudinal_cell():
    data = profile()
    data.update(start=(1.0, 1.0), end=(0.1, 0.5))
    result = section_report(**data)
    origin = result["longitudinal"][0]
    assert (origin["existing_m"], origin["cut_fill_m"]) == (6, -3)
    for row, section in zip(result["longitudinal"], result["transverse"], strict=True):
        centres = [s for s in section["samples"] if s["offset_m"] == 0]
        assert centres == [{**row, "station_m": 1, "offset_m": 0}]


@pytest.mark.parametrize("width,interval", [(0.3, 0.1), (0.6, 0.2), (0.7, 0.1)])
def test_fractional_station_increments_have_one_exact_centre(width, interval):
    data = profile()
    data.update(half_width_m=width, interval_m=interval)
    result = section_report(**data)
    for row, section in zip(result["longitudinal"], result["transverse"], strict=True):
        near = [s for s in section["samples"] if abs(s["offset_m"]) < 1e-12]
        assert near == [{**row, "station_m": width, "offset_m": 0}]
