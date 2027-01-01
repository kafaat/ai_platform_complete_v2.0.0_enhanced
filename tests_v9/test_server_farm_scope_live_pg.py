"""F180-N06 (ADR-0053): a reader's farm scope comes from the server, never from its absence (live PG).

``GET /api/v1/regional/bulletin`` aggregated over every farm of the tenant for any user whose
``farm_ids_access`` was empty, and ``get_current_user`` never fills it, so an absent scope meant
every farm (FARM-SCOPE-NO-SERVER-GRANT-01). The route now hydrates the scope from
``farm_access_grants`` (``api.farm_scope.require_server_farm_scope``) whatever
``SAHOOL_FARM_SCOPE_ENFORCE`` says. Proven here through the real FastAPI app (httpx ASGI, a
platform-minted JWT), on a migrated PostgreSQL, the pool running as a NOSUPERUSER NOBYPASSRLS
role (``TEST_DATABASE_URL``):

* a worker without a grant aggregates only the tenant's farm-less fields (it was every farm);
* a worker with an active grant on farm A gets farm A (and the farm-less fields), not B, and a
  revoked grant on B does not count;
* a grant held in another tenant does not open this tenant's farm;
* the owner keeps every farm without any grant;
* the same with the operator flag on, i.e. the flag no longer decides whether a scope exists;
* the farm book's reads (entries, monthly report, balances, CSV export) follow the same scope:
  a worker sees the farm-less entries and its granted farms' entries, the owner every entry;
* without v287 a non-owner's farms cannot be known and the read is refused, the owner's is not;
* a task the platform asks its owner to create (weather plan, work order) is refused before
  anything is written when the operator flag is on and the caller may not write on the field,
  as ``sc_farm_scope`` refused the platform's own INSERT; with the flag off nothing changes. A
  work order that asks for no task keeps its own rule, and so does the change of a task;
* a request for a task waits a short time only for an equal one, or for an open edit of its field:
  then 503 and nothing written, and unrelated requests still get a connection;
* the recommendation path has its migrated policy coverage and one pooled connection changes
  scope across both a rejected write and a revoked farm grant.

Seeded with ``TEST_DATABASE_ADMIN_URL`` (rows of random tenants, removed afterwards).
``SERVER_FARM_SCOPE_CERTIFICATION_REQUIRED=1`` turns a missing dependency or database into a
failure; without it every case is a declared skip that says why.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Switch read before any import (certification-switch-before-importorskip): on the certifying
# CI step a missing dependency or an unusable database fails the run, not a green skip.
_CERTIFICATION_REQUIRED = os.getenv("SERVER_FARM_SCOPE_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")

if _CERTIFICATION_REQUIRED and not (DSN and ADMIN_DSN):
    raise RuntimeError(
        "SERVER_FARM_SCOPE_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL and "
        "TEST_DATABASE_ADMIN_URL"
    )

pytestmark.append(
    pytest.mark.skipif(
        not (DSN and ADMIN_DSN),
        reason="declared skip (not a pass): needs TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL",
    )
)

PER_GROUP = 5  # the bulletin's privacy floor: a smaller group is suppressed, not counted


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api import farm_scope

    return main, farm_scope


def _user(tenant: str, role: str, sub: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(user_id=sub, tenant_id=tenant, role=UserRole(role), name_ar="مستخدم")


class Live:
    def __init__(self):
        tag = uuid.uuid4().hex[:8]
        self.tag = tag
        self.tenant, self.other = str(uuid.uuid4()), str(uuid.uuid4())
        self.farm_a, self.farm_b = f"n06-a-{tag}", f"n06-b-{tag}"
        self.farm_other = f"n06-o-{tag}"
        self.gov = {"a": f"GA-{tag}", "b": f"GB-{tag}", "none": f"GN-{tag}"}

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        app = await asyncpg.connect(DSN)
        try:
            restricted = await app.fetchval(
                "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
            )
        finally:
            await app.close()
        assert restricted, "TEST_DATABASE_URL must be a NOBYPASSRLS role, or scope is not measured"
        a = self.admin
        for farm, tenant in (
            (self.farm_a, self.tenant),
            (self.farm_b, self.tenant),
            (self.farm_other, self.other),
        ):
            await a.execute(
                "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
                farm,
                tenant,
            )
        for key, farm in (("a", self.farm_a), ("b", self.farm_b), ("none", None)):
            for i in range(PER_GROUP):
                await a.execute(
                    "INSERT INTO fields (field_id, name, tenant_id, farm_id, gov)"
                    " VALUES ($1, $1, $2::uuid, $3, $4)",
                    f"n06-{key}-{i}-{self.tag}",
                    self.tenant,
                    farm,
                    self.gov[key],
                )
        # One ledger entry per farm and one farm-less, with distinct amounts (farm book reads).
        self.amounts = {"a": 100, "b": 200, "none": 400}
        for key, farm in (("a", self.farm_a), ("b", self.farm_b), ("none", None)):
            await a.execute(
                "INSERT INTO farm_ledger_entries (entry_id, tenant_id, client_operation_id,"
                " request_digest, entry_type, direction, payment_method, category, amount,"
                " occurred_on, farm_id) VALUES ($1, $2::uuid, $1, $3, 'expense', 'outflow',"
                " 'cash', 'fertilizer', $4, DATE '2026-11-12', $5)",
                f"n06-e-{key}-{self.tag}",
                self.tenant,
                "0" * 64,
                self.amounts[key],
                farm,
            )
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        return self

    async def grant(self, sub: str, farm: str, *, tenant: str | None = None, active=True):
        await self.admin.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, is_active, granted_by)"
            " VALUES ($1::uuid, $2, $3, $4, 'test:f180-n06')",
            tenant or self.tenant,
            sub,
            farm,
            active,
        )

    async def __aexit__(self, *exc):
        try:
            # The ledger is append-only by trigger (v211); the superuser suspends triggers for
            # this one transaction to remove the test's own random tenant.
            async with self.admin.transaction():
                await self.admin.execute("SET LOCAL session_replication_role = replica")
                await self.admin.execute(
                    "DELETE FROM farm_ledger_entries WHERE tenant_id = $1::uuid", self.tenant
                )
            for tenant in (self.tenant, self.other):
                for table in (
                    "farm_access_grants",
                    "decision_record",
                    "work_orders",
                    "field_tasks",
                    "fields",
                    "farms",
                ):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant
                    )
        finally:
            await self.pool.close()
            await self.admin.close()


async def _bulletin(main, user) -> tuple[int, object]:
    token = main.create_token(user)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        r = await client.get(
            "/api/v1/regional/bulletin", headers={"Authorization": f"Bearer {token}"}
        )
    if r.status_code != 200:
        return r.status_code, r.text[:300]
    body = r.json()
    return 200, sorted(g["governorate"] for g in body["governorates"])


def _run(monkeypatch, flag: str | None, case):
    main, farm_scope = _platform()
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
    monkeypatch.setattr(farm_scope, "_present", False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    if flag is None:
        monkeypatch.delenv(farm_scope.FLAG, raising=False)
    else:
        monkeypatch.setenv(farm_scope.FLAG, flag)

    async def body():
        async with Live() as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)
            await case(main, live)

    asyncio.run(body())


def test_recommendation_tables_are_governed_in_the_migrated_catalog():
    """Check the effective catalog, including policies installed by migration loops."""

    async def check():
        required = {
            "farms",
            "fields",
            "seasons",
            "farm_access_grants",
            "field_state",
            "field_evidence_snapshots",
            "recommendations",
            "recommendation_outcomes",
            "recommendation_reviews",
            "review_decisions",
            "decision_record",
            "events",
            "event_outbox",
        }
        conn = await asyncpg.connect(DSN)
        try:
            rows = await conn.fetch(
                """
                SELECT c.relname
                FROM pg_class c
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relkind IN ('r', 'p')
                  AND c.relname = ANY($1::text[])
                  AND c.relrowsecurity AND c.relforcerowsecurity
                  AND row_security_active(c.oid)
                  AND EXISTS (SELECT FROM pg_policy p WHERE p.polrelid = c.oid)
                """,
                list(required),
            )
            assert {row["relname"] for row in rows} == required
            assert not await conn.fetchval(
                "SELECT has_table_privilege('public.farm_access_grants',"
                " 'INSERT, UPDATE, DELETE, TRUNCATE')"
            )
        finally:
            await conn.close()

    asyncio.run(check())


def test_recommendation_context_is_rebound_on_a_reused_connection(monkeypatch):
    """A granted field, a second tenant and a revoked grant on the same DB backend.

    Use the application's transaction boundary, including the error path. Write
    probes run inside savepoints so the test leaves no immutable advice behind.
    """

    async def case(main, live):
        from api.field_context import _field_season_context

        sub = f"reader-{live.tag}"
        a, b = (f"n06-{key}-0-{live.tag}" for key in ("a", "b"))
        await live.grant(sub, live.farm_a)
        actor = _user(live.tenant, "manager", sub)
        async with main.tenant_connection(actor) as conn:
            pid = conn.get_server_pid()
            assert await conn.fetchval(
                "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
            )
            assert await conn.fetchval("SELECT current_setting('app.enforce_farm_scope')") == "on"
            assert await conn.fetchval("SELECT field_id FROM fields WHERE field_id=$1", a) == a
            assert await conn.fetchval("SELECT field_id FROM fields WHERE field_id=$1", b) is None
            season_id = f"scope-{live.tag}"
            insert_season = (
                "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date)"
                " VALUES ($1, $2::uuid, $3, '[\"wheat\"]', CURRENT_DATE)"
            )
            insert_rec = (
                "INSERT INTO recommendations (rec_id, tenant_id, farm_id, field_id, delivered)"
                " VALUES ($1, $2::uuid, $3, $4, false) RETURNING content_digest"
            )
            probe = conn.transaction()
            await probe.start()
            try:
                await conn.execute(insert_season, season_id, live.tenant, a)
                assert (await _field_season_context(conn, a))[2] == "wheat"
                assert await conn.fetchval(insert_rec, live.tag, live.tenant, live.farm_a, a)
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with conn.transaction():
                        await conn.execute(insert_season, f"{season_id}-b", live.tenant, b)
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE seasons SET field_id=$1 WHERE season_id=$2", b, season_id
                        )
                assert (
                    await conn.fetchval(
                        "SELECT field_id FROM seasons WHERE season_id=$1", season_id
                    )
                    == a
                )
            finally:
                await probe.rollback()

        # A rejected transaction must not leave the previous tenant or grant in the pool.
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with main.tenant_connection(actor) as conn:
                assert conn.get_server_pid() == pid
                await conn.fetchval(insert_rec, live.tag, live.other, live.farm_other, a)
        async with main.tenant_connection(_user(live.other, "owner", sub)) as conn:
            assert conn.get_server_pid() == pid
            assert await conn.fetchval("SELECT farm_id FROM farms") == live.farm_other
            assert await conn.fetchval("SELECT field_id FROM fields WHERE field_id=$1", a) is None
        await live.admin.execute(
            "UPDATE farm_access_grants SET is_active=false WHERE tenant_id=$1::uuid AND user_id=$2",
            live.tenant,
            sub,
        )
        async with main.tenant_connection(_user(live.tenant, "manager", sub)) as conn:
            assert conn.get_server_pid() == pid
            assert await conn.fetchval("SELECT field_id FROM fields WHERE field_id=$1", a) is None
        async with live.pool.acquire() as conn:
            assert conn.get_server_pid() == pid
            for setting in (
                "current_tenant",
                "current_user_id",
                "current_role",
                "enforce_farm_scope",
            ):
                assert not await conn.fetchval("SELECT current_setting($1, true)", f"app.{setting}")

    _run(monkeypatch, "on", case)


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_no_server_grant_means_no_farm_not_every_farm(monkeypatch, flag):
    async def case(main, live):
        worker = _user(live.tenant, "worker", f"w-{live.tag}")
        assert await _bulletin(main, worker) == (200, [live.gov["none"]])
        manager = _user(live.tenant, "manager", f"m-{live.tag}")
        assert await _bulletin(main, manager) == (200, [live.gov["none"]])

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_a_server_grant_is_exact_and_a_revoked_or_foreign_grant_opens_nothing(monkeypatch, flag):
    async def case(main, live):
        sub = f"w-{live.tag}"
        await live.grant(sub, live.farm_a)
        await live.grant(sub, live.farm_b, active=False)
        await live.grant(sub, live.farm_other, tenant=live.other)
        worker = _user(live.tenant, "worker", sub)
        assert await _bulletin(main, worker) == (200, sorted([live.gov["a"], live.gov["none"]]))
        # The same grants do not follow a different user of the tenant.
        other = _user(live.tenant, "worker", f"x-{live.tag}")
        assert await _bulletin(main, other) == (200, [live.gov["none"]])

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_the_owner_keeps_every_farm_without_a_grant(monkeypatch, flag):
    async def case(main, live):
        owner = _user(live.tenant, "owner", f"o-{live.tag}")
        assert await _bulletin(main, owner) == (200, sorted(live.gov.values()))

    _run(monkeypatch, flag, case)


async def _book(main, user) -> dict:
    """The four farm-book reads through the real app, reduced to what each saw."""
    token = main.create_token(user)
    headers = {"Authorization": f"Bearer {token}"}
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    out: dict = {}
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        r = await client.get("/api/v1/farm-book/entries", headers=headers)
        assert r.status_code == 200, r.text
        out["entries"] = sorted(int(i["amount"]) for i in r.json()["items"])
        for path, params in (
            ("/api/v1/farm-book/monthly", {"month": "2026-11"}),
            ("/api/v1/farm-book/balances", {}),
        ):
            r = await client.get(path, params=params, headers=headers)
            assert r.status_code == 200, r.text
            out[path.rsplit("/", 1)[1]] = r.json()["summary"]
        r = await client.get(
            "/api/v1/farm-book/export", params={"month": "2026-11"}, headers=headers
        )
        assert r.status_code == 200, r.text
        out["export_rows"] = len([line for line in r.text.splitlines()[1:] if line.strip()])
    return out


def _total(summary: dict) -> float:
    return float(summary["total_expenses"])


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_the_farm_book_reads_follow_the_server_scope(monkeypatch, flag):
    async def case(main, live):
        none, a, b = live.amounts["none"], live.amounts["a"], live.amounts["b"]
        # A manager: the reports need ANALYTICS_VIEW; the scope is what is measured.
        manager = _user(live.tenant, "manager", f"m-{live.tag}")
        seen = await _book(main, manager)
        assert seen["entries"] == [none] and seen["export_rows"] == 1, seen
        assert _total(seen["monthly"]) == none and _total(seen["balances"]) == none
        await live.grant(f"m-{live.tag}", live.farm_a)
        seen = await _book(main, manager)
        assert seen["entries"] == sorted([a, none]) and seen["export_rows"] == 2, seen
        assert _total(seen["monthly"]) == a + none and _total(seen["balances"]) == a + none
        owner = _user(live.tenant, "owner", f"o-{live.tag}")
        seen = await _book(main, owner)
        assert seen["entries"] == sorted([a, b, none]) and seen["export_rows"] == 3, seen
        assert _total(seen["monthly"]) == a + b + none

    _run(monkeypatch, flag, case)


RING = "POLYGON((44.200 15.300, 44.204 15.300, 44.204 15.304, 44.200 15.304, 44.200 15.300))"
# The shared plan must support the task write with consecutive safe hours.
_SPRAY_FRAMES = [
    {
        "time": f"+{hour}h",
        "hour_offset": hour,
        "weather_time": f"2026-11-16T{hour:02d}:00",
        "operation": {
            "operation": "spraying",
            "score": 0.9,
            "suitability": "optimal",
            "safe": True,
            "limiting_factors": [],
        },
    }
    for hour in (3, 4)
]
WINDOW = {
    "operation": "spraying",
    "recommended": True,
    "priority": 0.9,
    "best": _SPRAY_FRAMES[0],
    "frames": _SPRAY_FRAMES,
}
OK, HIDDEN, REFUSED = 200, (404, None), (403, "farm_access_denied")


async def _written(live, field: str) -> tuple[int, ...]:
    """Rows the two task paths can write for ``field``: tasks, decisions, work orders, events."""
    count = live.admin.fetchval
    return (
        await count("SELECT count(*) FROM field_tasks WHERE field_id = $1", field),
        await count("SELECT count(*) FROM decision_record WHERE field_id = $1", field),
        await count("SELECT count(*) FROM work_orders WHERE field_id = $1", field),
        await count(
            "SELECT count(*) FROM events WHERE tenant_id = $1::uuid AND payload->>'field_id' = $2",
            live.tenant,
            field,
        ),
    )


async def _ask_for_task(
    main, live, user, field: str, path: str, *, create_field_task: bool = True
) -> tuple[object, tuple[int, ...]]:
    """``(200 or the refusal, rows written)`` of one request that asks for a task on ``field``."""
    if path == "weather":
        url = "/api/v1/weather/tasks/from-operation-plan"
        body = {"field_id": field, "lat": 15.302, "lon": 44.202, "operation": "spraying"}
        # Each request is its own: this measures who may write, not the replay.
        body["notes"] = uuid.uuid4().hex
    else:
        url = "/api/v1/work-orders/from-recommendation"
        rec = {"id": f"rec-{uuid.uuid4().hex[:8]}", "action": "irrigation"}
        body = {"field_id": field, "recommendation": rec, "create_field_task": create_field_task}
    before = await _written(live, field)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        r = await client.post(
            url, json=body, headers={"Authorization": f"Bearer {main.create_token(user)}"}
        )
    rows = tuple(b - a for a, b in zip(before, await _written(live, field), strict=True))
    if r.status_code == 200:
        return OK, rows
    detail = r.json().get("detail")
    code = detail.get("reason_code") if isinstance(detail, dict) else None
    return (r.status_code, None if code == "field_not_found" else code), rows


async def _the_task_step_alone_refuses_too(live, user, field: str):
    """The step called on a stored work order, without the route's own check before it."""
    from api.routers.tasks import create_field_task_from_work_order
    from fastapi import HTTPException

    work_order = await live.admin.fetchval(
        "INSERT INTO work_orders (tenant_id, field_id, wo_type, status, payload) VALUES"
        " ($1::uuid, $2, 'irrigation', 'planned', '{}'::jsonb) RETURNING work_order_id::text",
        live.tenant,
        field,
    )
    before = await _written(live, field)
    with pytest.raises(HTTPException) as refused:
        await create_field_task_from_work_order(user, work_order)
    assert refused.value.status_code == 403
    assert await _written(live, field) == before


@pytest.mark.parametrize("path", ["weather", "work-order"])
@pytest.mark.parametrize("flag", [None, "1"], ids=["flag-off", "flag-on"])
def test_a_task_is_asked_of_its_owner_only_on_a_field_the_caller_may_write(monkeypatch, flag, path):
    from tests_v9.field_task_owner_inprocess import install

    main, _farm_scope = _platform()
    from api import decision_service_client
    from api.routers import weather as weather_router

    async def plan(**_kwargs):
        return {"operations": [WINDOW], "recommended_now": [WINDOW], "top_recommendation": WINDOW}

    told: list[str] = []

    async def record_decision(payload, *, tenant_id=None):
        told.append(payload["field_id"])
        return {"authoritative": True, "persisted": True, "decision_id": payload["decision_id"]}

    monkeypatch.setattr(weather_router, "weather_operation_plan", plan)
    # decision-service commits on its own: a request refused after it was told leaves a decision.
    monkeypatch.setattr(decision_service_client, "record_decision", record_decision)
    monkeypatch.setenv("WORK_ORDER_FIELD_TASK_LINK_ENABLED", "1")
    install(monkeypatch, DSN)  # the task's owner, as the restricted role, with no farm scope
    # What an accepted request writes: the task with its decision, or with its work order.
    wrote = (1, 1, 0) if path == "weather" else (1, 0, 1)

    async def case(main, live):
        fields = {key: f"n06-{key}-0-{live.tag}" for key in ("a", "b", "none")}
        await live.admin.execute(
            "UPDATE fields SET geom = ST_GeomFromText($1, 4326) WHERE field_id = ANY($2)",
            RING,
            list(fields.values()),
        )
        await live.grant(f"g-{live.tag}", live.farm_a)
        people = {
            "owner": _user(live.tenant, "owner", f"o-{live.tag}"),
            "granted": _user(live.tenant, "manager", f"g-{live.tag}"),
            "ungranted": _user(live.tenant, "manager", f"m-{live.tag}"),
        }
        expected = {
            "owner": {"a": OK, "b": OK, "none": OK},
            "granted": {"a": OK, "b": HIDDEN, "none": REFUSED},
            "ungranted": {"a": HIDDEN, "b": HIDDEN, "none": REFUSED},
        }
        for who, answers in expected.items():
            for key, answer in answers.items():
                answer = answer if flag else OK
                told.clear()
                got, rows = await _ask_for_task(main, live, people[who], fields[key], path)
                assert got == answer, (who, key, got)
                asked = [fields[key]] if answer == OK and path == "weather" else []
                assert told == asked, (who, key, told)
                if answer == OK:
                    assert rows[:3] == wrote, (who, key, rows)
                else:
                    assert rows == (0, 0, 0, 0), (who, key, rows)
        if flag and path == "work-order":
            await _the_task_step_alone_refuses_too(live, people["granted"], fields["none"])
            # The check is the task's: a work order that makes none is written as before it.
            alone = (OK, (0, 0, 1))
            for asks, link in ((False, "1"), (True, "0")):
                monkeypatch.setenv("WORK_ORDER_FIELD_TASK_LINK_ENABLED", link)
                got, rows = await _ask_for_task(
                    main, live, people["granted"], fields["none"], path, create_field_task=asks
                )
                assert (got, rows[:3]) == alone, (asks, link, got, rows)

    _run(monkeypatch, flag, case)


def test_the_field_stays_on_its_farm_until_the_task_is_written(monkeypatch):
    """The scope is checked before the owner is asked: another farm's manager must not move the
    field in between, or the task would land on a farm its author may not write."""
    from tests_v9.field_task_owner_inprocess import install

    main, _farm_scope = _platform()
    from api.routers import tasks as task_client
    from api.routers import weather as weather_router

    async def plan(**_kwargs):
        return {"operations": [WINDOW], "recommended_now": [WINDOW], "top_recommendation": WINDOW}

    monkeypatch.setattr(weather_router, "weather_operation_plan", plan)
    monkeypatch.setenv("WORK_ORDER_FIELD_TASK_LINK_ENABLED", "1")
    install(monkeypatch, DSN)
    ask_the_owner = task_client._owner_call

    async def case(main, live):
        field, move = f"n06-a-0-{live.tag}", "UPDATE fields SET farm_id = $1 WHERE field_id = $2"
        await live.admin.execute(
            "UPDATE fields SET geom = ST_GeomFromText($1, 4326) WHERE field_id = $2", RING, field
        )
        await live.grant(f"g-{live.tag}", live.farm_a)
        manager = _user(live.tenant, "manager", f"g-{live.tag}")
        moves = []

        async def move_it_meanwhile(method, path, *args, **kwargs):
            if (method, path) == ("POST", task_client.OWNER_TASKS_PATH):
                try:
                    async with live.admin.transaction():
                        await live.admin.execute("SET LOCAL lock_timeout = '200ms'")
                        moves.append(await live.admin.execute(move, live.farm_b, field))
                except asyncpg.LockNotAvailableError:
                    moves.append("waits")
            return await ask_the_owner(method, path, *args, **kwargs)

        monkeypatch.setattr(task_client, "_owner_call", move_it_meanwhile)
        for path in ("weather", "work-order"):
            got, rows = await _ask_for_task(main, live, manager, field, path)
            assert (got, rows[0]) == (OK, 1), (path, got, rows)
        assert moves == ["waits", "waits"]
        assert await live.admin.execute(move, live.farm_b, field) == "UPDATE 1"

    _run(monkeypatch, "1", case)


async def _plan(**_kwargs):
    return {"operations": [WINDOW], "recommended_now": [WINDOW], "top_recommendation": WINDOW}


def _slow_owner(monkeypatch, create):
    """The task's owner, whose create call first awaits ``create(n)`` for its n-th call."""
    from tests_v9.field_task_owner_inprocess import install

    _platform()
    from api.routers import tasks as task_client
    from api.routers import weather as weather_router

    monkeypatch.setattr(weather_router, "weather_operation_plan", _plan)
    monkeypatch.setenv("WORK_ORDER_FIELD_TASK_LINK_ENABLED", "1")
    install(monkeypatch, DSN)
    ask, calls = task_client._owner_call, []

    async def slow(method, path, *args, **kwargs):
        if (method, path) == ("POST", task_client.OWNER_TASKS_PATH):
            calls.append(path)
            await create(len(calls))
        return await ask(method, path, *args, **kwargs)

    monkeypatch.setattr(task_client, "_owner_call", slow)


async def _with_equal_requests(monkeypatch, main, live, pool_size: int, case):
    """``case(send, client, field)``: ``send()`` is one and the same weather request each time."""
    field = f"n06-a-0-{live.tag}"
    await live.admin.execute(
        "UPDATE fields SET geom = ST_GeomFromText($1, 4326) WHERE field_id = $2", RING, field
    )
    await live.grant(f"g-{live.tag}", live.farm_a)
    token = main.create_token(_user(live.tenant, "manager", f"g-{live.tag}"))
    body = {"field_id": field, "lat": 15.302, "lon": 44.202, "operation": "spraying"}
    pool = await asyncpg.create_pool(DSN, min_size=pool_size, max_size=pool_size)
    monkeypatch.setattr(main, "_DB_POOL", pool)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://platform",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:

            def send():
                return client.post("/api/v1/weather/tasks/from-operation-plan", json=body)

            await case(send, client, field)
    finally:
        await pool.close()


def _one_task(answers) -> bool:
    named = {(r.json()["task"]["task_id"], r.json()["weather_decision_id"]) for r in answers}
    return len(named) == 1 and None not in named.pop()


@pytest.mark.parametrize("flag", [None, "1"], ids=["flag-off", "flag-on"])
def test_replays_of_one_request_do_not_queue_behind_one_another(monkeypatch, flag):
    """Six equal requests: the first creates, then the other five are with the owner together. In
    a queue of one they would hold a connection each for as long as the owner takes, times six."""
    together = asyncio.Barrier(5)

    async def create(nth: int):
        if nth == 1:
            await asyncio.sleep(0.3)  # the others are waiting for its lock by now
        else:
            await asyncio.wait_for(together.wait(), 5)

    _slow_owner(monkeypatch, create)

    async def case(main, live):
        async def at_once(send, _client, field):
            answers = await asyncio.gather(*(send() for _ in range(6)))
            assert [r.status_code for r in answers] == [200] * 6, [r.text for r in answers]
            assert sorted(r.json()["replayed"] for r in answers) == [False] + [True] * 5
            assert _one_task(answers)
            assert (await _written(live, field))[:2] == (1, 1)

        await _with_equal_requests(monkeypatch, main, live, 8, at_once)

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", [None, "1"], ids=["flag-off", "flag-on"])
def test_equal_requests_wait_a_short_time_for_a_hanging_owner(monkeypatch, flag):
    """The first request's owner does not answer. The equal ones are told to try again and write
    nothing, a request that has nothing to do with them gets a connection, and a retry afterwards
    is the first one's task and decision."""
    answer_now = asyncio.Event()

    async def create(nth: int):
        if nth == 1:
            await answer_now.wait()

    _slow_owner(monkeypatch, create)

    async def case(main, live):
        async def hanging(send, client, field):
            requests = [asyncio.create_task(send()) for _ in range(4)]  # every connection
            try:
                await asyncio.sleep(0.2)
                read = await asyncio.wait_for(client.get(f"/api/v1/fields/{field}"), 6)
                assert read.status_code == 200, read.text
                done, waiting = await asyncio.wait(requests, timeout=6)
                assert (len(done), len(waiting)) == (3, 1)
                for refused in (r.result() for r in done):
                    assert refused.status_code == 503, refused.text
                    assert refused.json()["detail"]["reason_code"] == "write_in_progress"
                    assert refused.headers["Retry-After"] == "2"
                assert (await _written(live, field))[:2] == (0, 0)
            finally:
                answer_now.set()
                answers = await asyncio.gather(*requests)
            first = next(r for r in answers if r.status_code == 200)
            retry = await send()
            assert (first.json()["replayed"], retry.json()["replayed"]) == (False, True)
            assert _one_task([first, retry])
            assert (await _written(live, field))[:2] == (1, 1)

        await _with_equal_requests(monkeypatch, main, live, 4, hanging)

    _run(monkeypatch, flag, case)


def test_the_bounded_wait_is_the_locking_statements_alone(monkeypatch):
    """The rest of the transaction keeps its own limit, and another failure is not "try again"."""

    async def case(_main, live):
        from api.idempotency import take_lock

        async with live.admin.transaction():
            await take_lock(live.admin, "SELECT pg_advisory_xact_lock($1::bigint)", 1)
            assert await live.admin.fetchval("SHOW lock_timeout") == "0"
        with pytest.raises(asyncpg.UndefinedTableError):
            async with live.admin.transaction():
                await take_lock(live.admin, "SELECT 1 FROM n06_no_such_table WHERE $1", True)

    _run(monkeypatch, None, case)


@pytest.mark.parametrize("path", ["weather", "work-order"])
def test_a_task_waits_a_short_time_for_an_open_edit_of_its_field(monkeypatch, path):
    """The field's lock is asked for under the farm scope: an edit that stays open is a 503 that
    can be tried again and writes nothing, on both paths; also no work order without its task."""

    async def create(_nth: int):
        return None

    _slow_owner(monkeypatch, create)

    async def case(main, live):
        field = f"n06-a-0-{live.tag}"
        await live.admin.execute(
            "UPDATE fields SET geom = ST_GeomFromText($1, 4326) WHERE field_id = $2", RING, field
        )
        await live.grant(f"g-{live.tag}", live.farm_a)
        manager = _user(live.tenant, "manager", f"g-{live.tag}")
        editor = await asyncpg.connect(ADMIN_DSN)
        try:
            edit = editor.transaction()
            await edit.start()
            await editor.execute("UPDATE fields SET name = 'open' WHERE field_id = $1", field)
            got = await asyncio.wait_for(_ask_for_task(main, live, manager, field, path), 8)
            await edit.commit()
        finally:
            await editor.close()
        assert got == ((503, "write_in_progress"), (0, 0, 0, 0))
        again, rows = await _ask_for_task(main, live, manager, field, path)
        assert (again, rows[0]) == (OK, 1)

    _run(monkeypatch, "1", case)


@pytest.mark.parametrize("flag", [None, "1"], ids=["flag-off", "flag-on"])
def test_a_task_is_changed_only_by_a_caller_who_may_write_on_its_field(monkeypatch, flag):
    """The owner changes any task of the tenant, so who may ask is the platform's own check."""
    from tests_v9.field_task_owner_inprocess import install

    main, _farm_scope = _platform()
    install(monkeypatch, DSN)

    async def case(main, live):
        await live.grant(f"g-{live.tag}", live.farm_a)
        people = {
            "owner": (_user(live.tenant, "owner", f"o-{live.tag}"), {"a", "b", "none"}),
            "granted": (_user(live.tenant, "manager", f"g-{live.tag}"), {"a"}),
            "ungranted": (_user(live.tenant, "manager", f"m-{live.tag}"), set()),
            "another tenant": (_user(live.other, "owner", f"x-{live.tag}"), set()),
        }
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
            for who, (user, may_write) in people.items():
                if flag is None and user.tenant_id == live.tenant:
                    may_write = {"a", "b", "none"}
                headers = {"Authorization": f"Bearer {main.create_token(user)}"}
                for key in ("a", "b", "none"):
                    task = await live.admin.fetchval(
                        "INSERT INTO field_tasks (tenant_id, field_id, task_type, status)"
                        " VALUES ($1::uuid, $2, 'irrigation', 'pending') RETURNING task_id::text",
                        live.tenant,
                        f"n06-{key}-0-{live.tag}",
                    )
                    r = await client.patch(
                        f"/api/v1/tasks/{task}", json={"status": "in_progress"}, headers=headers
                    )
                    stored = await live.admin.fetchval(
                        "SELECT status FROM field_tasks WHERE task_id = $1::uuid", task
                    )
                    allowed = key in may_write
                    expected = (200, "in_progress") if allowed else (404, "pending")
                    assert (r.status_code, stored) == expected, (who, key, r.text)

    _run(monkeypatch, flag, case)


def test_without_v287_only_the_owner_has_a_farm_scope(monkeypatch):
    main, farm_scope = _platform()
    from fastapi import HTTPException

    async def case(main, live):
        worker = _user(live.tenant, "worker", f"w-{live.tag}")
        owner = _user(live.tenant, "owner", f"o-{live.tag}")
        migrated = live.admin.transaction()
        await migrated.start()
        try:  # v287's table is away for this transaction only; the change is rolled back
            await live.admin.execute("ALTER TABLE farm_access_grants RENAME TO n06_grants_away")
            with pytest.raises(HTTPException) as refused:
                await farm_scope.require_server_farm_scope(live.admin, worker)
            await farm_scope.require_server_farm_scope(live.admin, owner)
        finally:
            await migrated.rollback()
        assert (refused.value.status_code, refused.value.detail) == (503, "farm_scope_unavailable")
        assert not worker.farm_scope_loaded and not worker.farm_access_all
        assert owner.farm_scope_loaded and owner.farm_access_all

    _run(monkeypatch, None, case)


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_agriai_requires_current_grant_and_exact_owner_field_binding(monkeypatch, flag):
    _platform()
    from api import service_token_auth

    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    key = "test-agriai-field-assertion-key-with-more-than-32-characters"
    token = "test-agriai-field-service-token"
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", key)
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", token)
    monkeypatch.setattr(service_token_auth, "claim_assertion_once", lambda *args: None)

    async def case(main, live):
        agronomist = _user(live.tenant, "agronomist", f"a-{live.tag}")
        owner = _user(live.tenant, "owner", f"o-{live.tag}")
        viewer = _user(live.tenant, "viewer", f"v-{live.tag}")
        foreign_owner = _user(live.other, "owner", f"f-{live.tag}")
        await live.grant(agronomist.user_id, live.farm_a)

        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:

            async def check(
                user, key_name, farm_id, status, *, caller="supervisor-agent", bearer=True
            ):
                field_id = f"n06-{key_name}-0-{live.tag}"
                path = quote(f"/internal/fields/{field_id}/state")
                headers = tenant_assertion_headers(
                    key=key,
                    key_id="current",
                    service=caller,
                    tenant_id=user.tenant_id,
                    method="GET",
                    path=path,
                )
                headers["X-Agent-Token"] = token
                if bearer:
                    headers["Authorization"] = f"Bearer {main.create_token(user)}"
                result = await client.get(
                    path,
                    params={"tenant_id": user.tenant_id, "agriai_farm_id": farm_id},
                    headers=headers,
                )
                assert result.status_code == status, result.text
                if status == 200:
                    assert result.json() == {
                        "status": "authorized",
                        "tenant_id": user.tenant_id,
                        "user_id": user.user_id,
                        "farm_id": farm_id,
                        "field_id": field_id,
                    }

            await check(agronomist, "a", live.farm_a, 200)
            await check(agronomist, "b", live.farm_a, 404)
            await check(agronomist, "b", live.farm_b, 404)
            await check(owner, "b", live.farm_b, 200)
            await check(owner, "none", live.farm_a, 404)
            await check(viewer, "a", live.farm_a, 403)
            await check(foreign_owner, "a", live.farm_a, 404)
            await check(owner, "a", live.farm_a, 401, bearer=False)
            await check(owner, "a", live.farm_a, 403, caller="ai_agronomist")

            # A database error in the middle of the check is no answer, so never a yes. The error
            # is PostgreSQL's own: it takes no zero byte in a text, and the ID is checked nowhere
            # before the farm is looked up.
            await check(owner, "a\0", live.farm_a, 503)
            await check(agronomist, "a\0", live.farm_a, 503)
            await check(owner, "a", live.farm_a, 200)

            await live.admin.execute(
                "UPDATE farm_access_grants SET is_active = false"
                " WHERE tenant_id = $1::uuid AND user_id = $2 AND farm_id = $3",
                live.tenant,
                agronomist.user_id,
                live.farm_a,
            )
            await check(agronomist, "a", live.farm_a, 404)

    _run(monkeypatch, flag, case)


def test_grant_revoked_during_weather_is_rechecked_even_without_the_rls_switch(monkeypatch):
    async def case(_main, live):
        from api import recommendations_hub as loader
        from api.routers import fields
        from fastapi import HTTPException

        field = f"n06-a-0-{live.tag}"
        actor = _user(live.tenant, "manager", f"reader-{live.tag}")
        await live.grant(actor.user_id, live.farm_a)

        async def revoke(*args):
            assert actor.farm_scope_loaded and live.farm_a in actor.farm_ids_access
            await live.admin.execute(
                "UPDATE farm_access_grants SET is_active=false WHERE tenant_id=$1::uuid AND user_id=$2",
                live.tenant,
                actor.user_id,
            )
            return False, frozenset()

        monkeypatch.setattr(loader, "load_weather", revoke)
        with pytest.raises(HTTPException) as denied:
            await fields.field_recommendations(field, user=actor)
        assert denied.value.status_code == 403 and live.farm_a not in actor.farm_ids_access

    _run(monkeypatch, None, case)


def test_weather_mirror_sees_only_committed_tasks_and_cannot_undo_them(monkeypatch):
    """A separate connection must see both writes before best-effort HTTP starts."""

    async def create(_nth):
        return None

    _slow_owner(monkeypatch, create)
    from api import decision_service_client

    async def case(main, live):
        async def check(send, _client, field):
            seen = []

            async def unavailable(payload, tenant_id):
                seen.append((tenant_id, payload["field_id"], (await _written(live, field))[:2]))
                raise RuntimeError("mirror unavailable")

            monkeypatch.setattr(decision_service_client, "record_decision", unavailable)
            first, replay = await send(), await send()
            assert first.status_code == replay.status_code == 200
            assert _one_task([first, replay])
            assert seen == [(str(live.tenant), field, (1, 1))]

        await _with_equal_requests(monkeypatch, main, live, 3, check)

    _run(monkeypatch, "1", case)
