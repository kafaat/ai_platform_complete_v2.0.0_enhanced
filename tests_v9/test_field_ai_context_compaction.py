"""36 KB context-pack budget regressions; no network or tenant database needed.

These tests call the production compaction module directly. Other tenant/RLS query tests remain in
``test_field_ai_context_hardening_v49_5.py``.
"""

from __future__ import annotations

import copy
import json
import math
from datetime import date, timedelta
from pathlib import Path

import pytest
from api.field_context import apply_final_context_budget
from fastapi import HTTPException

from services.ai_agronomist.ai_evidence_runtime import _trusted_crop_for_retrieval
from services.ai_agronomist.tool_executor import index_timeline, truecolor_scene, weather_history

pytestmark = pytest.mark.unit


def _pack(*, events=None, alerts=None, recommendations=None, drawings=None) -> dict:
    return {
        "field_id": "field-A",
        "tenant_id": "tenant-A",
        "days": 730,
        "generated_at": "2026-12-03T00:00:00Z",
        "field_profile": {"field_id": "field-A", "name": "المزرعة", "region": "unit-region"},
        "active_season": {"crop": "wheat", "status": "active"},
        "crop_knowledge": {"source": "licensed-crop-ref", "status": "available"},
        "imagery_timeline": {
            "available": True,
            "unique_scene_dates": 2,
            "total_dates": 4,
            "provenance": [{"source": "imagery_timeline", "service": "raster-service"}],
        },
        "weather_history": {"available": False, "summary": {}, "provenance": []},
        "operations_timeline": {
            "available": True,
            "events": events or [],
            "total": len(events or []),
            "omitted_by_budget": 0,
            "provenance": [{"source": "events", "table": "events", "status": "available"}],
        },
        "drawing_context": {
            "available": True,
            "features": drawings or [],
            "total": len(drawings or []),
            "provenance": [{"source": "drawing_features", "table": "drawing_features"}],
        },
        "alerts_context": {
            "available": True,
            "items": alerts or [],
            "total": len(alerts or []),
            "provenance": [{"source": "alerts", "table": "alerts"}],
        },
        "recommendations_context": {
            "available": True,
            "items": recommendations or [],
            "total": len(recommendations or []),
            "provenance": [{"source": "recommendations", "table": "recommendations"}],
        },
        "approved_soil_lab": {"status": "no_approval", "source": "soil-lab"},
        "readiness": {
            "warnings": [],
            "complete": True,
            "evidence_provenance": [{"source": "events", "table": "events"}],
        },
        "ai_policy_envelope": {"tenant_id": "tenant-A", "mode": "evidence_only", "enabled": False},
    }


def _event(i: int, kind: str = "sensor.reading", size: int = 450) -> dict:
    return {
        "event_id": f"event-{i}",
        "event_type": kind,
        "occurred_at": f"2026-12-{(i % 28) + 1:02d}T00:00:00Z",
        "payload": {"value": "X" * size, "source_id": f"receipt-{i}"},
    }


def _assert_bound(payload: dict, budget: dict):
    actual = len(
        json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")
    )
    assert actual <= 36_000
    assert budget["actual_bytes_after_final_trim"] == actual
    assert payload["readiness"]["context_budget"] == budget
    assert payload["ai_policy_envelope"]["enabled"] is False


def test_important_real_events_survive_overflow_with_provenance():
    filler = [_event(i) for i in range(108)]
    important = [
        _event(108, "FIELD_CREATED"),
        _event(109, "FIELD_GEOMETRY_CHANGED"),
        _event(110, "ai.anomaly.detected"),
        _event(111, "ai.suggestion.reviewed"),
    ]
    original = _pack(
        events=filler + important,
        alerts=[{"id": f"a-{i}", "severity": "low", "text": "A" * 420} for i in range(20)],
    )
    payload, budget, warnings = apply_final_context_budget(original)
    retained = payload["operations_timeline"]["events"]
    assert {e["event_type"] for e in important}.issubset({e["event_type"] for e in retained})
    assert {e["payload"]["source_id"] for e in important}.issubset(
        {e["payload"]["source_id"] for e in retained}
    )
    assert budget["trimmed"] is True and warnings
    assert payload["operations_timeline"]["total"] == 112
    assert payload["operations_timeline"]["provenance"][0]["table"] == "events"
    assert payload["operations_timeline"]["events_omitted_by_budget"] > 0
    assert len(retained) + payload["operations_timeline"]["events_omitted_by_budget"] == 112
    _assert_bound(payload, budget)


def test_top_level_events_are_not_silently_truncated_to_fifty():
    pack = _pack(events=[_event(i, size=1) for i in range(70)])
    payload, budget, warnings = apply_final_context_budget(pack)
    assert len(payload["operations_timeline"]["events"]) == 70
    assert not budget["trimmed"]
    assert not warnings
    _assert_bound(payload, budget)


def test_critical_alerts_approved_recommendations_and_landmarks_survive():
    events = [_event(i, size=380) for i in range(100)]
    alerts = [{"id": f"a-{i}", "severity": "low", "text": "L" * 460} for i in range(20)] + [
        {"id": "critical-a", "severity": "critical", "source_id": "lab-42"}
    ]
    recs = [{"id": f"r-{i}", "status": "draft", "text": "R" * 450} for i in range(20)] + [
        {"id": "approved-r", "status": "approved", "source_id": "lab-42"}
    ]
    drawings = [{"id": f"d-{i}", "kind": "sketch", "meta": "D" * 400} for i in range(20)] + [
        {"id": "boundary-d", "kind": "field_boundary", "version": 2}
    ]
    payload, budget, _ = apply_final_context_budget(
        _pack(events=events, alerts=alerts, recommendations=recs, drawings=drawings)
    )
    assert "critical-a" in {x["id"] for x in payload["alerts_context"]["items"]}
    assert "approved-r" in {x["id"] for x in payload["recommendations_context"]["items"]}
    assert "boundary-d" in {x["id"] for x in payload["drawing_context"]["features"]}
    for section in ("alerts_context", "recommendations_context", "drawing_context"):
        assert payload[section]["provenance"]
    _assert_bound(payload, budget)


def test_scope_filter_and_deep_secret_redaction_across_evidence_sections():
    pack = _pack(
        events=[
            {
                "event_id": "within",
                "event_type": "FIELD_CREATED",
                "tenant_id": "tenant-A",
                "payload": {"secret": "SENSITIVE-EVENT", "source": "audit"},
            },
            {
                "event_id": "outside",
                "event_type": "FIELD_CREATED",
                "tenant_id": "tenant-B",
                "payload": {"source": "leak"},
            },
            {
                "event_id": "nested-outside",
                "event_type": "FIELD_CREATED",
                "payload": {"tenant_id": "tenant-B", "source": "leak"},
            },
        ],
        alerts=[
            {"id": "wrong-tenant-alert", "tenant_id": "tenant-B"},
            {"id": "within-alert", "tenant_id": "tenant-A", "phone": "SENSITIVE-PHONE"},
        ],
    )
    pack["field_profile"]["owner_name"] = "SENSITIVE-OWNER"
    pack["imagery_timeline"]["api_key"] = "SENSITIVE-IMAGERY"
    pack["weather_history"]["token"] = "SENSITIVE-WEATHER"
    pack["approved_soil_lab"]["email"] = "SENSITIVE-LAB"
    payload, budget, _ = apply_final_context_budget(pack)
    assert [e["event_id"] for e in payload["operations_timeline"]["events"]] == ["within"]
    assert [e["id"] for e in payload["alerts_context"]["items"]] == ["within-alert"]
    assert payload["operations_timeline"]["omitted_out_of_scope"] == 2
    raw = json.dumps(payload, ensure_ascii=False)
    assert "SENSITIVE-" not in raw and "wrong-tenant-alert" not in raw
    _assert_bound(payload, budget)


def test_deterministic_retention_and_stable_original_order():
    pack = _pack(
        events=[_event(i) for i in range(110)] + [_event(111, "FIELD_CREATED")],
        alerts=[{"id": str(i), "severity": "low", "text": "X" * 300} for i in range(40)],
    )
    a, ab, aw = apply_final_context_budget(copy.deepcopy(pack))
    b, bb, bw = apply_final_context_budget(copy.deepcopy(pack))
    assert (a, ab, aw) == (b, bb, bw)
    ids = [e["event_id"] for e in a["operations_timeline"]["events"]]
    original_ids = [e["event_id"] for e in pack["operations_timeline"]["events"]]
    assert ids == [event_id for event_id in original_ids if event_id in set(ids)]
    _assert_bound(a, ab)


def test_oversized_non_list_data_is_compacted_or_explicitly_rejected():
    pack = _pack(events=[_event(0, "ai.suggestion.reviewed")])
    pack["imagery_timeline"]["ndvi_grid"] = [[0.1234567 for _ in range(400)] for _ in range(200)]
    pack["weather_history"]["monthly"] = [{"description": "weather" * 200} for _ in range(100)]
    pack["field_profile"]["geometry"] = {"coordinates": [[i, i] for i in range(700)]}
    payload, budget, _ = apply_final_context_budget(pack)
    assert payload["operations_timeline"]["provenance"]
    assert payload["field_profile"]["field_id"] == "field-A"
    assert payload["field_profile"]["region"] == "unit-region"
    _assert_bound(payload, budget)


def test_irreducible_authority_payload_fails_closed_instead_of_exceeding_limit():
    pack = _pack()
    pack["ai_policy_envelope"] = {
        "tenant_id": "tenant-A",
        "enabled": False,
        "invariant": "x" * 60_000,
    }
    with pytest.raises(HTTPException) as exc:
        apply_final_context_budget(pack)
    assert exc.value.status_code == 413


def test_pack_summarises_redacted_field_and_keeps_policy_before_final_check():
    pack = _pack()
    pack["field_profile"]["name"] = "ordinary field"
    pack["field_profile"]["owner_name"] = "SENSITIVE-OWNER"
    result, budget, _ = apply_final_context_budget(pack)
    assert result["ai_context_summary_ar"].startswith("سياق الحقل ordinary field")
    assert "SENSITIVE-OWNER" not in result["ai_context_summary_ar"]
    _assert_bound(result, budget)


def test_source_side_count_limit_is_recorded_separately_from_byte_trim():
    pack = _pack(events=[_event(i, size=1) for i in range(140)])
    pack["operations_timeline"]["omitted_by_budget"] = 3  # pre-existing source omission
    payload, budget, warnings = apply_final_context_budget(pack)
    ops = payload["operations_timeline"]
    assert len(ops["events"]) == 120
    assert ops["events_omitted_by_budget"] == 20
    assert ops["omitted_by_budget"] == 23
    assert budget["trimmed"] and warnings
    _assert_bound(payload, budget)


def _imagery(count: int, *indices: str) -> dict:
    until = date(2026, 12, 3)
    dates = [
        {
            "date": (until - timedelta(days=i)).isoformat(),
            "scene_id": f"scene-{i:03d}",
            "acquisition_datetime": f"{until - timedelta(days=i)}T09:00:00Z",
            "has_cog": True,
            "cloud_pct": 12.5,
            "scene_cloud_pct": 12.5,
            "aoi_cloud_pct": None,
            "clear_pct": 87.5,
            "quality_label": "clear",
            "contributors": 2,
        }
        for i in range(count)
    ]
    return {
        "available": True,
        "since": "2024-12-03",
        "until": until.isoformat(),
        "range_days": 730,
        "total_dates": count * len(indices),
        "unique_scene_dates": count,
        "per_indicator": {
            index: {"available": True, "dates": dates, "total": count} for index in indices
        },
    }


def test_full_imagery_history_keeps_dates_beyond_redactor_limit():
    pack = _pack()
    imagery = _imagery(64, "truecolor")
    pack["imagery_timeline"] = imagery
    requested = imagery["per_indicator"]["truecolor"]["dates"][-1]["date"]
    payload, budget, _ = apply_final_context_budget(pack)
    assert not budget["trimmed"]
    answer = truecolor_scene(payload, "field-A", requested, {})
    assert answer["scene"]["scene_id"] == "scene-063"
    assert (
        index_timeline(payload, "field-A", "truecolor", 730)["index_timeline"]["total_in_window"]
        == 64
    )


def test_large_imagery_history_leaves_priority_evidence_and_reports_omissions():
    pack = _pack(events=[_event(0, "FIELD_GEOMETRY_CHANGED")])
    imagery = _imagery(32, "truecolor", "ndvi", "ndmi", "ndre", "reci", "msavi")
    pack["imagery_timeline"] = imagery
    requested = imagery["per_indicator"]["truecolor"]["dates"][-1]["date"]
    payload, budget, _ = apply_final_context_budget(pack)
    assert payload["operations_timeline"]["events"][0]["event_type"] == "FIELD_GEOMETRY_CHANGED"
    _assert_bound(payload, budget)
    block = payload["imagery_timeline"]["per_indicator"]["truecolor"]
    assert block["dates_omitted_by_budget"] == 32 - len(block["dates"]) > 0
    assert block["dates"]
    answer = truecolor_scene(payload, "field-A", requested, {})
    assert answer["reason"] == "imagery_dates_omitted_by_budget"
    timeline = index_timeline(payload, "field-A", "truecolor", 730)["index_timeline"]
    assert timeline["truncated"] and timeline["total_in_window"] is None
    assert timeline["loaded_in_window"] == len(block["dates"])


def _pivot(corners: int) -> dict:
    ring = [
        [
            44.0 + math.cos(2 * math.pi * i / corners) / 90,
            16.0 + math.sin(2 * math.pi * i / corners) / 90,
        ]
        for i in range(corners)
    ]
    return {"type": "Polygon", "coordinates": [[*ring, ring[0]]]}


@pytest.mark.parametrize("column", ["geometry", "geom"])
@pytest.mark.parametrize("stored", [dict, json.dumps])
def test_the_field_s_outline_arrives_whole(column, stored):
    """The app draws a pivot with 96 corners; its first 50 are the outline of another field."""
    outline = _pivot(96)
    pack = _pack()
    pack["field_profile"] |= {"geom": outline, column: stored(outline)}
    profile = apply_final_context_budget(pack)[0]["field_profile"]
    (ring,) = profile["geometry"]["coordinates"]
    assert len(ring) == 97 and ring[0] == ring[-1]
    assert ring == [[round(x, 6), round(y, 6)] for x, y in outline["coordinates"][0]]
    assert "geom" not in profile


@pytest.mark.parametrize("outline", [_pivot(700), "{", json.dumps(_pivot(700))])
def test_an_outline_that_does_not_fit_is_left_out_not_cut(outline):
    pack = _pack()
    pack["field_profile"]["geometry"] = outline
    profile = apply_final_context_budget(pack)[0]["field_profile"]
    assert "geometry" not in profile
    assert profile.get("geometry_omitted_by_budget", False) is (outline != "{")


def test_old_image_dates_make_room_for_the_outline():
    pack = _pack()
    pack["field_profile"]["geometry"] = _pivot(96)
    pack["imagery_timeline"] = _imagery(90, "ndvi", "ndmi", "ndre", "reci", "msavi", "evi")
    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    assert len(payload["field_profile"]["geometry"]["coordinates"][0]) == 97
    ndvi = payload["imagery_timeline"]["per_indicator"]["ndvi"]
    assert ndvi["dates"] and ndvi["dates_omitted_by_budget"]


def test_scene_history_shrinks_before_current_zoning_grid():
    pack = _pack()
    imagery = _imagery(90, "truecolor", "ndvi")
    grid = [[0.35 + (row + col) / 100 for col in range(16)] for row in range(16)]
    quality = {"acquisition_date": imagery["until"], "source": "observed"}
    metadata = {"ndvi": {"acquisition_date": imagery["until"], "geometry_revision": 5}}
    imagery.update(ndvi_grid=grid, ndvi_grid_quality=quality, grid_metadata=metadata)
    pack["imagery_timeline"] = imagery

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    observed = payload["imagery_timeline"]
    assert observed["ndvi_grid"] == grid
    assert observed["ndvi_grid_quality"] == quality
    assert observed["grid_metadata"] == metadata
    assert observed["per_indicator"]["truecolor"]["dates_omitted_by_budget"] > 0


def test_slimming_crop_details_preserves_master_grid_and_critical_alerts():
    pack = _pack(
        alerts=[{"id": str(i), "severity": "critical", "text": "a" * 500} for i in range(40)]
    )
    imagery = _imagery(4, "truecolor", "ndvi")
    grid = [[0.12345678901234567] * 16 for _ in range(16)]
    quality = {"acquisition_date": imagery["until"], "source": "observed"}
    metadata = {"ndvi": {"acquisition_date": imagery["until"], "geometry_revision": 5}}
    imagery.update(ndvi_grid=grid, ndvi_grid_quality=quality, grid_metadata=metadata)
    pack["imagery_timeline"] = imagery
    pack["crop_knowledge"]["reference_sections"] = ["x" * 450] * 28

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    assert payload["crop_knowledge"]["details_omitted_by_budget"]
    assert len(payload["alerts_context"]["items"]) == 40
    observed = payload["imagery_timeline"]
    assert observed["ndvi_grid"] == grid
    assert observed["ndvi_grid_quality"] == quality
    assert observed["grid_metadata"] == metadata


def test_grid_fallback_refits_recent_scene_history():
    pack = _pack(events=[_event(i, "irrigation.completed", size=500) for i in range(28)])
    indices = ("ndvi", "ndmi", "reci", "msavi")
    imagery = _imagery(4, "truecolor", *indices)
    grid = [[0.12345678901234567] * 16 for _ in range(16)]
    imagery["grid_metadata"] = {index: {"acquisition_date": imagery["until"]} for index in indices}
    for index in indices:
        imagery[f"{index}_grid"] = grid
        imagery[f"{index}_grid_quality"] = {"acquisition_date": imagery["until"]}
    pack["imagery_timeline"] = imagery

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    observed = payload["imagery_timeline"]
    removed = {index for index in indices if f"{index}_grid" not in observed}
    assert removed
    for index in removed:
        assert f"{index}_grid_quality" not in observed
        assert index not in observed.get("grid_metadata", {})
    assert len(payload["operations_timeline"]["events"]) == 28
    latest = truecolor_scene(payload, "field-A", None, {})
    assert latest["available"]
    assert latest["scene"]["date"] == imagery["until"]


def test_compaction_preserves_owner_facts_for_downstream_consumers(monkeypatch):
    supervisor_path = Path(__file__).resolve().parents[1] / "services" / "supervisor-agent"
    monkeypatch.syspath_prepend(str(supervisor_path))
    from server_facts import field_elevation_m, field_location, season_facts, weather_window

    pack = _pack(events=[_event(i, "irrigation.completed", size=500) for i in range(28)])
    indices = ("ndvi", "ndmi", "reci", "msavi")
    imagery = _imagery(4, "truecolor", *indices)
    for index in indices:
        imagery[f"{index}_grid"] = [[0.12345678901234567] * 16 for _ in range(16)]
    pack["imagery_timeline"] = imagery
    pack["field_profile"].update(lat=15.4, lon=44.2, elevation_m=2200)
    pack["active_season"].update(
        season_id="season-1",
        crops=["wheat"],
        cultivar="local",
        sowing_date="2026-01-03",
        season_end="2026-05-01",
        seed_rate_kg_ha=120,
    )
    pack["weather_history"].update(available=True, location={"lat": 15.4, "lon": 44.2})
    pack["crop_knowledge"].update(status="reference_only", crop_id="wheat", variety_id="local")
    for section in ("field_profile", "active_season", "weather_history", "crop_knowledge"):
        pack[section]["extra_details"] = ["x" * 450] * 28

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    for section in ("field_profile", "active_season", "weather_history", "crop_knowledge"):
        assert payload[section]["details_omitted_by_budget"]
    facts, provenance = season_facts(payload)
    assert provenance["status"] == "bound"
    assert facts == {
        "crop": "wheat",
        "cultivar": "local",
        "planting_date": "2026-01-03",
        "season_end": "2026-05-01",
        "seed_rate_kg_ha": 120,
        "season_id": "season-1",
    }
    assert weather_window(facts["planting_date"], facts["season_end"], date(2026, 6, 1)) == (
        date(2026, 1, 3),
        date(2026, 5, 1),
    )
    assert field_elevation_m(payload) == 2200
    assert field_location({"field_profile": payload["field_profile"]}) == (15.4, 44.2)
    assert field_location({"weather_history": payload["weather_history"]}) == (15.4, 44.2)
    assert _trusted_crop_for_retrieval("barley", {"ai_context_pack": payload}, "field-A") == "wheat"
    assert payload["crop_knowledge"]["variety_id"] == "local"


def test_pruning_routine_events_keeps_approved_lab_authority_and_records():
    pack = _pack(events=[_event(i, size=450) for i in range(100)])
    lab = {
        "owner": "sahool-platform",
        "tenant_id": pack["tenant_id"],
        "field_id": pack["field_id"],
        "status": "available",
        "results": [
            {
                "result_id": "p1",
                "quality_status": "approved",
                "analyte": "phosphorus_mg_kg",
                "value": 12,
            }
        ],
    }
    pack["approved_soil_lab"] = lab

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    assert payload["operations_timeline"]["events_omitted_by_budget"] > 0
    assert payload["approved_soil_lab"] == lab


def test_oversized_approved_lab_keeps_scope_and_counts_omitted_results():
    pack = _pack()
    results = [{"result_id": str(i), "detail": "q" * 450} for i in range(100)]
    pack["approved_soil_lab"] = {
        "owner": "sahool-platform",
        "tenant_id": pack["tenant_id"],
        "field_id": pack["field_id"],
        "status": "available",
        "results": results,
    }

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    lab = payload["approved_soil_lab"]
    assert lab["owner"] == "sahool-platform"
    assert lab["tenant_id"] == pack["tenant_id"]
    assert lab["field_id"] == pack["field_id"]
    assert lab["results"]
    assert lab["results"] == results[: len(lab["results"])]
    assert lab["results_omitted_by_budget"] == 100 - len(lab["results"]) > 0


def test_older_omissions_do_not_invalidate_recent_scene_and_timeline_requests():
    pack = _pack()
    imagery = _imagery(120, "truecolor", "ndvi")
    recent_missing = imagery["per_indicator"]["truecolor"]["dates"].pop(2)["date"]
    old = imagery["per_indicator"]["truecolor"]["dates"][-1]["date"]
    pack["imagery_timeline"] = imagery

    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)
    block = payload["imagery_timeline"]["per_indicator"]["truecolor"]
    assert block["latest_omitted_date"] < recent_missing
    assert block["earliest_omitted_date"] == old
    assert (
        truecolor_scene(payload, "field-A", old, {})["reason"] == "imagery_dates_omitted_by_budget"
    )
    assert (
        truecolor_scene(payload, "field-A", recent_missing, {})["reason"]
        == "no_truecolor_scene_on_requested_date"
    )
    recent = index_timeline(payload, "field-A", "truecolor", 7)["index_timeline"]
    assert not recent["truncated"]
    assert recent["total_in_window"] == 7


@pytest.mark.parametrize("large", [False, True])
def test_weather_months_are_retained_or_counted_before_priority_evidence_is_removed(large):
    pack = _pack(events=[_event(0, "FIELD_GEOMETRY_CHANGED")])
    monthly = [
        {"month": f"{2021 + i // 12}-{i % 12 + 1:02d}", "total_et0_mm": i} for i in range(61)
    ]
    if large:
        for record in monthly:
            record.update(quality_detail="a" * 450, coverage_detail="b" * 450)
    start, end = date(2021, 1, 1), date(2026, 1, 1)
    pack["weather_history"] = {
        "available": True,
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "summary": {"days": 61, "total_et0_mm": 123.0},
        "monthly": monthly,
    }

    payload, budget, _ = apply_final_context_budget(pack)
    assert payload["operations_timeline"]["events"][0]["event_type"] == "FIELD_GEOMETRY_CHANGED"
    _assert_bound(payload, budget)
    block = weather_history(payload, "field-A", (end - start).days)["weather_history"]
    assert block["summary"]["total_et0_mm"] == 123.0
    if large:
        assert budget["trimmed"]
        assert not payload["readiness"]["complete"]
        assert block["monthly_omitted_by_budget"] == 61
        assert "monthly" not in block
    else:
        assert not budget["trimmed"]
        assert payload["readiness"]["complete"]
        assert block["monthly"] == monthly
        assert block["monthly"][-1]["month"] == "2026-01"


@pytest.mark.parametrize(
    "count,width", [(0, 0), (1, 200), (30, 200), (85, 300), (115, 500), (160, 650)]
)
def test_varied_pack_sizes_never_misreport_a_final_byte_budget(count: int, width: int):
    pack = _pack(
        events=[_event(i, size=width) for i in range(count)],
        alerts=[
            {"id": str(i), "severity": "low", "text": "A" * width} for i in range(min(count, 40))
        ],
    )
    payload, budget, _ = apply_final_context_budget(pack)
    _assert_bound(payload, budget)


def test_oversized_operation_windows_preserve_the_existing_context():
    baseline = _pack(events=[_event(i) for i in range(15)])
    with_windows = copy.deepcopy(baseline)
    with_windows["operation_windows"] = {
        "field_id": baseline["field_id"],
        "windows": [{"note": "ع" * 500, "extra": ["ع" * 500] * 40}],
    }
    original, _, _ = apply_final_context_budget(baseline)
    packed, budget, _ = apply_final_context_budget(with_windows)
    assert packed["operation_windows"]["reason"] == "operation_windows_omitted_by_budget"
    assert packed["operations_timeline"] == original["operations_timeline"]
    assert packed["imagery_timeline"] == original["imagery_timeline"]
    assert packed["readiness"]["warnings"] == original["readiness"]["warnings"]
    _assert_bound(packed, budget)
