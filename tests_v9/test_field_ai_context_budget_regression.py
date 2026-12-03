"""36 KB context-pack budget regressions; no network or tenant database needed.

These tests evaluate the source's actual budget functions without importing the
platform's unrelated DB/RAG providers. Other tenant/RLS query tests remain in
``test_field_ai_context_hardening_v49_5.py``.
"""

from __future__ import annotations

import ast
import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
ROUTER = ROOT / "services/sahool-platform/api/routers/field_ai_context.py"


def _budget_module() -> dict[str, Any]:
    """Compile the production functions only (no DB connections or network)."""
    tree = ast.parse(ROUTER.read_text(encoding="utf-8"), filename=str(ROUTER))
    constants = {"_CONTEXT_MAX_BYTES", "_CONTEXT_MAX_ITEMS", "_REDACT_KEYS"}
    # The source of truth is the production AST, not a local reimplementation.
    functions = {
        "_is_sensitive_key",
        "_redact_value",
        "_redact_context",
        "_json_size",
        "_summary_ar",
        "_apply_final_context_budget",
        "_budget_item_priority",
        "_budget_item_is_foreign",
        "_final_context_json_size",
        "_context_slim_block",
    }
    selected = []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id in constants for target in targets):
                selected.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in functions:
            selected.append(node)
    code = compile(ast.Module(body=selected, type_ignores=[]), str(ROUTER), "exec")
    ns: dict[str, Any] = {
        "Any": Any,
        "UTC": UTC,
        "datetime": datetime,
        "json": json,
        "HTTPException": HTTPException,
    }
    exec(code, ns)
    return ns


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
    actual = len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
    assert actual <= 36_000
    assert budget["actual_bytes_after_final_trim"] == actual
    assert payload["readiness"]["context_budget"] == budget
    assert payload["ai_policy_envelope"]["enabled"] is False


def test_important_real_events_survive_overflow_with_provenance():
    ns = _budget_module()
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
    payload, budget, warnings = ns["_apply_final_context_budget"](original)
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
    ns = _budget_module()
    pack = _pack(events=[_event(i, size=1) for i in range(70)])
    payload, budget, warnings = ns["_apply_final_context_budget"](pack)
    assert len(payload["operations_timeline"]["events"]) == 70
    assert not budget["trimmed"]
    assert not warnings
    _assert_bound(payload, budget)


def test_critical_alerts_approved_recommendations_and_landmarks_survive():
    ns = _budget_module()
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
    payload, budget, _ = ns["_apply_final_context_budget"](
        _pack(events=events, alerts=alerts, recommendations=recs, drawings=drawings)
    )
    assert "critical-a" in {x["id"] for x in payload["alerts_context"]["items"]}
    assert "approved-r" in {x["id"] for x in payload["recommendations_context"]["items"]}
    assert "boundary-d" in {x["id"] for x in payload["drawing_context"]["features"]}
    for section in ("alerts_context", "recommendations_context", "drawing_context"):
        assert payload[section]["provenance"]
    _assert_bound(payload, budget)


def test_scope_filter_and_deep_secret_redaction_across_evidence_sections():
    ns = _budget_module()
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
    payload, budget, _ = ns["_apply_final_context_budget"](pack)
    assert [e["event_id"] for e in payload["operations_timeline"]["events"]] == ["within"]
    assert [e["id"] for e in payload["alerts_context"]["items"]] == ["within-alert"]
    assert payload["operations_timeline"]["omitted_out_of_scope"] == 2
    raw = json.dumps(payload, ensure_ascii=False)
    assert "SENSITIVE-" not in raw and "wrong-tenant-alert" not in raw
    _assert_bound(payload, budget)


def test_deterministic_retention_and_stable_original_order():
    ns = _budget_module()
    pack = _pack(
        events=[_event(i) for i in range(110)] + [_event(111, "FIELD_CREATED")],
        alerts=[{"id": str(i), "severity": "low", "text": "X" * 300} for i in range(40)],
    )
    a, ab, aw = ns["_apply_final_context_budget"](copy.deepcopy(pack))
    b, bb, bw = ns["_apply_final_context_budget"](copy.deepcopy(pack))
    assert (a, ab, aw) == (b, bb, bw)
    ids = [e["event_id"] for e in a["operations_timeline"]["events"]]
    original_ids = [e["event_id"] for e in pack["operations_timeline"]["events"]]
    assert ids == [event_id for event_id in original_ids if event_id in set(ids)]
    _assert_bound(a, ab)


def test_oversized_non_list_data_is_compacted_or_explicitly_rejected():
    ns = _budget_module()
    pack = _pack(events=[_event(0, "ai.suggestion.reviewed")])
    pack["imagery_timeline"]["ndvi_grid"] = [[0.1234567 for _ in range(400)] for _ in range(200)]
    pack["weather_history"]["monthly"] = [{"description": "weather" * 200} for _ in range(100)]
    pack["field_profile"]["geometry"] = {"coordinates": [[i, i] for i in range(700)]}
    payload, budget, _ = ns["_apply_final_context_budget"](pack)
    assert payload["operations_timeline"]["provenance"]
    assert payload["field_profile"]["field_id"] == "field-A"
    assert payload["field_profile"]["region"] == "unit-region"
    _assert_bound(payload, budget)


def test_irreducible_authority_payload_fails_closed_instead_of_exceeding_limit():
    ns = _budget_module()
    pack = _pack()
    pack["ai_policy_envelope"] = {
        "tenant_id": "tenant-A",
        "enabled": False,
        "invariant": "x" * 60_000,
    }
    with pytest.raises(HTTPException) as exc:
        ns["_apply_final_context_budget"](pack)
    assert exc.value.status_code == 413


def test_pack_summarises_redacted_field_and_keeps_policy_before_final_check():
    ns = _budget_module()
    pack = _pack()
    pack["field_profile"]["name"] = "ordinary field"
    pack["field_profile"]["owner_name"] = "SENSITIVE-OWNER"
    result, budget, _ = ns["_apply_final_context_budget"](pack)
    assert result["ai_context_summary_ar"].startswith("سياق الحقل ordinary field")
    assert "SENSITIVE-OWNER" not in result["ai_context_summary_ar"]
    _assert_bound(result, budget)


def test_source_side_count_limit_is_recorded_separately_from_byte_trim():
    ns = _budget_module()
    pack = _pack(events=[_event(i, size=1) for i in range(140)])
    pack["operations_timeline"]["omitted_by_budget"] = 3  # pre-existing source omission
    payload, budget, warnings = ns["_apply_final_context_budget"](pack)
    ops = payload["operations_timeline"]
    assert len(ops["events"]) == 120
    assert ops["events_omitted_by_budget"] == 20
    assert ops["omitted_by_budget"] == 23
    assert budget["trimmed"] and warnings
    _assert_bound(payload, budget)


def test_route_includes_policy_and_redacted_summary_before_final_size_check():
    source = ROUTER.read_text(encoding="utf-8")
    # The real route has no further mutation of the pack after this last check.
    route = source[source.rindex('    payload["ai_policy_envelope"] = build_ai_policy_envelope(') :]
    assert route.index('    payload["ai_policy_envelope"]') < route.index(
        "    payload, _, _ = _apply_final_context_budget(payload)"
    )
    suffix = route.split("    payload, _, _ = _apply_final_context_budget(payload)", 1)[1]
    assert suffix.strip() == "return FieldAiContextPack(**payload)"


@pytest.mark.parametrize(
    "count,width", [(0, 0), (1, 200), (30, 200), (85, 300), (115, 500), (160, 650)]
)
def test_varied_pack_sizes_never_misreport_a_final_byte_budget(count: int, width: int):
    ns = _budget_module()
    pack = _pack(
        events=[_event(i, size=width) for i in range(count)],
        alerts=[
            {"id": str(i), "severity": "low", "text": "A" * width} for i in range(min(count, 40))
        ],
    )
    payload, budget, _ = ns["_apply_final_context_budget"](pack)
    _assert_bound(payload, budget)
