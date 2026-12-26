"""ADR-0055 Decision Integrity on a migrated PostgreSQL through a NOBYPASSRLS role (live).

The platform owns ``events``. Every claim about the database is measured here, over the real HTTP
routes, in the default write mode (``platform_sor``), with no stand-in connection:

* the advisor's advice event returns a receipt id. A replay of the same advice (sequential or
  concurrent) returns that receipt with no second event; another confidence, answer, validation
  outcome or UTC day is another advice;
* ``POST /api/v1/decision/record``, ``POST /api/v1/work-orders/from-recommendation`` and
  ``POST /api/v1/decision/dispatch/execute`` store nothing for a missing, other-tenant,
  other-field, blocked, non-advice or forged receipt, however the citation is spelled, and store
  the owner's stamp for a verified one;
* an advisor approval is stored only with a persisted receipt, and approving or resuming it
  asks the owner again.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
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
RECORD_PATH = "/api/v1/decision/record"
WORK_ORDER_PATH = "/api/v1/work-orders/from-recommendation"
DISPATCH_PATH = "/api/v1/decision/dispatch/execute"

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


def _signed(tenant: str, *, method: str = "POST", path: str = ADVICE_PATH) -> dict[str, str]:
    return {
        "X-Agent-Token": TOKEN,
        **tenant_assertion_headers(
            key=KEY,
            key_id="current",
            service="ai_agronomist",
            tenant_id=tenant,
            method=method,
            path=path,
        ),
    }


class _World:
    """The real platform app on a restricted pool, two tenants and three fields."""

    def __init__(self, main, admin, client, mirrored):
        self.main, self.admin, self.client, self.mirrored = main, admin, client, mirrored
        self.a, self.b = str(uuid.uuid4()), str(uuid.uuid4())
        suffix = uuid.uuid4().hex[:8]
        self.field, self.field2, self.field_b = (f"a055-{suffix}-{n}" for n in ("a", "a2", "b"))
        self.app_name = f"a055-{suffix}"
        self.acting: dict = {}

    @property
    def fields(self):
        return [(self.field, self.a), (self.field2, self.a), (self.field_b, self.b)]

    def act_as(self, tenant: str, user_id: str = "live-owner") -> None:
        from core.canonical_schemas import UserRole, UserSchema

        self.acting["user"] = UserSchema(
            user_id=user_id, tenant_id=tenant, role=UserRole.OWNER, name_ar="u"
        )

    async def advise(self, question="how wet is the field?", *, tenant=None, field=None, **extra):
        tenant = tenant or self.a
        body = {
            "tenant_id": tenant,
            "field_id": field or self.field,
            "question": question,
            "evidence_ids": [f"field-state:{field or self.field}"],
            **extra,
        }
        r = await self.client.post(ADVICE_PATH, json=body, headers=_signed(tenant))
        assert r.status_code == 200, r.text[:300]
        return r.json()

    async def record(self, value, *, tenant=None, field=..., user="live-owner", **extra):
        """POST the decision; returns (status, body, stored decision_value or None)."""
        self.act_as(tenant or self.a, user)
        decision_id = "a055_" + uuid.uuid4().hex[:20]
        body = {
            "decision_id": decision_id,
            "decision_type": "irrigation",
            "decision_value": value,
            "field_id": self.field if field is ... else field,
            **extra,
        }
        r = await self.client.post(RECORD_PATH, json=body)
        return r.status_code, r.json(), await self.stored(decision_id)

    async def blocked_on_events(self, calls):
        """Run ``calls`` together with every ``events`` insert held back, so they truly overlap."""
        blocker = await asyncpg.connect(ADMIN_DSN)
        try:
            tx = blocker.transaction()
            await tx.start()
            await blocker.execute("LOCK TABLE events IN SHARE MODE")  # reads pass, inserts wait
            tasks = [asyncio.create_task(call) for call in calls]
            for _ in range(200):
                waiting = await self.admin.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1"
                    " AND wait_event_type = 'Lock'",
                    self.app_name,
                )
                if waiting == len(tasks):
                    break
                await asyncio.sleep(0.05)
            await tx.rollback()
            results = await asyncio.gather(*tasks)
            assert waiting == len(tasks), "the calls did not overlap"
            return results
        finally:
            await blocker.close()

    async def close_pool(self):
        """The database stops answering the platform: its real pool, closed."""
        await self.main._DB_POOL.close()

    async def stored(self, decision_id):
        raw = await self.admin.fetchval(
            "SELECT decision_value::text FROM decision_record WHERE decision_id = $1", decision_id
        )
        return None if raw is None else json.loads(raw)

    async def events(self, question):
        return await self.admin.fetchval(
            "SELECT count(*) FROM events WHERE tenant_id=$1::uuid AND entity_id=$2 "
            "AND event_type='ai.suggestion.generated' AND payload->>'question'=$3",
            self.a,
            self.field,
            question,
        )

    async def plant(
        self, payload: dict, *, payload_hash="c" * 64, actor="service:ai_agronomist", days_ago=0
    ):
        """An event row written past the owner route, by the schema owner."""
        return str(
            await self.admin.fetchval(
                "INSERT INTO events (event_type, entity_type, entity_id, tenant_id, actor_id,"
                " payload, payload_hash, source, occurred_at) VALUES ('ai.suggestion.generated',"
                " 'field',$1,$2::uuid,$3,$4::jsonb,$5,'web',now() - make_interval(days => $6))"
                " RETURNING event_id",
                self.field,
                self.a,
                actor,
                json.dumps({"field_id": self.field, **payload}),
                payload_hash,
                days_ago,
            )
        )


@asynccontextmanager
async def _world(monkeypatch):
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api import decision_service_client

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", KEY)
    for name in (
        "PLATFORM_INTERNAL_ALLOWED_CALLERS",
        "PLATFORM_TENANT_ASSERTION_REDIS_URL",
        "REDIS_URL",
        # The default write mode is the subject: nothing may select the cut-over one.
        "SAHOOL_DECISION_WRITE_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "development")
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)

    admin = await asyncpg.connect(ADMIN_DSN)
    app_conn = await asyncpg.connect(DSN)
    restricted = await app_conn.fetchval(
        "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
    )
    await app_conn.close()
    assert restricted, "TEST_DATABASE_URL must be a NOBYPASSRLS role, or isolation is not measured"
    mirrored: list = []

    async def decision_post(path, payload, **kwargs):
        mirrored.append((path, payload))
        return {"accepted": True}

    monkeypatch.setattr(decision_service_client, "decision_post_json", decision_post)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        world = _World(main, admin, client, mirrored)
        pool = await asyncpg.create_pool(
            DSN, min_size=1, max_size=6, server_settings={"application_name": world.app_name}
        )
        monkeypatch.setattr(main, "_DB_POOL", pool)
        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: world.acting["user"]
        )
        for field_id, tenant in world.fields:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field_id,
                tenant,
            )
        try:
            yield world
        finally:
            await pool.close()
            # ``events`` is append-only by design; each run uses fresh tenants.
            for table in ("dispatch_decisions", "decision_record", "work_orders"):
                await admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", [world.a, world.b]
                )
            for field_id, _ in world.fields:
                await admin.execute("DELETE FROM field_state WHERE field_id = $1", field_id)
                await admin.execute("DELETE FROM fields WHERE field_id = $1", field_id)
            await admin.close()


def _refusal(body: dict) -> str | None:
    detail = body.get("detail")
    return detail.get("reason") if isinstance(detail, dict) else None


# ── the owner's advice event: one receipt per advice ────────────────────────────────────────


def test_one_receipt_per_advice(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            # The unkeyed advisor reads the owner projection read-only (unit: it asks for it).
            path = f"/internal/fields/{w.field}/state"
            headers = _signed(w.a, method="GET", path=path)
            r = await w.client.get(path, params={"tenant_id": w.a}, headers=headers)
            assert r.status_code == 200, r.text[:300]
            query = "SELECT version, recomputed_at FROM field_state WHERE field_id = $1"
            before = await w.admin.fetchrow(query, w.field)
            r = await w.client.get(
                path,
                params={"tenant_id": w.a, "projection_read_only": "true"},
                headers=_signed(w.a, method="GET", path=path),
            )
            assert r.status_code == 200 and r.json()["projection_mode"] == "read_only"
            assert before == await w.admin.fetchrow(query, w.field)

            first = await w.advise()
            uuid.UUID(first["receipt_id"])
            assert first["persisted"] is True and first["deduplicated"] is False
            replay = await w.advise()
            assert replay["receipt_id"] == first["receipt_id"] and replay["deduplicated"] is True
            assert await w.events("how wet is the field?") == 1
            burst = await w.blocked_on_events([w.advise("a concurrent replay") for _ in range(4)])
            assert len({c["receipt_id"] for c in burst}) == 1, burst
            assert await w.events("a concurrent replay") == 1
            other = await w.advise(field=w.field2)
            assert other["receipt_id"] != first["receipt_id"]

            # Another confidence, or another answer shown, is another advice.
            confident = await w.advise(confidence=0.5)
            assert confident["receipt_id"] != first["receipt_id"]
            answers = [await w.advise(answer_digest=c * 64) for c in ("a", "b", "a")]
            ids = [a["receipt_id"] for a in answers]
            assert ids[0] == ids[2] != ids[1] and first["receipt_id"] not in ids
            stored = await w.admin.fetchval(
                "SELECT payload->>'answer_digest' FROM events WHERE event_id=$1::uuid", ids[1]
            )
            assert stored == "b" * 64

    asyncio.run(run())


def test_the_receipt_lookup_needs_access_to_the_field(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]

            async def look_up(field_id, receipt_id=receipt):
                path = f"/internal/fields/{field_id}/state"
                r = await w.client.get(
                    path,
                    params={"tenant_id": w.a, "advice_receipt_id": receipt_id},
                    headers=_signed(w.a, method="GET", path=path),
                )
                return r.status_code, r.json()

            status, body = await look_up(w.field)
            assert (status, body["advice_audit_receipt"]["event_id"]) == (200, receipt)
            status, body = await look_up(w.field2)
            assert (status, _refusal(body)) == (422, "field_mismatch")
            assert (await look_up(w.field, "not-a-uuid"))[0] == 422
            # Another tenant's field is not this caller's to ask about, whatever the receipt.
            assert (await look_up(w.field_b))[0] in (403, 404)

    asyncio.run(run())


def test_yesterdays_advice_is_not_todays_receipt(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api.api_models import InternalAIAdviceEventRequest
            from api.routers.internal_service import advice_fingerprint

            question = "asked on two days"
            asked = InternalAIAdviceEventRequest(
                tenant_id=w.a,
                field_id=w.field,
                question=question,
                evidence_ids=[f"field-state:{w.field}"],
            )
            fingerprint = advice_fingerprint(asked, actor_id="service:ai_agronomist")
            yesterday = await w.plant(
                {
                    "runtime": "ai_agronomist",
                    "question": question,
                    "advice_fingerprint": fingerprint,
                },
                days_ago=1,
            )
            today = await w.advise(question)
            assert today["deduplicated"] is False and today["receipt_id"] != yesterday
            stored = await w.admin.fetchval(
                "SELECT payload->>'advice_fingerprint' FROM events WHERE event_id=$1::uuid",
                today["receipt_id"],
            )
            assert stored == fingerprint, "only the day separates the two"

    asyncio.run(run())


def test_an_event_that_is_not_there_is_not_reported_as_a_receipt(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api import platform_runtime

            async def claims_success(*_args, **_kwargs):
                return True

            monkeypatch.setattr(platform_runtime, "_emit_domain_event", claims_success)
            reply = await w.advise("written nowhere")
            assert (reply["ok"], reply["persisted"], reply["receipt_id"]) == (False, False, None)
            assert await w.events("written nowhere") == 0

    asyncio.run(run())


def test_a_changed_validation_is_a_new_receipt(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api.routers import internal_service

            outcomes = iter(
                [
                    {"status": "blocked", "reason": "stale_evidence"},
                    {"status": "verified", "answer_ar": "x"},
                    {"status": "verified", "answer_ar": "x"},
                ]
            )

            async def preview(_conn, _req):
                return next(outcomes)

            monkeypatch.setattr(internal_service, "_preview_advice_facts", preview)
            blocked, verified, replay = [
                await w.advise("revalidated", model_output="{}") for _ in range(3)
            ]
            assert blocked["advisory_validation"]["status"] == "blocked"
            assert verified["advisory_validation"]["status"] == "verified", verified
            assert verified["receipt_id"] != blocked["receipt_id"]
            assert replay["receipt_id"] == verified["receipt_id"]

    asyncio.run(run())


def test_sampling_plans_wait_for_the_persisted_event(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api import platform_runtime
            from api.routers import internal_service

            handed = []

            async def store(**kwargs):
                handed.append(kwargs)
                return {"stored": 1}

            monkeypatch.setattr(
                internal_service.soil_hydraulic_client, "store_sampling_plan_copies", store
            )
            plans = [{"plan_id": "p1", "points": []}]
            ok = await w.advise("plan it", soil_sampling_plans=plans)
            assert ok["soil_sampling_plans"] == {"stored": 1} and len(handed) == 1

            async def lost(*_args, **_kwargs):
                return False

            monkeypatch.setattr(platform_runtime, "_emit_domain_event", lost)
            refused = await w.advise("plan it again", soil_sampling_plans=plans)
            assert refused["persisted"] is False and refused["receipt_id"] is None
            assert refused["reason"] == "outbox_emit_failed_non_critical"
            assert len(handed) == 1, handed
            assert refused["soil_sampling_plans"] == {
                "stored": 0,
                "withheld": "advice_receipt_not_persisted",
            }

    asyncio.run(run())


# ── POST /api/v1/decision/record in the default write mode ──────────────────────────────────


def test_decision_record_stores_only_verified_advice(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]

            status, body, stored = await w.record({"mm": 12})
            assert status == 200 and stored == {"mm": 12}
            assert body["authoritative_store"] == "sahool-platform"

            w.mirrored.clear()
            value = {"mm": 12, "advice_receipt_id": receipt.upper()}
            status, body, stored = await w.record(value)
            assert status == 200 and body["persisted"] is True, body
            stamp = stored["advice_audit_receipt"]
            assert stored["advice_receipt_id"] == stamp["event_id"] == receipt
            assert stamp["verified_by"] == "sahool-platform"
            assert stamp["payload_hash"] == await w.admin.fetchval(
                "SELECT payload_hash FROM events WHERE event_id=$1::uuid", receipt
            )
            ((_, mirrored),) = w.mirrored
            assert mirrored["decision_value"] == stored, "the mirror carries the stored value"

            # The same body again is the same record, not a conflict with its own stamp.
            replay = {"decision_id": body["decision_id"], "decision_type": "irrigation"}
            r = await w.client.post(
                RECORD_PATH, json={**replay, "decision_value": value, "field_id": w.field}
            )
            assert r.status_code == 200 and r.json()["replayed"] is True, r.text

            forged_stamp = {**stamp, "event_id": str(uuid.uuid4())}
            blocked = await w.plant(
                {"runtime": "ai_agronomist", "advisory_validation": {"status": "blocked"}}
            )
            planted = {
                "wrong runtime": await w.plant({"runtime": "web"}),
                "wrong actor": await w.plant({"runtime": "ai_agronomist"}, actor="user:forger"),
                "no payload hash": await w.plant({"runtime": "ai_agronomist"}, payload_hash=None),
                "bad payload hash": await w.plant({"runtime": "ai_agronomist"}, payload_hash="x"),
            }
            other_type = await w.admin.fetchval(
                "SELECT emit_event('field.updated','field',$1,$2::uuid,'{}'::jsonb,'system')",
                w.field,
                w.a,
            )
            tenant_level = await w.client.post(
                ADVICE_PATH,
                json={"tenant_id": w.a, "question": "general"},
                headers=_signed(w.a),
            )
            general = tenant_level.json()["receipt_id"]
            assert (await w.record({"advice_receipt_id": general}, field=None))[0] == 200
            cases = {
                "made up": ({"advice_receipt_id": str(uuid.uuid4())}, {}, "receipt_not_persisted"),
                "producer only": (
                    {"decision_provenance": {"producer_id": "ai_agronomist"}},
                    {},
                    "receipt_id_missing",
                ),
                "forged stamp": (
                    {"advice_audit_receipt": forged_stamp},
                    {},
                    "receipt_not_persisted",
                ),
                "other tenant": (
                    {"advice_receipt_id": receipt},
                    {"tenant": w.b, "field": w.field_b},
                    "receipt_not_persisted",
                ),
                "other field": (
                    {"advice_receipt_id": receipt},
                    {"field": w.field2},
                    "field_mismatch",
                ),
                "other type": (
                    {"advice_receipt_id": str(other_type)},
                    {},
                    "receipt_not_persisted",
                ),
                "blocked": ({"advice_receipt_id": blocked, "mm": 999}, {}, "advice_not_verified"),
                "field only inside the value": (
                    {"advice_receipt_id": general, "field_id": w.field},
                    {"field": None},
                    "field_mismatch",
                ),
                "nested other field": (
                    {"advice_receipt_id": receipt, "plan": {"field_id": w.field2}},
                    {},
                    "field_mismatch",
                ),
                **{
                    name: ({"advice_receipt_id": event}, {}, "not_an_advice_receipt")
                    for name, event in planted.items()
                },
            }
            for name, (value, extra, reason) in cases.items():
                w.mirrored.clear()
                status, body, stored = await w.record(value, **extra)
                assert (status, _refusal(body), stored) == (422, reason, None), (name, body)
                assert not w.mirrored, name

    asyncio.run(run())


FAKE = "6f1f8f0e-5d0a-4c55-9d55-0000000a0055"


@pytest.mark.parametrize(
    ("value", "beside"),
    [
        ({"decision_provenance": {"producer_id": "AI_Agronomist"}}, {}),
        ({"decision_provenance": {"producer_id": "sahool-ai-agronomist"}}, {}),
        ({"decision_provenance": {"producer_id": " service:AI-Agronomist "}}, {}),
        ({"decision_provenance": {"evidence_refs": [f"AI_ADVICE:{FAKE}"]}}, {}),
        ({"decision_provenance": {"evidence_refs": f"ai_advice:{FAKE}"}}, {}),
        ({"evidence_refs": [f"ai_advice:{FAKE}"]}, {}),
        ({"evidence_refs": f"kg:1, ai_advice:{FAKE}"}, {}),
        ({"plan": {"steps": [{"advice_receipt_id": FAKE}]}}, {}),
        ({"params": {"Advice-Receipt-Id": FAKE}}, {}),
        ({"created_by": "ai_agronomist"}, {}),
        ({"plan": {"advice_audit_receipt": {"event_id": FAKE}}}, {}),
        ({"mm": 1}, {"advice_receipt_id": FAKE}),
        ({"mm": 1}, {"evidence_refs": [f"ai_advice:{FAKE}"]}),
        ({"mm": 1}, {"provenance": {"producer_id": "ai_agronomist"}}),
        ({"mm": 1}, {"params": {"advice_receipt_id": FAKE}}),
        # Declared fields carry one as well as undeclared ones.
        ({"mm": 1}, {"region": f"ai_advice:{FAKE}"}),
        ({"mm": 1}, {"decision_type": f"ai_advice:{FAKE}"}),
        ({"mm": 1}, {"decision_id": f"ai_advice:{FAKE}"}),
        ({"mm": 1}, {"audit_event": {"persisted": True, "receipt_id": FAKE}}),
    ],
)
def test_no_spelling_of_the_citation_skips_the_check(monkeypatch, value, beside):
    async def run():
        async with _world(monkeypatch) as w:
            status, body, stored = await w.record(value, **beside)
            assert status == 422 and stored is None, (status, body, stored)
            assert body["detail"]["code"].startswith("ADVICE_AUDIT_RECEIPT_"), body

    asyncio.run(run())


def test_auto_persisted_decisions_are_gated_too(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api.routers.decision_record import persist_decision_if_enabled
            from fastapi import HTTPException

            w.act_as(w.a)
            monkeypatch.setenv("SAHOOL_AUTO_PERSIST_DECISIONS", "1")
            receipt = (await w.advise())["receipt_id"]
            for cited, executable in ((FAKE, True), (FAKE, False), (receipt, True)):
                decision_id = "a055_" + uuid.uuid4().hex[:20]
                call = persist_decision_if_enabled(
                    w.acting["user"],
                    decision_id=decision_id,
                    decision_type="irrigation_plan",
                    decision_value={"mm": 1, "advice_receipt_id": cited},
                    field_id=w.field,
                    executable=executable,
                )
                if cited == receipt:
                    assert await call is True
                    assert (await w.stored(decision_id))["advice_audit_receipt"]
                    continue
                with pytest.raises(HTTPException) as refused:
                    await call
                assert refused.value.status_code == 422
                assert await w.stored(decision_id) is None
            # What the row stores beside the value is searched too.
            for beside in ("region", "decision_type"):
                decision_id = "a055_" + uuid.uuid4().hex[:20]
                named = {"decision_type": "irrigation_plan", beside: f"ai_advice:{FAKE}"}
                with pytest.raises(HTTPException) as refused:
                    await persist_decision_if_enabled(
                        w.acting["user"],
                        decision_id=decision_id,
                        decision_value={"mm": 1},
                        field_id=w.field,
                        **named,
                    )
                assert refused.value.status_code == 422
                assert await w.stored(decision_id) is None

    asyncio.run(run())


def test_the_owner_lookup_holds_without_row_level_security(monkeypatch):
    """RLS and the payload's own field hide these two conditions from the routes, so the lookup
    is asked directly, as the schema owner (which bypasses RLS)."""

    async def run():
        async with _world(monkeypatch) as w:
            from api.routers.internal_service import verify_advice_receipt

            from shared.ai.advice_audit_receipt import AdviceReceiptRefused

            assert await w.admin.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            receipt = (await w.advise())["receipt_id"]
            advice = {"runtime": "ai_agronomist"}
            # Each row is stored under w.field and says something else in its payload.
            other_payload = await w.plant({**advice, "field_id": w.field2})
            no_payload_field = await w.plant({**advice, "field_id": None})
            stamped = await verify_advice_receipt(
                w.admin, tenant_id=w.a, field_id=w.field, receipt_id=receipt
            )
            assert stamped["event_id"] == receipt
            for tenant, field, event, reason in (
                (w.b, w.field, receipt, "receipt_not_persisted"),
                (w.a, w.field2, other_payload, "field_mismatch"),
                (w.a, w.field, other_payload, "field_mismatch"),
                (w.a, None, no_payload_field, "field_mismatch"),
                (w.a, w.field, no_payload_field, "field_mismatch"),
            ):
                with pytest.raises(AdviceReceiptRefused) as refused:
                    await verify_advice_receipt(
                        w.admin, tenant_id=tenant, field_id=field, receipt_id=event
                    )
                assert refused.value.reason == reason, (tenant, field, event)

    asyncio.run(run())


def test_advice_about_a_field_that_changed_since_is_not_accepted(monkeypatch):
    """Through the owner's routes: what they record of a change is what the check reads."""

    async def run():
        async with _world(monkeypatch) as w:
            from api import decision_service_client as client
            from fastapi import HTTPException

            w.act_as(w.a)
            seasons = f"/api/v1/fields/{w.field}/seasons"

            async def season(**body):
                r = await w.client.post(seasons, json={"crops": ["wheat"], **body})
                assert r.status_code == 201, r.text[:300]
                return r.json()["season_id"]

            async def edit(season_id, **body):
                r = await w.client.patch(f"{seasons}/{season_id}", json=body)
                assert r.status_code == 200, r.text[:300]

            async def boundary(east):
                ring = [[44.0, 15.0], [east, 15.0], [east, 15.01], [44.0, 15.01], [44.0, 15.0]]
                shape = {"type": "Polygon", "coordinates": [ring]}
                r = await w.client.patch(f"/api/v1/fields/{w.field}", json={"geometry": shape})
                assert r.status_code == 200, r.text[:300]

            async def verdict(receipt):
                """Of the owner lookup when a decision is recorded, and when it is carried out."""
                status, body, _ = await w.record({"advice_receipt_id": receipt})
                since = await w.admin.fetchval(
                    "SELECT occurred_at FROM events WHERE event_id = $1::uuid", receipt
                )
                question = {"field_id": w.field, "occurred_at": since.isoformat()}
                try:
                    await client._require_unchanged_field(question, w.a)
                    later = None
                except HTTPException as refused:
                    assert refused.status_code == 409
                    later = refused.detail
                recorded = None if status == 200 else _refusal(body)
                assert (recorded is None) == (later is None), (recorded, later)
                if later is None:
                    return []
                assert recorded == later["error"] == later["reason"] == "field_changed_since_advice"
                return later["changed"]

            first = await season(sowing_date="2026-11-01")
            await boundary(44.01)
            receipt = (await w.advise())["receipt_id"]
            assert await verdict(receipt) == []
            # Notes, targets and a simulated yield are not what the advice was about.
            await edit(first, notes_ar="ملاحظة", target_yield_kg_ha=4000)
            await w.admin.execute(
                "UPDATE seasons SET sim_yield_kg_ha = 3000 WHERE season_id = $1", first
            )
            # Neither is a change of another field, nor the same field id of another tenant.
            await w.admin.execute(
                "INSERT INTO field_geometry_history (tenant_id, field_id, revision, geometry)"
                " VALUES ($1::uuid, $2, 1, '{}'), ($3::uuid, $4, 9, '{}')",
                w.a,
                w.field2,
                w.b,
                w.field,
            )
            assert await verdict(receipt) == []

            asked = 0
            for change in (
                lambda: edit(first, crops=["maize"]),
                lambda: edit(first, cultivar="another"),
                lambda: edit(first, sowing_date="2026-11-09"),
                lambda: edit(first, irrigation_type="drip"),
                lambda: edit(first, status="closed"),
                lambda: season(sowing_date="2026-12-01"),
                lambda: boundary(44.02),
            ):
                asked += 1
                receipt = (await w.advise(f"question {asked}"))["receipt_id"]
                assert await verdict(receipt) == [], asked
                await change()
                assert await verdict(receipt) == (["boundary"] if asked == 7 else ["season"]), asked

    asyncio.run(run())


def test_another_users_receipt_for_the_same_field_is_accepted(monkeypatch):
    """Stated in ADR-0055: a receipt belongs to the tenant and the field, not to who asked."""

    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]
            for user in ("one-user", "another-user"):
                status, body, stored = await w.record({"advice_receipt_id": receipt}, user=user)
                assert (status, body["recorded_by"]) == (200, user), body
                assert stored["advice_audit_receipt"]["event_id"] == receipt

    asyncio.run(run())


def test_a_body_too_large_to_check_is_refused_and_prose_is_not(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            nested: dict = {"note": "x" * 1000}
            for _ in range(300):
                nested = {"created_by": nested}
            status, body, stored = await w.record(nested)
            assert (status, stored) == (422, None), body
            assert body["detail"] == {
                "code": "ADVICE_AUDIT_RECEIPT_UNVERIFIED",
                "reason": "body_too_large_to_check",
            }
            value = {"note": "AI-advice: add 10mm next week", "source": "ai_advice: none"}
            status, body, stored = await w.record(value)
            assert (status, stored) == (200, value), body

    asyncio.run(run())


def test_a_stored_irrigation_plan_keeps_or_refuses_its_citation(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]
            w.act_as(w.a)

            async def plan(**beside):
                decision_id = "a055_" + uuid.uuid4().hex[:20]
                body = {
                    "forecast": [{"et0_mm": 5.0, "kc": 1.0}],
                    "soil_texture": "loam",
                    "root_depth_m": 0.6,
                    "field_id": w.field,
                    "decision_id": decision_id,
                    **beside,
                }
                r = await w.client.post("/api/v1/irrigation-plan", json=body)
                return r.status_code, r.json(), await w.stored(decision_id)

            # The calculator alone stores nothing and stays open to any caller.
            status, body, stored = await plan(advice_receipt_id=FAKE)
            assert (status, body["persisted"], stored) == (200, False, None), body

            monkeypatch.setenv("SAHOOL_AUTO_PERSIST_DECISIONS", "1")
            for cited in (
                {"advice_receipt_id": FAKE},
                {"policy": f"ai_advice:{FAKE}"},
                {"forecast": [{"et0_mm": 5.0, "kc": 1.0, "advice_receipt_id": FAKE}]},
                {"advice_receipt_id": receipt, "field_id": w.field2},
            ):
                status, body, stored = await plan(**cited)
                assert (status, stored) == (422, None), (cited, body)
            status, body, stored = await plan(advice_receipt_id=receipt)
            assert (status, body["persisted"]) == (200, True), body
            assert stored["advice_receipt_id"] == receipt
            assert stored["advice_audit_receipt"]["field_id"] == w.field
            row = "SELECT field_id FROM decision_record WHERE decision_id = $1"
            assert await w.admin.fetchval(row, body["decision_id"]) == w.field
            # Without a citation nothing changes: stored, and not as the field's decision.
            status, body, stored = await plan()
            assert status == 200 and stored and "advice_receipt_id" not in stored, body
            assert await w.admin.fetchval(row, body["decision_id"]) is None

    asyncio.run(run())


def test_the_owner_signs_the_stamp_it_stores_and_the_reader_needs_only_the_public_key(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from shared.ai import advice_audit_receipt as contract

    owner = Ed25519PrivateKey.generate()

    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]
            cited = {"advice_receipt_id": receipt}
            _, _, unsigned = await w.record(cited)
            assert "owner_signature" not in unsigned["advice_audit_receipt"], "off by default"

            # Asked to sign and unable to: a 503, and nothing is stored unsigned instead.
            monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
            status, body, stored = await w.record(cited)
            assert (status, stored) == (503, None), body
            assert (await w.record({"mm": 12}))[0] == 200, "a decision without advice is not held"

            monkeypatch.setenv(
                "ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex()
            )
            status, body, stored = await w.record(cited)
            assert status == 200, body
            monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
            monkeypatch.setenv(
                "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
            )
            read = {"tenant_id": w.a, "field_id": w.field}
            assert contract.check_stamped_receipt(stored, **read).receipt_id == receipt
            with pytest.raises(contract.AdviceReceiptRefused):
                contract.check_stamped_receipt(unsigned, **read)

    asyncio.run(run())


def test_an_owner_outage_is_a_retryable_503_that_stores_nothing(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]
            await w.close_pool()
            status, body, stored = await w.record({"advice_receipt_id": receipt})
            assert (status, stored) == (503, None), body
            assert body["detail"]["code"] == "ADVICE_AUDIT_RECEIPT_UNAVAILABLE", body

    asyncio.run(run())


# ── the other owner writes that accept a recommendation or a dispatch ───────────────────────


def test_work_orders_store_only_verified_advice(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            receipt = (await w.advise())["receipt_id"]

            async def order(recommendation, **beside):
                w.act_as(w.a)
                body = {
                    "field_id": w.field,
                    "recommendation": {"action": "irrigation", **recommendation},
                    **beside,
                }
                r = await w.client.post(WORK_ORDER_PATH, json=body)
                count = await w.admin.fetchval(
                    "SELECT count(*) FROM work_orders WHERE tenant_id=$1::uuid", w.a
                )
                return r.status_code, r.json(), count

            fake = {"advice_receipt_id": FAKE, "producer_id": "ai_agronomist"}
            assert (await order(fake))[::2] == (422, 0)
            assert (await order({}, advice_receipt_id=FAKE))[::2] == (422, 0)
            assert (await order({"producer_id": "ai_agronomist"}))[::2] == (422, 0)
            other = {"advice_receipt_id": receipt, "field_id": w.field2}
            assert (await order(other))[::2] == (422, 0)
            for declared in ("evidence_ref", "diagnosis_ref", "crop", "season_id"):
                assert (await order({}, **{declared: f"ai_advice:{FAKE}"}))[::2] == (422, 0)

            status, body, count = await order({"reason": "plain"})
            assert (status, count) == (200, 1) and body["persisted"] is True, body
            status, body, count = await order({"advice_receipt_id": receipt})
            assert (status, count) == (200, 2) and body["persisted"] is True, body
            payload = json.loads(
                await w.admin.fetchval(
                    "SELECT payload::text FROM work_orders WHERE work_order_id=$1::uuid",
                    body["work_order_id"],
                )
            )
            assert payload["advice_receipt_id"] == receipt
            assert payload["advice_audit_receipt"]["event_id"] == receipt

    asyncio.run(run())


def test_dispatch_execute_stores_only_verified_advice(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
            receipt = (await w.advise())["receipt_id"]

            async def dispatch(**extra):
                w.act_as(w.a)
                body = {
                    "recommendation_id": "rec-1",
                    "action_type": "irrigation",
                    "risk_level": "HIGH",
                    "field_id": w.field,
                    **extra,
                }
                r = await w.client.post(DISPATCH_PATH, json=body)
                count = await w.admin.fetchval(
                    "SELECT count(*) FROM dispatch_decisions WHERE tenant_id=$1::uuid", w.a
                )
                return r.status_code, r.json(), count

            assert (await dispatch(params={"advice_receipt_id": FAKE}))[::2] == (422, 0)
            assert (await dispatch(advice_receipt_id=FAKE))[::2] == (422, 0)
            for declared in ("recommendation_id", "action_type", "command", "device_id"):
                refused = await dispatch(**{declared: f"ai_advice:{FAKE}"})
                assert refused[::2] == (422, 0), (declared, refused)
            for guardrail in ("risk_level", "deficit_salinity_risk"):
                refused = await dispatch(**{guardrail: f"ai_advice:{FAKE}"})
                assert refused[::2] == (422, 0), (guardrail, refused)
            assert (await dispatch(params={"mm": 3}))[::2] == (200, 1)
            status, body, count = await dispatch(params={"advice_receipt_id": receipt})
            assert (status, count) == (200, 2), body
            assert body["advice_audit_receipt"]["event_id"] == receipt
            # The command is not stored, so the event and the mirrored command keep the citation.
            event = json.loads(
                await w.admin.fetchval(
                    "SELECT payload::text FROM events WHERE tenant_id=$1::uuid"
                    " AND entity_type='dispatch_decision' AND entity_id=$2",
                    w.a,
                    body["decision_id"],
                )
            )
            command = w.mirrored[-1][1]["command"]
            for kept in (event, command):
                assert kept["advice_receipt_id"] == receipt
                assert kept["advice_audit_receipt"] == body["advice_audit_receipt"]
            # A persisted receipt named by the recommendation id is verified and kept too.
            status, body, count = await dispatch(recommendation_id=f"ai_advice:{receipt}")
            assert (status, count) == (200, 3), body
            assert body["advice_audit_receipt"]["event_id"] == receipt

    asyncio.run(run())


# ── advisor approvals: receipt at storage, at approve and at resume ─────────────────────────


@asynccontextmanager
async def _advisor(monkeypatch, world, *, advice_status=None):
    """The real advisor app calling the real platform app; retrieval and the context pack are
    canned. ``advice_status`` answers the advice event instead of the owner (an outage)."""
    from services.ai_agronomist import agent_stores
    from services.ai_agronomist import ai_evidence_runtime as runtime
    from services.ai_agronomist import main as advisor
    from tests_v9.test_advisor_request_replay import ReplayRedis

    real_client = httpx.AsyncClient
    platform = httpx.ASGITransport(app=world.main.app, raise_app_exceptions=False)
    outage = {"status": advice_status}
    pack = {
        "projection_mode": "read_only",
        "canonical_field_state": {
            "schema_version": "canonical_field_state.v1",
            "field_id": world.field,
        },
        "ai_context_pack": {
            "field_id": world.field,
            "tenant_id": world.a,
            "ai_policy_envelope": {
                "contract": "sahool.ai_policy_envelope",
                "contract_version": 2,
                "version": "v52",
                "tenant_id": world.a,
                "policy_mode": "local_only",
                "allowed_tools": ["schedule_irrigation"],
                "external_llm_allowed": False,
                "external_tts_allowed": False,
                "ai_generation_allowed": False,
            },
        },
    }

    class Upstreams(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            path = request.url.path
            if path == ADVICE_PATH and outage["status"]:
                return httpx.Response(outage["status"], json={}, request=request)
            if path.startswith("/internal/fields/") and "canonical" in request.url.params:
                return httpx.Response(200, json=pack, request=request)
            if path.startswith("/internal/"):
                return await platform.handle_async_request(request)
            return httpx.Response(200, json={"annotations": [], "edges": []}, request=request)

    monkeypatch.setattr(runtime, "AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
    runtime.TENANT_POLICY.set_policy(
        world.a,
        {
            "ai_generation_allowed": False,
            "allowed_capabilities": ["can_read_field_data", "can_send_recommendations"],
        },
    )
    monkeypatch.setattr(advisor, "_APPROVAL_STORE", agent_stores.InMemoryApprovalStore())
    monkeypatch.setattr(advisor, "_AUDIT_STORE", agent_stores.InMemoryAuditStore())
    monkeypatch.setattr(
        advisor,
        "_ADVISOR_REQUEST_STORE",
        agent_stores.RedisAdvisorRequestStore(ReplayRedis()),
    )
    async with real_client(
        transport=httpx.ASGITransport(app=advisor.app), base_url="http://advisor"
    ) as client:
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real_client(**{**kw, "transport": Upstreams()})
        )

        async def ask(key, field=None):
            r = await client.post(
                "/v1/chat",
                headers={
                    "X-Tenant-Id": world.a,
                    "X-User-Id": "farmer-1",
                    **({"Idempotency-Key": key} if key else {}),
                },
                json={
                    "question": "schedule it",
                    "field_id": world.field,
                    "tool_calls": [
                        {
                            "tool": "schedule_irrigation",
                            "params": {"field_id": field or world.field, "plan": "12 mm"},
                        }
                    ],
                },
            )
            assert r.status_code == 200, r.text[:500]
            return r.json()

        async def decide(action, approval_id, **sent):
            body = (
                {"approval_id": approval_id}
                if action == "resume"
                else {"approval": {"id": approval_id, **sent}}
            )
            r = await client.post(
                f"/v1/approvals/{action}",
                headers={"X-Tenant-Id": world.a, "X-User-Id": "agro-7", "X-User-Role": "expert"},
                json=body,
            )
            return r.status_code, r.json()

        try:
            yield advisor, ask, decide, outage
        finally:
            monkeypatch.setattr(httpx, "AsyncClient", real_client)


def test_an_approval_carries_its_receipt_and_is_verified_twice(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w, _advisor(monkeypatch, w) as (app, ask, decide, _):
            answer = await ask("k1")
            receipt = answer["audit_event"]["receipt_id"]
            (pending,) = answer["pending_approvals"]
            assert pending["advice_receipt"]["receipt_id"] == receipt
            assert app._APPROVAL_STORE.get(pending["id"])["advice_receipt"]["field_id"] == w.field
            assert "approvals_withheld" not in answer
            digest = await w.admin.fetchval(
                "SELECT payload->>'answer_digest' FROM events WHERE event_id=$1::uuid", receipt
            )
            assert digest == hashlib.sha256(answer["answer_ar"].encode()).hexdigest()
            assert await ask("k1") == answer, "a keyed replay answers the same approval"
            assert len(app._APPROVAL_STORE.list_pending()) == 1

            status, body = await decide("approve", pending["id"])
            assert status == 200, body
            assert body["resume"]["advice_audit_receipt"]["event_id"] == receipt
            status, body = await decide("resume", pending["id"])
            assert status == 200 and body["status"] == "resumed", body
            assert body["resume"]["advice_audit_receipt"]["event_id"] == receipt
            assert (await decide("resume", pending["id"]))[1]["replayed"] is True

            # An unkeyed request still stores none, and another field is not this advice's.
            assert not (await ask(None))["pending_approvals"]
            crossed = await ask("k-field", field=w.field2)
            assert not crossed["pending_approvals"]
            assert crossed["approvals_withheld"]["reason"] == "advice_receipt_field_mismatch"
            assert len(app._APPROVAL_STORE.list_pending()) == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "reason"),
    [(503, "advice_receipt_not_persisted"), (502, "advice_receipt_unconfirmed")],
)
def test_no_persisted_receipt_no_stored_approval(monkeypatch, status, reason):
    async def run():
        async with (
            _world(monkeypatch) as w,
            _advisor(monkeypatch, w, advice_status=status) as (app, ask, _, outage),
        ):
            answer = await ask("k1")
            assert answer["status"] == "ok" and answer["answer_ar"], "the chat still answers"
            assert answer["pending_approvals"] == []
            assert app._APPROVAL_STORE.list_pending() == []
            (call,) = answer["tool_calls"]
            assert (call["outcome"], call["reason"]) == ("failed", reason)
            assert "approval_id" not in call
            withheld = answer["approvals_withheld"]
            assert (withheld["count"], withheld["reason"]) == (1, reason)
            assert withheld["retryable"] is True
            assert withheld["retry_with"] == "new_idempotency_key"
            # The tool audit never says a pending approval exists.
            outcomes = [r["outcome"] for r in app._AUDIT_STORE.recent(tenant_id=w.a)]
            assert outcomes == ["failed"], outcomes

            # The owner is back: the same key replays, a new key stores the approval.
            outage["status"] = None
            assert await ask("k1") == answer
            assert len((await ask("k2"))["pending_approvals"]) == 1

    asyncio.run(run())


def test_approve_and_resume_fail_closed_without_a_verified_receipt(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w, _advisor(monkeypatch, w) as (app, ask, decide, _):
            (pending,) = (await ask("k1"))["pending_approvals"]
            blocked = await w.plant(
                {"runtime": "ai_agronomist", "advisory_validation": {"status": "blocked"}}
            )
            receipt = pending["advice_receipt"]
            cases = {
                "legacy": (None, 409, "approval_stored_without_receipt"),
                "made up": ({**receipt, "receipt_id": FAKE}, 409, "receipt_not_persisted"),
                "other field": ({**receipt, "field_id": w.field2}, 409, "field_mismatch"),
                "blocked": ({**receipt, "receipt_id": blocked}, 409, "advice_not_verified"),
            }
            for name, (stored_receipt, status, reason) in cases.items():
                for action, state in (
                    ("approve", "pending"),
                    ("resume", "approved"),
                    ("resume", "resumed"),
                ):
                    record = {
                        **pending,
                        "id": f"apr_{uuid.uuid4().hex}",
                        "status": state,
                        "resumed_by": "agro-7",
                    }
                    record.pop("advice_receipt")
                    if stored_receipt is not None:
                        record["advice_receipt"] = stored_receipt
                    app._APPROVAL_STORE.create(record)
                    got, body = await decide(action, record["id"])
                    assert (got, _refusal(body)) == (status, reason), (name, action, state, body)
                    assert app._APPROVAL_STORE.get(record["id"])["status"] == state

            # A client cannot attach a receipt to a record that has none, nor swap one.
            # Denying needs no receipt: it lets nothing through.
            legacy = {**pending, "id": "apr_legacy"}
            legacy.pop("advice_receipt")
            app._APPROVAL_STORE.create(legacy)
            status, body = await decide("approve", "apr_legacy", advice_receipt=receipt)
            assert (status, _refusal(body)) == (409, "approval_stored_without_receipt")
            assert (await decide("deny", "apr_legacy"))[0] == 200

            # A signed stamp and no public key to check it: this service's settings, so retryable.
            seed = "5a" * 32
            monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", seed)
            status, body = await decide("approve", pending["id"])
            assert status == 503, body
            assert _refusal(body) == "receipt_signature_configuration_unavailable"
            assert app._APPROVAL_STORE.get(pending["id"])["status"] == "pending"
            monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")

            # The owner cannot answer: retryable, and the approval stays pending.
            await w.close_pool()
            status, body = await decide("approve", pending["id"])
            assert status == 503, body
            assert body["detail"]["code"] == "ADVICE_AUDIT_RECEIPT_UNAVAILABLE"
            assert app._APPROVAL_STORE.get(pending["id"])["status"] == "pending"

    asyncio.run(run())
