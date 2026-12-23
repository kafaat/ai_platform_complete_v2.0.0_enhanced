"""ACTIVITY-LIFECYCLE-CREATE-ONLY-01 — an activity's lifecycle runs on its own row (live PG).

An activity could only be created, so "complete" made a second row and the plan and its
execution were two activities. ``POST /api/v1/fields/{field_id}/activities`` with an
``activity_id`` is now a lifecycle command on that row (v319): planned → in_progress → done,
planned|in_progress → cancelled, and a recorded correction of a done activity's actuals. These
cases drive the real handlers on a migrated PostgreSQL through the platform's own pool start
(``api.main._init_db_pool``, which refuses a role that bypasses RLS) as the restricted
application role, and read the inputs ledger and the inventory batch the completion consumed:

* completing updates the same row (one row, version 2, who/when, the actual quantity);
* a replay with the same Idempotency-Key, or a second complete, consumes nothing twice;
* done does not go back to planned or to cancelled — in the platform and in the database;
* two devices completing at once give one completion and one 409 with the current row;
* a cancelled activity consumes nothing; a correction moves the ledger and stock by the delta;
* another tenant's activity is a 404.

Env: ``TEST_DATABASE_ADMIN_URL`` (schema owner: seeds and reads back) and ``TEST_DATABASE_URL``
(the NOBYPASSRLS application role the platform pool runs as). On the certifying CI step
``ACTIVITY_LIFECYCLE_CERTIFICATION_REQUIRED=1`` turns every skip into a failure.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
CERTIFICATION_REQUIRED = os.getenv("ACTIVITY_LIFECYCLE_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import fastapi  # noqa: F401
except ImportError:
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    pytest.importorskip("fastapi")

pytestmark = [pytest.mark.integration]

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
APP_DSN = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://sahool_app_test:app_test_password@127.0.0.1:5433/sahool_test",
)
ADMIN_DSN = os.getenv(
    "TEST_DATABASE_ADMIN_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
FLAG = "FEATURE_LEDGER_INVENTORY_DEDUCTION"
GEOMETRY = {
    "type": "Polygon",
    "coordinates": [
        [[44.40, 15.55], [44.41, 15.55], [44.41, 15.56], [44.40, 15.56], [44.40, 15.55]]
    ],
}


async def _probe() -> str:
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"admin: {type(exc).__name__}: {exc}"
    try:
        has_journal = await admin.fetchval(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'activities' AND column_name = 'input_journal'"
        )
        if not has_journal:
            return "schema not migrated (v319 activities.input_journal missing)"
    finally:
        await admin.close()
    try:
        app = await asyncpg.connect(APP_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001
        return f"app role: {type(exc).__name__}: {exc}"
    try:
        if await app.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ):
            return "TEST_DATABASE_URL is not a restricted (NOBYPASSRLS) role"
    finally:
        await app.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and CERTIFICATION_REQUIRED:
    raise RuntimeError(f"ACTIVITY_LIFECYCLE_CERTIFICATION_REQUIRED=1 but {_WHY}")
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api.routers import fields

    return main, fields


def _user(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{uuid.uuid4().hex[:8]}", tenant_id=tenant, role=UserRole.OWNER, name_ar="مالك"
    )


class Live:
    """Owner seeds a field and a batch per tenant; the platform pool runs as the app role."""

    def __init__(self):
        tag = uuid.uuid4().hex[:10]
        self.tenant, self.other = str(uuid.uuid4()), str(uuid.uuid4())
        self.field, self.other_field = f"al-f-{tag}", f"al-g-{tag}"
        self.sibling_field = f"al-h-{tag}"  # same tenant, another field
        self.item, self.batch = f"al-i-{tag}", f"al-b-{tag}"

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        for field, tenant in (
            (self.field, self.tenant),
            (self.other_field, self.other),
            (self.sibling_field, self.tenant),
        ):
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry) "
                "VALUES ($1, $2, $3::uuid, $4::jsonb)",
                field,
                f"حقل دورة الحياة {field}",
                tenant,
                json.dumps(GEOMETRY),
            )
        await self.admin.execute(
            "INSERT INTO inventory_items (item_id, tenant_id, category, name, unit)"
            " VALUES ($1, $2::uuid, 'fertilizer', 'يوريا', 'kg')",
            self.item,
            self.tenant,
        )
        await self.admin.execute(
            "INSERT INTO inventory_batches (batch_id, tenant_id, item_id, quantity, unit)"
            " VALUES ($1, $2::uuid, $3, 100, 'kg')",
            self.batch,
            self.tenant,
            self.item,
        )
        return self

    async def rows(self, field=None) -> list:
        return await self.admin.fetch(
            "SELECT * FROM activities WHERE field_id = $1 ORDER BY created_at",
            field or self.field,
        )

    async def stock(self) -> float:
        return float(
            await self.admin.fetchval(
                "SELECT quantity FROM inventory_batches WHERE batch_id = $1", self.batch
            )
        )

    async def __aexit__(self, *exc):
        try:
            await self.admin.execute(
                "DELETE FROM commands WHERE tenant_id = ANY($1::uuid[])", [self.tenant, self.other]
            )
            await self.admin.execute(
                "DELETE FROM fields WHERE field_id = ANY($1::text[])",
                [self.field, self.other_field, self.sibling_field],
            )
            await self.admin.execute("DELETE FROM inventory_items WHERE item_id = $1", self.item)
        finally:
            await self.admin.close()


def _run(monkeypatch, case, *, flag: bool = True):
    main, fields = _platform()
    monkeypatch.setenv("DATABASE_URL", APP_DSN)
    monkeypatch.setenv("JOBS_DATABASE_URL", APP_DSN)
    monkeypatch.setenv("DB_POOL_MIN", "1")
    monkeypatch.setenv("DB_POOL_MAX", "4")
    if flag:
        monkeypatch.setenv(FLAG, "true")
    else:
        monkeypatch.delenv(FLAG, raising=False)

    async def body():
        await main._init_db_pool()  # the platform's own pool start, with its RLS role guard
        assert main.platform_runtime._DB_POOL is not None
        try:
            async with Live() as live:
                await case(live, Api(fields, live))
        finally:
            await main._close_db_pool()

    asyncio.run(body())


class Api:
    def __init__(self, fields, live):
        self.fields, self.live = fields, live
        self.user = _user(live.tenant)

    async def post(self, body: dict, *, key: str | None = None, user=None, field=None):
        from api.field_models import ActivityWriteRequest
        from fastapi import Response

        response = Response()
        response.status_code = None  # as FastAPI injects it: None ⇒ the route's 201
        out = await self.fields.create_activity(
            field or self.live.field,
            ActivityWriteRequest(**body),
            response,
            idem=key,
            user=user or self.user,
        )
        return response.status_code or 201, out

    async def plan(self, quantity=50, batch=True) -> dict:
        details = {"product_name": "يوريا", "quantity": quantity, "unit": "kg"}
        if batch:
            details["inventory_batch_id"] = self.live.batch
        status, out = await self.post(
            {"activity_type": "fertilization", "scheduled_for": "2026-03-01", "details": details},
            key=str(uuid.uuid4()),
        )
        assert status == 201 and out["status"] == "planned" and out["version"] == 1
        return out

    async def command(self, activity, transition, version, *, key=None, **kw):
        return await self.post(
            {
                "activity_id": activity["activity_id"],
                "transition": transition,
                "expected_version": version,
                **kw,
            },
            key=key or str(uuid.uuid4()),
        )

    async def ledger_quantity(self):
        ledger = await self.fields.field_input_traceability(
            self.live.field, season_id=None, user=self.user
        )
        return [(q["product_name"], q["quantity"]) for q in ledger["quantities"]]


async def _refused_as_app_role(live, activity_id: str, cases: dict[str, str]) -> None:
    """Each SQL, run directly as the restricted role, is refused by the v319 guard with the
    named reason (the message, not only the SQLSTATE: a CHECK must not mask a missing guard)."""
    app = await asyncpg.connect(APP_DSN)
    try:
        await app.execute("SELECT set_config('app.current_tenant', $1, false)", live.tenant)
        for sql, reason in cases.items():
            with pytest.raises(asyncpg.CheckViolationError) as exc:
                await app.execute(sql, activity_id)
            assert reason in str(exc.value), (sql, str(exc.value))
    finally:
        await app.close()


def _http_error(exc_info):
    return exc_info.value.status_code, exc_info.value.detail


def test_complete_updates_the_same_row_and_consumes_the_actual_once(monkeypatch):
    async def case(live, api):
        planned = await api.plan()
        status, done = await api.command(
            planned, "complete", 1, performed_on="2026-03-02", actual_quantity=42
        )
        assert status == 200
        rows = await live.rows()
        assert len(rows) == 1, "complete must not create a second activity"
        row = rows[0]
        assert row["activity_id"] == planned["activity_id"]
        assert row["status"] == "done" and row["version"] == 2
        assert row["completed_by"] == str(api.user.user_id) and row["completed_at"] is not None
        assert str(row["performed_on"]) == "2026-03-02"
        journal = json.loads(row["input_journal"])
        assert [(e["kind"], e["quantity_delta"], e["stock_moved"]) for e in journal] == [
            ("completion", 42, True)
        ]
        assert done["details"]["quantity"] == 42 and done["details"]["planned_quantity"] == 50
        assert await live.stock() == 58.0
        assert await api.ledger_quantity() == [("يوريا", 42.0)]
        listed = await api.fields.list_field_activities(
            live.field, limit=None, offset=None, user=api.user
        )
        assert [(a["activity_id"], a["status"], a["version"]) for a in listed] == [
            (planned["activity_id"], "done", 2)
        ]

    _run(monkeypatch, case)


def test_a_replayed_or_repeated_complete_consumes_nothing_twice(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan()
        key = str(uuid.uuid4())
        first = await api.command(planned, "complete", 1, key=key, actual_quantity=40)
        replay = await api.command(planned, "complete", 1, key=key, actual_quantity=40)
        assert replay == first
        # Same complete at the current version: a no-op, not a second completion.
        status, again = await api.command(planned, "complete", 2)
        assert status == 200 and again["version"] == 2
        # A late device that read version 1: 409 with the current row, nothing consumed.
        with pytest.raises(HTTPException) as exc:
            await api.command(planned, "complete", 1, actual_quantity=40)
        code, detail = _http_error(exc)
        assert code == 409 and detail["code"] == "activity_version_conflict"
        assert detail["current"]["status"] == "done" and detail["current"]["version"] == 2
        (row,) = await live.rows()
        assert len(json.loads(row["input_journal"])) == 1 and row["version"] == 2
        assert await live.stock() == 60.0
        assert await api.ledger_quantity() == [("يوريا", 40.0)]

    _run(monkeypatch, case)


def test_done_does_not_go_back_in_the_platform_or_the_database(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan(batch=False)
        await api.command(planned, "complete", 1)
        for transition in ("cancel", "start", "skip"):
            with pytest.raises(HTTPException) as exc:
                await api.command(planned, transition, 2)
            code, detail = _http_error(exc)
            assert code == 409 and detail["code"] == "activity_transition_refused", transition
        # The database refuses the same moves from any writer (v319 guard trigger).
        await _refused_as_app_role(
            live,
            planned["activity_id"],
            {
                "UPDATE activities SET details = '{}'::jsonb, version = version + 1 "
                "WHERE activity_id = $1": "activity_done_change_requires_correction",
                "UPDATE activities SET input_journal = '[]'::jsonb, version = version + 1 "
                "WHERE activity_id = $1": "activity_input_journal_is_append_only",
            },
        )
        (row,) = await live.rows()
        assert row["status"] == "done" and row["version"] == 2

    _run(monkeypatch, case)


def test_two_devices_completing_at_once_give_one_completion(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan()
        results = await asyncio.gather(
            api.command(planned, "complete", 1, actual_quantity=30),
            api.command(planned, "complete", 1, actual_quantity=35),
            return_exceptions=True,
        )
        wins = [r for r in results if not isinstance(r, BaseException)]
        losses = [r for r in results if isinstance(r, HTTPException)]
        assert len(wins) == 1 and len(losses) == 1, results
        assert losses[0].status_code == 409
        assert losses[0].detail["code"] == "activity_version_conflict"
        won = wins[0][1]["details"]["quantity"]
        (row,) = await live.rows()
        journal = json.loads(row["input_journal"])
        assert [e["quantity_delta"] for e in journal] == [won]
        assert await live.stock() == 100.0 - won
        assert await api.ledger_quantity() == [("يوريا", float(won))]

    _run(monkeypatch, case)


def test_a_cancelled_activity_consumes_nothing(monkeypatch):
    async def case(live, api):
        planned = await api.plan()
        status, started = await api.command(planned, "start", 1)
        assert status == 200 and started["status"] == "in_progress"
        assert started["started_by"] == str(api.user.user_id)
        status, cancelled = await api.command(planned, "cancel", 2, reason="مطر")
        assert status == 200 and cancelled["status"] == "cancelled"
        assert cancelled["cancelled_by"] == str(api.user.user_id)
        assert cancelled["input_journal"] == [] and cancelled["version"] == 3
        assert await live.stock() == 100.0
        assert await api.ledger_quantity() == []

    _run(monkeypatch, case)


def test_a_correction_moves_the_ledger_and_stock_by_the_delta(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan()
        await api.command(planned, "complete", 1, actual_quantity=42)
        with pytest.raises(HTTPException) as exc:  # a done activity's actuals need a reason
            await api.command(planned, "correct", 2, actual_quantity=45)
        assert _http_error(exc)[1]["code"] == "correction_requires_reason"
        status, corrected = await api.command(
            planned, "correct", 2, actual_quantity=45, reason="قراءة الميزان"
        )
        assert status == 200 and corrected["version"] == 3
        assert await live.stock() == 55.0
        assert await api.ledger_quantity() == [("يوريا", 45.0)]
        await api.command(planned, "correct", 3, actual_quantity=41, reason="خطأ إدخال")
        assert await live.stock() == 59.0
        assert await api.ledger_quantity() == [("يوريا", 41.0)]
        (row,) = await live.rows()
        journal = json.loads(row["input_journal"])
        assert [(e["kind"], e["quantity_delta"]) for e in journal] == [
            ("completion", 42),
            ("correction", 3),
            ("correction", -4),
        ]
        assert sum(e["quantity_delta"] for e in journal) == 41

    _run(monkeypatch, case)


def test_flag_off_completes_without_moving_stock(monkeypatch):
    async def case(live, api):
        planned = await api.plan()
        await api.command(planned, "complete", 1, actual_quantity=10)
        (row,) = await live.rows()
        assert json.loads(row["input_journal"])[0]["stock_moved"] is False
        assert await live.stock() == 100.0
        assert await api.ledger_quantity() == [("يوريا", 10.0)]

    _run(monkeypatch, case, flag=False)


def test_create_as_done_records_one_completion(monkeypatch):
    async def case(live, api):
        status, out = await api.post(
            {
                "activity_type": "fertilization",
                "performed_on": "2026-03-01",
                "details": {"product_name": "يوريا", "quantity": 5, "unit": "kg"},
            },
            key=str(uuid.uuid4()),
        )
        assert status == 201 and out["status"] == "done" and out["version"] == 1
        assert out["completed_by"] == str(api.user.user_id)
        assert [e["kind"] for e in out["input_journal"]] == ["completion"]
        assert len(await live.rows()) == 1

    _run(monkeypatch, case)


def test_another_tenants_activity_is_a_404(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan(batch=False)
        stranger = _user(live.other)
        for field in (live.field, live.other_field):
            with pytest.raises(HTTPException) as exc:
                await api.post(
                    {
                        "activity_id": planned["activity_id"],
                        "transition": "complete",
                        "expected_version": 1,
                    },
                    key=str(uuid.uuid4()),
                    user=stranger,
                    field=field,
                )
            assert exc.value.status_code == 404
        (row,) = await live.rows()
        assert row["status"] == "planned" and row["version"] == 1

    _run(monkeypatch, case)


def test_the_database_guard_refuses_each_move_on_its_own(monkeypatch):
    """Direct SQL as the restricted role: each refusal comes from the trigger itself, on rows
    where no CHECK would catch it (an empty journal), so removing a guard clause fails here."""

    async def case(live, api):
        cancelled = await api.plan(batch=False)
        await api.command(cancelled, "cancel", 1)
        started = await api.plan(batch=False)
        await api.command(started, "start", 1)
        planned = await api.plan(batch=False)
        done = await api.plan()
        await api.command(done, "complete", 1, actual_quantity=10)
        bump = "version = version + 1"
        await _refused_as_app_role(  # T1: terminal or backward moves
            live,
            cancelled["activity_id"],
            {
                f"UPDATE activities SET status = 'planned', {bump} WHERE activity_id = $1": (
                    "activity_transition_refused"
                ),
                f"UPDATE activities SET status = 'done', {bump} WHERE activity_id = $1": (
                    "activity_transition_refused"
                ),
            },
        )
        await _refused_as_app_role(
            live,
            started["activity_id"],
            {
                f"UPDATE activities SET status = 'planned', {bump} WHERE activity_id = $1": (
                    "activity_transition_refused"
                ),
            },
        )
        await _refused_as_app_role(  # T3: any change needs the version bump
            live,
            planned["activity_id"],
            {
                "UPDATE activities SET status = 'in_progress' WHERE activity_id = $1": (
                    "activity_version_not_bumped"
                ),
                "UPDATE activities SET title_ar = 'x' WHERE activity_id = $1": (
                    "activity_version_not_bumped"
                ),
            },
        )
        await _refused_as_app_role(  # T4: the journal is not rewritten in place; no delete
            live,
            done["activity_id"],
            {
                "UPDATE activities SET input_journal = jsonb_set(input_journal, "
                f"'{{0,quantity_delta}}', '99'), {bump} WHERE activity_id = $1": (
                    "activity_input_journal_is_append_only"
                ),
                "DELETE FROM activities WHERE activity_id = $1": (
                    "activity_executed_is_not_deleted"
                ),
            },
        )
        rows = {r["activity_id"]: r for r in await live.rows()}
        assert rows[planned["activity_id"]]["version"] == 1
        assert rows[planned["activity_id"]]["title_ar"] is None
        assert json.loads(rows[done["activity_id"]]["input_journal"])[0]["quantity_delta"] == 10
        # A planned row that consumed nothing may still be deleted (and the field's cascade
        # still removes executed ones: the cleanup deletes the fields).
        app = await asyncpg.connect(APP_DSN)
        try:
            await app.execute("SELECT set_config('app.current_tenant', $1, false)", live.tenant)
            await app.execute(
                "DELETE FROM activities WHERE activity_id = $1", planned["activity_id"]
            )
        finally:
            await app.close()
        assert planned["activity_id"] not in {r["activity_id"] for r in await live.rows()}

    _run(monkeypatch, case)


def test_an_activity_is_not_reached_through_another_fields_path(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan(batch=False)
        with pytest.raises(HTTPException) as exc:
            await api.post(
                {
                    "activity_id": planned["activity_id"],
                    "transition": "complete",
                    "expected_version": 1,
                },
                key=str(uuid.uuid4()),
                field=live.sibling_field,  # same tenant, other field
            )
        assert exc.value.status_code == 404
        (row,) = await live.rows()
        assert row["status"] == "planned" and row["version"] == 1

    _run(monkeypatch, case)


def test_a_correction_moves_only_stock_that_the_completion_moved(monkeypatch):
    """F-D11 rollout: a completion recorded with the flag off moved no stock, so a correction
    after the flag is on must not return stock that was never deducted (was 100 → 130)."""

    async def case(live, api):
        monkeypatch.delenv(FLAG, raising=False)
        planned = await api.plan()
        await api.command(planned, "complete", 1, actual_quantity=50)
        monkeypatch.setenv(FLAG, "true")
        await api.command(planned, "correct", 2, actual_quantity=20, reason="خطأ إدخال")
        assert await live.stock() == 100.0
        (row,) = await live.rows()
        assert [e["stock_moved"] for e in json.loads(row["input_journal"])] == [False, False]
        assert await api.ledger_quantity() == [("يوريا", 20.0)]

    _run(monkeypatch, case)


def test_a_correction_reconciles_stock_against_what_was_deducted(monkeypatch):
    async def case(live, api):
        planned = await api.plan()
        await api.command(planned, "complete", 1, actual_quantity=50)  # flag on: 100 → 50
        assert await live.stock() == 50.0
        monkeypatch.delenv(FLAG, raising=False)
        await api.command(planned, "correct", 2, actual_quantity=40, reason="أ")  # no move
        assert await live.stock() == 50.0
        monkeypatch.setenv(FLAG, "true")
        await api.command(planned, "correct", 3, actual_quantity=45, reason="ب")
        assert await live.stock() == 55.0  # 50 deducted, 45 applied ⇒ 5 returned
        (row,) = await live.rows()
        journal = json.loads(row["input_journal"])
        assert [e.get("stock_quantity") for e in journal] == [50.0, None, -5.0]

    _run(monkeypatch, case)


def test_two_same_day_corrections_are_two_distinct_events(monkeypatch):
    async def case(live, api):
        planned = await api.plan(batch=False)
        await api.command(planned, "complete", 1, actual_quantity=50)
        await api.command(planned, "correct", 2, actual_quantity=45, reason="أ")
        await api.command(planned, "correct", 3, actual_quantity=40, reason="ب")
        rows = await live.admin.fetch(
            "SELECT payload FROM events WHERE entity_id = $1 AND event_type = 'activity.recorded' "
            "ORDER BY seq",
            planned["activity_id"],
        )
        payloads = [
            json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
            for r in rows
        ]
        corrections = [p for p in payloads if p.get("transition") == "correct"]
        assert [(p["version"], p["quantity_delta"]) for p in corrections] == [(3, -5), (4, -5)]

    _run(monkeypatch, case)


def test_completing_a_harvest_needs_its_own_phi_override(monkeypatch):
    """A phi_override stored when the harvest was planned does not excuse its completion."""
    from datetime import date, timedelta

    from fastapi import HTTPException

    async def case(live, api):
        await live.admin.execute(
            "INSERT INTO activities (activity_id, tenant_id, field_id, activity_type, status, "
            "performed_on, details) VALUES ($1, $2::uuid, $3, 'spraying', 'done', $4, $5::jsonb)",
            f"al-spray-{uuid.uuid4().hex[:8]}",
            live.tenant,
            live.field,
            date.today() - timedelta(days=1),
            json.dumps({"product_name": "مبيد", "phi_days": 21}),
        )
        status, harvest = await api.post(
            {
                "activity_type": "harvest",
                "scheduled_for": (date.today() + timedelta(days=40)).isoformat(),
                "details": {"phi_override": True, "phi_override_reason": "خطّة قديمة"},
            },
            key=str(uuid.uuid4()),
        )
        assert status == 201 and harvest["details"]["phi_override"] is True
        with pytest.raises(HTTPException) as exc:
            await api.command(harvest, "complete", 1)
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "phi_not_elapsed"
        status, done = await api.command(
            harvest,
            "complete",
            1,
            details={"phi_override": True, "phi_override_reason": "فحص مخبري سليم"},
        )
        assert status == 200
        assert done["details"]["phi_check"]["override"]["reason"] == "فحص مخبري سليم"

    _run(monkeypatch, case)
