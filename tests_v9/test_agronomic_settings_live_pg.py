"""Saving, unsetting and reading an agronomic setting on a migrated PostgreSQL (v339, ADR-0064).

The platform's own route over HTTP, its real pool and a NOBYPASSRLS role: every change is kept with
its previous value and author, another tenant sees and changes nothing, the history cannot be edited,
and where it is not kept (v339 not applied) no agronomic value is saved.
What each reader does with a value is tested where the reader is: the water ledger's sensor, the soil
snapshot, the advice receipt, the automatic run and the change map.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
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

PATH = "/api/v1/settings"
KEY = {"scope": "farm", "key": "soil_moisture_accepted_difference"}
WHO = "Dr A., soil report 12"


class _Office:
    def __init__(self, client, admin):
        self.client, self.admin = client, admin
        self.a, self.b, self.acting = str(uuid.uuid4()), str(uuid.uuid4()), None

    def act(self, user, *, tenant=None, role="MANAGER"):
        from core.canonical_schemas import UserRole, UserSchema

        self.acting = UserSchema(
            user_id=user, tenant_id=tenant or self.a, role=UserRole[role], name_ar="u"
        )

    async def save(self, value, *, expect=200, **name):
        answer = await self.client.put(PATH, json={**KEY, **name, "value": value})
        assert answer.status_code == expect, answer.text[:400]
        return answer.json()

    async def read(self):
        answer = await self.client.get(PATH, params={"agronomic": "true"})
        assert answer.status_code == 200, answer.text[:400]
        body = answer.json()
        items = {(item["scope"], item["key"]): item for item in body["settings"]}
        return items[(KEY["scope"], KEY["key"])], body


@asynccontextmanager
async def _office(monkeypatch):
    import api.main as main

    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
    admin = await asyncpg.connect(ADMIN)
    pool = await asyncpg.create_pool(APP, min_size=1, max_size=3)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        office = _Office(client, admin)
        monkeypatch.setattr(main, "_DB_POOL", pool)
        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: office.acting
        )
        restricted = await pool.fetchval(
            "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
        )
        assert restricted, "TEST_DATABASE_URL must be a NOBYPASSRLS role"
        try:
            yield office
        finally:
            await pool.close()
            await admin.execute(
                "DELETE FROM settings WHERE tenant_id = ANY($1::uuid[])", [office.a, office.b]
            )
            await admin.close()


def _said(number, who=WHO):
    return {"value": number, "decided_by": who}


async def test_every_change_keeps_what_was_there_who_changed_it_and_when(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("first")
        item, body = await office.read()
        assert (item["value"], item["problem"], item["decided_by"]) == (None, None, None)
        assert (item["minimum"], item["maximum"], item["unit_ar"]) == (0.1, 10, "نقطة مئويّة")
        assert body["history_kept"] is True and body["history"] == []

        await office.save(_said(2))
        office.act("second")
        await office.save(_said(3.5, "Dr B., visit of 3 Jan"))
        await office.save(_said(3.5, "Dr B., visit of 3 Jan"))  # the same again is no change
        item, _body = await office.read()
        assert (item["value"], item["decided_by"]) == (3.5, "Dr B., visit of 3 Jan")
        await office.save({})
        item, body = await office.read()
        assert (item["value"], item["problem"], item["decided_by"]) == (None, None, None)
        kept = [(h["previous"], h["new"], h["changed_by"]) for h in body["history"]]
        assert kept == [
            (_said(3.5, "Dr B., visit of 3 Jan"), {}, "second"),
            (_said(2.0), _said(3.5, "Dr B., visit of 3 Jan"), "second"),
            (None, _said(2.0), "first"),
        ]
        stamps = [h["changed_at"] for h in body["history"]]
        assert stamps == sorted(stamps, reverse=True) and all(s.endswith("+00:00") for s in stamps)


async def test_a_refused_value_changes_nothing_and_says_why(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("first")
        await office.save(_said(2))
        for value, code in (
            (_said(11), "setting_out_of_range"),
            ({"value": 3}, "setting_shape_invalid"),
            (_said(3, " "), "setting_source_missing"),
        ):
            refused = (await office.save(value, expect=422))["detail"]
            assert refused["code"] == code and refused["message_ar"]
        item, body = await office.read()
        assert item["value"] == 2 and len(body["history"]) == 1


async def test_only_who_may_manage_settings_saves_one(monkeypatch):
    async with _office(monkeypatch) as office:
        for role in ("AGRONOMIST", "VIEWER", "WORKER"):
            from core.canonical_schemas import UserRole

            if role in UserRole.__members__:
                office.act("else", role=role)
                await office.save(_said(2), expect=403)
        assert not await office.admin.fetchval(
            "SELECT count(*) FROM settings WHERE tenant_id = $1::uuid", office.a
        )


async def test_another_farm_company_neither_sees_nor_changes_it(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("first")
        await office.save(_said(2))
        office.act("stranger", tenant=office.b)
        item, body = await office.read()
        assert item["value"] is None and body["history"] == []
        await office.save(_said(9))
        office.act("first")
        item, body = await office.read()
        assert item["value"] == 2 and len(body["history"]) == 1


async def test_a_value_written_around_the_route_is_shown_as_broken_and_not_as_unset(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("first")
        await office.save(_said(2))
        await office.admin.execute(
            "UPDATE settings SET value = '{\"value\": 900}' WHERE tenant_id = $1::uuid", office.a
        )
        item, body = await office.read()
        assert (item["value"], item["problem"]) == (None, "setting_stored_value_invalid")
        assert body["history"][0]["new"] == {"value": 900}, "the trigger saw it too"


async def test_the_plain_list_gives_the_stored_objects(monkeypatch):
    """The driver returns JSONB as text: every value was listed as empty."""
    async with _office(monkeypatch) as office:
        office.act("first")
        crops = {"crops": ["wheat"]}
        await office.save(crops, scope="platform", key="tenant_config")
        listed = (await office.client.get(PATH, params={"scope": "platform"})).json()
        assert [(row["key"], row["value"]) for row in listed] == [("tenant_config", crops)]


async def test_the_history_cannot_be_edited(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("first")
        await office.save(_said(2))
        for role in (APP, ADMIN):
            conn = await asyncpg.connect(role)
            try:
                await conn.execute("SELECT set_config('app.current_tenant', $1, false)", office.a)
                for change in ("UPDATE settings_history SET changed_by = 'x'",) + (
                    "DELETE FROM settings_history",
                ):
                    with pytest.raises(
                        (
                            asyncpg.InsufficientPrivilegeError,
                            asyncpg.ObjectNotInPrerequisiteStateError,
                        )
                    ):
                        await conn.execute(change + " WHERE tenant_id = $1::uuid", office.a)
            finally:
                await conn.close()
        assert len((await office.read())[1]["history"]) == 1


async def test_without_the_history_an_agronomic_value_is_not_saved_and_others_are(monkeypatch):
    """As before v339 is applied: its trigger is off inside a transaction that is rolled back."""
    from api.routers import settings as route

    async with _office(monkeypatch) as office:
        office.act("first")
        undo = office.admin.transaction()
        await undo.start()
        try:
            await office.admin.execute("ALTER TABLE settings DISABLE TRIGGER settings_keep_history")

            @asynccontextmanager
            async def same_transaction(_user, **_):
                async with office.admin.transaction():
                    yield office.admin

            with monkeypatch.context() as patch:
                patch.setattr(route, "tenant_connection", same_transaction)
                refused = (await office.save(_said(2), expect=503))["detail"]
                assert refused["code"] == "settings_history_unavailable"
                assert (await office.read())[1]["history_kept"] is False
                await office.save({"crops": []}, scope="platform", key="tenant_config")
            stored = await office.admin.fetch(
                "SELECT key FROM settings WHERE tenant_id = $1::uuid", office.a
            )
            assert [row["key"] for row in stored] == ["tenant_config"]
        finally:
            await undo.rollback()


def _statements(name):
    text = (ROOT / "migrations" / name).read_text(encoding="utf-8")
    assert text.count("BEGIN;\n") == 1 and text.rstrip().endswith("COMMIT;")
    return text.replace("BEGIN;\n", "", 1).rstrip().removesuffix("COMMIT;")


async def test_it_is_not_taken_back_while_it_holds_changes(monkeypatch):
    async with _office(monkeypatch) as office:
        office.act("first")
        await office.save(_said(2))
        down, up = (
            _statements("v339_settings_history.down.sql"),
            _statements("v339_settings_history.sql"),
        )
        undo = office.admin.transaction()
        await undo.start()
        try:
            with pytest.raises(asyncpg.RaiseError, match="holds changes"):
                async with office.admin.transaction():
                    await office.admin.execute(down)
            await office.admin.execute("ALTER TABLE settings_history DISABLE TRIGGER USER")
            await office.admin.execute("DELETE FROM settings_history")
            await office.admin.execute(down)
            left = await office.admin.fetchval("SELECT to_regclass('public.settings_history')")
            assert left is None
            value = await office.admin.fetchval(
                "SELECT value::text FROM settings WHERE tenant_id = $1::uuid", office.a
            )
            assert json.loads(value) == _said(2.0), "the settings themselves stay"
            for _again in range(2):
                await office.admin.execute(up)
        finally:
            await undo.rollback()
