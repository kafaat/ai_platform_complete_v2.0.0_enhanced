"""ADR-0055 at the decision-service boundary: advice enters a decision only with a verified receipt.

The platform owns the advice events and stamps the record after resolving the cited receipt.
Here an advice-derived decision or dispatch without that stamp, or with a stamp for another
receipt, tenant or field, is refused before persistence. Other decisions are unaffected.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-00000000a055"
OTHER = "00000000-0000-0000-0000-00000000b055"
TOKEN = "isolated-test-token"
RECEIPT = "6f1f8f0e-5d0a-4c55-9d55-0000000a0055"
FIELD = "field-a055"


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}", "X-Tenant-Id": TENANT}


def _stamp(**overrides):
    from shared.ai.advice_audit_receipt import stamp

    block = stamp(
        event_id=RECEIPT,
        tenant_id=TENANT,
        field_id=FIELD,
        payload_hash="a" * 64,
        occurred_at="2026-12-23T10:00:00+00:00",
        advisory_validation_status="verified",
    )
    return {**block, **overrides}


@pytest.fixture
def client(monkeypatch):
    import main
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setattr(main, "agronomic_context_required", lambda: False)
    persist = AsyncMock(return_value={"status": "persisted", "decision_value_digest": "d"})
    dispatch = AsyncMock(return_value=None)
    monkeypatch.setattr(main, "persist_decision_record", persist)
    monkeypatch.setattr(main, "persist_dispatch_decision", dispatch)
    return TestClient(main.app), persist, dispatch


def _record(value, **extra):
    return {"field_id": FIELD, "decision_type": "irrigation", "decision_value": value, **extra}


def test_decision_not_derived_from_advice_is_unaffected(client):
    http, persist, _ = client
    resp = http.post("/v1/decisions/record", headers=_headers(), json=_record({"mm": 12}))
    assert resp.status_code == 200, resp.text
    persist.assert_awaited_once()


def test_verified_receipt_is_accepted_and_persisted_inside_the_value(client):
    http, persist, _ = client
    value = {"mm": 12, "advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp()}
    resp = http.post("/v1/decisions/record", headers=_headers(), json=_record(value))
    assert resp.status_code == 200, resp.text
    stored = persist.await_args.kwargs["payload"].decision_value
    assert stored["advice_audit_receipt"]["event_id"] == RECEIPT


@pytest.mark.parametrize(
    ("value", "extra", "code", "reason"),
    [
        ({"advice_receipt_id": RECEIPT}, {}, "REQUIRED", "owner_verification_missing"),
        ({}, {"created_by": "service:ai_agronomist"}, "REQUIRED", "receipt_id_missing"),
        (
            {"decision_provenance": {"producer_id": "ai_agronomist", "model_or_rule_version": "1"}},
            {},
            "REQUIRED",
            "receipt_id_missing",
        ),
        ({"advice_receipt_id": "not-a-uuid"}, {}, "UNVERIFIED", "malformed_receipt_id"),
        (
            {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp(verified_by="client")},
            {},
            "UNVERIFIED",
            "not_owner_verified",
        ),
        (
            {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp(tenant_id=OTHER)},
            {},
            "UNVERIFIED",
            "tenant_mismatch",
        ),
        (
            {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp(field_id="other")},
            {},
            "UNVERIFIED",
            "field_mismatch",
        ),
        (
            {
                "advice_receipt_id": RECEIPT,
                "advice_audit_receipt": _stamp(event_id="7f1f8f0e-5d0a-4c55-9d55-0000000a0055"),
            },
            {},
            "UNVERIFIED",
            "receipt_mismatch",
        ),
        (
            {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp(payload_hash="a" * 63)},
            {},
            "UNVERIFIED",
            "not_owner_verified",
        ),
        (
            {
                "advice_receipt_id": RECEIPT,
                "advice_audit_receipt": _stamp(advisory_validation_status="blocked"),
            },
            {},
            "UNVERIFIED",
            "advice_not_verified",
        ),
        (
            {
                "advice_receipt_id": RECEIPT,
                "advice_audit_receipt": _stamp(),
                "plan": {"field_id": "another-field"},
            },
            {},
            "UNVERIFIED",
            "field_mismatch",
        ),
        # Spellings and positions that were accepted unchecked.
        (
            {
                "decision_provenance": {
                    "producer_id": "Sahool-AI-Agronomist",
                    "model_or_rule_version": "1",
                }
            },
            {},
            "REQUIRED",
            "receipt_id_missing",
        ),
        ({"plan": {"advice_receipt_id": RECEIPT}}, {}, "REQUIRED", "owner_verification_missing"),
        ({"mm": 1}, {"advice_receipt_id": RECEIPT}, "REQUIRED", "owner_verification_missing"),
        (
            {"evidence_refs": f"AI_ADVICE:{RECEIPT}"},
            {},
            "REQUIRED",
            "owner_verification_missing",
        ),
    ],
)
def test_advice_without_matching_owner_stamp_is_refused_before_persistence(
    client, value, extra, code, reason
):
    http, persist, _ = client
    resp = http.post("/v1/decisions/record", headers=_headers(), json=_record(value, **extra))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == {"code": f"ADVICE_AUDIT_RECEIPT_{code}", "reason": reason}
    persist.assert_not_awaited()


@pytest.mark.parametrize(
    "declared",
    [
        *("decision_id", "decision_type", "region", "created_by", "season_id", "crop_id"),
        *("cultivar_id", "feature_manifest_id", "feature_manifest_hash"),
        *("agronomic_context_snapshot_id", "field_historical_context_snapshot_id"),
        "vegetation_snapshot_id",
    ],
)
def test_every_declared_text_field_of_a_record_is_searched(client, declared):
    http, persist, _ = client
    body = _record({"mm": 1}, **{declared: f"ai_advice:{RECEIPT}"})
    resp = http.post("/v1/decisions/record", headers=_headers(), json=body)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["reason"] == "owner_verification_missing"
    persist.assert_not_awaited()


@pytest.mark.parametrize(
    "declared", ["recommendation_id", "action_type", "risk_level", "state", "created_by"]
)
def test_every_declared_text_field_of_a_dispatch_is_searched(client, declared):
    http, _, dispatch = client
    body = {
        "recommendation_id": "rec-1",
        "action_type": "irrigation",
        "field_id": FIELD,
        declared: f"ai_advice:{RECEIPT}",
    }
    resp = http.post("/v1/dispatch/decisions", headers=_headers(), json=body)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["reason"] == "owner_verification_missing"
    dispatch.assert_not_awaited()


def test_a_body_too_large_to_check_is_refused(client):
    http, persist, _ = client
    value = {"note": "x"}
    for _ in range(300):
        value = {"created_by": value}
    resp = http.post("/v1/decisions/record", headers=_headers(), json=_record(value))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["reason"] == "body_too_large_to_check"
    persist.assert_not_awaited()


def test_typed_provenance_naming_the_advisor_needs_the_receipt(client):
    http, persist, _ = client
    body = _record(
        {"mm": 3},
        provenance={
            "producer_id": "ai_agronomist",
            "model_or_rule_version": "advisor-1",
            "evidence_refs": [f"ai_advice:{RECEIPT}"],
        },
    )
    resp = http.post("/v1/decisions/record", headers=_headers(), json=body)
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "ADVICE_AUDIT_RECEIPT_REQUIRED"
    persist.assert_not_awaited()
    body["decision_value"]["advice_audit_receipt"] = _stamp()
    assert http.post("/v1/decisions/record", headers=_headers(), json=body).status_code == 200


def test_dispatch_command_citing_advice_needs_the_receipt(client):
    http, _, dispatch = client
    body = {
        "recommendation_id": "rec-1",
        "action_type": "irrigation",
        "field_id": FIELD,
        "command": {"advice_receipt_id": RECEIPT},
    }
    resp = http.post("/v1/dispatch/decisions", headers=_headers(), json=body)
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "ADVICE_AUDIT_RECEIPT_REQUIRED"
    dispatch.assert_not_awaited()
    beside = {**body, "command": {}, "params": {"advice_receipt_id": RECEIPT}}
    assert http.post("/v1/dispatch/decisions", headers=_headers(), json=beside).status_code == 422
    dispatch.assert_not_awaited()
    body["command"]["advice_audit_receipt"] = _stamp()
    assert http.post("/v1/dispatch/decisions", headers=_headers(), json=body).status_code == 200
    plain = {**body, "command": None}
    assert http.post("/v1/dispatch/decisions", headers=_headers(), json=plain).status_code == 200


@pytest.mark.parametrize("kind", ["record", "dispatch"])
@pytest.mark.parametrize(
    "case", ["missing", "wrong_tenant", "wrong_field", "undeclared", "advisor"]
)
@pytest.mark.parametrize("typed", [True, False])
def test_direct_persistence_refuses_unverified_advice_before_connection(
    monkeypatch, kind, case, typed
):
    import asyncio
    from types import SimpleNamespace

    import main
    import persistence

    from shared.ai.advice_audit_receipt import AdviceReceiptRefused

    carrier_key = "decision_value" if kind == "record" else "command"
    body = {"field_id": FIELD, carrier_key: {"advice_receipt_id": RECEIPT}}
    if kind == "dispatch":
        body.update(recommendation_id="rec-1", action_type="irrigation")
    if case == "wrong_tenant":
        body[carrier_key]["advice_audit_receipt"] = _stamp(tenant_id=OTHER)
    elif case == "wrong_field":
        body[carrier_key]["advice_audit_receipt"] = _stamp(field_id="other")
    elif case == "undeclared":
        body[carrier_key] = {}
        body["extra_input"] = {"advice_receipt_id": RECEIPT}
    elif case == "advisor":
        body[carrier_key] = {}
        body["created_by"] = "service:ai_agronomist"

    model = main.DecisionRecordIn if kind == "record" else main.DispatchDecisionIn
    payload = model(**body) if typed else SimpleNamespace(**{**model(**body).model_dump(), **body})
    # Nothing listens there: reaching for the database would raise OSError, not the refusal.
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    write = (
        persistence.persist_decision_record
        if kind == "record"
        else persistence.persist_dispatch_decision
    )
    with pytest.raises(AdviceReceiptRefused):
        asyncio.run(write(tenant_id=TENANT, payload=payload, decision_id="test-id"))


@pytest.mark.parametrize("kind", ["record", "dispatch"])
@pytest.mark.parametrize("verified", [True, False])
def test_direct_persistence_keeps_verified_and_non_advice_paths(monkeypatch, kind, verified):
    import asyncio

    import main
    import persistence

    carrier_key = "decision_value" if kind == "record" else "command"
    body = {"field_id": FIELD, carrier_key: {}}
    if kind == "dispatch":
        body.update(recommendation_id="rec-1", action_type="irrigation")
    if verified:
        body[carrier_key] = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp()}
    model = main.DecisionRecordIn if kind == "record" else main.DispatchDecisionIn
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    write = (
        persistence.persist_decision_record
        if kind == "record"
        else persistence.persist_dispatch_decision
    )
    with pytest.raises(OSError):  # past the receipt check, at the database that is not there
        asyncio.run(write(tenant_id=TENANT, payload=model(**body), decision_id="test-id"))


@pytest.mark.parametrize("kind", ["record", "dispatch"])
def test_signature_policy_enforced_at_http_boundary(client, monkeypatch, kind):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from shared.ai.advice_audit_receipt import seal_body, sign_configured_stamp

    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    signed = sign_configured_stamp(_stamp())
    http, record, dispatch = client
    if kind == "record":
        path, key, write = "/v1/decisions/record", "decision_value", record
        body = {"field_id": FIELD, "decision_type": "irrigation"}
    else:
        path, key, write = "/v1/dispatch/decisions", "command", dispatch
        body = {"field_id": FIELD, "recommendation_id": "rec-1", "action_type": "irrigation"}
    body[key] = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": signed}
    sealed = seal_body(body, key)
    monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
    # Not signed, changed after signing, and signed but not for a body.
    for invalid in [_stamp(), {**signed, "payload_hash": "b" * 64}, signed]:
        body[key] = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": invalid}
        assert http.post(path, headers=_headers(), json=body).status_code == 422
        write.assert_not_awaited()
    # The seal is for one body: a changed, an added or a missing word is another one.
    for other in [{"decision_id": "another"}, {"valid_until": "2027-01-01T00:00:00Z"}]:
        answer = http.post(path, headers=_headers(), json={**sealed, **other})
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"]["reason"] == "receipt_sealed_for_another_body"
        write.assert_not_awaited()
    body = sealed
    assert http.post(path, headers=_headers(), json=body).status_code == 200
    write.assert_awaited_once()
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
    assert http.post(path, headers=_headers(), json=body).status_code == 503
    write.assert_awaited_once()


@pytest.mark.parametrize("kind", ["record", "dispatch"])
@pytest.mark.parametrize(
    ("original", "updated"),
    [("manual", "ai_agronomist"), ("ai_agronomist", "manual")],
)
def test_direct_persistence_copied_model_checks_both_creators(monkeypatch, kind, original, updated):
    import asyncio

    import main
    import persistence

    from shared.ai.advice_audit_receipt import AdviceReceiptRefused

    carrier_key = "decision_value" if kind == "record" else "command"
    body = {"field_id": FIELD, carrier_key: {}, "created_by": original}
    if kind == "dispatch":
        body.update(recommendation_id="rec-1", action_type="irrigation")
    model = main.DecisionRecordIn if kind == "record" else main.DispatchDecisionIn
    payload = model(**body).model_copy(update={"created_by": updated})
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    write = (
        persistence.persist_decision_record
        if kind == "record"
        else persistence.persist_dispatch_decision
    )
    with pytest.raises(AdviceReceiptRefused):
        asyncio.run(write(tenant_id=TENANT, payload=payload, decision_id="test-id"))


@pytest.mark.parametrize("kind", ["record", "dispatch"])
def test_direct_persistence_checks_pydantic_extra_advice(monkeypatch, kind):
    import asyncio

    import main
    import persistence
    from pydantic import BaseModel, ConfigDict

    from shared.ai.advice_audit_receipt import AdviceReceiptRefused

    carrier_key = "decision_value" if kind == "record" else "command"
    body = {"field_id": FIELD, carrier_key: {}}
    if kind == "dispatch":
        body.update(recommendation_id="rec-1", action_type="irrigation")
    model = main.DecisionRecordIn if kind == "record" else main.DispatchDecisionIn
    values = model(**body).model_dump()

    class ExtraRecord(BaseModel):
        model_config = ConfigDict(extra="allow")

    payload = ExtraRecord(**values, extra_input={"advice_receipt_id": RECEIPT})
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    write = (
        persistence.persist_decision_record
        if kind == "record"
        else persistence.persist_dispatch_decision
    )
    with pytest.raises(AdviceReceiptRefused):
        asyncio.run(write(tenant_id=TENANT, payload=payload, decision_id="test-id"))


@pytest.mark.parametrize("kind", ["record", "dispatch"])
@pytest.mark.parametrize("include_stamp", [False, True])
def test_direct_persistence_copied_carrier_cannot_erase_advice(monkeypatch, kind, include_stamp):
    import asyncio

    import main
    import persistence

    from shared.ai.advice_audit_receipt import AdviceReceiptRefused

    carrier_key = "decision_value" if kind == "record" else "command"
    carrier = {"advice_receipt_id": RECEIPT}
    if include_stamp:
        carrier["advice_audit_receipt"] = _stamp()
    body = {"field_id": FIELD, carrier_key: carrier}
    if kind == "dispatch":
        body.update(recommendation_id="rec-1", action_type="irrigation")
    model = main.DecisionRecordIn if kind == "record" else main.DispatchDecisionIn
    payload = model(**body).model_copy(update={carrier_key: {}})
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    write = (
        persistence.persist_decision_record
        if kind == "record"
        else persistence.persist_dispatch_decision
    )
    with pytest.raises(AdviceReceiptRefused):
        asyncio.run(write(tenant_id=TENANT, payload=payload, decision_id="test-id"))


@pytest.mark.parametrize("kind", ["record", "dispatch"])
def test_direct_persistence_copied_carrier_preserves_same_valid_stamp(monkeypatch, kind):
    import asyncio

    import main
    import persistence

    carrier_key = "decision_value" if kind == "record" else "command"
    carrier = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp()}
    body = {"field_id": FIELD, carrier_key: carrier}
    if kind == "dispatch":
        body.update(recommendation_id="rec-1", action_type="irrigation")
    model = main.DecisionRecordIn if kind == "record" else main.DispatchDecisionIn
    payload = model(**body).model_copy(update={carrier_key: {**carrier, "note": "normalized"}})
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    write = (
        persistence.persist_decision_record
        if kind == "record"
        else persistence.persist_dispatch_decision
    )
    with pytest.raises(OSError):  # past the receipt check, at the database that is not there
        asyncio.run(write(tenant_id=TENANT, payload=payload, decision_id="test-id"))


def test_a_later_step_that_cannot_check_its_receipt_answers_503(client, monkeypatch):
    """Raised inside persistence, where no route catches it."""
    import main

    from shared.ai.advice_audit_receipt import AdviceReceiptRefused

    refused = AdviceReceiptRefused(
        "UNAVAILABLE", "receipt_signature_configuration_unavailable", status_code=503
    )
    monkeypatch.setattr(main, "claim_execution_request", AsyncMock(side_effect=refused))
    http, _, _ = client
    answer = http.post(
        "/v1/execution-requests/req-1/claim",
        headers={**_headers(), "X-Adapter-Id": "a"},
        json={"adapter_id": "a", "adapter_kind": "task", "delivery_token": "t" * 32},
    )
    assert answer.status_code == 503, answer.text
    assert answer.json()["detail"]["reason"] == refused.reason


def test_the_seal_covers_the_record_that_is_stored(monkeypatch):
    """A value changed between the wire and the table was stored under the sent body's seal."""
    import main
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from shared.ai.advice_audit_receipt import (
        AdviceReceiptRefused,
        check_decision_receipt,
        seal_body,
        sign_configured_stamp,
    )

    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    value = {
        "advice_receipt_id": RECEIPT,
        "advice_audit_receipt": sign_configured_stamp(_stamp()),
        "mm": 1,
    }

    def arrives(model, key, **body):
        return model(**seal_body({"field_id": FIELD, key: value, **body}, key))

    def refused(record, key, **change):
        with pytest.raises(AdviceReceiptRefused) as stopped:
            check_decision_receipt(record.model_copy(update=change), key, tenant_id=TENANT)
        assert stopped.value.reason == "receipt_sealed_for_another_body", change

    command = arrives(
        main.DispatchDecisionIn, "command", recommendation_id="r1", action_type="irrigation"
    )
    assert check_decision_receipt(command, "command", tenant_id=TENANT).cited
    refused(command, "command", recommendation_id="r2")
    refused(command, "command", command={**command.command, "mm": 500})

    who = {"producer_id": "person", "model_or_rule_version": "1"}
    record = arrives(
        main.DecisionRecordIn, "decision_value", confidence=0.5, valid_until=None, provenance=who
    )
    # The one step decision-service itself takes before it stores the record.
    moved = main._with_decision_provenance(record)
    assert moved.provenance is None
    for kept in (record, moved):
        assert check_decision_receipt(kept, "decision_value", tenant_id=TENANT).cited
        refused(kept, "decision_value", confidence=0.9)
        for mm in (500, True, None):
            refused(kept, "decision_value", decision_value={**kept.decision_value, "mm": mm})
    another = main.DecisionProvenanceIn(producer_id="another", model_or_rule_version="1")
    refused(record, "decision_value", provenance=another)
    refused(record, "decision_value", provenance=None)
    refused(moved, "decision_value", provenance=another)
    # The provenance inside the value counts beside the typed one as well.
    for kept in (record, moved):
        value = {**kept.decision_value, "decision_provenance": another.model_dump()}
        refused(kept, "decision_value", decision_value=value)


@pytest.mark.parametrize("blank", ["", "  ", "\t"])
def test_blank_operation_uses_shortest_age_on_signed_decision(monkeypatch, blank):
    """D06: an unnamed operation must not inherit the age limit of a review."""
    from datetime import UTC, datetime, timedelta

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from persistence import _stored_advice_refusal

    from shared.ai.advice_audit_receipt import seal_body, sign_configured_stamp

    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setenv(
        "ADVICE_RECEIPT_MAX_AGE_SECONDS",
        "irrigation=86400,soil=172800,pesticides=172800,other=604800",
    )

    def refusal(hours, **kwargs):
        receipt = _stamp(occurred_at=(datetime.now(UTC) - timedelta(hours=hours)).isoformat())
        value = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": sign_configured_stamp(receipt)}
        body = seal_body(_record(value, decision_type="recommendation"), "decision_value")
        return _stored_advice_refusal(body, tenant_id=TENANT, **kwargs)

    assert refusal(30) is None
    assert refusal(30, plan_operation="recommendation") is None
    assert refusal(12, plan_operation=blank) is None
    assert refusal(30, plan_operation=blank) == {"status": "conflict", "reason": "receipt_expired"}
