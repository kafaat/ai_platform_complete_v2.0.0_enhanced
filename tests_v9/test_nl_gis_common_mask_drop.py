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
            {"datetime": "2026-10-31", "scene_id": "A", "mean": 0.567, "common_mask_mean": 0.5},
            {"datetime": "2026-11-10", "scene_id": "B", "mean": 0.433, "common_mask_mean": 0.5},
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
    bad[index].update(change)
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


@pytest.mark.parametrize(
    "scenario", ["disabled", "valid", "invalid", "outage", "direction", "period"]
)
async def test_query_asgi_common_mask(monkeypatch, scenario):
    from contextlib import asynccontextmanager, nullcontext
    from inspect import signature
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    nl = _nl()
    app = FastAPI()
    app.include_router(nl.router)
    user_dep = signature(nl.nl_gis_query_endpoint).parameters["user"].default.dependency
    app.dependency_overrides[user_dep] = lambda: SimpleNamespace(tenant_id="t1", user_id="u1")
    monkeypatch.setenv("FEATURE_NATURAL_LANGUAGE_GIS", str(scenario != "disabled"))
    calls = []

    async def fetch(sql, *args):
        calls.append(("fetch", args))
        return [{"field_id": "A"}]

    async def execute(sql, *args):
        calls.append(("audit", args[0], args[5], args[6]))

    @asynccontextmanager
    async def connection(user):
        calls.append(("open", user.tenant_id))
        yield SimpleNamespace(fetch=fetch, execute=execute, transaction=nullcontext)
        calls.append(("close", user.tenant_id))

    async def read(field_id, **kwargs):
        calls.append(("read", field_id, kwargs["tenant_id"], kwargs["common_mask"]))
        if scenario == "outage":
            return None
        pts = _pair(0.5, 0.5, 0.3, 0.5, _mask())
        if scenario == "invalid":
            pts[1]["datetime"] = pts[0]["datetime"]
        return pts

    monkeypatch.setattr(nl, "tenant_connection", connection)
    monkeypatch.setattr(nl, "latest_index_points", read)
    query = {
        "direction": "اعرض الحقول التي انخفض فيها NDVI شمال الوادي",
        "period": "اعرض الحقول التي انخفض فيها NDVI خلال آخر 30 يوم",
    }.get(scenario, "انخفض NDVI في حقول البن بإب بنسبة ٢٠٪")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/nl-gis/query", json={"query": query})
    if scenario == "disabled":
        assert response.status_code == 404 and calls == []
        return
    assert response.status_code == 200
    data = response.json()
    assert data["read_only"] and data["tenant_id"] == "t1"
    if scenario in ("direction", "period"):
        assert data["status"] == "unsupported" and data["items"] == []
        assert [c[0] for c in calls] == ["open", "audit", "close"]
        return
    assert calls[:4] == [
        ("open", "t1"),
        ("fetch", ("بن", "إب")),
        ("close", "t1"),
        ("read", "A", "t1", True),
    ]
    if scenario == "valid":
        assert data["status"] == "ok" and data["items"][0]["drop_pct"] == 40.0
        assert calls[-2] == ("audit", "t1", "ok", 1)
    else:
        assert data["items"] == [] and data["status"] == (
            "partial" if scenario == "invalid" else "needs_data"
        )
        assert calls[-2] == ("audit", "t1", "needs_data", 0 if scenario == "invalid" else None)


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

    async def read(path, *, params, **kwargs):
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
        elif issue == "mask_duplicate":
            scenes.append(dict(scenes[0]))
        elif issue == "bad_offset":
            rows[0]["datetime"] = days[0] + "T12:00:00+00:75"
        return {"points": [{**p, "common_mask_mean": 0.4} for p in rows], "common_mask": mask}

    monkeypatch.setattr(rsc, "raster_get_json", read)
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=2, common_mask=True)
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
