"""W1-21 (remote-2 / data-7 / fields-8): NDVI and twin indices come from raster-service.

NL-GIS ``ndvi_drop`` and decision confidence read ``ndvi_timeseries`` (a tenant-less ``RANDOM()``
seed with no live writer); the field twin read ``field_indicators`` (no live writer). All three
now read the raster path, ``api.raster_service_client.latest_index_points``. Pinned here:

1. a repository-wide grep: no service SQL reads ``ndvi_timeseries`` / ``field_indicators`` (or
   the ``v_latest_ndvi`` / ``v_field_summary`` views built on the seed);
2. ``latest_index_points`` asks raster for the newest processed dates only, keeps real finite
   means, and keeps "raster unavailable" (``None``) apart from "no observation" (``[]``);
3. each router's raster stage, with the raster read stubbed at its function: decision
   confidence's freshness, the twin's per-index rows and NL-GIS's drop comparison, including
   the outage paths (never a fabricated value, never an outage shown as an empty field).
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.path.join(ROOT, "services", "sahool-platform"))

from api import raster_service_client as rsc  # noqa: E402

# A SQL read of the seed-only tables or of the views over them.
_LEGACY_READ = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:public\.)?(ndvi_timeseries|field_indicators|v_latest_ndvi|v_field_summary)\b",
    re.IGNORECASE,
)
_SCANNED = ("services", "bots", "agents")


def _legacy_hits(text: str) -> list[tuple[int, str]]:
    """Matches over the whole text (``\\s+`` spans newlines), so ``FROM`` and the table name on
    separate lines of a triple-quoted SQL string are still caught; returns (line, match)."""
    return [
        (text.count("\n", 0, m.start()) + 1, " ".join(m.group(0).split()))
        for m in _LEGACY_READ.finditer(text)
    ]


def _legacy_readers(paths) -> list[str]:
    hits = []
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        for n, match in _legacy_hits(text):
            hits.append(f"{path.relative_to(ROOT)}:{n}: {match}")
    return hits


def _service_sources() -> list[Path]:
    out = []
    for top in _SCANNED:
        base = ROOT / top
        if not base.is_dir():
            continue
        for ext in ("*.py", "*.ts", "*.js", "*.go", "*.sql"):
            for path in base.rglob(ext):
                parts = set(path.relative_to(ROOT).parts)
                if parts & {"node_modules", "tests", "__pycache__"} or path.name.startswith(
                    "test_"
                ):
                    continue
                out.append(path)
    return out


def test_no_service_reads_the_seed_only_ndvi_tables():
    hits = _legacy_readers(_service_sources())
    assert not hits, (
        "ndvi_timeseries / field_indicators have no live writer (init_v8 RANDOM() seed); read "
        "NDVI through api.raster_service_client.latest_index_points instead:\n" + "\n".join(hits)
    )


def test_the_grep_would_catch_the_pre_fix_readers(tmp_path):
    """Negative control: the three pre-fix queries are caught by the same pattern."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        '"SELECT MAX(acquisition_date) FROM ndvi_timeseries WHERE field_id = $1"\n'
        '"  FROM ndvi_timeseries), "\n'
        "                FROM field_indicators\n",
        encoding="utf-8",
    )
    hits = _legacy_hits(probe.read_text(encoding="utf-8"))
    assert len(hits) == 3, f"the grep missed a pre-fix reader: {hits}"


def test_the_grep_spans_a_line_break_between_from_and_the_table():
    sql = '"""\n    SELECT ndvi_mean FROM\n        ndvi_timeseries\n    WHERE field_id = $1"""\n'
    hits = _legacy_hits(sql)
    assert hits == [(2, "FROM ndvi_timeseries")], f"a multi-line reader slipped the grep: {hits}"


def _catalogue_and_series(dates, points, *, calls=None, fail=None):
    async def fake_get_json(path, *, tenant_id=None, params=None, timeout_s=15.0):
        if calls is not None:
            calls.append((path, dict(params or {}), tenant_id))
        if fail and fail in path:
            raise RuntimeError("raster-service down")
        if path.endswith("/available-dates"):
            return {"field_id": "F-1", "dates": dates}
        return {"available": bool(points), "points": points}

    return fake_get_json


async def test_latest_points_refuse_an_unorderable_processed_date(monkeypatch):
    dates = [{"date": "2026-10-20", "has_cog": True}, {"date": "not-a-date", "has_cog": True}]
    calls = []
    points = [{"datetime": "2026-10-20", "mean": 0.61}]
    monkeypatch.setattr(rsc, "raster_get_json", _catalogue_and_series(dates, points, calls=calls))
    assert await rsc.latest_index_points("F-1", tenant_id="t-1") is None
    assert not any(call[0].endswith("/timeseries") for call in calls)


async def test_latest_points_reads_only_the_newest_processed_dates(monkeypatch):
    calls: list = []
    dates = [
        {"date": "2026-10-01", "has_cog": True},
        {"date": "2026-10-20", "has_cog": True},
        {"date": "2026-11-10", "has_cog": False},  # provider date, no COG yet
        {"date": "2026-11-01", "has_cog": True},
        {"date": "2026-09-01", "has_cog": True},
        {"date": "2026-08-01", "has_cog": True},
    ]
    points = [
        {"datetime": "2026-10-20", "mean": 0.61, "scene_id": "S2"},
        {"datetime": "2026-11-01", "mean": float("nan")},  # no real mean: dropped
        {"datetime": "2026-10-01", "mean": 0.70},
        {"datetime": "2026-09-01", "mean": 0.72},
    ]
    monkeypatch.setattr(rsc, "raster_get_json", _catalogue_and_series(dates, points, calls=calls))
    got = await rsc.latest_index_points("F-1", tenant_id="t-1", index="ndvi", count=2)
    assert [p["datetime"] for p in got] == ["2026-10-20", "2026-10-01"], f"wrong points: {got}"
    assert got[0]["scene_id"] == "S2", "raster point identity must pass through"
    series = [c for c in calls if c[0].endswith("/timeseries")]
    assert series and series[0][1]["dates"] == "2026-11-01,2026-10-20,2026-10-01,2026-09-01", (
        f"raster must compute only the newest processed dates (count + 2): {series}"
    )
    assert all(c[2] == "t-1" for c in calls), f"every raster call carries the tenant: {calls}"


async def test_latest_points_no_processed_date_is_no_observation(monkeypatch):
    monkeypatch.setattr(rsc, "raster_get_json", _catalogue_and_series([{"date": "2026-11-01"}], []))
    got = await rsc.latest_index_points("F-1", tenant_id="t", index="ndvi")
    assert got == [], f"no COG date must read as no observation, not {got!r}"


@pytest.mark.parametrize("fail", ["/available-dates", "/timeseries"])
async def test_latest_points_outage_is_none_not_empty(monkeypatch, fail):
    dates = [{"date": "2026-11-01", "has_cog": True}]
    monkeypatch.setattr(
        rsc,
        "raster_get_json",
        _catalogue_and_series(dates, [{"datetime": "2026-11-01", "mean": 0.5}], fail=fail),
    )
    got = await rsc.latest_index_points("F-1", tenant_id="t", index="ndvi")
    assert got is None, f"a raster outage at {fail} must read as unavailable, not {got!r}"


async def test_latest_points_refuses_another_fields_catalogue(monkeypatch):
    async def fake(path, **kw):
        return {"field_id": "OTHER", "dates": [{"date": "2026-11-01", "has_cog": True}]}

    monkeypatch.setattr(rsc, "raster_get_json", fake)
    assert await rsc.latest_index_points("F-1", tenant_id="t") is None, (
        "a catalogue for another field must not become this field's evidence"
    )


@pytest.mark.parametrize("masked", [False, True])
@pytest.mark.parametrize(
    "conflict",
    [
        {"field_id": "OTHER"},
        {"index": "ndmi"},
        {"unreadable_dates": "2026-11-03"},
        {"unreadable_dates": [None]},
        {"unreadable_dates": ["invalid"]},
    ],
)
async def test_explicit_dates_reject_wrong_series_or_malformed_gaps(monkeypatch, masked, conflict):
    async def fake(path, *, params, **kwargs):
        if path.endswith("/available-dates"):
            return {
                "field_id": "F-1",
                "dates": [{"date": day, "has_cog": True} for day in ("2026-11-02", "2026-11-03")],
            }
        data = {"points": [{"datetime": "2026-11-02", "mean": 0.6}]}
        if bool(params.get("common_mask")) == masked:
            data.update(conflict)
        return data

    monkeypatch.setattr(rsc, "raster_get_json", fake)
    assert await rsc.latest_index_points("F-1", tenant_id="t", common_mask=masked) is None


@pytest.mark.parametrize(
    "unread,count,expected",
    [
        ("2026-11-03", 1, None),  # unread latest must not be replaced by an older date
        ("2026-11-02", 1, None),  # an unread version of the same date also blocks
        ("2026-11-01", 1, ["2026-11-02"]),  # strictly older gap cannot change the latest
        ("2026-11-01", 2, None),  # would change the two-image comparison
        ("2026-10-30", 2, ["2026-11-02", "2026-10-31"]),
    ],
)
async def test_latest_points_do_not_hide_an_unreadable_newest_image(
    monkeypatch, unread, count, expected
):
    async def fake(path, *, params, **kwargs):
        if path.endswith("/available-dates"):
            return {
                "field_id": "F-1",
                "dates": [
                    {"date": day, "has_cog": True}
                    for day in sorted({unread, "2026-11-02", "2026-10-31"})
                ],
            }
        return {
            "points": [
                {"datetime": "2026-11-02", "mean": 0.6},
                {"datetime": "2026-10-31", "mean": 0.5},
            ],
            "unreadable_dates": [unread],
        }

    monkeypatch.setattr(rsc, "raster_get_json", fake)
    got = await rsc.latest_index_points("F-1", tenant_id="t", count=count)
    assert (None if got is None else [p["datetime"] for p in got]) == expected


# ── routers (raster stage only; the read is stubbed at latest_index_points) ──────────────


def _routers():
    pytest.importorskip("fastapi")
    import api.main  # noqa: F401 — initialise api.main before the routers
    from api.routers import decision_confidence, field_twin, nl_gis

    return decision_confidence, field_twin, nl_gis


def test_decision_confidence_satellite_freshness_from_raster():
    dc, _, _ = _routers()
    today = date(2026, 11, 16)
    value, detail = dc._satellite_component([{"datetime": "2026-11-12", "mean": 0.6}], today)
    assert value == 1.0 and "4" in detail, f"4-day-old NDVI must score fresh: {value}, {detail}"
    value, detail = dc._satellite_component([], today)
    assert value is None and "needs_data" in detail, f"no observation is needs_data: {detail}"
    value, detail = dc._satellite_component(None, today)
    assert value is None and "raster-service" in detail, (
        f"an outage must be named as an outage, not as a field without NDVI: {detail}"
    )


@pytest.mark.parametrize("day", ["2026-11-17", "bad-day", None])
def test_decision_confidence_does_not_treat_an_invalid_or_future_image_as_fresh(day):
    dc, _, _ = _routers()
    value, detail = dc._satellite_component([{"datetime": day, "mean": 0.6}], date(2026, 11, 16))
    assert value is None and "needs_data" in detail


def test_decision_confidence_no_longer_queries_ndvi_in_the_db_block():
    dc, _, _ = _routers()
    import inspect

    src = inspect.getsource(dc.decision_confidence_endpoint)
    assert "latest_index_points(" in src, "decision confidence must read NDVI from raster"
    assert "ndvi_timeseries" not in src, "decision confidence still names the seed table"


async def test_field_twin_rows_come_from_raster_per_index(monkeypatch):
    _, ft, _ = _routers()
    seen: list = []

    async def raster(field_id, *, tenant_id, index="ndvi", count=1, timeout_s=20.0):
        seen.append((field_id, tenant_id, index, count))
        if index == "savi":
            return None  # raster could not answer for this index
        if index == "ndmi":
            return []  # no observation
        return [{"datetime": "2026-11-0" + ("1" if index == "ndvi" else "9"), "mean": 0.5}]

    monkeypatch.setattr(ft, "latest_index_points", raster)
    rows, unavailable = await ft._latest_indicator_rows("F-1", "t-1")
    assert {r["indicator_id"]: r["recorded_at"] for r in rows} == {
        "ndvi": "2026-11-01",
        "evi": "2026-11-09",
    }, f"each index keeps its own observation date: {rows}"
    assert unavailable == ["savi"], f"only the failed index is reported unavailable: {unavailable}"
    assert sorted(i for _, _, i, _ in seen) == sorted(ft._TWIN_INDICATORS), f"indices read: {seen}"
    assert all(f == "F-1" and t == "t-1" for f, t, _, _ in seen), f"tenant/field lost: {seen}"


def _on_mask(points):
    """F01: the drop reads the common-mask mean; these fixtures give a usable mask whose mean
    equals the scene mean, so each test still pins its own rule."""
    mask = {
        "status": "ok",
        "reason": None,
        "field_mask_basis": "saved_field_geometry",
        "common_coverage_ratio": 1.0,
        "min_common_coverage": 0.5,
    }
    return [{**p, "common_mask_mean": p["mean"], "common_mask": mask} for p in points]


async def test_nl_gis_ndvi_drop_compares_the_two_newest_raster_readings(monkeypatch):
    _, _, nl = _routers()
    series = {
        "A": [{"datetime": "2026-11-10", "mean": 0.40}, {"datetime": "2026-10-31", "mean": 0.60}],
        "B": [{"datetime": "2026-11-10", "mean": 0.58}, {"datetime": "2026-10-31", "mean": 0.60}],
        "C": [{"datetime": "2026-11-10", "mean": 0.50}],  # one reading: not comparable
        "D": None,  # raster could not answer
    }

    async def raster(
        field_id, *, tenant_id, index="ndvi", count=1, timeout_s=20.0, common_mask=False
    ):
        assert tenant_id == "t-1" and index == "ndvi" and count == 2, (tenant_id, index, count)
        assert common_mask is True, "the drop is compared on the common mask (F01)"
        return None if series[field_id] is None else _on_mask(series[field_id])

    monkeypatch.setattr(nl, "latest_index_points", raster)
    fields = [{"field_id": k, "name": k, "crop": "قمح", "gov": "x"} for k in series]
    out = await nl._raster_ndvi_drop({"fields": fields}, {"threshold_pct": 15}, "t-1")
    assert [it["field_id"] for it in out["items"]] == ["A"], f"only A dropped ≥15%: {out}"
    assert out["items"][0]["drop_pct"] == pytest.approx(33.3), f"drop: {out['items'][0]}"
    assert out["items"][0]["latest_date"] == "2026-11-10", "the observation date is reported"
    assert out["coverage"]["raster_unavailable"] == 1, f"D's outage is counted: {out}"
    assert out["api_called"].startswith("raster-service"), "the audit names the real source"


async def test_nl_gis_ndvi_drop_total_raster_outage_raises(monkeypatch):
    _, _, nl = _routers()

    async def raster(*a, **kw):
        return None

    monkeypatch.setattr(nl, "latest_index_points", raster)
    with pytest.raises(RuntimeError, match="unavailable"):
        await nl._raster_ndvi_drop(
            {"fields": [{"field_id": "A"}, {"field_id": "B"}]}, {"threshold_pct": 1}, "t"
        )


async def test_nl_gis_ndvi_drop_caps_the_raster_scan(monkeypatch):
    _, _, nl = _routers()
    calls: list = []

    async def raster(field_id, **kw):
        calls.append(field_id)
        return []

    monkeypatch.setattr(nl, "latest_index_points", raster)
    fields = [{"field_id": f"F{i}"} for i in range(nl._NDVI_SCAN_FIELDS + 1)]
    out = await nl._raster_ndvi_drop({"fields": fields}, {"threshold_pct": 1}, "t")
    assert len(calls) == nl._NDVI_SCAN_FIELDS, f"scan must stop at the cap: {len(calls)}"
    assert out["coverage"]["fields_truncated"] is True, "a truncated scan is reported as such"
    assert out["coverage"]["complete"] is False, "a truncated scan is not a complete scan"


async def test_nl_gis_partial_outage_is_partial_not_an_honest_empty(monkeypatch):
    """Review W1-21 MEDIUM: 2 of 3 fields unmeasured must not read as 'no fields match'."""
    _, _, nl = _routers()
    series = {"A": None, "B": None, "C": []}

    async def raster(field_id, **kw):
        return series[field_id]

    monkeypatch.setattr(nl, "latest_index_points", raster)
    fields = [{"field_id": k} for k in series]
    out = await nl._raster_ndvi_drop({"fields": fields}, {"threshold_pct": 15}, "t")
    assert out["items"] == [], f"no measured field dropped: {out}"
    assert out["coverage"]["complete"] is False, f"a partial outage is incomplete: {out}"
    status = nl._status_after_raster(out)
    assert status == "partial", f"partial coverage must not be status ok: {status}"
    note = nl._response_note_ar(status, 0, out["coverage"])
    assert "ناقصة" in note and "2 من 3" in note, f"the note must name the gap: {note}"
    assert "لا حقول تطابق" not in note, f"partial must never say 'no fields match': {note}"
    assert nl._audit_status(status, 0) == "needs_data", "an unmeasured empty is not audited ok"
    assert nl._audit_status(status, 1) == "ok", "partial with results is audited ok (v85 CHECK)"


async def test_nl_gis_every_skipped_field_is_counted_with_its_reason(monkeypatch):
    """Review W1-21: a field with no processed date, one reading, or a non-positive previous
    mean is unmeasured — it is counted by reason and the scan is not complete."""
    _, _, nl = _routers()
    series = {
        "A": [{"datetime": "2026-11-10", "mean": 0.58}, {"datetime": "2026-10-31", "mean": 0.60}],
        "B": [],  # no processed NDVI date
        "C": [{"datetime": "2026-11-10", "mean": 0.50}],  # a single observation
        "D": [{"datetime": "2026-11-10", "mean": 0.20}, {"datetime": "2026-10-31", "mean": 0.0}],
    }

    async def raster(field_id, **kw):
        return _on_mask(series[field_id])

    monkeypatch.setattr(nl, "latest_index_points", raster)
    fields = [{"field_id": k} for k in series]
    out = await nl._raster_ndvi_drop({"fields": fields}, {"threshold_pct": 15}, "t")
    cov = out["coverage"]
    assert out["items"] == [], f"only A was measured and it did not drop 15%: {out}"
    assert cov["raster_unavailable"] == 0, f"no outage here: {cov}"
    assert cov["insufficient_history"] == 2, f"B (no date) and C (one reading) counted: {cov}"
    assert cov["not_comparable"] == 1, f"D (previous mean 0) counted: {cov}"
    assert cov["complete"] is False, f"three unmeasured fields are not a complete scan: {cov}"
    status = nl._status_after_raster(out)
    assert status == "partial", f"unmeasured fields must not read as an honest empty: {status}"
    note = nl._response_note_ar(status, 0, cov)
    assert "2 من 4" in note and "1 من 4" in note, f"the note names each reason: {note}"
    assert "لا حقول تطابق" not in note, f"partial must never say 'no fields match': {note}"


async def test_nl_gis_all_fields_measured_is_complete(monkeypatch):
    _, _, nl = _routers()

    async def raster(field_id, **kw):
        return _on_mask(
            [{"datetime": "2026-11-10", "mean": 0.58}, {"datetime": "2026-10-31", "mean": 0.6}]
        )

    monkeypatch.setattr(nl, "latest_index_points", raster)
    out = await nl._raster_ndvi_drop(
        {"fields": [{"field_id": "A"}, {"field_id": "B"}]}, {"threshold_pct": 15}, "t"
    )
    assert out["coverage"]["complete"] is True, f"every field measured: {out['coverage']}"
    assert nl._status_after_raster(out) == "ok", "a fully measured empty scan is an honest empty"


def test_nl_gis_truncated_scan_note_names_the_cap():
    _, _, nl = _routers()
    cov = {
        "fields_scanned": nl._NDVI_SCAN_FIELDS,
        "fields_truncated": True,
        "raster_unavailable": 0,
        "complete": False,
    }
    note = nl._response_note_ar("partial", 0, cov)
    assert str(nl._NDVI_SCAN_FIELDS) in note, f"the note must say the scan stopped: {note}"
    full = nl._response_note_ar(nl._status_after_raster({"coverage": {"complete": True}}), 0, {})
    assert "لا حقول تطابق" in full, f"a complete empty scan is an honest empty: {full}"


async def test_nl_gis_scan_has_an_overall_deadline(monkeypatch):
    """Review W1-21 LOW: a hanging raster ends at the scan deadline, unread fields unavailable."""
    import asyncio

    _, _, nl = _routers()

    async def raster(field_id, **kw):
        if field_id == "A":
            return _on_mask(
                [
                    {"datetime": "2026-11-10", "mean": 0.4},
                    {"datetime": "2026-10-31", "mean": 0.6},
                ]
            )
        await asyncio.sleep(30)  # raster accepted the connection and never answered
        return []

    monkeypatch.setattr(nl, "latest_index_points", raster)
    monkeypatch.setattr(nl, "_NDVI_SCAN_DEADLINE_S", 0.2)
    fields = [{"field_id": k} for k in ("A", "B", "C")]
    out = await asyncio.wait_for(
        nl._raster_ndvi_drop({"fields": fields}, {"threshold_pct": 15}, "t"), timeout=5
    )
    assert [it["field_id"] for it in out["items"]] == ["A"], f"A was measured in time: {out}"
    assert out["coverage"]["raster_unavailable"] == 2, f"timed-out fields are unavailable: {out}"
    assert nl._status_after_raster(out) == "partial", "a deadline cut is a partial result"


async def test_latest_points_whole_read_is_bounded(monkeypatch):
    import asyncio

    async def hang(path, **kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(rsc, "raster_get_json", hang)
    got = await asyncio.wait_for(
        rsc.latest_index_points("F-1", tenant_id="t", timeout_s=0.1), timeout=5
    )
    assert got is None, f"running out of time is an outage, not {got!r}"


@pytest.mark.asyncio
async def test_a_point_raster_only_shows_is_no_observation_for_any_reader(monkeypatch):
    """Cloud no mask took out, or too few valid pixels: raster shows the point and refuses it."""
    points = [
        {"datetime": "2026-07-01", "mean": 0.6},
        {"datetime": "2026-07-06", "mean": 0.2, "quality_gate_passed": False},
    ]
    days = [{"date": p["datetime"], "has_cog": True} for p in points]
    fake = _catalogue_and_series(days, points)
    monkeypatch.setattr(rsc, "raster_get_json", fake)
    assert await rsc.get_field_timeseries("F-1", tenant_id="t1") == points[:1]
    (newest,) = await rsc.latest_index_points("F-1", tenant_id="t1")
    assert (newest["datetime"], newest["mean"]) == ("2026-07-01", 0.6)


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize(
    "fault",
    [
        "control",
        "future",
        "wrong_owner",
        "wrong_field",
        "scope",
        "bad_date",
        "overflow",
        "foreign_absence",
        "boolean_revision",
        "conflicting_absence",
        "malformed_absence",
        "available",
        "real_data",
        "imagery_outside_window",
    ],
)
async def test_approved_read_scope_and_day(monkeypatch, single, fault):
    from datetime import UTC, datetime, timedelta

    today = datetime.now(UTC).date()
    point = {
        "datetime": today.isoformat(),
        "quality_gate_passed": True,
        "mean": 0.0,
        "geometry_revision": 1,
    }
    reply = {"field_id": "f", "tenant_id": "t", "index": "ndvi", "points": [point]}
    if fault == "future":
        point["datetime"] = (today + timedelta(days=1)).isoformat()
    elif fault == "wrong_owner":
        point["tenant_id"] = "other"
    elif fault == "wrong_field":
        point["field_id"] = "other"
    elif fault == "scope":
        reply["tenant_id"] = "other"
    elif fault == "overflow":
        point["mean"] = 1.01
    elif fault == "bad_date":
        point["datetime"] += "junk"
    elif fault == "foreign_absence":
        reply.update(points=[], absence_confirmed=True, tenant_id="other")
    elif fault == "conflicting_absence":
        reply["absence_confirmed"] = True
    elif fault in ("available", "real_data", "imagery_outside_window"):
        reply[fault] = fault == "imagery_outside_window"
    elif fault == "malformed_absence":
        reply["absence_confirmed"] = 0
    elif fault == "boolean_revision":
        point["geometry_revision"] = True

    async def get(*args, **kw):
        return reply

    monkeypatch.setattr(rsc, "raster_get_json", get)
    read = (
        rsc.newest_approved_ndvi("f", tenant_id="t", since=today)
        if single
        else rsc.approved_ndvi_points("f", tenant_id="t", count=2)
    )
    if fault == "control":
        assert await read == ((0.0, today, 1) if single else [point])
    else:
        with pytest.raises(ValueError):
            await read


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [True, 0, -1, 1.5])
async def test_invalid_approved_count(monkeypatch, count):
    async def forbidden(*args, **kwargs):
        pytest.fail("invalid count reached raster transport")

    monkeypatch.setattr(rsc, "raster_get_json", forbidden)
    with pytest.raises(ValueError):
        await rsc.approved_ndvi_points("f", tenant_id="t", count=count)


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize(
    "flags,valid",
    [
        ({}, True),
        (
            {
                "available": False,
                "real_data": False,
                "imagery_outside_window": True,
                "window": {"truncated": False},
                "unreadable_dates": [],
            },
            True,
        ),
        ({"available": True}, False),
        ({"real_data": True}, False),
        ({"available": 0}, False),
        ({"real_data": None}, False),
        ({"unreadable_dates": ["2026-01-01"]}, False),
        ({"unreadable_dates": None}, False),
        ({"window": {"truncated": True}}, False),
        ({"window": {"truncated": 0}}, False),
        ({"window": None}, False),
    ],
)
async def test_approved_empty_requires_consistent_absence(monkeypatch, single, flags, valid):
    from datetime import date

    async def get(*args, **kwargs):
        return {"field_id": "f", "index": "ndvi", "points": [], "absence_confirmed": True, **flags}

    monkeypatch.setattr(rsc, "raster_get_json", get)
    read = (
        rsc.newest_approved_ndvi("f", tenant_id="t", since=date(2025, 1, 1))
        if single
        else rsc.approved_ndvi_points("f", tenant_id="t", count=2)
    )
    if valid:
        assert await read == (None if single else [])
    else:
        with pytest.raises(ValueError):
            await read


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"query_window": None},
        {"query_window": {"since": "2025-02-01", "before": "2025-02-03"}},
        {"query_window": {"since": "2025-02-02", "before": "2025-02-04"}},
        {"requested_dates": ["2025-02-01"]},
        {"requested_dates": ["2025-02-03"]},
        {"requested_dates": ["2025-02-02", "2025-02-03"]},
        {"requested_dates": ["20250202"]},
        {"requested_dates": ["2025-02-30"]},
        {"requested_dates": [False]},
        {"requested_dates": "2025-02-02"},
        {"window": {"from": "2025-02-01"}},
        {"window": {"to": "2025-02-03"}},
        {"window": {"dates_in_range": 2}},
        {"window": {"dates_selected": True}},
        {"window": {"next_before": "2025-02-02"}},
    ],
)
async def test_absence_cannot_withdraw_a_different_day(monkeypatch, change):
    """The stored day is the sole member of the half-open interval."""
    answer = {
        "field_id": "f",
        "index": "ndvi",
        "points": [],
        "absence_confirmed": True,
        "query_window": {"since": "2025-02-02", "before": "2025-02-03"},
        "requested_dates": ["2025-02-02"],
    }

    async def get(*args, **kwargs):
        return answer

    async def read():
        return await rsc.newest_approved_ndvi(
            "f", tenant_id="t", since=date(2025, 2, 2), before=date(2025, 2, 3)
        )

    monkeypatch.setattr(rsc, "raster_get_json", get)
    assert await read() is None
    answer.update(change)
    with pytest.raises(ValueError):
        await read()


@pytest.mark.asyncio
async def test_empty_archive_requires_bound_proof_before_withdrawal(monkeypatch):
    empty = {
        "field_id": "f",
        "index": "ndvi",
        "points": [],
        "absence_confirmed": True,
        "requested_dates": [],
        "window": {"from": None, "to": None, "dates_selected": 0, "dates_in_range": 0},
    }

    async def get(*args, **kwargs):
        return empty

    monkeypatch.setattr(rsc, "raster_get_json", get)
    day, end = date(2025, 2, 2), date(2025, 2, 3)
    with pytest.raises(ValueError, match="unproven"):
        await rsc.newest_approved_ndvi("f", tenant_id="t", since=day, before=end)
    empty["query_window"] = {"since": day.isoformat(), "before": end.isoformat()}
    assert await rsc.newest_approved_ndvi("f", tenant_id="t", since=day, before=end) is None
    with pytest.raises(ValueError, match="interval"):
        await rsc.newest_approved_ndvi("f", tenant_id="t", since=day, before=day)
