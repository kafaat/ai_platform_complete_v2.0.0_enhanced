"""ADR-0055 Decision Integrity: advice enters a governed decision only with a verified receipt.

Unit level (the live owner lookup is in ``test_decision_advice_receipt_live_pg.py``):

* the platform's decision client resolves a cited receipt at the owner before decision-service
  is called, replaces any client-supplied stamp, fails closed when the owner cannot answer, and
  leaves decisions that do not cite advice untouched;
* an unkeyed advisor request reads the owner's read-only projection, may write audit records,
  and cannot create a pending approval;
* general chat still answers when the advice event cannot be persisted.
"""

from __future__ import annotations

import asyncio
import importlib
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from services.ai_agronomist import advisor_request, main
from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.advisor_request import AdvisorQuery
from shared.ai import advice_audit_receipt as contract

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
TENANT = "00000000-0000-0000-0000-00000000a055"
FIELD = "field-a055"
RECEIPT = "6f1f8f0e-5d0a-4c55-9d55-0000000a0055"


def _stamp(**overrides):
    return {
        **contract.stamp(
            event_id=RECEIPT,
            tenant_id=TENANT,
            field_id=FIELD,
            payload_hash="b" * 64,
            occurred_at="2026-12-23T10:00:00+00:00",
            advisory_validation_status=None,
        ),
        **overrides,
    }


# ── shared contract ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "created_by", "cited", "receipt"),
    [
        ({"mm": 1}, None, False, None),
        ({"mm": 1}, "user-1", False, None),
        ({"advice_receipt_id": RECEIPT}, None, True, RECEIPT),
        ({"decision_provenance": {"producer_id": "ai_agronomist"}}, None, True, None),
        ({"decision_provenance": {"evidence_refs": [f"ai_advice:{RECEIPT}"]}}, None, True, RECEIPT),
        ({}, "service:ai_agronomist", True, None),
        ({"advice_audit_receipt": _stamp()}, None, True, RECEIPT),
    ],
)
def test_advice_citation_is_declared_not_guessed(value, created_by, cited, receipt):
    citation = contract.advice_citation(value, created_by=created_by)
    assert (citation.cited, citation.receipt_id) == (cited, receipt)


def test_two_different_receipts_are_refused():
    value = {
        "advice_receipt_id": RECEIPT,
        "decision_provenance": {
            "evidence_refs": ["ai_advice:7f1f8f0e-5d0a-4c55-9d55-0000000a0055"]
        },
    }
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.advice_citation(value)
    assert refused.value.detail() == {"code": contract.UNVERIFIED, "reason": "ambiguous_receipt"}


def test_stamp_is_deterministic_so_a_retried_decision_keeps_its_digest():
    assert _stamp() == _stamp()
    assert set(_stamp()) == {
        "schema",
        "verified_by",
        "event_type",
        "event_id",
        "tenant_id",
        "field_id",
        "payload_hash",
        "occurred_at",
        "advisory_validation_status",
    }


# ── platform decision client: the owner resolves the receipt ───────────────────────────────


@pytest.fixture
def platform(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    importlib.import_module("api.main")
    internal = importlib.import_module("api.routers.internal_service")
    client = importlib.import_module("api.decision_service_client")
    posted = []
    opened = []

    async def post(path, payload, **kwargs):
        posted.append((path, payload, kwargs))
        return {"accepted": True}

    @asynccontextmanager
    async def connection(actor):
        opened.append(actor)
        yield "owner-connection"

    monkeypatch.setattr(client, "decision_post_json", post)
    monkeypatch.setattr(internal.platform_runtime, "tenant_connection", connection)
    return internal, client, posted, opened


async def test_platform_forwards_non_advice_decisions_without_an_owner_lookup(platform):
    _, client, posted, opened = platform
    payload = {"field_id": FIELD, "decision_value": {"mm": 4}, "created_by": "user-1"}
    await client.record_decision(payload, tenant_id=TENANT)
    assert posted == [("/v1/decisions/record", payload, {"tenant_id": TENANT})]
    assert opened == []


async def test_platform_stamps_the_owner_receipt_and_replaces_a_client_stamp(platform, monkeypatch):
    internal, client, posted, opened = platform
    lookups = []

    async def verify(conn, **scope):
        lookups.append((conn, scope))
        return _stamp()

    monkeypatch.setattr(internal, "verify_advice_receipt", verify)
    forged = _stamp(payload_hash="f" * 64, tenant_id="00000000-0000-0000-0000-00000000b055")
    payload = {
        "field_id": FIELD,
        "decision_value": {"mm": 4, "advice_receipt_id": RECEIPT, "advice_audit_receipt": forged},
    }
    await client.record_decision(payload, tenant_id=TENANT)
    ((_, sent, _),) = posted
    assert sent["decision_value"]["advice_audit_receipt"] == _stamp()
    assert lookups == [
        ("owner-connection", {"tenant_id": TENANT, "field_id": FIELD, "receipt_id": RECEIPT})
    ]
    assert str(opened[0].tenant_id) == TENANT


@pytest.mark.parametrize("reason", ["receipt_not_persisted", "field_mismatch"])
async def test_platform_refuses_an_unverified_receipt_before_decision_service(
    platform, monkeypatch, reason
):
    internal, client, posted, _ = platform

    async def verify(conn, **scope):
        raise contract.AdviceReceiptRefused(contract.UNVERIFIED, reason)

    monkeypatch.setattr(internal, "verify_advice_receipt", verify)
    payload = {"field_id": FIELD, "decision_value": {"advice_receipt_id": RECEIPT}}
    with pytest.raises(HTTPException) as refused:
        await client.record_decision(payload, tenant_id=TENANT)
    assert refused.value.status_code == 422
    assert refused.value.detail == {"code": contract.UNVERIFIED, "reason": reason}
    assert posted == []


async def test_platform_refuses_advice_without_a_receipt_and_without_a_lookup(platform):
    _, client, posted, opened = platform
    payload = {
        "field_id": FIELD,
        "decision_value": {"mm": 1},
        "provenance": {"producer_id": "ai_agronomist", "model_or_rule_version": "1"},
    }
    with pytest.raises(HTTPException) as refused:
        await client.record_decision(payload, tenant_id=TENANT)
    assert refused.value.detail == {"code": contract.REQUIRED, "reason": "receipt_id_missing"}
    assert posted == [] and opened == []


async def test_owner_outage_fails_closed(platform, monkeypatch):
    internal, client, posted, _ = platform

    @asynccontextmanager
    async def down(_actor):
        raise OSError("database unavailable")
        yield

    monkeypatch.setattr(internal.platform_runtime, "tenant_connection", down)
    payload = {"field_id": FIELD, "decision_value": {"advice_receipt_id": RECEIPT}}
    with pytest.raises(HTTPException) as refused:
        await client.record_decision(payload, tenant_id=TENANT)
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == contract.UNAVAILABLE
    assert posted == []


async def test_platform_gates_dispatch_commands_that_cite_advice(platform, monkeypatch):
    internal, client, posted, _ = platform

    async def verify(conn, **scope):
        return _stamp()

    monkeypatch.setattr(internal, "verify_advice_receipt", verify)
    await client.record_dispatch_decision(
        {
            "recommendation_id": "r",
            "action_type": "irrigation",
            "field_id": FIELD,
            "command": {"advice_receipt_id": RECEIPT},
        },
        tenant_id=TENANT,
    )
    await client.record_dispatch_decision(
        {"recommendation_id": "r", "action_type": "irrigation", "command": None},
        tenant_id=TENANT,
    )
    assert posted[0][1]["command"]["advice_audit_receipt"] == _stamp()
    assert posted[1][1]["command"] is None


# ── advisor: unkeyed requests ───────────────────────────────────────────────────────────────


async def test_unkeyed_request_runs_behind_a_gate_that_refuses_pending_approvals():
    gates = []

    async def run(gate):
        gates.append(gate)
        return {"status": "ok"}

    await advisor_request.run_advisor_request(
        AdvisorQuery(question="q"),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        x_agent_token=None,
        gateway_user_id=None,
        actor_headers={},
        replay_keys=None,
        store=None,
        run_advisor=run,
    )
    (gate,) = gates
    assert gate is not None
    gate()  # The advice event may be sent: the owner deduplicates it.
    saved = []
    gate.save(saved.append, {"tool": "read", "outcome": "called"})
    with pytest.raises(advisor_request.AdvisorApprovalRequiresIdempotencyKey):
        gate.save(saved.append, {"id": "a1", "tool_call_id": "c1", "status": "pending"})
    assert saved == [{"tool": "read", "outcome": "called"}]


_FIELD_STATE = {
    "projection_mode": "read_only",
    "canonical_field_state": {"schema_version": "canonical_field_state.v1", "field_id": FIELD},
    "ai_context_pack": {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "ai_policy_envelope": {
            "contract": "sahool.ai_policy_envelope",
            "contract_version": 2,
            "version": "v52",
            "tenant_id": TENANT,
            "policy_mode": "local_only",
            "allowed_tools": [],
            "external_llm_allowed": False,
            "external_tts_allowed": False,
            "ai_generation_allowed": False,
        },
    },
}


@pytest.fixture
def owner_http(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "receipt-gate-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "k" * 32)
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
    monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", None)

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )

    return install


def _unkeyed_chat():
    return main._build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        replay_keys=None,
    )


async def test_unkeyed_request_asks_the_owner_for_the_read_only_projection(owner_http):
    seen = []

    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            seen.append(dict(request.url.params))
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            return httpx.Response(200, json={"persisted": True, "receipt_id": RECEIPT})
        return httpx.Response(200, json={"annotations": [], "edges": []})

    owner_http(handler)
    result = await asyncio.wait_for(_unkeyed_chat(), timeout=10)
    assert seen and seen[0]["projection_read_only"] == "true"
    assert result["audit_event"]["status"] == "recorded"
    assert result["audit_event"]["receipt_id"] == RECEIPT


@pytest.mark.parametrize(
    ("code", "body", "status"),
    [(503, {}, "failed"), (200, {"persisted": False}, "not_persisted"), (502, {}, "unconfirmed")],
)
async def test_general_chat_answers_when_the_audit_event_is_not_persisted(
    owner_http, code, body, status
):
    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            return httpx.Response(code, json=body)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    owner_http(handler)
    result = await asyncio.wait_for(_unkeyed_chat(), timeout=10)
    assert result["status"] == "ok" and result["answer_ar"]
    assert result["audit_event"]["status"] == status
    assert "receipt_id" not in result["audit_event"] or not result["audit_event"]["receipt_id"]


# ── owner route: receipt id in the reply, one event per advice ──────────────────────────────


def test_advice_fingerprint_separates_callers_and_outputs(platform):
    internal, _, _, _ = platform
    req = internal.api_models.InternalAIAdviceEventRequest(
        tenant_id=TENANT, field_id=FIELD, question="q", evidence_ids=["kg:1"]
    )
    same = internal.advice_fingerprint(req, actor_id="u1")
    assert same == internal.advice_fingerprint(req.model_copy(), actor_id="u1")
    assert same != internal.advice_fingerprint(req, actor_id="u2")
    assert same != internal.advice_fingerprint(
        req.model_copy(update={"model_output": "{}"}), actor_id="u1"
    )
    assert same != internal.advice_fingerprint(
        req.model_copy(update={"evidence_ids": ["kg:2"]}), actor_id="u1"
    )


class _OwnerConn:
    """Records the receipt lookup; ``stored`` is the advice already persisted today, if any."""

    def __init__(self, stored=None, emitted_id=None):
        self.stored = stored
        self.emitted_id = emitted_id
        self.calls = []
        self.emitted = False

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql, args))

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql, args))
        if self.stored is not None:
            return self.stored
        if self.emitted and self.emitted_id:
            return {"event_id": self.emitted_id, "advisory_validation": None}
        return None


async def _advise(internal, monkeypatch, conn, *, emitted=True):
    from unittest.mock import AsyncMock

    from starlette.requests import Request

    @asynccontextmanager
    async def connection(_):
        yield conn

    async def emit(*args, **kwargs):
        conn.emitted = emitted
        return emitted

    emit_mock = AsyncMock(side_effect=emit)
    monkeypatch.setattr(internal, "verify_platform_internal_tenant", lambda _r, tenant: tenant)
    monkeypatch.setattr(internal.platform_runtime, "tenant_connection", connection)
    monkeypatch.setattr(internal.platform_runtime, "_assert_field_in_tenant", AsyncMock())
    monkeypatch.setattr(internal.platform_runtime, "_emit_domain_event", emit_mock)
    req = internal.api_models.InternalAIAdviceEventRequest(
        tenant_id=TENANT, field_id=FIELD, question="q", evidence_ids=["kg:1"]
    )
    result = await internal.internal_ai_advice_event(
        req, request=Request({"type": "http", "method": "POST", "headers": []})
    )
    return result, emit_mock


async def test_owner_returns_the_persisted_receipt_for_a_replayed_advice(platform, monkeypatch):
    internal, _, _, _ = platform
    stored = {"event_id": RECEIPT, "advisory_validation": {"status": "verified"}}
    conn = _OwnerConn(stored=stored)
    result, emit = await _advise(internal, monkeypatch, conn)
    emit.assert_not_awaited()
    assert result["receipt_id"] == RECEIPT and result["deduplicated"] is True
    assert result["persisted"] is True
    assert result["advisory_validation"] == {"status": "verified"}
    # The same advice is serialized before it is looked up.
    (lock, lookup) = conn.calls
    assert lock[0] == "execute" and "pg_advisory_xact_lock" in lock[1]
    fingerprint = lookup[2][3]
    assert lock[2] == (f"ai-advice:{TENANT}:{fingerprint}",)


async def test_owner_reads_back_the_new_event_as_the_receipt(platform, monkeypatch):
    internal, _, _, _ = platform
    conn = _OwnerConn(emitted_id=RECEIPT)
    result, emit = await _advise(internal, monkeypatch, conn)
    emit.assert_awaited_once()
    assert emit.call_args.args[-1]["advice_fingerprint"] == conn.calls[1][2][3]
    assert result["receipt_id"] == RECEIPT and result["deduplicated"] is False


async def test_owner_names_no_receipt_when_the_event_was_not_persisted(platform, monkeypatch):
    internal, _, _, _ = platform
    conn = _OwnerConn(emitted_id=RECEIPT)
    result, _ = await _advise(internal, monkeypatch, conn, emitted=False)
    assert result["persisted"] is False and result["receipt_id"] is None
    assert result["reason"] == "outbox_emit_failed_non_critical"


async def test_an_event_that_cannot_be_read_back_is_not_reported_as_a_receipt(
    platform, monkeypatch
):
    internal, _, _, _ = platform
    conn = _OwnerConn(emitted_id=None)
    result, emit = await _advise(internal, monkeypatch, conn)
    emit.assert_awaited_once()
    assert result["persisted"] is False and result["receipt_id"] is None
