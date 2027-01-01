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


async def test_latest_points_common_mask_is_requested_and_carried(monkeypatch):
    calls: list = []
    body = {
        "points": [
            {"datetime": "2026-10-31", "mean": 0.567, "common_mask_mean": 0.5},
            {"datetime": "2026-11-10", "mean": 0.433, "common_mask_mean": 0.5},
        ],
        "common_mask": {
            "status": "ok",
            "reason": None,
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
        "common_coverage_ratio": 0.6,
        "min_common_coverage": 0.5,
    }, f"each point carries the mask status/coverage: {got[0]}"


async def test_latest_points_default_call_does_not_ask_for_the_common_mask(monkeypatch):
    calls: list = []
    body = {"points": [{"datetime": "2026-11-10", "mean": 0.5}]}
    monkeypatch.setattr(rsc, "raster_get_json", _fake_raster(body, calls))
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=1)
    series = [c for c in calls if c[0].endswith("/timeseries")]
    assert "common_mask" not in series[0][1], f"other callers must stay unchanged: {series}"
    assert "common_mask" not in got[0], got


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

    async def fake_get_json(path, *, tenant_id=None, params=None, timeout_s=15.0):
        calls.append((path, dict(params or {})))
        if path.endswith("/available-dates"):
            return {"field_id": "F-1", "dates": [{"date": d, "has_cog": True} for d in dates]}
        if (params or {}).get("common_mask") == "true":
            asked = params["dates"].split(",")
            return {
                # A spare image in the response must not displace either selected date.
                "points": [
                    {"datetime": d, "mean": 0.5, "common_mask_mean": 0.5}
                    for d in [dates[-1], *asked]
                ],
                "common_mask": _mask(),
            }
        # 2026-11-05 has a COG but no real grid: raster drops it from the plain read.
        return {
            "points": [
                {"datetime": "2026-11-10", "mean": 0.41},
                {"datetime": "2026-10-31", "mean": 0.52},
                {"datetime": "2026-10-20", "mean": 0.55},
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


# ── NL-GIS drop on the common mask ───────────────────────────────────────────────────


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
