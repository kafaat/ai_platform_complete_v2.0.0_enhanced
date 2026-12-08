"""UI contract P1: the web fixtures for three read endpoints come from the Python builders.

The lab's UI/API audit of main 33e7022c found three P1 response-shape mismatches. The web
tests now read their fixtures from ``frontend/src/test/fixtures/uiContractP1.server.json``.
This test rebuilds every fixture from the server code and fails if the file drifts:

* Decision Studio: ``api.decision_explain.explain_decision`` and the key set returned by
  ``routers/decision_explain.py::explain_decision_endpoint``;
* Field Workspace timeline: ``api.field_timeline.assemble_timeline`` plus the two keys the
  router adds, and the degraded body of ``routers/field_workspace_timeline.py``;
* data completeness: ``core.field_completeness.score_field_completeness`` plus the keys
  ``routers/field_completeness.py`` adds.

Regenerate the file with ``python tests_v9/test_ui_contract_p1_server_fixtures.py --write``.
This is a static and pure-function test: it does not start the API, a database or a browser.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT / "services/sahool-platform"
FIXTURE = ROOT / "frontend/src/test/fixtures/uiContractP1.server.json"
EXPLAIN_ROUTER = PLATFORM / "api/routers/decision_explain.py"
TIMELINE_ROUTER = PLATFORM / "api/routers/field_workspace_timeline.py"
COMPLETENESS_ROUTER = PLATFORM / "api/routers/field_completeness.py"

if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from api.decision_explain import explain_decision  # noqa: E402
from api.field_timeline import assemble_timeline  # noqa: E402
from core.field_completeness import score_field_completeness  # noqa: E402

# Inputs for the builders. They are plain data; the outputs are what the server computes.
DECISION_VALUE = {
    "decision_id": "dec_contract_1",
    "field_id": "f-1",
    "crop": "wheat",
    "crop_known": True,
    "confidence": 0.72,
    "data_quality": "partial",
    "water_state": {"needs_irrigation": True, "depletion_mm": 18.0, "deficit_mm": 6.5},
    "nutrient_state": {"stage": "tillering", "remaining_need_kg_ha": 40.0},
    "phenology": {"stage": "vegetative", "past_maturity": False},
    "risks": [
        {"key": "water", "label_ar": "مائي", "level_ar": "مرتفع"},
        {"key": "heat", "label_ar": "حراريّ", "level_ar": "يحتاج بيانات"},
    ],
    "stress_flags": [{"code": "water_deficit", "label_ar": "عجز مائيّ — الريّ مستحقّ"}],
    "irrigation": {
        "policy": "profit_max",
        "total_mm": 24.0,
        "next_event_day": 1,
        "next_event_mm": 12.0,
        "action_ar": "ريّ 12 مم يوم 2",
    },
    "irrigation_plan": {
        "policy": "water_saving",
        "total_irrigation_mm": 24.0,
        "max_application_mm": 15.0,
        "season_budget_mm": 300.0,
        "budget_exhausted": False,
    },
    "fertilization": {"due": True, "action_ar": "احتياج متبقٍّ ~40 كجم/هكتار"},
    "dynamic_kc": 0.85,
    "economic_state": {"status": "partial"},
    "policy_decision": {
        "resolved_policy": "profit_max",
        "applied_policy": "water_saving",
        "auto": True,
        "reasons_ar": ["بئر عميق — ماء غالٍ"],
    },
}

TIMELINE_EVENTS = [
    {
        "event_id": "e-1",
        "event_type": "operation.irrigation.completed",
        "occurred_at": "2026-10-01T06:30:00+00:00",
        "payload": {"water_m3": 120},
        "actor_id": "u-1",
    },
    {
        "event_id": "e-2",
        "event_type": "lifecycle.transitioned",
        "occurred_at": "2026-10-03T08:00:00+00:00",
        "payload": {"to_stage": "vegetative"},
        "actor_id": None,
    },
]

COMPLETENESS_SIGNALS = {
    "has_geometry": True,
    "has_coords": True,
    "has_soil_lab": False,
    "has_active_season": True,
    "has_sowing_date": True,
    "has_ndvi": False,
    "has_soil_moisture": False,
}


def _return_dict_keys(path: Path, func: str, index: int = -1) -> list[str]:
    """Keys of the ``index``-th literal ``return {...}`` in ``func`` (source order)."""
    module = ast.parse(path.read_text(encoding="utf-8"))
    funcs = [
        n
        for n in ast.walk(module)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func
    ]
    assert len(funcs) == 1, f"{func} not found once in {path}"
    returns = [
        n.value
        for n in ast.walk(funcs[0])
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Dict)
    ]
    returns.sort(key=lambda d: d.lineno)
    keys = []
    for k in returns[index].keys:
        assert isinstance(k, ast.Constant) and isinstance(k.value, str)
        keys.append(k.value)
    return keys


def build_fixtures() -> dict:
    """Builds every fixture from the server code."""
    explain_keys = _return_dict_keys(EXPLAIN_ROUTER, "explain_decision_endpoint")
    explain_values = {
        "decision_id": "dec_contract_1",
        "decision_type": "profit_aware",
        "field_id": "f-1",
        "region": "jawf",
        "confidence": 0.72,
        "created_at": "2026-10-01T06:00:00+00:00",
        "explanation": explain_decision(DECISION_VALUE),
        "outcomes": [],
        "outcome_count": 0,
        "evidence": None,
        "calibrated": False,
    }
    assert set(explain_values) == set(explain_keys), "explain router keys changed"
    decision_explain = {k: explain_values[k] for k in explain_keys}

    timeline_ok = assemble_timeline("f-1", TIMELINE_EVENTS, newest_first=True).to_dict()
    timeline_ok["season_id"] = "s-1"
    timeline_ok["degraded"] = False

    degraded_keys = _return_dict_keys(TIMELINE_ROUTER, "field_unified_timeline_facade", 0)
    degraded_values = {
        "field_id": "f-1",
        "season_id": "s-1",
        "events": [],
        "total_events": 0,
        "degraded": True,
        "note_ar": "القاعدة غير مفعّلة (DATABASE_URL) — لا تاريخ حيّ",
    }
    assert set(degraded_values) == set(degraded_keys), "degraded timeline keys changed"
    timeline_degraded = {k: degraded_values[k] for k in degraded_keys}

    completeness = score_field_completeness(COMPLETENESS_SIGNALS)
    completeness["field_id"] = "f-1"
    completeness["soil_lab"] = {"available": False, "reason": "no_approved_soil_lab_result"}

    return {
        "_source": "generated by tests_v9/test_ui_contract_p1_server_fixtures.py --write",
        "decision_explain": decision_explain,
        "field_timeline": timeline_ok,
        "field_timeline_degraded": timeline_degraded,
        "field_completeness": completeness,
    }


def _render(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


@pytest.mark.unit
def test_web_fixture_matches_server_builders():
    expected = _render(build_fixtures())
    actual = FIXTURE.read_text(encoding="utf-8")
    assert actual == expected, (
        f"{FIXTURE.relative_to(ROOT)} drifted from the server builders; regenerate with "
        "python tests_v9/test_ui_contract_p1_server_fixtures.py --write"
    )


@pytest.mark.unit
def test_server_keys_the_web_client_reads():
    data = build_fixtures()
    ex = data["decision_explain"]["explanation"]
    # Decision Studio reads these as objects, not arrays or numbers.
    assert isinstance(ex["signals"], dict)
    assert set(ex["signals"]) >= {"water", "nutrient", "phenology", "risks", "stress_flags"}
    assert isinstance(ex["confidence"], dict)
    assert set(ex["confidence"]) >= {"value", "data_quality", "present"}
    assert isinstance(ex["constraints"], dict)
    assert set(ex["constraints"]) >= {
        "max_application_mm",
        "season_budget_mm",
        "budget_exhausted",
        "active_risks",
        "economic_status",
    }
    # The timeline event carries timestamp/summary_ar/category, not occurred_at/title_ar.
    event = data["field_timeline"]["events"][0]
    assert set(event) >= {"timestamp", "event_type", "category", "summary_ar", "payload"}
    assert "occurred_at" not in event and "title_ar" not in event
    assert data["field_timeline_degraded"]["degraded"] is True
    # The completeness score is score_pct; improvements_ar is a list of dicts.
    comp = data["field_completeness"]
    assert "score_pct" in comp and "score" not in comp
    assert "recommended_actions" not in comp
    assert all({"label_ar", "how_ar"} <= set(i) for i in comp["improvements_ar"])


if __name__ == "__main__":
    if "--write" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(_render(build_fixtures()), encoding="utf-8")
        print(f"wrote {FIXTURE.relative_to(ROOT)}")
    else:
        print(_render(build_fixtures()))
