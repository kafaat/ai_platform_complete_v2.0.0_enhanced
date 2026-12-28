"""The productivity zones a team is sent to describe the map they are shown.

Owner's replay of 2026-12-27 (S1-S6): the weak zone moved when the file was rotated, the
separability described an assignment nobody saw, the grid's outline hid how little was
classified, one image listed under six indices counted as six days, the stated basis was not the
one used, and a long answer lost its outlines before the sampling plan was made.
"""

from __future__ import annotations

import json
import math
import os
import random
import sys

import pytest

pytestmark = pytest.mark.unit

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from services.ai_agronomist import ai_evidence_runtime as runtime  # noqa: E402
from services.ai_agronomist import productivity_zones as PZ  # noqa: E402
from services.ai_agronomist import productivity_zones_clustering as C  # noqa: E402
from services.ai_agronomist import tool_governance, tool_loop  # noqa: E402
from services.ai_agronomist.ai_generation import _outbound_tool_result  # noqa: E402
from services.ai_agronomist.soil_sampling_planner import (  # noqa: E402
    plan_copies_for_platform,
    plan_soil_sampling,
)
from shared.ai.tool_schema import tool_definitions  # noqa: E402

ZONES, PLAN = "generate_productivity_zones", "plan_soil_sampling"
_BBOX = [44.0, 16.0, 44.016, 16.016]


def _grid(rows, cols, fn):
    return [[fn(r, c) for c in range(cols)] for r in range(rows)]


def _rot90(grid):
    return [list(row) for row in zip(*grid[::-1], strict=True)]


def _classes(out, rows, cols):
    """The class of every cell, read back from the published outlines."""
    from shapely.geometry import Point, shape

    outlines = [(z["productivity_class"], shape(z["geometry"])) for z in out["zones"]]
    return _grid(
        rows,
        cols,
        lambda r, c: next(
            (cls for cls, o in outlines if o.contains(Point(c + 0.5, rows - r - 0.5))), None
        ),
    )


def _map(ndvi, k, *, smooth=False, **aux):
    rows, cols = len(ndvi), len(ndvi[0])
    out = C.zones_from_ndvi_grid(ndvi, [0, 0, cols, rows], k, smooth=smooth, aux_grids=aux or None)
    return out, _classes(out, rows, cols) if out else None


# ── S1: the weak zone is a place, not a position in the file ────────────────────────────


def test_a_tie_in_ndvi_never_names_the_weak_half():
    # NDVI averages the same north and south; the other two layers alone tell them apart.
    ndvi = _grid(
        8, 8, lambda r, c: {(0, 0): 0.2, (4, 0): 0.2, (0, 7): 0.8, (4, 7): 0.8}.get((r, c), 0.5)
    )
    moisture = _grid(8, 8, lambda r, c: 0.1 if r < 4 else 0.7)
    out, _ = _map(ndvi, 2, ndmi=moisture, msavi=moisture)
    assert out["feature_names"] == ["ndvi"]
    assert out["layers_left_out"] == dict.fromkeys(("ndmi", "msavi"), "classes_not_ordered_by_ndvi")
    assert out["ndvi_centroids"][0] < out["ndvi_centroids"][1]


@pytest.mark.parametrize("k", [None, 2, 3, 4])
def test_the_map_does_not_depend_on_how_the_file_is_turned(k):
    for seed in range(12):
        rng = random.Random(seed)
        # Few distinct values, so ties are common.
        ndvi = _grid(9, 7, lambda _r, _c: rng.choice([0.2, 0.3, 0.45, 0.5, 0.7]))  # noqa: B023
        ndmi = _grid(9, 7, lambda _r, _c: rng.choice([0.1, 0.4, 0.6]))  # noqa: B023
        base, here = _map(ndvi, k, smooth=True, ndmi=ndmi)
        for turn in range(1, 4):
            ndvi, ndmi, here = _rot90(ndvi), _rot90(ndmi), _rot90(here)
            out, there = _map(ndvi, k, smooth=True, ndmi=ndmi)
            assert there == here, (seed, turn)
            for name in ("ndvi_centroids", "cluster_separability", "feature_names", "smoothing"):
                assert out[name] == base[name], (seed, turn, name)


def test_values_ndvi_does_not_tell_apart_get_fewer_zones_or_none():
    assert C.zones_from_ndvi_grid([[0.5, 0.5], [0.5001, 0.5001]], [0, 0, 2, 2], 2) is None
    out, _ = _map([[0.2, 0.2, 0.7], [0.2, 0.2, 0.7001]], 3)
    assert out["k_effective"] == 2 and out["ndvi_centroids"] == [0.2, 0.7]
    asked = PZ.propose_productivity_zones(
        {"bbox": _BBOX, "zone_count": 3, "ndvi_grid": [[0.2, 0.2, 0.7], [0.2, 0.2, 0.7001]]}
    )
    assert "fewer_zones_than_requested" in asked["limitations"]


# ── S2: separability and means belong to the final map ──────────────────────────────────


def _between_share(ndvi, classes):
    groups = {}
    for r, row in enumerate(classes):
        for c, cls in enumerate(row):
            if cls is not None:
                groups.setdefault(cls, []).append(ndvi[r][c])
    cells = [v for g in groups.values() for v in g]
    mean = sum(cells) / len(cells)
    total = sum((v - mean) ** 2 for v in cells)
    within = sum((v - sum(g) / len(g)) ** 2 for g in groups.values() for v in g)
    return 1 - within / total, {cls: sum(g) / len(g) for cls, g in groups.items()}


def test_separability_is_that_of_the_zones_shown():
    # Moisture decides the classes; half the cells sit nearer the other class's NDVI mean.
    ndvi = _grid(8, 8, lambda r, c: (0.3 if r < 4 else 0.5) + (0.3 if c % 2 else 0.0))
    ndmi = _grid(8, 8, lambda r, c: 0.1 if r < 4 else 0.9)
    out, classes = _map(ndvi, 2, ndmi=ndmi, msavi=ndmi)
    assert out["feature_names"] == ["ndvi", "ndmi", "msavi"]
    share, _means = _between_share(ndvi, classes)
    assert out["cluster_separability"] == pytest.approx(share, abs=1e-3)
    assert out["cluster_separability"] < 0.5


def test_smoothing_is_counted_and_the_numbers_follow_it():
    # A weak block, and one weak cell alone inside the good part.
    ndvi = _grid(8, 8, lambda r, c: 0.2 if (r < 3 and c < 3) or (r, c) == (6, 6) else 0.7)
    out, classes = _map(ndvi, 2, smooth=True)
    share, means = _between_share(ndvi, classes)
    assert classes[6][6] == "high"
    assert out["smoothing"]["low_cells_moved_to_another_class"] >= 1
    assert out["smoothing"]["cells_moved"] >= 1
    assert out["cluster_separability"] == pytest.approx(share, abs=1e-3)
    assert out["ndvi_centroids"] == [round(means["low"], 3), round(means["high"], 3)]
    asked = PZ.propose_productivity_zones({"bbox": _BBOX, "zone_count": 2, "ndvi_grid": ndvi})
    assert "smoothing_merged_some_low_cells" in asked["limitations"]
    assert asked["smoothing"] == out["smoothing"]


def test_smoothing_never_erases_the_whole_weak_class():
    ndvi = _grid(9, 9, lambda r, c: 0.2 if c == 4 else 0.7)
    out, classes = _map(ndvi, 2, smooth=True)
    assert [row[4] for row in classes] == ["low"] * 9
    assert out["smoothing"]["low_cells_moved_to_another_class"] == 0
    # With three classes the map would still look complete without it.
    ndvi = _grid(9, 9, lambda r, c: 0.2 if c == 4 else 0.5 if r < 4 else 0.8)
    out, classes = _map(ndvi, 3, smooth=True)
    assert [row[4] for row in classes] == ["low"] * 9
    assert out["k_effective"] == 3 and out["spatially_smoothed"] is True


# ── S3: how much of the field was classified ────────────────────────────────────────────

_RAMP = _grid(16, 16, lambda r, c: 0.25 if r < 8 else 0.75)


def test_a_map_left_unsmoothed_is_said_to_be():
    """Smoothing this one leaves two classes no NDVI order, so the map is shown as measured."""
    grid = [[0.25, 0.25, 0.25], [0.75, 0.5, 0.25], [0.75, 0.25, 0.75]]
    asked = {"boundary": _outline(_BBOX), "zone_count": 3}
    out = PZ.propose_productivity_zones(asked | {"ndvi_grid": grid})
    assert out["status"] == "proposal" and "zones_not_smoothed" in out["limitations"]
    plain = PZ.propose_productivity_zones(asked | {"ndvi_grid": _RAMP})
    assert "zones_not_smoothed" not in plain["limitations"]


def test_a_patchy_layer_does_not_empty_the_map():
    whole = _grid(16, 16, lambda r, c: r / 16)
    patchy = _grid(16, 16, lambda r, c: 0.4 if c < 6 else None)
    out, _ = _map(_RAMP, 2, ndmi=whole, msavi=patchy)
    assert out["feature_names"] == ["ndvi", "ndmi"]
    assert out["layers_left_out"] == {"msavi": "too_few_cells_shared_with_ndvi"}
    assert sum(z["pixel_area"] for z in out["zones"]) == 256


def test_layers_that_are_each_enough_can_be_too_few_together():
    left = _grid(16, 16, lambda r, c: r / 16 if c < 11 else None)
    right = _grid(16, 16, lambda r, c: r / 16 if c >= 5 else None)
    out, _ = _map(_RAMP, 2, ndmi=left, msavi=right)
    assert out["feature_names"] == ["ndvi", "ndmi"]
    assert sum(z["pixel_area"] for z in out["zones"]) == 11 * 16


# A strong field with a weak strip along one side, 4 columns of 10.
_STRIP = _grid(10, 10, lambda r, c: 0.8 if c < 6 else 0.2)


@pytest.mark.parametrize(
    ("layer", "reason"),
    [
        (lambda r, c: (r + c) / 20 if c < 6 else None, "hides_an_ndvi_class"),
        (lambda r, c: (r + c) / 20 if c < 8 else None, "hides_an_ndvi_class"),
        (lambda r, c: 0.4 if c < 6 else None, "hides_an_ndvi_class"),
        (lambda r, c: 0.4, "one_value_everywhere"),
        (lambda r, c: (r + c) / 20 if c * 10 + r < 59 else None, "too_few_cells_shared_with_ndvi"),
    ],
)
def test_a_layer_never_takes_the_weak_strip_off_the_map(layer, reason):
    """60 of the 100 cells were enough, whichever 60: a layer that ends where the weak strip
    begins left a map of the strong part alone, and a higher confidence."""
    alone, _ = _map(_STRIP, 2)
    out, _ = _map(_STRIP, 2, ndmi=_grid(10, 10, layer))
    assert out["layers_left_out"] == {"ndmi": reason}
    assert out["zones"] == alone["zones"] and sum(z["pixel_area"] for z in out["zones"]) == 100


def test_what_a_layer_says_of_ground_ndvi_did_not_see_does_not_count():
    ndvi = [[None] * 10, *_STRIP[1:]]
    out, _ = _map(ndvi, 2, ndmi=_grid(10, 10, lambda r, c: 0.4 if r else c / 10))
    assert out["layers_left_out"] == {"ndmi": "one_value_everywhere"}


def test_a_layer_that_sees_enough_of_every_class_is_used():
    out, _ = _map(_STRIP, 2, ndmi=_grid(10, 10, lambda r, c: _STRIP[r][c] if r < 6 else None))
    assert out["feature_names"] == ["ndvi", "ndmi"] and not out["layers_left_out"]


def _outline(bbox):
    w, s, e, n = bbox
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


@pytest.mark.parametrize(
    ("columns", "share"), [(16, 1.0), (12, 0.75), (10, 0.625), (9, None), (1, None)]
)
def test_the_share_of_the_field_is_told_and_too_little_is_refused(columns, share):
    grid = _grid(16, 16, lambda r, c: _RAMP[r][c] if c < columns else None)
    out = PZ.propose_productivity_zones(
        {"boundary": _outline(_BBOX), "zone_count": 2, "ndvi_grid": grid}
    )
    if share is None:
        assert out["status"] == "insufficient_data" and out["productivity_zones"] == []
        assert out["reason_codes"] == ["too_little_of_the_field_classified"]
        assert out["classified_field_share"] == pytest.approx(columns / 16, abs=2e-3)
        assert out["confidence"] is None
    else:
        assert out["classified_field_share"] == share
        assert out["grid_footprint_field_coverage"] == 1.0
        assert ("part_of_the_field_not_classified" in out["limitations"]) is (share < 1)


_DIAMOND = {
    "type": "Polygon",
    "coordinates": [
        [[44.008, 16.0], [44.016, 16.008], [44.008, 16.016], [44.0, 16.008], [44.008, 16.0]]
    ],
}


def _pivot(corners=96):
    ring = [
        [44.008 + 0.008 * math.cos(a), 16.008 + 0.008 * math.sin(a)]
        for a in (2 * math.pi * i / corners for i in range(corners))
    ]
    return {"type": "Polygon", "coordinates": [[*ring, ring[0]]]}


_CROSSED = {
    "type": "Polygon",
    "coordinates": [[[44.0, 16.0], [44.016, 16.016], [44.016, 16.0], [44.0, 16.01], [44.0, 16.0]]],
}


def _seen_in(outline, columns=32):
    """What raster sends: the cells outside the field's outline are empty."""
    from shapely.geometry import Point, shape

    field = shape(outline)
    west, _s, _e, north = _BBOX
    size = 0.016 / 32
    return _grid(
        32,
        32,
        lambda r, c: (
            (0.25 if r < 16 else 0.75)
            if c < columns
            and field.contains(Point(west + (c + 0.5) * size, north - (r + 0.5) * size))
            else None
        ),
    )


@pytest.mark.parametrize("stored", [_DIAMOND, json.dumps(_DIAMOND)])
def test_the_share_is_of_the_field_not_of_the_rectangle_around_it(stored):
    asked = {"bbox": _BBOX, "zone_count": 2, "ndvi_grid": _seen_in(_DIAMOND)}
    out = PZ.propose_productivity_zones(
        asked, evidence_context={"field_profile": {"geometry": stored}}
    )
    assert out["status"] == "proposal" and out["classified_field_share"] > 0.9
    assert "share_of_the_field_not_measured" not in out["limitations"]
    # Cells sent beyond the outline add nothing to its share.
    past = asked | {"ndvi_grid": _grid(32, 32, lambda r, _c: 0.25 if r < 16 else 0.75)}
    whole = PZ.propose_productivity_zones(
        past, evidence_context={"field_profile": {"geometry": stored}}
    )
    assert whole["classified_field_share"] == 1.0
    empty = PZ.propose_productivity_zones(
        asked | {"ndvi_grid": _seen_in(_DIAMOND, columns=16)},
        evidence_context={"field_profile": {"geometry": stored}},
    )
    assert empty["reason_codes"] == ["too_little_of_the_field_classified"]
    assert 0.4 < empty["classified_field_share"] < 0.6


@pytest.mark.parametrize(
    "profile",
    [None, {}, {"geometry": None}, {"geometry": "{"}, {"geometry": {"type": "Point"}}]
    + [{"geometry": _outline([10.0, 10.0, 11.0, 11.0])}]
    # A row, not an outline; one cut on its way; one that crosses itself; an empty one.
    + [{"geometry": {"type": "Feature", "geometry": _DIAMOND}}]
    + [{"geometry": {**_pivot(), "coordinates": [_pivot()["coordinates"][0][:50]]}}]
    + [{"geometry": _CROSSED}]
    + [{"geometry": {"type": "Polygon", "coordinates": [[]]}}],
)
def test_a_field_of_unknown_outline_gets_no_share_and_says_so(profile):
    out = PZ.propose_productivity_zones(
        {"bbox": _BBOX, "zone_count": 2, "ndvi_grid": _seen_in(_DIAMOND)},
        evidence_context={"field_profile": profile},
    )
    assert out["status"] == "proposal" and out["classified_field_share"] is None
    assert "share_of_the_field_not_measured" in out["limitations"]
    assert "part_of_the_field_not_classified" not in out["limitations"]


def _square(west, south, side):
    east, north = west + side, south + side
    ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]
    return ring


# Two plots, the first around a pond.
_PLOTS = [
    [_square(44.001, 16.001, 0.006), _square(44.003, 16.003, 0.002)],
    [_square(44.009, 16.009, 0.006)],
]


@pytest.mark.parametrize("cut", [False, True])
def test_a_field_of_two_plots_is_measured_and_a_cut_pond_is_not(cut):
    """The pond is no part of the field, and an outline cut in any of its rings is unknown."""
    plots = json.loads(json.dumps(_PLOTS))
    seen = _seen_in({"type": "MultiPolygon", "coordinates": plots})
    if cut:
        plots[0][1] = plots[0][1][:4]
    out = PZ.propose_productivity_zones(
        {"bbox": _BBOX, "zone_count": 2, "ndvi_grid": seen},
        evidence_context={
            "field_profile": {"geometry": {"type": "MultiPolygon", "coordinates": plots}}
        },
    )
    assert out["status"] == "proposal"
    if cut:
        assert out["classified_field_share"] is None
    else:
        assert out["classified_field_share"] == pytest.approx(1.0, abs=0.01)


def test_a_twentieth_of_the_field_left_out_is_said():
    whole = {"type": "Polygon", "coordinates": [_square(44.0, 16.0, 0.016)]}
    out = PZ.propose_productivity_zones(
        {"bbox": _BBOX, "zone_count": 2, "ndvi_grid": _seen_in(whole, 30)},
        evidence_context={"field_profile": {"geometry": whole}},
    )
    assert out["classified_field_share"] == pytest.approx(30 / 32, abs=0.001)
    assert "part_of_the_field_not_classified" in out["limitations"]


@pytest.mark.parametrize(("columns", "share"), [(32, 0.99), (21, 0.7), (16, None)])
def test_the_share_of_a_drawn_pivot_as_the_platform_sends_it(columns, share):
    """Through the platform's own trimming, then the advisor's own fetcher."""
    from api.field_context import apply_final_context_budget

    stored = {
        "field_id": "f-1",
        "field_profile": {"field_id": "f-1", "geometry": _pivot()},
        "imagery_timeline": {},
        "operations_timeline": {"events": []},
    }
    pack = json.loads(json.dumps(apply_final_context_budget(stored)[0]))
    pack |= {"ndvi_grid": _seen_in(_pivot(), columns), **_history(_DAYS, "ndvi")}
    fetch = runtime._build_agent_tool_fetcher(field_state={}, ai_pack=pack, annotations={})
    out = fetch(ZONES, {"field_id": "f-1", "bbox": _BBOX, "zone_count": 2})
    if share is None:
        assert out["reason_codes"] == ["too_little_of_the_field_classified"]
        assert out["classified_field_share"] == pytest.approx(0.5, abs=0.02)
    else:
        assert out["classified_field_share"] == pytest.approx(share, abs=0.02)
        assert ("part_of_the_field_not_classified" in out["limitations"]) is (columns < 32)


def test_an_outline_that_crosses_itself_measures_nothing():
    """Asked by the grid's own identity: no rectangle is sent."""
    out = PZ.propose_productivity_zones(
        {"zone_count": 2},
        evidence_context={
            "field_profile": {"geometry": _CROSSED},
            "ndvi_grid": _seen_in(_DIAMOND),
            "grid_metadata": {"ndvi": _meta(32, 32)},
        },
    )
    assert out["status"] == "proposal" and out["classified_field_share"] is None


def _meta(rows=16, cols=16):
    """The identity raster sends with a grid that covers ``_BBOX``."""
    west, _south, _east, north = _BBOX
    return {
        "acquisition_date": "2026-12-01",
        "scene_id": "S2-1",
        "bbox": _BBOX,
        "grid_identity": {
            "crs": "EPSG:4326",
            "transform": [0.016 / cols, 0, west, 0, -0.016 / rows, north],
            "rows": rows,
            "cols": cols,
            "geometry_revision": 1,
        },
    }


def test_a_call_that_names_only_the_field_is_measured_too():
    grid = _grid(16, 16, lambda r, c: _RAMP[r][c] if c < 3 else None)
    pack = _pack() | {
        "ndvi_grid": grid,
        "grid_metadata": {"ndvi": _meta()},
        "field_profile": {"geometry": _outline(_BBOX)},
    }
    fetcher = runtime._build_agent_tool_fetcher(field_state={}, ai_pack=pack, annotations={})
    out = fetcher(ZONES, {"field_id": "f-1", "zone_count": 2})
    assert out["reason_codes"] == ["too_little_of_the_field_classified"], out
    assert out["classified_field_share"] == pytest.approx(3 / 16, abs=2e-3)


def test_the_floor_is_sixty_percent():
    boundary = _outline(_BBOX)
    grid = _grid(20, 20, lambda r, c: (0.25 if r < 10 else 0.75) if r * 20 + c < 240 else None)
    # Exactly 60 % of the cells: three fifths of the rows.
    at_floor = PZ.propose_productivity_zones(
        {"boundary": boundary, "zone_count": 2, "ndvi_grid": grid}
    )
    assert at_floor["classified_field_share"] == 0.6 and at_floor["status"] == "proposal"


def test_the_floor_of_a_layer_counts_the_ndvi_cells_not_what_is_left():
    # 11/16 then 7/16 of the NDVI cells: the second is 64 % of the first, 44 % of NDVI.
    first = _grid(16, 16, lambda r, c: r / 16 if c < 11 else None)
    second = _grid(16, 16, lambda r, c: r / 16 if c < 7 else None)
    out, _ = _map(_RAMP, 2, ndmi=first, msavi=second)
    assert out["layers_left_out"] == {"msavi": "too_few_cells_shared_with_ndvi"}


def test_no_class_is_erased_by_giving_another_its_cells_back():
    rng, checked = random.Random(5), 0
    for _ in range(4000):
        labels = _grid(4, 4, lambda r, c: rng.choice((0, 1, 2, 3, None)))
        have = {v for row in labels for v in row if v is not None}
        final = C._smoothed(labels)
        assert {v for row in final for v in row if v is not None} == have
        assert [[v is None for v in row] for row in final] == [
            [v is None for v in row] for row in labels
        ]
        checked += final != labels
    assert checked > 1000


# ── S4: listing an index is not another day ─────────────────────────────────────────────


def _history(days, *indices, **extra):
    dates = [{"date": day} for day in days]
    blocks = {name: {"available": True, "dates": dates, "total": len(dates)} for name in indices}
    total = len(dates) * len(indices)
    return {
        "imagery_timeline": {
            "per_indicator": blocks,
            "total_dates": total,
            "unique_scene_dates": len(set(days)),
            **extra,
        }
    }


_DAYS = ["2026-11-01", "2026-11-11", "2026-11-21", "2026-12-01"]


def _asked(context):
    return PZ.propose_productivity_zones(
        {"bbox": _BBOX, "zone_count": 2, "ndvi_grid": _RAMP}, evidence_context=context
    )


def test_unread_indices_add_neither_days_nor_confidence():
    alone = _asked(_history(_DAYS, "ndvi"))
    listed = _asked(_history(_DAYS, "ndvi", "ndmi", "evi", "savi", "reci", "msavi"))
    assert alone["source_evidence_dates"] == listed["source_evidence_dates"] == 4
    confidence = [z["confidence"] for z in alone["productivity_zones"]]
    assert confidence == [z["confidence"] for z in listed["productivity_zones"]]
    other_days = _history(_DAYS, "ndvi")
    other_days["imagery_timeline"]["per_indicator"]["evi"] = {
        "available": True,
        "dates": [{"date": f"2026-10-{d:02d}"} for d in range(1, 21)],
        "total": 20,
    }
    assert _asked(other_days)["source_evidence_dates"] == 4


def test_two_scenes_of_one_day_are_one_day_and_cut_dates_still_count():
    assert _asked(_history(_DAYS + _DAYS, "ndvi"))["source_evidence_dates"] == 4
    cut = _history(_DAYS, "ndvi", unique_scene_dates=9)
    cut["imagery_timeline"]["per_indicator"]["ndvi"]["dates_omitted_by_budget"] = 30
    assert _asked(cut)["source_evidence_dates"] == 9


def test_the_sampling_plan_counts_the_same_days():
    zones = _asked(None)["productivity_zones"]
    plan = plan_soil_sampling(
        {"zones": zones}, field_id="f", evidence_context=_history(_DAYS, "ndvi", "ndmi", "evi")
    )
    assert plan["soil_sampling_plan"]["source_evidence_dates"] == 4


# ── S5: the basis stated is the basis used ──────────────────────────────────────────────


@pytest.mark.parametrize("basis", ["soil", "weather", "yield", "hybrid", "ndvi_stability"])
def test_a_basis_the_engine_cannot_use_is_refused(basis):
    ok, reason = tool_governance.validate_tool_args(ZONES, {"basis": basis})
    assert (ok, reason) == (False, "invalid_enum:basis")
    out = PZ.propose_productivity_zones({"bbox": _BBOX, "basis": basis, "ndvi_grid": _RAMP})
    assert out["status"] == "insufficient_data" and out["productivity_zones"] == []
    assert out["basis_requested"] == basis and out["basis"] is None


def test_every_layer_of_the_contract_offers_the_same_bases():
    manifest = json.dumps(tool_definitions(["can_read_historical_imagery"]))
    assert ZONES in manifest
    assert "ndvi_stability" not in manifest
    assert tool_governance._ENUMS["basis"] == set(PZ.SUPPORTED_BASES)
    for basis in PZ.SUPPORTED_BASES:
        assert tool_governance.validate_tool_args(ZONES, {"basis": basis}) == (True, None)


def test_the_basis_says_what_the_zones_were_made_from():
    out = _asked(None)
    assert (out["basis_requested"], out["basis"]) == ("multi_index", "ndvi")
    columns = _grid(16, 16, lambda r, c: 0.2 if c < 8 else 0.6)
    layered = {
        "boundary": _outline(_BBOX),
        "zone_count": 2,
        "ndvi_grid": _RAMP,
        "grid_metadata": {"ndvi": _meta(), "ndmi": _meta()},
    }
    alone = PZ.propose_productivity_zones(layered | {"basis": "ndvi", "ndmi_grid": columns})
    assert alone["feature_names"] == ["ndvi"] and alone["basis"] == "ndvi"
    same = _grid(16, 16, lambda r, c: 0.1 if r < 8 else 0.5)
    both = PZ.propose_productivity_zones(layered | {"ndmi_grid": same})
    assert both["feature_names"] == ["ndvi", "ndmi"] and both["basis"] == "multi_index"
    # A layer that shaped the zones adds a little confidence; one that was left out adds none.
    patchy = _grid(16, 16, lambda r, c: 0.1 if c < 4 else None)
    dropped = PZ.propose_productivity_zones(layered | {"ndmi_grid": patchy})
    confidence = {
        name: answer["productivity_zones"][0]["confidence"]
        for name, answer in (("alone", alone), ("both", both), ("dropped", dropped))
    }
    assert confidence["both"] > confidence["alone"] == confidence["dropped"]
    assert "some_layers_left_out" in dropped["limitations"]
    assert "some_layers_left_out" not in both["limitations"]


# ── S6: the model reads a short copy; the next step gets the whole result ───────────────


def _pack():
    # Sixteen zones: their outlines do not fit the model's budget.
    grid = _grid(16, 16, lambda r, c: 0.25 if (r // 4 + c // 4) % 2 else 0.75)
    return {"field_id": "f-1", "ndvi_grid": grid, **_history(_DAYS, "ndvi")}


def _run(fetcher, *calls):
    return tool_loop.run_tool_calls(
        [{"id": f"c{i}", "tool": tool, "params": params} for i, (tool, params) in enumerate(calls)],
        allowed_capabilities=["can_read_historical_imagery", "can_read_canonical_field_state"],
        fetcher=fetcher,
        tenant_id="t",
        actor="a",
        timestamp="2026-12-27T00:00:00Z",
    )["tool_calls"]


def _fetcher():
    return runtime._build_agent_tool_fetcher(field_state={}, ai_pack=_pack(), annotations={})


_ASK = {"field_id": "f-1", "bbox": _BBOX, "zone_count": 2}


def test_a_plan_made_from_named_zones_reaches_the_ground():
    fetcher = _fetcher()
    (zoning,) = _run(fetcher, (ZONES, _ASK))
    kept = zoning["data"]["productivity_zones"]
    assert len(kept) == 16 and all(z["geometry"] for z in kept)

    read = _outbound_tool_result(zoning, False)
    assert len(json.dumps(tool_governance.for_model(zoning), ensure_ascii=False).encode()) <= 8000
    seen = read["data"]["productivity_zones"]
    assert [z["zone_id"] for z in seen] == [z["zone_id"] for z in kept]
    assert not any(z.get("geometry") for z in seen)
    assert all(z["geometry"] for z in kept), "cutting the model's copy leaves the answer whole"

    (plan,) = _run(fetcher, (PLAN, {"field_id": "f-1", "zones": seen, "samples_per_zone": 2}))
    placed = {p["zone_id"] for p in plan["data"]["sample_points"]}
    assert placed == {z["zone_id"] for z in kept}
    assert plan["data"]["zones_without_points"] == []
    # The plan itself is over the model's budget, and its owner still gets the copy.
    assert len(json.dumps(plan, ensure_ascii=False).encode()) > 8000
    (copy,) = plan_copies_for_platform([plan], "f-1")
    assert len(copy["sample_points"]) == plan["data"]["soil_sampling_plan"]["total_samples"]
    assert len(json.dumps(tool_governance.for_model(plan), ensure_ascii=False).encode()) <= 8000


def test_a_prescription_for_named_zones_gets_their_outlines(monkeypatch):
    fetcher, asked = _fetcher(), []
    monkeypatch.setattr(
        runtime, "generate_vra_prescription", lambda params, **_kw: asked.append(params) or {}
    )
    (zoning,) = _run(fetcher, (ZONES, _ASK))
    first = zoning["data"]["productivity_zones"][0]
    fetcher("generate_vra_prescription", {"zones": [{"zone_id": first["zone_id"]}]})
    assert asked[0]["zones"][0]["geometry"] == first["geometry"]


def test_a_zone_that_could_be_two_is_not_guessed():
    first, second = _asked(None), _asked(None)
    for zone in second["productivity_zones"]:
        zone["geometry"] = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
        zone["area_ha"] += 1
    proposed = first["productivity_zones"] + second["productivity_zones"]
    target = first["productivity_zones"][0]
    by_id = {"zones": [{"zone_id": target["zone_id"]}]}
    assert PZ.with_proposed_outlines(by_id, proposed) == by_id
    exact = {"zones": [{"zone_id": target["zone_id"], "area_ha": target["area_ha"]}]}
    (zone,) = PZ.with_proposed_outlines(exact, proposed)["zones"]
    assert zone["geometry"] == target["geometry"]
    other_class = {"zones": [{"zone_id": target["zone_id"], "productivity_class": "medium"}]}
    assert PZ.with_proposed_outlines(other_class, first["productivity_zones"]) == other_class
    for own in ({"geometry": {"type": "Polygon"}}, {"bbox": _BBOX}):
        drawn = {"zones": [{"zone_id": target["zone_id"], **own}]}
        assert PZ.with_proposed_outlines(drawn, first["productivity_zones"]) == drawn


def test_a_zone_left_without_points_is_named():
    zones = _asked(None)["productivity_zones"]
    plan = plan_soil_sampling({"zones": [zones[0], {"zone_id": "lost"}]}, field_id="f")
    assert plan["zones_without_points"] == ["lost"]
    nothing = plan_soil_sampling({"zones": [{"zone_id": "lost"}]}, field_id="f")
    assert nothing["soil_sampling_plan"] is None and nothing["zones_without_points"] == ["lost"]
    # A zone whose every point falls outside the field drawn is named as well.
    west, south, east, north = _BBOX
    far = [west + 1, south, east + 1, north]
    outside = {"zone_id": "outside", "geometry": _outline(far), "bbox": far}
    plan = plan_soil_sampling(
        {"zones": [zones[0], outside], "boundary": _outline(_BBOX)}, field_id="f"
    )
    assert plan["zones_without_points"] == ["outside"] and plan["sample_points"]


def test_what_the_answer_keeps_is_still_bounded():
    huge = {"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * 70_000}}
    assert tool_governance.sanitize_tool_result(huge)["data"] == "[omitted:result_too_large]"
    large = {"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * 9_000}}
    kept = tool_governance.sanitize_tool_result(large)
    assert kept["data"] == large["data"]
    assert _outbound_tool_result(kept, False)["data"] == "[omitted:result_too_large]"
    assert kept["data"] == large["data"]


_MIXED = (30_000, 45_000, 60_000)


def _large_plan(points, scene="S2-1"):
    return {
        "tool": PLAN,
        "outcome": "executed",
        "data": {
            "field_id": "f-1",
            "soil_sampling_plan": {"plan_id": "ssp-1"},
            "sample_points": [
                {
                    "sample_id": f"ss-{i}",
                    "zone_id": f"pz-low-{i}",
                    "priority": "high",
                    "point": {"type": "Point", "coordinates": [44.0 + i / 1e4, 16.0]},
                    "depth_cm": [0, 30],
                    "location_id": f"core-{i}",
                    "indicators": ["ndvi"],
                    "indicator_sources": {"ndvi": {"scene_id": scene}},
                    "analytes": ["phosphorus_available_mg_kg"] * 16,
                }
                for i in range(points)
            ],
        },
    }


def test_a_large_plan_keeps_its_positions():
    kept = tool_governance.sanitize_tool_result(_large_plan(158))
    points = kept["data"]["sample_points"]
    assert len(points) == 158 and "analytes" not in points[0]
    assert all(p["point"]["coordinates"] and p["depth_cm"] == [0, 30] for p in points)
    # What ties a laboratory result to its core and to the image the zone came from.
    assert points[3]["location_id"] == "core-3" and points[3]["indicators"] == ["ndvi"]
    assert points[3]["indicator_sources"] == {"ndvi": {"scene_id": "S2-1"}}
    assert kept["data"]["details_omitted_reason"] == "result_budget"
    larger = tool_governance.sanitize_tool_result(_large_plan(190, "S2-" * 60))["data"][
        "sample_points"
    ]
    assert len(larger) == 190 and "indicator_sources" not in larger[0]
    assert all(p["point"]["coordinates"] and p["location_id"] for p in larger)
    (copy,) = plan_copies_for_platform([kept], "f-1")
    assert copy["sample_points"] == points


def test_the_model_can_name_every_zone_of_a_patchy_field():
    zones = [
        {
            "zone_id": f"pz-medium-{i}",
            "productivity_class": "medium",
            "area_ha": 10.123,
            "ndvi_centroid": 0.512,
            "confidence": 0.61,
            "drivers": ["ndvi_grid_kmeans"] * 5,
        }
        for i in range(75)
    ]
    kept = tool_governance.sanitize_tool_result(
        {"tool": ZONES, "outcome": "executed", "data": {"productivity_zones": zones}}
    )
    read = tool_governance.for_model(kept)["data"]["productivity_zones"]
    assert [z["zone_id"] for z in read] == [z["zone_id"] for z in zones]


def test_the_results_of_one_answer_fit_together():
    big = {"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * 55_000}}
    plan = _large_plan(120)
    results = [tool_governance.sanitize_tool_result(r) for r in (plan, big, big, big)]
    out = tool_governance.within_answer_budget(results)
    size = sum(len(json.dumps(r, ensure_ascii=False).encode()) for r in out)
    assert size <= tool_governance._MAX_ANSWER_BYTES
    assert out[0] == results[0], "the plan is cut last"
    small = {"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * 30_000}}
    largest = [tool_governance.sanitize_tool_result(r) for r in (_large_plan(90), *[small] * 3)]
    assert tool_governance.within_answer_budget(largest)[0] == largest[0]
    assert [r["data"] == big["data"] for r in out].count(True) == 1
    assert tool_governance.within_answer_budget(results[:2]) == results[:2]
    # The largest is cut first: cutting the smallest would cut more results than needed.
    mixed = [{"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * n}} for n in _MIXED]
    mixed = [tool_governance.sanitize_tool_result(r) for r in mixed]
    out = tool_governance.within_answer_budget(mixed)
    assert [a == b for a, b in zip(out, mixed, strict=True)] == [True, True, False]
