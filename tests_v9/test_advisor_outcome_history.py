"""Public field history must be traceable to the reconciled result owner."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist import main
from services.ai_agronomist.test_ai_outcome_loop import _outcomes, _pack
from tests_v9.test_b6m4_structured_advisory import FIELD, OTHER, TENANT, rehash, state

pytestmark = pytest.mark.unit


def _memory(s=2, f=1, u=1):
    block = _outcomes(s, f, u, round(s / (s + f), 3) if s + f else None)
    block["evidence_fingerprint"] = "a" * 16 if s else "b" * 16
    block["summary"].update(
        sample_count=s + f + u, unique_decisions=s + f + u, evaluated_count=s + f, success_count=s
    )
    return {**_pack(block), "field_id": FIELD, "tenant_id": TENANT}


def _history(pack):
    return runtime._outcome_history(pack, TENANT, FIELD, runtime._field_memory_evidence_ids(pack))


def test_history_is_part_of_chat_and_the_audited_evidence_answer(monkeypatch):
    import hashlib

    def transport(request):
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"annotations": []})
        if request.url.path == "/v1/edges":
            return httpx.Response(200, json={"edges": []})
        raise AssertionError(request.url.path)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw)
    )
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    audit = AsyncMock(return_value={"status": "recorded", "persisted": True})
    monkeypatch.setattr(runtime, "_record_ai_advice_event", audit)
    answers = []
    for s, f in ((3, 0), (0, 3)):
        stable = state()
        stable["weather"].pop("confidence")
        rehash(stable)
        stable["ai_context_pack"] = _memory(s, f, 0)
        monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=stable))
        response = TestClient(main.app).post(
            "/v1/chat",
            json={"field_id": FIELD, "question": "هل نجحت التوصيات السابقة؟"},
            headers={"X-Tenant-Id": TENANT},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "evidence_only" and body["advisory"]["requires_human_review"]
        text = body["answer_ar"]
        assert text == body["message"] and f"نجحت {s} وفشلت {f}" in text
        assert "لا يثبت" in text
        history = body["field_outcome_history"]
        assert history["evidence_id"] in body["evidence_ids"]
        assert history["success"] == s and history["failure"] == f
        assert audit.await_args.kwargs["answer_digest"] == hashlib.sha256(text.encode()).hexdigest()
        answers.append(text)
    assert answers[0] != answers[1]


def test_unknown_is_separate_and_raw_duplicates_do_not_inflate_decided_count():
    pack = _memory(0, 0, 3)
    block = pack["outcomes_context"]
    block["total"] = block["summary"]["sample_count"] = 5
    info = _history(pack)
    assert info["unknown"] == 3 and info["evaluated"] == 0 and info["success"] == 0
    assert "success_rate" not in info and info["causal_claim_permitted"] is False


@pytest.mark.parametrize(
    "kind",
    [
        "wrong_tenant",
        "wrong_field",
        "missing_source",
        "no_fingerprint",
        "foreign_block",
        "unavailable",
        "wrong_total",
        "more_results_than_records",
        "negative",
        "not_int",
        "contradiction",
        "no_sample_count",
        "excess_distinct",
        "rate_mismatch",
        "rate_missing",
        "truncated",
        "missing",
    ],
)
def test_unbound_inconsistent_or_untraceable_history_is_withheld(kind):
    pack = _memory()
    block = pack["outcomes_context"]
    if kind == "wrong_tenant":
        pack["tenant_id"] = OTHER
    elif kind == "wrong_field":
        pack["field_id"] = "other"
    elif kind == "foreign_block":
        block["field_id"] = "other"
    elif kind == "missing_source":
        del block["source_authority"]
    elif kind == "no_fingerprint":
        del block["evidence_fingerprint"]
    elif kind == "unavailable":
        block["available"] = False
    elif kind == "wrong_total":
        block["total"] = 1
    elif kind == "more_results_than_records":
        block["total"] = block["summary"]["sample_count"] = 1
    elif kind == "negative":
        block["summary"]["by_kind"]["unknown"] = -1
    elif kind == "not_int":
        block["summary"]["by_kind"]["failure"] = True
    elif kind == "contradiction":
        block["summary"]["evaluated_count"] = 1
    elif kind == "no_sample_count":
        del block["summary"]["sample_count"]
    elif kind == "excess_distinct":
        block["summary"]["unique_decisions"] = 5
    elif kind == "rate_mismatch":
        block["summary"]["success_rate"] = 1.0
    elif kind == "rate_missing":
        del block["summary"]["success_rate"]
    elif kind == "truncated":
        assert runtime._outcome_history(pack, TENANT, FIELD, []) is None
        return
    elif kind == "missing":
        del pack["outcomes_context"]
    assert _history(pack) is None


@pytest.mark.parametrize(
    "kind", ["foreign", "foreign_summary", "unavailable_with_data", "malformed", "no_field"]
)
def test_unbound_outcomes_never_reach_the_model_or_public_annotations(monkeypatch, kind):
    def transport(request):
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"annotations": []})
        if request.url.path == "/v1/edges":
            return httpx.Response(200, json={"edges": []})
        raise AssertionError(request.url.path)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw)
    )
    monkeypatch.setenv("AI_GENERATION_ENABLED", "true")
    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.setattr(
        runtime, "_record_ai_advice_event", AsyncMock(return_value={"persisted": True})
    )
    generate = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime.ai_generation, "generate", generate)
    stable = state()
    pack = _memory(17, 0, 0)
    pack["ai_policy_envelope"] = {
        "version": "v52",
        "policy_mode": "local_only",
        "allowed_tools": [],
        "external_llm_allowed": False,
        "ai_generation_allowed": True,
    }
    if kind == "foreign":
        pack["outcomes_context"]["tenant_id"] = OTHER
    elif kind == "foreign_summary":
        pack["outcomes_context"]["summary"]["field_id"] = OTHER
    elif kind == "unavailable_with_data":
        pack["outcomes_context"]["available"] = False
    elif kind == "malformed":
        pack["outcomes_context"] = ["نجحت 17"]
    else:
        del pack["field_id"]
    original = pack["outcomes_context"]
    stable["ai_context_pack"] = pack
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=stable))
    response = TestClient(main.app).post(
        "/v1/chat",
        json={"field_id": FIELD, "question": "هل نجحت التوصيات السابقة؟"},
        headers={"X-Tenant-Id": TENANT},
    )
    assert response.status_code == 200
    body = response.json()
    assert "field_outcome_history" not in body
    assert "نجحت 17" not in body["answer_ar"]
    assert not any(":outcomes:" in i for i in body["evidence_ids"])
    assert "نجحت 17" not in generate.await_args.args[1]
    recorded = body["annotations"]["canonical_field_state"]["ai_context_pack"]["outcomes_context"]
    assert recorded["available"] is False and "summary" not in recorded
    assert pack["outcomes_context"] is original
    if isinstance(original, dict):
        assert original["summary"]["success_count"] == 17


def _ask(monkeypatch, pack):
    def transport(request):
        key = {"/v1/search": "annotations", "/v1/edges": "edges"}[request.url.path]
        return httpx.Response(200, json={key: []})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw)
    )
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    monkeypatch.setattr(
        runtime, "_record_ai_advice_event", AsyncMock(return_value={"persisted": True})
    )
    stable = state()
    stable["ai_context_pack"] = pack
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=stable))
    response = TestClient(main.app).post(
        "/v1/chat",
        json={"field_id": FIELD, "question": "هل نجحت التوصيات السابقة؟"},
        headers={"X-Tenant-Id": TENANT},
    )
    assert response.status_code == 200
    return response.json()


def test_a_field_without_results_is_told_there_are_none_not_that_reading_failed(monkeypatch):
    body = _ask(monkeypatch, _memory(0, 0, 0))
    assert "لا توجد نتائج مسجّلة" in body["answer_ar"] and "تعذّر التحقّق من" not in body["answer_ar"]
    assert "field_outcome_history" not in body
    block = body["annotations"]["canonical_field_state"]["ai_context_pack"]["outcomes_context"]
    assert block["available"] is True


@pytest.mark.parametrize(
    "kind", ["foreign", "other_field", "nonzero", "no_owner", "offline", "missing_rate"]
)
def test_an_empty_history_is_only_the_owners_own_empty_answer(monkeypatch, kind):
    pack = _memory(0, 0, 0)
    block = pack["outcomes_context"]
    if kind == "foreign":
        block["tenant_id"] = OTHER
    elif kind == "other_field":
        pack["field_id"] = "other"
    elif kind == "nonzero":
        block["summary"]["by_kind"]["failure"] = 2
    elif kind == "no_owner":
        del block["source_authority"]
    elif kind == "missing_rate":
        del block["summary"]["success_rate"]
    else:
        pack["outcomes_context"] = {"available": False, "total": 0, "unavailable_reason": "x"}
    answer = _ask(monkeypatch, pack)["answer_ar"]
    assert "تعذّر التحقّق من" in answer and "لا توجد نتائج مسجّلة" not in answer


def test_the_platforms_own_packing_of_the_owners_answer_is_accepted(monkeypatch):
    """The owner's reconciler and the platform's packer, not a hand-made block."""
    import asyncio
    import importlib.util
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "services/sahool-platform"))
    spec = importlib.util.spec_from_file_location(
        "outcome_reconcile_owner", root / "services/decision-service/outcome_reconcile.py"
    )
    owner = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, owner)
    spec.loader.exec_module(owner)
    from api import decision_service_client, field_context

    def packed(rows):
        recon = {**owner.reconcile_outcomes(rows, []), "source": "store"}
        reply = {"tenant_id": TENANT, "field_id": FIELD, "outcome_reconciliation": recon}
        monkeypatch.setattr(
            decision_service_client, "decision_get_json", AsyncMock(return_value=reply)
        )
        block, _ = asyncio.run(field_context._optional_outcomes(FIELD, TENANT))
        return {"field_id": FIELD, "tenant_id": TENANT, "outcomes_context": block}

    rows = [
        {"decision_id": "d1", "success": True},
        {"decision_id": "d1", "success": True},
        {"decision_id": "d2", "success": False},
        {"decision_id": "d3", "success": None},
    ]
    seen = _history(packed(rows))
    assert (seen["success"], seen["failure"], seen["unknown"]) == (1, 1, 1)
    assert _history(packed([])) is None
    assert runtime._no_outcomes_recorded(packed([]), TENANT, FIELD)


def test_undecided_results_are_counted_as_undecided_and_never_as_zero_successes(monkeypatch):
    answer = _ask(monkeypatch, _memory(0, 0, 3))["answer_ar"]
    assert "لا توجد نتائج محسومة بعد" in answer and "غير المحسومة 3" in answer
    assert "نجحت 0" not in answer


def test_the_owners_own_reason_for_an_unavailable_history_is_kept(monkeypatch):
    pack = _memory()
    pack["outcomes_context"] = {
        "available": False,
        "total": 0,
        "unavailable_reason": "outcome_owner_timeout",
    }
    body = _ask(monkeypatch, pack)
    block = body["annotations"]["canonical_field_state"]["ai_context_pack"]["outcomes_context"]
    assert block["unavailable_reason"] == "outcome_owner_timeout"


@pytest.mark.parametrize(
    "change", ["success_count", "rate_without_results", "fingerprint", "truthy"]
)
def test_a_history_that_contradicts_itself_is_withheld(change):
    pack = _memory(0, 0, 3) if change == "rate_without_results" else _memory()
    block = pack["outcomes_context"]
    if change == "success_count":
        block["summary"]["success_count"] = 1
    elif change == "rate_without_results":
        block["summary"]["success_rate"] = 0.5
    elif change == "fingerprint":
        block["evidence_fingerprint"] = "not a digest!"
    else:
        block["available"] = "yes"
    assert _history(pack) is None


@pytest.mark.parametrize("change", ["tenant", "available"])
def test_an_empty_history_of_another_tenant_or_unread_is_not_none_recorded(change):
    pack = _memory(0, 0, 0)
    assert runtime._no_outcomes_recorded(pack, TENANT, FIELD)
    if change == "tenant":
        pack["tenant_id"] = OTHER
    else:
        pack["outcomes_context"]["available"] = False
    assert not runtime._no_outcomes_recorded(pack, TENANT, FIELD)


async def _built(monkeypatch, mode="chat", **query):
    from services.ai_agronomist.main import AdvisorQuery

    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"annotations": [], "edges": []})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    stable = state()
    stable["ai_context_pack"] = _memory(3, 1, 2)
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=stable))
    return stable, lambda: runtime.build_evidence_response(
        AdvisorQuery(question="قياسات الحقل", field_id=FIELD, **query),
        endpoint_mode=mode,
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )


@pytest.mark.parametrize("mode", ["chat", "query", "explain", "recommend", "dated", "voice"])
async def test_only_an_ordinary_chat_answer_states_the_history(monkeypatch, mode):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    monkeypatch.setattr(
        runtime, "_record_ai_advice_event", AsyncMock(return_value={"persisted": True})
    )
    query = {}
    if mode == "dated":
        query = {"selected_imagery_date": "2026-09-14"}
    elif mode == "voice":
        monkeypatch.setattr(runtime, "_require_voice_policy", lambda *_: None)
        query = {"voice_read_only": True}
    _, build = await _built(monkeypatch, "chat" if query else mode, **query)
    result = await build()
    told = mode == "chat"
    assert ("بحسب سجلّ توصيات الحقل" in result["answer_ar"]) is told, result["answer_ar"]
    assert ("field_outcome_history" in result) is told


async def test_a_validated_model_answer_replaces_the_history_instead_of_repeating_it(monkeypatch):
    import json
    from types import SimpleNamespace

    from tests_v9.test_b6m4_structured_advisory import document
    from tests_v9.test_v25_advisory_publication import GenResult, owner

    module = owner(monkeypatch)
    stable, build = await _built(monkeypatch)
    monkeypatch.setattr(module, "_compose_canonical", AsyncMock(return_value=stable))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    monkeypatch.setattr(runtime.ai_generation, "resolve_generation", lambda _: None)
    monkeypatch.setattr(
        runtime.policy_envelope, "gate_generation", lambda *a, **k: {"decision": "allowed"}
    )
    text = json.dumps(document(stable))
    answer = GenResult(text=text, model="fixture", provider="local")
    monkeypatch.setattr(runtime.ai_generation, "generate", AsyncMock(return_value=answer))

    async def record(**kwargs):
        checked = {}
        if "model_output" in kwargs:
            checked["advisory_validation"] = await module._preview_advice_facts(
                object(), SimpleNamespace(**kwargs)
            )
        return {
            "persisted": True,
            "status": "recorded",
            "receipt_id": "beef5325-5f2d-4632-8538-09214dd05db2",
            **checked,
        }

    monkeypatch.setattr(runtime, "_record_ai_advice_event", record)
    result = await build()
    assert result["generation_surfaced"] is True and result["mode"] == "validated_field_facts"
    assert "field_outcome_history" not in result
    assert "بحسب سجلّ توصيات الحقل" not in result["answer_ar"]
