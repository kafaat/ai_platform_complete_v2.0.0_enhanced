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
* another tenant's activity is a 404;
* a correction cannot end a spray's pre-harvest restriction earlier without the owner's
  override, whichever way the date moves, and the journal keeps both dates;
* a negative, NaN or infinite quantity or cost is refused at create, complete and correct;
* a database without v319 still lists and creates activities.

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


def _user(tenant: str, role: str = "OWNER"):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{uuid.uuid4().hex[:8]}", tenant_id=tenant, role=UserRole[role], name_ar="مالك"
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


def _run(monkeypatch, case, *, flag: bool = True, dsn: str = APP_DSN):
    main, fields = _platform()
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("JOBS_DATABASE_URL", dsn)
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

    async def command(self, activity, transition, version, *, key=None, user=None, **kw):
        return await self.post(
            {
                "activity_id": activity["activity_id"],
                "transition": transition,
                "expected_version": version,
                **kw,
            },
            key=key or str(uuid.uuid4()),
            user=user,
        )

    async def refused(self, activity, transition, version, **kw) -> tuple[int, str]:
        """The status and code of a refused command; the row and the stock stay as they were."""
        from fastapi import HTTPException

        before = (await self.live.rows(), await self.live.stock())
        with pytest.raises(HTTPException) as exc:
            await self.command(activity, transition, version, **kw)
        assert (await self.live.rows(), await self.live.stock()) == before
        return exc.value.status_code, exc.value.detail["code"]

    async def done(self, activity_type, days_ago, user=None, **details) -> dict:
        _, out = await self.post(
            {"activity_type": activity_type, "performed_on": _day(days_ago), "details": details},
            key=str(uuid.uuid4()),
            user=user,
        )
        assert out["status"] == "done"
        return out

    async def planned_harvest(self) -> dict:
        _, out = await self.post({"activity_type": "harvest"}, key=str(uuid.uuid4()))
        return out

    async def ledger_quantity(self):
        ledger = await self.fields.field_input_traceability(
            self.live.field, season_id=None, user=self.user
        )
        return [(q["product_name"], q["quantity"]) for q in ledger["quantities"]]


def _day(days_ago: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()


OVERRIDE = {"phi_override": True, "phi_override_reason": "فحص مخبري سليم"}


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
        await live.admin.execute(
            "UPDATE inventory_batches SET received_at=DATE '2026-03-01' WHERE batch_id=$1",
            live.batch,
        )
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
        # The field itself is refused first; on the stranger's own field, the activity is.
        for field, missing in ((live.field, "الحقل"), (live.other_field, "العمليّة")):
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
            assert exc.value.detail.startswith(missing)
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


# ─── the pre-harvest interval gate and corrections ───────────────────────────


def test_many_newer_sprays_do_not_hide_an_older_one_that_still_restricts(monkeypatch):
    """The gate read the newest 200 only: a field sprayed plot by plot outgrows any count."""

    async def case(live, api):
        await api.done("spraying", 10, product_name="مبيد", phi_days=21)
        await live.admin.execute(
            "INSERT INTO activities (activity_id, tenant_id, field_id, activity_type, status,"
            " performed_on, details) SELECT $1 || n, $2::uuid, $3, 'spraying', 'done',"
            ' current_date - 3, \'{"product_name": "زيت", "phi_days": 0}\''
            " FROM generate_series(1, 200) n",
            f"al-many-{uuid.uuid4().hex[:8]}-",
            live.tenant,
            live.field,
        )
        harvest = await api.planned_harvest()
        assert await api.refused(harvest, "complete", 1) == (409, "phi_not_elapsed")

    _run(monkeypatch, case)


def test_the_advisors_context_counts_the_rows_beyond_its_limit(monkeypatch):
    """Of 201 drawings the pack said there were 200, and of 51 alerts 50."""

    async def case(live, api):
        from api.platform_runtime import tenant_connection
        from api.routers import field_ai_context as pack

        reads = (
            (pack._optional_drawings, "features", 201, "drawing_features", "feature_id"),
            (pack._optional_alerts, "items", 51, "alerts", "alert_id"),
            (pack._optional_recommendations, "items", 51, "recommendations", "rec_id"),
        )
        more = {
            "drawing_features": (", kind, geometry", ", 'zone', '{}'::jsonb"),
            "alerts": (", alert_type, severity", ", 'frost_risk', 'warning'"),
            "recommendations": (", content_digest", ", n::text"),
        }
        for read, items, stored, table, key in reads:
            columns, values = more[table]
            async with tenant_connection(api.user) as conn:
                empty, _ = await read(conn, live.field, live.tenant)
            assert empty["total"] == empty["omitted_by_budget"] == 0
            await live.admin.execute(
                f"INSERT INTO {table} (tenant_id, field_id, {key}{columns})"  # noqa: S608
                f" SELECT $1::uuid, f, gen_random_uuid()::text{values}"
                " FROM generate_series(1, $2::int) n, unnest($3::text[]) f",
                live.tenant,
                stored,
                [live.field, live.sibling_field],
            )
            async with tenant_connection(api.user) as conn:
                block, warning = await read(conn, live.field, live.tenant)
            assert warning is None and block["total"] == stored, table
            assert block["omitted_by_budget"] == stored - len(block[items])
            assert block["provenance"][0]["total"] == stored
            if table != "recommendations":  # append-only; its rows are this tenant's alone
                await live.admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id=$1::uuid",  # noqa: S608
                    live.tenant,
                )

    _run(monkeypatch, case)


def test_a_spray_correction_cannot_end_the_phi_restriction_without_the_owner(monkeypatch):
    """Spray yesterday, PHI 21: a manager could not complete the harvest, but could move the
    spray 30 days back (200) and then complete it."""

    async def case(live, api):
        manager = _user(live.tenant, "MANAGER")
        spray = await api.done("spraying", 1, manager, product_name="مبيد", phi_days=21)
        harvest = await api.planned_harvest()
        blocked = (409, "phi_not_elapsed")
        assert await api.refused(harvest, "complete", 1, user=manager) == blocked
        back = {"performed_on": _day(30), "reason": "تاريخ خاطئ"}
        shortens = (409, "phi_correction_shortens_restriction")
        forbidden = (403, "phi_override_forbidden")
        assert await api.refused(spray, "correct", 1, user=manager, **back) == shortens
        assert await api.refused(spray, "correct", 1, **back) == shortens  # the owner says so
        assert (
            await api.refused(spray, "correct", 1, user=manager, details=OVERRIDE, **back)
            == forbidden
        )
        no_reason = (422, "phi_override_reason_required")
        assert (
            await api.refused(spray, "correct", 1, details={"phi_override": True}, **back)
            == no_reason
        )
        one_day = {**back, "performed_on": _day(2), "actual_quantity": 3}
        assert await api.refused(spray, "correct", 1, user=manager, **one_day) == shortens
        assert await api.refused(harvest, "complete", 1, user=manager) == blocked

        status, moved = await api.command(spray, "correct", 1, details=OVERRIDE, **back)
        assert status == 200 and moved["performed_on"] == _day(30)
        entry = moved["input_journal"][-1]
        assert (entry["performed_on_from"], entry["performed_on_to"]) == (_day(1), _day(30))
        assert entry["phi_override"]["by"] == str(api.user.user_id)
        assert entry["phi_override"]["reason"] == OVERRIDE["phi_override_reason"]
        status, _ = await api.command(harvest, "complete", 1, user=manager)
        assert status == 200

    _run(monkeypatch, case)


def test_a_correction_that_does_not_shorten_a_restriction_stays_open(monkeypatch):
    async def case(live, api):
        manager = _user(live.tenant, "MANAGER")
        spray = await api.done("spraying", 5, manager, product_name="مبيد", phi=21)
        _, out = await api.command(spray, "correct", 1, user=manager, reason="أ", actual_cost=9)
        assert "performed_on_from" not in out["input_journal"][-1]
        _, out = await api.command(
            spray, "correct", 2, user=manager, reason="ب", performed_on=_day(1)
        )
        entry = out["input_journal"][-1]
        assert (entry["performed_on_from"], entry["performed_on_to"]) == (_day(5), _day(1))
        assert "phi_override" not in entry
        # Nothing the gate reads: a spray without a known interval, or another activity type.
        for kind, details in (("spraying", {}), ("spraying", {"phi": 0}), ("pruning", {"phi": 9})):
            other = await api.done(kind, 1, manager, **details)
            status, _ = await api.command(
                other, "correct", 1, user=manager, reason="ج", performed_on=_day(40)
            )
            assert status == 200

    _run(monkeypatch, case)


def test_moving_a_spray_forward_frees_no_harvest_day_it_blocked(monkeypatch):
    """A longer restriction is open to a manager, but its first days must not open with it:
    the gate ignores a spray dated after the harvest, and tomorrow is an accepted date."""

    async def case(live, api):
        manager = _user(live.tenant, "MANAGER")
        spray = await api.done("spraying", 5, manager, product_name="مبيد", phi_days=21)
        harvest = await api.planned_harvest()
        blocked = (409, "phi_not_elapsed")
        await api.command(spray, "correct", 1, user=manager, reason="أ", performed_on=_day(-1))
        for day in (0, 3, 5):  # today, and two days it covered before the move
            assert (
                await api.refused(harvest, "complete", 1, user=manager, performed_on=_day(day))
                == blocked
            ), day
        # The owner's own correction settles the date: earlier starts no longer count.
        await api.command(spray, "correct", 2, reason="ب", performed_on=_day(2), details=OVERRIDE)
        status, _ = await api.command(harvest, "complete", 1, user=manager, performed_on=_day(3))
        assert status == 200

    _run(monkeypatch, case)


def test_other_ways_do_not_lift_a_recorded_spray(monkeypatch):
    from pydantic import ValidationError

    async def case(live, api):
        manager = _user(live.tenant, "MANAGER")
        spray = await api.done("spraying", 1, manager, product_name="مبيد", phi_days=21)
        harvest = await api.planned_harvest()
        # Another spray done long ago, and a planned one completed with an old date: more
        # records, none of them the one that blocks.
        await api.done("spraying", 40, manager, product_name="مبيد", phi_days=21)
        _, planned = await api.post(
            {"activity_type": "spraying", "details": {"phi_days": 21}}, key=str(uuid.uuid4())
        )
        await api.command(planned, "complete", 1, user=manager, performed_on=_day(40))
        refused = (409, "activity_transition_refused")
        for transition in ("cancel", "start", "skip"):
            assert await api.refused(spray, transition, 1, user=manager) == refused
        for details in ({"phi_days": 0}, {"phi": 0}, {"input_journal": []}):
            with pytest.raises(ValidationError):
                await api.command(spray, "correct", 1, user=manager, reason="أ", details=details)
        assert await api.refused(harvest, "complete", 1, user=manager) == (409, "phi_not_elapsed")

    _run(monkeypatch, case)


def test_a_spray_correction_racing_a_harvest_does_not_open_the_gate(monkeypatch):
    async def case(live, api):
        manager = _user(live.tenant, "MANAGER")
        spray = await api.done("spraying", 1, manager, product_name="مبيد", phi_days=21)
        harvest = await api.planned_harvest()
        version = 1
        for day in (30, 0, 30, -1):  # back (refused) and forward (open)
            results = await asyncio.gather(
                api.command(
                    spray, "correct", version, user=manager, reason="أ", performed_on=_day(day)
                ),
                api.command(harvest, "complete", 1, user=manager),
                return_exceptions=True,
            )
            assert results[1].detail["code"] == "phi_not_elapsed", (day, results)
            if day == 30:
                assert results[0].detail["code"] == "phi_correction_shortens_restriction"
            else:
                version = results[0][1]["version"]

    _run(monkeypatch, case)


def test_an_overridden_harvest_keeps_its_override_and_a_moved_one_is_checked(monkeypatch):
    async def case(live, api):
        manager = _user(live.tenant, "MANAGER")
        await api.done("spraying", 1, manager, product_name="مبيد", phi_days=21)
        harvest = await api.planned_harvest()
        _, done = await api.command(harvest, "complete", 1, details=OVERRIDE)
        granted = done["details"]["phi_check"]
        assert granted["override"]["reason"] == OVERRIDE["phi_override_reason"]
        # Its cost alone: the date the override was given for has not moved.
        _, out = await api.command(
            harvest, "correct", 2, user=manager, reason="فاتورة", actual_cost=120
        )
        assert out["details"]["phi_check"] == granted
        # Moved out of the interval: allowed, and the override stays on record.
        _, out = await api.command(
            harvest, "correct", 3, user=manager, reason="تاريخ خاطئ", performed_on=_day(9)
        )
        assert out["details"]["phi_check"]["allowed"] is True
        entry = out["input_journal"][-1]
        assert entry["phi_check_replaced"] == granted
        assert (entry["performed_on_from"], entry["performed_on_to"]) == (_day(0), _day(9))
        # Moved back into it: checked at the new date, which needs its own override.
        assert await api.refused(
            harvest, "correct", 4, user=manager, reason="أ", performed_on=_day(0)
        ) == (409, "phi_not_elapsed")
        # A record the server never wrote is not carried into the journal.
        _, forged = await api.post(
            {"activity_type": "harvest", "details": {"phi_check": {"override": {"by": "x"}}}},
            key=str(uuid.uuid4()),
        )
        _, out = await api.command(forged, "complete", 1, performed_on=_day(9))
        assert "phi_check_replaced" not in out["input_journal"][0]

    _run(monkeypatch, case)


# ─── stock and amounts ───────────────────────────────────────────────────────


@pytest.mark.parametrize("quantity", [None, 0])
def test_a_quantity_corrected_from_nothing_is_deducted(monkeypatch, quantity):
    """With the flag on, completing with no quantity and correcting to 40 left the batch at 100."""

    async def case(live, api):
        planned = await api.plan(quantity=quantity)
        _, done = await api.command(planned, "complete", 1)
        assert done["input_journal"][0]["stock_moved"] is False
        await api.command(planned, "correct", 2, actual_quantity=40, reason="قراءة الميزان")
        assert await live.stock() == 60.0
        await api.command(planned, "correct", 3, actual_quantity=0, reason="لم يُنفَّذ")
        assert await live.stock() == 100.0

    _run(monkeypatch, case)


def test_no_activity_can_assign_consumption_before_batch_receipt(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        await live.admin.execute(
            "UPDATE inventory_batches SET received_at=CURRENT_DATE-1 WHERE batch_id=$1", live.batch
        )
        with pytest.raises(HTTPException) as direct:
            await api.done("fertilization", 3, quantity=5, unit="kg", inventory_batch_id=live.batch)
        assert direct.value.detail["reason"] == "inventory_batch_not_received"
        assert await live.rows() == [] and await live.stock() == 100

        planned = await api.plan()
        with pytest.raises(HTTPException) as complete:
            await api.command(planned, "complete", 1, performed_on=_day(3))
        assert complete.value.detail["reason"] == "inventory_batch_not_received"
        assert await live.stock() == 100

        await api.command(planned, "complete", 1, performed_on=_day(0))
        assert await live.stock() == 50
        for amounts in ({}, {"actual_quantity": 60}, {"actual_quantity": 40}):
            with pytest.raises(HTTPException) as moved:
                await api.command(
                    planned, "correct", 2, reason="date", performed_on=_day(3), **amounts
                )
            assert moved.value.detail["reason"] == "inventory_batch_not_received"
            assert await live.stock() == 50
            assert (await live.rows())[0]["version"] == 2

    _run(monkeypatch, case)


@pytest.mark.parametrize("amounts", [{}, {"actual_quantity": 40}, {"actual_quantity": 60}])
def test_moving_consumption_past_expiry_rolls_back_even_without_a_new_debit(monkeypatch, amounts):
    from datetime import timedelta

    from fastapi import HTTPException

    async def case(live, api):
        # Use the same calendar as the API even if the server defaults to local time.
        await live.admin.execute("SET TIME ZONE 'UTC'")
        expiry = await live.admin.fetchval(
            "UPDATE inventory_batches SET received_at=CURRENT_DATE-1, expiry_date=CURRENT_DATE "
            "WHERE batch_id=$1 RETURNING expiry_date",
            live.batch,
        )
        after_expiry = (expiry + timedelta(days=1)).isoformat()
        planned = await api.plan()
        await api.command(planned, "complete", 1, performed_on=expiry.isoformat())
        before = await live.rows()
        assert await live.stock() == 50
        # Tomorrow is within the clock tolerance, but outside this batch's validity.
        with pytest.raises(HTTPException) as refused:
            await api.command(
                planned, "correct", 2, reason="date", performed_on=after_expiry, **amounts
            )
        assert refused.value.status_code == 409
        assert refused.value.detail["reason"] == "inventory_batch_expired"
        assert await live.stock() == 50 and await live.rows() == before

        # Restoring the entire batch leaves no consumption to date.
        await api.command(
            planned, "correct", 2, reason="undo", performed_on=after_expiry, actual_quantity=0
        )
        assert await live.stock() == 100
        assert (await live.rows())[0]["version"] == 3

    separator = "&" if "?" in APP_DSN else "?"
    _run(monkeypatch, case, dsn=f"{APP_DSN}{separator}timezone=UTC")


def test_an_activity_created_as_done_deducts_its_batch_once(monkeypatch):
    async def case(live, api):
        body = {
            "activity_type": "fertilization",
            "performed_on": _day(0),
            "details": {
                "product_name": "يوريا",
                "quantity": 5,
                "unit": "kg",
                "inventory_batch_id": live.batch,
            },
        }
        key = str(uuid.uuid4())
        first = await api.post(body, key=key)
        assert await api.post(body, key=key) == first
        assert await live.stock() == 95.0
        entry = first[1]["input_journal"][0]
        assert entry["stock_moved"] is True and entry["stock_quantity"] == 5.0

    _run(monkeypatch, case)


@pytest.mark.parametrize("amount", [-50, float("nan"), float("inf")])
@pytest.mark.parametrize("key", ["quantity", "cost"])
def test_an_amount_that_is_not_a_finite_non_negative_number_is_refused(monkeypatch, key, amount):
    """Creating a done activity with quantity -50 took the batch from 100 to 150."""
    from fastapi import HTTPException

    invalid = (422, "activity_amount_invalid")

    async def case(live, api):
        details = {"unit": "kg", "quantity": 1, "inventory_batch_id": live.batch, key: amount}
        for extra in ({"performed_on": _day(0)}, {"scheduled_for": _day(0)}):
            with pytest.raises(HTTPException) as exc:
                await api.post(
                    {"activity_type": "fertilization", "details": details, **extra},
                    key=str(uuid.uuid4()),
                )
            assert (exc.value.status_code, exc.value.detail["code"]) == invalid
        assert await live.rows() == [] and await live.stock() == 100.0
        if amount != -50:  # not storable as JSON, so no older row carries it
            return
        # A row planned before this rule: completing it does not add stock either.
        planned = await api.plan()
        await live.admin.execute(
            "UPDATE activities SET details = details || $2::jsonb, version = version + 1 "
            "WHERE activity_id = $1",
            planned["activity_id"],
            json.dumps({key: amount}),
        )
        assert await api.refused(planned, "complete", 2) == invalid
        await api.command(planned, "complete", 2, **{f"actual_{key}": 3})

    _run(monkeypatch, case)


def test_a_stock_return_checks_the_unit_and_the_tenant(monkeypatch):
    from decimal import Decimal

    async def case(live, api):
        from core import farm_operations_ledger as ledger

        async def give_back(tenant, unit):
            line = ledger.InventoryDeductionLine(live.batch, live.item, unit, Decimal("7"))
            return await ledger.apply_inventory_return(
                live.admin, tenant_id=tenant, operation_id="op", line=line
            )

        for tenant, unit, status, reason in (
            (live.other, "kg", 404, "inventory_batch_not_found_for_tenant"),
            (live.tenant, "g", 409, "inventory_batch_unit_mismatch"),
        ):
            with pytest.raises(ledger.InventoryDeductionRefused) as exc:
                await give_back(tenant, unit)
            assert exc.value.status_code == status and exc.value.detail["reason"] == reason
            assert await live.stock() == 100.0
        await give_back(live.tenant, "kg")
        assert await live.stock() == 107.0

    _run(monkeypatch, case)


# ─── replay, state and the database guard ────────────────────────────────────


def test_a_key_reused_with_another_body_is_a_conflict(monkeypatch):
    from fastapi import HTTPException

    async def case(live, api):
        planned = await api.plan()
        key = str(uuid.uuid4())
        await api.command(planned, "complete", 1, key=key, actual_quantity=40)
        with pytest.raises(HTTPException) as exc:
            await api.command(planned, "complete", 1, key=key, actual_quantity=45)
        assert exc.value.status_code == 409
        assert exc.value.detail["reason"] == "payload_mismatch"
        assert await live.stock() == 60.0

    _run(monkeypatch, case)


def test_a_lifecycle_command_recomputes_the_field_state(monkeypatch):
    async def case(live, api):
        planned = await api.plan(batch=False)
        read = "SELECT version FROM field_state WHERE field_id = $1"
        before = await live.admin.fetchval(read, live.field)
        await api.command(planned, "complete", 1)
        assert await live.admin.fetchval(read, live.field) == before + 1

    _run(monkeypatch, case)


def test_the_database_keeps_an_execution_as_it_was_recorded(monkeypatch):
    async def case(live, api):
        done = await api.plan()
        await api.command(done, "complete", 1, actual_quantity=10)
        planned = await api.plan(batch=False)
        before = [dict(r) for r in await live.rows()]
        bump = "version = version + 1"

        def update(sets, version=bump):
            return f"UPDATE activities SET {sets}, {version} WHERE activity_id = $1"

        needs_entry = "activity_done_change_requires_correction"
        grown = "input_journal = input_journal || "
        await _refused_as_app_role(
            live,
            done["activity_id"],
            {
                update("activity_type = 'irrigation'"): needs_entry,
                update(f"field_id = '{live.sibling_field}'"): needs_entry,
                update("completed_by = 'someone'"): needs_entry,
                update(grown + """'[{"kind": "completion"}]'"""): "ck_activities_one_completion",
                update(
                    "performed_on = performed_on - 30, " + grown + """'[{"kind": "correction"}]'"""
                ): "activity_moved_date_requires_both_dates",
            },
        )
        jump = "activity_version_not_bumped"
        await _refused_as_app_role(
            live,
            planned["activity_id"],
            {
                update("status = 'done'"): "activity_completion_requires_journal_entry",
                update("title_ar = 'x'", "version = version + 2"): jump,
                "UPDATE activities SET version = version + 2 WHERE activity_id = $1": jump,
            },
        )
        assert [dict(r) for r in await live.rows()] == before  # no refused write left a trace

    _run(monkeypatch, case)


def test_deleting_a_season_detaches_its_activities_and_changes_nothing_else(monkeypatch):
    async def case(live, api):
        season = f"al-s-{uuid.uuid4().hex[:8]}"
        await live.admin.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, status) "
            "VALUES ($1, $2::uuid, $3, 'active')",
            season,
            live.tenant,
            live.field,
        )
        for extra in ({}, {"performed_on": _day(0)}):
            await api.post(
                {"activity_type": "pruning", "season_id": season, **extra}, key=str(uuid.uuid4())
            )
        before = [dict(r) for r in await live.rows()]
        await live.admin.execute("DELETE FROM seasons WHERE season_id = $1", season)
        after = [dict(r) for r in await live.rows()]
        assert [r["season_id"] for r in after] == [None, None]
        for old, new in zip(before, after, strict=True):
            changed = {k for k in old if old[k] != new[k]}
            assert changed <= {"season_id", "updated_at"}, changed

    _run(monkeypatch, case)


def test_without_v319_activities_are_still_listed_and_created(monkeypatch):
    """The platform deployed before the migration: list and create work as they did."""
    from fastapi import HTTPException

    schema = f"pre_v319_{uuid.uuid4().hex[:8]}"
    added = (
        "version started_at started_by completed_at completed_by cancelled_at cancelled_by "
        "status_reason actuals input_journal"
    ).split()

    async def admin(sql):
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    async def case(live, api):
        _, planned = await api.post({"activity_type": "harvest"}, key=str(uuid.uuid4()))
        assert planned["status"] == "planned" and planned["version"] is None
        spray = await api.done(
            "spraying", 1, phi_days=21, quantity=5, unit="kg", inventory_batch_id=live.batch
        )
        assert spray["input_journal"] == [] and await live.stock() == 100.0  # as before v319
        listed = await api.fields.list_field_activities(
            live.field, limit=None, offset=None, user=api.user
        )
        assert {a["activity_id"] for a in listed} == {
            planned["activity_id"],
            spray["activity_id"],
        }
        with pytest.raises(HTTPException) as exc:  # the gate still reads the spray
            await api.done("harvest", 0)
        assert exc.value.detail["code"] == "phi_not_elapsed"
        with pytest.raises(HTTPException) as exc:  # the lifecycle itself needs v319
            await api.command(planned, "start", 1)
        assert exc.value.status_code == 503

    drops = ", ".join(f"DROP COLUMN {c}" for c in added)
    asyncio.run(
        admin(
            f"CREATE SCHEMA {schema}; GRANT USAGE ON SCHEMA {schema} TO sahool_app_test; "
            f"CREATE TABLE {schema}.activities (LIKE public.activities INCLUDING DEFAULTS); "
            f"ALTER TABLE {schema}.activities {drops}; "
            f"GRANT SELECT, INSERT, UPDATE ON {schema}.activities TO sahool_app_test"
        )
    )
    try:
        _run(monkeypatch, case, dsn=f"{APP_DSN}?search_path={schema},public")
    finally:
        asyncio.run(admin(f"DROP SCHEMA {schema} CASCADE"))


@pytest.mark.parametrize("amounts", [{}, {"actual_quantity": 40}])
@pytest.mark.parametrize(
    "reason", ["inventory_batch_on_hold", "inventory_lab_document_unavailable"]
)
def test_redating_existing_consumption_rechecks_batch_release(monkeypatch, amounts, reason):
    """Moving a debit must respect a later hold, even if we give some stock back."""
    from fastapi import HTTPException

    async def case(live, api):
        await live.admin.execute(
            "UPDATE inventory_batches SET received_at=$2::text::date WHERE batch_id=$1",
            live.batch,
            _day(5),
        )
        planned = await api.plan()
        await api.command(planned, "complete", 1, performed_on=_day(2))
        before = await live.rows()
        assert await live.stock() == 50
        if reason == "inventory_batch_on_hold":
            await live.admin.execute(
                """UPDATE inventory_batches SET on_hold=true,hold_revision=1,
                     hold_reason='review',hold_actor='qa',hold_changed_at=now() WHERE batch_id=$1""",
                live.batch,
            )
        else:
            # A legacy pass whose referenced document is no longer available.
            await live.admin.execute(
                """UPDATE inventory_batches SET lab_reports=
                   '[{"evidence":{"doc_id":"missing","result":"pass","version":1}}]'::jsonb
                   WHERE batch_id=$1""",
                live.batch,
            )
        with pytest.raises(HTTPException) as refused:
            await api.command(planned, "correct", 2, reason="date", performed_on=_day(1), **amounts)
        assert refused.value.status_code == 409
        assert refused.value.detail == {"reason": reason, "batch_id": live.batch}
        assert await live.stock() == 50
        assert await live.rows() == before

    _run(monkeypatch, case)
