"""Chat publishes only selections revalidated by the current field-state owner."""

from __future__ import annotations

import copy
import importlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.ai_generation import GenResult
from services.ai_agronomist.main import AdvisorQuery
from shared.ai.structured_advisory import digest, fact_catalog
from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT, document, rehash, state

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def owner(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    importlib.import_module("api.main")
    module = importlib.import_module("api.routers.internal_service")
    # W0-05: the tenant-assertion check has its own tests (test_internal_tenant_assertion_w0_05);
    # these tests exercise what happens after it accepted the caller's tenant.
    monkeypatch.setattr(module, "verify_platform_internal_tenant", lambda _request, tenant: tenant)
    return module


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "changed",
        "prose",
        "dose",
        "candidate",
        "not_persisted",
        "receipt_mismatch",
        "no_receipt_id",
        "nil_receipt",
        "numeric_receipt",
        "foreign_receipt",
    ],
)
async def test_chat_publication_requires_current_owner_facts_and_persisted_receipt(
    monkeypatch, case
):
    module = owner(monkeypatch)
    initial = state()
    current = copy.deepcopy(initial)
    doc = document(initial)
    if case == "changed":
        current["weather"]["rain_mm"] = 4
        rehash(current)
    if case == "dose":
        doc["claims"][0]["value"] = 500
    if case == "candidate":
        doc["candidate_ids"] = ["f" * 64]
    text = "أضف جرعة غير موثقة الآن" if case == "prose" else json.dumps(doc)
    reload_state = AsyncMock(return_value=current)
    monkeypatch.setattr(module, "_compose_canonical", reload_state)
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=initial))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    monkeypatch.setattr(runtime.ai_generation, "resolve_generation", lambda _: None)
    monkeypatch.setattr(
        runtime.policy_envelope, "gate_generation", lambda *a, **k: {"decision": "allowed"}
    )
    generate = AsyncMock(return_value=GenResult(text=text, model="fixture", provider="local"))
    monkeypatch.setattr(runtime.ai_generation, "generate", generate)
    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"annotations": [], "edges": []})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    receipts = []

    async def record(**kwargs):
        receipts.append(kwargs)
        result = {
            "persisted": case != "not_persisted",
            "status": "recorded",
            "receipt_id": "beef5325-5f2d-4632-8538-09214dd05db2",
            "entity_id": FIELD if case != "foreign_receipt" else "other-field",
        }
        result.update(
            reason="unverified-prose",
            soil_sampling_plans=[{"claims": ["unverified-prose"]}],
            deduplicated={"answer_ar": "unverified-prose"},
            http_status="unverified-prose",
        )
        if case == "no_receipt_id":
            result.pop("receipt_id")
        if case == "nil_receipt":
            result["receipt_id"] = "00000000-0000-0000-0000-000000000000"
        if case == "numeric_receipt":
            result["receipt_id"] = 12345678123456781234567812345678
        if "model_output" in kwargs:
            result["advisory_validation"] = await module._preview_advice_facts(
                object(), SimpleNamespace(**kwargs)
            )
            if case == "receipt_mismatch":
                result["advisory_validation"]["model_output_digest"] = digest("different answer")
        return result

    monkeypatch.setattr(runtime, "_record_ai_advice_event", record)
    result = await runtime.build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    assert "sahool.structured_advisory.v1" in generate.call_args.args[1]
    assert receipts
    if "model_output" in receipts[0]:
        assert "unverified-prose" not in json.dumps(result["audit_event"])
        if case == "valid":
            assert result["audit_event"]["receipt_id"] == "beef5325-5f2d-4632-8538-09214dd05db2"
    # AI-GENERATION-ATTRIBUTED-TO-SUPPRESSED-OUTPUT-01: المحاولةُ تُقاس دائماً؛ والنسبةُ
    # (ما ترسمه الواجهةُ «المزوّد · النموذج») للجواب الظاهر وحده.
    assert (result["generation_attempted_model"], result["generation_attempted_provider"]) == (
        "fixture",
        "local",
    )
    surfaced = case == "valid"
    assert result["generation_surfaced"] is surfaced
    assert (result["generation_model"], result["generation_provider"]) == (
        ("fixture", "local") if surfaced else (None, None)
    )
    if case == "valid":
        assert result["mode"] == "validated_field_facts"
        assert result["generation_status"] == "validated_structured_facts"
        assert "/weather/rain_mm: 0" in result["answer_ar"]
        assert result["advisory_validation"]["creates_decision"] is False
        assert result["guardrail_result"]["decision_validation"] == "not_requested"
        reload_state.assert_awaited_once()
        assert reload_state.call_args.kwargs == {"tenant_id": TENANT, "field_id": FIELD}
    else:
        assert result["mode"] == "evidence_only"
        assert text not in result["answer_ar"]
        assert result["generation_status"] != "validated_structured_facts"
        if case in {
            "not_persisted",
            "receipt_mismatch",
            "no_receipt_id",
            "foreign_receipt",
            "nil_receipt",
            "numeric_receipt",
        }:
            for receipt in (
                result["advisory_validation"],
                result["audit_event"]["advisory_validation"],
            ):
                assert receipt["status"] == "blocked"
                assert not {"answer_ar", "claims", "candidate_previews"}.intersection(receipt)


@pytest.mark.parametrize(
    "day,claim_path,expected",
    [
        ("2026-09-10", "/spectral/indices/ndvi", "missing"),
        ("2026-09-14", "/spectral/indices/ndvi", "no_field"),
        ("2026-09-14", "/spectral/indices/ndvi", "wrong_pack"),
        ("2026-09-14", "/spectral/indices/ndvi", "scene_without_measurement"),
        ("2026-09-14", "/spectral/indices/ndvi", "scene_without_measurement_disabled"),
        ("2026-09-14", "/spectral/indices/ndvi", "wrong_tenant"),
        ("2026-09-14", "/spectral/indices/ndvi", "bad_timestamp"),
        ("2026-09-14", "/spectral/indices/ndvi", "unavailable_timeline"),
        ("2026-09-12", "/spectral/indices/ndvi", "wrong_day"),
        ("2026-09-14", "/weather/rain_mm", "different_product"),
        ("2026-09-14", "/spectral/indices/ndvi", "verified"),
    ],
)
async def test_selected_scene_only_publishes_owner_measurements_for_that_day(
    monkeypatch, day, claim_path, expected
):
    """Contract-only eligible products exercise date selection independently of raster eligibility."""
    module = owner(monkeypatch)
    current = state()
    current["spectral"] = {
        "indices": {"ndvi": 0.73, "ndmi": 0.44},
        "quality_status": "validated",
        "operational_eligible": True,
        "limitations": [],
        "index_provenance": {
            "ndvi": {"acquisition_date": "2026-09-14"},
            "ndmi": {"acquisition_date": "2026-09-12"},
        },
    }
    if expected.startswith("scene_without_measurement"):
        current["spectral"]["index_provenance"]["ndvi"]["acquisition_date"] = "2026-09-11"
    current["availability"]["spectral"] = True
    rehash(current)
    current["ai_context_pack"] = {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "readiness": {"complete": True},
        "imagery_timeline": {
            "available": True,
            "per_indicator": {
                "ndvi": {
                    "available": True,
                    "dates": [{"acquisition_datetime": "2026-09-14T05:10:00Z"}],
                },
                "ndmi": {"available": True, "dates": ["2026-09-12"]},
            },
        },
    }
    if expected == "wrong_pack":
        current["ai_context_pack"]["field_id"] = "other-fixture"
    if expected == "wrong_tenant":
        current["ai_context_pack"]["tenant_id"] = "other-tenant"
    if expected == "unavailable_timeline":
        current["ai_context_pack"]["imagery_timeline"]["available"] = False
    if expected == "bad_timestamp":
        current["ai_context_pack"]["imagery_timeline"]["per_indicator"]["ndvi"]["dates"] = [
            "2026-09-14invalid"
        ]
    doc = document(current)
    doc["claims"] = [fact_catalog(current, field_id=FIELD)[claim_path]]
    generated = AsyncMock(
        return_value=GenResult(text=json.dumps(doc), model="fixture", provider="local")
    )
    monkeypatch.setattr(runtime.ai_generation, "generate", generated)
    monkeypatch.setattr(
        runtime, "_generation_allowed", lambda _: expected != "scene_without_measurement_disabled"
    )
    monkeypatch.setattr(
        runtime.policy_envelope, "gate_generation", lambda *a, **k: {"decision": "allowed"}
    )
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=current))
    monkeypatch.setattr(module, "_compose_canonical", AsyncMock(return_value=current))
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"annotations": []}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))

    recorded_ids = []

    async def record(**kwargs):
        recorded_ids.extend(kwargs["evidence_ids"])
        receipt = {
            "status": "recorded",
            "persisted": True,
            "receipt_id": "beef5325-5f2d-4632-8538-09214dd05db2",
            "entity_id": FIELD,
        }
        if "model_output" in kwargs:
            receipt["advisory_validation"] = await module._preview_advice_facts(
                object(), SimpleNamespace(**kwargs)
            )
        return receipt

    monkeypatch.setattr(runtime, "_record_ai_advice_event", record)
    result = await runtime.build_evidence_response(
        AdvisorQuery(
            field_id=None if expected == "no_field" else FIELD,
            question="ماذا تظهر صورة اليوم المختار؟",
            selected_imagery_date=day,
        ),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    if expected in {
        "missing",
        "no_field",
        "wrong_pack",
        "wrong_tenant",
        "bad_timestamp",
        "unavailable_timeline",
    }:
        assert "imagery_date_unverified" in result["advisory"]["evidence_missing"]
        assert result["advisory"]["requires_human_review"] is True
        generated.assert_not_awaited()
        assert result["harness"]["sees"]["raster_ready"] is False
    elif expected.startswith("scene_without_measurement"):
        assert result["selected_imagery_scene_verified"] is True
        assert result["confidence"] > 0.6
        assert result["rag_available"] is True
        assert "imagery_date_measurements_unavailable" in result["advisory"]["evidence_missing"]
        assert result["advisory"]["requires_human_review"] is True
        generated.assert_not_awaited()
    else:
        assert "imagery_date_unverified" not in result["advisory"]["evidence_missing"]
        assert f"field-memory:{FIELD}:imagery-date:{day}" in recorded_ids
        prompt = generated.await_args.args[1]
        assert day in prompt
        # A dated request sees only that day: no grounding context and no tool rounds.
        assert prompt.startswith(f"تاريخ التقاط المشهد المطلوب: {day}.")
        assert generated.await_args.kwargs["max_tool_rounds"] == 0
        assert "/weather/rain_mm" not in prompt
        assert ("/spectral/indices/ndvi" in prompt) == (day == "2026-09-14")
    assert result["generation_surfaced"] is (expected == "verified")
    if expected == "verified":
        assert result["advisory_validation"]["claims"][0]["path"] == "/spectral/indices/ndvi"


def raster_reply(day, mean, *, gate=True):
    """raster-service's own reply, recorded and compared with the live one in its test_clip_grid."""
    recorded = json.loads(
        (ROOT / "tests_v9/fixtures/raster_indicator_grid_reply.json").read_text(encoding="utf-8")
    )

    async def reply(field_id, *, index="ndvi", **_):
        body = json.loads(json.dumps(recorded))
        when = f"{day}T08:30:00Z"
        product = body["indicator_product"]
        stats = {"min": mean, "max": mean, "mean": mean}
        for layer in (body, product):
            layer.update(
                field_id=field_id, index=index, date=when, stats=stats, valid_pixel_ratio=0.75
            )
        product["provenance"].update(
            capture_datetime=when,
            acquisition_datetime=when,
            valid_pixel_pct=75.0,
            source_uri=f"file:///data/{index}.tif",
        )
        body["grid"] = [[mean, None], [mean, mean]]
        body["grid_stats"] = stats
        body["zones"][0]["mean"] = mean
        product["quality_gate_passed"] = gate
        return body

    return reply


async def scene_state(monkeypatch, day, mean, *, gate=True):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api import raster_service_client
    from api.canonical_spectral_state import resolve_canonical_spectral_state
    from core.canonical_field_state import compose_canonical_field_state

    monkeypatch.setattr(
        raster_service_client, "get_indicator_grid", raster_reply(day, mean, gate=gate)
    )
    spectral = await resolve_canonical_spectral_state(tenant_id=TENANT, field_id=FIELD)
    return compose_canonical_field_state(
        field_id=FIELD, season_id=None, as_of_time=f"{day}T08:00:00Z", spectral=spectral
    ).to_dict()


async def ask_about_scene(monkeypatch, current, day, *, persisted=True):
    """The whole answer with generation allowed, and the model that may have been called."""
    current["ai_context_pack"] = {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "readiness": {"complete": True},
        "imagery_timeline": {
            "available": True,
            "per_indicator": {"ndvi": {"available": True, "dates": [day]}},
        },
    }
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=current))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    monkeypatch.setattr(
        runtime.policy_envelope, "gate_generation", lambda *a, **k: {"decision": "allowed"}
    )
    generated = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime.ai_generation, "generate", generated)
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"annotations": []}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    receipt = {
        "status": "recorded",
        "persisted": persisted,
        "receipt_id": "beef5325-5f2d-4632-8538-09214dd05db2",
        "entity_id": FIELD,
    }
    monkeypatch.setattr(runtime, "_record_ai_advice_event", AsyncMock(return_value=receipt))
    result = await runtime.build_evidence_response(
        AdvisorQuery(field_id=FIELD, question="ماذا تظهر الصورة؟", selected_imagery_date=day),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    assert result["selected_imagery_scene_verified"] is True
    return result, generated


async def test_matching_scene_is_told_while_its_owner_withholds_water_stress(monkeypatch):
    day = "2026-09-14"
    current = await scene_state(monkeypatch, day, 0.73)
    assert current["spectral"]["indices"]["ndvi"] == 0.73
    assert "ndmi_msi_temporal_compatibility_not_verified" in current["spectral"]["limitations"]
    facts = fact_catalog(current, field_id=FIELD)
    assert facts["/spectral/indices/ndvi"]["value"] == 0.73
    assert not [path for path in facts if "water_stress" in path]
    result, generated = await ask_about_scene(monkeypatch, current, day)
    assert result["selected_imagery_measurements_available"] is True
    assert "imagery_date_measurements_unavailable" not in result["advisory"]["evidence_missing"]
    assert "0.73" in result["answer_ar"] and "لتأكيد إجهاد مائي أو نفيه" in result["answer_ar"]
    # The model writes a number without its day or that sentence, so it is not asked for one.
    generated.assert_not_awaited()
    assert result["generation_status"] == "answered_by_measurement"
    limits = result["advisory"]["limitations"]
    assert "answered_by_measurement_evidence_only" in limits
    assert "generation_disabled_evidence_only" not in limits


async def test_a_scene_whose_quality_gate_failed_says_its_measurements_are_missing(monkeypatch):
    day = "2026-09-14"
    current = await scene_state(monkeypatch, day, 0.73, gate=False)
    result, generated = await ask_about_scene(monkeypatch, current, day)
    generated.assert_not_awaited()
    assert result["selected_imagery_measurements_available"] is False
    assert result["generation_status"] == "insufficient_dated_evidence"
    assert "imagery_date_measurements_unavailable" in result["advisory"]["limitations"]
    assert "0.73" not in result["answer_ar"]


@pytest.mark.parametrize("image", [["x"], "x", 7, None])
def test_an_image_product_that_is_no_record_publishes_nothing(monkeypatch, image):
    from shared.ai import structured_advisory

    monkeypatch.setattr(structured_advisory, "fact_catalog", lambda *a, **k: {"/water/x": {}})
    assert structured_advisory.publishable_catalog({"spectral": image}, field_id=FIELD) == {
        "/water/x": {}
    }


async def test_owner_rejects_cross_tenant_field_before_validation_or_event(monkeypatch):
    module = owner(monkeypatch)

    @asynccontextmanager
    async def connection(_):
        yield object()

    monkeypatch.setattr(module.platform_runtime, "tenant_connection", connection)
    monkeypatch.setattr(
        module.platform_runtime,
        "_assert_field_in_tenant",
        AsyncMock(side_effect=HTTPException(404)),
    )
    preview = AsyncMock()
    emit = AsyncMock()
    monkeypatch.setattr(module, "_preview_advice_facts", preview)
    monkeypatch.setattr(module.platform_runtime, "_emit_domain_event", emit)
    req = module.api_models.InternalAIAdviceEventRequest(
        tenant_id=TENANT,
        field_id=FIELD,
        question="قياسات",
        model_output=json.dumps(document(state())),
    )
    with pytest.raises(HTTPException) as exc:
        await module.internal_ai_advice_event(
            req, request=Request({"type": "http", "method": "POST", "headers": []})
        )
    assert exc.value.status_code == 404
    preview.assert_not_awaited()
    emit.assert_not_awaited()


class _ReceiptConn:
    """Answers the ADR-0055 receipt lookup: nothing before the emit, the event after it."""

    def __init__(self, emitted):
        self.emitted = emitted

    async def execute(self, *_args):
        return None

    async def fetchrow(self, *_args):
        if not self.emitted.await_count:
            return None
        return {
            "event_id": "00000000-0000-0000-0000-0000000000e1",
            "advisory_validation": self.emitted.call_args.args[-1]["advisory_validation"],
        }


async def test_owner_records_only_validated_receipt_not_raw_model_prose(monkeypatch):
    module = owner(monkeypatch)
    emit = AsyncMock(return_value=True)

    @asynccontextmanager
    async def connection(_):
        yield _ReceiptConn(emit)

    monkeypatch.setattr(module.platform_runtime, "tenant_connection", connection)
    monkeypatch.setattr(module.platform_runtime, "_assert_field_in_tenant", AsyncMock())
    monkeypatch.setattr(module, "_compose_canonical", AsyncMock(return_value=state()))
    monkeypatch.setattr(module.platform_runtime, "_emit_domain_event", emit)
    text = json.dumps(document(state()))
    ids = [f"kg:{i}" for i in range(20)] + [
        f"field-memory:{FIELD}:imagery:2",
        f"field-memory:{FIELD}:weather:5",
    ]
    req = module.api_models.InternalAIAdviceEventRequest(
        tenant_id=TENANT, field_id=FIELD, question="قياسات", model_output=text, evidence_ids=ids
    )
    result = await module.internal_ai_advice_event(
        req, request=Request({"type": "http", "method": "POST", "headers": []})
    )
    assert result["persisted"] is True
    assert result["receipt_id"] == "00000000-0000-0000-0000-0000000000e1"
    assert result["advisory_validation"]["status"] == "verified"
    payload = emit.call_args.args[-1]
    assert payload["evidence_ids"] == ids
    assert payload["advisory_validation"] == result["advisory_validation"]
    assert "model_output" not in payload
    assert result["advisory_validation"]["executes_action"] is False


async def test_a_failed_attempt_is_measured_not_attributed(monkeypatch):
    """AI-GENERATION-ATTRIBUTED-TO-SUPPRESSED-OUTPUT-01 (مراجعةٌ مستقلّة): مزوّدٌ فشل يبقى مُسمّى
    في ``generation_attempted_*`` — وإلّا وُسِم الجوابُ «لا نموذج مُفعَّل» وقد حُووِل فعلاً."""
    from services.ai_agronomist.ai_generation import GenConfig

    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=state()))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    cfg = GenConfig(
        provider="vllm", endpoint="http://x", headers={}, model="jais", wire_format="openai_chat"
    )
    monkeypatch.setattr(runtime.ai_generation, "resolve_generation", lambda _: cfg)
    monkeypatch.setattr(
        runtime.policy_envelope, "gate_generation", lambda *a, **k: {"decision": "allowed"}
    )
    monkeypatch.setattr(runtime.ai_generation, "generate", AsyncMock(return_value=None))
    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"annotations": [], "edges": []})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(
        runtime, "_record_ai_advice_event", AsyncMock(return_value={"persisted": True})
    )
    result = await runtime.build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    assert result["generation_status"] == "attempted_failed"
    assert (result["generation_attempted_provider"], result["generation_attempted_model"]) == (
        "vllm",
        "jais",
    )
    assert (result["generation_provider"], result["generation_model"]) == (None, None)


def test_owner_accepts_full_evidence_budget_and_rejects_oversize_before_event(monkeypatch):
    cls = owner(monkeypatch).api_models.InternalAIAdviceEventRequest
    ids = [f"fixture:{n}" for n in range(30)]
    assert cls(tenant_id=TENANT, question="q", evidence_ids=ids).evidence_ids == ids
    with pytest.raises(ValidationError):
        cls(tenant_id=TENANT, question="q", evidence_ids=[*ids, "one-too-many"])


@pytest.mark.parametrize("value", ["not-a-day", "2026-02-31", "20260914", "2026-09-14T00:00:00Z"])
def test_selected_scene_request_requires_a_calendar_day(value):
    with pytest.raises(ValidationError):
        AdvisorQuery(field_id=FIELD, question="q", selected_imagery_date=value)


@pytest.mark.parametrize("persisted", [False, True])
async def test_measurement_receipt_status(monkeypatch, persisted):
    day = "2026-09-14"
    current = state()
    current["spectral"] = {
        "indices": {"ndvi": 0.73},
        "quality_status": "validated",
        "operational_eligible": True,
        "limitations": ["spectral_water_confirmation_unavailable"],
        "index_provenance": {"ndvi": {"acquisition_date": day}},
    }
    current["availability"]["spectral"] = True
    rehash(current)
    result, generated = await ask_about_scene(monkeypatch, current, day, persisted=persisted)
    generated.assert_not_awaited()
    limits = result["advisory"]["limitations"]
    assert ("0.73" in result["answer_ar"]) is persisted
    assert ("answered_by_measurement_evidence_only" in limits) is persisted
    assert ("measurement_receipt_unconfirmed" in limits) is not persisted
    expected = "answered_by_measurement" if persisted else "measurement_receipt_unconfirmed"
    assert result["generation_status"] == expected
    assert result["guardrail_result"]["generation_status"] == expected
