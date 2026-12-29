"""Saving, unsetting and reading a farm's agronomic settings on a migrated PostgreSQL (ADR-0064).

The platform's own route over HTTP, its real pool and a NOBYPASSRLS role: every change is kept with
its previous value and author, a person without the farm and another company see and change nothing,
two who read the same version do not both save, and nothing else writes these rows.
What each reader does with a value is tested where the reader is: the water ledger's sensor, the soil
snapshot, the advice receipt, the automatic run and the change map.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("SOIL_CALIBRATION_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
    import httpx
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")

ROOT = Path(__file__).resolve().parents[1]
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
APP = os.getenv("TEST_DATABASE_URL") or ""
if not (ADMIN and APP) and _CERTIFICATION_REQUIRED:
    raise RuntimeError("TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL are required here")
pytestmark.append(
    pytest.mark.skipif(not (ADMIN and APP), reason="declared skip (not a pass): no database")
)
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from shared.agronomy.agronomic_settings import (  # noqa: E402
    AGRONOMIC_SETTINGS,
    read_settings,
    stored_key,
)

PATH = "/api/v1/settings"
PROBE, NDVI = "soil_moisture_accepted_difference", "ndvi_change_from"
WHO = "Dr A., soil report 12"


# The other live tests of what reads these values use the next three.
async def farm_of(conn, tenant: str, field: str, *granted: str) -> str:
    """The field's farm, made when it has none. ``granted``: the users who get it."""
    farm = await conn.fetchval("SELECT farm_id FROM fields WHERE field_id = $1", field)
    if farm is None:
        farm = f"fm-{field}"[:50]
        await conn.execute(
            "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2::uuid)", farm, tenant
        )
        await conn.execute("UPDATE fields SET farm_id = $2 WHERE field_id = $1", field, farm)
    for user in granted:
        await conn.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
            " VALUES ($1::uuid, $2, $3, 'test') ON CONFLICT DO NOTHING",
            tenant,
            user,
            farm,
        )
    return farm


async def store(conn, tenant: str, farm: str, key: str, value, **row) -> None:
    await conn.execute(
        "INSERT INTO settings (setting_id, tenant_id, scope, key, value) VALUES"
        " ('set_' || gen_random_uuid(), $1::uuid, 'farm', $2, $3::jsonb)"
        " ON CONFLICT (tenant_id, scope, key) DO UPDATE SET value = EXCLUDED.value",
        tenant,
        stored_key(farm, AGRONOMIC_SETTINGS[key]),
        json.dumps({"farm_id": farm, "version": 1, "value": value} | row),
    )


async def forget(conn, tenant: str) -> None:
    """Everything the two above made for the tenant, and its settings."""
    for sql in (
        "DELETE FROM settings WHERE tenant_id = $1::uuid",
        "DELETE FROM farm_access_grants WHERE tenant_id = $1::uuid AND granted_by = 'test'",
        "DELETE FROM farms WHERE tenant_id = $1::uuid AND farm_id LIKE 'fm-%'",
    ):
        await conn.execute(sql, tenant)


class _Office:
    """Company ``a`` with two farms, and company ``b`` with one. ``first`` and ``second`` manage
    ``north``; ``reader`` may see it."""

    def __init__(self, client, admin):
        self.client, self.admin = client, admin
        self.a, self.b, self.acting = str(uuid.uuid4()), str(uuid.uuid4()), None

    async def open(self):
        self.farm = {}
        for name, tenant in (("north", self.a), ("south", self.a), ("other", self.b)):
            field = f"{name}-{uuid.uuid4().hex[:12]}"
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field,
                tenant,
            )
            people = ("first", "second", "reader") if name == "north" else ()
            self.farm[name] = await farm_of(self.admin, tenant, field, *people)
        self.act("first")

    def act(self, user, *, tenant=None, role="MANAGER"):
        from core.canonical_schemas import UserRole, UserSchema

        # A new object each time, as each request has: the farm scope is written on it.
        self.acting = lambda: UserSchema(
            user_id=user, tenant_id=tenant or self.a, role=UserRole[role], name_ar="u"
        )

    async def put(self, body, expect=200):
        answer = await self.client.put(PATH, json=body)
        assert answer.status_code == expect, answer.text[:400]
        return answer.json()

    async def save(self, value, *, expect=200, key=PROBE, farm="north", version=None):
        if version is None:
            version = (await self.read(key=key, farm=farm))[0]["version"]
        farm = self.farm.get(farm, farm)
        body = {"scope": "farm", "key": key, "farm_id": farm, "expected_version": version}
        return await self.put(body | {"value": value}, expect)

    async def read(self, *, key=PROBE, farm="north"):
        answer = await self.client.get(PATH, params={"farm_id": self.farm.get(farm, farm)})
        assert answer.status_code == 200, answer.text[:400]
        body = answer.json()
        return {item["key"]: item for item in body["settings"]}[key], body

    async def rows(self):
        return await self.admin.fetchval(
            "SELECT count(*) FROM settings WHERE tenant_id = ANY($1::uuid[])", [self.a, self.b]
        )


@asynccontextmanager
async def _office(monkeypatch):
    import api.main as main

    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
    admin = await asyncpg.connect(ADMIN)
    pool = await asyncpg.create_pool(APP, min_size=1, max_size=4)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        office = _Office(client, admin)
        monkeypatch.setattr(main, "_DB_POOL", pool)
        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: office.acting()
        )
        restricted = await pool.fetchval(
            "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
        )
        assert restricted, "TEST_DATABASE_URL must be a NOBYPASSRLS role"
        try:
            await office.open()
            yield office
        finally:
            await pool.close()
            for tenant in (office.a, office.b):
                await forget(admin, tenant)
                await admin.execute("DELETE FROM fields WHERE tenant_id = $1::uuid", tenant)
            await admin.close()


def _said(number, who=WHO):
    return {"value": number, "decided_by": who}


async def test_every_change_keeps_what_was_there_who_changed_it_and_when(monkeypatch):
    async with _office(monkeypatch) as office:
        item, body = await office.read()
        assert (item["value"], item["problem"], item["decided_by"]) == (None, None, None)
        assert (item["minimum"], item["maximum"], item["unit_ar"]) == (0.1, 10, "نقطة مئويّة")
        assert (item["version"], body["history"], body["can_manage"]) == (0, [], True)

        await office.save(_said(2))
        office.act("second")
        await office.save(_said(3.5, "Dr B., visit of 3 Jan"))
        await office.save(_said(3.5, "Dr B., visit of 3 Jan"))  # the same again is no change
        item, _body = await office.read()
        assert (item["value"], item["decided_by"]) == (3.5, "Dr B., visit of 3 Jan")
        assert item["version"] == 2
        await office.save({})
        item, body = await office.read()
        assert (item["value"], item["problem"], item["decided_by"]) == (None, None, None)
        kept = [(h["previous"], h["new"], h["changed_by"]) for h in body["history"]]
        assert kept == [
            (_said(3.5, "Dr B., visit of 3 Jan"), {}, "second"),
            (_said(2.0), _said(3.5, "Dr B., visit of 3 Jan"), "second"),
            ({}, _said(2.0), "first"),
        ]
        stamps = [datetime.fromisoformat(h["changed_at"]) for h in body["history"]]
        assert stamps == sorted(stamps, reverse=True)
        assert all(abs(datetime.now(UTC) - s) < timedelta(minutes=5) for s in stamps)


async def test_a_refused_value_changes_nothing_and_says_why(monkeypatch):
    async with _office(monkeypatch) as office:
        await office.save(_said(2))
        for value, code in (
            (_said(11), "setting_out_of_range"),
            ({"value": 3}, "setting_shape_invalid"),
            (_said(3, " "), "setting_source_missing"),
            (_said(3, "Dr A.\u0000 report"), "setting_source_missing"),
            (_said(3, "Dr A.\u202e report"), "setting_source_missing"),
        ):
            refused = (await office.save(value, expect=422))["detail"]
            assert refused["code"] == code and refused["message_ar"]
        body = {"scope": "farm", "key": PROBE, "value": _said(3)}
        farm = {"farm_id": office.farm["north"]}
        for part in ({}, farm, {"expected_version": 1}):
            refused = (await office.put(body | part, 422))["detail"]
            assert refused["code"] == "setting_needs_farm_and_version", part
        for part in (farm, {"expected_version": 0}):
            refused = (await office.put({"scope": "farm", "key": "note"} | part, 422))["detail"]
            assert refused["code"] == "setting_is_not_per_farm", part
        item, body = await office.read()
        assert item["value"] == 2 and len(body["history"]) == 1


async def test_two_who_read_the_same_version_do_not_both_save(monkeypatch):
    async with _office(monkeypatch) as office:
        name = {"scope": "farm", "key": PROBE, "farm_id": office.farm["north"]}
        for version in (0, 1):
            answers = await asyncio.gather(
                *(
                    office.client.put(
                        PATH, json=name | {"value": _said(n), "expected_version": version}
                    )
                    for n in (3 + version, 5 + version, 7 + version)
                )
            )
            assert sorted(a.status_code for a in answers) == [200, 409, 409]
            refused = next(a for a in answers if a.status_code == 409).json()["detail"]
            assert refused["code"] == "setting_changed_meanwhile"
            item, body = await office.read()
            assert item["version"] == len(body["history"]) == version + 1
            assert body["history"][0]["new"]["value"] == item["value"]


async def test_only_who_has_the_farm_and_the_right_sees_and_saves(monkeypatch):
    async with _office(monkeypatch) as office:
        await office.save(_said(2))
        before = await office.rows()
        north = {"farm_id": office.farm["north"]}
        for user, role, tenant, sees in (
            ("reader", "VIEWER", None, True),
            ("reader", "AGRONOMIST", None, True),
            ("nobody", "MANAGER", None, None),  # manages, but was not granted this farm
            ("stranger", "OWNER", office.b, None),
        ):
            office.act(user, role=role, tenant=tenant)
            answer = await office.client.get(PATH, params=north)
            assert (answer.status_code == 200) is bool(sees), (user, role, answer.text[:200])
            if sees:
                assert answer.json()["can_manage"] is False
            expect = 404 if sees is None else 403
            body = {"scope": "farm", "key": PROBE, "value": _said(9), "expected_version": 1}
            await office.put(body | north, expect)
        for farm in ("fm-nowhere", "x\u0000"):
            answer = await office.client.get(PATH, params={"farm_id": farm})
            assert answer.status_code == 404
        assert await office.rows() == before
        office.act("keeper", role="OWNER")
        assert (await office.read())[1]["can_manage"] is True


async def test_a_farm_has_its_own_values(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("keeper", role="OWNER")
        # The id of one begins with the other's and a colon: neither is taken for the other.
        near = f"{office.farm['north']}:sensor"
        await office.admin.execute(
            "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2::uuid)", near, office.a
        )
        for number, farm in ((2, "north"), (3, "south"), (4, near), (5, near)):
            await office.save(_said(number), farm=farm)
        for farm, number, changes in (("north", 2, 1), ("south", 3, 1), (near, 5, 2)):
            item, body = await office.read(farm=farm)
            assert (item["value"], item["version"]) == (number, changes)
            assert len(body["history"]) == changes
        office.act("keeper", role="OWNER", tenant=office.b)
        item, body = await office.read(farm="other")
        assert item["value"] is None and body["history"] == []


async def test_a_value_is_read_with_its_own_version(monkeypatch):
    """Another manager saves while the list is read. The value of before with the version of after
    would let the next save write over a change that nobody saw."""
    async with _office(monkeypatch) as office:
        await office.save(_said(2))
        fetch, waiting = asyncpg.Connection.fetch, [True]

        async def then_saved(self, query, *args, **more):
            rows = await fetch(self, query, *args, **more)
            if waiting and "FROM settings" in query:
                waiting.clear()
                office.act("second")
                await office.save(_said(5), version=1)
            return rows

        monkeypatch.setattr(asyncpg.Connection, "fetch", then_saved)
        item, _body = await office.read()
        assert not waiting and (item["value"], item["version"]) == (2, 1)
        await office.save(_said(3), version=item["version"], expect=409)
        assert (await office.read())[0]["value"] == 5


async def test_a_spoilt_value_is_shown_as_such_stops_no_other_and_can_be_replaced(monkeypatch):
    async with _office(monkeypatch) as office:
        await office.save(_said(2))
        await office.save(_said(0.05), key=NDVI)
        spoil = "UPDATE settings SET value = $2::jsonb WHERE tenant_id = $1::uuid AND key = $3"
        key = f"fs1:{office.farm['north']}:sensor"
        for spoilt, repair in (("5", _said(3)), ('{"value": 900}', {}), ("[]", _said(4))):
            assert await office.admin.execute(spoil, office.a, spoilt, key) == "UPDATE 1"
            item, _body = await office.read()
            assert (item["value"], item["problem"]) == (None, "setting_stored_value_invalid")
            assert (await office.read(key=NDVI))[0]["value"] == 0.05
            await office.save(repair)
            item, body = await office.read()
            assert (item["value"], item["problem"]) == (repair.get("value"), None)
            assert body["history"][0]["previous"] == {"problem": "setting_stored_value_invalid"}

        # A spoilt change is still a change, and hides no other.
        last, kept = item["version"], len(body["history"])
        for spoilt in ("5", '{"version": "x", "previous": [], "new": null}'):
            await office.admin.execute(spoil, office.a, spoilt, f"fs1r:{key[4:]}:{last}")
            item, body = await office.read()
            assert (item["value"], item["version"], len(body["history"])) == (4, last, kept)
            wrong = {"problem": "setting_stored_value_invalid"}
            assert [body["history"][0][side] for side in ("previous", "new")] == [wrong, wrong]
        # Nor does a row whose key ends in no number: it counts no version.
        await office.admin.execute(
            "INSERT INTO settings (setting_id, tenant_id, scope, key, value)"
            " VALUES ('set_' || gen_random_uuid(), $1::uuid, 'farm', $2, '{}')",
            office.a,
            f"fs1r:{key[4:]}:x",
        )
        await office.save(_said(5))
        item, body = await office.read()
        assert (item["value"], item["version"], len(body["history"])) == (5, last + 1, kept + 1)


async def test_the_company_list_shows_no_farms_values_and_writes_none(monkeypatch):
    """Not everybody who reads that list has the farm; and the driver returns JSONB as text, so
    every value was listed as empty."""
    async with _office(monkeypatch) as office:
        await office.save(_said(2))
        crops = {"crops": ["wheat"]}
        await office.put({"scope": "platform", "key": "tenant_config", "value": crops})
        await office.put({"scope": "farm", "key": "note", "value": {"a": 1}})
        for asked, expected in (
            ({}, [("note", {"a": 1}), ("tenant_config", crops)]),
            ({"scope": ""}, [("note", {"a": 1}), ("tenant_config", crops)]),
            ({"scope": "farm"}, [("note", {"a": 1})]),
            ({"scope": "platform"}, [("tenant_config", crops)]),
        ):
            listed = (await office.client.get(PATH, params=asked)).json()
            assert [(row["key"], row["value"]) for row in listed] == expected
        for key in (f"fs1:{office.farm['north']}:sensor", f"fs1r:{office.farm['north']}:sensor:1"):
            body = {"scope": "farm", "key": key, "value": {}}
            refused = (await office.put(body, 422))["detail"]
            assert refused["code"] == "setting_is_written_by_the_system"
        assert (await office.read())[0]["value"] == 2


async def test_changes_of_several_settings_are_listed_newest_first(monkeypatch):
    async with _office(monkeypatch) as office:
        for number, key in ((2, PROBE), (0.05, NDVI), (3, PROBE), (0.06, NDVI)):
            await office.save(_said(number), key=key)
        history = (await office.read())[1]["history"]
        assert [h["new"]["value"] for h in history] == [0.06, 3.0, 0.05, 2.0]
        assert [h["key"] for h in history[:2]] == [NDVI, PROBE]


async def test_a_value_and_its_change_are_saved_together_or_not_at_all(monkeypatch):
    """The second statement of the change fails: nothing of it stays."""
    async with _office(monkeypatch) as office:
        await office.save(_said(2))
        before = await office.rows()
        await office.admin.execute(
            "CREATE FUNCTION fs_refuse() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN RAISE EXCEPTION 'refused by the test'; END $$"
        )
        try:
            await office.admin.execute(
                "CREATE TRIGGER fs_refuse BEFORE UPDATE ON settings FOR EACH ROW"
                f" WHEN (NEW.tenant_id = '{office.a}') EXECUTE FUNCTION fs_refuse()"
            )
            body = {"scope": "farm", "key": PROBE, "farm_id": office.farm["north"]}
            body |= {"value": _said(3), "expected_version": 1}
            assert (await office.client.put(PATH, json=body)).status_code == 500
        finally:
            await office.admin.execute("DROP FUNCTION fs_refuse() CASCADE")
        item, body = await office.read()
        assert item["value"] == 2 and len(body["history"]) == 1 and await office.rows() == before


async def test_a_field_without_a_farm_and_a_farm_that_set_nothing_are_unset(monkeypatch):
    """What every reader gets: ``read_settings`` for the farm the field is on at that moment."""
    async with _office(monkeypatch) as office:
        (field,) = await office.admin.fetchrow(
            "SELECT field_id FROM fields WHERE farm_id = $1", office.farm["north"]
        )

        async def read(tenant=office.a, **more):
            return await read_settings(office.admin, tenant, field, [PROBE, NDVI], **more)

        assert await read() == {}
        await office.save(_said(2))
        assert await read() == {PROBE: 2}
        assert await read(tenant=office.b) == {}, "asked past row level security"
        await store(office.admin, office.a, office.farm["south"], NDVI, _said(0.05))
        move = "UPDATE fields SET farm_id = $2 WHERE field_id = $1"
        await office.admin.execute(move, field, office.farm["south"])
        assert await read() == {NDVI: 0.05}
        await office.admin.execute(move, field, None)
        assert await read() == {}
        await office.admin.execute(move, field, office.farm["south"])
        # A row that carries another farm's number is no value of this one.
        await store(office.admin, office.a, office.farm["south"], PROBE, _said(4), farm_id="x")
        broken = set()
        assert await read(broken=broken) == {NDVI: 0.05} and broken == {PROBE}
        with pytest.raises(ValueError):
            await read()
        await office.save({})
        assert await read(tenant=office.a, broken=set()) == {NDVI: 0.05}


@pytest.mark.asyncio
async def test_c05_saved_policy_changes_only_future_questions_for_that_farm(monkeypatch):
    from shared.agronomy.agronomic_settings import ADVICE_CLAIM, read_settings

    async with _office(monkeypatch) as office:
        office.act("owner", role="OWNER")
        await office.save(_said(1), key=ADVICE_CLAIM)
        await office.save(_said(0), key=ADVICE_CLAIM, version=0, expect=409)
        selected, body = await office.read(key=ADVICE_CLAIM)
        assert selected["value"] == 1 and selected["version"] == 1
        assert body["history"][0]["key"] == ADVICE_CLAIM
        assert (await office.read(key=ADVICE_CLAIM, farm="south"))[0]["value"] is None
        field = await office.admin.fetchval(
            "SELECT field_id FROM fields WHERE tenant_id=$1 AND farm_id=$2",
            office.a,
            office.farm["north"],
        )
        before = await read_settings(office.admin, office.a, field, [ADVICE_CLAIM])
        await office.save(_said(0), key=ADVICE_CLAIM, version=1)
        assert before[ADVICE_CLAIM] == 1
        assert (await read_settings(office.admin, office.a, field, [ADVICE_CLAIM]))[
            ADVICE_CLAIM
        ] == 0
        assert not await read_settings(office.admin, office.b, field, [ADVICE_CLAIM])
