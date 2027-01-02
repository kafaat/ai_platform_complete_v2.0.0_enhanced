"""F01: NL-GIS ``ndvi_drop`` compares the two dates on the raster common valid mask.

A per-scene ``mean`` is taken over whatever pixels were valid on that date, so a field whose
valid area shifts between dates shows a trend that is not there (a constant field reads 0.433
then 0.567). raster-service owns the fix (``common_mask=true`` on ``/timeseries``: per-point
``common_mask_mean`` plus a ``common_mask`` object with status and coverage, see
``services/raster-service/time_series.py``). Pinned here:

1. ``latest_index_points(common_mask=True)`` asks raster for the common mask and carries its
   status/coverage on every point; the default call is unchanged;
2. the drop is computed on ``common_mask_mean`` only when the mask status is ``ok`` and its
   coverage passes the owner's minimum; otherwise the field is "comparison unavailable" with a
   reason, never a number.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.path.join(ROOT, "services", "sahool-platform"))

from api import raster_service_client as rsc  # noqa: E402


def _nl():
    pytest.importorskip("fastapi")
    import api.main  # noqa: F401 — initialise api.main before the routers
    from api.routers import nl_gis

    return nl_gis


def _mask(status="ok", ratio=0.6, minimum=0.5, reason=None):
    return {
        "status": status,
        "reason": reason,
        "field_mask_basis": "saved_field_geometry",
        "common_coverage_ratio": ratio,
        "min_common_coverage": minimum,
    }


def _pair(latest_raw, prev_raw, latest_cm, prev_cm, mask):
    pts = [
        {"datetime": "2026-11-10", "mean": latest_raw, "common_mask_mean": latest_cm},
        {"datetime": "2026-10-31", "mean": prev_raw, "common_mask_mean": prev_cm},
    ]
    if mask is not None:
        for p in pts:
            p["common_mask"] = mask
    return pts


# ── the shared helper: opt-in only ───────────────────────────────────────────────────


def _fake_raster(body, calls):
    async def fake_get_json(path, *, tenant_id=None, params=None, timeout_s=15.0):
        calls.append((path, dict(params or {})))
        if path.endswith("/available-dates"):
            return {
                "field_id": "F-1",
                "dates": [
                    {"date": "2026-11-10", "has_cog": True},
                    {"date": "2026-10-31", "has_cog": True},
                ],
            }
        return body

    return fake_get_json


@pytest.mark.parametrize("basis", ["saved_field_geometry", "scene_valid_union", None, "unknown"])
async def test_latest_points_common_mask_is_requested_and_carried(monkeypatch, basis):
    calls: list = []
    body = {
        "points": [
            {"datetime": "2026-10-31", "scene_id": "A", "mean": 0.567, "common_mask_mean": 0.5},
            {"datetime": "2026-11-10", "scene_id": "B", "mean": 0.433, "common_mask_mean": 0.5},
        ],
        "common_mask": {
            "status": "ok",
            "reason": None,
            "field_mask_basis": basis,
            "common_coverage_ratio": 0.6,
            "min_common_coverage": 0.5,
            "scenes": [],
            "rule": "…",
        },
    }
    monkeypatch.setattr(rsc, "raster_get_json", _fake_raster(body, calls))
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
    series = [c for c in calls if c[0].endswith("/timeseries")]
    assert "common_mask" not in series[0][1], f"readable dates are chosen first: {series}"
    assert series[-1][1].get("common_mask") == "true", f"common mask not requested: {series}"
    assert series[-1][1]["dates"] == "2026-11-10,2026-10-31", series
    assert [p["datetime"] for p in got] == ["2026-11-10", "2026-10-31"], got
    assert [p["common_mask_mean"] for p in got] == [0.5, 0.5], got
    assert got[0]["common_mask"] == {
        "status": "ok",
        "reason": None,
        "field_mask_basis": basis,
        "common_coverage_ratio": 0.6,
        "min_common_coverage": 0.5,
    }, f"each point carries the mask status/coverage: {got[0]}"
    expected = (0.5, 0.5, 0.6) if basis == "saved_field_geometry" else "owner_field_mask_unverified"
    assert _nl()._common_mask_pair(got[0], got[1]) == expected


async def test_latest_points_default_call_does_not_ask_for_the_common_mask(monkeypatch):
    calls: list = []
    body = {"points": [{"datetime": "2026-11-10", "mean": 0.5}]}
    monkeypatch.setattr(rsc, "raster_get_json", _fake_raster(body, calls))
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=1)
    series = [c for c in calls if c[0].endswith("/timeseries")]
    assert "common_mask" not in series[0][1], f"other callers must stay unchanged: {series}"
    assert "common_mask" not in got[0], got


async def test_raw_mean_overflow_cannot_become_a_zero_observation(monkeypatch):
    body = {
        "points": [
            {"datetime": "2026-11-10", "mean": 10**400},
            {"datetime": "2026-10-31", "mean": 0.0},
        ]
    }
    monkeypatch.setattr(rsc, "raster_get_json", _fake_raster(body, []))
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=2)
    assert [(point["datetime"], point["mean"]) for point in got] == [("2026-10-31", 0.0)]


async def test_latest_points_common_mask_missing_object_is_carried_as_none(monkeypatch):
    calls: list = []
    body = {"points": [{"datetime": "2026-11-10", "mean": 0.5}]}
    monkeypatch.setattr(rsc, "raster_get_json", _fake_raster(body, calls))
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=1, common_mask=True)
    assert got[0]["common_mask"] is None, f"an absent mask is not invented: {got}"


async def test_common_mask_is_asked_over_the_two_latest_readable_dates_only(monkeypatch):
    """Devin on #1773: with three readable scenes, the spare third date went into the mask
    request, and raster's scene selection could keep the older pair and drop the newest
    scene. The mask is now asked over the two latest readable dates exactly, and a spare
    date stands in only for a scene raster could not read."""
    calls: list = []
    dates = ["2026-11-10", "2026-11-05", "2026-10-31", "2026-10-20"]
    raw_means = {dates[0]: 0.41, dates[2]: 0.52, dates[3]: 0.55}

    async def fake_get_json(path, *, tenant_id=None, params=None, timeout_s=15.0):
        calls.append((path, dict(params or {})))
        if path.endswith("/available-dates"):
            return {"field_id": "F-1", "dates": [{"date": d, "has_cog": True} for d in dates]}
        if (params or {}).get("common_mask") == "true":
            asked = params["dates"].split(",")
            return {
                # A spare image in the response must not displace either selected date.
                "points": [
                    {"datetime": d, "scene_id": d, "mean": raw_means[d], "common_mask_mean": 0.5}
                    for d in [dates[-1], *asked]
                ],
                "common_mask": _mask(),
            }
        # 2026-11-05 has a COG but no real grid: raster drops it from the plain read.
        return {
            "points": [
                {"datetime": day, "scene_id": day, "mean": mean} for day, mean in raw_means.items()
            ]
        }

    monkeypatch.setattr(rsc, "raster_get_json", fake_get_json)
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
    masked = [c for c in calls if c[1].get("common_mask") == "true"]
    assert len(masked) == 1, calls
    assert masked[0][1]["dates"] == "2026-11-10,2026-10-31", (
        f"the mask must cover the two latest readable scenes only, not the spares: {masked}"
    )
    assert [p["datetime"] for p in got] == ["2026-11-10", "2026-10-31"], got
    assert all(p["common_mask"]["status"] == "ok" for p in got), got


async def test_common_mask_outage_after_selection_is_none_not_no_data(monkeypatch):
    async def fake_get_json(path, *, tenant_id=None, params=None, timeout_s=15.0):
        if path.endswith("/available-dates"):
            return {"field_id": "F-1", "dates": [{"date": "2026-11-10", "has_cog": True}]}
        if (params or {}).get("common_mask") == "true":
            raise RuntimeError("raster down")
        return {"points": [{"datetime": "2026-11-10", "mean": 0.5}]}

    monkeypatch.setattr(rsc, "raster_get_json", fake_get_json)
    assert await rsc.latest_index_points("F-1", tenant_id="t", count=1, common_mask=True) is None


@pytest.mark.parametrize(
    "change",
    [
        "unread_selected",
        "missing_selected",
        "refused_selected",
        "nonfinite_selected",
        "duplicate_selected",
        "drone_selected",
        "malformed_unread",
    ],
)
async def test_common_mask_second_read_must_preserve_the_selected_images(monkeypatch, change):
    """Both images were readable first; the second read must not silently downgrade the pair."""
    latest = "2026-11-10"
    previous = "2026-10-31"
    points = [
        {"datetime": latest, "mean": 0.4},
        {"datetime": previous, "mean": 0.6},
    ]

    async def fake_get_json(path, *, params=None, **kwargs):
        if path.endswith("/available-dates"):
            return {
                "field_id": "F-1",
                "dates": [{"date": p["datetime"], "has_cog": True} for p in points],
            }
        if (params or {}).get("common_mask") != "true":
            return {"points": points}
        assert params["dates"] == f"{latest},{previous}"
        masked = [{**p, "common_mask_mean": p["mean"]} for p in points]
        body = {"points": masked, "common_mask": _mask()}
        if change == "unread_selected":
            body["unreadable_dates"] = [latest]
        elif change == "missing_selected":
            body["points"] = masked[1:]
        elif change == "refused_selected":
            masked[0]["quality_gate_passed"] = False
        elif change == "nonfinite_selected":
            masked[0]["mean"] = float("nan")
        elif change == "duplicate_selected":
            masked.append(masked[0].copy())
        elif change == "drone_selected":
            masked[0]["drone_image"] = True
        else:
            body["unreadable_dates"] = "not a list"
        return body

    monkeypatch.setattr(rsc, "raster_get_json", fake_get_json)
    assert await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True) is None


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"common_valid_pixels": 1},
        {"common_valid_pixels": 0},
        {"common_valid_pixels": True},
        {"field_pixels": 0},
        {"field_pixels": 1},
        {"field_pixels": 3.0},
        {"common_coverage_ratio": 0.9},
        {"scenes_used": 1},
        {"scenes_excluded": 1},
        {"exclusions": [{"datetime": "2026-10-31"}]},
    ],
)
async def test_ok_mask_counts_must_support_the_reported_drop(monkeypatch, change):
    mask = {
        **_mask(ratio=0.666667),
        "common_valid_pixels": 2,
        "field_pixels": 3,
        "scenes_used": 2,
        "scenes_excluded": 0,
        "exclusions": [],
        **change,
    }
    points = [
        {"datetime": day, "scene_id": day, "mean": 0.5, "common_mask_mean": mean}
        for day, mean in (("2026-11-10", 0.3), ("2026-10-31", 0.6))
    ]
    body = {"points": points, "common_mask": mask}
    monkeypatch.setattr(rsc, "raster_get_json", _fake_raster(body, []))
    pair = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
    if change:
        assert pair is None
    else:
        assert pair and _nl()._common_mask_pair(*pair) == (0.3, 0.6, 0.666667)


# ── NL-GIS drop on the common mask ───────────────────────────────────────────────────


@pytest.mark.parametrize("basis", ["saved_field_geometry", "scene_valid_union", None])
async def test_raster_pixel_intersection_to_ndvi_drop(monkeypatch, basis):
    """Both raw means are 0.5; only the shared pixels reveal the 25% drop."""
    import numpy as np

    spec = importlib.util.spec_from_file_location(
        "raster_time_series", ROOT / "services" / "raster-service" / "time_series.py"
    )
    raster = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(raster)
    scenes = [
        {"datetime": "2026-10-31", "scene_id": "A", "values": [[0.6, 0.6, 0.3, np.nan]]},
        {"datetime": "2026-11-10", "scene_id": "B", "values": [[0.45, 0.45, np.nan, 0.6]]},
    ]
    points = [
        {"datetime": s["datetime"], "scene_id": s["scene_id"], "mean": 0.5, "geometry_revision": 4}
        for s in scenes
    ]
    aligned = {
        "scenes": scenes,
        "field_mask": np.ones((1, 4), dtype=bool),
        "field_mask_basis": basis or "saved_field_geometry",
        "geometry_revision": 4,
    }
    masked = [dict(p) for p in points]
    analysis = raster.apply_common_mask({"trend": {"index": "ndvi"}}, masked, aligned)
    assert analysis["common_mask"]["status"] == "ok"
    if basis is None:
        # Simulate an older wire response omitting the provenance key entirely.
        del analysis["common_mask"]["field_mask_basis"]

    async def read(path, *, params, **kwargs):
        if params.get("common_mask") == "true":
            return {"points": masked, **analysis}
        return await _fake_raster({"points": points}, [])(path, params=params)

    monkeypatch.setattr(rsc, "raster_get_json", read)
    out = await _nl()._raster_ndvi_drop(
        {"fields": [{"field_id": "F-1"}]}, {"threshold_pct": 20}, "t"
    )
    coverage = out["coverage"]
    if basis == "saved_field_geometry":
        assert coverage["complete"] is True
        (item,) = out["items"]
        assert (item["ndvi_prev"], item["ndvi_latest"], item["drop_pct"]) == (0.6, 0.45, 25.0)
        assert item["common_coverage_ratio"] == 0.5
    else:
        assert out["items"] == []
        assert coverage["complete"] is False
        assert coverage["comparison_unavailable_fields"] == [
            {"field_id": "F-1", "reason": "owner_field_mask_unverified"}
        ]


async def _run(nl, monkeypatch, series, threshold=15):
    seen: list = []

    async def raster(field_id, **kw):
        seen.append(kw)
        return series[field_id]

    monkeypatch.setattr(nl, "latest_index_points", raster)
    fields = [{"field_id": k, "name": k} for k in series]
    out = await nl._raster_ndvi_drop({"fields": fields}, {"threshold_pct": threshold}, "t")
    assert seen and all(kw.get("common_mask") is True for kw in seen), (
        f"NDVI drop must ask raster for the common mask: {seen}"
    )
    return out


async def test_constant_field_with_shifting_coverage_reports_no_drop(monkeypatch):
    """The synthetic witness: raw means 0.567 → 0.433 (a 23.6% 'drop'), common mask 0.5 → 0.5."""
    nl = _nl()
    out = await _run(nl, monkeypatch, {"W": _pair(0.433, 0.567, 0.5, 0.5, _mask())})
    assert out["items"] == [], f"a constant field must not report a drop: {out}"
    assert out["coverage"]["complete"] is True, out["coverage"]
    assert out["coverage"]["comparison_unavailable"] == 0, out["coverage"]


@pytest.mark.parametrize("basis", ["scene_valid_union", None, "unknown"])
async def test_unverified_field_mask_cannot_complete_field_trend(monkeypatch, basis):
    mask = _mask()
    if basis is None:
        mask.pop("field_mask_basis")
    else:
        mask["field_mask_basis"] = basis
    out = await _run(_nl(), monkeypatch, {"A": _pair(0.55, 0.55, 0.40, 0.60, mask)})
    assert out["items"] == []
    assert out["coverage"]["complete"] is False
    assert out["coverage"]["comparison_unavailable_reasons"] == {"owner_field_mask_unverified": 1}


async def test_real_drop_on_the_common_mask_is_reported_from_common_means(monkeypatch):
    nl = _nl()
    out = await _run(nl, monkeypatch, {"A": _pair(0.55, 0.55, 0.40, 0.60, _mask())})
    (item,) = out["items"]
    assert item["drop_pct"] == pytest.approx(33.3), item
    assert item["ndvi_latest"] == 0.4 and item["ndvi_prev"] == 0.6, item
    assert item["basis"] == "common_mask" and item["common_coverage_ratio"] == 0.6, item


@pytest.mark.parametrize(
    ("mask", "cm", "reason"),
    [
        (None, (0.5, 0.5), "common_mask_unreported"),
        (
            _mask("insufficient_common_coverage", 0.3, reason="common_coverage_below_min"),
            (None, None),
            "common_coverage_below_min",
        ),
        (_mask("unavailable", None, reason="no_grid"), (None, None), "no_grid"),
        (_mask("ok", 0.4, 0.5), (0.5, 0.5), "common_coverage_below_min"),
        (_mask("ok", None, 0.5), (0.5, 0.5), "common_coverage_unreported"),
        (_mask("ok", 0.6, 0.5), (0.5, None), "scene_excluded_from_common_mask"),
    ],
)
async def test_missing_or_insufficient_common_mask_is_comparison_unavailable(
    monkeypatch, mask, cm, reason
):
    nl = _nl()
    # Raw means would read as a 50% drop: the answer must not be that number.
    out = await _run(nl, monkeypatch, {"X": _pair(0.30, 0.60, cm[0], cm[1], mask)})
    cov = out["coverage"]
    assert out["items"] == [], f"no number without a usable common mask: {out}"
    assert cov["comparison_unavailable"] == 1, cov
    assert cov["comparison_unavailable_reasons"] == {reason: 1}, cov
    assert cov["comparison_unavailable_fields"] == [{"field_id": "X", "reason": reason}], cov
    assert cov["complete"] is False, cov
    status = nl._status_after_raster(out)
    assert status == "partial", status
    note = nl._response_note_ar(status, 0, cov)
    assert "المقارنة غير متاحة" in note and reason in note, note
    assert "لا حقول تطابق" not in note, note


async def test_zero_threshold_requires_an_actual_drop(monkeypatch):
    nl = _nl()
    parsed = nl.parse_nl_intent("انخفض NDVI بنسبة ٠٪")
    assert nl._crop_region_clauses(parsed["slots"], [], 1) == ("", [])
    series = {
        key: _pair(value, 0.5, value, 0.5, _mask())
        for key, value in (("same", 0.5), ("up", 0.6), ("down", 0.49))
    }
    result = await _run(nl, monkeypatch, series, threshold=parsed["slots"]["threshold_pct"])
    assert [row["field_id"] for row in result["items"]] == ["down"]


@pytest.mark.parametrize("wording,expected", [("بنسبة", ["B", "A"]), ("أكثر من", ["B"])])
async def test_arabic_scope_preserved_to_fixed_raster_evidence(monkeypatch, wording, expected):
    nl = _nl()
    slots = nl.parse_nl_intent(f"انخفض NDVI في حقول البن بإب {wording} ٢٠٪")["slots"]
    sql, args = nl._crop_region_clauses(slots, [], 1)
    assert args == ["بن", "إب"] and "$1" in sql and "$2" in sql
    calls = []

    async def raster(field_id, **kwargs):
        calls.append((field_id, kwargs["tenant_id"], kwargs["count"], kwargs["common_mask"]))
        return _pair(0.5, 0.5, 0.4 if field_id == "A" else 0.3, 0.5, _mask())

    monkeypatch.setattr(nl, "latest_index_points", raster)
    fields = [{"field_id": k} for k in ("A", "B")]
    result = await nl._raster_ndvi_drop({"fields": fields}, slots, "t1")
    assert sorted(calls) == [("A", "t1", 2, True), ("B", "t1", 2, True)]
    assert [r["field_id"] for r in result["items"]] == expected
    item = result["items"][0]
    assert item["drop_pct"] == 40.0
    assert (item["prev_date"], item["latest_date"]) == ("2026-10-31", "2026-11-10")
    assert item["basis"] == "common_mask"


@pytest.mark.parametrize(
    "index,change,reason",
    [
        (0, None, "invalid_scene_pair"),
        (1, None, "invalid_scene_pair"),
        (0, {"datetime": "9999-12-31"}, "future_scene_date"),
        (0, {"datetime": None}, "invalid_scene_date"),
        (1, {"datetime": "2026-02-29"}, "invalid_scene_date"),
        (0, {"datetime": "20261110"}, "invalid_scene_date"),
        (0, {"datetime": "2026-10-31"}, "invalid_scene_order"),
        (1, {"datetime": "2026-11-11"}, "invalid_scene_order"),
        (1, {"common_mask": None}, "common_mask_unreported"),
        (1, {"common_mask": _mask(ratio=0.9)}, "common_mask_mismatch"),
        (0, {"common_mask_mean": -1.01}, "invalid_common_ndvi"),
        (1, {"common_mask_mean": 1.01}, "invalid_common_ndvi"),
        (1, {"common_mask_mean": True}, "scene_excluded_from_common_mask"),
        (0, {"common_mask_mean": 10**400}, "scene_excluded_from_common_mask"),
        (1, {"common_mask_mean": float("inf")}, "scene_excluded_from_common_mask"),
    ],
)
async def test_bad_pair_is_local_to_one_field(monkeypatch, index, change, reason):
    bad = _pair(0.2, 0.6, 0.2, 0.6, _mask())
    bad[index] = None if change is None else {**bad[index], **change}
    good = _pair(0.2, 0.6, 0.2, 0.6, _mask())
    out = await _run(_nl(), monkeypatch, {"bad": bad, "good": good})
    assert [row["field_id"] for row in out["items"]] == ["good"]
    assert out["coverage"]["comparison_unavailable_reasons"] == {reason: 1}
    assert out["coverage"]["complete"] is False


@pytest.mark.parametrize("ratio,minimum", [(0, 0), (1.01, 0.5), (1, -0.1), (1, 1.1)])
async def test_impossible_coverage(monkeypatch, ratio, minimum):
    pts = _pair(0.2, 0.6, 0.2, 0.6, _mask(ratio=ratio, minimum=minimum))
    out = await _run(_nl(), monkeypatch, {"X": pts})
    assert not out["items"]
    assert out["coverage"]["comparison_unavailable_reasons"] == {"invalid_common_coverage": 1}


async def test_ratio_overflow_is_not_a_json_result(monkeypatch):
    pts = _pair(0.2, 0.6, -1, 5e-324, _mask())
    out = await _run(_nl(), monkeypatch, {"X": pts})
    assert not out["items"]
    assert out["coverage"]["not_comparable"] == 1


@pytest.mark.parametrize("stage", ["catalogue", "plain", "masked"])
@pytest.mark.parametrize("issue", ["field", "index", "date", "duplicate", "tenant", "envelope"])
async def test_latest_rejects_ambiguous_evidence(monkeypatch, stage, issue):
    # The healthy fixture must reach both reads. An unrelated missing scene ID
    # must not let the scope checks pass even when their guard is deleted.
    inject = False

    async def read(path, *, params, **kwargs):
        catalogue = path.endswith("/available-dates")
        current = "catalogue" if catalogue else "masked" if params.get("common_mask") else "plain"
        key = "date" if catalogue else "datetime"
        rows = [
            {key: day, "scene_id": day, "has_cog": True, "mean": 0.5, "common_mask_mean": 0.4}
            for day in ("2026-11-10", "2026-10-31")
        ]
        if inject and stage == current:
            if issue == "envelope":
                return {"tenant_id": "other", "dates" if catalogue else "points": rows}
            if issue == "tenant":
                rows[0]["tenant_id"] = "other"
            elif issue == "duplicate":
                rows.append({**rows[0], "mean": 0.3, "scene_id": "other"})
            elif issue == "date":
                rows[0][key] += "T99:00:00Z"
            else:
                rows[0]["field_id" if issue == "field" else "index"] = "other"
        return {"field_id": "F-1", "dates" if catalogue else "points": rows, "common_mask": _mask()}

    monkeypatch.setattr(rsc, "raster_get_json", read)
    baseline = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
    assert baseline and len(baseline) == 2
    inject = True
    assert await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True) is None


@pytest.mark.parametrize(
    "issue",
    [
        "scene_swap",
        "catalogue_swap",
        "catalogue_bad_index",
        "capture_tenant_id",
        "capture_field_id",
        "capture_index",
        "invalid_mask_status",
        "catalogue_blank_id",
        "blank_version",
        "foreign_scene",
        "incomplete_mask",
        "excluded_with_mean",
        "unidentified",
        "algorithm_version",
        "qa_mask_version",
        "mixed_boundaries",
        "mask_tenant",
        "mask_scene",
        "mask_duplicate",
        "bad_offset",
        "conflict_mean",
        "conflict_revision",
        "valid",
    ],
)
async def test_common_mask_scene_identity(monkeypatch, issue):
    days = ["2026-11-10", "2026-10-31"]

    calls = []

    async def read(path, *, params, **kwargs):
        calls.append(path)
        if path.endswith("/available-dates"):
            entries = [{"date": day, "has_cog": True} for day in days]
            if issue != "unidentified":
                for entry in entries:
                    entry["scene_by_index"] = {
                        "ndvi": {
                            "scene_id": "replacement"
                            if issue == "catalogue_swap"
                            else entry["date"]
                        },
                        "ndmi": {"scene_id": "different-product"},
                    }
            if issue.startswith("capture_"):
                entries[0]["scene_by_index"]["ndvi"][issue.removeprefix("capture_")] = "other"
            elif issue == "catalogue_bad_index":
                entries[0]["scene_by_index"]["ndvi"] = []
            elif issue == "catalogue_blank_id":
                entries[0]["scene_by_index"]["ndvi"]["scene_id"] = "  "
            return {"dates": entries}
        rows = [
            {
                "datetime": day + "T12:00:00+03:00",
                "mean": 0.4,
                "scene_id": day,
                "algorithm_version": "v1",
                "qa_mask_version": "mask-1",
                "geometry_revision": 2,
            }
            for day in days
        ]
        if issue == "unidentified":
            for row in rows:
                row.pop("scene_id")
        if issue == "blank_version":
            rows[0]["qa_mask_version"] = "   "
        if issue == "mixed_boundaries":
            rows[0]["geometry_revision"], rows[1]["geometry_revision"] = 1, 2
        if not params.get("common_mask"):
            return {"points": rows}
        mask = _mask()
        scenes = [{"datetime": day, "scene_id": day, "status": "used"} for day in days]
        mask["scenes"] = scenes
        if issue == "unidentified":
            for scene in scenes:
                scene.pop("scene_id")
        elif issue in {"algorithm_version", "qa_mask_version"}:
            rows[0][issue] = "v2"
        elif issue == "conflict_mean":
            scenes[0]["common_mean"] = 0.7
        elif issue == "conflict_revision":
            mask["geometry_revision"] = 3
        elif issue == "scene_swap":
            rows[0]["scene_id"] = scenes[0]["scene_id"] = "replacement"
        elif issue == "mask_tenant":
            mask["tenant_id"] = "other"
        elif issue == "mask_scene":
            scenes[0]["scene_id"] = "other"
        elif issue == "foreign_scene":
            scenes[0]["tenant_id"] = "other"
        elif issue == "incomplete_mask":
            scenes.pop()
        elif issue == "invalid_mask_status":
            scenes[0]["status"] = "invalid"
        elif issue == "excluded_with_mean":
            scenes[0]["status"] = "excluded"
        elif issue == "mask_duplicate":
            scenes.append(dict(scenes[0]))
        elif issue == "bad_offset":
            rows[0]["datetime"] = days[0] + "T12:00:00+00:75"
        return {"points": [{**p, "common_mask_mean": 0.4} for p in rows], "common_mask": mask}

    monkeypatch.setattr(rsc, "raster_get_json", read)
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
    if issue.startswith("capture_") or issue in {"catalogue_bad_index", "catalogue_blank_id"}:
        assert len(calls) == 1 and calls[0].endswith("/available-dates")
    if issue == "valid":
        assert [point["datetime"] for point in got] == days
    else:
        assert got is None


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, True),
        ({"source_uri": None}, False),
        ({"mean": 0.61}, False),
        ({"common_mask_mean": 10**400}, False),
        ({"common_mask_mean": 1.3}, False),
        ({"scene_id": None}, False),
        ({"geometry_revision": 2}, False),
        ({"geometry_revision": None}, False),
        ({"geometry_revision": True}, False),
    ],
)
async def test_common_mask_rechecks_scene_and_boundary(monkeypatch, change, expected):
    points = [
        {
            "datetime": day,
            "scene_id": day + "-s2",
            "source_uri": "public/" + day,
            "geometry_revision": 1,
            "mean": 0.5,
        }
        for day in ("2026-11-10", "2026-10-31")
    ]

    async def read(path, *, params, **kwargs):
        if path.endswith("/available-dates"):
            return {"dates": [{"date": row["datetime"], "has_cog": True} for row in points]}
        if params.get("common_mask") != "true":
            return {"points": points}
        masked = [{**row, "common_mask_mean": 0.5} for row in points]
        masked[0].update(change)
        return {"points": masked, "common_mask": _mask()}

    monkeypatch.setattr(rsc, "raster_get_json", read)
    pair = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
    if expected:
        assert pair and len(pair) == 2
    else:
        assert pair is None


@pytest.mark.parametrize(
    "configured,n,expected",
    [
        ("100", 100, 100),
        ("100", 101, 100),
        ("101", 101, 50),
        ("0", 60, 50),
        ("true", 60, 50),
        ("", 60, 50),
    ],
)
async def test_ndvi_budget_bound_to_selection(monkeypatch, configured, n, expected):
    import asyncio

    nl = _nl()
    monkeypatch.setenv("NL_GIS_NDVI_SCAN_FIELDS", configured)

    class Db:
        async def fetch(self, sql, *params):
            assert params == ("بن", "إب")
            assert sql.endswith(f"LIMIT {expected + 1}")
            return [{"field_id": str(i)} for i in range(min(n, expected + 1))]

    peak = active = 0
    called = []

    async def read(fid, **kwargs):
        nonlocal peak, active
        assert kwargs["tenant_id"] == "tenant" and kwargs["common_mask"]
        called.append(fid)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return _pair(0.4, 0.4, 0.25, 0.5, _mask())

    monkeypatch.setattr(nl, "latest_index_points", read)
    slots = {"crop": "بن", "region": "إب", "threshold_pct": 20}
    selected = await nl._dispatch_ndvi_drop(Db(), slots)
    monkeypatch.setenv("NL_GIS_NDVI_SCAN_FIELDS", "50" if expected == 100 else "100")
    result = await nl._raster_ndvi_drop(selected, slots, "tenant")
    assert set(called) == {str(i) for i in range(expected)}
    assert len(called) == len(result["items"]) == expected and peak <= 8
    coverage = result["coverage"]
    assert coverage["complete"] is (n == expected)
    assert coverage["fields_truncated"] is (n > expected)
    if n > expected:
        assert str(expected) in nl._partial_note_ar(coverage, expected)


@pytest.mark.parametrize("limit", [50, 100])
async def test_cancel_scan_drains_active_and_queued_reads(monkeypatch, limit):
    import asyncio

    nl = _nl()
    saturated = asyncio.Event()
    release = asyncio.Event()
    started, finished = [], []

    async def read(fid, **kwargs):
        started.append(fid)
        if len(started) == 8:
            saturated.set()
        try:
            await release.wait()
        finally:
            finished.append(fid)

    monkeypatch.setattr(nl, "latest_index_points", read)
    selection = {"fields": [{"field_id": i} for i in range(limit)], "scan_limit": limit}
    before = asyncio.all_tasks()
    scan = asyncio.create_task(nl._raster_ndvi_drop(selection, {}, "tenant"))
    try:
        await asyncio.wait_for(saturated.wait(), 2)
        scan.cancel()
        with pytest.raises(asyncio.CancelledError):
            await scan
        assert len(started) == 8
        assert sorted(finished) == sorted(started)
        assert not (asyncio.all_tasks() - before)
    finally:
        release.set()
        await asyncio.gather(*[scan, *(asyncio.all_tasks() - before)], return_exceptions=True)


@pytest.mark.parametrize("stage", ["plain", "masked"])
@pytest.mark.parametrize(
    "flag,value",
    [
        ("absence_confirmed", True),
        ("absence_confirmed", 0),
        ("available", False),
        ("real_data", False),
        ("imagery_outside_window", True),
    ],
)
async def test_contradictory_series_cannot_drive_drop(monkeypatch, stage, flag, value):
    points = [
        {"datetime": day, "scene_id": day, "mean": 0.5, "quality_gate_passed": True}
        for day in ("2026-11-10", "2026-10-31")
    ]

    async def read(path, *, params, **kwargs):
        if path.endswith("/available-dates"):
            return {"dates": [{"date": row["datetime"], "has_cog": True} for row in points]}
        body = {"points": points, "real_data": True, "available": True}
        masked = params.get("common_mask") == "true"
        if masked:
            body.update(
                points=[dict(row, common_mask_mean=0.5) for row in points], common_mask=_mask()
            )
        if stage == ("masked" if masked else "plain"):
            body[flag] = value
        return body

    monkeypatch.setattr(rsc, "raster_get_json", read)
    assert await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True) is None
