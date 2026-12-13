"""Land-levelling engine (services/sahool-platform/api/earthworks.py) — synthetic surfaces of KNOWN volume.

Every expected number below is derived by hand from the synthetic geometry, so a
wrong engine cannot pass by agreeing with itself.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from api.earthworks import (
    EarthworksInputError,
    ElevationGrid,
    ExistingSurface,
    FieldBoundary,
    PlaneSuggestion,
    SurveyPoint,
    TargetPlane,
    compute_earthworks,
    cross_section,
    grid_from_survey_points,
    inside_field,
    member_cells,
    parse_survey_points_csv,
    suggest_best_fit_plane,
)

pytestmark = pytest.mark.unit

CRS = "EPSG:32638"  # WGS 84 / UTM 38N (Yemen)
DATUM = "EGM2008"
OX, OY = 500_000.0, 1_700_000.0  # upper-left corner of every synthetic grid


def grid(z_rows, *, cell=2.0, crs=CRS, datum=DATUM, h_unit="m", v_unit="m", **kw):
    z = tuple(tuple(row) for row in z_rows)
    return ElevationGrid(
        origin_x=kw.pop("origin_x", OX),
        origin_y=kw.pop("origin_y", OY),
        cell_size_m=cell,
        rows=len(z),
        cols=len(z[0]),
        z=z,
        crs=crs,
        vertical_datum=datum,
        source=kw.pop("source", "synthetic"),
        accuracy_m=kw.pop("accuracy_m", 0.02),
        horizontal_unit=h_unit,
        vertical_unit=v_unit,
    )


def flat(rows, cols, value, **kw):
    return grid([[value] * cols for _ in range(rows)], **kw)


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def whole(rows, cols, cell=2.0):
    """Boundary exactly on the outer edges of a rows×cols grid."""
    return FieldBoundary(rect(OX, OY - rows * cell, OX + cols * cell, OY), CRS)


def plane(z0=10.0, main=0.0, cross=0.0, az=0.0, x=OX, y=OY, datum=DATUM, crs=CRS):
    return TargetPlane(
        reference_x=x,
        reference_y=y,
        reference_elevation_m=z0,
        main_slope_pct=main,
        cross_slope_pct=cross,
        main_axis_azimuth_deg=az,
        crs=crs,
        vertical_datum=datum,
    )


def with_block(base, r0, r1, c0, c1, value):
    rows = [list(row) for row in base]
    for r in range(r0, r1):
        for c in range(c0, c1):
            rows[r][c] = value
    return rows


# ---------------------------------------------------------------- zero case


def test_flat_surface_equal_to_design_plane_has_zero_cut_and_fill():
    res = compute_earthworks(flat(5, 6, 10.0), whole(5, 6), plane(10.0))
    assert res["cut"] == {
        "area_m2": 0.0,
        "volume_m3": 0.0,
        "max_depth_m": None,
        "mean_depth_m": None,
    }
    assert res["fill"]["volume_m3"] == 0.0 and res["fill"]["area_m2"] == 0.0
    assert res["on_grade_area_m2"] == 5 * 6 * 4.0
    assert res["status"] == "complete"
    assert res["boundary"]["polygon_area_m2"] == 120.0
    assert res["boundary"]["cell_area_inside_m2"] == 120.0


def test_sloped_surface_equal_to_sloped_design_plane_has_zero_cut_and_fill():
    p = plane(10.0, main=0.5, cross=-0.25, az=30.0, x=OX + 3, y=OY - 7)
    s = ElevationGrid(
        origin_x=OX,
        origin_y=OY,
        cell_size_m=2.0,
        rows=4,
        cols=5,
        z=tuple(
            tuple(p.elevation_at(OX + (c + 0.5) * 2, OY - (r + 0.5) * 2) for c in range(5))
            for r in range(4)
        ),
        crs=CRS,
        vertical_datum=DATUM,
        source="synthetic",
        accuracy_m=None,
        horizontal_unit="m",
        vertical_unit="m",
    )
    res = compute_earthworks(s, whole(4, 5), p)
    assert res["cut"]["volume_m3"] == pytest.approx(0.0, abs=1e-9)
    assert res["fill"]["volume_m3"] == pytest.approx(0.0, abs=1e-9)


# ------------------------------------------------------- box mound and pit


def test_box_mound_gives_exact_cut_volume():
    # 3x4 cells raised 0.5 m on a 2 m grid: 12 cells × 4 m² × 0.5 m = 24 m³.
    base = [[10.0] * 8 for _ in range(6)]
    res = compute_earthworks(grid(with_block(base, 1, 4, 2, 6, 10.5)), whole(6, 8), plane(10.0))
    assert res["cut"] == {
        "area_m2": 48.0,
        "volume_m3": 24.0,
        "max_depth_m": 0.5,
        "mean_depth_m": 0.5,
    }
    assert res["fill"]["volume_m3"] == 0.0
    assert res["on_grade_area_m2"] == (48 - 12) * 4.0
    assert res["net_geometric_volume_m3"] == 24.0


def test_box_pit_gives_exact_fill_volume_and_separate_reporting():
    base = [[10.0] * 8 for _ in range(6)]
    rows = with_block(base, 0, 2, 0, 2, 9.25)  # pit: 4 cells × 4 m² × 0.75 = 12 m³
    rows = with_block(rows, 4, 6, 6, 8, 11.0)  # mound: 4 cells × 4 m² × 1.0 = 16 m³
    res = compute_earthworks(grid(rows), whole(6, 8), plane(10.0))
    assert res["fill"] == {
        "area_m2": 16.0,
        "volume_m3": 12.0,
        "max_depth_m": 0.75,
        "mean_depth_m": 0.75,
    }
    assert res["cut"]["volume_m3"] == 16.0 and res["cut"]["area_m2"] == 16.0
    assert res["net_geometric_volume_m3"] == 4.0


def _mm_rounded_survey_of(p, n=10):
    """A survey equal to the design plane but rounded to the millimetre (|d| <= 0.0005 m)."""
    return grid(
        [
            [round(p.elevation_at(OX + (c + 0.5) * 2, OY - (r + 0.5) * 2), 3) for c in range(n)]
            for r in range(n)
        ]
    )


def test_without_tolerance_on_grade_is_exact_and_the_output_says_so():
    p = plane(1234.567, main=0.1, cross=0.05, az=12.0, x=OX + 1, y=OY - 1)
    res = compute_earthworks(_mm_rounded_survey_of(p), whole(10, 10), p)
    assert res["on_grade_rule"] == {
        "tolerance_m": None,
        "rule": "d == 0 exactly (no on_grade_tolerance_m given)",
    }
    assert "within_tolerance" not in res
    assert res["cut"]["area_m2"] + res["fill"]["area_m2"] > 0  # mm rounding reads as work


def test_explicit_on_grade_tolerance_classifies_survey_noise_as_on_grade():
    p = plane(1234.567, main=0.1, cross=0.05, az=12.0, x=OX + 1, y=OY - 1)
    s = _mm_rounded_survey_of(p)
    exact = compute_earthworks(s, whole(10, 10), p)
    res = compute_earthworks(
        s,
        whole(10, 10),
        p,
        on_grade_tolerance_m=0.001,
        topsoil_strip_depth_m=0.2,
        topsoil_scope="worked_cells",
    )
    assert res["on_grade_rule"] == {"tolerance_m": 0.001, "rule": "|d| <= tolerance_m"}
    assert res["cut"]["area_m2"] == 0.0 and res["fill"]["area_m2"] == 0.0
    assert res["on_grade_area_m2"] == 400.0
    assert res["topsoil"]["area_m2"] == 0.0  # no worked cells to strip
    wt = res["within_tolerance"]
    assert wt["area_m2"] == 400.0
    assert wt["residual_cut_volume_m3"] == pytest.approx(exact["cut"]["volume_m3"])
    assert wt["residual_fill_volume_m3"] == pytest.approx(exact["fill"]["volume_m3"])
    # the geometric net is independent of the tolerance
    assert res["net_geometric_volume_m3"] == pytest.approx(exact["net_geometric_volume_m3"])
    assert res["source_digest"] != exact["source_digest"]


def test_on_grade_tolerance_is_inclusive_and_validated():
    base = [[10.0] * 8 for _ in range(6)]
    s = grid(with_block(base, 1, 4, 2, 6, 10.5))  # 0.5 m mound, 24 m³
    at = compute_earthworks(s, whole(6, 8), plane(10.0), on_grade_tolerance_m=0.5)
    assert at["cut"]["volume_m3"] == 0.0
    assert at["within_tolerance"]["residual_cut_volume_m3"] == 24.0
    assert at["net_geometric_volume_m3"] == 24.0
    below = compute_earthworks(s, whole(6, 8), plane(10.0), on_grade_tolerance_m=0.25)
    assert below["cut"]["volume_m3"] == 24.0 and below["cut"]["area_m2"] == 48.0
    with pytest.raises(EarthworksInputError, match="on_grade_tolerance_m"):
        compute_earthworks(s, whole(6, 8), plane(10.0), on_grade_tolerance_m=-0.01)


def test_stepped_mound_max_and_mean_depth():
    base = [[10.0] * 4 for _ in range(4)]
    rows = with_block(base, 0, 1, 0, 1, 11.0)
    rows = with_block(rows, 0, 1, 1, 2, 10.5)  # 2 cells: depths 1.0 and 0.5 on 1 m grid
    res = compute_earthworks(grid(rows, cell=1.0), whole(4, 4, 1.0), plane(10.0))
    assert res["cut"]["volume_m3"] == 1.5
    assert res["cut"]["max_depth_m"] == 1.0
    assert res["cut"]["mean_depth_m"] == 0.75


# ------------------------------------------------------ boundary and holes


def test_boundary_clips_the_mound_to_cells_whose_centre_is_inside():
    base = [[10.0] * 8 for _ in range(6)]
    s = grid(with_block(base, 1, 4, 2, 6, 10.5))
    # Boundary covers columns 0..3 only (x up to OX+8): the mound's columns 2,3 remain.
    b = FieldBoundary(rect(OX, OY - 12, OX + 8, OY), CRS)
    res = compute_earthworks(s, b, plane(10.0))
    assert res["boundary"]["cells_inside"] == 6 * 4
    assert res["cut"]["volume_m3"] == 3 * 2 * 4.0 * 0.5  # 12 m³


def test_hole_over_the_mound_excludes_it():
    base = [[10.0] * 8 for _ in range(6)]
    s = grid(with_block(base, 1, 4, 2, 6, 10.5))
    hole = rect(OX + 4, OY - 8, OX + 12, OY - 2)  # exactly the mound footprint
    b = FieldBoundary(rect(OX, OY - 12, OX + 16, OY), CRS, holes=[hole])
    res = compute_earthworks(s, b, plane(10.0))
    assert res["cut"]["volume_m3"] == 0.0
    assert res["boundary"]["cells_inside"] == 48 - 12
    assert res["boundary"]["polygon_area_m2"] == 192.0 - 48.0
    assert res["boundary"]["holes"] == 1


def test_cell_centre_rule_on_a_non_aligned_boundary():
    s = flat(4, 4, 10.0, cell=1.0)
    # x in [OX+0.4, OX+2.6): centres 0.5, 1.5, 2.5 inside; 3.5 outside. y full height.
    b = FieldBoundary(rect(OX + 0.4, OY - 4, OX + 2.6, OY), CRS)
    cells = member_cells(s, b)
    assert sorted({c for _, c in cells}) == [0, 1, 2]
    assert len(cells) == 12


def test_triangle_boundary_membership():
    s = flat(4, 4, 10.0, cell=1.0)
    b = FieldBoundary([(OX, OY - 4), (OX + 4, OY - 4), (OX, OY)], CRS)  # lower-left half
    cells = set(member_cells(s, b))
    # centre (c+.5, -(r+.5)) relative; inside iff (c+.5) + (4-(r+.5)) < 4 ⇔ c < r
    assert cells == {(r, c) for r in range(4) for c in range(4) if c < r}


def test_oversized_lattice_is_refused_instead_of_exhausting_memory():
    s = flat(2, 2, 10.0, cell=0.01)
    b = FieldBoundary(rect(OX, OY - 100, OX + 100, OY), CRS)  # 10^8 cells at 1 cm
    with pytest.raises(EarthworksInputError, match="more than"):
        compute_earthworks(s, b, plane())


def test_hole_outside_outer_ring_is_refused():
    with pytest.raises(EarthworksInputError, match="outside the outer ring"):
        FieldBoundary(
            rect(OX, OY - 4, OX + 4, OY), CRS, holes=[rect(OX + 5, OY - 2, OX + 6, OY - 1)]
        )


def test_degenerate_ring_is_refused():
    with pytest.raises(EarthworksInputError, match="zero-area"):
        FieldBoundary([(OX, OY), (OX + 1, OY), (OX + 2, OY)], CRS)


# U-shaped outer ring: a notch x 6..14, y 0..-10 is cut out of a 20x20 square.
U_OUTER = [
    (OX, OY - 20),
    (OX + 20, OY - 20),
    (OX + 20, OY),
    (OX + 14, OY),
    (OX + 14, OY - 10),
    (OX + 6, OY - 10),
    (OX + 6, OY),
    (OX, OY),
]


def test_hole_whose_edge_leaves_a_concave_outer_ring_is_refused():
    # All four hole vertices lie inside the U, but its long edges cross the notch,
    # so even-odd parity would count the notch (outside the field) as inside.
    hole = rect(OX + 2, OY - 4, OX + 18, OY - 2)
    with pytest.raises(EarthworksInputError, match="crosses or touches the outer ring"):
        FieldBoundary(U_OUTER, CRS, holes=[hole])
    # The same U with a hole that stays inside one arm is a valid polygon.
    ok = FieldBoundary(U_OUTER, CRS, holes=[rect(OX + 1, OY - 4, OX + 5, OY - 2)])
    assert ok.area_m2 == 400 - 80 - 8


def test_hole_touching_the_outer_ring_is_refused():
    with pytest.raises(EarthworksInputError, match="outer ring"):
        FieldBoundary(rect(OX, OY - 8, OX + 8, OY), CRS, holes=[rect(OX, OY - 4, OX + 2, OY - 2)])


def test_overlapping_touching_and_nested_holes_are_refused():
    outer = rect(OX, OY - 20, OX + 20, OY)
    h1 = rect(OX + 2, OY - 10, OX + 10, OY - 2)
    with pytest.raises(EarthworksInputError, match="holes cross, touch or overlap"):
        FieldBoundary(outer, CRS, holes=[h1, rect(OX + 6, OY - 14, OX + 14, OY - 6)])
    with pytest.raises(EarthworksInputError, match="holes cross, touch or overlap"):
        FieldBoundary(outer, CRS, holes=[h1, rect(OX + 10, OY - 10, OX + 14, OY - 6)])
    with pytest.raises(EarthworksInputError, match="nested holes"):
        FieldBoundary(outer, CRS, holes=[h1, rect(OX + 4, OY - 8, OX + 6, OY - 6)])
    two = FieldBoundary(outer, CRS, holes=[h1, rect(OX + 12, OY - 18, OX + 18, OY - 12)])
    assert two.area_m2 == 400 - 64 - 36


@pytest.mark.parametrize(
    "ring",
    [
        [(OX, OY - 20), (OX + 20, OY), (OX + 20, OY - 12), (OX, OY)],  # asymmetric bowtie
        [(OX, OY - 20), (OX + 20, OY), (OX + 20, OY - 20), (OX, OY)],  # symmetric: zero net area
        # figure-of-eight pinched at a shared vertex (OX+4, OY-4)
        [
            (OX, OY),
            (OX + 4, OY - 4),
            (OX + 8, OY),
            (OX + 8, OY - 8),
            (OX + 4, OY - 4),
            (OX, OY - 8),
        ],
        # back-tracking spike along the top edge
        [(OX, OY - 8), (OX + 8, OY - 8), (OX + 8, OY), (OX + 12, OY), (OX, OY)],
    ],
)
def test_self_intersecting_outer_ring_is_refused(ring):
    with pytest.raises(EarthworksInputError, match="self-intersecting|folds back|zero-area"):
        FieldBoundary(ring, CRS)


def test_repeated_gps_vertices_are_not_mistaken_for_self_intersection():
    ring = [(OX, OY - 8), (OX + 8, OY - 8), (OX + 8, OY - 8), (OX + 8, OY), (OX, OY), (OX, OY)]
    b = FieldBoundary(ring, CRS)
    assert b.outer == tuple(rect(OX, OY - 8, OX + 8, OY))
    # collinear interior vertex (no turn) is a valid ring, not a spike
    assert FieldBoundary([(OX, OY - 8), (OX + 4, OY - 8), (OX + 8, OY - 8), (OX + 8, OY)], CRS)


# ---------------------------------------------------------------- NoData


def test_nodata_is_reported_as_unmeasured_and_never_zero_filled():
    rows = [[10.0] * 4 for _ in range(4)]
    rows[0][0] = None
    rows[3][2] = None
    res = compute_earthworks(grid(rows), whole(4, 4), plane(10.0))
    # If None were read as 0 m, the design at 10 m would produce 2 × 4 × 10 = 80 m³ fill.
    assert res["fill"]["volume_m3"] == 0.0
    assert res["coverage"]["unmeasured_nodata_area_m2"] == 8.0
    assert res["coverage"]["unmeasured_area_m2"] == 8.0
    assert res["coverage"]["measured_area_m2"] == 56.0
    assert res["coverage"]["measured_fraction"] == 14 / 16
    assert res["status"] == "partial_coverage"
    assert "not extrapolated" in res["coverage_note"]


def test_boundary_beyond_grid_extent_is_unmeasured_outside_grid():
    s = flat(2, 2, 10.0)
    b = FieldBoundary(rect(OX, OY - 4, OX + 8, OY), CRS)  # 2 extra columns beyond the grid
    res = compute_earthworks(s, b, plane(10.0))
    assert res["boundary"]["cells_inside"] == 4 + 4
    assert res["coverage"]["unmeasured_outside_grid_area_m2"] == 16.0
    assert res["coverage"]["measured_area_m2"] == 16.0
    assert res["status"] == "partial_coverage"


def test_nan_is_refused_rather_than_read_as_nodata():
    with pytest.raises(EarthworksInputError, match="NaN"):
        grid([[10.0, float("nan")], [10.0, 10.0]])


# --------------------------------------------------------------- refusals


@pytest.mark.parametrize("crs", ["EPSG:4326", "epsg:4326", "EPSG:4979"])
def test_geographic_crs_is_refused(crs):
    with pytest.raises(EarthworksInputError, match="geographic"):
        flat(2, 2, 10.0, crs=crs)


def test_pseudo_mercator_and_unverified_crs_are_refused():
    with pytest.raises(EarthworksInputError, match="Pseudo-Mercator"):
        flat(2, 2, 10.0, crs="EPSG:3857")
    with pytest.raises(EarthworksInputError, match="not on the verified"):
        flat(2, 2, 10.0, crs="EPSG:2263")  # NAD83 / New York (US feet)
    with pytest.raises(EarthworksInputError, match="EPSG:<code>"):
        flat(2, 2, 10.0, crs="WGS84")


@pytest.mark.parametrize("datum", ["", "   ", None])
def test_missing_vertical_datum_is_refused(datum):
    with pytest.raises(EarthworksInputError, match="vertical_datum"):
        flat(2, 2, 10.0, datum=datum)


@pytest.mark.parametrize(("h", "v"), [("m", "ft"), ("ft", "m"), ("us-ft", "us-ft"), ("m", "")])
def test_non_metre_or_mixed_units_are_refused(h, v):
    with pytest.raises(EarthworksInputError, match="unit"):
        flat(2, 2, 10.0, h_unit=h, v_unit=v)


def test_frame_mismatches_are_refused_not_reprojected():
    s = flat(2, 2, 10.0)
    other = FieldBoundary(rect(OX, OY - 4, OX + 4, OY), "EPSG:32639")
    with pytest.raises(EarthworksInputError, match="boundary crs"):
        compute_earthworks(s, other, plane())
    with pytest.raises(EarthworksInputError, match="target plane crs"):
        compute_earthworks(s, whole(2, 2), plane(crs="EPSG:32639"))
    with pytest.raises(EarthworksInputError, match="vertical datum"):
        compute_earthworks(s, whole(2, 2), plane(datum="EGM96"))


def test_ragged_grid_is_refused():
    with pytest.raises(EarthworksInputError, match=r"z\[1\]"):
        ElevationGrid(
            origin_x=OX,
            origin_y=OY,
            cell_size_m=1.0,
            rows=2,
            cols=2,
            z=((1.0, 1.0), (1.0,)),
            crs=CRS,
            vertical_datum=DATUM,
            source="s",
            accuracy_m=None,
            horizontal_unit="m",
            vertical_unit="m",
        )


def test_boundary_with_no_cell_centre_is_refused():
    s = flat(2, 2, 10.0)
    b = FieldBoundary(rect(OX + 100, OY - 102, OX + 102, OY - 100), CRS)
    b_tiny = FieldBoundary(rect(OX + 0.1, OY - 0.3, OX + 0.3, OY - 0.1), CRS)
    with pytest.raises(EarthworksInputError, match="no cell centre"):
        compute_earthworks(s, b_tiny, plane())
    res = compute_earthworks(s, b, plane())  # far away but contains centres: all outside grid
    assert res["coverage"]["measured_area_m2"] == 0.0
    assert res["coverage"]["unmeasured_outside_grid_area_m2"] == 4.0
    assert res["cut"]["volume_m3"] == 0.0 and res["fill"]["volume_m3"] == 0.0


def test_existing_surface_alias_is_the_grid_type():
    assert ExistingSurface is ElevationGrid
    with pytest.raises(dataclasses.FrozenInstanceError):
        flat(2, 2, 10.0).cell_size_m = 3.0  # type: ignore[misc]


# ----------------------------------------------------- slope sign convention


def test_slope_sign_convention_azimuth_zero():
    p = plane(10.0, main=1.0, cross=2.0, az=0.0)
    assert p.elevation_at(OX, OY + 100) == pytest.approx(11.0)  # +1 % rises northward
    assert p.elevation_at(OX + 50, OY) == pytest.approx(11.0)  # +2 % rises eastward
    assert p.elevation_at(OX, OY - 100) == pytest.approx(9.0)


def test_slope_sign_convention_azimuth_ninety():
    p = plane(10.0, main=1.0, cross=2.0, az=90.0)
    assert p.elevation_at(OX + 100, OY) == pytest.approx(11.0)  # main axis now east
    assert p.elevation_at(OX, OY - 50) == pytest.approx(11.0)  # cross axis 90° right: south
    assert p.elevation_at(OX, OY + 50) == pytest.approx(9.0)


def test_negative_main_slope_falls_along_axis_and_drives_cut():
    # Flat ground at 10 m, design falling 1 % to the east from the west edge (az = 90).
    s = flat(1, 4, 10.0, cell=10.0)
    res = compute_earthworks(s, whole(1, 4, 10.0), plane(10.0, main=-1.0, az=90.0))
    # design at centres x=5,15,25,35 → 9.95, 9.85, 9.75, 9.65; cut depths sum 0.8; ×100 m²
    assert res["cut"]["volume_m3"] == pytest.approx(80.0)
    assert res["fill"]["volume_m3"] == 0.0


# ----------------------------------------------------------- cross section


def test_cross_section_stations_existing_versus_design():
    rows = [[10.0, 10.5, None, 11.0]]
    s = grid(rows, cell=10.0)
    p = plane(10.0, main=1.0, az=90.0)  # rises 0.1 m per 10 m eastward from x=OX
    prof = cross_section(s, p, (OX, OY - 5), (OX + 35, OY - 5), 10.0, boundary=whole(1, 4, 10.0))
    assert [round(st["station_m"], 9) for st in prof] == [0.0, 10.0, 20.0, 30.0, 35.0]
    assert [st["existing_m"] for st in prof] == [10.0, 10.5, None, 11.0, 11.0]
    assert [round(st["design_m"], 9) for st in prof] == [10.0, 10.1, 10.2, 10.3, 10.35]
    assert prof[1]["cut_fill_m"] == pytest.approx(0.4)
    assert prof[2]["cut_fill_m"] is None  # NoData: no value invented
    assert prof[4]["cut_fill_m"] == pytest.approx(0.65)
    assert all(st["inside_boundary"] for st in prof)


def test_cross_section_membership_uses_the_volume_rule_on_edges():
    # Stations at the cell centres of a 1x8 grid; four centres lie exactly on edges:
    # x=0.5 outer left edge, x=2.5 hole left edge, x=4.5 hole right edge, x=7.5 outer right edge.
    s = flat(1, 8, 10.0, cell=1.0)
    b = FieldBoundary(
        rect(OX + 0.5, OY - 1, OX + 7.5, OY),
        CRS,
        holes=[rect(OX + 2.5, OY - 0.75, OX + 4.5, OY - 0.25)],
    )
    members = set(member_cells(s, b))
    assert members == {(0, 0), (0, 1), (0, 4), (0, 5), (0, 6)}
    prof = cross_section(
        s, plane(10.0), (OX + 0.5, OY - 0.5), (OX + 7.5, OY - 0.5), 1.0, boundary=b
    )
    assert [st["inside_boundary"] for st in prof] == [(0, c) in members for c in range(8)]
    assert [inside_field(b, s.cell_centre(0, c)) for c in range(8)] == [
        (0, c) in members for c in range(8)
    ]


def test_cross_section_beyond_grid_has_no_existing_value():
    s = flat(1, 1, 10.0)
    prof = cross_section(s, plane(10.0), (OX + 1, OY - 1), (OX + 5, OY - 1), 2.0)
    assert [st["existing_m"] for st in prof] == [10.0, None, None]
    assert all(st["design_m"] == 10.0 for st in prof)


# --------------------------------------------- optional inputs: omit, not default


def test_shrink_swell_and_topsoil_outputs_are_omitted_when_not_given():
    base = [[10.0] * 4 for _ in range(4)]
    res = compute_earthworks(grid(with_block(base, 0, 2, 0, 2, 10.5)), whole(4, 4), plane(10.0))
    for key in ("cut_loose_volume_m3", "fill_bank_volume_required_m3", "topsoil"):
        assert key not in res
    assert [i["item_code"] for i in res["quantities"]] == ["EW-CUT"]
    assert res["quantities_omitted_zero"] == ["EW-FILL"]  # 0 m³ fill is not a BoQ line


def test_shrink_swell_conversions_only_when_given():
    base = [[10.0] * 4 for _ in range(4)]
    rows = with_block(base, 0, 2, 0, 2, 10.5)  # cut 4×4×0.5 = 8 m³
    rows = with_block(rows, 3, 4, 0, 4, 9.5)  # fill 4×4×0.5 = 8 m³
    res = compute_earthworks(grid(rows), whole(4, 4), plane(10.0), swell_pct=25.0, shrink_pct=20.0)
    assert res["cut_loose_volume_m3"] == pytest.approx(10.0)
    assert res["fill_bank_volume_required_m3"] == pytest.approx(10.0)
    assert res["cut"]["volume_m3"] == 8.0  # geometric volume untouched
    with pytest.raises(EarthworksInputError, match="shrink_pct"):
        compute_earthworks(grid(rows), whole(4, 4), plane(10.0), shrink_pct=100.0)


def test_topsoil_items_only_with_explicit_depth_and_scope():
    base = [[10.0] * 4 for _ in range(4)]
    rows = with_block(base, 0, 2, 0, 2, 10.5)
    rows[3][3] = None
    s = grid(rows)
    worked = compute_earthworks(
        s,
        whole(4, 4),
        plane(10.0),
        topsoil_strip_depth_m=0.2,
        topsoil_scope="worked_cells",
        accept_partial_coverage=True,  # one NoData cell
    )
    assert worked["topsoil"]["area_m2"] == 16.0
    items = {i["item_code"]: i for i in worked["quantities"]}
    assert set(items) == {"EW-CUT", "EW-TOPSOIL-STRIP", "EW-TOPSOIL-RESPREAD"}
    assert worked["quantities_omitted_zero"] == ["EW-FILL"]
    assert items["EW-TOPSOIL-STRIP"]["quantity"] == pytest.approx(3.2)
    assert items["EW-TOPSOIL-RESPREAD"]["quantity"] == pytest.approx(3.2)
    assert worked["cut"]["volume_m3"] == 8.0  # topsoil not deducted from cut
    whole_scope = compute_earthworks(
        s, whole(4, 4), plane(10.0), topsoil_strip_depth_m=0.2, topsoil_scope="measured_boundary"
    )
    assert whole_scope["topsoil"]["area_m2"] == 15 * 4.0  # NoData cell not stripped
    with pytest.raises(EarthworksInputError, match="topsoil_scope"):
        compute_earthworks(s, whole(4, 4), plane(10.0), topsoil_strip_depth_m=0.2)
    with pytest.raises(EarthworksInputError, match="topsoil_scope"):
        compute_earthworks(s, whole(4, 4), plane(10.0), topsoil_scope="worked_cells")


# --------------------------------------------------------- quantity export


def test_quantity_export_items_and_input_digest():
    base = [[10.0] * 4 for _ in range(4)]
    rows = with_block(base, 0, 2, 0, 2, 10.5)
    a = compute_earthworks(grid(rows), whole(4, 4), plane(10.0))
    b = compute_earthworks(grid(rows), whole(4, 4), plane(10.0))
    c = compute_earthworks(grid(rows), whole(4, 4), plane(10.0, main=0.1))
    d = compute_earthworks(grid(rows, accuracy_m=0.05), whole(4, 4), plane(10.0))
    for item in a["quantities"]:
        assert set(item) == {
            "item_code",
            "description",
            "unit",
            "quantity",
            "source_digest",
            "coverage_status",
            "measured_fraction",
        }
        assert item["unit"] == "m3"
        assert item["source_digest"] == a["source_digest"]
        assert item["coverage_status"] == "complete" and item["measured_fraction"] == 1.0
        assert item["quantity"] > 0
    assert len(a["source_digest"]) == 64
    assert a["source_digest"] == b["source_digest"]
    assert a["source_digest"] != c["source_digest"]
    assert a["source_digest"] != d["source_digest"]  # accuracy is an input too
    cut = next(i for i in a["quantities"] if i["item_code"] == "EW-CUT")
    assert cut["quantity"] == 8.0


def test_partial_coverage_withholds_the_quantity_export_unless_accepted():
    rows = [[10.5] * 4 for _ in range(4)]
    for r in range(2):
        for c in range(4):
            rows[r][c] = None  # half the field is NoData
    s = grid(rows)
    res = compute_earthworks(s, whole(4, 4), plane(10.0))
    assert res["status"] == "partial_coverage"
    assert "quantities" not in res  # an understated quantity must not look complete
    assert res["quantities_withheld"]["reason"] == "partial_coverage"
    assert res["quantities_withheld"]["measured_fraction"] == 0.5
    assert res["quantities_withheld"]["unmeasured_area_m2"] == 32.0
    assert res["cut"]["volume_m3"] == 16.0  # the measured result is still reported
    ok = compute_earthworks(s, whole(4, 4), plane(10.0), accept_partial_coverage=True)
    (cut,) = ok["quantities"]
    assert cut["item_code"] == "EW-CUT" and cut["quantity"] == 16.0
    assert cut["coverage_status"] == "partial_coverage" and cut["measured_fraction"] == 0.5
    assert ok["source_digest"] != res["source_digest"]
    # boundary beyond the grid is partial coverage too
    beyond = compute_earthworks(
        flat(2, 2, 10.5), FieldBoundary(rect(OX, OY - 4, OX + 8, OY), CRS), plane()
    )
    assert "quantities" not in beyond and beyond["quantities_withheld"]["measured_fraction"] == 0.5
    with pytest.raises(EarthworksInputError, match="accept_partial_coverage"):
        compute_earthworks(s, whole(4, 4), plane(10.0), accept_partial_coverage="yes")


def test_zero_quantities_are_not_exported_as_boq_lines():
    res = compute_earthworks(
        flat(4, 4, 10.0),
        whole(4, 4),
        plane(10.0),
        topsoil_strip_depth_m=0.2,
        topsoil_scope="worked_cells",
    )
    assert res["quantities"] == []
    assert res["quantities_omitted_zero"] == [
        "EW-CUT",
        "EW-FILL",
        "EW-TOPSOIL-STRIP",
        "EW-TOPSOIL-RESPREAD",
    ]


# ------------------------------------------------ best fit is only a suggestion


def test_best_fit_plane_recovers_a_known_plane_and_is_never_applied():
    truth = plane(12.0, main=0.4, cross=-0.3, az=45.0, x=OX + 10, y=OY - 10)
    s = ElevationGrid(
        origin_x=OX,
        origin_y=OY,
        cell_size_m=2.0,
        rows=10,
        cols=10,
        z=tuple(
            tuple(truth.elevation_at(OX + (c + 0.5) * 2, OY - (r + 0.5) * 2) for c in range(10))
            for r in range(10)
        ),
        crs=CRS,
        vertical_datum=DATUM,
        source="synthetic",
        accuracy_m=None,
        horizontal_unit="m",
        vertical_unit="m",
    )
    sug = suggest_best_fit_plane(
        s, whole(10, 10), main_axis_azimuth_deg=45.0, reference_x=OX + 10, reference_y=OY - 10
    )
    assert isinstance(sug, PlaneSuggestion) and sug.status == "suggestion_only"
    assert sug.reference_elevation_m == pytest.approx(12.0)
    assert sug.main_slope_pct == pytest.approx(0.4)
    assert sug.cross_slope_pct == pytest.approx(-0.3)
    assert sug.rms_residual_m == pytest.approx(0.0, abs=1e-9)
    with pytest.raises(EarthworksInputError, match="TargetPlane is required"):
        compute_earthworks(s, whole(10, 10), sug)  # type: ignore[arg-type]


# ------------------------------------------------------- survey-point import


SURVEY_CSV = """Point_ID,Easting,Northing,Elevation,code
P1,500000.5,1699999.5,10.0,gnd
P2,500000.9,1699999.1,10.4,gnd
P3,500003.5,1699999.5,11.0,gnd
P4,500010.0,1699999.5,99.0,offgrid
"""


def test_survey_csv_import_bins_points_without_interpolation():
    pts = parse_survey_points_csv(SURVEY_CSV)
    assert [p.point_id for p in pts] == ["P1", "P2", "P3", "P4"]
    imp = grid_from_survey_points(
        pts,
        origin_x=OX,
        origin_y=OY,
        cell_size_m=1.0,
        rows=2,
        cols=4,
        crs=CRS,
        vertical_datum=DATUM,
        source="rtk-export.csv",
        accuracy_m=0.02,
        horizontal_unit="m",
        vertical_unit="m",
    )
    g = imp["grid"]
    assert g.z[0][0] == pytest.approx(10.2)  # mean of P1, P2
    assert g.z[0][3] == 11.0
    assert g.z[0][1] is None and g.z[1][0] is None  # no point → NoData, not interpolated
    assert imp["points_outside_grid"] == 1
    assert imp["points_used"] == 3
    assert imp["cells_with_points"] == 2 and imp["cells_without_points"] == 6
    assert imp["max_within_cell_range_m"] == pytest.approx(0.4)
    res = compute_earthworks(g, whole(2, 4, 1.0), plane(10.0))
    assert res["cut"]["volume_m3"] == pytest.approx(1.2)
    assert res["coverage"]["unmeasured_nodata_area_m2"] == 6.0


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("id,x,y\nP1,1,2\n", "z column"),
        ("id,x,y,z\nP1,1,2,3\nP1,4,5,6\n", "duplicate"),
        ("id,x,y,z\nP1,1,2,abc\n", "not a number"),
        ("id,x,y,z\nP1,1,2,nan\n", "not finite"),
        ("id,x,y,z\n", "no data rows"),
        ("", "empty"),
    ],
)
def test_survey_csv_bad_rows_are_refused_not_skipped(text, match):
    with pytest.raises(EarthworksInputError, match=match):
        parse_survey_points_csv(text)


def test_survey_import_refuses_geographic_coordinates():
    with pytest.raises(EarthworksInputError, match="geographic"):
        grid_from_survey_points(
            [SurveyPoint("a", 44.2, 15.3, 2200.0)],
            origin_x=44.0,
            origin_y=15.5,
            cell_size_m=0.0001,
            rows=10,
            cols=10,
            crs="EPSG:4326",
            vertical_datum=DATUM,
            source="s",
            accuracy_m=None,
            horizontal_unit="m",
            vertical_unit="m",
        )


_ENGINE_PKG = ("precision_agriculture",)
_ENGINE_MOD = "earthworks"


def _imports_engine(path, root) -> bool:
    """True iff ``path`` imports the engine in any spelling.

    Resolved with ``ast`` (absolute and relative imports): ``import
    [shared.]precision_agriculture.earthworks``, ``from [shared.]precision_agriculture
    import earthworks``, ``from [shared.]precision_agriculture.earthworks import …``,
    ``from . import earthworks`` inside the package. A dotted string mentioning
    ``precision_agriculture.earthworks`` (importlib) counts too.
    """
    import ast

    text = path.read_text(encoding="utf-8", errors="ignore")
    if _ENGINE_MOD not in text:  # every spelling names the module
        return False
    if "precision_agriculture.earthworks" in text:
        return True
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False
    pkg_parts = list(path.relative_to(root).parent.parts)

    def is_pkg(mod: list[str]) -> bool:
        return tuple(mod[-len(_ENGINE_PKG) :]) == _ENGINE_PKG

    def is_engine(mod: list[str]) -> bool:
        for i in range(len(mod)):
            if mod[i] == _ENGINE_MOD and is_pkg(mod[:i]):
                return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(is_engine(a.name.split(".")) for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            base = pkg_parts[: len(pkg_parts) - node.level + 1] if node.level else []
            mod = base + (node.module.split(".") if node.module else [])
            if is_engine(mod):
                return True
            if is_pkg(mod) and any(a.name == _ENGINE_MOD for a in node.names):
                return True
    return False


def _engine_importers(root, bases=("services", "shared")) -> list[str]:
    return sorted(
        str(p.relative_to(root))
        for base in bases
        for p in (root / base).rglob("*.py")
        if p.name != "earthworks.py"
        and not p.name.startswith("test_")
        and "tests" not in p.parts
        and _imports_engine(p, root)
    )


@pytest.mark.parametrize(
    ("rel", "source", "wired"),
    [
        ("services/a/x.py", "from shared.precision_agriculture import earthworks\n", True),
        (
            "services/a/x.py",
            "from shared.precision_agriculture import (\n    other,\n    earthworks as ew,\n)\n",
            True,
        ),
        ("services/a/x.py", "import shared.precision_agriculture.earthworks as ew\n", True),
        (
            "services/a/x.py",
            "from shared.precision_agriculture.earthworks import compute_earthworks\n",
            True,
        ),
        ("services/a/x.py", "from precision_agriculture import earthworks\n", True),
        ("shared/precision_agriculture/y.py", "from . import earthworks\n", True),
        ("shared/precision_agriculture/y.py", "from .earthworks import TargetPlane\n", True),
        ("shared/z/y.py", "from ..precision_agriculture import earthworks\n", True),
        ("services/a/x.py", "from shared.precision_agriculture import fertigation_plan\n", False),
        ("services/a/x.py", "import earthworks_helpers\n", False),
    ],
)
def test_engine_import_detector_sees_every_import_spelling(tmp_path, rel, source, wired):
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_text(source, encoding="utf-8")
    assert _engine_importers(tmp_path) == ([rel] if wired else [])


def _api_engine_importers(root) -> list[str]:
    """Production modules under the platform ``api`` package that import ``api.earthworks``."""
    import ast

    found = []
    for p in sorted((root / "services/sahool-platform/api").rglob("*.py")):
        if p.name == "earthworks.py" or p.name.startswith("test_") or "tests" in p.parts:
            continue
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                hit = any(a.name == "api.earthworks" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                hit = (
                    (node.level == 0 and node.module == "api.earthworks")
                    or (node.level == 1 and node.module == "earthworks")
                    or (
                        node.module in {"api", None}
                        and any(a.name == "earthworks" for a in node.names)
                    )
                )
            else:
                continue
            if hit:
                found.append(str(p.relative_to(root)))
                break
    return found


def test_the_engine_lives_beside_its_only_production_consumer():
    """Placement contract: the engine moved next to its first production consumer.

    It started in shared/ as an unwired library and had to move beside its first consumer
    when one landed. #1817 made api/farm_economics.py (estimate_earthworks_cost, reached
    from routers/economics.py) that consumer: no copy stays in shared/, nothing imports the
    old shared path, and a second production consumer must be reviewed here, not silently
    added.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    assert not (root / "shared/precision_agriculture/earthworks.py").exists()
    assert _engine_importers(root) == [], "the old shared engine path is still imported"
    assert _api_engine_importers(root) == ["services/sahool-platform/api/farm_economics.py"]


ROOT = Path(__file__).resolve().parents[1]


def _assert_engine_placement(root):
    """The owner-approved move must retain one implementation and a real consumer."""
    import ast
    import json

    platform = root / "services" / "sahool-platform"
    engine = platform / "api" / "earthworks.py"
    assert engine.is_file(), "earthworks must reside beside its consumer"
    assert not (root / "shared/precision_agriculture/earthworks.py").exists()
    implementations = sorted(
        p.relative_to(root).as_posix()
        for base in ("services", "shared")
        for p in (root / base).rglob("earthworks.py")
    )
    assert implementations == [engine.relative_to(root).as_posix()]
    assert _engine_importers(root) == [], "legacy earthworks import remains"
    baseline = json.loads(
        (root / "docs/architecture/platform_python_module_baseline.json").read_text(
            encoding="utf-8"
        )
    )
    assert baseline["modules"].count("api/earthworks.py") == 1
    assert baseline["baseline_python_module_count"] == len(baseline["modules"])

    def function(path, name):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return next(
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        )

    consumer = function(platform / "api/farm_economics.py", "estimate_earthworks_cost")
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "api.earthworks"
        and any(alias.name == "compute_earthworks_from_rtk" for alias in node.names)
        for node in ast.walk(consumer)
    )
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "compute_earthworks_from_rtk"
        for node in ast.walk(consumer)
    )
    route = function(platform / "api/routers/economics.py", "economics_feasibility_endpoint")
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "router"
        and node.func.attr == "post"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "/api/v1/economics/feasibility"
        for node in route.decorator_list
    )
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_in_threadpool"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "estimate_earthworks_cost"
        for node in ast.walk(route)
    )


def test_engine_is_relocated_and_reachable_from_feasibility():
    _assert_engine_placement(ROOT)


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "missing",
        "unadmitted",
        "legacy_import",
        "no_engine_import",
        "no_engine_call",
        "route_method",
        "route_path",
        "no_route_call",
    ],
)
def test_placement_guard_refuses_regressions(tmp_path, fault):
    import shutil

    paths = (
        "services/sahool-platform/api/earthworks.py",
        "services/sahool-platform/api/farm_economics.py",
        "services/sahool-platform/api/routers/economics.py",
        "docs/architecture/platform_python_module_baseline.json",
    )
    for rel in paths:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, target)
    _assert_engine_placement(tmp_path)
    if fault == "duplicate":
        target = tmp_path / "shared/precision_agriculture/earthworks.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(tmp_path / paths[0], target)
    elif fault == "missing":
        (tmp_path / paths[0]).unlink()
    elif fault == "unadmitted":
        target = tmp_path / paths[3]
        target.write_text(
            target.read_text(encoding="utf-8").replace('    "api/earthworks.py",\n', ""),
            encoding="utf-8",
        )
    elif fault == "legacy_import":
        target = tmp_path / "shared/legacy.py"
        target.parent.mkdir(parents=True)
        target.write_text("from shared.precision_agriculture import earthworks\n", encoding="utf-8")
    elif fault == "no_engine_call":
        target = tmp_path / paths[1]
        target.write_text(
            target.read_text(encoding="utf-8").replace("compute_earthworks_from_rtk(", "other("),
            encoding="utf-8",
        )
    elif fault == "no_engine_import":
        target = tmp_path / paths[1]
        target.write_text(
            target.read_text(encoding="utf-8").replace(
                "from api.earthworks import", "from api.earthworks_elsewhere import"
            ),
            encoding="utf-8",
        )
    elif fault in {"route_method", "route_path"}:
        target = tmp_path / paths[2]
        before = '@router.post("/api/v1/economics/feasibility")'
        after = (
            '@router.get("/api/v1/economics/feasibility")'
            if fault == "route_method"
            else '@router.post("/api/v1/economics/feasibility-v0")'
        )
        text = target.read_text(encoding="utf-8")
        assert before in text
        target.write_text(text.replace(before, after), encoding="utf-8")
    else:
        target = tmp_path / paths[2]
        target.write_text(
            target.read_text(encoding="utf-8").replace(
                "estimate_earthworks_cost, req.", "other, req."
            ),
            encoding="utf-8",
        )
    with pytest.raises(AssertionError):
        _assert_engine_placement(tmp_path)
