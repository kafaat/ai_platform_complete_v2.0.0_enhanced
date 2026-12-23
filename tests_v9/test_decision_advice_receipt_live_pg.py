"""ADR-0055 Decision Integrity on a migrated PostgreSQL through a NOBYPASSRLS role (live).

The platform owns ``events``. Measured here, with no stand-in connection:

* the advisor's advice event returns a receipt id, and a replay of the same advice (sequential
  or concurrent) returns that receipt with no second event;
* the read the unkeyed advisor makes (``projection_read_only``) leaves the owner row unchanged;
* a decision that cites a persisted, verified receipt of the same tenant and field leaves the
  platform with the owner's stamp, whose payload hash is the stored event's;
* a missing, other-tenant, other-field, non-advice or forged receipt is refused before
  decision-service is called; a decision that cites no advice opens no lookup.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unusable database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("DECISION_ADVICE_RECEIPT_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    """Import ``module``; under the certification switch a missing one fails the run."""
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

from shared.security.tenant_assertion_headers import tenant_assertion_headers  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")
TOKEN = "live-adr0055-agent-token-value"
KEY = "live-adr0055-platform-assertion-key-0123456789"
ADVICE_PATH = "/internal/events/ai-advice"

if _CERTIFICATION_REQUIRED and not (DSN and ADMIN_DSN):
    raise RuntimeError(
        "DECISION_ADVICE_RECEIPT_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL and "
        "TEST_DATABASE_ADMIN_URL"
    )

pytestmark.append(
    pytest.mark.skipif(
        not (DSN and ADMIN_DSN),
        reason="declared skip (not a pass): needs TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL",
    )
)


def _signed(tenant: str) -> dict[str, str]:
    return {
        "X-Agent-Token": TOKEN,
        **tenant_assertion_headers(
            key=KEY,
            key_id="current",
            service="ai_agronomist",
            tenant_id=tenant,
            method="POST",
            path=ADVICE_PATH,
        ),
    }


async def _run(monkeypatch) -> dict:
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api import decision_service_client

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", KEY)
    monkeypatch.delenv("PLATFORM_INTERNAL_ALLOWED_CALLERS", raising=False)
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "development")
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)

    tenant_a, tenant_b = str(uuid.uuid4()), str(uuid.uuid4())
    suffix = uuid.uuid4().hex[:8]
    field_a, field_a2, field_b = (f"a055-{suffix}-{n}" for n in ("a", "a2", "b"))
    fields = [(field_a, tenant_a), (field_a2, tenant_a), (field_b, tenant_b)]
    admin = await asyncpg.connect(ADMIN_DSN)
    for field_id, tenant in fields:
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            field_id,
            tenant,
        )
    app_conn = await asyncpg.connect(DSN)
    restricted = await app_conn.fetchval(
        "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
    )
    await app_conn.close()
    assert restricted, "TEST_DATABASE_URL must be a NOBYPASSRLS role, or isolation is not measured"
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=6)
    monkeypatch.setattr(main, "_DB_POOL", pool)

    posted: list = []

    async def decision_post(path, payload, **kwargs):
        posted.append((path, payload))
        return {"accepted": True}

    monkeypatch.setattr(decision_service_client, "decision_post_json", decision_post)

    async def cite(payload, tenant):
        posted.clear()
        try:
            await decision_service_client.record_decision(payload, tenant_id=tenant)
        except main.HTTPException as exc:
            return exc.status_code, exc.detail
        ((_, sent),) = posted
        return 200, sent

    out: dict = {}
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:

            async def advise(tenant, field_id, question):
                body = {
                    "tenant_id": tenant,
                    "field_id": field_id,
                    "question": question,
                    "evidence_ids": [f"field-state:{field_id}"],
                }
                r = await client.post(ADVICE_PATH, json=body, headers=_signed(tenant))
                assert r.status_code == 200, r.text[:300]
                return r.json()

            # The unkeyed advisor reads the owner projection read-only (unit: it asks for it).
            state_path = f"/internal/fields/{field_a}/state"
            state_headers = {
                "X-Agent-Token": TOKEN,
                **tenant_assertion_headers(
                    key=KEY,
                    key_id="current",
                    service="ai_agronomist",
                    tenant_id=tenant_a,
                    method="GET",
                    path=state_path,
                ),
            }
            r = await client.get(state_path, params={"tenant_id": tenant_a}, headers=state_headers)
            assert r.status_code == 200, r.text[:300]
            projection_query = "SELECT version, recomputed_at FROM field_state WHERE field_id = $1"
            before = await admin.fetchrow(projection_query, field_a)
            r = await client.get(
                state_path,
                params={"tenant_id": tenant_a, "projection_read_only": "true"},
                headers=state_headers,
            )
            assert r.status_code == 200 and r.json()["projection_mode"] == "read_only"
            out["projection_unchanged"] = before == await admin.fetchrow(projection_query, field_a)

            first = await advise(tenant_a, field_a, "how wet is the field?")
            replay = await advise(tenant_a, field_a, "how wet is the field?")
            concurrent = await asyncio.gather(
                *(advise(tenant_a, field_a, "a concurrent replay") for _ in range(4))
            )
            other = await advise(tenant_a, field_a2, "how wet is the field?")
            out["first"], out["replay"], out["concurrent"] = first, replay, concurrent
            out["events_for_replayed_advice"] = await admin.fetchval(
                "SELECT count(*) FROM events WHERE tenant_id=$1::uuid AND entity_id=$2 "
                "AND event_type='ai.suggestion.generated' AND payload->>'question'=$3",
                tenant_a,
                field_a,
                "how wet is the field?",
            )
            out["events_for_concurrent_advice"] = await admin.fetchval(
                "SELECT count(*) FROM events WHERE tenant_id=$1::uuid AND entity_id=$2 "
                "AND event_type='ai.suggestion.generated' AND payload->>'question'=$3",
                tenant_a,
                field_a,
                "a concurrent replay",
            )
            out["stored_hash"] = await admin.fetchval(
                "SELECT payload_hash FROM events WHERE event_id=$1::uuid", first["receipt_id"]
            )
            receipt = first["receipt_id"]

            # A non-advice event of the same tenant and field, and an advice-shaped event
            # written by another actor: neither is an advice receipt.
            other_type = await admin.fetchval(
                "SELECT emit_event('field.updated','field',$1,$2::uuid,'{}'::jsonb,'system')",
                field_a,
                tenant_a,
            )
            forged = await admin.fetchval(
                "SELECT emit_event('ai.suggestion.generated','field',$1,$2::uuid,"
                "jsonb_build_object('field_id',$1::text,'runtime','ai_agronomist',"
                "'forged',true),'web','user:forger')",
                field_a,
                tenant_a,
            )

            def decision(field_id, **value):
                return {
                    "field_id": field_id,
                    "decision_type": "irrigation",
                    "decision_value": value,
                }

            out["verified"] = await cite(
                decision(field_a, mm=12, advice_receipt_id=receipt), tenant_a
            )
            out["non_advice"] = await cite(decision(field_a, mm=12), tenant_a)
            out["missing"] = await cite(
                decision(field_a, advice_receipt_id=str(uuid.uuid4())), tenant_a
            )
            out["other_tenant"] = await cite(decision(field_b, advice_receipt_id=receipt), tenant_b)
            out["other_field"] = await cite(decision(field_a2, advice_receipt_id=receipt), tenant_a)
            out["other_type"] = await cite(
                decision(field_a, advice_receipt_id=str(other_type)), tenant_a
            )
            out["forged"] = await cite(decision(field_a, advice_receipt_id=str(forged)), tenant_a)
            out["other_advice"] = other
    finally:
        await pool.close()
        # ``events`` is append-only by design; each run uses fresh tenants.
        for field_id, _ in fields:
            await admin.execute("DELETE FROM field_state WHERE field_id = $1", field_id)
            await admin.execute("DELETE FROM fields WHERE field_id = $1", field_id)
        await admin.close()
    return out


def test_advice_enters_a_decision_only_with_a_verified_receipt(monkeypatch):
    out = asyncio.run(_run(monkeypatch))
    first, replay = out["first"], out["replay"]
    uuid.UUID(first["receipt_id"])
    assert first["persisted"] is True and first["deduplicated"] is False
    assert replay["receipt_id"] == first["receipt_id"] and replay["deduplicated"] is True
    assert out["events_for_replayed_advice"] == 1, out
    assert len({c["receipt_id"] for c in out["concurrent"]}) == 1, out["concurrent"]
    assert out["events_for_concurrent_advice"] == 1, out
    assert out["other_advice"]["receipt_id"] != first["receipt_id"]
    assert out["projection_unchanged"] is True

    status, sent = out["verified"]
    assert status == 200, sent
    stamp = sent["decision_value"]["advice_audit_receipt"]
    assert stamp["event_id"] == first["receipt_id"]
    assert stamp["payload_hash"] == out["stored_hash"]
    assert stamp["verified_by"] == "sahool-platform"

    assert out["non_advice"][0] == 200
    assert "advice_audit_receipt" not in out["non_advice"][1]["decision_value"]
    expected = {
        "missing": "receipt_not_persisted",
        "other_tenant": "receipt_not_persisted",
        "other_field": "field_mismatch",
        "other_type": "receipt_not_persisted",
        "forged": "not_an_advice_receipt",
    }
    for case, reason in expected.items():
        assert out[case] == (
            422,
            {"code": "ADVICE_AUDIT_RECEIPT_UNVERIFIED", "reason": reason},
        ), (case, out[case])
