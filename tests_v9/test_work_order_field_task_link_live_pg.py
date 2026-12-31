"""Recommendation → work order → field task → outcome, over HTTP against a live Postgres (G3).

F-D06: POST /api/v1/work-orders/from-recommendation writes a `work_orders` row (status planned,
field ownership checked) and answers its id, but no `field_tasks` row follows: the work order
never reaches the task list the field crew works from. The fix is an explicit, tenant-scoped,
idempotent step behind WORK_ORDER_FIELD_TASK_LINK_ENABLED (off by default): with the flag off a
request for the task writes nothing and says so; with it on, one task per work order, linked from
the work order (payload.field_task_id) next to its recommendation_id and decision_id.

F-D09: PATCH /api/v1/tasks/{id} with status=completed closes the task and nothing records what
happened in the field, attributed to the recommendation or decision. An administrative close is
not agronomic verification: an outcome is recorded only from an explicit result with its
evidence reference, on the work order the task came from, and the close answer says whether an
outcome was recorded. The work order is never moved to `verified` by a close.

The platform app runs in-process over ASGI, against a migrated Postgres through a NOBYPASSRLS
role (RLS applies). Only the users rows are seeded by the schema owner.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unusable database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("WORK_ORDER_FIELD_TASK_LINK_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    """Import ``module``; under the certification switch a missing one fails the run."""
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
# The module connects as the schema owner and creates its own throwaway NOBYPASSRLS role for the
# request path. On its certifying CI step the owner comes from TEST_DATABASE_ADMIN_URL, so the
# step's TEST_DATABASE_URL never names a privileged role.
DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
RING = [[44.200, 15.300], [44.204, 15.300], [44.204, 15.304], [44.200, 15.304], [44.200, 15.300]]
FLAG = "WORK_ORDER_FIELD_TASK_LINK_ENABLED"


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in ("work_orders", "field_tasks", "fields", "farms", "users"):
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"WORK_ORDER_FIELD_TASK_LINK_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api.routers import fields as fields_router

    return main, fields_router


class _World:
    """Two tenants, each with a manager and a field; the app wired to a NOBYPASSRLS pool."""

    def __init__(self, main, owner, pool, role, client):
        self.main, self.owner, self.pool, self.role, self.client = main, owner, pool, role, client
        self.tenants: dict[str, str] = {}
        self.fields: dict[str, str] = {}
        self.users: dict[str, int] = {}
        self.acting: dict = {"user": None}

    def act_as(self, tenant_key: str, user_role=None):
        from core.canonical_schemas import UserRole, UserSchema

        self.acting["user"] = UserSchema(
            user_id=str(self.users.get(tenant_key, 0)),
            tenant_id=self.tenants[tenant_key],
            role=user_role or UserRole.MANAGER,
            name_ar="u",
        )
        return self.acting["user"]

    async def tasks_of(self, tenant_key: str) -> list:
        return await self.owner.fetch(
            "SELECT task_id::text AS task_id, field_id, task_type, status FROM field_tasks"
            " WHERE tenant_id = $1::uuid",
            self.tenants[tenant_key],
        )

    async def task_events(self, task_id: str) -> list:
        """The task's events in the platform's ``events`` table, and how many stay in the owner's
        outbox undelivered (DATA-01: the platform relays them right after its own write)."""
        rows = await self.owner.fetch(
            "SELECT event_type FROM events WHERE entity_type = 'task' AND entity_id = $1"
            " ORDER BY occurred_at, seq",
            task_id,
        )
        pending = await self.owner.fetchval(
            "SELECT count(*) FROM field_task_event_outbox"
            " WHERE task_id = $1::uuid AND delivered_at IS NULL",
            task_id,
        )
        return [r["event_type"] for r in rows], pending

    async def work_order(self, work_order_id: str):
        row = await self.owner.fetchrow(
            "SELECT status, recommendation_id, payload::text AS payload FROM work_orders"
            " WHERE work_order_id::text = $1",
            work_order_id,
        )
        return None if row is None else {**dict(row), "payload": json.loads(row["payload"])}

    async def create_work_order(self, tenant_key: str, **extra) -> httpx.Response:
        self.act_as(tenant_key)
        body = {
            "field_id": self.fields[tenant_key],
            "recommendation": {
                "id": f"rec-{uuid.uuid4().hex[:8]}",
                "decision_id": f"dec_{uuid.uuid4().hex[:12]}",
                "action": "irrigation",
            },
        }
        headers = extra.pop("headers", None)
        body.update(extra)
        return await self.client.post(
            "/api/v1/work-orders/from-recommendation", json=body, headers=headers
        )


async def _with_world(monkeypatch, scenario):
    main, fields_router = _platform()
    from core.canonical_schemas import UserRole

    owner = await asyncpg.connect(DSN)
    role = None
    if await owner.fetchval(
        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ):
        role = f"g3_rls_{uuid.uuid4().hex[:10]}"
        await owner.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}";'
            f'GRANT sahool_r27_call_platform TO "{role}";'
        )

    async def setup(conn):
        if role:
            await conn.execute(f'SET ROLE "{role}"')

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4, setup=setup)
    monkeypatch.setattr(main, "_DB_POOL", pool)
    # DATA-01 PR-2: the task is written by its owner, field-management-service.
    from tests_v9.field_task_owner_inprocess import install as _owner_in_process

    _owner_in_process(monkeypatch, DSN, role)
    # The per-client minute window is shared by every test in the process; this journey
    # must not spend it for the live tests that follow (as test_farm_access_scope_live_pg).
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)

    async def no_imagery(**_kwargs):
        return None

    monkeypatch.setattr(fields_router, "_kick_imagery_processing", no_imagery)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
            timeout=60,
        ) as client:
            world = _World(main, owner, pool, role, client)
            main.app.dependency_overrides[main.get_current_user] = lambda: world.acting["user"]
            for key in ("a", "b"):
                world.tenants[key] = str(uuid.uuid4())
                world.users[key] = await owner.fetchval(
                    "INSERT INTO users (email, password_hash, full_name, role, tenant_id, active)"
                    " VALUES ($1, 'x', 'manager', 'manager', $2::uuid, true) RETURNING id",
                    f"g3.{uuid.uuid4().hex[:8]}@example.org",
                    world.tenants[key],
                )
                world.act_as(key, UserRole.OWNER)
                farm = await client.post("/api/v1/farms", json={"name": "مزرعة"})
                assert farm.status_code == 201, farm.text
                world.act_as(key)
                field = await client.post(
                    "/api/v1/fields",
                    json={
                        "name": "حقل",
                        "crop": "wheat",
                        "farm_id": farm.json().get("farm_id"),
                        "geometry": {"type": "Polygon", "coordinates": [RING]},
                    },
                )
                assert field.status_code == 201, field.text
                world.fields[key] = field.json()["field_id"]
            return await scenario(world)
    finally:
        main.app.dependency_overrides.pop(main.get_current_user, None)
        await pool.close()
        try:
            for tenant in world.tenants.values() if "world" in locals() else ():
                for table in ("field_tasks", "work_orders", "fields", "farms", "users"):
                    await owner.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant)
        finally:
            if role:
                await owner.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
            await owner.close()


def _run(monkeypatch, scenario):
    return asyncio.run(_with_world(monkeypatch, scenario))


# ── F-D06 ────────────────────────────────────────────────────────────────────────────


def test_flag_on_turns_the_work_order_into_one_linked_field_task(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        resp = await w.create_work_order("a", create_field_task=True)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["persisted"] is True and body["work_order_id"], body
        assert body["field_task"]["created"] is True, body
        task_id = body["field_task"]["task_id"]
        tasks = await w.tasks_of("a")
        assert [(t["task_id"], t["field_id"], t["task_type"], t["status"]) for t in tasks] == [
            (task_id, w.fields["a"], "irrigation", "pending")
        ]
        wo = await w.work_order(body["work_order_id"])
        rec = body["work_order"]
        # The identifier chain: recommendation → decision → work order → task.
        assert wo["status"] == "planned"
        assert wo["recommendation_id"] == rec["recommendation_id"]
        assert wo["payload"]["decision_id"] == rec["payload"]["decision_id"]
        assert wo["payload"]["field_task_id"] == task_id
        assert body["chain"] == {
            "recommendation_id": rec["recommendation_id"],
            "decision_id": rec["payload"]["decision_id"],
            "work_order_id": body["work_order_id"],
            "task_id": task_id,
        }
        # The work order's own event carries the first link of that chain.
        created = await w.owner.fetchval(
            "SELECT payload::text FROM events WHERE entity_type = 'work_order' AND entity_id = $1",
            body["work_order_id"],
        )
        created = json.loads(created)
        assert {k: created.get(k) for k in ("field_id", "wo_type", "status")} == {
            "field_id": w.fields["a"],
            "wo_type": "irrigation",
            "status": "planned",
        }
        assert created["recommendation_id"] == rec["recommendation_id"]
        # DATA-01 B1: the owner's TASK_CREATED reached events through the platform's own write,
        # with no relay called by the test, and nothing is left pending in the owner's outbox.
        assert await w.task_events(task_id) == (["task.created"], 0)
        closed = await w.client.patch(f"/api/v1/tasks/{task_id}", json={"status": "in_progress"})
        assert closed.status_code == 200, closed.text
        assert await w.task_events(task_id) == (["task.created", "task.updated"], 0)

    _run(monkeypatch, scenario)


def test_flag_off_writes_no_task_and_says_so(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)

    async def scenario(w: _World):
        resp = await w.create_work_order("a", create_field_task=True)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["persisted"] is True, body
        assert body["field_task"] == {
            "requested": True,
            "created": False,
            "replayed": False,
            "task_id": None,
            "reason": "disabled",
        }
        assert await w.tasks_of("a") == []
        wo = await w.work_order(body["work_order_id"])
        assert "field_task_id" not in wo["payload"]

    _run(monkeypatch, scenario)


def test_the_task_step_is_idempotent_per_work_order(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        key = str(uuid.uuid4())
        first = await w.create_work_order(
            "a", create_field_task=True, headers={"Idempotency-Key": key}
        )
        assert first.status_code == 200, first.text
        # Same Idempotency-Key ⇒ the same work order; the task step replays its link.
        body = first.json()
        again = await w.client.post(
            "/api/v1/work-orders/from-recommendation",
            json={
                "field_id": w.fields["a"],
                "recommendation": {
                    "id": body["work_order"]["recommendation_id"],
                    "decision_id": body["work_order"]["payload"]["decision_id"],
                    "action": "irrigation",
                },
                "create_field_task": True,
            },
            headers={"Idempotency-Key": key},
        )
        assert again.status_code == 200, again.text
        second = again.json()
        assert second["work_order_id"] == body["work_order_id"]
        assert second["field_task"]["task_id"] == body["field_task"]["task_id"]
        assert second["field_task"]["created"] is False
        assert second["field_task"]["replayed"] is True
        # And the step called directly, twice, concurrently, still writes one task.
        from api.routers.tasks import create_field_task_from_work_order

        user = w.act_as("a")
        results = await asyncio.gather(
            create_field_task_from_work_order(user, body["work_order_id"]),
            create_field_task_from_work_order(user, body["work_order_id"]),
        )
        assert {r["task_id"] for r in results} == {body["field_task"]["task_id"]}
        assert len(await w.tasks_of("a")) == 1

    _run(monkeypatch, scenario)


def test_another_tenant_cannot_create_a_task_from_the_work_order(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        resp = await w.create_work_order("a")  # no task requested
        assert resp.status_code == 200, resp.text
        assert resp.json()["field_task"]["reason"] == "not_requested"
        wo_id = resp.json()["work_order_id"]
        from api.routers.tasks import create_field_task_from_work_order
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as refused:
            await create_field_task_from_work_order(w.act_as("b"), wo_id)
        assert refused.value.status_code == 404
        # Tenant B naming tenant A's field is refused before anything is written.
        w.act_as("b")
        cross = await w.client.post(
            "/api/v1/work-orders/from-recommendation",
            json={
                "field_id": w.fields["a"],
                "recommendation": {"id": "rec-x", "action": "irrigation"},
                "create_field_task": True,
            },
        )
        assert cross.status_code == 404, cross.text
        assert await w.tasks_of("a") == [] and await w.tasks_of("b") == []
        assert "field_task_id" not in (await w.work_order(wo_id))["payload"]

    _run(monkeypatch, scenario)


# ── Chemical work orders: a stored, delivered recommendation of the same tenant ──────────
# Before: a planner could POST a free dict ({"action": "spray", "reason_ar": <product>,
# "quantity", "unit"}) and a planned spraying order was stored with no stored recommendation,
# no diagnosis and no season — bypassing the lineage audit /pest-escalation applies.


async def _stored_recommendation(
    w: _World,
    tenant_key: str,
    *,
    crop="wheat",
    delivered=True,
    recommendation=None,
    field_bound=True,
):
    rec_id = f"rec_chem_{uuid.uuid4().hex[:10]}"
    if recommendation is None:
        recommendation = {"action": "spray fungicide", "category": "pest_control"}
    async with w.owner.transaction():
        await w.owner.execute(
            "SELECT set_config('app.current_tenant', $1, true)", w.tenants[tenant_key]
        )
        await w.owner.execute(
            "INSERT INTO recommendations (rec_id, tenant_id, field_id, crop, delivered,"
            " content_digest, recommendation) VALUES ($1, $2::uuid, $3, $4, $5, $6, $7::jsonb)",
            rec_id,
            w.tenants[tenant_key],
            w.fields[tenant_key] if field_bound else None,
            crop,
            delivered,
            uuid.uuid4().hex + uuid.uuid4().hex,
            json.dumps(recommendation),
        )
    return rec_id


def _chemical_body(w: _World, tenant_key: str, rec_id: str, **extra) -> dict:
    return {
        "field_id": w.fields[tenant_key],
        "wo_type": "spraying",
        "season_id": "season-2026",
        "diagnosis_ref": "diag-1",
        "recommendation": {
            "id": rec_id,
            "reason_ar": "free-text product",
            "quantity": 2,
            "unit": "L/ha",
        },
        **extra,
    }


def test_chemical_work_order_needs_the_tenants_stored_delivered_recommendation(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)

    async def scenario(w: _World):
        rec_a = await _stored_recommendation(w, "a")
        w.act_as("a")
        ok = await w.client.post(
            "/api/v1/work-orders/from-recommendation", json=_chemical_body(w, "a", rec_a)
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["persisted"] is True and body["work_order"]["wo_type"] == "spraying", body
        stored = await w.work_order(body["work_order_id"])
        assert stored["recommendation_id"] == rec_a
        payload = stored["payload"]
        # no free-text product or dose from the request body on a chemical order
        assert not {"reason_ar", "quantity", "unit"} & set(payload), payload
        assert payload["diagnosis_ref"] == "diag-1" and payload["season_id"] == "season-2026"
        assert payload["crop"] == "wheat"
        assert payload["chemical_lineage_audit"]["boundary"] == "work_order"

        async def refused(tenant_key, body):
            w.act_as(tenant_key)
            r = await w.client.post("/api/v1/work-orders/from-recommendation", json=body)
            assert r.status_code == 422, r.text
            assert r.json()["detail"]["code"] == "CHEMICAL_LINEAGE_REQUIRED"
            return set(r.json()["detail"]["violations"])

        # an id the tenant never stored (here: another tenant's recommendation)
        assert "RECOMMENDATION_NOT_FOUND" in await refused("b", _chemical_body(w, "b", rec_a))
        assert "RECOMMENDATION_NOT_FOUND" in await refused(
            "a", _chemical_body(w, "a", "rec-never-stored")
        )
        # a refused (undelivered) recommendation, and a crop that is not the stored one
        undelivered = await _stored_recommendation(w, "a", delivered=False)
        assert "RECOMMENDATION_NOT_DELIVERED" in await refused(
            "a", _chemical_body(w, "a", undelivered)
        )
        assert "RECOMMENDATION_CROP_MISMATCH" in await refused(
            "a", _chemical_body(w, "a", rec_a, crop="coffee")
        )
        # a delivered recommendation for this field that never asked for spraying
        irrigation_rec = await _stored_recommendation(
            w, "a", recommendation={"action": "irrigate 30 mm", "category": "irrigation"}
        )
        assert "RECOMMENDATION_DOES_NOT_AUTHORIZE_WO_TYPE" in await refused(
            "a", _chemical_body(w, "a", irrigation_rec)
        )
        # The explicit type cannot override a stored instruction not to act, and an invalid
        # explicit type cannot be rescued by free-text classification.
        for contradictory, requested_type in (
            ({"wo_type": "spraying", "title": "لا ترش قبل تأكيد التشخيص"}, "spraying"),
            ({"wo_type": "fertilization", "title": "Don’t apply fertilizer"}, "fertilization"),
            ({"wo_type": "unknown", "action": "spray"}, "spraying"),
        ):
            conflict = await _stored_recommendation(w, "a", recommendation=contradictory)
            assert "RECOMMENDATION_DOES_NOT_AUTHORIZE_WO_TYPE" in await refused(
                "a", _chemical_body(w, "a", conflict, wo_type=requested_type)
            )
        # a delivered spraying recommendation stored with no field authorizes no field
        unbound = await _stored_recommendation(w, "a", field_bound=False)
        assert "RECOMMENDATION_FIELD_UNBOUND" in await refused("a", _chemical_body(w, "a", unbound))
        # a spraying recommendation does not authorize a fertilization order
        assert "RECOMMENDATION_DOES_NOT_AUTHORIZE_WO_TYPE" in await refused(
            "a", _chemical_body(w, "a", rec_a, wo_type="fertilization")
        )
        rows = await w.owner.fetch(
            "SELECT wo_type FROM work_orders WHERE tenant_id = ANY($1::uuid[])",
            list(w.tenants.values()),
        )
        assert [r["wo_type"] for r in rows] == ["spraying"]

    _run(monkeypatch, scenario)


# ── F-D09 ────────────────────────────────────────────────────────────────────────────


async def _linked_task(w: _World) -> tuple[str, str]:
    """A work order from the real route, and a task linked to it as F-D06 links one.

    The link is seeded by the schema owner (field_tasks row + work_orders.payload.field_task_id)
    so that these close tests measure the close path alone, not the creation step.
    """
    resp = await w.create_work_order("a")
    assert resp.status_code == 200, resp.text
    wo_id = resp.json()["work_order_id"]
    assert wo_id, resp.text
    task_id = await w.owner.fetchval(
        "INSERT INTO field_tasks (tenant_id, field_id, task_type) VALUES ($1::uuid, $2,"
        " 'irrigation') RETURNING task_id::text",
        w.tenants["a"],
        w.fields["a"],
    )
    await w.owner.execute(
        "UPDATE work_orders SET payload = payload || jsonb_build_object('field_task_id', $2::text)"
        " WHERE work_order_id::text = $1",
        wo_id,
        task_id,
    )
    w.act_as("a")
    return wo_id, task_id


def test_an_administrative_close_records_no_outcome_and_says_so(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        wo_id, task_id = await _linked_task(w)
        closed = await w.client.patch(f"/api/v1/tasks/{task_id}", json={"status": "completed"})
        assert closed.status_code == 200, closed.text
        assert closed.json()["status"] == "completed"
        assert closed.json()["outcome_recorded"] is False
        assert closed.json()["outcome_reason"] == "no_result_supplied"
        wo = await w.work_order(wo_id)
        assert "outcome" not in wo["payload"]
        assert wo["status"] == "planned"  # a close never verifies the work order

    _run(monkeypatch, scenario)


def test_a_close_with_result_and_evidence_records_an_attributed_outcome(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        wo_id, task_id = await _linked_task(w)
        body = {
            "status": "completed",
            "outcome_result": "achieved",
            "outcome_evidence_ref": "photo:ev-123",
        }
        closed = await w.client.patch(f"/api/v1/tasks/{task_id}", json=body)
        assert closed.status_code == 200, closed.text
        assert closed.json()["outcome_recorded"] is True, closed.json()
        assert closed.json()["outcome_reason"] == "recorded"
        wo = await w.work_order(wo_id)
        outcome = wo["payload"]["outcome"]
        assert outcome["result"] == "achieved"
        assert outcome["evidence_ref"] == "photo:ev-123"
        assert outcome["task_id"] == task_id
        assert outcome["recommendation_id"] == wo["recommendation_id"]
        assert outcome["decision_id"] == wo["payload"]["decision_id"]
        assert outcome["verified"] is False
        assert wo["status"] == "planned"  # recorded, not verified on anyone's behalf
        # Repeating the same close is a replay: same outcome, nothing rewritten.
        again = await w.client.patch(f"/api/v1/tasks/{task_id}", json=body)
        assert again.status_code == 200, again.text
        assert again.json()["outcome_recorded"] is True
        assert again.json()["outcome_reason"] == "already_recorded"
        assert (await w.work_order(wo_id))["payload"]["outcome"] == outcome
        # A different result for an outcome already recorded is a conflict, not an overwrite.
        other = await w.client.patch(
            f"/api/v1/tasks/{task_id}", json={**body, "outcome_result": "not_achieved"}
        )
        assert other.status_code == 409, other.text
        assert (await w.work_order(wo_id))["payload"]["outcome"] == outcome

    _run(monkeypatch, scenario)


@pytest.mark.parametrize("keyed", [False, True])
def test_a_conflicting_outcome_changes_nothing_and_publishes_nothing(monkeypatch, keyed):
    """The owner commits its write on its own (DATA-01), so the 409 must come before that write."""
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        wo_id, task_id = await _linked_task(w)
        body = {
            "status": "completed",
            "notes": "first",
            "outcome_result": "achieved",
            "outcome_evidence_ref": "photo:ev-1",
        }
        assert (await w.client.patch(f"/api/v1/tasks/{task_id}", json=body)).status_code == 200

        async def state():
            row = await w.owner.fetchrow(
                "SELECT status, notes, actual_cost_usd, completed_at, updated_at FROM field_tasks"
                " WHERE task_id = $1::uuid",
                task_id,
            )
            owner_events = await w.owner.fetchval(
                "SELECT count(*) FROM field_task_event_outbox WHERE task_id = $1::uuid", task_id
            )
            return dict(row), owner_events, await w.task_events(task_id), await w.work_order(wo_id)

        before = await state()
        refused = await w.client.patch(
            f"/api/v1/tasks/{task_id}",
            json={
                **body,
                "notes": "second",
                "actual_cost_usd": 9,
                "outcome_result": "not_achieved",
            },
            headers={"Idempotency-Key": str(uuid.uuid4())} if keyed else {},
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["error"] == "outcome_already_recorded"
        assert await state() == before

    _run(monkeypatch, scenario)


def test_a_close_the_owner_refuses_records_no_outcome(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        wo_id, task_id = await _linked_task(w)
        assert (
            await w.client.patch(f"/api/v1/tasks/{task_id}", json={"status": "cancelled"})
        ).status_code == 200
        refused = await w.client.patch(
            f"/api/v1/tasks/{task_id}",
            json={
                "status": "completed",
                "outcome_result": "achieved",
                "outcome_evidence_ref": "photo:ev-1",
            },
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["error"] == "illegal_task_transition"
        assert "outcome" not in (await w.work_order(wo_id))["payload"]

    _run(monkeypatch, scenario)


def test_a_result_without_evidence_is_refused(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        wo_id, task_id = await _linked_task(w)
        refused = await w.client.patch(
            f"/api/v1/tasks/{task_id}", json={"status": "completed", "outcome_result": "achieved"}
        )
        assert refused.status_code == 422, refused.text
        assert "outcome" not in (await w.work_order(wo_id))["payload"]
        assert [t["status"] for t in await w.tasks_of("a")] == ["pending"]

    _run(monkeypatch, scenario)


def test_flag_off_records_no_outcome_even_with_evidence(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        wo_id, task_id = await _linked_task(w)
        monkeypatch.delenv(FLAG)
        closed = await w.client.patch(
            f"/api/v1/tasks/{task_id}",
            json={
                "status": "completed",
                "outcome_result": "achieved",
                "outcome_evidence_ref": "photo:ev-1",
            },
        )
        assert closed.status_code == 200, closed.text
        assert closed.json()["outcome_recorded"] is False
        assert closed.json()["outcome_reason"] == "disabled"
        assert "outcome" not in (await w.work_order(wo_id))["payload"]

    _run(monkeypatch, scenario)


def test_a_generic_task_close_has_nothing_to_attribute(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    async def scenario(w: _World):
        task_id = await w.owner.fetchval(
            "INSERT INTO field_tasks (tenant_id, field_id, task_type) VALUES ($1::uuid, $2,"
            " 'scouting') RETURNING task_id::text",
            w.tenants["a"],
            w.fields["a"],
        )
        w.act_as("a")
        closed = await w.client.patch(
            f"/api/v1/tasks/{task_id}",
            json={
                "status": "completed",
                "outcome_result": "achieved",
                "outcome_evidence_ref": "photo:ev-2",
            },
        )
        assert closed.status_code == 200, closed.text
        assert closed.json()["outcome_recorded"] is False
        assert closed.json()["outcome_reason"] == "no_linked_work_order"

    _run(monkeypatch, scenario)


def test_task_pages_cover_every_task_in_a_batch(monkeypatch):
    async def scenario(w):
        w.act_as("a")
        # Defaults give this single insert one created_at, priority and recommended_date.
        records = await w.owner.fetch(
            "INSERT INTO field_tasks (tenant_id, field_id, task_type)"
            " SELECT $1::uuid, $2, 'scouting' FROM generate_series(1, 31)"
            " RETURNING task_id",
            w.tenants["a"],
            w.fields["a"],
        )
        expected = {str(row["task_id"]) for row in records}
        seen = []
        for offset in range(0, len(records), 4):
            response = await w.client.get(
                "/api/v1/tasks", params={"field_id": w.fields["a"], "limit": 4, "offset": offset}
            )
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["total"] == len(records)
            assert page["next_cursor"] == (str(offset + 4) if offset + 4 < len(records) else None)
            seen.extend(row["task_id"] for row in page["tasks"])
        assert len(seen) == len(records)
        assert len(set(seen)) == len(records)
        assert seen == sorted(expected)

    asyncio.run(_with_world(monkeypatch, scenario))


@pytest.mark.parametrize("collection", ["activities", "alerts"])
def test_field_activity_and_alert_pages_cover_a_timestamp_tie(monkeypatch, collection):
    async def scenario(w):
        w.act_as("a")
        field = w.fields["a"]
        if collection == "activities":
            url = f"/api/v1/fields/{field}/activities"
            key = "activity_id"
            insert = (
                "INSERT INTO activities (activity_id, tenant_id, field_id, activity_type)"
                " SELECT $2 || '-' || n, $1::uuid, $2, 'scouting' FROM generate_series(1, 31) n"
                " RETURNING activity_id"
            )
        else:
            url = "/api/v1/alerts"
            key = "alert_id"
            insert = (
                "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity)"
                " SELECT $2 || '-' || n, $1::uuid, $2, 'other', 'info' FROM generate_series(1, 31) n"
                " RETURNING alert_id"
            )
        rows = await w.owner.fetch(insert, w.tenants["a"], field)
        expected = {row[key] for row in rows}
        seen = []
        for offset in range(0, len(rows), 4):
            response = await w.client.get(url, params={"limit": 4, "offset": offset})
            assert response.status_code == 200, response.text
            seen.extend(row[key] for row in response.json())
        assert len(set(seen)) == len(expected)
        assert seen == sorted(expected)

    asyncio.run(_with_world(monkeypatch, scenario))
