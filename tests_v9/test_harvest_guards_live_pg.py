"""What a harvest seal and an outcome must keep, refuse and undo, on real PostgreSQL."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from live_connection import LiveConnection, rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _day(ago: int) -> date:
    return datetime.now(UTC).date() - timedelta(days=ago)


def _at(ago: int, hour: int = 8) -> datetime:
    return datetime.combine(_day(ago), datetime.min.time(), UTC) + timedelta(hours=hour)


class World:
    """One farm, one field and one wheat season, in a transaction that is rolled back."""

    def __init__(self, db, owner):
        self.db, self.owner = db, owner
        self.tenant = str(owner.tenant_id)
        self.farm, self.field, self.season = (uuid4().hex for _ in range(3))

    async def build(self):
        run = self.db.execute
        await self.db.fetchval("SELECT set_config('app.current_tenant',$1,true)", self.tenant)
        await run(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,$1)",
            self.farm,
            self.tenant,
        )
        await run(
            "INSERT INTO fields(field_id,tenant_id,farm_id,area_ha,name) VALUES($1,$2::uuid,$3,2,$1)",
            self.field,
            self.tenant,
            self.farm,
        )
        await self.add_season(self.season, 150)
        return self

    async def add_season(self, season, sown, end=None, status="active"):
        await self.db.execute(
            """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,season_end,status)
               VALUES($1,$2,$3::uuid,'["wheat"]',$4,$5,$6)""",
            season,
            self.field,
            self.tenant,
            _day(sown),
            None if end is None else _day(end),
            status,
        )

    def manager(self, *farms):
        from core.canonical_schemas import UserRole, UserSchema

        user = UserSchema(str(uuid4()), self.tenant, UserRole.MANAGER, "manager")
        user.farm_scope_loaded, user.farm_ids_access = True, list(farms)
        return user

    async def advice(self, *, issued=140, season="_", farm="_", yield_t_ha=4.0, delivered=True):
        rec = f"rec_{uuid4().hex}"
        season = self.season if season == "_" else season
        sealed = {"input_snapshot": {"canonical_agronomic_context": {"season_id": season}}}
        await self.db.execute(
            """INSERT INTO recommendations(rec_id,tenant_id,farm_id,field_id,crop,delivered,
                                           recommendation,provenance,issued_at)
               VALUES($1,$2::uuid,$3,$4,'wheat',$8,$5::jsonb,$6::jsonb,$7)""",
            rec,
            self.tenant,
            self.farm if farm == "_" else farm,
            self.field,
            json.dumps({"predicted_yield_t_ha": yield_t_ha}),
            json.dumps(sealed if season else {}),
            _at(issued),
            delivered,
        )
        return rec

    async def old_outcome(self, rec, **values):
        row = {"field_id": self.field, "farm_id": self.farm, "season_id": None, **values}
        await self.db.execute(
            """INSERT INTO recommendation_outcomes(tenant_id,field_id,farm_id,season_id,crop,
                                                   recommendation_id,accepted)
               VALUES($1::uuid,$2,$3,$4,'wheat',$5,true)""",
            self.tenant,
            row["field_id"],
            row["farm_id"],
            row["season_id"],
            rec,
        )

    async def finished(self, season):
        """A result with everything the evaluation asks for, on a field of its own."""
        await self.db.execute(
            """INSERT INTO recommendation_outcomes(tenant_id,field_id,farm_id,season_id,crop,
                   recommendation_id,predicted_yield_t_ha,actual_yield_t_ha,matured_within_lag,
                   accepted) VALUES($1::uuid,$2,$3,$4,'wheat',$5,4,4.2,true,true)""",
            self.tenant,
            season,
            self.farm,
            season,
            uuid4().hex,
        )

    async def answer(self, rec, user=None, **values):
        from api.api_models import OutcomeRecordRequest
        from api.routers import recommendations

        body = {"field_id": self.field, "crop": "wheat", "recommendation_id": rec, **values}
        return await recommendations.record_recommendation_outcome(
            OutcomeRecordRequest(**body), None, user or self.owner
        )

    async def stored(self, rec):
        return await self.db.fetch(
            """SELECT season_id, farm_id, actual_yield_t_ha::float8 AS actual, matured_within_lag
                 FROM recommendation_outcomes WHERE recommendation_id=$1 ORDER BY outcome_id""",
            rec,
        )

    async def lot(self, kg=8400, ago=10):
        from api.routers import harvest_traceability as router

        lot = await router.create_harvest_lot(
            router.HarvestLotCreateRequest(
                field_id=self.field,
                season_id=self.season,
                crop="wheat",
                harvest_date=_day(ago).isoformat(),
                quantity_kg=kg,
            ),
            None,
            self.owner,
        )
        await self.custody(lot["harvest_lot_id"], "harvest", kg, ago)
        return lot["harvest_lot_id"]

    async def custody(self, lot, kind, kg, ago, user=None):
        from api.routers import harvest_traceability as router

        event = router.CustodyEventCreateRequest(
            event_type=kind, quantity_kg=kg, occurred_at=_at(ago).isoformat()
        )
        saved = await router.add_custody_event(lot, event, None, user or self.owner)
        return saved["custody_event_id"]

    async def seal(self, *lots, user=None, sales=(), reversals=()):
        from api.harvest_models import HarvestReconciliationRequest
        from api.routers import harvest_traceability as router

        actor = user or self.owner
        body = HarvestReconciliationRequest(
            lot_ids=list(lots), harvested_area_ha=2, sales=list(sales), reversals=list(reversals)
        )
        return await router.reconcile_field_harvest(
            self.field, self.season, body, actor, actor, actor, actor
        )

    async def income(self, amount, currency="YER"):
        await self.db.execute(
            """INSERT INTO farm_revenue_records(revenue_id,tenant_id,season_id,revenue_date,amount,
                                                currency,source,created_by)
               VALUES($1,$2::uuid,$3,$4,$5,$6,'manual','u1')""",
            uuid4().hex,
            self.tenant,
            self.season,
            _day(3),
            amount,
            currency,
        )

    async def cost(self, amount):
        await self.db.execute(
            """INSERT INTO farm_operation_ledger(operation_id,tenant_id,season_id,field_id,
                   operation_type,operation_date,status,cost_amount,cost_category,currency)
               VALUES($1,$2::uuid,$3,$4,'irrigation',$5,'completed',$6,'water','YER')""",
            uuid4().hex,
            self.tenant,
            self.season,
            self.field,
            _day(5),
            amount,
        )

    async def book(self, amount, currency="YER", category="harvest_sale"):
        kind = "expense" if category in ("fuel", "labor") else "income"
        await self.db.execute(
            """INSERT INTO farm_ledger_entries(entry_id,tenant_id,client_operation_id,request_digest,
                   entry_type,direction,payment_method,category,amount,currency,occurred_on,
                   season_id,farm_id,field_id,sync_status,created_by)
               VALUES($1,$2::uuid,$1,repeat('a',64),$9,$10,'cash',$11,$3,$4,$5,
                      $6,$7,$8,'synced','u1')""",
            uuid4().hex,
            self.tenant,
            amount,
            currency,
            _day(2),
            self.season,
            self.farm,
            self.field,
            kind,
            "outflow" if kind == "expense" else "inflow",
            category,
        )

    async def review(self, user=None):
        from api.harvest_models import read_harvest_review

        return await read_harvest_review(
            self.db, user=user or self.owner, field_id=self.field, season_id=self.season
        )

    async def bare_lot(self, kg):
        lot = uuid4().hex
        await self.db.execute(
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,season_id,crop,
                                        harvest_date,quantity_kg)
               VALUES($1,$2::uuid,$3,$4,'wheat',$5,$6)""",
            lot,
            self.tenant,
            self.field,
            self.season,
            _day(10),
            kg,
        )
        return lot

    async def raw_event(self, lot, kg, hour, hashed_kg=None):
        """A custody row as an import would leave it: the API refuses these weighings itself."""
        from core.engines.harvest_traceability import custody_event_hash_of

        event = {
            "harvest_lot_id": lot,
            "event_type": "harvest",
            "quantity_kg": Decimal(kg),
            "occurred_at": _at(9, hour),
            "event_details": {},
        }
        digest = custody_event_hash_of({**event, "quantity_kg": Decimal(hashed_kg or kg)})
        await self.db.execute(
            """INSERT INTO custody_chain_events(tenant_id,harvest_lot_id,event_type,quantity_kg,
                                                  occurred_at,event_details,content_hash)
               VALUES($1::uuid,$2,'harvest',$3,$4,'{}'::jsonb,$5)""",
            self.tenant,
            lot,
            kg,
            event["occurred_at"],
            digest,
        )

    async def profit(self, currency=None):
        from api.routers import farm_operations_ledger as ledger

        return await ledger.get_season_profitability(
            self.season, None, None, currency, user=self.owner
        )

    @asynccontextmanager
    async def undone(self):
        point = self.db.transaction()
        await point.start()
        try:
            yield
        finally:
            await point.rollback()

    async def refused(self, sql, *args):
        """The SQLSTATE and message the database refuses a statement with."""
        import asyncpg

        with pytest.raises(asyncpg.PostgresError) as error:
            async with self.db.transaction():
                await self.db.execute(sql, *args)
        return error.value.sqlstate, str(error.value)


def _no_database():
    """A certifying runner without a database is a failure, never a silent pass."""
    if os.getenv("HARVEST_GUARDS_CERTIFICATION_REQUIRED") == "1":
        pytest.fail("TEST_DATABASE_URL is required on a certifying runner")
    pytest.skip("needs migrated disposable PostgreSQL")


@pytest.fixture
async def world(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        _no_database()
    pytest.importorskip("asyncpg")
    from api import harvest_models, platform_runtime
    from api.routers import fields, harvest_traceability, recommendations
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    async with rolled_back_connection() as db:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", db)
        for module in (harvest_models, fields, harvest_traceability):
            monkeypatch.setattr(module, "_emit_domain_event", AsyncMock())
        monkeypatch.setattr(
            recommendations, "_mirror_recommendation_outcome_to_service", AsyncMock()
        )
        owner = UserSchema(str(uuid4()), str(uuid4()), UserRole.OWNER, "owner")
        yield await World(db, owner).build()


def _sale(event, line, price="12"):
    return {
        "custody_event_id": event,
        "receipt_line": line,
        "currency": "YER",
        "unit_price": price,
    }


async def _status(call):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await call
    return error.value.status_code


async def test_an_answer_is_kept_without_a_season_when_the_season_cannot_be_proved(world):
    """A tap or a yield is never lost over a season nobody can prove. It teaches nothing.

    The phone sends back the season and farm it read from the recommendation: repeating our own
    record is not a claim."""

    async def kept(rec, **values):
        saved = await world.answer(rec, accepted=True, **values)
        assert (saved["season_id"], saved["season_binding_source"]) == (None, "observation_only")
        assert saved["predicted_yield_t_ha"] is None and not saved["matured_within_lag"]
        assert [r["season_id"] for r in await world.stored(rec)] == [None]

    echo = {"season_id": world.season, "farm_id": world.farm}
    await kept(await world.advice(issued=160), **echo)
    await kept(await world.advice(farm="farm-before"), farm_id="farm-before")
    await kept(f"rec_{uuid4().hex}")
    for change in ("sowing_date=NULL", "crops='[]'", """crops='["barley"]'"""):
        async with world.undone():
            await world.db.execute(f"UPDATE seasons SET {change} WHERE season_id=$1", world.season)
            await kept(await world.advice(), **echo)

    typed = await world.answer(None, actual_yield_t_ha=4.1, season_id=world.season)
    assert typed["season_id"] == world.season and not typed["matured_within_lag"]
    proved = await world.answer(await world.advice(), accepted=True, **echo)
    assert proved["season_id"] == world.season
    assert proved["season_binding_source"] == "recommendation_provenance"


async def test_a_season_named_against_the_records_is_refused(world):
    await world.add_season("other", 400, 300, "closed")
    assert await _status(world.answer(await world.advice(), season_id="other")) == 422
    loose = await world.advice(season=None)
    assert await _status(world.answer(loose, season_id="nowhere")) == 422
    assert await _status(world.answer(loose, farm_id="another-farm")) == 422
    assert await world.stored(loose) == []


async def test_older_outcome_rows_replay_and_complete_without_being_moved(world):
    await world.add_season("other", 400, 300, "closed")
    once, twice = await world.advice(), await world.advice()
    for rec in (once, twice, twice):
        await world.old_outcome(rec)
    assert (await world.answer(once, accepted=True))["season_repaired"]
    assert [r["season_id"] for r in await world.stored(once)] == [world.season]
    assert (await world.answer(twice, accepted=True))["replayed"]
    assert [r["season_id"] for r in await world.stored(twice)] == [None, None]
    assert await _status(world.answer(twice, actual_yield_t_ha=4.2)) == 409

    for season in ("other", "موسم ٢٠٢٦"):
        rec = await world.advice(season=None)
        await world.old_outcome(rec, season_id=season)
        saved = await world.answer(rec, actual_yield_t_ha=4.2, accepted=True)
        assert saved["completed_pending"] and saved["season_id"] is None
        (row,) = await world.stored(rec)
        assert (row["season_id"], row["actual"], row["matured_within_lag"]) == (None, 4.2, False)

    old = await world.advice(season=None)
    await world.old_outcome(old, farm_id="farm-before")
    assert await _status(world.answer(old, actual_yield_t_ha=4.2)) == 409


async def test_a_yield_reported_earlier_never_blocks_the_weighed_harvest(world):
    reported, silent = await world.advice(), await world.advice()
    await world.answer(reported, actual_yield_t_ha=4.0, accepted=True)
    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 3)
    result = await world.seal(lot, sales=[_sale(event, "inv-1")])
    assert result["posted_sales"] == [event]
    assert result["outcomes"]["conflict"] == 1 and result["outcomes"]["recorded"] == 1
    assert [r["actual"] for r in await world.stored(reported)] == [4.0]
    assert [r["actual"] for r in await world.stored(silent)] == [4.2]
    assert (
        await world.db.fetchval(
            "SELECT count(*) FROM harvest_outcome_links WHERE recommendation_id=$1", reported
        )
        == 0
    )


async def test_only_a_person_with_the_farm_may_seal_or_read_its_money(world):
    from api.routers import harvest_traceability as router

    lot = await world.lot()
    elsewhere, here = world.manager("another-farm"), world.manager(world.farm)
    assert await _status(world.seal(lot, user=elsewhere)) == 403

    async def review(user):
        return await router.list_harvest_lots(
            field_id=world.field, season_id=world.season, review=True, user=user
        )

    assert await _status(review(elsewhere)) == 403
    assert await _status(world.custody(lot, "sales", 5, 3, user=elsewhere)) == 404
    assert (await review(here))["lots"][0]["weighed"]
    from api.harvest_models import read_harvest_context

    assert (await world.seal(lot, user=here))["quantity_kg"] == 8400
    measured, money = await read_harvest_context(
        world.db, elsewhere, world.field, with_economics=True
    )
    assert not measured["available"] and not money["available"]


async def test_the_database_keeps_a_sealed_harvest_as_it_was_sealed(world):
    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 3)
    await world.seal(lot, sales=[_sale(event, "inv-1")])
    sealed = ("55000", "harvest_seal_immutable")
    for change in ("actual_yield_kg_ha=1", "harvest_digest=NULL", "crops='[]'", "status='planned'"):
        sql = f"UPDATE seasons SET {change} WHERE season_id=$1"
        assert await world.refused(sql, world.season) == sealed
    assert await world.refused("DELETE FROM seasons WHERE season_id=$1", world.season) == sealed
    move = "UPDATE harvest_lots SET season_id=NULL WHERE harvest_lot_id=$1"
    assert await world.refused(move, lot) == sealed
    assert await _status(world.lot(kg=10)) in (409, 422, 503)
    for change in ("amount=5", "quantity=5", "currency='USD'", "custody_event_id=NULL"):
        sql = f"UPDATE farm_revenue_records SET {change} WHERE custody_event_id=$1"
        assert await world.refused(sql, event) == ("55000", "harvest_revenue_immutable")
    drop = "DELETE FROM farm_revenue_records WHERE custody_event_id=$1"
    assert await world.refused(drop, event) == ("55000", "harvest_revenue_immutable")


async def test_a_reversed_sale_can_be_posted_again_and_counts_once(world):
    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 3)
    await world.cost(300)
    wrong = _sale(event, "inv-1")
    right = {**_sale(event, "inv-2", "13"), "replaces_receipt_line": "inv-1"}
    await world.seal(lot, sales=[wrong])
    undo = {"custody_event_id": event, "receipt_line": "cr-1", "reason": "wrong price"}
    assert (await world.seal(lot, reversals=[undo]))["reversed_sales"] == [event]
    assert await _status(world.seal(lot, sales=[wrong])) == 409
    unnamed = _sale(event, "inv-2", "13")
    assert await _status(world.seal(lot, sales=[unnamed])) == 409

    result = await world.seal(lot, sales=[right])
    assert result["posted_sales"] == [event] and result["economics"]["gross_margin"] == 1000
    assert result["economics"]["sales"] == 1 and result["economics"]["reversed"] == 0
    assert (await world.seal(lot, sales=[right]))["replayed"]
    assert await _status(world.seal(lot, reversals=[undo])) == 409, "an old draft"
    assert (await world.profit())["profitability"]["gross_margin"] == 1000
    again = {**undo, "receipt_line": "cr-2", "posted_receipt_line": "inv-2"}
    assert (await world.seal(lot, reversals=[again]))["reversed_sales"] == [event]


async def test_income_typed_by_hand_is_not_lost_or_posted_twice(world):
    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 3)
    await world.cost(300)
    await world.income(1200)
    report = await world.profit()
    assert report["profitability"]["gross_margin"] == 900
    assert report["custody_review_pending"]
    assert await _status(world.seal(lot, sales=[_sale(event, "inv-1")])) == 409
    await world.seal(lot)
    assert (await world.profit())["reason"] == "unpriced_custody"
    typed = await world.db.fetchval(
        "SELECT revenue_id FROM farm_revenue_records WHERE season_id=$1", world.season
    )
    await world.seal(lot, sales=[{**_sale(event, "inv-1"), "manual_revenue_id": typed}])
    assert (await world.profit())["profitability"]["gross_margin"] == 900


async def test_a_sealed_sale_with_no_receipt_withholds_the_margin(world):
    lot = await world.lot()
    first = await world.custody(lot, "sales", 100, 4)
    await world.custody(lot, "sales", 50, 3)
    await world.cost(300)
    await world.seal(lot, sales=[_sale(first, "inv-1")])
    report = await world.profit()
    assert report["profitability"] is None and report["reason"] == "unpriced_custody"


async def test_book_sales_in_another_currency_are_stated(world):
    await world.cost(300)
    await world.book(1600, "YER")
    await world.book(50, "USD")
    report = await world.profit("YER")
    assert report["profitability"]["gross_margin"] == 1300
    (left_out,) = report["farm_book"]["excluded"]
    assert (left_out["currency"], float(left_out["amount"])) == ("USD", 50)


async def test_a_next_season_sown_before_the_last_lot_does_not_break_the_seal(world):
    from api.routers import fields
    from api.season_models import SeasonCreateRequest

    await world.seal(await world.lot())
    for sown, ends in ((12, _day(10)), (9, _day(10))):
        async with world.undone():
            request = SeasonCreateRequest(crops=["maize"], sowing_date=_day(sown).isoformat())
            await fields.create_season(world.field, request, None, user=world.owner)
            old = await world.db.fetchrow(
                "SELECT status, season_end FROM seasons WHERE season_id=$1", world.season
            )
            assert tuple(old) == ("closed", ends)


async def test_only_a_finished_result_sends_other_seasons_back_for_evaluation(world):
    from api.learning_feedback import process_season_closed_event

    async def queue():
        return [
            r["season_id"]
            for r in await world.db.fetch(
                """SELECT season_id FROM season_learning_refresh_requests
                    WHERE request_id IS NOT NULL ORDER BY queued_at, request_id"""
            )
        ]

    for season in ("s1", "s2"):
        for _ in range(3):
            await world.finished(season)
        await process_season_closed_event(
            world.db,
            event_id=uuid4().hex,
            tenant_id=world.tenant,
            field_id=season,
            season_id=season,
        )
    await world.db.execute(
        "UPDATE season_learning_refresh_requests SET request_id=NULL, queued_at=NULL"
    )
    await world.answer(await world.advice(), accepted=True)
    assert await queue() == []
    await world.finished("s3")
    assert sorted(await queue()) == ["s1", "s2"]


async def test_a_partial_sale_leaves_the_rest_of_the_lot_and_of_its_listing_for_sale(world):
    from api.routers import harvest_traceability as router

    async def lot_status(lot):
        return await world.db.fetchval(
            "SELECT status FROM harvest_lots WHERE harvest_lot_id=$1", lot
        )

    lot = await world.lot(kg=1000)
    listing = await world.db.fetchval(
        """INSERT INTO market_sales_listings(tenant_id,crop_type,quantity_kg,price_per_kg_usd,
                                             status,harvest_lot_id)
           VALUES($1::uuid,'wheat',300,1,'active',$2) RETURNING listing_id""",
        world.tenant,
        lot,
    )

    async def fulfil(kg, ago):
        event = router.CustodyEventCreateRequest(
            event_type="sales",
            quantity_kg=kg,
            occurred_at=_at(ago).isoformat(),
            event_details={"listing_id": str(listing)},
        )
        return await router.add_custody_event(lot, event, None, world.owner)

    async def offer():
        row = await world.db.fetchrow(
            "SELECT status, quantity_kg::int FROM market_sales_listings WHERE listing_id=$1",
            listing,
        )
        return tuple(row)

    before = await lot_status(lot)
    assert await _status(fulfil(301, 6)) == 409
    assert await offer() == ("active", 300)
    await fulfil(100, 6)
    assert await offer() == ("active", 200) and await lot_status(lot) == before
    await fulfil(200, 5)
    assert (await offer())[0] == "sold" and await lot_status(lot) == before
    await world.custody(lot, "sales", 700, 4)
    assert await lot_status(lot) == "sold"


@pytest.mark.parametrize("moved_before_the_fix", [False, True])
async def test_a_lot_that_failed_its_check_is_never_sold_after_being_moved(
    world, moved_before_the_fix
):
    from api.routers import harvest_traceability as router

    async def event(kind, ago, kg=None, details=None):
        body = router.CustodyEventCreateRequest(
            event_type=kind,
            quantity_kg=kg,
            occurred_at=_at(ago).isoformat(),
            event_details=details or {},
        )
        return await router.add_custody_event(lot, body, None, world.owner)

    async def status():
        return await world.db.fetchval(
            "SELECT status FROM harvest_lots WHERE harvest_lot_id=$1", lot
        )

    async def offer(name):
        await world.db.execute(
            """INSERT INTO market_sales_listings(tenant_id,crop_type,quantity_kg,price_per_kg_usd,
                                                 status,harvest_lot_id)
               VALUES($1::uuid,'wheat',300,1,'active',$2)""",
            world.tenant,
            name,
        )

    async def offers(name):
        return await world.db.fetchval(
            "SELECT string_agg(status, ',') FROM market_sales_listings WHERE harvest_lot_id=$1",
            name,
        )

    sound, lot = await world.lot(kg=1000), await world.lot(kg=1000)
    await offer(sound)
    await offer(lot)
    await event("quality_check", 7, details={"passed": False})
    assert await status() == "rejected"
    # What was already on the market is withdrawn; another lot's offer stays.
    assert await offers(lot) == "withdrawn" and await offers(sound) == "active"
    await event("transport", 6)  # the move itself is recorded, for example to disposal
    assert await status() == "rejected"
    if moved_before_the_fix:
        await world.db.execute(
            "UPDATE harvest_lots SET status='in_transit' WHERE harvest_lot_id=$1", lot
        )
        await offer(lot)
        # No new event has repaired the old active offer yet. The reader
        # must withhold it without mutating the owner's reservation.
        from services.mcp_servers.market_db_authz import SALE_VISIBLE_SQL

        visible = await world.db.fetch(
            f"""SELECT harvest_lot_id FROM market_sales_listings sale
                WHERE sale.tenant_id=$1::uuid AND ({SALE_VISIBLE_SQL})""",
            world.tenant,
        )
        assert {row["harvest_lot_id"] for row in visible} == {sound}
        assert "active" in await offers(lot)
    await event("quality_check", 5, details={"passed": True})
    # The next event gives a lot moved before the fix its verdict back.
    assert await status() == "rejected" and "active" not in await offers(lot)
    assert await _status(event("sales", 4, 1000)) == 409
    assert await _status(router._reserve_from_harvest_lot(world.db, lot, 1)) == 409


async def test_a_failed_check_leaves_a_sold_lot_sold_and_works_before_v278(world, monkeypatch):
    from api.routers import harvest_traceability as router

    async def check(lot):
        body = router.CustodyEventCreateRequest(
            event_type="quality_check",
            occurred_at=_at(1).isoformat(),
            event_details={"passed": False},
        )
        await router.add_custody_event(lot, body, None, world.owner)
        return await world.db.fetchval(
            "SELECT status FROM harvest_lots WHERE harvest_lot_id=$1", lot
        )

    sold, waiting = await world.lot(kg=1000), await world.lot(kg=1000)
    await world.custody(sold, "sales", 1000, 4)
    assert await check(sold) == "sold"

    async def not_yet(_conn):
        return False

    # Before v278 a listing names no lot: a refusal must not ask for that column.
    monkeypatch.setattr(router, "_listings_link_lots", not_yet)
    await world.db.execute(
        """INSERT INTO market_sales_listings(tenant_id,crop_type,quantity_kg,price_per_kg_usd,
                                             status,harvest_lot_id)
           VALUES($1::uuid,'wheat',300,1,'active',$2)""",
        world.tenant,
        waiting,
    )
    assert await check(waiting) == "rejected"
    assert "active" == await world.db.fetchval(
        "SELECT status FROM market_sales_listings WHERE harvest_lot_id=$1", waiting
    )


async def test_a_refusal_rewrites_no_sale_and_leaves_no_offer_behind(world):
    from api.routers import harvest_traceability as router

    async def event(lot, kind, ago, **details):
        body = router.CustodyEventCreateRequest(
            event_type=kind, occurred_at=_at(ago).isoformat(), event_details=details
        )
        await router.add_custody_event(lot, body, None, world.owner)
        return await world.db.fetchval(
            "SELECT status FROM harvest_lots WHERE harvest_lot_id=$1", lot
        )

    async def offer(lot, status):
        await world.db.execute(
            """INSERT INTO market_sales_listings(tenant_id,crop_type,quantity_kg,price_per_kg_usd,
                                                 status,harvest_lot_id)
               VALUES($1::uuid,'wheat',300,1,$3,$2)""",
            world.tenant,
            lot,
            status,
        )

    async def offers(lot):
        return await world.db.fetchval(
            "SELECT array_agg(status::text ORDER BY status) FROM market_sales_listings "
            "WHERE harvest_lot_id=$1",
            lot,
        )

    sold, lot = await world.lot(kg=1000), await world.lot(kg=1000)
    await world.custody(sold, "sales", 1000, 5)
    assert await event(sold, "quality_check", 4, passed=False) == "sold"
    # The check of a sold lot is on record: the event after it must not refuse the sale either.
    assert await event(sold, "quality_check", 3, passed=True) == "sold"

    await offer(lot, "sold")
    await offer(lot, "active")
    assert await event(lot, "quality_check", 4, passed=False) == "rejected"
    assert await offers(lot) == ["sold", "withdrawn"]
    # A lot refused before offers were withdrawn with it: its next event takes them off.
    await offer(lot, "active")
    assert await event(lot, "transport", 3) == "rejected"
    assert await offers(lot) == ["sold", "withdrawn", "withdrawn"]


async def test_a_lot_stored_as_rejected_is_not_offered_without_a_check_on_record(world):
    from api.routers.harvest_traceability import _reserve_from_harvest_lot

    lot = await world.lot(kg=1000)
    await world.db.execute("UPDATE harvest_lots SET status='rejected' WHERE harvest_lot_id=$1", lot)
    assert await _status(_reserve_from_harvest_lot(world.db, lot, 1)) == 409


async def test_a_lot_graded_reject_is_not_offered_and_a_sound_one_is(world):
    from api.routers.harvest_traceability import _reserve_from_harvest_lot

    lot = await world.lot(kg=1000)
    await _reserve_from_harvest_lot(world.db, lot, 1)
    await world.db.execute(
        "UPDATE harvest_lots SET quality_grade='reject' WHERE harvest_lot_id=$1", lot
    )
    assert await _status(_reserve_from_harvest_lot(world.db, lot, 1)) == 409


async def test_a_lost_delivery_waits_longer_each_time_and_is_confirmed_once(world, monkeypatch):
    from types import SimpleNamespace

    from api import harvest_models

    rec = await world.advice()
    remote = SimpleNamespace(strict_decision_service_required=True)
    monkeypatch.setattr(harvest_models, "get_platform_decision_sor_mode", lambda: remote)
    result = await world.seal(await world.lot())
    assert result["outcomes"]["pending"] == 1

    pool = world.db

    async def state():
        return await world.db.fetchrow(
            """SELECT attempts, outcome_id, next_attempt_at > now() AS waits,
                      extract(epoch FROM next_attempt_at - now())::int AS seconds
                 FROM harvest_outcome_links WHERE recommendation_id=$1""",
            rec,
        )

    lost = AsyncMock(side_effect=TimeoutError)
    waited = []
    for attempt in (1, 2):
        await world.db.execute("UPDATE harvest_outcome_links SET next_attempt_at=now()")
        assert await harvest_models.dispatch_harvest(pool, lost) == 0
        assert await harvest_models.dispatch_harvest(pool, lost) == 0  # not before its time
        row = await state()
        assert (row["attempts"], row["outcome_id"], row["waits"]) == (attempt, None, True)
        waited.append(row["seconds"])
    assert waited[1] > waited[0] > 0 and lost.await_count == 2

    await world.db.execute("UPDATE harvest_outcome_links SET next_attempt_at=now()")
    receipt = dict(
        authoritative=True,
        persisted=True,
        tenant_id=world.tenant,
        recommendation_id=rec,
        outcome_id=77,
    )
    assert await harvest_models.dispatch_harvest(pool, AsyncMock(return_value=receipt)) == 1
    assert (await state())["outcome_id"] == 77


@pytest.mark.parametrize("late", ["receipt", "refusal"])
async def test_the_late_answer_of_an_older_attempt_changes_nothing(world, monkeypatch, late):
    from api import harvest_models
    from fastapi import HTTPException

    rec = await world.advice()
    remote = SimpleNamespace(strict_decision_service_required=True)
    monkeypatch.setattr(harvest_models, "get_platform_decision_sor_mode", lambda: remote)
    assert (await world.seal(await world.lot()))["outcomes"]["pending"] == 1

    async def slow(_payload, **_kw):
        # While this answer is on its way the job is due again and a second attempt is made.
        await world.db.execute("UPDATE harvest_outcome_links SET next_attempt_at=now()")
        assert await harvest_models.dispatch_harvest(world.db, AsyncMock(return_value={})) == 0
        if late == "refusal":
            raise HTTPException(422, "refused")
        return dict(
            authoritative=True,
            persisted=True,
            tenant_id=world.tenant,
            recommendation_id=rec,
            outcome_id=77,
        )

    await world.db.execute("UPDATE harvest_outcome_links SET next_attempt_at=now()")
    assert await harvest_models.dispatch_harvest(world.db, slow) == 0
    link = await world.db.fetchrow(
        """SELECT attempts, outcome_id, refused_status FROM harvest_outcome_links
            WHERE recommendation_id=$1""",
        rec,
    )
    assert tuple(link) == (2, None, None)


async def test_a_harvest_grades_only_advice_that_was_delivered_for_this_farm(world):
    mine = await world.advice()
    unsent = await world.advice(delivered=False)
    elsewhere = await world.advice(farm="another-farm")
    result = await world.seal(await world.lot())
    assert result["outcomes"]["recorded"] == 1 and result["outcomes"]["ineligible"] == 0
    assert len(await world.stored(mine)) == 1
    assert await world.stored(unsent) == [] == await world.stored(elsewhere)


async def test_one_failing_season_is_reported_and_does_not_hold_the_others(world, monkeypatch):
    from types import SimpleNamespace

    from api import learning_feedback, scheduler

    names = []
    monkeypatch.setattr(
        scheduler, "scheduler", SimpleNamespace(register=lambda name, *_: names.append(name))
    )
    scheduler.register_default_tasks()
    assert "season_learning_refresh" in names

    for age, season in ((2, "bad"), (1, "good")):
        await learning_feedback.process_season_closed_event(
            world.db,
            event_id=uuid4().hex,
            tenant_id=world.tenant,
            field_id=world.field,
            season_id=season,
        )
        await world.db.execute(
            """UPDATE season_learning_refresh_requests
                  SET request_id=gen_random_uuid(), queued_at=now() - $2 * interval '1 minute'
                WHERE season_id=$1""",
            season,
            age,
        )

    project = learning_feedback.process_season_closed_event

    async def write(conn, **values):
        if values["season_id"] == "bad":
            raise ValueError("SEASON_REFRESH_HEAD_MISSING")
        return await project(conn, **values)

    monkeypatch.setattr(learning_feedback, "process_season_closed_event", write)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="deferred for 1 attempt"):
            await scheduler.run_season_learning_refresh(world.db)
    left = await world.db.fetch(
        "SELECT season_id FROM season_learning_refresh_requests WHERE request_id IS NOT NULL"
    )
    assert [r["season_id"] for r in left] == ["bad"]


async def test_the_learning_worker_does_not_start_without_the_refresh_tables(monkeypatch):
    import asyncpg
    from workers import canonical_execution_learning_worker as worker

    async def absent(sql, tables):
        return [{"name": name} for name in tables]

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(
        worker, "event_source_readiness", lambda: {"enabled": True, "flag": "unused"}
    )
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=AsyncMock(fetch=absent)))
    with pytest.raises(RuntimeError, match="missing runtime tables") as error:
        await worker.preflight()
    for table in ("season_learning_refresh_requests", "season_learning_event_aliases"):
        assert table in str(error.value)


@pytest.mark.parametrize(
    "book,operations,other,reason,margin",
    [
        (1000, None, "subsidy", None, 700),
        (None, 900, "subsidy", None, 600),
        (1000, 900, "subsidy", "revenue_overlap", None),
        (None, None, "subsidy", "missing_revenue", None),
        (1000, None, "fuel", "book_expenses", None),
        (None, 900, "fuel", "book_expenses", None),
    ],
)
async def test_a_report_never_invents_or_doubles_income(
    world, book, operations, other, reason, margin
):
    await world.cost(300)
    await world.book(25, category=other)
    if book:
        await world.book(book)
    if operations:
        await world.income(operations)
    report = await world.profit()
    assert (report["profitability"] or {}).get("gross_margin") == margin
    assert report.get("reason") == reason and (report.get("note_ar") or not reason)
    (left_out,) = report["farm_book"]["excluded"]
    assert (left_out["category"], left_out["amount"]) == (other, "25.00")


async def test_work_with_no_cost_withholds_the_harvest_margin(world):
    from api.harvest_models import read_harvest_economics

    async def margin():
        return await read_harvest_economics(
            world.db,
            tenant_id=world.tenant,
            field_id=world.field,
            season_id=world.season,
            user=world.owner,
        )

    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 3)
    await world.cost(300)
    await world.seal(lot, sales=[_sale(event, "inv-1")])
    known = await margin()
    assert known["available"] and known["gross_margin"] == 900
    await world.cost(None)
    unknown = await margin()
    assert not unknown["available"] and unknown["gross_margin"] is None


async def test_the_review_states_each_sale_and_its_receipt(world, monkeypatch):
    lot = await world.lot()
    event = await world.custody(lot, "sales", 40, 3)

    async def sale():
        review = await world.review()
        assert review["crops"] == ["wheat"] and review["lots"][0]["weighed"]
        return review["ledger_enabled"], review["sales"][0]

    async def state():
        enabled, row = await sale()
        assert enabled and row["quantity_kg"] == 40
        return row["status"], row["receipt_line"]

    assert await state() == ("unpriced", None)
    await world.seal(lot, sales=[_sale(event, "inv-1")])
    assert await state() == ("posted", "inv-1")
    undo = {"custody_event_id": event, "receipt_line": "cr-1", "reason": "void"}
    await world.seal(lot, reversals=[{**undo, "posted_receipt_line": "inv-1"}])
    assert await state() == ("reversed", "inv-1")
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "false")
    enabled, row = await sale()
    assert not enabled and row["quantity_kg"] == 40
    assert row.get("status") is None and row.get("receipt_line") is None


@pytest.mark.parametrize("weighings", [(), (99,), (100, 100)])
async def test_the_review_does_not_call_a_lot_weighed_on_a_wrong_weighing(world, weighings):
    lot = await world.bare_lot(100)
    for hour, kg in enumerate(weighings):
        await world.raw_event(lot, kg, hour)
    (row,) = (await world.review())["lots"]
    assert not row["weighed"] and row["harvest_events"] == len(weighings)


async def test_the_review_refuses_altered_custody_and_another_farm(world):
    lot = await world.bare_lot(100)
    assert await _status(world.review(world.manager("elsewhere"))) == 403
    await world.raw_event(lot, 80, 1, hashed_kg=100)
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="custody_hash_not_verified"):
        await world.review()


async def test_lots_are_created_replayed_and_read_only_on_a_granted_farm(world):
    from api.routers import harvest_traceability as router

    elsewhere, person = world.manager("another-farm"), world.manager(world.farm)
    request = router.HarvestLotCreateRequest(
        field_id=world.field,
        season_id=world.season,
        crop="wheat",
        harvest_date=_day(10).isoformat(),
        quantity_kg=100,
    )
    lots = "SELECT count(*) FROM harvest_lots WHERE tenant_id=$1::uuid"
    assert await _status(router.create_harvest_lot(request, None, elsewhere)) == 403
    assert await world.db.fetchval(lots, world.tenant) == 0

    key = uuid4().hex
    lot = (await router.create_harvest_lot(request, key, person))["harvest_lot_id"]
    again = await router.create_harvest_lot(request, key, person)
    assert again["harvest_lot_id"] == lot and await world.db.fetchval(lots, world.tenant) == 1
    assert await router.get_traceability(lot, user=person)
    assert await _status(router.get_traceability(lot, user=elsewhere)) == 404


async def test_a_season_sealed_on_one_farm_is_closed_to_the_next_one(world):
    from api.routers import harvest_traceability as router

    lot = await world.lot()
    await world.seal(lot)
    other = uuid4().hex
    await world.db.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,$1)", other, world.tenant
    )
    await world.db.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", other, world.field)
    both = world.manager(world.farm, other)
    page = {"status": None, "limit": 50, "offset": 0}
    assert await router.list_harvest_lots(world.field, season_id=None, user=both, **page) == []
    assert await _status(router.get_traceability(lot, user=both)) == 404
    for person in (both, world.owner):
        assert await _status(world.custody(lot, "sales", 5, 3, user=person)) == 404


async def test_a_role_without_analytics_reads_the_yield_and_not_the_money(world):
    from api.harvest_models import read_harvest_context
    from core.canonical_schemas import UserRole, UserSchema

    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 3)
    await world.cost(300)
    await world.seal(lot, sales=[_sale(event, "inv-1")])
    worker = UserSchema(str(uuid4()), world.tenant, UserRole.WORKER, "worker")
    worker.farm_scope_loaded, worker.farm_ids_access = True, [world.farm]
    for person, sees_money in ((world.manager(world.farm), True), (worker, False)):
        measured, money = await read_harvest_context(
            world.db, person, world.field, with_economics=True
        )
        assert measured["available"] and money["available"] is sees_money


async def test_a_field_with_no_farm_cannot_be_sealed_even_by_sql(world):
    await world.db.execute("UPDATE fields SET farm_id=NULL WHERE field_id=$1", world.field)
    seal = """UPDATE seasons SET harvest_digest=repeat('a',64), actual_yield_kg_ha=1,
                     harvested_area_ha=1, harvest_reconciled_by='u', harvest_reconciled_at=now()
               WHERE season_id=$1"""
    assert await world.refused(seal, world.season) == ("55000", "harvest_farm_unavailable")


@pytest.fixture
async def saved(monkeypatch):
    """A sealed-to-be season that is committed, so that two connections can compete for it.

    Custody rows cannot be deleted, so the rows stay; each run has a tenant of its own.
    """
    if not os.getenv("TEST_DATABASE_URL"):
        _no_database()
    pytest.importorskip("asyncpg")
    from api import harvest_models, platform_runtime
    from api.routers import harvest_traceability
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    for module in (harvest_models, harvest_traceability):
        monkeypatch.setattr(module, "_emit_domain_event", AsyncMock())
    owner = UserSchema(str(uuid4()), str(uuid4()), UserRole.OWNER, "owner")
    world = World(None, owner)
    async with _party(world) as party:
        party.act()
        await world.build()
        world.weighed = await world.lot()
        world.sale = await world.custody(world.weighed, "sales", 100, 9)
        await party.commit()
    yield world


@asynccontextmanager
async def _party(world):
    """One connection with an open transaction. ``act`` makes the world's calls run on it."""
    import asyncpg
    from api import platform_runtime

    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    outer = conn.transaction()
    await outer.start()
    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", world.tenant)

    def act():
        world.db = platform_runtime._DB_POOL = LiveConnection(conn)

    try:
        yield SimpleNamespace(conn=conn, act=act, commit=outer.commit)
    finally:
        await conn.close()


async def _one_after_the_other(world, first, second):
    """``second`` starts while ``first`` is not committed, must wait for it, then answers."""
    async with _party(world) as ahead, _party(world) as behind:
        ahead.act()
        await first()
        behind.act()
        waiting = asyncio.create_task(second())
        try:
            async with asyncio.timeout(10):
                while ahead.conn.get_server_pid() not in await ahead.conn.fetchval(
                    "SELECT pg_blocking_pids($1)", behind.conn.get_server_pid()
                ):
                    assert not waiting.done(), "the second writer did not wait for the first"
                    await asyncio.sleep(0.02)
            await ahead.commit()
            async with asyncio.timeout(10):
                await waiting
            await behind.commit()
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)


async def _income_of(world):
    async with _party(world) as party:
        return [
            float(row["amount"])
            for row in await party.conn.fetch(
                "SELECT amount FROM farm_revenue_records WHERE tenant_id=$1::uuid", world.tenant
            )
        ]


async def test_a_receipt_waits_for_income_typed_at_the_same_moment(saved):
    from fastapi import HTTPException

    async with _party(saved) as party:
        party.act()
        await saved.seal(saved.weighed)
        await party.commit()
    with pytest.raises(HTTPException) as refused:
        await _one_after_the_other(
            saved,
            lambda: saved.income(1200),
            lambda: saved.seal(saved.weighed, sales=[_sale(saved.sale, "A")]),
        )
    assert refused.value.detail == "possible_manual_revenue_requires_review"
    assert await _income_of(saved) == [1200]


async def test_typed_income_waits_for_a_receipt_posted_at_the_same_moment(saved):
    import asyncpg

    with pytest.raises(asyncpg.PostgresError, match="possible_harvest_revenue_requires_review"):
        await _one_after_the_other(
            saved,
            lambda: saved.seal(saved.weighed, sales=[_sale(saved.sale, "A")]),
            lambda: saved.income(1200),
        )
    assert await _income_of(saved) == [1200]


async def test_two_people_posting_one_sale_leave_one_receipt(saved):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await _one_after_the_other(
            saved,
            lambda: saved.seal(saved.weighed, sales=[_sale(saved.sale, "A")]),
            lambda: saved.seal(saved.weighed, sales=[_sale(saved.sale, "B")]),
        )
    assert refused.value.status_code == 409
    assert await _income_of(saved) == [1200]


async def test_one_receipt_number_is_not_used_in_two_seasons_at_the_same_moment(saved):
    """A sale of one season and the reversal of another write it in different columns."""
    from fastapi import HTTPException

    other = World(None, saved.owner)
    async with _party(other) as party:
        party.act()
        await other.build()
        lot = await other.lot()
        event = await other.custody(lot, "sales", 100, 9)
        await other.seal(lot, sales=[_sale(event, "A")])
        await party.commit()
    undo = {"custody_event_id": event, "receipt_line": "R", "reason": "returned goods"}
    with pytest.raises(HTTPException) as refused:
        await _one_after_the_other(
            saved,
            lambda: saved.seal(saved.weighed, sales=[_sale(saved.sale, "R")]),
            lambda: other.seal(lot, reversals=[{**undo, "posted_receipt_line": "A"}]),
        )
    assert refused.value.status_code == 409
    assert await _income_of(saved) == [1200, 1200]


async def test_a_lot_for_a_season_sealed_meanwhile_is_refused_by_name(world, monkeypatch):
    """The season is open when the lot is checked, and sealed when it is written."""
    from api import field_context
    from fastapi import HTTPException

    weighed = await world.lot()

    async def sealed_meanwhile(*_args):
        await world.seal(weighed)
        return {"status": "ok"}

    monkeypatch.setattr(field_context, "harvest_lot_phi_check", sealed_meanwhile)
    with pytest.raises(HTTPException) as refused:
        await world.lot(kg=100)
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "harvest_season_unavailable_or_sealed",
    )


async def test_a_reversal_that_changed_no_row_is_not_reported_as_done(world, monkeypatch):
    from api.routers import farm_operations_ledger
    from fastapi import HTTPException

    lot = await world.lot()
    event = await world.custody(lot, "sales", 100, 9)
    await world.seal(lot, sales=[_sale(event, "A")])
    monkeypatch.setattr(
        farm_operations_ledger, "_write_harvest_receipt", AsyncMock(return_value=None)
    )
    undo = {"custody_event_id": event, "receipt_line": "R", "reason": "returned goods"}
    with pytest.raises(HTTPException) as refused:
        await world.seal(lot, reversals=[{**undo, "posted_receipt_line": "A"}])
    assert (refused.value.status_code, refused.value.detail) == (409, "sale_reversal_conflict")


async def test_the_learning_worker_leaves_a_tenant_that_is_being_written(saved):
    from api.learning_feedback import process_pending_season_refresh, process_season_closed_event

    async with _party(saved) as party:
        party.act()
        for _ in range(3):
            await saved.finished("s1")
        await process_season_closed_event(
            saved.db,
            event_id=uuid4().hex,
            tenant_id=saved.tenant,
            field_id="s1",
            season_id="s1",
        )
        await saved.finished("s2")  # asks for s1 again
        await party.commit()
    lock = "SELECT pg_advisory_xact_lock(hashtextextended('season-learning-pool:'||$1,0))"
    async with _party(saved) as writer, _party(saved) as worker:
        await writer.conn.execute(lock, saved.tenant)
        async with asyncio.timeout(5):
            assert await process_pending_season_refresh(worker.conn, tenant_id=saved.tenant) is None
    async with _party(saved) as worker:
        assert await process_pending_season_refresh(worker.conn, tenant_id=saved.tenant)


async def _arriving_lot(world, assigned):
    await world.db.execute(
        """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,season_id,crop,
                                    harvest_date,quantity_kg)
           VALUES($1,$2::uuid,$3,$4,'wheat',$5,100)""",
        uuid4().hex,
        world.tenant,
        world.field,
        world.season if assigned else None,
        _day(10),
    )


@pytest.mark.parametrize("assigned", [True, False], ids=["in the season", "no season yet"])
async def test_a_seal_and_a_lot_arriving_together_never_miss_each_other(saved, assigned):
    import asyncpg
    from fastapi import HTTPException

    def seal():
        return saved.seal(saved.weighed)

    with pytest.raises(asyncpg.PostgresError, match="harvest_season_unavailable_or_sealed"):
        async with _party(saved) as party:  # the seal first, and undone afterwards
            party.act()
            await seal()
            await _arriving_lot(saved, assigned)
    with pytest.raises(HTTPException) as refused:
        await _one_after_the_other(saved, lambda: _arriving_lot(saved, assigned), seal)
    assert refused.value.status_code == 409


async def test_a_lot_arriving_during_a_seal_waits_and_is_refused(saved):
    import asyncpg

    for assigned in (True, False):
        with pytest.raises(asyncpg.PostgresError, match="harvest_season_unavailable_or_sealed"):
            await _one_after_the_other(
                saved,
                lambda: saved.seal(saved.weighed),
                lambda assigned=assigned: _arriving_lot(saved, assigned),
            )


async def test_an_answer_with_a_season_holds_the_learning_pool_until_it_is_saved(saved):
    """The evaluation takes the same lock, so it never reads the pool between two answers."""
    free = "SELECT pg_try_advisory_xact_lock(hashtextextended('season-learning-pool:'||$1,0))"
    async with _party(saved) as writer, _party(saved) as reader:
        writer.act()
        rec = await saved.advice()
        await saved.old_outcome(rec)
        assert await reader.conn.fetchval(free, saved.tenant) is True
    async with _party(saved) as writer, _party(saved) as reader:
        writer.act()
        rec = await saved.advice()
        await saved.old_outcome(rec, season_id=saved.season)
        assert await reader.conn.fetchval(free, saved.tenant) is False


async def test_a_saved_answer_is_not_repeated_after_the_field_moved_farm(world):
    from api.routers import harvest_traceability as router
    from fastapi import HTTPException

    other = uuid4().hex
    await world.db.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,$1)", other, world.tenant
    )
    manager, key = world.manager(world.farm, other), str(uuid4())
    body = router.HarvestLotCreateRequest(
        field_id=world.field,
        season_id=world.season,
        crop="wheat",
        harvest_date=_day(10).isoformat(),
        quantity_kg=8400,
    )
    lot = (await router.create_harvest_lot(body, key, manager))["harvest_lot_id"]
    assert (await router.create_harvest_lot(body, key, manager))["harvest_lot_id"] == lot
    await world.custody(lot, "harvest", 8400, 10)
    await world.seal(lot)
    await world.db.execute("UPDATE fields SET farm_id=$2 WHERE field_id=$1", world.field, other)
    with pytest.raises(HTTPException) as refused:
        await router.create_harvest_lot(body, key, manager)
    assert (refused.value.status_code, refused.value.detail) == (404, "harvest_lot_not_found")


async def test_a_sealed_season_cannot_be_deleted(world):
    await world.seal(await world.lot())
    state, message = await world.refused("DELETE FROM seasons WHERE season_id=$1", world.season)
    assert state == "55000" and "harvest_seal_immutable" in message


async def test_one_sale_with_no_price_withholds_the_result_of_the_seal(world):
    lot = await world.lot()
    first, _ = [await world.custody(lot, "sales", kg, 9) for kg in (100, 200)]
    economics = (await world.seal(lot, sales=[_sale(first, "A")]))["economics"]
    assert economics["available"] is False and economics["gross_margin"] is None
    assert (economics["sales"], economics["pending"]) == (2, 1)
    assert economics["reason"] == "unpriced_custody"


async def test_a_price_the_ledger_cannot_hold_exactly_is_refused(world):
    from fastapi import HTTPException

    lot = await world.lot()
    sale = await world.custody(lot, "sales", 99.99, 9)
    with pytest.raises(HTTPException) as refused:
        await world.seal(lot, sales=[_sale(sale, "A", "12345678.123457")])
    assert refused.value.detail == "sale_amount_precision_loss"


@pytest.mark.parametrize("change", [{"unit_price": "13"}, {"currency": "USD"}])
async def test_sending_a_posted_sale_again_with_another_amount_is_refused(world, change):
    from fastapi import HTTPException

    lot = await world.lot()
    posted = _sale(await world.custody(lot, "sales", 100, 9), "A")
    await world.seal(lot, sales=[posted])
    assert (await world.seal(lot, sales=[posted]))["replayed"] is True
    with pytest.raises(HTTPException) as refused:
        await world.seal(lot, sales=[{**posted, **change}])
    assert refused.value.detail == "sale_posting_conflict"


async def _traceability_input(world, season=None):
    """One actually applied input, scoped to the season."""
    await world.db.execute(
        """INSERT INTO activities(activity_id,tenant_id,field_id,season_id,activity_type,
                    status,performed_on,details)
           VALUES($1,$2::uuid,$3,$4,'planting','done',$5,'{"cost":840}'::jsonb)""",
        uuid4().hex,
        world.tenant,
        world.field,
        season or world.season,
        _day(150),
    )


async def test_input_traceability_uses_sealed_harvest_not_outcome_shadow(world, monkeypatch):
    from api import harvest_models
    from api.routers import fields

    await _traceability_input(world)
    # A user-entered learning label is not a measured harvest.
    await world.answer(None, actual_yield_t_ha=12, season_id=world.season)
    assert (await fields.field_input_traceability(world.field, world.season, world.owner))[
        "cost_per_ton"
    ] is None

    # In service-SOR mode the verified harvest may be pending delivery to the recommendation
    # owner. Economics belongs to the season owner and is available without a shadow label.
    rec = await world.advice()
    monkeypatch.setattr(
        harvest_models,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    from api.harvest_models import HarvestReconciliationRequest
    from api.routers import harvest_traceability as router

    req = HarvestReconciliationRequest(
        lot_ids=[await world.lot(kg=4200)],
        harvested_area_ha=1,
    )
    actor = world.owner
    sealed = await router.reconcile_field_harvest(
        world.field,
        world.season,
        req,
        actor,
        actor,
        actor,
        actor,
    )
    assert sealed["outcomes"]["pending"] == 1
    assert await world.stored(rec) == []
    assert (
        await world.db.fetchval(
            "SELECT owner FROM harvest_outcome_links WHERE recommendation_id=$1", rec
        )
        == "decision-service"
    )
    # The field is 2ha but only 1ha was harvested: actual tonnage is 4.2, not 8.4.
    ledger = await fields.field_input_traceability(world.field, world.season, actor)
    assert ledger["harvest_yield_t_ha"] == 4.2
    assert ledger["cost_per_ha"] == 420
    assert ledger["cost_per_ton"] == 200
    assert ledger["harvest_evidence"]["harvest_digest"] == sealed["harvest_digest"]
    assert ledger["harvest_evidence"]["quantity_kg"] == 4200
    assert ledger["harvest_evidence"]["source_authority"] == "sahool-platform"

    # Retrying the reconciliation or reading it again does not count the crop twice.
    await router.reconcile_field_harvest(
        world.field,
        world.season,
        req,
        actor,
        actor,
        actor,
        actor,
    )
    assert await fields.field_input_traceability(world.field, world.season, actor) == ledger
    assert (
        await world.db.fetchval(
            "SELECT count(*) FROM harvest_outcome_links WHERE recommendation_id=$1", rec
        )
        == 1
    )
    # A changed field area cannot rewrite the recorded season's economics.
    await world.db.execute("UPDATE fields SET area_ha=3 WHERE field_id=$1", world.field)
    assert await fields.field_input_traceability(world.field, world.season, actor) == ledger
    # Unscoped activity totals must never divide by one arbitrary season's harvest.
    assert (await fields.field_input_traceability(world.field, None, actor))["cost_per_ton"] is None


@pytest.mark.parametrize(
    "yield_kg_ha,area,cost",
    [
        (4200, 2, 100),
        (4201, 2, None),  # the lots weigh 8,400 kg, not 8,402
        (2800, 3, None),  # agrees with the lots, on more land than the field has
    ],
)
async def test_a_seal_that_the_weighed_lots_do_not_bear_out_prices_no_tonne(
    world, yield_kg_ha, area, cost
):
    """The database keeps a seal as it was written, not that it was written rightly."""
    from api.routers import fields

    await _traceability_input(world)
    await world.lot(kg=8400)
    await world.db.execute(
        """UPDATE seasons SET harvest_digest=repeat('a',64),harvest_reconciled_by='u1',
                  harvest_reconciled_at=now(),actual_yield_kg_ha=$2,harvested_area_ha=$3
            WHERE season_id=$1""",
        world.season,
        yield_kg_ha,
        area,
    )
    ledger = await fields.field_input_traceability(world.field, world.season, world.owner)
    assert ledger["cost_per_ton"] == cost and (ledger["harvest_evidence"] is None) == (cost is None)


async def test_input_traceability_does_not_reassign_sealed_harvest_to_another_farm(
    world, monkeypatch
):
    from api.routers import fields
    from core.canonical_schemas import UserRole, UserSchema

    # Even with legacy farm RLS off, the new harvest evidence is separately grant-bound.
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "false")

    await _traceability_input(world)
    await world.seal(await world.lot())
    owner = world.owner
    assert (await fields.field_input_traceability(world.field, world.season, owner))[
        "cost_per_ton"
    ] == 100
    previous = uuid4().hex
    await world.add_season(previous, 400, 300, "closed")
    await _traceability_input(world, previous)
    assert (await fields.field_input_traceability(world.field, previous, owner))[
        "cost_per_ton"
    ] is None
    other_tenant = UserSchema(str(uuid4()), str(uuid4()), UserRole.OWNER, "outsider")
    assert (
        await _status(fields.field_input_traceability(world.field, world.season, other_tenant))
        == 404
    )
    assert (
        await fields.field_input_traceability(world.field, world.season, world.manager(world.farm))
    )["cost_per_ton"] == 100
    outsider = world.manager("different-farm")
    assert (await fields.field_input_traceability(world.field, world.season, outsider))[
        "cost_per_ton"
    ] is None
    other = uuid4().hex
    await world.db.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,$1)",
        other,
        world.tenant,
    )
    await world.db.execute("UPDATE fields SET farm_id=$2 WHERE field_id=$1", world.field, other)
    assert (await fields.field_input_traceability(world.field, world.season, owner))[
        "cost_per_ton"
    ] is None


async def test_the_rest_of_a_part_sold_lot_is_not_sold_after_its_check_failed(world):
    from api.routers import harvest_traceability as router

    lot = await world.lot(kg=1000)
    await world.custody(lot, "sales", 100, 7)
    # An older version called a lot sold with its first sale.
    await world.db.execute("UPDATE harvest_lots SET status='sold' WHERE harvest_lot_id=$1", lot)
    check = router.CustodyEventCreateRequest(
        event_type="quality_check",
        occurred_at=_at(6).isoformat(),
        event_details={"passed": False},
    )
    await router.add_custody_event(lot, check, None, world.owner)
    assert await _status(world.custody(lot, "sales", 200, 5)) == 409

    sound = await world.lot(kg=1000)
    await world.custody(sound, "sales", 100, 7)
    await world.db.execute("UPDATE harvest_lots SET status='sold' WHERE harvest_lot_id=$1", sound)
    await world.custody(sound, "sales", 200, 5)
