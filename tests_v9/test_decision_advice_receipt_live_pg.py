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
from datetime import UTC, date, datetime, timedelta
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
from tests_v9.test_agronomic_settings_live_pg import farm_of, forget  # noqa: E402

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
            from api.persisted_canonical_repositories import field_material_digest

            from shared.ai.advice_audit_receipt import advice_fingerprint

            question = "asked on two days"
            asked = InternalAIAdviceEventRequest(
                tenant_id=w.a,
                field_id=w.field,
                question=question,
                evidence_ids=[f"field-state:{w.field}"],
            )
            digest = await field_material_digest(w.admin, tenant_id=w.a, field_id=w.field)
            fingerprint = advice_fingerprint(
                asked, actor_id="service:ai_agronomist", field_digest=digest
            )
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


class _Field:
    """What a person does with the field of ``w`` through the routes, and what is said of advice."""

    def __init__(self, w):
        self.w, self.seasons = w, f"/api/v1/fields/{w.field}/seasons"
        w.act_as(w.a)

    async def season(self, **body):
        r = await self.w.client.post(self.seasons, json={"crops": ["wheat"], **body})
        assert r.status_code == 201, r.text[:300]
        return r.json()["season_id"]

    async def edit(self, season_id, **body):
        r = await self.w.client.patch(f"{self.seasons}/{season_id}", json=body)
        assert r.status_code == 200, r.text[:300]

    async def patch(self, **body):
        r = await self.w.client.patch(f"/api/v1/fields/{self.w.field}", json=body)
        assert r.status_code == 200, r.text[:300]

    async def boundary(self, east, *, start=0):
        corners = [[44.0, 15.0], [east, 15.0], [east, 15.01], [44.0, 15.01]]
        corners = corners[start:] + corners[:start]
        await self.patch(geometry={"type": "Polygon", "coordinates": [[*corners, corners[0]]]})

    async def unread_boundary(self, east):
        """A boundary stored without its shape, as one that PostGIS could not read."""
        ring = [[44.0, 15.0], [east, 15.0], [east, 15.01], [44.0, 15.0]]
        async with self.w.admin.transaction():
            await self.w.admin.execute("SET LOCAL session_replication_role = 'replica'")
            await self.w.admin.execute(
                "UPDATE fields SET geom = NULL, geometry = $2::jsonb WHERE field_id = $1",
                self.w.field,
                json.dumps({"type": "Polygon", "coordinates": [ring]}),
            )

    async def carried_out(self, receipt, *, field=None, tenant=None, **said):
        """The answer decision-service gets when the decision is to be carried out."""
        from api import decision_service_client as client
        from fastapi import HTTPException

        question = {"receipt_id": receipt, "field_id": field or self.w.field, **said}
        try:
            self.until = await client._require_unchanged_field(question, tenant or self.w.a)
            return None
        except HTTPException as refused:
            return refused.status_code, refused.detail

    async def verdict(self, receipt):
        """When the decision is recorded and when it is carried out: never one without the other."""
        status, body, _ = await self.w.record({"advice_receipt_id": receipt})
        later = await self.carried_out(receipt)
        if status == 200:
            assert later is None, later
            return None
        assert status == 422 and later == (409, body["detail"]), (status, body, later)
        assert "اطلب نصيحةً جديدة" in body["detail"]["message_ar"]
        return _refusal(body)


CHANGED = "field_changed_since_advice"


def test_advice_about_a_field_that_changed_since_is_not_accepted(monkeypatch):
    """Every material change of the field and nothing else, whatever event or history it left."""

    async def run():
        async with _world(monkeypatch) as w:
            f = _Field(w)
            first = await f.season(sowing_date="2026-11-01")
            await f.boundary(44.01)
            await f.patch(crop="wheat", irrigation_type="drip")
            receipt = (await w.advise())["receipt_id"]
            assert await f.verdict(receipt) is None

            async def stored_unrounded():
                """The same ground, as a row written before the API rounded and dropped repeats."""
                ring = [[44.0000000004, 15.0], [44.01, 15.0], [44.01, 15.0], [44.01, 15.01]]
                ring = [*ring, [44.0, 15.01], ring[0]]
                await w.admin.execute(
                    "UPDATE fields SET geometry = $2::jsonb WHERE field_id = $1",
                    w.field,
                    json.dumps({"type": "Polygon", "coordinates": [ring]}),
                )

            # What says nothing new about the field: the same again, and what advice is not about.
            for same in (
                lambda: f.boundary(44.01),
                lambda: f.boundary(44.01, start=2),
                stored_unrounded,
                lambda: f.edit(first, crops=["wheat"]),
                lambda: f.patch(crop="wheat", irrigation_type="drip", description="بئر جديدة"),
                lambda: f.edit(first, notes_ar="ملاحظة", target_yield_kg_ha=4000),
                # A cultivar nobody named is the same however its absence is written.
                lambda: w.admin.execute(
                    "UPDATE seasons SET cultivar = '  ' WHERE season_id = $1", first
                ),
                lambda: f.season(
                    crops=["maize"], sowing_date="2027-05-01", initial_status="planned"
                ),
                lambda: w.admin.execute(
                    "UPDATE seasons SET sim_yield_kg_ha = 3000 WHERE season_id = $1", first
                ),
                lambda: w.admin.execute(
                    "UPDATE fields SET crop = 'maize' WHERE field_id = $1", w.field2
                ),
            ):
                await same()
                # Asked each time: a later change writes over what an earlier one left.
                assert await f.verdict(receipt) is None

            for number, change in enumerate(
                (
                    lambda: f.patch(crop="maize"),
                    lambda: f.patch(irrigation_type="flood"),
                    lambda: f.boundary(44.02),
                    lambda: f.boundary(44.0201),  # eleven metres
                    lambda: f.unread_boundary(44.03),
                    lambda: f.unread_boundary(44.04),
                    lambda: f.edit(first, crops=["maize"]),
                    lambda: f.edit(first, crops=["maize", "beans"]),
                    lambda: f.edit(first, crops=["beans", "maize"]),  # the first one leads
                    lambda: f.edit(first, cultivar="another"),
                    lambda: f.edit(first, sowing_date="2026-11-09"),
                    lambda: f.edit(first, irrigation_type="drip"),
                    # Best effort: an event that never arrived does not hide the edit.
                    lambda: w.admin.execute(
                        "UPDATE seasons SET cultivar = 'silent' WHERE season_id = $1", first
                    ),
                    lambda: f.edit(first, status="closed"),
                    lambda: f.season(sowing_date="2026-12-01"),
                    lambda: f.season(sowing_date="2026-12-01"),  # another season, said alike
                )
            ):
                receipt = (await w.advise(f"question {number}"))["receipt_id"]
                assert await f.verdict(receipt) is None, number
                await change()
                assert await f.verdict(receipt) == CHANGED, number

            # A field that is gone is no field at all, let alone the same one.
            receipt = (await w.advise("before the end"))["receipt_id"]
            assert await f.carried_out(receipt) is None
            await w.admin.execute("DELETE FROM seasons WHERE field_id = $1", w.field)
            r = await w.client.delete(f"/api/v1/fields/{w.field}")
            assert r.status_code == 200, r.text[:300]
            status, detail = await f.carried_out(receipt)
            assert (status, detail["reason"]) == (409, CHANGED)

    asyncio.run(run())


class _Lab:
    """Soil analyses of the field of ``w`` through the lab's routes, on the platform's own role."""

    def __init__(self, w):
        self.w = w

    async def _post(self, path, body, *, tenant=None, user="live-owner"):
        self.w.act_as(tenant or self.w.a, user)
        r = await self.w.client.post(f"/api/v1/lab/{path}", json=body)
        assert r.status_code == 200, r.text[:300]
        return r.json()

    async def sample(self, *, field=None, tenant=None, **values):
        """A sample with a result nobody has approved yet."""
        body = {"field_id": field or self.w.field, "kind": "soil", "latitude": 15.0}
        body |= {"longitude": 44.0, "depth_cm_from": 0, "depth_cm_to": 30}
        made = await self._post(
            "samples", body | {"sampled_on": str(date.today() - timedelta(days=9))}, tenant=tenant
        )
        await self.result(made["sample_id"], tenant=tenant, **(values or {"ph": 7.1}))
        return made["sample_id"]

    async def result(self, sample, *, tenant=None, **values):
        seen = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        body = {"sample_id": sample, "observed_at": seen, **values}
        await self._post("soil-results", body, tenant=tenant)

    async def corrected(self, sample, **values):
        """Another value for what is published: it takes its place, and waits for its own review."""
        await self.set("lab_samples", sample, "status = 'published'")  # soil-service is not here
        rows = await self.w.admin.fetch(
            "SELECT analyte, result_id::text AS id FROM soil_lab_results"
            " WHERE sample_id = $1 AND quality_status = 'approved'",
            sample,
        )
        named = {row["analyte"]: row["id"] for row in rows}
        await self.result(sample, supersedes_result_ids=named, correction_reason="typo", **values)

    async def review(self, sample, target="approved", *, tenant=None):
        path = f"samples/{sample}/transition"
        await self._post(path, {"target_status": target}, tenant=tenant, user="a-reviewer")

    async def approved(self, *, tenant=None, **named):
        sample = await self.sample(tenant=tenant, **named)
        await self.review(sample, tenant=tenant)
        return sample

    async def set(self, table, sample, change):
        """What no route does in place, written past them by the schema owner."""
        done = await self.w.admin.execute(
            f"UPDATE {table} SET {change} WHERE sample_id = $1", sample
        )
        assert done != "UPDATE 0"


@asynccontextmanager
async def _lab_world(monkeypatch):
    async with _world(monkeypatch) as w:
        try:
            yield w, _Field(w), _Lab(w)
        finally:  # a result keeps its sample from being deleted with the field
            for table in ("soil_lab_results", "lab_samples"):
                await w.admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", [w.a, w.b]
                )


def test_advice_is_void_once_the_approved_soil_results_of_its_field_changed(monkeypatch):
    """The advisor reads them, so a result approved, corrected or withdrawn since is a change."""

    async def run():
        async with _lab_world(monkeypatch) as (w, f, lab):
            receipt = (await w.advise("no analysis"))["receipt_id"]
            sample = await lab.sample(ph=7.1)  # entered and not approved: no advice reads it
            assert await f.verdict(receipt) is None
            for others in ({"field": w.field2}, {"field": w.field_b, "tenant": w.b}):
                await lab.approved(**others)
                assert await f.verdict(receipt) is None, others
            await lab.review(sample)
            assert await f.verdict(receipt) == CHANGED

            # Approved again, by another person or later, or published: the value is the same.
            receipt = (await w.advise("analysed"))["receipt_id"]
            await lab.review(sample)
            await lab.set(
                "soil_lab_results", sample, "approved_at = now(), approved_by = 'another'"
            )
            await lab.set("lab_samples", sample, "status = 'published', updated_at = now()")
            assert await f.verdict(receipt) is None

            # A correction takes the approved value away at once, and brings its own when approved.
            await lab.corrected(sample, ph=6.2)
            assert await f.verdict(receipt) == CHANGED
            between = (await w.advise("being corrected"))["receipt_id"]
            assert await f.verdict(between) is None
            await lab.review(sample)
            assert await f.verdict(between) == CHANGED

            other = await lab.approved(ph=7.4)
            receipt = (await w.advise("a second sample"))["receipt_id"]
            await lab.corrected(other, ph=6.3)
            await lab.review(other, "rejected")  # and with it the whole sample
            assert await f.verdict(receipt) == CHANGED
            other = await lab.approved(ph=7.5)
            receipt = (await w.advise("measured again"))["receipt_id"]
            other = await lab.approved(ph=7.5)  # the same number, and another measurement
            assert await f.verdict(receipt) == CHANGED
            for number, (table, change) in enumerate(
                (
                    ("soil_lab_results", "value_json = '6.4'"),
                    # The first new unit also lets an older result of the old one be seen again.
                    ("soil_lab_results", "unit = 'another'"),
                    ("soil_lab_results", "unit = 'a third'"),
                    ("soil_lab_results", "method_code = 'another'"),
                    ("soil_lab_results", "analyte = 'another'"),
                    ("lab_samples", "sampled_on = sampled_on - 1"),
                    ("lab_samples", "depth_cm_from = 5"),
                    ("lab_samples", "depth_cm_to = 60"),
                    ("lab_samples", """sampling_origin = '{"zone_id": "z-1"}'"""),
                    # Rejected after it was approved.
                    ("soil_lab_results", "quality_status = 'rejected'"),
                )
            ):
                receipt = (await w.advise(f"soil {number}"))["receipt_id"]
                assert await f.verdict(receipt) is None, number
                await lab.set(table, other, change)
                assert await f.verdict(receipt) == CHANGED, number

    asyncio.run(run())


def test_the_order_and_the_number_of_soil_results_hide_nothing(monkeypatch):
    async def run():
        async with _lab_world(monkeypatch) as (w, f, _lab):
            from api import persisted_canonical_repositories as repositories

            # More of them than the advisor's own list holds; the last is behind all the others.
            count = 300
            await w.admin.execute(
                "INSERT INTO lab_samples (sample_id, tenant_id, field_id, kind, latitude,"
                " longitude, sampled_on, depth_cm_from, depth_cm_to, status, created_by,"
                " sampling_origin) SELECT $1 || n, $2::uuid, $1, 'soil', 15, 44, CURRENT_DATE - 9,"
                " 0, 30, 'approved', 'seed', jsonb_build_object('zone_id', 'z' || to_char(n, '0000'))"
                " FROM generate_series(1, $3::int) n",
                w.field,
                w.a,
                count,
            )
            await w.admin.execute(
                "INSERT INTO soil_lab_results (result_id, tenant_id, sample_id, analyte, value_json,"
                " quality_status, observed_at, approved_by, approved_at) SELECT gen_random_uuid(),"
                " tenant_id, sample_id, 'ph', '7.1', 'approved', now() - interval '1 day', 'r', now()"
                " FROM lab_samples WHERE tenant_id = $1::uuid",
                w.a,
            )
            receipt = (await w.advise())["receipt_id"]
            read = repositories._advisor_soil_rows

            async def backwards(*args, **kwargs):  # as another collation of the database might
                return list(reversed(await read(*args, **kwargs)))

            with monkeypatch.context() as patched:
                patched.setattr(repositories, "_advisor_soil_rows", backwards)
                assert await f.verdict(receipt) is None
            await w.admin.execute(
                "UPDATE soil_lab_results SET value_json = '6.0' WHERE sample_id = $1",
                f"{w.field}{count}",
            )
            assert await f.verdict(receipt) == CHANGED

    asyncio.run(run())


def test_soil_results_that_cannot_be_read_are_not_no_soil_results(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api import persisted_canonical_repositories as repositories

            f = _Field(w)
            receipt = (await w.advise())["receipt_id"]
            assert await f.verdict(receipt) is None

            async def unreadable(conn, **_):
                return await conn.fetch("SELECT no_such_column FROM soil_lab_results")

            monkeypatch.setattr(repositories, "_advisor_soil_rows", unreadable)
            assert await f.carried_out(receipt) == (503, "advice_field_check_unavailable")
            status, _, stored = await w.record({"advice_receipt_id": receipt})
            assert (status, stored) == (503, None)
            # Nor is it advice about a field without analyses.
            path = f"/internal/fields/{w.field}/state"
            r = await w.client.get(
                path,
                params={"tenant_id": w.a, "ai_context": "true"},
                headers=_signed(w.a, method="GET", path=path),
            )
            assert r.status_code == 503, r.text[:300]
            body = {"tenant_id": w.a, "field_id": w.field, "question": "unread"}
            r = await w.client.post(ADVICE_PATH, json=body, headers=_signed(w.a))
            assert r.status_code == 503 and await w.events("unread") == 0, r.text[:300]

    asyncio.run(run())


def test_advice_older_than_the_farm_allows_is_not_carried_out(monkeypatch):
    """ADR-0064: the farm's own age limit, for the work that is being done, before it starts."""

    async def run():
        async with _world(monkeypatch) as w:
            from api.persisted_canonical_repositories import field_material_digest

            f = _Field(w)
            digest = await field_material_digest(w.admin, tenant_id=w.a, field_id=w.field)
            told = {"runtime": "ai_agronomist", "field_material_digest": digest}
            old = await w.plant(told, days_ago=1)  # a few seconds over 24 hours
            fresh = await w.plant(told)

            farm = await farm_of(w.admin, w.a, w.field)
            await w.admin.execute(
                "INSERT INTO farms (farm_id, name, tenant_id) VALUES ('fm-' || $1, 'b', $1::uuid)",
                w.a,
            )

            async def allow(kind, hours, *, on=farm):
                (item,) = [
                    s
                    for s in (
                        await w.client.get("/api/v1/settings", params={"farm_id": on})
                    ).json()["settings"]
                    if s["key"] == f"advice_max_age_hours.{kind}"
                ]
                value = {"value": hours, "decided_by": "Dr A., report 12"} if hours else {}
                body = {"scope": "farm", "key": item["key"], "value": value}
                body |= {"farm_id": on, "expected_version": item["version"]}
                r = await w.client.put("/api/v1/settings", json=body)
                assert r.status_code == 200, r.text[:300]

            async def spoil():
                await w.admin.execute(
                    "UPDATE settings SET value = jsonb_set(value, '{value,value}', '900')"
                    " WHERE tenant_id = $1::uuid AND key LIKE 'fs1:%' AND value -> 'value' <> '{}'",
                    w.a,
                )

            irrigation = {"operations": [{"operation_type": "irrigation"}]}
            soil = {"operations": [{"decision_type": "soil"}]}

            async def refused(receipt, said):
                answer = await f.carried_out(receipt, **said)
                if answer is None:
                    return False
                assert answer[0] == 409, answer
                assert answer[1]["reason"] == "advice_older_than_farm_limit"
                assert "إعدادات المزرعة (24 ساعة)" in answer[1]["message_ar"]
                return True

            async def nothing_else_waits():
                """A stop, for which decision-service names no work, and a run that is over."""
                from api.decision_service_client import asked_advice_refusal

                assert await f.carried_out(old, operations=[]) is None
                over = {"receipt_id": old, "field_id": w.field, **irrigation}
                assert await asked_advice_refusal(w.admin, over, w.a, starting=False) is None

            await allow("irrigation", 5, on=f"fm-{w.a}")
            assert not await refused(old, irrigation), "unset, and another farm's limit"
            await allow("irrigation", 24)
            assert await refused(old, irrigation) and not await refused(fresh, irrigation)
            given = await w.admin.fetchval(
                "SELECT occurred_at FROM events WHERE event_id = $1::uuid", fresh
            )
            assert f.until == given + timedelta(hours=24), "for the claim, by the farm's limit"
            assert not await refused(old, soil), "nothing was set for the soil"
            assert f.until is None
            await nothing_else_waits()
            assert await refused(old, {}), "an older decision-service does not name the work"
            await allow("soil", 48)
            assert not await refused(old, soil) and await refused(old, irrigation)
            await allow("irrigation", None)
            assert not await refused(old, irrigation)

            # What is stored and not understood is not unset: nobody decides without it.
            await allow("irrigation", 24)
            await spoil()
            unread = (503, "advice_field_check_unavailable")
            assert await f.carried_out(fresh, **irrigation) == unread
            await nothing_else_waits()
            # It stops the work it is for and no other; work that nobody named may be that work.
            await w.admin.execute("DELETE FROM settings WHERE tenant_id = $1::uuid", w.a)
            await allow("pesticides", 24)
            await spoil()
            spraying = {"operations": [{"operation_type": "pesticides"}]}
            assert await f.carried_out(fresh, **spraying) == unread
            assert await f.carried_out(fresh) == unread
            assert not await refused(old, irrigation)
            await allow("irrigation", 24)
            assert await refused(old, irrigation) and not await refused(fresh, irrigation)
            await w.admin.execute("DELETE FROM settings WHERE tenant_id = $1::uuid", w.a)
            assert not await refused(old, irrigation)
            await forget(w.admin, w.a)

    asyncio.run(run())


def test_the_same_question_after_a_change_is_new_advice(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            f = _Field(w)
            void = (await w.advise())["receipt_id"]
            await f.patch(crop="maize")
            assert await f.verdict(void) == CHANGED
            again = await w.advise()
            assert again["deduplicated"] is False and again["receipt_id"] != void
            assert await f.verdict(again["receipt_id"]) is None
            assert (await w.advise())["receipt_id"] == again["receipt_id"]

    asyncio.run(run())


def test_advice_is_about_the_field_as_the_advisor_read_it(monkeypatch):
    """A change between that reading and the recording voids the advice; one without a change does
    not, so the two readings of the platform agree."""

    async def run():
        async with _world(monkeypatch) as w:
            f = _Field(w)
            await f.boundary(44.01)
            await f.season(sowing_date="2026-11-01")
            path = f"/internal/fields/{w.field}/state"

            async def read():
                r = await w.client.get(
                    path,
                    params={"tenant_id": w.a, "canonical": "true", "ai_context": "true"},
                    headers=_signed(w.a, method="GET", path=path),
                )
                assert r.status_code == 200, r.text[:300]
                return r.json()["field_material_digest"]

            digest = await read()
            told = (await w.advise("told", field_material_digest=digest))["receipt_id"]
            untold = (await w.advise("not told"))["receipt_id"]
            stored = await w.admin.fetch(
                "SELECT payload->>'field_material_digest' AS digest FROM events"
                " WHERE event_id = ANY($1::uuid[])",
                [told, untold],
            )
            assert [row["digest"] for row in stored] == [digest, digest]
            assert await f.verdict(told) is None

            await f.patch(irrigation_type="drip")
            late = (await w.advise("read before", field_material_digest=digest))["receipt_id"]
            assert await f.verdict(late) == CHANGED
            now = (await w.advise("read after", field_material_digest=await read()))["receipt_id"]
            assert await f.verdict(now) is None

    asyncio.run(run())


def test_the_advisor_hands_back_the_field_it_read_and_shows_it_to_nobody(monkeypatch):
    """The field changes after the platform answered the advisor and before the advice is stored."""

    async def run():
        async with _world(monkeypatch) as w, _advisor(monkeypatch, w) as (_app, ask, _, _):
            await _Field(w).patch(irrigation_type="drip")
            answer = await ask("k-digest")
            receipt = answer["audit_event"]["receipt_id"]
            stored = await w.admin.fetchval(
                "SELECT payload->>'field_material_digest' FROM events WHERE event_id = $1::uuid",
                receipt,
            )
            assert stored and stored not in json.dumps(answer)
            assert await _Field(w).verdict(receipt) == CHANGED
            # Only the platform says what it read: from another the word is dropped, not passed on.
            said = {"ai_context_pack": _context_pack(w), "field_material_digest": "e" * 64}
            answer = await ask(None, state=said)
            assert "e" * 64 not in json.dumps(answer)
            assert await _Field(w).verdict(answer["audit_event"]["receipt_id"]) is None

    asyncio.run(run())


def test_only_advice_shown_to_be_about_this_field_is_accepted(monkeypatch):
    async def run():
        async with _world(monkeypatch) as w:
            from api import decision_service_client as client
            from api.persisted_canonical_repositories import field_material_digest
            from fastapi import HTTPException

            f = _Field(w)
            # Stored before the state of the field was kept with it: nobody can tell, so ask again.
            old = await w.plant({"runtime": "ai_agronomist", "question": "old"})
            assert await f.verdict(old) == "field_state_not_recorded_with_advice"

            receipt = (await w.advise())["receipt_id"]
            for others, reason in (
                ({"field": w.field2}, "field_mismatch"),
                ({"tenant": w.b}, "receipt_not_persisted"),
                ({"tenant": w.b, "field": w.field_b}, "receipt_not_persisted"),
            ):
                status, detail = await f.carried_out(receipt, **others)
                assert (status, detail["reason"]) == (409, reason), others
            status, detail = await f.carried_out(str(uuid.uuid4()))
            assert (status, detail["reason"]) == (409, "receipt_not_persisted")

            # A question that names too little is not answered either.
            for missing in ("receipt_id", "field_id"):
                asked = {"receipt_id": receipt, "field_id": w.field}
                del asked[missing]
                with pytest.raises(HTTPException) as refused:
                    await client._require_unchanged_field(asked, w.a)
                assert refused.value.status_code == 503, missing

            # On a farm nobody was granted, whoever answers sees the field still: farm scope hides
            # it from others, and hidden must not be taken for deleted.
            await w.admin.execute(
                "WITH farm AS (INSERT INTO farms (farm_id, name, tenant_id)"
                " VALUES ($1, $1, $2::uuid) RETURNING farm_id)"
                " UPDATE fields SET farm_id = farm.farm_id FROM farm WHERE field_id = $1",
                w.field,
                w.a,
            )
            monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "true")
            assert await f.carried_out(receipt) is None
            monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE")
            await w.admin.execute("DELETE FROM farms WHERE farm_id = $1", w.field)

            # As the schema owner, past row level security: a field is read in its own tenant only.
            async def digest(tenant, field):
                return await field_material_digest(w.admin, tenant_id=tenant, field_id=field)

            assert await digest(w.b, w.field) is None and await digest(w.a, w.field)
            await f.patch(crop="maize")
            assert await digest(w.a, w.field) != await digest(w.a, w.field2)

            # The database gives no answer: that is no "unchanged".
            await w.close_pool()
            assert await f.carried_out(receipt) == (503, "advice_field_check_unavailable")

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


def test_dispatch_execute_never_stores_even_verified_advice(monkeypatch):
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

            for reference in (FAKE, receipt):
                for location in ("recommendation_id", "action_type", "command", "device_id"):
                    assert (await dispatch(**{location: f"ai_advice:{reference}"}))[::2] == (410, 0)
                assert (await dispatch(params={"advice_receipt_id": reference}))[::2] == (410, 0)
                assert (await dispatch(advice_receipt_id=reference))[::2] == (410, 0)

    asyncio.run(run())


# ── advisor approvals: receipt at storage, at approve and at resume ─────────────────────────


def _context_pack(world) -> dict:
    """The field's context as the platform hands it to the advisor (canned)."""
    return {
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
    }


@asynccontextmanager
async def _advisor(monkeypatch, world, *, advice_status=None):
    """The real advisor app calling the real platform app; retrieval and the context pack are
    canned. ``advice_status`` answers the advice event instead of the owner (an outage)."""
    from api.persisted_canonical_repositories import field_material_digest

    from services.ai_agronomist import agent_stores
    from services.ai_agronomist import ai_evidence_runtime as runtime
    from services.ai_agronomist import main as advisor
    from tests_v9.test_advisor_request_replay import ReplayRedis

    real_client = httpx.AsyncClient
    platform = httpx.ASGITransport(app=world.main.app, raise_app_exceptions=False)
    outage = {"status": advice_status}
    pack = {
        "projection_mode": "read_only",
        "field_material_digest": await field_material_digest(
            world.admin, tenant_id=world.a, field_id=world.field
        ),
        "canonical_field_state": {
            "schema_version": "canonical_field_state.v1",
            "field_id": world.field,
        },
        "ai_context_pack": _context_pack(world),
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

        async def ask(key, field=None, state=None):
            """``state``: the field as another service says it is, in place of the platform."""
            r = await client.post(
                "/v1/chat",
                headers={
                    "X-Tenant-Id": world.a,
                    "X-User-Id": "farmer-1",
                    **({"Idempotency-Key": key} if key else {}),
                    **({"X-Agent-Token": TOKEN} if state else {}),
                },
                json={
                    **({"current_field_state": state} if state else {}),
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


def test_receipt_dependency_changes_require_new_advice(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    async def run():
        async with _world(monkeypatch) as w:
            key = Ed25519PrivateKey.generate()
            monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", key.private_bytes_raw().hex())
            monkeypatch.setenv(
                "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", key.public_key().public_bytes_raw().hex()
            )
            monkeypatch.delenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", raising=False)
            previous = (await w.advise())["receipt_id"]
            monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "r3.6")

            async def renewed(previous, expected):
                status, body, stored = await w.record({"advice_receipt_id": previous})
                assert (status, stored) == (422, None), body
                assert _refusal(body) == expected, body
                current = (await w.advise())["receipt_id"]
                assert current and current != previous
                assert (await w.advise())["receipt_id"] == current
                status, body, stored = await w.record({"advice_receipt_id": current})
                assert status == 200 and stored, body
                return current

            # The profile switches on after issuance. The underlying field is unchanged.
            previous = await renewed(previous, "receipt_dependencies_changed")
            await w.admin.execute(
                "UPDATE fields SET crop='wheat', row_version=row_version+1 WHERE field_id=$1",
                w.field,
            )
            # Crop and active season are covered by the owner's material digest first.
            previous = await renewed(previous, CHANGED)
            try:
                await w.admin.execute(
                    "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, status)"
                    " VALUES ($1, $2::uuid, $3, '[]'::jsonb, CURRENT_DATE, 'active')",
                    "season_" + uuid.uuid4().hex[:12],
                    w.a,
                    w.field,
                )
                previous = await renewed(previous, CHANGED)
                await w.admin.execute(
                    "INSERT INTO soil_lab_tests (test_id, tenant_id, field_id, status, sampled_on, result)"
                    """ VALUES ($1, $2::uuid, $3, 'published', CURRENT_DATE, '{"ph":7.4}'::jsonb)""",
                    "soil_" + uuid.uuid4().hex[:12],
                    w.a,
                    w.field,
                )
                # This legacy lab result is read by the profile. The owner digest
                # uses approved lab_samples/soil_lab_results, a different source.
                await renewed(previous, "receipt_dependencies_changed")
            finally:
                await w.admin.execute("DELETE FROM soil_lab_tests WHERE field_id=$1", w.field)
                await w.admin.execute("DELETE FROM seasons WHERE field_id=$1", w.field)

    asyncio.run(run())
