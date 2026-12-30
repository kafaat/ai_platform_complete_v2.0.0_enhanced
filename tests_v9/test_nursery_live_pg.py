"""Nursery batches over HTTP on the migrated database, as a login that RLS binds.

Only the signed-in person is substituted. The operations route, its permissions, the tenant
transaction, the seed stock and ``nursery_events`` are the real ones. Every test has its own
tenant, so nothing depends on what else the database holds.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from tests_v9.test_nursery_measurements import ready_commands

ROOT = Path(__file__).resolve().parents[1]
ROUTE = "/api/v1/farm-ledger/operations"
DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _no_database(why):
    if os.getenv("NURSERY_CERTIFICATION_REQUIRED") == "1":
        pytest.fail(f"a certifying runner needs the migrated database: {why}")
    pytest.skip(f"needs the migrated database: {why}")


def _today() -> date:
    return datetime.now(ZoneInfo("Asia/Aden")).date()


class Nursery:
    """One tenant with two farms, a counted seed lot and two planted fields."""

    def __init__(self, db, client, tenant, tag):
        self.db, self.client, self.tenant, self.tag = db, client, tenant, tag
        self.farm, self.farm2 = f"nf1-{tag}", f"nf2-{tag}"
        self.lot, self.item = f"nlot-{tag}", f"nitem-{tag}"
        self.revisions: dict[str, int] = {}

    def of(self, name):
        return f"{name}-{self.tag}"

    async def build(self):
        db = self.db
        for farm in (self.farm, self.farm2):
            await db.execute(
                "INSERT INTO farms(farm_id,tenant_id,name,timezone) VALUES($1,$2,'n','Asia/Aden')",
                farm,
                self.tenant,
            )
        await db.execute(
            "INSERT INTO inventory_items(item_id,tenant_id,name,category) VALUES($1,$2,'tomato','seed')",
            self.item,
            self.tenant,
        )
        await self.lot_of(self.lot)
        for i, quantity in enumerate((440, 340), 1):
            await self.planted(i, quantity, "B1")
        return self

    async def lot_of(self, lot, quantity=2000):
        await self.db.execute(
            """INSERT INTO inventory_batches
                 (batch_id,tenant_id,item_id,quantity,unit,batch_code,supplier,received_at,expiry_date)
               VALUES($1,$2,$3,$4,'unit','lot','supplier',$5,$6)""",
            lot,
            self.tenant,
            self.item,
            quantity,
            _today() - timedelta(days=1),
            _today() + timedelta(days=90),
        )

    async def planted(self, i, quantity, batch, farm=None, field=None):
        """Planting activity ``i``, in its own field unless ``field`` names an earlier one."""
        place = field or i
        if not field:
            await self.db.execute(
                "INSERT INTO fields(field_id,name,tenant_id,farm_id) VALUES($1,$1,$2,$3)",
                self.of(f"f{i}"),
                self.tenant,
                farm or self.farm,
            )
            await self.db.execute(
                """INSERT INTO seasons(season_id,field_id,tenant_id,crops,status)
                   VALUES($1,$2,$3,'[]'::jsonb,'active')""",
                self.of(f"s{i}"),
                self.of(f"f{i}"),
                self.tenant,
            )
        await self.db.execute(
            """INSERT INTO activities(activity_id,tenant_id,field_id,season_id,activity_type,details,
                                      performed_on,status)
               VALUES($1,$2,$3,$4,'planting',$5::jsonb,$6,'done')""",
            self.of(f"act{i}"),
            self.tenant,
            self.of(f"f{place}"),
            self.of(f"s{place}"),
            json.dumps({"unit": "seedlings", "quantity": quantity, "nursery_batch_id": batch}),
            _today(),
        )

    async def corrected(self, i, *, quantity=None, performed_on=None, status=None, cost=None):
        """What the activity's own writer leaves behind: new facts and a new version."""
        row = await self.db.fetchrow(
            "SELECT details,performed_on FROM activities WHERE activity_id=$1", self.of(f"act{i}")
        )
        details = json.loads(row["details"])
        if quantity:
            details["quantity"] = quantity
        if cost:
            details["cost"] = cost
        async with self.db.transaction():
            await self.db.execute("SET LOCAL session_replication_role = replica")
            await self.db.execute(
                """UPDATE activities SET details=$2::jsonb, performed_on=$3, version=version+1,
                          status=coalesce($4,status) WHERE activity_id=$1""",
                self.of(f"act{i}"),
                json.dumps(details),
                performed_on or row["performed_on"],
                status,
            )

    def body(self, kind, body, batch="B1", farm=None, expected=None):
        farm = farm or self.farm
        revision = self.revisions.get((farm, batch), 0) if expected is None else expected
        return {
            "farm_id": farm,
            "nursery_batch_id": batch,
            "kind": kind,
            "body": body,
            "expected_revision": revision,
        }

    async def raw(self, payload, actor="operator", key=None):
        return await self.client.post(
            ROUTE,
            json=payload,
            headers={"X-Actor": actor, "Idempotency-Key": str(key or uuid4())},
        )

    async def send(
        self, kind, body, batch="B1", *, farm=None, actor="operator", key=None, refused=None
    ):
        """Post one command. ``refused`` is the (status, reason) it must be refused with."""
        farm = farm or self.farm
        response = await self.raw(self.body(kind, body, batch, farm), actor, key)
        if refused:
            assert response.status_code == refused[0], (kind, response.text)
            detail = response.json()["detail"]
            named = detail.get("reason") if isinstance(detail, dict) else detail
            assert named == refused[1], (kind, detail)
            return detail
        assert response.status_code == 201, (kind, response.text)
        self.revisions[farm, batch] = response.json()["revision"]
        return response.json()

    async def read(self, batch="B1", *, farm=None, actor="operator", status=200, **params):
        response = await self.client.get(
            ROUTE,
            params={"farm_id": farm or self.farm, "nursery_batch_id": batch, **params},
            headers={"X-Actor": actor},
        )
        assert response.status_code == status, response.text
        return response.json()

    def seeds(self, quantity=100, ref="seed", certificate="cert-A", **changes):
        return {
            "inventory_batch_id": self.lot,
            "crop_id": "tomato",
            "variety_id": "fixture",
            "quantity": quantity,
            "certificate_ref": certificate,
            "certificate_expiry": (_today() + timedelta(days=30)).isoformat(),
            "purity_pct": 99,
            "germination_pct": 90,
            "evidence_ref": ref,
            **changes,
        }

    async def sown(self, batch="B1", quantity=100, farm=None):
        await self.send("sow", self.seeds(quantity, f"seed-{batch}"), batch, farm=farm)
        await self.send(
            "germinate",
            {"quantity": quantity, "uniform": quantity, "evidence_ref": f"g-{batch}"},
            batch,
            farm=farm,
        )

    async def checked(self, batch="B1", tray="tray1"):
        for kind, body, actor in ready_commands(lambda: datetime.now(UTC), tray):
            body = {**body}
            if "certificate_id" in body:
                body["certificate_id"] += f"-{batch}"
            await self.send(kind, body, batch, actor=actor)

    async def delivered(self, batch="B1", quantity=780):
        """Sown, checked, released, and accepted on one shipment."""
        await self.sown(batch, quantity)
        await self.checked(batch)
        await self.send(
            "release",
            {"quantity": quantity, "evidence_ref": f"qc-{batch}"},
            batch,
            actor="reviewer",
        )
        await self.send(
            "dispatch",
            {
                "shipment_id": "A",
                "vehicle_ref": "truck",
                "evidence_ref": f"pack-{batch}",
                "quantity": quantity,
            },
            batch,
        )
        await self.send(
            "receive",
            {"shipment_id": "A", "quantity": quantity, "evidence_ref": f"r-{batch}"},
            batch,
        )

    async def transplant(self, i, quantity, refused=None, **changes):
        body = {
            "shipment_id": "A",
            "planting_id": f"P{i}",
            "field_id": self.of(f"f{i}"),
            "season_id": self.of(f"s{i}"),
            "quantity": quantity,
            "evidence_ref": self.of(f"act{i}"),
            **changes,
        }
        return await self.send("transplant", body, refused=refused)

    async def stock(self, lot=None):
        return int(
            await self.db.fetchval(
                "SELECT quantity FROM inventory_batches WHERE batch_id=$1", lot or self.lot
            )
        )

    async def aged(self, *path, to):
        """Put a day or an hour of the batch's last snapshot where waiting would have put it."""
        async with self.db.transaction():
            await self.db.execute("SET LOCAL session_replication_role = replica")
            changed = await self.db.execute(
                """UPDATE nursery_events SET snapshot=jsonb_set(snapshot,$2::text[],to_jsonb($3::text),false)
                   WHERE event_id=(SELECT max(event_id) FROM nursery_events
                                   WHERE tenant_id=$1 AND batch_id='B1') AND snapshot #> $2 IS NOT NULL""",
                self.tenant,
                list(path),
                to.isoformat(),
            )
        assert changed == "UPDATE 1", path

    async def events(self):
        return await self.db.fetchval(
            "SELECT count(*) FROM nursery_events WHERE tenant_id=$1", self.tenant
        )


@pytest.fixture
async def nursery(monkeypatch):
    if not DSN:
        _no_database("no TEST_DATABASE_ADMIN_URL / TEST_DATABASE_URL")
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")
    monkeypatch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))
    from api import platform_runtime as runtime
    from api.routers import farm_operations_ledger
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI, Header

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "1")
    monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_DEDUCTION", "1")
    monkeypatch.setenv("FEATURE_NURSERY", "1")
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    tenant, tag = str(uuid4()), uuid4().hex[:10]
    db = await asyncpg.connect(DSN)
    role = f"nursery_rls_{tag}"
    try:
        if await db.fetchval("SELECT to_regclass('public.nursery_events')") is None:
            _no_database("nursery_events is missing")
        if not await db.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname=current_user"):
            _no_database("seeding needs an administrator")
        await db.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
            f'GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
        )

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        people = {
            "worker": (UserRole.WORKER, [f"nf1-{tag}"]),
            "viewer": (UserRole.VIEWER, [f"nf1-{tag}"]),
            "elsewhere": (UserRole.MANAGER, [f"nf2-{tag}"]),
        }

        async def identity(x_actor: str = Header("operator")):
            role_of, farms = people.get(x_actor, (UserRole.OWNER, []))
            return UserSchema(
                user_id=x_actor,
                tenant_id=str(uuid4()) if x_actor == "stranger" else tenant,
                role=role_of,
                name_ar="اختبار",
                farm_scope_loaded=x_actor in people,
                farm_ids_access=farms,
            )

        async with asyncpg.create_pool(DSN, min_size=1, max_size=4, setup=setup) as pool:
            monkeypatch.setattr(runtime, "_DB_POOL", pool)
            app = FastAPI()
            app.dependency_overrides[runtime.get_current_user] = identity
            app.include_router(farm_operations_ledger.router)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                world = Nursery(db, client, tenant, tag)
                world.pool = pool
                yield await world.build()
    finally:
        async with db.transaction():
            # The history refuses deletion; only an administrator's test clean-up goes round it.
            await db.execute("SET LOCAL session_replication_role = replica")
            for table in (
                "nursery_events",
                "commands",
                "activities",
                "seasons",
                "fields",
                "inventory_batches",
                "inventory_items",
                "farms",
            ):
                await db.execute(f"DELETE FROM {table} WHERE tenant_id::text=$1", tenant)
        if await db.fetchval("SELECT 1 FROM pg_roles WHERE rolname=$1", role):
            await db.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
        await db.close()


async def test_one_batch_from_seed_to_established_plants(nursery):
    """J05-C02: 1,000 seeds, two partial shipments, two fields, and one cost per living plant."""
    n = nursery
    key = uuid4()
    await n.send("sow", n.seeds(1000), key=key)
    again = await n.raw(n.body("sow", n.seeds(1000), expected=0), key=key)
    assert again.status_code == 201 and again.json()["revision"] == 1
    assert await n.stock() == 1000 and await n.events() == 1
    await n.send("germinate", {"quantity": 900, "uniform": 850, "evidence_ref": "bench"})
    await n.send("loss", {"quantity": 50, "reason": "abnormal", "evidence_ref": "culled"})
    await n.send("loss", {"quantity": 50, "reason": "mortality", "evidence_ref": "dead"})
    before = await n.read()
    assert before["state"]["losses"] == {"ungerminated": 100, "abnormal": 50, "mortality": 50}
    assert before["advice"]["status"] == "abstain"
    await n.checked()
    await n.send("release", {"quantity": 800, "evidence_ref": "qc"}, actor="reviewer")
    for shipment, quantity in (("A", 450), ("B", 350)):
        await n.send(
            "dispatch",
            {
                "shipment_id": shipment,
                "vehicle_ref": f"v-{shipment}",
                "evidence_ref": f"pack-{shipment}",
                "quantity": quantity,
            },
        )
    # Two people receive the same truck. One revision, one receipt; the winner's replay is quiet.
    tries = [
        (n.body("receive", {"quantity": 200, "shipment_id": "A", "evidence_ref": f"t{i}"}), uuid4())
        for i in range(2)
    ]
    replies = await asyncio.gather(*(n.raw(body, key=key) for body, key in tries))
    assert sorted(r.status_code for r in replies) == [201, 409], [r.text for r in replies]
    won = [r.status_code for r in replies].index(201)
    n.revisions[n.farm, "B1"] = replies[won].json()["revision"]
    replay = await n.raw(tries[won][0], key=tries[won][1])
    assert replay.json()["revision"] == n.revisions[n.farm, "B1"]
    assert (await n.read())["state"]["accepted"] == 200
    for shipment, quantity in (("A", 240), ("B", 340)):
        await n.send(
            "receive",
            {
                "quantity": quantity,
                "shipment_id": shipment,
                "rejected": 10,
                "rejection_reason": "damage",
                "evidence_ref": f"final-{shipment}",
            },
        )
    await n.send(
        "cost", {"source_ref": "c", "category": "seed", "amount": "74000", "currency": "YER"}
    )
    for i, quantity in ((1, 440), (2, 340)):
        await n.send("transfer", {"source_ref": f"t{i}", "quantity": quantity})
    done = {"costs_confirmed": True}
    await n.send("close", done, refused=(409, "rejection_disposition_pending"))
    for shipment in ("A", "B"):
        await n.send(
            "resolve_rejection",
            {
                "shipment_id": shipment,
                "receipt_ref": f"final-{shipment}",
                "restocked": 0,
                "discarded": 10,
                "reason": "confirmed",
                "evidence_ref": f"disposal-{shipment}",
            },
            actor="reviewer",
        )
    await n.send("close", done, actor="reviewer")
    await n.transplant(1, 440)
    second = {"shipment_id": "B", "planting_id": "P2", "evidence_ref": n.of("act2")}
    second |= {"field_id": n.of("f2"), "season_id": n.of("s2")}
    await n.send(
        "transplant", {**second, "quantity": 330}, refused=(409, "planting_evidence_mismatch")
    )
    await n.send("transplant", {**second, "quantity": 340})
    await n.send("census", {"planting_id": "P1", "quantity": 420, "evidence_ref": "n1"})
    assert (await n.read())["metrics"]["cost_per_established"] is None
    await n.send("census", {"planting_id": "P2", "quantity": 320, "evidence_ref": "n2"})
    final = await n.read()
    state, metrics = final["state"], final["metrics"]
    assert (state["planted"], state["established"], state["field_lost"]) == (780, 740, 40)
    assert Decimal(metrics["cost_per_established"]) == 100 and metrics["cost_per_sold"] is None
    assert state["plantings"]["P1"]["census_age_days"] == 0
    assert final["advice"]["status"] == "evidence_only" and not final["advice"]["actionable"]
    assert await n.events() == final["revision"]


async def test_each_action_asks_for_its_own_permission_and_farm(nursery):
    n = nursery
    denied = (403, "nursery_access_denied")
    await n.send("sow", n.seeds(), actor="worker", refused=denied)
    await n.send("sow", n.seeds(), actor="elsewhere", refused=denied)
    await n.sown()
    cost = {"source_ref": "c", "category": "seed", "amount": "9", "currency": "YER"}
    for kind, body in (
        ("cost", cost),
        ("loss", {"quantity": 1, "reason": "damage", "evidence_ref": "l"}),
        ("release", {"quantity": 1, "evidence_ref": "q"}),
        ("census", {"planting_id": "P", "quantity": 1, "evidence_ref": "n"}),
        ("reconcile_planting", {"planting_id": "P", "evidence_ref": "n"}),
        ("void_line", {"line_ref": "c", "reason": "wrong"}),
    ):
        await n.send(kind, body, actor="worker", refused=denied)
    assert await n.events() == 2 and await n.stock() == 1900
    await n.send("cost", cost)
    # Who may see the batch but not the money sees no money, in any part of the answer.
    seen = await n.read(actor="viewer")
    assert "economics" not in json.dumps(seen) and "metrics" not in seen
    assert "unallocated_expenses" not in seen
    owner = await n.read()
    assert owner["metrics"] and owner["state"]["economics"]["costs"]
    await n.read(actor="elsewhere", status=403)
    await n.read(actor="stranger", status=404)
    await n.read(actor="viewer", status=403, compare_nursery_batch_id="B1")


async def test_sowing_takes_the_seed_once_and_a_refusal_takes_none(nursery, monkeypatch):
    n = nursery
    await n.lot_of(n.of("other"), 50)
    await n.send("sow", n.seeds(germination_pct=101), refused=(422, "invalid_nursery_payload"))
    unverified = (409, "verified_counted_seed_lot_required")
    await n.send("sow", n.seeds(inventory_batch_id="no-such-lot"), refused=unverified)
    monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_DEDUCTION", "0")
    await n.send("sow", n.seeds(), refused=(409, "inventory_deduction_disabled"))
    monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_DEDUCTION", "1")
    assert await n.stock() == 2000 and await n.events() == 0
    key = uuid4()
    await n.send("sow", n.seeds(), key=key)
    # The key is the operation's own: neither another batch nor a plain operation may reuse it.
    other = await n.raw(n.body("sow", n.seeds(ref="x"), "B2"), key=key)
    assert other.status_code == 409, other.text
    plain = await n.raw(
        {"operation_date": _today().isoformat(), "operation_type": "planting", "farm_id": n.farm},
        key=key,
    )
    assert plain.status_code == 409, plain.text
    # One certificate describes one lot, one variety and one grade.
    for change in (
        {"variety_id": "other"},
        {"purity_pct": 96},
        {"inventory_batch_id": n.of("other")},
        {"certificate_ref": "cert-C", "variety_id": "other"},
    ):
        await n.send(
            "sow",
            n.seeds(10, "again", **change),
            "B3",
            farm=n.farm2,
            refused=(409, "seed_certificate_conflict"),
        )
    assert await n.stock() == 1900 and await n.stock(n.of("other")) == 50
    await n.send("sow", n.seeds(10, "again"), "B3", farm=n.farm2)
    assert await n.stock() == 1890


async def test_release_waits_for_the_checks_and_another_person(nursery):
    n = nursery
    await n.sown()
    release = {"quantity": 100, "evidence_ref": "qc"}
    detail = await n.send(
        "release", release, actor="reviewer", refused=(409, "nursery_inspection_incomplete")
    )
    assert {"active_tray_required", "ec_missing", "floor_unchecked"} <= set(detail["gaps"])
    await n.checked()
    await n.send("release", release, refused=(409, "independent_review_required"))
    # Whoever did only one of the checks does not sign for them either.
    again = {"task": "floor", "action": "complete", "evidence_ref": "floor-again"}
    await n.send("maintenance", again, actor="helper")
    independent = (409, "independent_review_required")
    await n.send("release", release, actor="helper", refused=independent)
    stale = await n.raw(n.body("release", release, expected=1), actor="reviewer")
    assert stale.status_code == 409 and stale.json()["detail"] == "nursery_revision_conflict"
    await n.send("release", release, actor="reviewer")
    assert (await n.read())["state"]["released"] == 100
    # Its days are counted on the farm's own calendar.
    zone = "SELECT DISTINCT snapshot->>'timezone' FROM nursery_events WHERE tenant_id=$1"
    assert [row[0] for row in await n.db.fetch(zone, n.tenant)] == ["Asia/Aden"]


async def test_commands_of_one_farm_take_turns(nursery):
    n = nursery
    async with n.db.transaction():
        await n.db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 3))", f"nursery:{n.tenant}:{n.farm}"
        )
        waiting = asyncio.create_task(n.send("sow", n.seeds()))
        await n.send("sow", n.seeds(ref="other farm"), "B2", farm=n.farm2)
        done, _ = await asyncio.wait({waiting}, timeout=0.3)
        assert not done
        await n.read(status=404)  # readers do not wait
    await waiting


async def test_damage_any_batch_reports_stands_until_that_batch_repairs_it(nursery):
    n = nursery
    for batch in ("B1", "B2", "B3"):
        await n.sown(batch)
    await n.checked("B1")
    release = {"quantity": 100, "evidence_ref": "qc"}
    await n.send("release", release, actor="reviewer")

    async def net(batch, action):
        body = {"task": "net", "action": action, "evidence_ref": f"net-{batch}-{action}"}
        await n.send("maintenance", body, batch)

    dispatch = {"quantity": 60, "shipment_id": "S", "vehicle_ref": "v", "evidence_ref": "pack"}
    held = (409, "nursery_inspection_incomplete")
    await net("B2", "damage")
    await net("B3", "damage")
    assert "farm_damage" in (await n.read())["gaps"]
    await n.send("dispatch", dispatch, refused=held)
    # Two batches may report two nets: one repair does not answer for the other.
    await net("B2", "repair")
    await net("B1", "complete")
    assert "farm_damage" in (await n.read())["gaps"]
    await net("B3", "repair")
    assert "farm_damage" in (await n.read())["gaps"]
    await net("B1", "complete")
    assert "farm_damage" not in (await n.read())["gaps"]
    # What was released before the damage is reviewed again.
    await n.send("dispatch", dispatch, refused=(409, "release_required"))
    await n.send("release", {**release, "evidence_ref": "qc2"}, actor="reviewer")
    await n.send("dispatch", dispatch)


async def test_one_tray_serves_one_batch_until_it_is_returned_and_cleaned(nursery):
    n = nursery
    await n.sown("B1")
    await n.sown("B2")
    use = {"tray_id": "tray1", "max_uses": 3}
    await n.send("tray_use", use)
    for kind, body in (
        ("tray_return", {"tray_id": "tray1", "condition": "intact", "evidence_ref": "back"}),
        ("tray_sanitize", {"tray_id": "tray1", "method": "steam", "evidence_ref": "clean"}),
    ):
        refused = await n.raw(n.body("tray_use", use, "B2"))
        assert refused.status_code == 409, refused.text
        await n.send(kind, body)
    await n.send("tray_use", use, "B2")
    assert (await n.read("B2"))["state"]["trays"]["tray1"]["uses"] == 2


async def test_a_shared_expense_is_shared_once_over_the_whole_tenant(nursery):
    n = nursery
    await n.sown("B1")
    await n.sown("B2", farm=n.farm2)
    share = {"category": "media", "currency": "YER", "pool_ref": "invoice", "pool_amount": "100"}
    await n.send("cost", {**share, "source_ref": "c1", "amount": "60"})
    assert (await n.read())["unallocated_expenses"] == {"invoice": "40"}
    whole = {"category": "media", "currency": "YER", "source_ref": "invoice", "amount": "100"}
    await n.send("cost", whole, refused=(409, "expense_already_charged"))
    # The batch does not close while part of its invoice is charged to nobody.
    await n.send("loss", {"quantity": 100, "reason": "mortality", "evidence_ref": "l"})
    unshared = (409, "shared_expense_unallocated")
    await n.send("close", {"costs_confirmed": True}, actor="reviewer", refused=unshared)
    over = await n.raw(n.body("cost", {**share, "source_ref": "c2", "amount": "60"}, "B2", n.farm2))
    assert over.status_code == 409, over.text
    # A line typed wrongly is taken back, and its share returns with it.
    await n.send("void_line", {"line_ref": "c1", "reason": "typed twice"})
    assert (await n.read())["unallocated_expenses"] == {}
    await n.send("cost", {**share, "source_ref": "c2", "amount": "100"}, "B2", farm=n.farm2)
    assert (await n.read("B2", farm=n.farm2))["unallocated_expenses"] == {"invoice": "0"}
    again = await n.raw(
        n.body("cost", {**share, "source_ref": "c1", "amount": "1", "pool_ref": "new"})
    )
    assert again.status_code == 409, again.text
    await n.send("cost", {**whole, "source_ref": "bill"})
    pooled = {**share, "pool_ref": "bill", "source_ref": "c3", "amount": "10"}
    await n.send("cost", pooled, "B2", farm=n.farm2, refused=(409, "expense_already_charged"))


async def test_a_batch_on_hold_is_not_handed_over(nursery):
    n = nursery
    await n.delivered()
    await n.send("hold", {"reason": "disease", "evidence_ref": "seen"})
    held = (409, "batch_on_hold")
    sale = {"source_ref": "s", "unit_price": "1", "currency": "YER", "quantity": 5}
    await n.send("sale", sale, refused=held)
    await n.send("free", {"source_ref": "s", "quantity": 5}, refused=held)
    await n.send("transfer", {"source_ref": "own", "quantity": 780})


async def test_withdrawn_seed_is_not_sold_but_what_was_delivered_is_accounted_for(nursery):
    n = nursery
    await n.delivered()
    await n.sown("B2", 10)
    await n.send(
        "withdraw_seed_certificate",
        {"certificate_ref": "cert-A", "reason": "recall", "evidence_ref": "notice"},
        "B2",
        actor="reviewer",
    )
    assert "seed_certificate_withdrawn" in (await n.read())["gaps"]
    # No farm of the tenant sows from it again.
    await n.send(
        "sow", n.seeds(10), "B9", farm=n.farm2, refused=(409, "seed_certificate_withdrawn")
    )
    withdrawn = (409, "withdrawn_evidence")
    sale = {"source_ref": "s", "unit_price": "1", "currency": "YER", "quantity": 5}
    await n.send("sale", sale, refused=withdrawn)
    await n.send("free", {"source_ref": "s", "quantity": 5}, refused=withdrawn)
    await n.send(
        "cost", {"source_ref": "c", "category": "seed", "amount": "780", "currency": "YER"}
    )
    await n.send("transfer", {"source_ref": "own", "quantity": 780})
    await n.send("close", {"costs_confirmed": True}, actor="reviewer")
    await n.transplant(1, 440)


async def test_a_corrected_planting_is_adopted_and_nothing_else_is_blocked(nursery):
    n = nursery
    await n.delivered()
    await n.send(
        "cost", {"source_ref": "c", "category": "seed", "amount": "780", "currency": "YER"}
    )
    await n.send("transfer", {"source_ref": "own", "quantity": 780})
    await n.send("close", {"costs_confirmed": True}, actor="reviewer")
    await n.transplant(1, 440)
    await n.transplant(2, 340)
    for i, alive in ((1, 400), (2, 300)):
        await n.send("census", {"planting_id": f"P{i}", "quantity": alive, "evidence_ref": f"n{i}"})
    adopt = {"planting_id": "P1", "evidence_ref": "corrected"}
    # A corrected price is a new version of the same planting.
    await n.corrected(1, cost=50)
    assert "planting_evidence_changed" not in (await n.read())["gaps"]
    await n.send("reconcile_planting", adopt, refused=(409, "planting_evidence_unchanged"))
    await n.corrected(1, quantity=430)
    changed = await n.read()
    assert "planting_evidence_changed" in changed["gaps"]
    assert changed["metrics"]["cost_per_established"] is None
    await n.sown("B2", 10)
    refused = await n.read(status=409, compare_nursery_batch_id="B2")
    assert refused["detail"] == "planting_evidence_changed"
    refused = await n.read("B2", status=409, compare_nursery_batch_id="B1")
    assert refused["detail"] == "planting_evidence_changed"
    count = {"quantity": 390, "evidence_ref": "n3", "supersedes_ref": "n1"}
    await n.send(
        "census", {"planting_id": "P1", **count}, refused=(409, "planting_evidence_changed")
    )
    # The other field's count goes on.
    await n.send(
        "census",
        {"planting_id": "P2", "quantity": 310, "evidence_ref": "n4", "supersedes_ref": "n2"},
    )
    await n.send("reconcile_planting", adopt)
    state = (await n.read())["state"]
    assert (state["planted"], state["shipments"]["A"]["planted"]) == (770, 770)
    assert state["established"] is None and state["plantings"]["P1"]["established"] is None
    assert state["plantings"]["P1"]["corrections"][0]["quantity"] == 440
    await n.send("census", {"planting_id": "P1", **count})
    after = await n.read()
    assert after["state"]["established"] == 700 and "planting_evidence_changed" not in after["gaps"]
    # Ten delivered plants are recorded nowhere now, so no cost is given per living plant.
    assert after["metrics"]["cost_per_established"] is None
    await n.corrected(1, quantity=440)
    await n.send("reconcile_planting", {**adopt, "evidence_ref": "corrected again"})
    last = {"quantity": 390, "evidence_ref": "n5", "supersedes_ref": "n3"}
    await n.send("census", {"planting_id": "P1", **last})
    assert (await n.read())["metrics"]["cost_per_established"] is not None
    # A cancelled activity leaves no planting, and no count waits for it.
    await n.corrected(1, status="cancelled")
    assert "planting_evidence_changed" in (await n.read())["gaps"]
    await n.send("reconcile_planting", {**adopt, "evidence_ref": "cancelled"})
    state = (await n.read())["state"]
    assert (state["planted"], state["established"], state["field_lost"]) == (340, 310, 30)
    assert "planting_evidence_changed" not in (await n.read())["gaps"]


async def test_a_corrected_replacement_is_adopted_and_the_shipment_goes_on(nursery):
    n = nursery
    await n.delivered(quantity=500)
    await n.planted(3, 10, "B1", field=1)
    await n.planted(4, 30, "B1")
    await n.transplant(1, 440)
    await n.send("census", {"planting_id": "P1", "quantity": 420, "evidence_ref": "n1"})
    first = {"replacement_for": "P1", "field_id": n.of("f1"), "season_id": n.of("s1")}
    await n.transplant(3, 10, **first)
    await n.corrected(3, quantity=8)
    # A changed planting of the same shipment stops the next one until it is adopted.
    await n.transplant(4, 30, refused=(409, "planting_evidence_changed"))
    adopt = {"planting_id": "P3", "evidence_ref": "typed wrongly"}
    await n.send("reconcile_planting", adopt)
    state = (await n.read())["state"]
    assert (state["planted"], state["plantings"]["P1"]["replaced"]) == (448, 8)
    # Its day cannot be before the plants came, whoever says so.
    await n.corrected(3, performed_on=_today() - timedelta(days=40))
    refused = await n.raw(n.body("reconcile_planting", {**adopt, "evidence_ref": "too early"}))
    assert refused.status_code == 409 and "replacement_before_census" in refused.text
    await n.corrected(3, performed_on=_today(), status="cancelled")
    await n.send("reconcile_planting", {**adopt, "evidence_ref": "cancelled"})
    state = (await n.read())["state"]
    assert (state["planted"], state["plantings"]["P1"]["replaced"]) == (440, 0)
    await n.transplant(4, 30)


async def test_farms_wait_for_each_other_on_the_same_invoice_and_the_same_seed(
    nursery, monkeypatch
):
    from api import idempotency

    n = nursery
    monkeypatch.setattr(idempotency, "LOCK_WAIT_S", 0.2)
    share = {"category": "media", "currency": "YER", "pool_ref": "invoice", "pool_amount": "100"}
    await n.sown("B1")
    await n.send("cost", {**share, "source_ref": "c1", "amount": "60"})
    busy = [
        n.body("cost", {**share, "source_ref": "c2", "amount": "40"}),
        n.body("void_line", {"line_ref": "c1", "reason": "typed twice"}),
        n.body("close", {"costs_confirmed": True}),
    ]
    seed = n.body("sow", n.seeds(ref="other"), "B2", n.farm2)
    for lock, held, waiting in (
        (2, "invoice", busy),
        (0, n.lot, [seed]),
    ):
        async with n.db.transaction():
            await n.db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
                f"nursery:{n.tenant}:{held}",
                lock,
            )
            for payload in waiting:
                answer = await n.raw(payload)
                assert answer.status_code == 503, (payload["kind"], answer.text)
                assert "write_in_progress" in answer.text
    assert (await n.raw(seed)).status_code == 201
    assert (await n.raw(busy[1])).status_code == 201


async def test_history_is_kept_by_the_database_itself(nursery):
    import asyncpg

    n = nursery
    await n.sown()
    async with n.pool.acquire() as conn:
        assert not await conn.fetchval("SELECT count(*) FROM nursery_events")
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(uuid4()))
            assert not await conn.fetchval("SELECT count(*) FROM nursery_events")
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", n.tenant)
            assert await conn.fetchval("SELECT count(*) FROM nursery_events") == 2
    for sql in ("UPDATE nursery_events SET kind='x'", "DELETE FROM nursery_events"):
        with pytest.raises(asyncpg.RaiseError, match="nursery_events_append_only"):
            await n.db.execute(f"{sql} WHERE tenant_id='{n.tenant}'")
    down = (ROOT / "migrations" / "v351_nursery_events.down.sql").read_text(encoding="utf-8")
    try:
        with pytest.raises(asyncpg.RaiseError, match="Rollback would discard"):
            await n.db.execute(down)
    finally:
        await n.db.execute("ROLLBACK")
    assert await n.events() == 2


async def test_with_the_ledger_off_the_route_does_not_know_a_nursery(nursery, monkeypatch):
    n = nursery
    await n.sown()
    monkeypatch.setenv("FEATURE_NURSERY", "0")
    assert (await n.read(status=404))["detail"] == "nursery_disabled"
    listed = await n.client.get(ROUTE, params={"farm_id": n.farm})
    assert listed.status_code == 200 and listed.json()["entries"] == []
    command = await n.raw(n.body("loss", {"quantity": 1, "reason": "damage", "evidence_ref": "l"}))
    assert command.status_code == 422 and "operation_date" in command.text
    assert await n.events() == 2


@asynccontextmanager
async def _rolled_back(conn):
    """A transaction that leaves nothing behind, even when the database allowed what it must not."""
    transaction = conn.transaction()
    await transaction.start()
    try:
        yield conn
    finally:
        await transaction.rollback()


async def _written(n, conn, kind, revision=None, *, tenant=None, batch="X", snapshot=None, **facts):
    """Write one event past the API. ``facts`` is its payload; a sowing is revision 1 as a rule."""
    tenant = tenant or n.tenant
    scope = {"tenant_id": tenant, "farm_id": n.farm, "batch_id": batch, **(snapshot or {})}
    await conn.execute(
        """INSERT INTO nursery_events(tenant_id,farm_id,batch_id,revision,request_id,actor_id,
                                      recorded_at,kind,payload,snapshot)
           VALUES($1,$2,$3,$4,$5,'someone',now(),$6,$7::jsonb,$8::jsonb)""",
        tenant,
        n.farm,
        batch,
        revision or (1 if kind == "sow" else 2),
        facts.pop("request_id", None) or uuid4(),
        kind,
        json.dumps(facts),
        json.dumps(scope),
    )


async def _refused_by(constraint, n, conn, *event, **facts):
    import asyncpg

    with pytest.raises(asyncpg.IntegrityConstraintViolationError) as refusal:
        async with conn.transaction():
            await _written(n, conn, *event, **facts)
    assert refusal.value.constraint_name == constraint


@pytest.mark.parametrize("kind,names_it", [("cost", "source_ref"), ("loss", "evidence_ref")])
async def test_a_document_already_used_is_refused_and_not_answered_as_saved(
    nursery, kind, names_it
):
    n = nursery
    facts = {
        "cost": {"category": "seed", "amount": "9", "currency": "YER"},
        "loss": {"quantity": 1, "reason": "damage"},
    }[kind]
    for batch in ("B1", "B2"):
        await n.sown(batch)
    await n.send(kind, {**facts, names_it: "paper"})
    key, before = uuid4(), await n.read("B2")
    taken = (409, "nursery_duplicate_reference")
    await n.send(kind, {**facts, names_it: "paper"}, "B2", key=key, refused=taken)
    after = await n.read("B2")
    assert (await n.events(), after["revision"], after["state"]) == (5, 2, before["state"])
    # Nothing was kept of it, so its key is free for the corrected command.
    assert (await n.send(kind, {**facts, names_it: "paper-2"}, "B2", key=key))["revision"] == 3


@pytest.mark.parametrize("event", [("loss", 1), ("sow", 2)])
async def test_the_table_opens_a_batch_with_a_sowing_and_with_nothing_else(nursery, event):
    n = nursery
    async with _rolled_back(n.db) as conn:
        await _refused_by("nursery_events_check", n, conn, *event)
        await _written(n, conn, "sow")
        await _written(n, conn, "loss")


async def test_the_table_takes_one_request_once_in_a_tenant(nursery):
    n = nursery
    once = {"request_id": uuid4()}
    async with _rolled_back(n.db) as conn:
        await _written(n, conn, "sow", **once)
        await _refused_by(
            "nursery_events_tenant_id_request_id_key", n, conn, "sow", batch="Y", **once
        )
        await _written(n, conn, "sow", tenant=str(uuid4()), **once)


async def test_the_table_takes_each_revision_of_a_batch_once(nursery):
    n = nursery
    async with _rolled_back(n.db) as conn:
        await _written(n, conn, "sow")
        await _refused_by(
            "nursery_events_tenant_id_farm_id_batch_id_revision_key", n, conn, "sow", evidence="2"
        )
        await _written(n, conn, "sow", batch="Y")


@pytest.mark.parametrize("field", ["tenant_id", "farm_id", "batch_id"])
@pytest.mark.parametrize("other", ["somebody-else", None])
async def test_the_table_takes_no_snapshot_of_another_batch(nursery, field, other):
    n = nursery
    async with _rolled_back(n.db) as conn:
        await _refused_by("nursery_events_check1", n, conn, "sow", snapshot={field: other})
        await _written(n, conn, "sow")


async def test_the_table_posts_one_line_once_whatever_it_is_called(nursery):
    n = nursery
    async with _rolled_back(n.db) as conn:
        await _written(n, conn, "cost", source_ref="line")
        for kind in ("cost", "sale"):
            await _refused_by("uq_nursery_line", n, conn, kind, batch="Y", source_ref="line")
        await _written(n, conn, "cost", tenant=str(uuid4()), source_ref="line")
        await _written(n, conn, "cost", batch="Y", source_ref="another line")


@pytest.mark.parametrize(
    "kind",
    [
        "transplant",
        "release",
        "census",
        "receive",
        "resolve_rejection",
        "loss",
        "clear_hold",
        "dispatch",
    ],
)
async def test_the_table_takes_one_document_once_for_the_same_kind_of_event(nursery, kind):
    n = nursery
    async with _rolled_back(n.db) as conn:
        await _written(n, conn, kind, evidence_ref="paper")
        await _refused_by("uq_nursery_document", n, conn, kind, batch="Y", evidence_ref="paper")
        await _written(n, conn, kind, tenant=str(uuid4()), evidence_ref="paper")
        # One paper may report a check and a count: it is another kind of event.
        await _written(n, conn, "maintenance", batch="Y", evidence_ref="paper")


async def test_the_table_takes_a_line_back_once(nursery):
    n = nursery
    async with _rolled_back(n.db) as conn:
        await _written(n, conn, "void_line", line_ref="line")
        await _refused_by("uq_nursery_voided", n, conn, "void_line", batch="Y", line_ref="line")
        await _written(n, conn, "void_line", tenant=str(uuid4()), line_ref="line")


async def test_the_table_binds_its_owner_and_every_writer_to_one_tenant(nursery):
    import asyncpg

    n = nursery
    forced = "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid='nursery_events'::regclass"
    async with _rolled_back(n.db) as conn:
        assert await conn.fetchval(forced)
    async with n.pool.acquire() as conn, _rolled_back(conn):
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", n.tenant)
        await _written(n, conn, "sow")
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
            await _written(n, conn, "sow", tenant=str(uuid4()))


async def test_the_table_is_not_emptied(nursery):
    import asyncpg

    n = nursery
    await n.sown()
    async with _rolled_back(n.db) as conn:
        with pytest.raises(asyncpg.RaiseError, match="nursery_events_append_only"):
            await conn.execute("TRUNCATE nursery_events")
    assert await n.events() == 2


@pytest.mark.parametrize(
    "table,column,wrong",
    [
        ("inventory_batches", "expiry_date", _today() - timedelta(days=1)),
        ("inventory_items", "category", "fertilizer"),
        ("inventory_batches", "unit", "kg"),
    ],
    ids=["expired", "not-seed", "by-weight"],
)
async def test_only_a_counted_seed_lot_that_has_not_expired_is_sown(nursery, table, column, wrong):
    n = nursery
    right = await n.db.fetchval(f"SELECT {column} FROM {table} WHERE tenant_id=$1", n.tenant)
    change = f"UPDATE {table} SET {column}=$2 WHERE tenant_id=$1"
    await n.db.execute(change, n.tenant, wrong)
    await n.send("sow", n.seeds(), refused=(409, "verified_counted_seed_lot_required"))
    assert await n.stock() == 2000 and await n.events() == 0
    await n.db.execute(change, n.tenant, right)
    await n.send("sow", n.seeds())


_COUNT = {"unit": "seedlings", "quantity": 440, "nursery_batch_id": "B1"}


@pytest.mark.parametrize(
    "column,wrong",
    [
        ("activity_type", "harvest"),
        ("details", json.dumps({**_COUNT, "unit": "kg"})),
        ("details", json.dumps({**_COUNT, "nursery_batch_id": "B2"})),
        ("details", json.dumps({**_COUNT, "inventory_batch_id": "lot"})),
        ("input_journal", json.dumps([{"inventory_batch_id": "lot"}])),
    ],
    ids=["not-a-planting", "by-weight", "another-batch", "names-a-lot", "consumed-a-lot"],
)
async def test_only_a_planting_that_counts_this_batch_proves_a_transplant(nursery, column, wrong):
    n = nursery
    await n.delivered()

    async def recorded(value):
        async with n.db.transaction():
            await n.db.execute("SET LOCAL session_replication_role = replica")
            await n.db.execute(
                f"UPDATE activities SET {column}=$2 WHERE activity_id=$1", n.of("act1"), value
            )

    right = await n.db.fetchval(
        f"SELECT {column} FROM activities WHERE activity_id=$1", n.of("act1")
    )
    await recorded(wrong)
    await n.transplant(1, 440, refused=(409, "planting_evidence_mismatch"))
    await recorded(right)
    await n.transplant(1, 440)


async def test_a_command_without_its_own_key_is_refused(nursery):
    n = nursery
    sow = n.body("sow", n.seeds())
    for headers in ({}, {"Idempotency-Key": " "}):
        answer = await n.client.post(ROUTE, json=sow, headers=headers)
        assert (answer.status_code, answer.json()["detail"]) == (
            428,
            "nursery_idempotency_key_required",
        )
    assert await n.stock() == 2000 and await n.events() == 0


@pytest.mark.parametrize("forgotten", [False, True], ids=["key-kept", "key-record-gone"])
async def test_one_key_names_one_command_even_after_its_own_record_is_gone(nursery, forgotten):
    n = nursery
    key, body = uuid4(), {"quantity": 1, "reason": "damage", "evidence_ref": "l"}
    await n.sown()
    first = n.body("loss", body)
    assert (await n.raw(first, key=key)).status_code == 201
    if forgotten:
        await n.db.execute("DELETE FROM commands WHERE tenant_id::text=$1", n.tenant)
    changed = [
        ({**first, "body": {**body, "quantity": 2}}, "operator"),
        ({**first, "expected_revision": 3}, "operator"),
        ({**first, "kind": "hold", "body": {"reason": "damage", "evidence_ref": "l"}}, "operator"),
        (first, "another"),
    ]
    for command, actor in changed:
        answer = await n.raw(command, actor, key)
        detail = answer.json()["detail"]
        assert answer.status_code == 409, answer.text
        if forgotten:
            assert detail == "nursery_idempotency_conflict"
        else:
            assert detail["reason"] == "payload_mismatch"
    replay = await n.raw(first, key=key)
    assert (replay.status_code, replay.json()["revision"]) == (201, 3)
    assert await n.events() == 3


async def _recalled_elsewhere(n, certificate):
    """Another batch used the same instrument; the recall of its certificate is filed there."""
    await n.sown("B2", 10)
    calibration = {
        "certificate_id": certificate,
        "device_id": "serial-ec",
        "parameter": "ec",
        "valid_until": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
        "evidence_ref": "same certificate",
    }
    await n.send("calibrate", calibration, "B2")
    recall = {"certificate_id": certificate, "evidence_ref": "recall"}
    await n.send("revoke_calibration", recall, "B2", actor="reviewer")


async def test_a_calibration_recalled_in_another_batch_stops_the_release_here(nursery):
    n = nursery
    await n.sown()
    await n.checked()
    assert (await n.read())["gaps"] == []
    await _recalled_elsewhere(n, "cert-ec-B1")
    assert (await n.read())["gaps"] == ["ec_certificate_invalid"]
    detail = await n.send(
        "release",
        {"quantity": 100, "evidence_ref": "qc"},
        actor="reviewer",
        refused=(409, "nursery_inspection_incomplete"),
    )
    assert detail["gaps"] == ["ec_certificate_invalid"]


@pytest.mark.parametrize("kind", ["sale", "free"])
async def test_seedlings_whose_readings_were_recalled_are_not_handed_to_others(nursery, kind):
    n = nursery
    await n.delivered()
    await _recalled_elsewhere(n, "cert-ec-B1")
    price = {"unit_price": "1", "currency": "YER"} if kind == "sale" else {}
    body = {"source_ref": "s", "quantity": 5, **price}
    await n.send(kind, body, refused=(409, "withdrawn_evidence"))
    await n.send("transfer", {"source_ref": "own", "quantity": 780})


async def test_a_seed_certificate_that_expired_is_named_and_stops_the_release(nursery):
    n = nursery
    await n.sown()
    await n.checked()
    release = {"quantity": 100, "evidence_ref": "qc"}
    await n.aged("certificate_expiry", to=_today() - timedelta(days=1))
    assert (await n.read())["gaps"] == ["seed_certificate_expired"]
    held = (409, "nursery_inspection_incomplete")
    detail = await n.send("release", release, actor="reviewer", refused=held)
    assert detail["gaps"] == ["seed_certificate_expired"]
    await n.aged("certificate_expiry", to=_today())  # its last day counts
    await n.send("release", release, actor="reviewer")


async def test_a_release_that_expired_is_named_and_ships_nothing(nursery):
    n = nursery
    await n.sown()
    await n.checked()
    await n.send("release", {"quantity": 100, "evidence_ref": "qc"}, actor="reviewer")
    pack = {"quantity": 60, "shipment_id": "S", "vehicle_ref": "v", "evidence_ref": "pack"}
    now = datetime.now(UTC)
    await n.aged("review", "valid_until", to=now - timedelta(seconds=1))
    seen = await n.read()
    assert (seen["gaps"], seen["state"]["released"]) == (["inspection_required"], 0)
    held = (409, "nursery_inspection_incomplete")
    detail = await n.send("dispatch", pack, refused=held)
    assert detail["gaps"] == ["inspection_required"]
    await n.aged("review", "valid_until", to=now + timedelta(hours=1))
    await n.send("dispatch", pack)


async def test_a_farm_nobody_has_is_not_found(nursery):
    n = nursery
    nowhere = n.of("nowhere")
    assert (await n.read(farm=nowhere, status=404))["detail"] == "nursery_farm_not_found"
    await n.send("sow", n.seeds(), farm=nowhere, refused=(404, "nursery_farm_not_found"))
    assert await n.stock() == 2000


@pytest.mark.parametrize(
    "other",
    [
        {"field_id": "f"},
        {"season_id": "s"},
        {"task_id": "00000000-0000-4000-8000-000000000001"},
        {"from": "2026-12-01"},
        {"to": "2026-12-01"},
    ],
    ids=lambda other: next(iter(other)),
)
async def test_a_batch_is_not_read_through_the_filters_of_operations(nursery, other):
    n = nursery
    await n.sown()
    refused = await n.read(status=422, **other)
    assert refused["detail"] == "mixed_nursery_and_operation_filters"
