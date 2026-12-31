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
from datetime import UTC, datetime, time, timedelta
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


# ─── Valve rules and the farm's clock (ADR-0068): the same office, the three routes of that tab ───


@asynccontextmanager
async def _valves(monkeypatch, zone="Asia/Aden"):
    """The office, with a valve registered in the field of ``north`` and one in ``south``."""
    async with _office(monkeypatch) as office:
        office.valve, office.field = {}, {}
        for name in ("north", "south"):
            office.valve[name] = f"valve-{uuid.uuid4().hex[:12]}"
            office.field[name] = await office.admin.fetchval(
                "SELECT field_id FROM fields WHERE farm_id = $1", office.farm[name]
            )
            await office.admin.execute(
                "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id)"
                " VALUES ($1, $2::uuid, 'صمّام الشمال', 'actuator', $3)",
                office.valve[name],
                office.a,
                office.field[name],
            )
            await office.admin.execute(
                "UPDATE farms SET timezone = $2 WHERE farm_id = $1", office.farm[name], zone
            )
        try:
            yield office
        finally:
            for table in ("device_commands_log", "automation_rules", "iot_devices"):
                await office.admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id = $1::uuid", office.a
                )


async def _rule(office, *, farm="north", at_field=True, **over):
    row = {
        "tenant_id": uuid.UUID(office.a),
        "field_id": office.field[farm] if at_field else None,
        "name": "ريّ الصباح",
        "trigger_sensor": "soil_moisture",
        "trigger_operator": "<",
        "trigger_threshold": 30,
        "action_device": office.valve[farm],
        "action_command": "open_valve",
        "time_basis": "farm_local",
    } | over
    names = list(row)
    return str(
        await office.admin.fetchval(
            f"INSERT INTO automation_rules ({', '.join(names)})"
            f" VALUES ({', '.join(f'${n + 1}' for n in range(len(names)))}) RETURNING rule_id",
            *row.values(),
        )
    )


async def _tab(office, farm="north", expect=200):
    answer = await office.client.get(f"/api/v1/farms/{office.farm.get(farm, farm)}/valve-rules")
    assert answer.status_code == expect, answer.text[:400]
    return answer.json()


async def _change(office, rule, body, *, farm="north", version=None, expect=200):
    if version is None:
        version = {r["rule_id"]: r["version"] for r in (await _tab(office, farm))["rules"]}[rule]
    answer = await office.client.patch(
        f"/api/v1/farms/{office.farm.get(farm, farm)}/valve-rules/{rule}",
        json={"expected_version": version} | body,
    )
    assert answer.status_code == expect, answer.text[:400]
    return answer.json() if expect != 500 else None


async def _zone(office, name, seen, *, farm="north", expect=200, rules=None, **more):
    if rules is None:  # who may not see the farm has no list to name
        rules = "x" if expect in (403, 404) else (await _tab(office, farm))["rules_version"]
    answer = await office.client.put(
        f"/api/v1/farms/{office.farm.get(farm, farm)}/timezone",
        json={"timezone": name, "expected_timezone": seen, "expected_rules": rules} | more,
    )
    assert answer.status_code == expect, answer.text[:400]
    return answer.json() if expect != 500 else None


async def _whole(office, rule):
    """Every column of the rule, and when it was written apart."""
    row = json.loads(
        await office.admin.fetchval(
            "SELECT to_jsonb(r) FROM automation_rules r WHERE rule_id = $1::uuid", rule
        )
    )
    row.pop("updated_at")
    return row


async def _stored(office, rule):
    return dict(
        await office.admin.fetchrow(
            "SELECT time_basis, time_window_start::text AS start, time_window_end::text AS until,"
            " days_of_week AS days, max_daily_runs AS runs, cooldown_sec AS wait,"
            " last_reset_date AS day, action_payload::text AS payload, enabled, trigger_threshold"
            " FROM automation_rules WHERE rule_id = $1::uuid",
            rule,
        )
    )


async def test_the_zone_of_a_farm_is_set_and_its_change_kept(monkeypatch):
    async with _valves(monkeypatch, zone=None) as office:
        rule = await _rule(office, time_window_start=time(6), time_window_end=time(8))
        tab = await _tab(office)
        assert tab["timezone"] is tab["utc_offset_minutes"] is None
        assert tab["timezone_valid"] is False
        assert tab["rules"][0]["schedule"]["utc"] is None
        assert [n["code"] for n in tab["rules"][0]["notes"]] == ["no_farm_clock"]

        await _zone(office, "Asia/Aden", None)
        tab = await _tab(office)
        assert (tab["timezone"], tab["utc_offset_minutes"]) == ("Asia/Aden", 180)
        assert tab["timezone_valid"] is True and tab["clocks_move"] is False
        assert tab["rules"][0]["schedule"]["utc"]["start"] == "03:00:00"
        office.act("second")
        await _zone(office, "Asia/Dubai", "Asia/Aden")
        await _zone(office, "Asia/Dubai", "Asia/Dubai")  # the same again is no change
        tab = await _tab(office)
        # The figures of the rule stay; its instants moved by the hour between the two zones.
        assert tab["rules"][0]["schedule"]["farm"]["start"] == "06:00:00"
        assert tab["rules"][0]["schedule"]["utc"]["start"] == "02:00:00"
        assert (await _stored(office, rule))["start"] == "06:00:00"
        kept = [(h["rule_id"], h["previous"], h["new"], h["changed_by"]) for h in tab["history"]]
        assert kept == [
            (None, {"timezone": "Asia/Aden"}, {"timezone": "Asia/Dubai"}, "second"),
            (None, {"timezone": None}, {"timezone": "Asia/Aden"}, "first"),
        ]
        stamps = [datetime.fromisoformat(h["changed_at"]) for h in tab["history"]]
        assert all(abs(datetime.now(UTC) - s) < timedelta(minutes=5) for s in stamps)

        for name in ("UTC", "Etc/GMT-3", "Asia/Nowhere", "", None, 3):
            said = (await _zone(office, name, "Asia/Dubai", expect=422))["detail"]
            assert said["code"] == "farm_timezone_invalid" and said["message_ar"]
        said = (await _zone(office, "Asia/Aden", "Asia/Aden", expect=409))["detail"]
        assert said["code"] == "farm_timezone_changed_meanwhile" and said["message_ar"]
        tab = await _tab(office)
        assert tab["timezone"] == "Asia/Dubai" and len(tab["history"]) == 2


async def test_an_opening_rule_is_edited_and_the_actuators_columns_hold_it(monkeypatch):
    async with _valves(monkeypatch) as office:
        rule = await _rule(office, action_payload=json.dumps({"duration_sec": 600}))
        before = await _stored(office, rule)
        body = {"time_window_start": "22:00", "time_window_end": "02:00", "days_of_week": [6, 0]}
        await _change(office, rule, body | {"max_daily_runs": 2, "cooldown_sec": 5400})
        after = await _stored(office, rule)
        new = {"start": "22:00:00", "until": "02:00:00", "days": [0, 6], "runs": 2, "wait": 5400}
        assert after == before | new
        tab = await _tab(office)
        shown = tab["rules"][0]
        assert shown["schedule"] == {
            "farm": {"start": "22:00:00", "end": "02:00:00", "days": [0, 6]},
            "utc": {"start": "19:00:00", "end": "23:00:00", "days": [0, 6]},
        }
        assert [n["code"] for n in shown["notes"]] == ["crosses_midnight"]
        change = tab["history"][0]
        assert (change["rule_id"], change["changed_by"]) == (rule, "first")
        assert change["previous"] == {
            "time_window_start": None,
            "time_window_end": None,
            "days_of_week": None,
            "max_daily_runs": 999,
            "cooldown_sec": 0,
        }
        assert change["new"] == {
            "time_window_start": "22:00:00",
            "time_window_end": "02:00:00",
            "days_of_week": [0, 6],
            "max_daily_runs": 2,
            "cooldown_sec": 5400,
        }

        # One value alone leaves the others; the same again writes nothing.
        await _change(office, rule, {"cooldown_sec": 60})
        assert await _stored(office, rule) == after | {"wait": 60}
        await _change(office, rule, {"cooldown_sec": 60})
        assert len((await _tab(office))["history"]) == 2


async def test_a_refused_change_of_a_rule_writes_nothing_and_says_why(monkeypatch):
    async with _valves(monkeypatch) as office:
        opening = await _rule(office)
        close = await _rule(office, action_command="close", trigger_operator=">", cooldown_sec=60)
        rows = await _stored(office, opening), await _stored(office, close)
        whole = {"time_window_start": "06:00", "time_window_end": "08:00"}
        for rule, body, code in (
            (opening, whole | {"time_window_start": "24:00"}, "rule_hours_invalid"),
            (opening, {"time_window_start": "06:00"}, "rule_hours_incomplete"),
            (opening, whole | {"time_window_end": "06:00"}, "rule_hours_empty"),
            (opening, {"days_of_week": []}, "rule_days_invalid"),
            (opening, {"max_daily_runs": 0}, "rule_daily_limit_invalid"),
            (opening, {"cooldown_sec": -5}, "rule_cooldown_invalid"),
            (opening, {"action_payload": {"duration_sec": 9999}}, "rule_value_is_not_a_setting"),
            (opening, {"trigger_threshold": 99}, "rule_value_is_not_a_setting"),
            (opening, {"enabled": False}, "rule_value_is_not_a_setting"),
            (opening, {}, "rule_change_empty"),
            (opening, {"convert": "same_time"}, "rule_is_on_farm_time"),
            (opening, {"convert": "same_time"} | whole, "rule_conversion_alone"),
            (close, whole, "close_rule_is_never_limited"),
            (close, {"days_of_week": [1]}, "close_rule_is_never_limited"),
            (close, {"max_daily_runs": 1}, "close_rule_is_never_limited"),
            (close, {"cooldown_sec": 0}, "close_rule_is_never_limited"),
            (close, {"convert": "same_time"}, "close_rule_is_never_limited"),
        ):
            said = (await _change(office, rule, body, expect=422))["detail"]
            assert said["code"] == code and said["message_ar"], body
        assert (await _stored(office, opening), await _stored(office, close)) == rows
        tab = await _tab(office)
        assert tab["history"] == []
        notes = {r["rule_id"]: [n["code"] for n in r["notes"]] for r in tab["rules"]}
        assert notes == {close: ["close_carries_limits", "no_band"], opening: ["no_band"]}


async def test_only_who_manages_the_farm_changes_its_clock_and_rules(monkeypatch):
    async with _valves(monkeypatch) as office:
        rule = await _rule(office)
        far = await _rule(office, farm="south")
        version = (await _tab(office))["rules"][0]["version"]
        before = await _stored(office, rule), await office.rows()
        body = {"cooldown_sec": 60}
        for user, role, tenant, sees in (
            ("reader", "VIEWER", None, True),
            ("reader", "AGRONOMIST", None, True),
            ("nobody", "MANAGER", None, False),  # manages, but was not granted this farm
            ("stranger", "OWNER", office.b, False),
        ):
            office.act(user, role=role, tenant=tenant)
            tab = await _tab(office, expect=200 if sees else 404)
            if sees:
                assert tab["can_manage"] is False and len(tab["rules"]) == 1
                assert tab["rules_without_farm"] is None
            expect = 403 if sees else 404
            await _change(office, rule, body, version=version, expect=expect)
            await _zone(office, "Asia/Dubai", "Asia/Aden", expect=expect)
        # The manager of ``north`` reaches no rule of ``south``, neither there nor under ``north``.
        office.act("first")
        await _tab(office, "south", expect=404)
        await _zone(office, "Asia/Dubai", "Asia/Aden", farm="south", expect=404)
        await _change(office, far, body, version=version, expect=404)
        await _change(office, far, body, version=version, farm="south", expect=404)
        for wrong in ("nothing", str(uuid.uuid4())):
            said = (await _change(office, wrong, body, version=version, expect=404))["detail"]
            assert said["code"] == "valve_rule_not_found"
        assert (await _stored(office, rule), await office.rows()) == before
        assert (await _stored(office, far))["wait"] == 0
        zones = await office.admin.fetch(
            "SELECT DISTINCT timezone FROM farms WHERE farm_id = ANY($1)",
            [office.farm["north"], office.farm["south"]],
        )
        assert [row["timezone"] for row in zones] == ["Asia/Aden"]


async def test_nobody_saves_over_a_rule_or_a_clock_they_did_not_see(monkeypatch):
    async with _valves(monkeypatch) as office:
        rule = await _rule(office)
        seen = (await _tab(office))["rules"][0]["version"]
        path = f"/api/v1/farms/{office.farm['north']}/valve-rules/{rule}"
        answers = await asyncio.gather(
            *(
                office.client.patch(path, json={"expected_version": seen, "cooldown_sec": n})
                for n in (60, 120, 180)
            )
        )
        assert sorted(a.status_code for a in answers) == [200, 409, 409]
        said = next(a for a in answers if a.status_code == 409).json()["detail"]
        assert said["code"] == "valve_rule_changed_meanwhile" and said["message_ar"]
        assert len((await _tab(office))["history"]) == 1

        # The clock moved after the form was opened, or somebody wrote to the database.
        seen = (await _tab(office))["rules"][0]["version"]
        await _zone(office, "Asia/Dubai", "Asia/Aden")
        hours = {"time_window_start": "06:00", "time_window_end": "08:00"}
        await _change(office, rule, hours, version=seen, expect=409)
        seen = (await _tab(office))["rules"][0]["version"]
        await office.admin.execute(
            "UPDATE automation_rules SET max_daily_runs = 3 WHERE rule_id = $1::uuid", rule
        )
        await _change(office, rule, hours, version=seen, expect=409)
        # A run in between changes nothing the person saw.
        seen = (await _tab(office))["rules"][0]["version"]
        await office.admin.execute(
            "UPDATE automation_rules SET last_triggered = now(), today_run_count = 1,"
            " last_reset_date = current_date WHERE rule_id = $1::uuid",
            rule,
        )
        await _change(office, rule, hours, version=seen)

        seen = (await _tab(office))["rules_version"]
        zones = await asyncio.gather(
            *(
                office.client.put(
                    f"/api/v1/farms/{office.farm['north']}/timezone",
                    json={
                        "timezone": name,
                        "expected_timezone": "Asia/Dubai",
                        "expected_rules": seen,
                    },
                )
                for name in ("Asia/Aden", "Asia/Amman", "Africa/Cairo")
            )
        )
        assert sorted(a.status_code for a in zones) == [200, 409, 409]


async def test_an_old_rule_is_converted_by_what_its_hours_meant(monkeypatch):
    async with _valves(monkeypatch) as office:
        ran = datetime.now(UTC).replace(hour=22, minute=30) - timedelta(days=3)
        old = {
            "time_basis": "utc",
            "time_window_start": time(22),
            "time_window_end": time(23, 30),
            "days_of_week": [0],
            "max_daily_runs": 1,
            "last_triggered": ran,
            "last_reset_date": ran.date(),
        }
        kept, moved = await _rule(office, name="a", **old), await _rule(office, name="b", **old)
        hours = {"time_window_start": "06:00", "time_window_end": "08:00"}
        said = (await _change(office, kept, hours, expect=422))["detail"]
        assert said["code"] == "rule_is_on_utc"

        shown = {r["rule_id"]: r for r in (await _tab(office))["rules"]}[kept]
        monday = {"start": "22:00:00", "end": "23:30:00", "days": [0]}
        tuesday = {"start": "01:00:00", "end": "02:30:00", "days": [1]}
        assert shown["schedule"] == {"utc": monday, "farm": tuesday}
        assert shown["conversions"]["same_time"] == {"utc": monday, "farm": tuesday}
        assert shown["conversions"]["same_hours"]["farm"] == monday

        await _change(office, kept, {"convert": "same_time"})
        await _change(office, moved, {"convert": "same_hours"})
        rows = [await _stored(office, rule) for rule in (kept, moved)]
        assert [(r["time_basis"], r["start"], r["until"], r["days"]) for r in rows] == [
            ("farm_local", "01:00:00", "02:30:00", [1]),
            ("farm_local", "22:00:00", "23:30:00", [0]),
        ]
        # The run of 22:30 in UTC was the next day at the farm.
        assert {r["day"] for r in rows} == {ran.date() + timedelta(days=1)}
        tab = await _tab(office)
        after = {r["rule_id"]: r for r in tab["rules"]}
        assert after[kept]["schedule"] == shown["conversions"]["same_time"]
        assert after[moved]["schedule"] == shown["conversions"]["same_hours"]
        change = next(h for h in tab["history"] if h["rule_id"] == kept)
        assert change["previous"] == {
            "time_window_start": "22:00:00",
            "time_window_end": "23:30:00",
            "days_of_week": [0],
            "time_basis": "utc",
        }
        assert change["new"]["time_basis"] == "farm_local"
        assert change["new"]["timezone"] == "Asia/Aden"
        await _change(office, kept, {"convert": "same_time"}, expect=422)  # once


async def test_a_rule_is_listed_on_the_farm_its_valve_stands_on(monkeypatch):
    async with _valves(monkeypatch) as office:
        named = await _rule(office, name="a")
        unnamed = await _rule(office, name="b", at_field=False)
        await _rule(office, at_field=False, action_device="gone")
        office.act("keeper", role="OWNER")
        tab = await _tab(office)
        assert {r["rule_id"] for r in tab["rules"]} == {named, unnamed}
        assert tab["rules_without_farm"] == 1
        assert (await _tab(office, "south"))["rules"] == []
        await _change(office, unnamed, {"cooldown_sec": 60})
        # A farm whose id begins with this one's and a colon does not lend it its changes.
        near = f"{office.farm['north']}:x"
        await office.admin.execute(
            "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2::uuid)", near, office.a
        )
        await _zone(office, "Asia/Amman", None, farm=near)
        await _zone(office, "Asia/Dubai", "Asia/Aden")
        assert len((await _tab(office))["history"]) == 2
        assert len((await _tab(office, near))["history"]) == 1
        # These rows are the system's: the general route neither lists nor writes them.
        listed = (await office.client.get(PATH)).json()
        assert not [row for row in listed if row["key"].startswith("fs1")]
        await office.put({"scope": "farm", "key": f"fs1v:{named}:1", "value": {}}, 422)


async def test_a_change_that_cannot_be_recorded_is_not_made(monkeypatch):
    async with _valves(monkeypatch) as office:
        edited, old = await _rule(office, name="a"), await _rule(office, time_basis="utc")
        version = {r["rule_id"]: r["version"] for r in (await _tab(office))["rules"]}
        before = await _stored(office, edited), await _stored(office, old)
        await office.admin.execute(
            "CREATE FUNCTION vr_refuse() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN RAISE EXCEPTION 'refused by the test'; END $$"
        )
        try:
            await office.admin.execute(
                "CREATE TRIGGER vr_refuse BEFORE INSERT ON settings FOR EACH ROW"
                f" WHEN (NEW.tenant_id = '{office.a}') EXECUTE FUNCTION vr_refuse()"
            )
            await _change(office, edited, {"cooldown_sec": 9}, version=version[edited], expect=500)
            await _change(office, old, {"convert": "same_time"}, version=version[old], expect=500)
            await _zone(office, "Asia/Dubai", "Asia/Aden", expect=500)
        finally:
            await office.admin.execute("DROP FUNCTION vr_refuse() CASCADE")
        assert (await _stored(office, edited), await _stored(office, old)) == before
        assert (await _tab(office))["timezone"] == "Asia/Aden"


async def test_a_save_touches_the_columns_of_its_change_and_no_other(monkeypatch):
    """Above all it switches nothing on: these rules are stopped."""
    async with _valves(monkeypatch) as office:
        ran = datetime.now(UTC) - timedelta(days=3)
        more = {
            "enabled": False,
            "trigger_duration_sec": 45,
            "today_run_count": 1,
            "last_triggered": ran,
            "last_reset_date": ran.date(),
            "action_payload": json.dumps({"duration_sec": 600}),
        }
        edited = await _rule(office, **more)
        old = await _rule(office, time_basis="utc", max_daily_runs=1, **more)
        first = await _whole(office, edited), await _whole(office, old)
        await _change(office, edited, {"cooldown_sec": 60, "days_of_week": [1]})
        assert await _whole(office, edited) == first[0] | {"cooldown_sec": 60, "days_of_week": [1]}
        await _change(office, old, {"convert": "same_time"})
        day = (ran + timedelta(hours=3)).date().isoformat()
        expected = first[1] | {"time_basis": "farm_local", "last_reset_date": day}
        assert await _whole(office, old) == expected
        await _zone(office, "Asia/Dubai", "Asia/Aden")
        assert await _whole(office, old) == expected


async def test_a_zone_is_saved_only_over_the_rules_that_were_seen(monkeypatch):
    async with _valves(monkeypatch) as office:
        old = await _rule(office, time_basis="utc")
        await _rule(office, action_command="close")
        seen = (await _tab(office))["rules_version"]
        await _change(office, old, {"convert": "same_time"})
        said = (await _zone(office, "Asia/Dubai", "Asia/Aden", rules=seen, expect=409))["detail"]
        assert said["code"] == "valve_rules_changed_meanwhile" and said["message_ar"]
        for field, value in (("enabled", False), ("trigger_threshold", 12)):
            seen = (await _tab(office))["rules_version"]
            await office.admin.execute(
                f"UPDATE automation_rules SET {field} = $2 WHERE rule_id = $1::uuid", old, value
            )
            await _zone(office, "Asia/Dubai", "Asia/Aden", rules=seen, expect=409)

        said = (await _zone(office, "Asia/Dubai", "Asia/Aden", note="x", expect=422))["detail"]
        assert said["code"] == "farm_timezone_alone" and said["message_ar"]
        for unreadable in ("Asia/\x00Aden", "\ud800"):
            answer = await office.client.put(
                f"/api/v1/farms/{office.farm['north']}/timezone",
                content=json.dumps(
                    {
                        "timezone": "Asia/Dubai",
                        "expected_timezone": unreadable,
                        "expected_rules": "x",
                    }
                ),
                headers={"content-type": "application/json"},
            )
            assert answer.status_code == 422, answer.text[:300]
        blind = {"timezone": "Asia/Dubai", "expected_timezone": "Asia/Aden"}
        path = f"/api/v1/farms/{office.farm['north']}/timezone"
        assert (await office.client.put(path, json=blind)).status_code == 422
        tab = await _tab(office)
        assert tab["timezone"] == "Asia/Aden" and len(tab["history"]) == 1
        await _zone(office, "Asia/Dubai", "Asia/Aden")


async def test_a_change_is_numbered_after_the_last_one_that_is_kept(monkeypatch):
    async with _valves(monkeypatch) as office:
        rule = await _rule(office)
        for wait in (1, 2, 3):
            await _change(office, rule, {"cooldown_sec": wait})
        gone = f"fs1v:{rule}:1"
        await office.admin.execute("DELETE FROM settings WHERE key = $1", gone)
        await _change(office, rule, {"cooldown_sec": 4})
        history = (await _tab(office))["history"]
        assert [h["new"]["cooldown_sec"] for h in history] == [4, 3, 2]


@asynccontextmanager
async def _held(monkeypatch, request):
    """``request`` stands still after its last write, with everything it has locked, inside."""
    from api.routers import settings

    keep, reached, go = settings._keep_change, asyncio.Event(), asyncio.Event()

    async def wait_then_keep(conn, *args):
        held.limits = await conn.fetchrow(
            "SELECT current_setting('lock_timeout'), current_setting('statement_timeout'),"
            " current_setting('idle_in_transaction_session_timeout')"
        )
        held.limits = tuple(held.limits)
        reached.set()
        await go.wait()
        await keep(conn, *args)

    monkeypatch.setattr(settings, "_keep_change", wait_then_keep)
    held = asyncio.create_task(request)
    try:
        await asyncio.wait_for(reached.wait(), 5)
        monkeypatch.setattr(settings, "_keep_change", keep)
        yield held
    finally:
        go.set()
        await held


async def _waits(task) -> bool:
    done, _ = await asyncio.wait({task}, timeout=0.4)
    return not done


@asynccontextmanager
async def _elsewhere():
    """The connection of another service, which gives up on a lock after a moment."""
    conn = await asyncpg.connect(ADMIN)
    await conn.execute("SET lock_timeout = '300ms'")
    try:
        yield conn
    finally:
        await conn.close()


_RAN = """UPDATE automation_rules SET last_triggered = $2, last_reset_date = $3
           WHERE rule_id = $1::uuid"""


async def test_a_queued_command_never_waits_for_a_save(monkeypatch):
    """``device_commands_log`` names its rule, so queueing a command locks the row of the rule
    against a deletion; and what names a farm locks the farm's."""
    async with _valves(monkeypatch) as office, _elsewhere() as actuator:
        rule, now = await _rule(office, time_basis="utc"), datetime.now(UTC)
        await _rule(office)

        async def others_go_on():
            await actuator.execute(
                "INSERT INTO device_commands_log (tenant_id, rule_id, device_id, command, status)"
                " VALUES ($1::uuid, $2::uuid, $3, 'close', 'queued')",
                office.a,
                rule,
                office.valve["north"],
            )
            await actuator.execute(
                "UPDATE fields SET farm_id = NULL WHERE field_id = $1", office.field["south"]
            )
            await actuator.execute(
                "UPDATE fields SET farm_id = $2 WHERE field_id = $1",
                office.field["south"],
                office.farm["north"],
            )

        for body in ({"cooldown_sec": 60}, {"convert": "same_time"}):
            async with _held(monkeypatch, _change(office, rule, body)) as held:
                await others_go_on()
                assert "0" not in held.limits, held.limits
                # The actuator's own note of a run does wait, and so does another save.
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await actuator.execute(_RAN, rule, now, now.date())
                version = (await _tab(office))["rules"][0]["version"]
                other = asyncio.create_task(
                    _change(office, rule, {"cooldown_sec": 9}, version=version, expect=409)
                )
                assert await _waits(other)
            await other
        async with _held(monkeypatch, _zone(office, "Asia/Dubai", "Asia/Aden")) as held:
            await others_go_on()
            assert "0" not in held.limits, held.limits


async def test_a_zone_waits_for_the_rule_that_is_being_converted(monkeypatch):
    async with _valves(monkeypatch) as office:
        rule = await _rule(office, time_basis="utc")
        seen = (await _tab(office))["rules_version"]
        async with _held(monkeypatch, _change(office, rule, {"convert": "same_time"})):
            zone = asyncio.create_task(
                _zone(office, "Asia/Dubai", "Asia/Aden", rules=seen, expect=409)
            )
            assert await _waits(zone)
        assert (await zone)["detail"]["code"] == "valve_rules_changed_meanwhile"


async def test_a_conversion_reads_the_run_that_is_being_written(monkeypatch):
    async with _valves(monkeypatch) as office, _elsewhere() as actuator:
        before, ran = (datetime.now(UTC) - timedelta(days=days) for days in (9, 3))
        old = {"time_basis": "utc", "max_daily_runs": 1}
        rule = await _rule(office, **old, last_triggered=before, last_reset_date=before.date())
        async with actuator.transaction():
            await actuator.execute(_RAN, rule, ran, ran.date())
            save = asyncio.create_task(_change(office, rule, {"convert": "same_time"}))
            assert await _waits(save)
        await save
        assert (await _stored(office, rule))["day"] == (ran + timedelta(hours=3)).date()


@pytest.mark.parametrize("first", ["lock_timeout", "statement_timeout"])
async def test_a_save_gives_up_on_a_lock_and_asks_for_none_it_does_not_need(monkeypatch, first):
    from api.routers import settings

    limits = {"lock_timeout": "9s", "statement_timeout": "9s", first: "500ms"}
    short = "".join(f"SET LOCAL {name} = '{limit}';" for name, limit in limits.items())
    monkeypatch.setattr(settings, "_SAVE_LIMITS", short)
    async with _valves(monkeypatch) as office, _elsewhere() as other:
        rule, far = await _rule(office), await _rule(office, farm="south")
        close = await _rule(office, action_command="close")
        body, wait = {"cooldown_sec": 60}, {"version": "x"}
        async with other.transaction():
            await other.execute("SELECT 1 FROM automation_rules FOR UPDATE")
            await _change(office, far, body, **wait, expect=404)
            await _change(office, close, body, **wait, expect=422)
            said = (await _change(office, rule, body, expect=503))["detail"]
            assert said["code"] == "write_in_progress" and said["message_ar"]
        async with other.transaction():
            await other.execute(
                "SELECT 1 FROM farms WHERE farm_id = $1 FOR UPDATE", office.farm["north"]
            )
            said = (await _zone(office, "Asia/Dubai", "Asia/Aden", expect=503))["detail"]
            assert said["code"] == "write_in_progress"
        await _change(office, rule, body)
