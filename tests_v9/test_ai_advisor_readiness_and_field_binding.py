"""AI advisor: incomplete field context reaches the envelope; tools stay bound to the loaded field.

1. The platform's field AI context reports readiness as ``{"complete": bool, "warnings": [...]}``
   (services/sahool-platform/api/routers/field_ai_context.py). The advisory envelope only
   understood a string, so an incomplete pack never reached ``evidence_missing`` nor
   ``requires_human_review``.
2. The read-tool fetcher answers from the evidence loaded for one field, but labelled the
   answer with whatever ``field_id`` the model asked for, so field A's data could come back
   tagged as field B. A different field is now refused (the call fails, no data).

Merged with the owner's patch SAHOOL_AI_Advisor_P1_Cumulative_Fix_2026-11-13: missing or
malformed readiness is not accepted, a fetcher whose field state and context pack disagree
refuses everything, and an unbound fetcher cannot claim a requested field.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist.advisory_contract import build_advisory_envelope  # noqa: E402

_GOOD = {
    "answer_ar": "الحقل ضمن المدى الطبيعيّ لمؤشّر NDVI مع رطوبة كافية.",
    "confidence": 0.82,
    "evidence_ids": ["ndvi:2026-06", "weather:nasa_power"],
    "pending_approvals": [],
    "generation_provider": "openrouter",
    # F5: the quiet state now needs both confirmations the runtime always supplies.
    "rag_available": True,
    "audit_event": {"status": "recorded"},
}


def test_structured_incomplete_readiness_requires_human_review():
    env = build_advisory_envelope(
        {
            **_GOOD,
            "ai_context_pack_readiness": {
                "complete": False,
                "warnings": ["weather_unavailable", "imagery_stale"],
            },
        }
    )
    assert env["evidence_missing"] == [
        "context_pack:incomplete",
        "context_pack:weather_unavailable",
        "context_pack:imagery_stale",
    ]
    assert env["requires_human_review"] is True


def test_incomplete_readiness_without_warnings_is_still_named():
    env = build_advisory_envelope({**_GOOD, "ai_context_pack_readiness": {"complete": False}})
    assert env["evidence_missing"] == ["context_pack:incomplete"]
    assert env["requires_human_review"] is True


def test_malformed_readiness_is_unverified_not_accepted():
    env = build_advisory_envelope({**_GOOD, "ai_context_pack_readiness": {"warnings": "x"}})
    assert env["evidence_missing"] == ["context_pack:unverified", "context_pack:warnings_invalid"]
    assert env["requires_human_review"] is True


@pytest.mark.parametrize("readiness", [{"complete": True, "warnings": []}, "ok", None])
def test_complete_readiness_adds_nothing(readiness):
    env = build_advisory_envelope({**_GOOD, "ai_context_pack_readiness": readiness})
    assert env["evidence_missing"] == []
    assert env["requires_human_review"] is False


def _main():
    pytest.importorskip("fastapi")  # main imports fastapi
    from services.ai_agronomist import main as MAIN

    return MAIN


def _fetcher():
    return _main()._build_agent_tool_fetcher(
        field_state={"field_id": "field-A", "water_deficit": 18.0},
        ai_pack={"field_id": "field-A", "weather_history": {"t": 1}, "readiness": "ok"},
        annotations={},
    )


@pytest.mark.parametrize(
    "tool",
    [
        "get_field_state",
        "get_weather_history",
        "get_index_timeline",
        "get_alerts",
        "generate_report",
    ],
)
def test_tool_for_another_field_is_refused(tool):
    with pytest.raises(ValueError, match="field_context_identity_mismatch"):
        _fetcher()(tool, {"field_id": "field-B", "days": 7, "index": "ndvi"})


def test_a_non_string_field_id_is_refused():
    with pytest.raises(ValueError, match="field_context_identity_mismatch"):
        _fetcher()("get_field_state", {"field_id": 123})


def test_disagreeing_field_state_and_context_pack_refuse_every_call():
    fetch = _main()._build_agent_tool_fetcher(
        field_state={"field_id": "field-A"}, ai_pack={"field_id": "field-B"}, annotations={}
    )
    with pytest.raises(ValueError, match="field_context_identity_mismatch"):
        fetch("get_field_state", {"field_id": "field-A"})


def test_an_unbound_fetcher_cannot_claim_a_requested_field():
    fetch = _main()._build_agent_tool_fetcher(field_state={}, ai_pack={}, annotations={})
    with pytest.raises(ValueError, match="field_context_identity_mismatch"):
        fetch("get_field_state", {"field_id": "field-B"})


def test_the_executor_records_a_refusal_as_failed_with_no_data():
    from services.ai_agronomist import tool_executor

    src = Path(tool_executor.__file__).read_text(encoding="utf-8")
    assert 'outcome, reason = OUTCOME_FAILED, "fetcher_error"' in src


def test_tool_for_the_loaded_field_or_unspecified_still_answers():
    fetch = _fetcher()
    # The loaded field is answered (no identity refusal). The fixture's block declares no
    # window, so the answer says so instead of labelling ``{"t": 1}`` as the last 7 days.
    same = fetch("get_weather_history", {"field_id": "field-A", "days": 7})
    assert same["field_id"] == "field-A" and same["days"] == 7
    assert same["available"] is False and "weather_history" not in same
    unspecified = fetch("get_field_state", {})
    assert unspecified["field_id"] == "field-A"
    assert unspecified["canonical_field_state"]["water_deficit"] == 18.0


@pytest.mark.parametrize("tool", ["get_field_state", "generate_report"])
def test_field_tools_keep_owner_facts_with_a_large_context_pack(tool):
    from services.ai_agronomist import tool_loop

    weather = {
        "schema_version": "canonical_weather_state.v1",
        "source": "weather-service",
        "et0_mm": 4.7,
    }
    water = {
        "schema_version": "canonical_water_state.v1",
        "depletion_mm": 14.2,
        "water_state_digest": "verified-water",
    }
    profile = {"field_id": "field-A", "name": "Synthetic field", "area_ha": 2.4}
    weather_window = {
        "source": "weather-service",
        "range": {"start": "2026-01-01", "end": "2026-12-01"},
        "summary": {"total_precipitation_mm": 35.2},
        "provenance": [{"service": "weather-service"}],
        "monthly": [{"month": n, "observations": list(range(31))} for n in range(24)],
    }
    alerts = {
        "total": 50,
        "provenance": [{"table": "alerts"}],
        "items": [{"alert_id": str(n), "message_ar": "تنبيه اصطناعي " * 24} for n in range(50)],
    }
    pack = {
        "field_id": "field-A",
        "field_profile": profile,
        "weather_history": weather_window,
        "alerts_context": alerts,
        "imagery_timeline": {"total_dates": 8, "ndvi_grid": [[0.35] * 64] * 64},
        "readiness": {"complete": True},
    }
    state = {
        "field_id": "field-A",
        "schema_version": "canonical_field_state.v1",
        "state_digest": "verified-state",
        "weather": weather,
        "water": water,
        "ai_context_pack": pack,
    }
    fetch = _main()._build_agent_tool_fetcher(field_state=state, ai_pack=pack, annotations={})
    result = tool_loop.run_tool_calls(
        [{"tool": tool, "params": {"field_id": "field-A"}}],
        allowed_capabilities=["can_read_field_data"],
        tenant_id="tenant-A",
        actor="ai_agronomist",
        timestamp="2026-12-01T10:00:00Z",
        fetcher=fetch,
    )["tool_calls"][0]
    assert result["outcome"] == "executed"
    data = result["data"]
    assert isinstance(data, dict)
    if tool == "get_field_state":
        actual_state = data["canonical_field_state"]
        assert data["field_profile"] == profile
    else:
        actual_state = data["sections"]["state"]
        assert data["sections"]["field_profile"] == profile
        assert data["sections"]["weather"]["summary"] == weather_window["summary"]
        assert data["sections"]["weather"]["provenance"] == weather_window["provenance"]
        assert data["sections"]["weather"]["monthly_omitted_in_digest"] == 24
        assert data["sections"]["alerts"]["total"] == 50
        assert data["sections"]["alerts"]["provenance"] == alerts["provenance"]
        assert data["sections"]["alerts"]["items_omitted_in_digest"] == 50
    assert actual_state == {key: value for key, value in state.items() if key != "ai_context_pack"}
    assert state["ai_context_pack"] is pack
    assert len(weather_window["monthly"]) == 24 and len(alerts["items"]) == 50
