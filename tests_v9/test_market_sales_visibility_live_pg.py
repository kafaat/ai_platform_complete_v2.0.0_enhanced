"""What a buyer finds and what the dashboard counts, asked of the real tools on real PostgreSQL.

``SALE_VISIBLE_SQL`` alone was tested before: a tool that stopped using it kept every test green."""

import importlib
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "services" / "mcp_servers"


class Market:
    def __init__(self, db, server):
        self.db, self.server = db, server
        self.tenant, self.other = str(uuid4()), str(uuid4())

    async def as_tenant(self, tenant):
        await self.db.fetchval("SELECT set_config('app.current_tenant',$1,true)", tenant)

    async def lot(self, *checks, status="harvested", grade="A", tenant=None, kind="quality_check"):
        tenant, lot, field = tenant or self.tenant, uuid4().hex, uuid4().hex
        await self.as_tenant(tenant)
        await self.db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,$1)", field, tenant
        )
        await self.db.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,area_ha,name) VALUES($1,$2::uuid,$1,2,$1)",
            field,
            tenant,
        )
        await self.db.execute(
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,harvest_date,quantity_kg,
                                        status,quality_grade)
               VALUES($1,$2::uuid,$3,CURRENT_DATE-5,1000,$4,$5)""",
            lot,
            tenant,
            field,
            status,
            grade,
        )
        for ago, details in zip(range(len(checks), 0, -1), checks, strict=True):
            await self.db.execute(
                """INSERT INTO custody_chain_events(tenant_id,harvest_lot_id,event_type,
                                                    event_details,occurred_at)
                   VALUES($1::uuid,$2,$3,$4::jsonb,now()-make_interval(hours=>$5))""",
                tenant,
                lot,
                kind,
                json.dumps(details),
                ago,
            )
        await self.as_tenant(self.tenant)
        return lot

    async def offer(self, lot=None, *, tenant=None, **values):
        row = {"status": "active", "kg": 100, "price": 2, "until": 5, "age": 0, "crop": "wheat"}
        row |= values
        await self.as_tenant(tenant or self.tenant)
        listing = await self.db.fetchval(
            """INSERT INTO market_sales_listings(tenant_id,crop_type,quantity_kg,price_per_kg_usd,
                   status,harvest_lot_id,available_from,available_until,created_at)
               VALUES($1::uuid,$2,$3,$4,$5,$6,CURRENT_DATE-3,CURRENT_DATE+$7::int,
                      now()-make_interval(mins=>$8)) RETURNING listing_id::text""",
            tenant or self.tenant,
            row["crop"],
            row["kg"],
            row["price"],
            row["status"],
            lot,
            row["until"],
            row["age"],
        )
        await self.as_tenant(self.tenant)
        return listing

    async def found(self, **asked):
        reply = await self.server.tool_search_sales({"tenant_id": self.tenant, **asked})
        assert reply["count"] == len(reply["listings"])
        return [str(row["listing_id"]) for row in reply["listings"]]

    async def counted(self):
        reply = await self.server.tool_analytics_dashboard({"tenant_id": self.tenant})
        sales = reply["sales_marketplace"]
        return (
            sales["active_listings"],
            Decimal(str(sales["total_kg_listed"] or 0)),
            Decimal(str(sales["total_listed_value"] or 0)),
        )


@pytest.fixture
async def market(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    monkeypatch.setenv("JWT_SECRET", "x" * 40)
    # The server has a `shared` package of its own, before the repository's.
    for path in (str(ROOT), str(MCP)):
        monkeypatch.syspath_prepend(path)
    names = [n for n in sys.modules if n.split(".")[0] in {"shared", "market_server"}]
    for name in [*names, "market_db_authz"]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    server = importlib.import_module("market_server")
    loaded = [n for n in sys.modules if n.split(".")[0] in {"shared", "market_server"}]
    async with rolled_back_connection() as db:
        monkeypatch.setattr(server, "_pool", db)
        yield Market(db, server)
    for name in [*loaded, "market_db_authz"]:
        sys.modules.pop(name, None)


async def test_only_offers_that_may_be_sold_are_found_and_counted(market):
    shown = [
        await market.offer(kg=10, age=9),
        await market.offer(await market.lot(), kg=20, age=8),
        await market.offer(await market.lot({"passed": True, "grade": "B"}), kg=30, age=7),
        # Only a check of quality refuses a lot.
        await market.offer(await market.lot({"passed": False}, kind="storage"), kg=40, age=6),
    ]
    for lot in (
        await market.lot(status="rejected"),
        await market.lot(status="sold"),
        await market.lot(grade="reject"),
        await market.lot({"passed": False}),
        # A failed check stays final, whatever is recorded after it.
        await market.lot({"passed": False}, {"passed": True}),
        *[
            await market.lot({"result": said})
            for said in ("fail", " FAILED\n", "reject", "Rejected")
        ],
        await market.lot({"grade": "\tReject "}),
        await market.lot({"quality_grade": "REJECT"}),
        # A lot this tenant cannot see is not the same as no lot.
        await market.lot(tenant=market.other),
    ):
        await market.offer(lot, kg=5000)
    for status in ("sold", "withdrawn"):
        await market.offer(status=status, kg=5000)
    await market.offer(tenant=market.other, kg=5000)

    assert await market.found() == shown[::-1]
    assert await market.counted() == (4, Decimal(100), Decimal(200))


async def test_refused_offers_take_no_place_in_a_short_answer(market):
    sound = await market.offer(age=60)
    refused = await market.lot({"passed": False})
    for _ in range(3):
        await market.offer(refused)
    assert await market.found(limit=1) == [sound]


async def test_the_filters_narrow_what_may_be_sold_and_open_nothing(market):
    cheap = await market.offer(price=1, age=2)
    dear = await market.offer(price=9, age=1)
    over = await market.offer(until=-1, age=3)
    barley = await market.offer(crop="barley")
    refused = await market.offer(await market.lot(status="rejected"), until=-1)

    assert await market.found(crop_type="whe") == [dear, cheap]
    assert await market.found(crop_type="wheat", max_price_usd=5) == [cheap]
    assert await market.found(quality_grade="A") == [barley, dear, cheap]
    assert await market.found(quality_grade="C") == []
    everything = await market.found(available_now=False)
    assert everything == [barley, dear, cheap, over] and refused not in everything
