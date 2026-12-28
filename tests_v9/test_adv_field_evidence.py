"""Private observation summaries, view integrity, local model and opt-in contracts."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist import ai_generation
from services.ai_agronomist.field_evidence_view import build_field_view
from services.ai_agronomist.main import AdvisorQuery
from tests_v9.test_b6m4_structured_advisory import FIELD, OTHER, TENANT, state

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit


def snapshot():
    record = {
        "event_id": "one",
        "event_type": "operation.irrigation.completed",
        "actor_id": "private",
        "payload": {"free_text": "private"},
    }
    return {
        **state(),
        "ai_context_pack": {
            "field_id": FIELD,
            "tenant_id": TENANT,
            "operations_timeline": {
                "available": True,
                "total": 3,
                "events": [
                    record,
                    record,
                    {"event_type": "operation.irrigation.started", "event_id": "two"},
                ],
            },
        },
    }


def view(s, tenant=TENANT):
    return build_field_view(
        s,
        tenant_id=tenant,
        field_id=FIELD,
        evidence_ids=[f"field-memory:{FIELD}:events:3", "outcome-receipt"],
        history={"field_id": FIELD, "scope": "field_history", "evidence_id": "outcome-receipt"},
    )


def test_scoped_noncausal_view():
    s = snapshot()
    doc = view(s)
    assert doc == view(snapshot())
    assert doc["causal_claim_permitted"] is False
    edges = {e["relation"]: e for e in doc["edges"]}
    assert edges["has_current_season"]["season_id"] == "season-1"
    assert edges["has_recorded_operations"]["visible_counts"] == {"irrigation": 1}
    assert edges["has_outcome_history"]["source"] == "outcome-receipt"
    assert "/weather/rain_mm" in edges["has_observation"]["paths"]
    assert "private" not in json.dumps(doc)
    assert view(s, OTHER) is None
    s["ai_context_pack"]["tenant_id"] = OTHER
    assert view(s, OTHER)["evidence_id"] != doc["evidence_id"]
    s["weather"]["rain_mm"] = 9
    assert view(s, OTHER) is None


def test_foreign_operation_and_missing_source_not_counted():
    s = snapshot()
    s["ai_context_pack"]["operations_timeline"]["events"][0]["field_id"] = "other"
    assert "has_recorded_operations" not in str(view(s))
    doc = build_field_view(
        snapshot(), tenant_id=TENANT, field_id=FIELD, evidence_ids=[], history=None
    )
    assert "has_recorded_operations" not in str(doc)


@pytest.mark.parametrize(
    "enabled,persisted,day,expected",
    [
        ("true", True, None, True),
        ("true", False, None, False),
        ("true", True, "2026-09-10", False),
        ("false", True, None, False),
        (None, True, None, False),
    ],
)
async def test_chat_attaches_view_only_when_enabled_and_after_owner_receipt(
    monkeypatch, enabled, persisted, day, expected
):
    monkeypatch.delenv("ADVISOR_FIELD_EVIDENCE_ENABLED", raising=False)
    if enabled:
        monkeypatch.setenv("ADVISOR_FIELD_EVIDENCE_ENABLED", enabled)
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=snapshot()))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: False)
    record = AsyncMock(return_value={"persisted": persisted})
    monkeypatch.setattr(runtime, "_record_ai_advice_event", record)
    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"annotations": [], "edges": []})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    answer = await runtime.build_evidence_response(
        AdvisorQuery(question="ما القياسات؟", field_id=FIELD, selected_imagery_date=day),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    assert ("field_evidence" in answer["annotations"]) is expected
    assert answer["generation_status"] == "not_attempted"
    # Neither the stored advice nor the answer cites the view: its id follows the age of the data.
    sent = record.await_args.kwargs["evidence_ids"]
    assert not any(item.startswith("field-view:") for item in [*sent, *answer["evidence_ids"]])


async def test_the_same_question_later_is_the_same_advice(monkeypatch):
    """ADR-0055: only the age of the water product moved, so the receipt must be found again."""
    from tests_v9.test_b6m4_structured_advisory import rehash

    first, later = snapshot(), snapshot()
    for state_, age in ((first, 60), (later, 120)):
        state_["water"] = {
            **state_["weather"],
            "schema_version": "canonical_water_state.v1",
            "age_seconds": age,
        }
        rehash(state_)
    monkeypatch.setenv("ADVISOR_FIELD_EVIDENCE_ENABLED", "true")
    assert view(first)["evidence_id"] != view(later)["evidence_id"]  # the digest does move
    monkeypatch.setattr(
        runtime, "_fetch_canonical_field_state", AsyncMock(side_effect=[first, later])
    )
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: False)
    record = AsyncMock(return_value={"persisted": True})
    monkeypatch.setattr(runtime, "_record_ai_advice_event", record)
    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"annotations": [], "edges": []})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    for _ in range(2):
        answer = await runtime.build_evidence_response(
            AdvisorQuery(question="ما القياسات؟", field_id=FIELD),
            endpoint_mode="chat",
            x_tenant_id=TENANT,
            save_agent_tool_audit=lambda _: None,
            save_pending_approval=lambda _: None,
        )
        assert "field_evidence" in answer["annotations"]
    one, two = (call.kwargs["evidence_ids"] for call in record.await_args_list)
    assert one == two


def test_catalog_mismatch_is_explicit(monkeypatch):
    from tests_v9.test_ai_rag_delta_p0 import _load

    platform = _load("services/sahool-platform/api/ai_provider_config.py", "adv_provider")
    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.setenv("AI_MODEL", "qwen3:14b")
    monkeypatch.setenv("AI_MODELS", "")
    assert ai_generation.resolve_generation() is None
    assert not platform.resolve_ai_provider().available
    assert (
        ai_generation.public_provider_snapshot()["configuration_issue"]
        == "local_model_outside_catalog"
    )
    # The setting .env.example documents, alone: refused by name, never swapped for the default.
    monkeypatch.delenv("AI_MODEL")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3:14b")
    assert ai_generation.resolve_generation() is None
    assert not platform.resolve_ai_provider().available
    monkeypatch.setenv("AI_MODEL", "qwen3:14b")
    monkeypatch.setenv("AI_MODELS", "qwen3:14b|Local")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://sahool-ollama:11434/v1/")
    gen = ai_generation.resolve_generation()
    assert gen.model == platform.resolve_ai_provider().model == "qwen3:14b"
    assert gen.endpoint == "http://sahool-ollama:11434/v1/chat/completions"
    monkeypatch.delenv("AI_MODEL")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "unlisted:1")
    assert ai_generation.resolve_generation() is None
    assert not platform.resolve_ai_provider().available
    assert (
        ai_generation.public_provider_snapshot()["configuration_issue"]
        == "local_model_outside_catalog"
    )


def test_overlay_pins_one_probed_generation_model_and_keeps_features_off():
    def read(name):
        return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))

    base = read("docker-compose.v9.yml")["services"]
    overlay = read("docker-compose.advisor-local.yml")["services"]
    chart = read("helm/sahool/values.yaml")["workloads"]
    job = overlay["sahool-ollama-generation"]["environment"]
    assert (
        job["OLLAMA_PROVISION_SCOPE"] == "generation"
        and ":?" in job["OLLAMA_REQUIRED_GENERATION_DIGEST"]
    )
    for service in ("sahool-platform", "sahool-ai-agronomist"):
        assert (
            base[service]["environment"]["AI_GENERATION_ENABLED"]
            == "${AI_GENERATION_ENABLED:-false}"
        )
        for key in ("AI_MODEL", "AI_MODELS", "LOCAL_LLM_MODEL"):
            assert overlay[service]["environment"][key] == job["OLLAMA_REQUIRED_GENERATION_MODEL"]
    for flag in (
        "FIELD_BOOTSTRAP_ENABLED",
        "FIELD_IMAGERY_RECOVERY_ENABLED",
        "ADVISOR_WEATHER_HISTORY_ENABLED",
    ):
        assert chart["sahool-platform"]["env"][flag] == "false"
        assert base["sahool-platform"]["environment"][flag] == "${" + flag + ":-false}"
    flag = "ADVISOR_FIELD_EVIDENCE_ENABLED"
    assert chart["sahool-ai-agronomist"]["env"][flag] == "false"
    assert base["sahool-ai-agronomist"]["environment"][flag] == "${" + flag + ":-false}"


def test_snapshot_clock_is_not_a_new_piece_of_evidence():
    from tests_v9.test_b6m4_structured_advisory import rehash

    s = snapshot()
    initial = view(s)
    s["as_of_time"] = "2026-09-16T00:00:01+00:00"
    rehash(s)
    assert view(s)["state_digest"] != initial["state_digest"]
    assert view(s)["evidence_id"] == initial["evidence_id"]
    s["weather"]["rain_mm"] = 2
    rehash(s)
    assert view(s)["evidence_id"] != initial["evidence_id"]
