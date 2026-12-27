"""The productivity zones a team is sent to describe the map they are shown.

Owner's replay of 2026-12-27 (S1-S6): the weak zone moved when the file was rotated, the
separability described an assignment nobody saw, the grid's outline hid how little was
classified, one image listed under six indices counted as six days, the stated basis was not the
one used, and a long answer lost its outlines before the sampling plan was made.
"""

from __future__ import annotations

import json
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


@pytest.mark.parametrize(
    ("columns", "share"), [(16, 1.0), (12, 0.75), (10, 0.625), (9, None), (1, None)]
)
def test_the_share_of_the_field_is_told_and_too_little_is_refused(columns, share):
    grid = _grid(16, 16, lambda r, c: _RAMP[r][c] if c < columns else None)
    out = PZ.propose_productivity_zones({"bbox": _BBOX, "zone_count": 2, "ndvi_grid": grid})
    if share is None:
        assert out["status"] == "insufficient_data" and out["productivity_zones"] == []
        assert out["reason_codes"] == ["too_little_of_the_field_classified"]
        assert out["classified_field_share"] == pytest.approx(columns / 16, abs=2e-3)
        assert out["confidence"] is None
    else:
        assert out["classified_field_share"] == share
        assert out["grid_footprint_field_coverage"] == 1.0
        assert ("part_of_the_field_not_classified" in out["limitations"]) is (share < 1)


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
    drawn = {"zones": [{"zone_id": target["zone_id"], "geometry": {"type": "Polygon"}}]}
    assert PZ.with_proposed_outlines(drawn, proposed) == drawn


def test_a_zone_left_without_points_is_named():
    zones = _asked(None)["productivity_zones"]
    plan = plan_soil_sampling({"zones": [zones[0], {"zone_id": "lost"}]}, field_id="f")
    assert plan["zones_without_points"] == ["lost"]
    nothing = plan_soil_sampling({"zones": [{"zone_id": "lost"}]}, field_id="f")
    assert nothing["soil_sampling_plan"] is None and nothing["zones_without_points"] == ["lost"]


def test_what_the_answer_keeps_is_still_bounded():
    huge = {"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * 70_000}}
    assert tool_governance.sanitize_tool_result(huge)["data"] == "[omitted:result_too_large]"
    large = {"tool": "get_alerts", "outcome": "executed", "data": {"x": "y" * 9_000}}
    kept = tool_governance.sanitize_tool_result(large)
    assert kept["data"] == large["data"]
    assert _outbound_tool_result(kept, False)["data"] == "[omitted:result_too_large]"
    assert kept["data"] == large["data"]
