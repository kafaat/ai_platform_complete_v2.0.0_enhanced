"""ACTUATOR-OPEN-WITHOUT-DURATION-01 — the rules path on a live PostgreSQL, as the restricted role.

The rules engine is the one path that reads the opening command from the database
(``automation_rules.action_payload``, jsonb) and writes its outcome back
(``device_commands_log``). Measured here with the real pool (``TEST_DATABASE_URL``, NOSUPERUSER
NOBYPASSRLS), the real registry, the real kill-switch read and the real queue writers. The
broker is replaced by a recorder. Dispatch fixtures supply the upstream Decision and water verdicts:

* a rule that opens without a duration is recorded ``rejected`` (with its reason) and leaves no
  ``queued`` row and nothing on the broker;
* a rule with a bounded duration is queued, published, and the v2 message carries
  ``payload.duration_ms`` — the field the firmware closes the valve by. asyncpg returns jsonb as
  text; before this change every rule payload reached the wire check as a string and raised;
* a close rule is published while a tenant kill switch is engaged; an opening one is held.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import hmac
import importlib
import importlib.util
import itertools
import json
import os
import re
import sys
import time
import types
import uuid
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from shared import automatic_irrigation_run as sealed_run

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unusable database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("ACTUATOR_OPEN_DURATION_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")

_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
_APP_DSN = os.getenv("TEST_DATABASE_URL") or ""
ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "actuator-service"
MASTER = "open-duration-live-master-" + "m" * 32

if _CERTIFICATION_REQUIRED and not (_ADMIN_DSN and _APP_DSN):
    raise RuntimeError(
        "ACTUATOR_OPEN_DURATION_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL and "
        "TEST_DATABASE_ADMIN_URL"
    )

pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="declared skip (not a pass): needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL "
        "(migrated DB, restricted role)",
    )
)


class _Broker:
    published: list[tuple[str, str]] = []

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def publish(self, topic, message, qos=0):
        _Broker.published.append((topic, message))


@pytest.fixture
async def world():
    """One tenant, one field, one actuator in it. Seeded and removed as the owner."""
    tenant = str(uuid.uuid4())
    field = "fld_" + uuid.uuid4().hex[:10]
    device = "valve-" + uuid.uuid4().hex[:8]
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            field,
            tenant,
        )
        await admin.execute(
            """INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, status)
               VALUES ($1, $2::uuid, $1, 'actuator', $3, 'online')""",
            device,
            tenant,
            field,
        )
    finally:
        await admin.close()
    yield tenant, field, device
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        for table in ("device_commands_log", "automation_rules", "actuation_killswitch"):
            await admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant)
        await admin.execute("DELETE FROM iot_devices WHERE device_id = $1", device)
        await admin.execute("DELETE FROM fields WHERE field_id = $1", field)
    finally:
        await admin.close()


def _stub_missing_dependencies() -> list[str]:
    inserted: list[str] = []
    if _CERTIFICATION_REQUIRED:
        return inserted
    for name in ("jwt", "aiomqtt"):
        try:
            __import__(name)
        except ImportError:
            stub = types.ModuleType(name)
            stub.Client = object
            stub.decode = lambda *_a, **_k: {}
            sys.modules[name] = stub
            inserted.append(name)
    return inserted


@pytest.fixture
async def runtime(monkeypatch):
    stubbed = _stub_missing_dependencies()
    monkeypatch.setenv("ACTUATOR_MODE", "real")
    monkeypatch.setenv("CMD_HMAC_MASTER_KEY", MASTER)
    monkeypatch.delenv("ACTUATOR_LEGACY_V1_DEVICES", raising=False)
    monkeypatch.syspath_prepend(str(SERVICE))
    monkeypatch.syspath_prepend(str(ROOT))
    names = ("actuator_runtime", "routers", "routers.commands", "command_delivery")
    for name in names:
        sys.modules.pop(name, None)
    pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=3)
    try:
        role = await pool.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        assert not role["rolsuper"] and not role["rolbypassrls"], (
            "TEST_DATABASE_URL is not a restricted role — it would not measure RLS"
        )
        spec = importlib.util.spec_from_file_location(
            "actuator_runtime", SERVICE / "actuator_runtime.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["actuator_runtime"] = mod
        spec.loader.exec_module(mod)
        _Broker.published = []
        monkeypatch.setattr(mod, "_pool", pool)
        monkeypatch.setattr(mod, "MQTTClient", _Broker)
        # Synthetic dispatch requests exercise the real queue and broker timing after owner approval.
        monkeypatch.setattr(mod, "_water_preopen_blocker", AsyncMock(return_value=None))
        monkeypatch.setattr(mod, "ACTUATOR_MODE", "real")
        monkeypatch.setattr(mod, "FEATURE_AUTOMATION_RULES_ACTUATION", "true")
        monkeypatch.setattr(mod, "ACTUATOR_IDEMPOTENCY_MODE", "local")
        mod._dedup_last_fired.clear()
        mod._trigger_since.clear()
        yield mod
    finally:
        await pool.close()
        for name in names:
            sys.modules.pop(name, None)
        for name in stubbed:
            sys.modules.pop(name, None)


@pytest.fixture
async def process(runtime, monkeypatch):
    """``await process()``: another process of the service: its own memory and its own pool."""
    pools = []

    async def start():
        spec = importlib.util.spec_from_file_location(
            "actuator_runtime_replica", SERVICE / "actuator_runtime.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        pools.append(await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=3))
        monkeypatch.setattr(module, "_pool", pools[-1])
        monkeypatch.setattr(module, "MQTTClient", _Broker)
        monkeypatch.setattr(module, "ACTUATOR_MODE", "real")
        monkeypatch.setattr(module, "FEATURE_AUTOMATION_RULES_ACTUATION", "true")
        monkeypatch.setattr(module, "ACTUATOR_IDEMPOTENCY_MODE", "local")
        return module

    yield start
    for pool in pools:
        pool.terminate()


async def _add_rule(
    tenant: str, field: str, device: str, command: str, payload: dict, basis: str = "utc"
) -> str:
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        return str(
            await admin.fetchval(
                """INSERT INTO automation_rules
                     (tenant_id, field_id, name, trigger_sensor, trigger_operator,
                      trigger_threshold, action_device, action_command, action_payload,
                      time_basis)
                   VALUES ($1::uuid, $2, 'r', 'soil_moisture', '>', 10, $3, $4, $5::jsonb, $6)
                   RETURNING rule_id""",
                tenant,
                field,
                device,
                command,
                json.dumps(payload),
                basis,
            )
        )
    finally:
        await admin.close()


async def _rows(tenant: str) -> list[dict]:
    conn = await asyncpg.connect(_APP_DSN)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            rows = await conn.fetch(
                "SELECT rule_id::text, command, status, payload, command_id, delivery_state, "
                "triggered_by FROM device_commands_log ORDER BY sent_at"
            )
        return [dict(r) for r in rows]
    finally:
        await conn.close()


async def test_a_rule_opening_without_a_duration_is_rejected_and_never_queued(runtime, world):
    tenant, field, device = world
    rule = await _add_rule(tenant, field, device, "open_valve", {})
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out and out[0]["rejected"] == "open_command_requires_duration_sec", out
    rows = await _rows(tenant)
    assert [(r["rule_id"], r["status"], r["delivery_state"]) for r in rows] == [
        (rule, "rejected", None)
    ], rows
    assert json.loads(rows[0]["payload"])["reason"] == "open_command_requires_duration_sec"
    assert _Broker.published == []


async def test_a_rule_with_a_bounded_duration_reaches_the_device_with_it(runtime, world):
    tenant, field, device = world
    rule = await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 600})
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out and out[0]["sent"] is True, out
    rows = await _rows(tenant)
    assert [(r["rule_id"], r["status"], r["delivery_state"]) for r in rows] == [
        (rule, "sent", "published")
    ], rows
    assert json.loads(rows[0]["payload"]) == {"duration_sec": 600}
    [(topic, raw)] = _Broker.published
    body = json.loads(raw)
    assert topic == f"sahool/actuator/{device}/command"
    assert (body["cmd"], body["payload"]["duration_ms"]) == ("OPEN", 600_000)
    assert body["id"] == rows[0]["command_id"]


@pytest.mark.parametrize(("ahead", "counted"), [(-1, 1), (0, 4), (1, 4)])
async def test_a_late_write_never_moves_the_day_of_the_count_back(runtime, world, ahead, counted):
    """The count belongs to the newest day it was written for: a run that began before midnight
    and ends after another one has counted must not open that day's limit again."""
    tenant, field, device = world
    rule = await _add_rule(tenant, field, device, "close_valve", {})
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        today = datetime.now(UTC).date()
        stored = today + timedelta(days=ahead)
        await admin.execute(
            "UPDATE automation_rules SET today_run_count = 3, last_reset_date = $2,"
            " max_daily_runs = 50 WHERE rule_id = $1::uuid",
            rule,
            stored,
        )
        out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert [o["sent"] for o in out] == [True], out
        row = await admin.fetchrow(
            "SELECT today_run_count, last_reset_date FROM automation_rules"
            " WHERE rule_id = $1::uuid",
            rule,
        )
        assert tuple(row) == (counted, max(stored, today))
    finally:
        await admin.close()


async def test_a_rule_written_from_now_on_is_on_the_clock_of_its_farm(runtime, world, monkeypatch):
    """ADR-0063, on the real tables: the farm is found through the field, inside the tenant."""
    tenant, field, device = world
    farm = "farm_" + uuid.uuid4().hex[:10]
    moment = datetime(2026, 12, 28, 3, 30, tzinfo=UTC)  # 06:30 in Yemen

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    monkeypatch.setattr(runtime, "datetime", Clock)
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        for command, payload in (("open_valve", {"duration_sec": 60}), ("close_valve", {})):
            await _add_rule(tenant, field, device, command, payload)
        await admin.execute(
            "UPDATE automation_rules SET time_basis = DEFAULT, time_window_start = '06:00',"
            " time_window_end = '07:00' WHERE tenant_id = $1::uuid",
            tenant,
        )
        assert (
            await admin.fetchval(
                "SELECT string_agg(DISTINCT time_basis, ',') FROM automation_rules"
                " WHERE tenant_id = $1::uuid",
                tenant,
            )
            == "farm_local"
        )

        async def told(only: str | None = None):
            await admin.execute(
                "UPDATE automation_rules SET enabled = action_command = COALESCE($2, action_command)"
                " WHERE tenant_id = $1::uuid",
                tenant,
                only,
            )
            # The database stamps the last run with its own clock, which is not at this moment.
            await admin.execute(
                "UPDATE automation_rules SET last_triggered = NULL WHERE tenant_id = $1::uuid",
                tenant,
            )
            runtime._dedup_last_fired.clear()
            runtime._rule_rejection_logged.clear()
            out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
            return {
                o["command"]: o.get("rejected") or o.get("reason") or o["sent"]
                for o in out
                if not (o["command"] == "open_valve" and o.get("reason") == "superseded_by_close")
            }

        # A field on no farm, then on a farm whose clock nobody stated.
        missing = {"open_valve": "farm_timezone_missing", "close_valve": True}
        assert await told() == missing
        await admin.execute(
            "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)", farm, tenant
        )
        await admin.execute("UPDATE fields SET farm_id = $1 WHERE field_id = $2", farm, field)
        assert await told() == missing
        assert [(r["command"], r["status"]) for r in await _rows(tenant)] == [
            ("close_valve", "sent"),
            ("open_valve", "rejected"),
        ] * 2

        await admin.execute("UPDATE farms SET timezone = 'Asia/Aden' WHERE farm_id = $1", farm)
        assert await told() == {"close_valve": True}  # the OPEN gives way to the CLOSE
        assert await told("open_valve") == {"open_valve": True}
        moment = datetime(2026, 12, 28, 6, 30, tzinfo=UTC)
        assert await told("open_valve") == {}
        assert await told("close_valve") == {"close_valve": True}  # at any hour
        moment = datetime(2026, 12, 28, 3, 30, tzinfo=UTC)

        # Another tenant's farm lends no clock, whatever the field's row says.
        await admin.execute(
            "UPDATE farms SET tenant_id = $2 WHERE farm_id = $1", farm, uuid.uuid4()
        )
        assert await told() == missing
        await admin.execute(
            "UPDATE farms SET tenant_id = $2 WHERE farm_id = $1", farm, uuid.UUID(tenant)
        )

        # A farm that cannot be read holds an opening, and does not keep a close waiting.
        busy = await asyncpg.connect(_ADMIN_DSN)
        async with contextlib.AsyncExitStack() as held:
            held.push_async_callback(busy.close)
            await held.enter_async_context(busy.transaction())
            await busy.execute("LOCK TABLE farms IN ACCESS EXCLUSIVE MODE")
            async with asyncio.timeout(4):
                assert await told() == {
                    "open_valve": "farm_timezone_unreadable",
                    "close_valve": True,
                }
    finally:
        await admin.execute("UPDATE fields SET farm_id = NULL WHERE field_id = $1", field)
        await admin.execute("DELETE FROM farms WHERE farm_id = $1", farm)
        await admin.close()


@pytest.mark.parametrize(
    ("ran", "runs_again"),
    [
        ("2026-12-28T23:00:00", False),  # 02:00 on the 29th at the farm: that day's run is spent
        ("2026-12-28T20:59:00", True),  # one minute before the farm's midnight: the day before
        (None, True),
    ],
)
async def test_a_converted_rule_does_not_run_twice_in_one_day_of_the_farm(
    runtime, world, monkeypatch, ran, runs_again
):
    """The statement of ADR-0063, as written there. The day of the count moves with the clock."""
    tenant, field, device = world
    farm = "farm_" + uuid.uuid4().hex[:10]
    adr = (Path(__file__).parents[1] / "docs/adr/ADR-0063-farm-local-time-for-rules.md").read_text(
        encoding="utf-8"
    )
    [convert] = [b for b in re.findall(r"```sql\n(.*?)```", adr, re.S) if b.startswith("UPDATE")]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 28, 23, 30, tzinfo=UTC)

    monkeypatch.setattr(runtime, "datetime", Clock)
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
        last = datetime.fromisoformat(ran).replace(tzinfo=UTC) if ran else None
        rule = await admin.fetchval(
            "UPDATE automation_rules SET max_daily_runs = 1, last_triggered = $2,"
            " today_run_count = $3, last_reset_date = $4 WHERE tenant_id = $1::uuid"
            " RETURNING rule_id",
            tenant,
            last,
            int(bool(last)),
            last and last.date(),
        )
        await admin.execute(
            "INSERT INTO farms (farm_id, tenant_id, name, timezone)"
            " VALUES ($1, $2::uuid, $1, 'Asia/Aden')",
            farm,
            tenant,
        )
        await admin.execute("UPDATE fields SET farm_id = $1 WHERE field_id = $2", farm, field)
        hours = (
            clock_time(0),
            clock_time(6),
            [1],
        )  # 21:00 to 03:00 UTC on Monday, Tuesday at the farm
        for changed in ("UPDATE 1", "UPDATE 0"):  # a converted rule is not converted again
            assert (
                await admin.execute(convert, uuid.UUID(tenant), rule, *hours, "Asia/Aden")
                == changed
            )
        out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert [o["sent"] for o in out] == ([True] if runs_again else [])
    finally:
        await admin.execute("UPDATE fields SET farm_id = NULL WHERE field_id = $1", field)
        await admin.execute("DELETE FROM farms WHERE farm_id = $1", farm)
        await admin.close()


async def test_a_close_is_repeated_at_once_only_after_an_opening(runtime, world):
    """Whatever the cooldown of its rule. While the valve stays closed, once per window."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin(
        "UPDATE automation_rules SET cooldown_sec = 3600, trigger_threshold = CASE action_command"
        " WHEN 'open_valve' THEN 30 ELSE 60 END, trigger_operator = CASE action_command"
        " WHEN 'open_valve' THEN '<' ELSE '>' END WHERE tenant_id = $1::uuid",
        tenant,
    )
    sent = []
    for value in (70.0, 70.0, 20.0, 70.0, 70.0):
        out = await runtime.evaluate_rules("soil_moisture", value, tenant, field)
        sent.append([o["command"] for o in out if o["sent"]])
    assert sent == [["close_valve"], [], ["open_valve"], ["close_valve"], []]


async def test_a_standing_close_condition_ends_a_manual_opening_at_the_next_reading(
    runtime, world, manual
):
    """The cooldown of the closing rule no longer shields it (ADR-0063, "Before deployment")."""
    tenant, field, device = world
    await _seen(tenant, device)
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin(
        "UPDATE automation_rules SET cooldown_sec = 3600 WHERE tenant_id = $1::uuid", tenant
    )
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    await manual(tenant, device, "open_valve", {"duration_sec": 60})
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert _wire() == ["CLOSE", "OPEN", "CLOSE"]


async def test_a_close_of_another_valve_does_not_stand_for_this_one(runtime, world):
    """A person reopened it, and only the valve beside it was closed since."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", {})
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 600})
    await _publish(runtime, tenant, "valve-beside", "close_valve", {})
    [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out["sent"] is True and _wire() == ["CLOSE", "CLOSE"]


async def test_an_opening_at_the_instant_of_the_last_close_is_closed_again(runtime, world):
    """Which of the two came last nobody can tell, so the valve may be open."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", {})
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 600})
    await _admin(
        "UPDATE device_commands_log SET sent_at = '2026-12-28T06:00:00Z'"
        " WHERE tenant_id = $1::uuid",
        tenant,
    )
    [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out["sent"] is True and _wire() == ["CLOSE", "CLOSE"]


async def test_without_the_column_of_v338_every_rule_is_on_utc(runtime, world, monkeypatch):
    """The service may be deployed first: the field here is on no farm, so another clock refuses."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    before = "before_v338_" + uuid.uuid4().hex[:8]
    admin = await asyncpg.connect(_ADMIN_DSN)
    pool = None
    try:
        columns = await admin.fetchval(
            """SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) FROM pg_attribute
                WHERE attrelid = 'public.automation_rules'::regclass AND attnum > 0
                  AND NOT attisdropped AND attname <> 'time_basis'"""
        )
        pool = await asyncpg.create_pool(
            _APP_DSN, min_size=1, max_size=3, server_settings={"search_path": f"{before}, public"}
        )
        role = await pool.fetchval("SELECT quote_ident(current_user)")
        await admin.execute(
            f"""CREATE SCHEMA {before};
                CREATE VIEW {before}.automation_rules WITH (security_invoker = true) AS
                  SELECT {columns} FROM public.automation_rules;
                GRANT USAGE ON SCHEMA {before} TO {role};
                GRANT SELECT, UPDATE ON {before}.automation_rules TO {role}"""
        )
        with pytest.raises(asyncpg.UndefinedColumnError):
            await pool.fetch("SELECT time_basis FROM automation_rules")
        monkeypatch.setattr(runtime, "_pool", pool)
        [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert out["sent"] is True and _wire() == ["OPEN"]
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f"DROP SCHEMA IF EXISTS {before} CASCADE")
        await admin.close()


async def test_a_farm_lends_its_clock_inside_its_tenant_even_without_row_security(
    runtime, world, monkeypatch
):
    """The query names the tenant itself; row security stands behind it."""
    tenant, field, _device = world
    stranger, farm = str(uuid.uuid4()), "farm_" + uuid.uuid4().hex[:10]
    pool = await asyncpg.create_pool(_ADMIN_DSN, min_size=1, max_size=1)
    try:
        assert await pool.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        await pool.execute(
            "INSERT INTO farms (farm_id, tenant_id, name, timezone)"
            " VALUES ($1, $2::uuid, $1, 'Asia/Aden')",
            farm,
            tenant,
        )
        await pool.execute("UPDATE fields SET farm_id = $1 WHERE field_id = $2", farm, field)
        monkeypatch.setattr(runtime, "_pool", pool)
        assert (await runtime._field_clock(tenant, field))[1] == "ok"
        assert await runtime._field_clock(stranger, field) == (None, "farm_timezone_missing")
        await pool.execute(
            "UPDATE farms SET tenant_id = $2::uuid WHERE farm_id = $1", farm, stranger
        )
        assert await runtime._field_clock(tenant, field) == (None, "farm_timezone_missing")
    finally:
        await pool.execute("UPDATE fields SET farm_id = NULL WHERE field_id = $1", field)
        await pool.execute("DELETE FROM farms WHERE farm_id = $1", farm)
        await pool.close()


@pytest.mark.parametrize(("runs", "again"), [(998, True), (999, False)])
async def test_a_limit_of_zero_stands_for_the_highest_and_no_cooldown_is_none(
    runtime, world, runs, again
):
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    await _admin(
        "UPDATE automation_rules SET max_daily_runs = 0, cooldown_sec = 0, today_run_count = $2,"
        " last_reset_date = (NOW() AT TIME ZONE 'UTC')::date, last_triggered = NOW()"
        " WHERE tenant_id = $1::uuid",
        tenant,
        runs,
    )
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert [o["sent"] for o in out] == ([True] if again else [])


async def test_an_opening_still_waits_for_the_cooldown_of_its_rule(runtime, world):
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    await _admin(
        "UPDATE automation_rules SET cooldown_sec = 3600, last_triggered = NOW() - INTERVAL '10 s'"
        " WHERE tenant_id = $1::uuid",
        tenant,
    )
    assert await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field) == []
    await _admin(
        "UPDATE automation_rules SET last_triggered = NOW() - INTERVAL '3601 s'"
        " WHERE tenant_id = $1::uuid",
        tenant,
    )
    [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out["sent"] is True and _wire() == ["OPEN"]


@pytest.mark.parametrize("record", ["none", "refused by the device"])
async def test_a_repeated_close_without_a_record_of_the_first_is_sent(runtime, world, record):
    """No CLOSE that may have reached the valve is on record: nobody can say that it is closed."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", {})
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    if record == "none":
        sql = "DELETE FROM device_commands_log WHERE tenant_id = $1::uuid"
    else:
        sql = (
            "UPDATE device_commands_log SET delivery_state = 'device_rejected',"
            " device_rejected_at = clock_timestamp()"
            " WHERE tenant_id = $1::uuid"
        )
    await _admin(sql, tenant)
    for sent in (True, False):
        [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert out["sent"] is sent, "once: then there is a record again"
    assert _wire() == ["CLOSE", "CLOSE"]


@pytest.mark.parametrize("sensor", ["soil_ec", "EC", "bulk-ec", "water_salinity", "ec_dsm"])
async def test_a_salinity_reading_closes_and_never_opens(runtime, world, sensor):
    """The owner, 2026-12-26: no leaching or irrigation starts from a salinity warning alone."""
    tenant, field, device = world
    for command, payload in (("open_valve", {"duration_sec": 60}), ("close_valve", {})):
        await _add_rule(tenant, field, device, command, payload)
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        await admin.execute(
            "UPDATE automation_rules SET trigger_sensor = $2 WHERE tenant_id = $1::uuid",
            tenant,
            sensor,
        )
    finally:
        await admin.close()
    later = []
    out = await runtime.evaluate_rules(sensor, 42.0, tenant, field)
    out += await runtime.evaluate_rules(
        sensor, 42.0, tenant, field, later=lambda *a: later.append(a)
    )
    assert {o["command"] for o in out} == {"close_valve"} and later == [], out
    assert {json.loads(raw)["cmd"] for _t, raw in _Broker.published} == {"CLOSE"}


def test_only_salinity_is_read_as_salinity(runtime):
    others = ("cec", "sar", "sec", "device", "sale_price", "soilMoisture", "decision", "eco_mode")
    for sensor in (
        *others,
        "soil_moisture",
        "air_temp",
        "pressure",
        "record",
        "SECSensor",
        "direct",
        "second",
        "",
    ):
        assert runtime._measures_salinity(sensor) is False, sensor
    for sensor in (
        *("ec", "EC", "soil_ec", "soilEC", "EC5", "ec_25c", "ECe", "ecw", "eca", "TDS", "tds_ppm"),
        *("salinity", "salinityIndex", "soilSalinity", "saline_water", "salts", "salt"),
        *("electricalConductivity", "bulk_electrical_conductivity", "conductivity_ds_m"),
        *("SoilECSensor", "ECSensor", "ECValue", "TDSMeter", "soilec", "ecsoil"),
        *("ECsensor", "ECSENSOR", "ECprobe", "ECwater", "ECmS", "bulkec", "TDSmeter", "soil_cond"),
        *("SALTsensor", "SALTmeter", "SALTlevel", "SALTwater"),
        *("conductivité", "ملوحة_التربة", "أملاح_التربة", "الموصلية_الكهربائية"),
    ):
        assert runtime._measures_salinity(sensor) is True, sensor


async def test_under_an_engaged_switch_a_close_passes_and_an_open_is_held(runtime, world):
    tenant, field, device = world
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        await admin.execute(
            "INSERT INTO actuation_killswitch (tenant_id, scope, reason) "
            "VALUES ($1::uuid, 'tenant', 'drill')",
            tenant,
        )
    finally:
        await admin.close()
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    await _add_rule(tenant, field, device, "close_valve", {})
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    by_command = {o["command"]: o for o in out}
    assert by_command["open_valve"].get("halted") is True, out
    assert by_command["close_valve"]["sent"] is True, out
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["CLOSE"]
    statuses = sorted((r["command"], r["status"]) for r in await _rows(tenant))
    assert statuses == [("close_valve", "sent"), ("open_valve", "blocked")], statuses


async def _publish(runtime, tenant: str, device: str, command: str, payload: dict) -> str:
    """Queue and publish one command through the real writers; returns its id."""
    cid = runtime.cd.new_command_id()
    queue = await runtime._prepare_publication(
        tenant_id=tenant, device_id=device, command=command, payload=payload, command_id=cid
    )
    assert queue.may_publish and queue.recorded, queue
    await runtime.log_command(
        None, device, command, payload, "sent", tenant, command_id=cid, delivery_state="published"
    )
    return cid


async def _try_open(runtime, tenant: str, device: str, seconds: int = 60, cid: str | None = None):
    return await runtime._prepare_publication(
        tenant_id=tenant,
        device_id=device,
        command="open_valve",
        payload={"duration_sec": seconds},
        command_id=cid or runtime.cd.new_command_id(),
    )


async def test_a_second_open_is_refused_while_the_first_may_still_run(runtime, world):
    """Case 9: the firmware lets a second OPEN replace the running duration, so the server
    refuses it until the first has elapsed or a CLOSE was sent after it."""
    tenant, _field, device = world
    first = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 600})
    refused = await _try_open(runtime, tenant, device)
    assert (refused.may_publish, refused.reason) == (False, "device_already_open"), refused
    # Refused before the insert: no second row.
    assert [r["command_id"] for r in await _rows(tenant)] == [first]
    # A recovered republish of the same OPEN is classified as itself, not as a second opening.
    again = await _try_open(runtime, tenant, device, seconds=600, cid=first)
    assert again.reason == "existing_published", again
    # A CLOSE is never refused by this rule; once the device applied it the valve may open again.
    closed = await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _ack(runtime, tenant, device, closed)).accepted
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_an_open_whose_duration_elapsed_does_not_hold_the_next(runtime, world):
    tenant, _field, device = world
    first = await _publish(runtime, tenant, device, "open", {"duration_sec": 60})
    await _age(tenant, first, 50)
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"
    await _age(tenant, first, 15)
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_an_unacked_open_still_holds_and_another_tenant_is_unaffected(runtime, world):
    """An OPEN that expired without an ack may still have opened the valve; another tenant's
    device of the same id is out of scope (RLS and the tenant predicate)."""
    tenant, _field, device = world
    first = await _publish(runtime, tenant, device, "start", {"duration_sec": 900})
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        await admin.execute(
            "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now() "
            "WHERE tenant_id = $1::uuid AND command_id = $2",
            tenant,
            first,
        )
    finally:
        await admin.close()
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"
    other = str(uuid.uuid4())
    try:
        assert (await _try_open(runtime, other, device)).may_publish
    finally:
        admin = await asyncpg.connect(_ADMIN_DSN)
        try:
            await admin.execute("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", other)
        finally:
            await admin.close()


# ── the hold of a second OPEN: what may still be open ──────────────────────────────────────────
_CTR = itertools.count(1_800_000_000_000_000)
CLAIMS = {"role": "owner"}


async def _admin(sql: str, *args) -> None:
    """Seed or move time as the owner (the restricted role never does this)."""
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        await admin.execute(sql, *args)
    finally:
        await admin.close()


async def _age(tenant: str, command_id: str, seconds: float) -> None:
    """Move every timestamp of one command ``seconds`` into the past."""
    await _admin(
        """UPDATE device_commands_log
              SET sent_at = sent_at - make_interval(secs => $3),
                  queued_at = queued_at - make_interval(secs => $3),
                  published_at = published_at - make_interval(secs => $3),
                  ack_deadline = ack_deadline - make_interval(secs => $3),
                  device_acked_at = device_acked_at - make_interval(secs => $3)
            WHERE tenant_id = $1::uuid AND command_id = $2""",
        tenant,
        command_id,
        float(seconds),
    )


async def _expire(runtime, tenant: str) -> None:
    """The service's own expiry, in its own RLS transaction."""
    async with runtime._pool.acquire() as conn, conn.transaction():
        await runtime._set_tenant(conn, tenant)
        await runtime.expire_overdue_commands(conn, tenant)


async def _ack(runtime, tenant: str, device: str, command_id: str, result: str = "applied"):
    """The device's signed v2 ack, through the service's own handler."""
    cs = runtime.cs
    key = cs.derive_device_key(MASTER, tenant, device)
    ctr = next(_CTR)
    body = {
        "v": cs.PROTOCOL_VERSION,
        "id": command_id,
        "tenant": tenant,
        "device": device,
        "result": result,
        "ctr": ctr,
        "status": "ON",
        "sig": cs.sign_ack(key, tenant, device, command_id, result, ctr),
    }
    return await runtime.handle_device_ack(
        f"sahool/{tenant}/actuator/{device}/ack", json.dumps(body).encode()
    )


async def _state(tenant: str, command_id: str) -> str | None:
    [row] = [r for r in await _rows(tenant) if r["command_id"] == command_id]
    return row["delivery_state"]


async def _queue(runtime, tenant: str, device: str, command: str, payload: dict) -> str:
    """Queue one command and stop there: the publish has not been recorded."""
    queue = await runtime._prepare_publication(
        tenant_id=tenant,
        device_id=device,
        command=command,
        payload=payload,
        command_id=runtime.cd.new_command_id(),
    )
    assert queue.may_publish and queue.recorded, queue
    return queue.command_id


# ── an opening after a CLOSE nobody confirmed (addendum 5) ──
async def _ended(runtime, tenant: str, device: str, *, ago: float = 100) -> str:
    """An acknowledged opening of 60 s that ended ``ago`` seconds ago."""
    cid = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    assert (await _ack(runtime, tenant, device, cid)).accepted
    await _age(tenant, cid, 60 + ago)
    return cid


async def _said_closed(runtime, tenant: str, device: str, said=True, by: str = "manual") -> str:
    """Queue a CLOSE that carries somebody's word for the valve; it is not published."""
    queue = await runtime._prepare_publication(
        tenant_id=tenant,
        device_id=device,
        command="close_valve",
        payload={"valve_seen_closed": said},
        command_id=runtime.cd.new_command_id(),
        triggered_by=by,
    )
    assert queue.may_publish and queue.recorded, queue
    return queue.command_id


async def test_a_manual_opening_waits_for_the_close_before_it_or_for_a_person(
    runtime, world, manual
):
    from fastapi import HTTPException

    tenant, _field, device = world
    await _ended(runtime, tenant, device)
    closed = await manual(tenant, device, "close_valve")

    async def held():
        sent = len(_Broker.published)
        with pytest.raises(HTTPException) as refused:
            await manual(tenant, device, "open_valve", {"duration_sec": 60})
        assert refused.value.status_code == 409
        detail = refused.value.detail
        assert (detail["error"], detail["sent"]) == ("earlier_close_unconfirmed", False)
        assert "valve_seen_closed=true" in detail["message_ar"]
        assert len(_Broker.published) == sent

    await held()
    # A CLOSE is never held; its acknowledgement lets the valve open again.
    again = await manual(tenant, device, "close_valve")
    assert closed["sent"] is again["sent"] is True
    await held()
    assert (await _ack(runtime, tenant, device, again["command_id"])).accepted
    assert (await manual(tenant, device, "open_valve", {"duration_sec": 60}))["sent"] is True


async def test_a_persons_word_is_recorded_with_who_gave_it(runtime, world, manual, monkeypatch):
    tenant, _field, device = world
    await _ended(runtime, tenant, device)
    await manual(tenant, device, "close_valve")
    monkeypatch.setitem(CLAIMS, "sub", "user-7")
    said = {"valve_seen_closed": True, "valve_seen_closed_by": "somebody else"}
    assert (await manual(tenant, device, "close_valve", said))["sent"] is True
    [row] = [r for r in await _rows(tenant) if "seen" in r["payload"]]
    assert json.loads(row["payload"]) == {
        "valve_seen_closed": True,
        "valve_seen_closed_by": "user-7",
    }
    # Nothing of it goes to the device.
    assert "seen" not in _Broker.published[-1][1]
    assert (await manual(tenant, device, "open_valve", {"duration_sec": 60}))["sent"] is True
    # Nobody's name is taken from a request, whatever else it says.
    await manual(tenant, device, "close_valve", {"valve_seen_closed_by": "somebody else"})
    assert (await _rows(tenant))[-1]["payload"] == "{}"


@pytest.mark.parametrize("path", ["rules", "dispatch"])
async def test_a_rule_or_an_approved_plan_does_not_open_after_an_unconfirmed_close(
    runtime, world, dispatch, path
):
    """The rule skips and undoes nothing; the plan's receipt proves that nothing was sent."""
    tenant, field, device = world
    second = "valve-second-" + uuid.uuid4().hex[:8]
    await _admin(
        "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, status) "
        "VALUES ($1, $2::uuid, $1, 'actuator', $3, 'online')",
        second,
        tenant,
        field,
    )
    try:
        await _ended(runtime, tenant, device)
        close = await _publish(runtime, tenant, device, "close_valve", {})
        await _age(tenant, close, 90)
        if path == "rules":
            for target in (second, device):
                rule = await _add_rule(tenant, field, target, "open_valve", {"duration_sec": 90})

        async def attempt():
            if path == "rules":
                return {
                    o["device"]: o
                    for o in await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
                }
            await _seen(tenant, device)
            now = datetime.now(UTC).isoformat()
            item = _item(device, "open_valve", {"duration_sec": 90}, requested_at=now)
            [receipt] = (await dispatch(tenant, item)).receipts
            return receipt

        out = await attempt()
        if path == "rules":
            assert out[second]["sent"] is True
            assert out[device]["sent"] is False
            assert out[device]["rejected"] == "earlier_close_unconfirmed"
            # It does not end by itself, so the log says why, and not at every reading.
            await attempt()
            [why] = [r for r in await _rows(tenant) if r["status"] == "rejected"]
            assert (why["rule_id"], why["command"]) == (rule, "open_valve")
            assert json.loads(why["payload"])["reason"] == "earlier_close_unconfirmed"
        else:
            assert out["receipt_status"] == "failed"
            assert out["receipt_payload"]["reason"] == "earlier_close_unconfirmed"
            assert out["receipt_payload"]["nothing_sent"] is True
        assert "compensation" not in {r["triggered_by"] for r in await _rows(tenant)}
        assert _wire() == (["OPEN"] if path == "rules" else [])

        assert (await _ack(runtime, tenant, device, close)).accepted
        out = await attempt()
        if path == "rules":
            assert out[device]["sent"] is True, "the refusal kept the rule from trying again"
        else:
            assert out["receipt_status"] == "accepted"
    finally:
        await _admin("DELETE FROM iot_devices WHERE device_id = $1", second)


async def test_every_close_but_an_acknowledged_one_holds_the_next_opening(runtime, world):
    """Sent or not, a CLOSE was due. Only the device's own answer says that it ran."""
    tenant, _field, device = world
    opened = await _ended(runtime, tenant, device)

    async def reason():
        [row] = [r for r in await _rows(tenant) if r["command_id"] == opened]
        assert row["delivery_state"] == "device_acked"
        got = await _try_open(runtime, tenant, device)
        if got.may_publish:
            await _admin("DELETE FROM device_commands_log WHERE command_id = $1", got.command_id)
        return got.reason

    assert await reason() is None, "the device's own timer ended it and no CLOSE was due"
    for state, held in (
        ("simulated", None),
        ("queued", "earlier_close_unconfirmed"),
        ("publish_failed", "earlier_close_unconfirmed"),
        ("published", "earlier_close_unconfirmed"),
        ("expired", "earlier_close_unconfirmed"),
        ("device_rejected", "earlier_close_unconfirmed"),
        ("device_acked", None),
    ):
        cid = await _queue(runtime, tenant, device, "stop", {})
        if state not in ("queued", "publish_failed", "simulated", "expired"):
            await runtime.log_command(
                None, device, "stop", {}, "sent", tenant, command_id=cid, delivery_state="published"
            )
        if state in ("publish_failed", "simulated"):
            await runtime.log_command(
                None, device, "stop", {}, "sent", tenant, command_id=cid, delivery_state=state
            )
        elif state == "expired":
            await _age(tenant, cid, 0)
            await _admin(
                "UPDATE device_commands_log SET ack_deadline = now() - interval '1 second' "
                "WHERE command_id = $1",
                cid,
            )
            await _expire(runtime, tenant)
        elif state == "device_rejected":
            assert (await _ack(runtime, tenant, device, cid, "unknown_command")).accepted
        elif state == "device_acked":
            assert (await _ack(runtime, tenant, device, cid)).accepted
        assert await _state(tenant, cid) == state
        assert await reason() == held, state
        await _admin("DELETE FROM device_commands_log WHERE command_id = $1", cid)


async def test_a_close_this_service_refused_was_not_due(runtime, world):
    """A rule left behind on another field names this valve. Its CLOSE never left the service."""
    tenant, _field, device = world
    opened = await _ended(runtime, tenant, device)
    for status in ("rejected", "blocked"):
        await runtime.log_command(None, device, "close_valve", {}, status, tenant)
    got = await _try_open(runtime, tenant, device)
    assert got.may_publish, got
    await _admin("DELETE FROM device_commands_log WHERE command_id = $1", got.command_id)
    # One from before the delivery states that did leave it, or may have, was due.
    for status in ("sent", "failed"):
        await runtime.log_command(None, device, "close_valve", {}, status, tenant)
        got = await _try_open(runtime, tenant, device)
        assert got.reason == "earlier_close_unconfirmed", status
        await _admin(
            "DELETE FROM device_commands_log WHERE tenant_id = $1::uuid AND status = $2"
            " AND delivery_state IS NULL",
            tenant,
            status,
        )
    assert await _state(tenant, opened) == "device_acked"


async def test_another_valves_close_says_nothing_of_this_one(runtime, world):
    tenant, _field, device = world
    await _ended(runtime, tenant, device)
    beside = await _publish(runtime, tenant, device + "-beside", "close_valve", {})
    got = await _try_open(runtime, tenant, device)
    assert got.may_publish, "the CLOSE that was due was another valve's"
    await _admin("DELETE FROM device_commands_log WHERE command_id = $1", got.command_id)
    await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _ack(runtime, tenant, device + "-beside", beside)).accepted
    await _said_closed(runtime, tenant, device + "-beside")
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"


async def test_a_close_from_before_the_opening_was_not_due_for_it(runtime, world):
    tenant, _field, device = world
    early = await _publish(runtime, tenant, device, "close_valve", {})
    await _age(tenant, early, 200)
    await _ended(runtime, tenant, device)
    assert (await _try_open(runtime, tenant, device)).may_publish


@pytest.mark.parametrize("state", ["publish_failed", "device_rejected"])
async def test_an_open_that_did_not_open_hides_no_unconfirmed_close(runtime, world, state):
    """Refused by the broker or the device after the unconfirmed CLOSE: the valve is as it was."""
    tenant, _field, device = world
    await _ended(runtime, tenant, device)
    close = await _publish(runtime, tenant, device, "close_valve", {})
    await _age(tenant, close, 90)
    later = "cmd_later_" + uuid.uuid4().hex
    await _admin(
        """INSERT INTO device_commands_log
             (tenant_id, device_id, command, payload, status, command_id, delivery_state,
              queued_at, ack_deadline, triggered_by, mqtt_topic)
           VALUES ($1::uuid, $2::text, 'open_valve', '{"duration_sec": 60}', 'queued', $3,
                   'queued', now(), now() + interval '1 minute', 'rule',
                   'sahool/actuator/' || $2::text || '/command')""",
        tenant,
        device,
        later,
    )
    failed = state == "publish_failed"
    await runtime.log_command(
        None,
        device,
        "open_valve",
        {"duration_sec": 60},
        "failed" if failed else "sent",
        tenant,
        command_id=later,
        delivery_state=state if failed else "published",
    )
    if not failed:
        assert (await _ack(runtime, tenant, device, later, "unknown_command")).accepted
    assert await _state(tenant, later) == state
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"


async def test_a_close_that_ran_before_the_open_did_confirms_nothing(runtime, world):
    """Sent second, acknowledged first: the OPEN ran after it."""
    tenant, _field, device = world
    opened = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    closed = await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _ack(runtime, tenant, device, closed)).accepted
    assert (await _ack(runtime, tenant, device, opened)).accepted
    for cid in (opened, closed):
        await _age(tenant, cid, 100)
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"


async def test_an_opening_the_service_must_end_holds_before_any_close_has_a_row(
    runtime, world, monkeypatch
):
    """The database was away at the end, or the process: there is no CLOSE on record."""
    tenant, _field, device = world
    monkeypatch.setattr(runtime, "FEATURE_ACTUATOR_END_CLOSE", "true")
    first = await _ended(runtime, tenant, device)
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"
    # Neither time nor switching the feature off closes a valve.
    await _age(tenant, first, 30 * 86400)
    monkeypatch.setattr(runtime, "FEATURE_ACTUATOR_END_CLOSE", None)
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"
    # The same OPEN again is itself, and another tenant's device of this name is another device.
    again = await _try_open(runtime, tenant, device, cid=first)
    assert again.reason == "existing_device_acked", again
    other = str(uuid.uuid4())
    try:
        assert (await _try_open(runtime, other, device)).may_publish
    finally:
        await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", other)


async def test_a_confirmed_close_answers_every_opening_before_it(runtime, world):
    """An opening from before this rule, with a lost CLOSE, followed by one that ended well."""
    tenant, _field, device = world
    await _ended(runtime, tenant, device, ago=900)
    lost = await _publish(runtime, tenant, device, "close_valve", {})
    await _age(tenant, lost, 890)
    await _said_closed(runtime, tenant, device)
    await _ended(runtime, tenant, device, ago=0)
    closed = await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"
    assert (await _ack(runtime, tenant, device, closed)).accepted
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_only_a_persons_word_after_the_end_stands_for_the_answer(runtime, world):
    tenant, _field, device = world
    opened = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    assert (await _ack(runtime, tenant, device, opened)).accepted
    early = await _said_closed(runtime, tenant, device)
    await _age(tenant, opened, 100)
    await _age(tenant, early, 45)  # five seconds before the end

    async def held(why: str):
        got = await _try_open(runtime, tenant, device)
        assert got.reason == "earlier_close_unconfirmed", why

    await held("said while the opening still ran")
    for said in ("true", 1, False, None, {"by": "x"}):
        await _said_closed(runtime, tenant, device, said)
        await held(f"not a yes: {said!r}")
    for by in ("rule", "compensation", "decision_dispatch", "open_end"):
        await _said_closed(runtime, tenant, device, by=by)
        await held(f"not a person: {by}")
    await _said_closed(runtime, tenant, device)
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_a_persons_word_waits_for_the_end_the_device_counts_from(runtime, world):
    """It opened a minute after the publish, so it ended a minute later than the publish says."""
    tenant, _field, device = world
    opened = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    assert (await _ack(runtime, tenant, device, opened)).accepted
    await _age(tenant, opened, 130)
    await _admin(
        "UPDATE device_commands_log SET device_acked_at = now() - interval '70 seconds' "
        "WHERE command_id = $1",
        opened,
    )
    await _age(tenant, await _said_closed(runtime, tenant, device), 20)
    assert (await _try_open(runtime, tenant, device)).reason == "earlier_close_unconfirmed"
    await _said_closed(runtime, tenant, device)
    assert (await _try_open(runtime, tenant, device)).may_publish


# ── finding 1: a queued or lost OPEN ──
async def test_a_queued_open_holds_the_next_open(runtime, world):
    """Between the queue insert and the recorded publish the OPEN may already be on the wire."""
    tenant, _field, device = world
    await _queue(runtime, tenant, device, "open_valve", {"duration_sec": 600})
    refused = await _try_open(runtime, tenant, device)
    assert (refused.may_publish, refused.reason) == (False, "device_already_open"), refused


async def test_concurrent_opens_to_one_device_publish_once(runtime, world):
    """The lock makes check-and-insert one step. Both OPENs are stopped inside their INSERT by an
    uncommitted lock on the rule row they reference, so without the advisory lock each would have
    passed the check before the other's row existed."""
    tenant, field, device = world
    rule = await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})

    async def attempt():
        return await runtime._prepare_publication(
            tenant_id=tenant,
            device_id=device,
            command="open_valve",
            payload={"duration_sec": 60},
            command_id=runtime.cd.new_command_id(),
            rule_id=rule,
        )

    gate = await asyncpg.connect(_ADMIN_DSN)
    watch = await asyncpg.connect(_ADMIN_DSN)
    try:
        hold = gate.transaction()
        await hold.start()
        await gate.execute(
            "SELECT 1 FROM automation_rules WHERE rule_id = $1::uuid FOR UPDATE", rule
        )
        gate_pid = gate.get_server_pid()
        attempts = [asyncio.create_task(attempt()) for _ in range(3)]
        waiting = 0
        for _ in range(300):
            # Every attempt waits behind the gate, directly or through another attempt.
            waiting = await watch.fetchval(
                """WITH RECURSIVE behind(pid) AS (
                       SELECT $1::int
                       UNION
                       SELECT a.pid FROM pg_stat_activity a JOIN behind b
                         ON b.pid = ANY (pg_blocking_pids(a.pid)))
                   SELECT count(*) - 1 FROM behind""",
                gate_pid,
            )
            if waiting == 3:
                break
            await asyncio.sleep(0.01)
        assert waiting == 3, f"the three OPENs did not overlap ({waiting} waiting)"
        # A CLOSE takes no lock and waits for none of them (the pool is full, so as another
        # service instance would: on its own pool).
        other = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=1)
        full, runtime._pool = runtime._pool, other
        try:
            close = await asyncio.wait_for(
                runtime._prepare_publication(
                    tenant_id=tenant,
                    device_id=device,
                    command="close_valve",
                    payload={},
                    command_id=runtime.cd.new_command_id(),
                ),
                timeout=2,
            )
        finally:
            runtime._pool = full
            await other.close()
        assert close.may_publish and close.recorded, close
        await hold.rollback()
        results = await asyncio.gather(*attempts)
    finally:
        await gate.close()
        await watch.close()
    assert sorted(r.reason or "" for r in results) == [
        "",
        "device_already_open",
        "device_already_open",
    ], results
    assert [r["command"] for r in await _rows(tenant)].count("open_valve") == 1


async def test_an_open_whose_outcome_was_never_recorded_holds_through_expiry(runtime, world):
    """The broker took it and the log write failed: queued -> expired, with no published_at. It
    holds for the publish window plus its duration, and no longer."""
    tenant, _field, device = world
    lost = await _queue(runtime, tenant, device, "open_valve", {"duration_sec": 300})
    window = runtime.OPEN_PUBLISH_WINDOW_SEC
    await _age(tenant, lost, window + 295)
    await _expire(runtime, tenant)
    assert await _state(tenant, lost) == "expired"
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"
    await _age(tenant, lost, 10)
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_an_open_known_not_published_releases_at_once(runtime, world, monkeypatch):
    """The broker refused the connection: nothing was handed over, so a retry is allowed."""
    tenant, field, device = world

    class _Refused(_Broker):
        async def __aenter__(self):
            raise ConnectionRefusedError("broker down")

    monkeypatch.setattr(runtime, "MQTTClient", _Refused)
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 600})
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert (out[0]["sent"], out[0]["reason"]) == (False, "publish_failed"), out
    assert [r["delivery_state"] for r in await _rows(tenant)] == ["publish_failed"]
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_an_open_lost_during_the_publish_is_not_recorded_as_failed(
    runtime, world, monkeypatch
):
    """The message was handed to the broker and its confirmation never came: the valve may open.
    The row stays queued (it expires as publication_unconfirmed) and holds the next OPEN."""
    tenant, field, device = world

    class _NoPuback(_Broker):
        async def publish(self, topic, message, qos=0):
            await super().publish(topic, message, qos)
            raise TimeoutError("no PUBACK")

    monkeypatch.setattr(runtime, "MQTTClient", _NoPuback)
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 600})
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert (out[0]["sent"], out[0]["reason"]) == (False, "publish_outcome_unknown"), out
    assert len(_Broker.published) == 1
    assert [r["delivery_state"] for r in await _rows(tenant)] == ["queued"]
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


async def test_only_states_that_prove_no_opening_release_the_hold(runtime, world):
    tenant, _field, device = world
    for state in ("publish_failed", "simulated"):
        cid = await _queue(runtime, tenant, device, "open_valve", {"duration_sec": 900})
        await runtime.log_command(
            None,
            device,
            "open_valve",
            {"duration_sec": 900},
            "failed" if state == "publish_failed" else "sent",
            tenant,
            command_id=cid,
            delivery_state=state,
        )
        assert await _state(tenant, cid) == state
    # The device said it does not know the command: it did not open.
    refused = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 900})
    assert (await _ack(runtime, tenant, device, refused, "unknown_command")).accepted
    # Rows of commands that were never sent (untracked) hold nothing either.
    await runtime.log_command(None, device, "open_valve", {"duration_sec": 900}, "blocked", tenant)
    opened = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 900})
    assert (await _ack(runtime, tenant, device, opened)).accepted
    assert await _state(tenant, opened) == "device_acked"
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


async def test_the_hold_never_exceeds_the_device_ceiling(runtime, world):
    """M16: a stored duration above the ceiling, or none, counts as the ceiling (1800 s)."""
    tenant, _field, device = world
    for payload in ({"duration_sec": 7200}, {}, {"duration_sec": 0}, {"duration_sec": "x"}):
        cid = "cmd_legacy_" + uuid.uuid4().hex
        await _admin(
            """INSERT INTO device_commands_log
                 (tenant_id, device_id, command, payload, status, command_id, delivery_state,
                  sent_at, queued_at, published_at, ack_deadline)
               VALUES ($1::uuid, $2, 'open_valve', $3::jsonb, 'sent', $4, 'published',
                       now() - interval '1790 seconds', now() - interval '1790 seconds',
                       now() - interval '1790 seconds', now())""",
            tenant,
            device,
            json.dumps(payload),
            cid,
        )
        assert (await _try_open(runtime, tenant, device)).reason == "device_already_open", payload
        await _age(tenant, cid, 20)
        allowed = await _try_open(runtime, tenant, device)
        assert allowed.may_publish, (payload, allowed)
        await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", tenant)


async def test_the_hold_counts_from_the_latest_moment_on_record(runtime, world):
    """Neither a late ack nor a service clock running behind ends the hold early."""
    tenant, _field, device = world
    late = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    await _age(tenant, late, 100)  # published 100 s ago; the device applied and acked it now
    await _admin(
        "UPDATE device_commands_log SET ack_deadline = now() + interval '1 minute' "
        "WHERE tenant_id = $1::uuid AND command_id = $2",
        tenant,
        late,
    )
    assert (await _ack(runtime, tenant, device, late)).accepted
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"
    await _age(tenant, late, 65)
    behind = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    # `sent_at` is the database's clock, `published_at` the service's: here two minutes behind.
    await _admin(
        "UPDATE device_commands_log SET published_at = sent_at - interval '2 minutes' "
        "WHERE tenant_id = $1::uuid AND command_id = $2",
        tenant,
        behind,
    )
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


async def test_an_untracked_open_marked_sent_holds(runtime, world):
    """A row from before delivery states: it says the command was sent, so it may have opened."""
    tenant, _field, device = world
    await runtime.log_command(None, device, "open_valve", {"duration_sec": 900}, "sent", tenant)
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


@pytest.mark.parametrize("path", ["rules", "manual", "dispatch", "compensation"])
async def test_every_path_drops_an_open_past_its_publish_window(
    runtime, world, manual, dispatch, monkeypatch, path
):
    """The service stalled between the queue and the broker for longer than the window. An OPEN
    sent now would outlive the hold computed for it, so it is not sent, on any path."""
    tenant, field, device = world
    await _seen(tenant, device)
    real = runtime._prepare_publication

    async def stalled(**kw):
        queue = await real(**kw)
        if queue is None:  # Existing-only lookup found no queue row.
            return None
        return queue._replace(publish_by=queue.publish_by - runtime.OPEN_PUBLISH_WINDOW_SEC - 1)

    monkeypatch.setattr(runtime, "_prepare_publication", stalled)
    opening = {"duration_sec": 60}
    if path == "rules":
        await _add_rule(tenant, field, device, "open_valve", opening)
        await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    elif path == "manual":
        await manual(tenant, device, "open_valve", opening)
    elif path == "dispatch":
        await dispatch(tenant, _item(device, "open_valve", opening))
    else:
        closed = {"device": device, "command": "close_valve", "payload": opening}
        await runtime._compensate([closed], tenant, "valve-b", "open_valve", field_id=field)
    assert _Broker.published == []
    assert [(r["command"], r["delivery_state"]) for r in await _rows(tenant)] == [
        ("open_valve", "publish_failed")
    ]


@pytest.mark.parametrize("stalls_at", ["_validate_dispatch_device", "_overtaking_close"])
async def test_an_open_claimed_too_long_ago_is_not_sent(
    runtime, world, dispatch, monkeypatch, stalls_at
):
    """The process froze between the claim and the broker (ADR-0058 §10): another actuator may have
    refused the request since and its water may be back in the share."""
    tenant, _field, device = world
    await _seen(tenant, device)
    real = getattr(runtime, stalls_at)

    async def stalled(*args, **kw):
        answer = await real(*args, **kw)
        await asyncio.sleep(0.6)
        return answer

    monkeypatch.setattr(runtime, stalls_at, stalled)
    monkeypatch.setattr(runtime, "OPEN_CLAIM_MAX_AGE_SEC", 0.5)
    monkeypatch.setattr(runtime, "FEATURE_ACTUATOR_END_CLOSE", "true")
    [receipt] = (await dispatch(tenant, _item(device, "open", {"duration_sec": 60}))).receipts
    assert _Broker.published == [] and receipt["receipt_status"] == "failed"
    said, rows = receipt["receipt_payload"], await _rows(tenant)
    if stalls_at == "_validate_dispatch_device":
        assert (said["reason"], said["nothing_sent"], rows) == ("claim_too_old", True, [])
    else:  # its row was there before: the row, not the receipt, says that nothing was sent
        assert [r["delivery_state"] for r in rows] == ["publish_failed"]
        assert "nothing_sent" not in said
    assert not runtime._checks_owed and not runtime._openings  # nothing to close, now or at its end

    closed = await dispatch(tenant, _item(device, "close", {}))  # a CLOSE has no such limit
    assert _wire() == ["CLOSE"] and closed.receipts[0]["receipt_status"] == "accepted"


@pytest.mark.parametrize("already_sent", [False, True])
async def test_a_water_refusal_never_denies_what_another_worker_already_sent(
    runtime, world, dispatch, monkeypatch, already_sent
):
    """The refusal returns the well's water, so it must not call an opening unsent that a second
    worker handed to the broker while this one was still asking about the water."""
    tenant, _field, device = world
    await _seen(tenant, device)
    item = _item(device, "open", {"duration_sec": 60})
    await dispatch(tenant, item)
    assert _wire() == ["OPEN"]
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        [row] = await admin.fetch(
            "DELETE FROM device_commands_log WHERE tenant_id = $1::uuid RETURNING *", tenant
        )
        assert row["delivery_state"] == "published"
        row = dict(row) | {"ack_deadline": row["published_at"]}  # and the device never answered
        _Broker.published.clear()

        async def refused(*_args, **_kw):
            if already_sent:
                names = list(row)
                await admin.execute(
                    f"INSERT INTO device_commands_log ({', '.join(names)})"
                    f" VALUES ({', '.join(f'${n}' for n in range(1, len(names) + 1))})",
                    *row.values(),
                )
            return "water_salinity_gate_blocked"

        monkeypatch.setattr(runtime, "_water_preopen_blocker", refused)
        [receipt] = (await dispatch(tenant, item)).receipts
    finally:
        await admin.close()
    said = receipt["receipt_payload"]
    assert _Broker.published == [] and receipt["receipt_status"] == "failed"
    if already_sent:
        assert "nothing_sent" not in said and said["reason"] == "existing_expired"
    else:
        assert said["nothing_sent"] is True
        assert said["device_validation"] == "water_salinity_gate_blocked"


async def test_an_open_claimed_in_time_is_sent(runtime, world, dispatch, monkeypatch):
    tenant, _field, device = world
    await _seen(tenant, device)
    monkeypatch.setattr(runtime, "OPEN_CLAIM_MAX_AGE_SEC", 10.0)
    await dispatch(tenant, _item(device, "open", {"duration_sec": 60}))
    assert _wire() == ["OPEN"]


async def test_dispatch_says_so_when_the_outcome_of_an_open_is_unknown(
    runtime, world, dispatch, monkeypatch
):
    tenant, _field, device = world
    await _seen(tenant, device)

    class _NoPuback(_Broker):
        async def publish(self, topic, message, qos=0):
            await super().publish(topic, message, qos)
            raise TimeoutError("no PUBACK")

    monkeypatch.setattr(runtime, "MQTTClient", _NoPuback)
    [receipt] = (await dispatch(tenant, _item(device, "open", {"duration_sec": 60}))).receipts
    assert receipt["receipt_status"] == "failed"
    assert receipt["receipt_payload"]["reason"] == "publish_outcome_unknown"
    assert receipt["receipt_payload"]["published"] is False
    assert [r["delivery_state"] for r in await _rows(tenant)] == ["queued"]


# ── finding 2: one canonical form ──
@pytest.mark.parametrize("raw", ["open_valve\t", "open\u00a0", "\u2003OPEN\n", " Open_Valve "])
async def test_a_padded_open_neither_escapes_nor_bypasses_the_hold(runtime, world, raw):
    tenant, _field, device = world
    await _publish(runtime, tenant, device, raw, {"duration_sec": 600})
    [row] = await _rows(tenant)
    assert row["command"] in {"open", "open_valve"}, row
    assert row["delivery_state"] == "published", "the outcome did not find its own row"
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


@pytest.mark.parametrize("raw", ["open_valve\t", "open\u00a0", "\u2003OPEN\n"])
async def test_a_row_stored_unnormalised_still_holds(runtime, world, raw):
    tenant, _field, device = world
    await _admin(
        """INSERT INTO device_commands_log
             (tenant_id, device_id, command, payload, status, command_id, delivery_state,
              queued_at, published_at, ack_deadline, triggered_by, mqtt_topic)
           VALUES ($1::uuid, $2, $3, '{"duration_sec": 600}', 'sent', 'cmd_raw', 'published',
                   now(), now(), now() + interval '1 hour', 'rule',
                   'sahool/actuator/' || $2 || '/command')""",
        tenant,
        device,
        raw,
    )
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"
    # The same command, republished under its id, is still recognised as itself (and only it:
    # `open` and `open_valve` are two commands under one id).
    again = await _try_open(runtime, tenant, device, seconds=600, cid="cmd_raw")
    expected = "existing_published" if raw == "open_valve\t" else "command_id_conflict"
    assert again.reason == expected, again


@pytest.fixture
def manual(runtime, monkeypatch):
    """The manual route on the real registry, queue and log (roles and tokens as in production)."""
    monkeypatch.setattr(runtime, "FEATURE_MANUAL_ACTUATOR_COMMANDS", "true")
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    monkeypatch.setattr(runtime, "_revocation_client", lambda: None)
    route = importlib.import_module("routers.commands")

    async def send(tenant: str, device: str, command: str, payload: dict | None = None):
        req = runtime.CommandRequest(device_id=device, command=command, payload=payload or {})
        return await route.send_command(req, claims={**CLAIMS, "tenant_id": tenant})

    return send


async def test_the_manual_route_works_as_the_restricted_role(runtime, world, manual):
    """``iot_devices`` is FORCE RLS: an ownership read with no tenant context sees no device, so
    every manual command, a CLOSE included, answered 404 and forgot the cached device."""
    from fastapi import HTTPException

    tenant, _field, device = world
    opened = await manual(tenant, device, "open_valve\t", {"duration_sec": 600})
    assert opened["sent"] is True and opened["command"] == "open_valve", opened
    with pytest.raises(HTTPException) as second:
        await manual(tenant, device, "open\u00a0", {"duration_sec": 900})
    assert (second.value.status_code, second.value.detail["error"]) == (409, "device_already_open")
    closed = await manual(tenant, device, "close_valve\u00a0")
    assert closed["sent"] is True
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["OPEN", "CLOSE"]
    assert [r["command"] for r in await _rows(tenant)] == ["open_valve", "close_valve"]
    with pytest.raises(HTTPException) as foreign:
        await manual(str(uuid.uuid4()), device, "close_valve")
    assert foreign.value.status_code == 404


# ── finding 3: which CLOSE ends the hold ──
async def _opened(runtime, tenant: str, device: str) -> None:
    await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 900})


async def test_only_a_close_the_device_applied_releases_the_hold(runtime, world):
    """M13: broker acceptance is not the device. A CLOSE that is queued, published without an
    ack, expired, refused by the device, failed or simulated leaves the valve possibly open."""
    tenant, _field, device = world
    await _opened(runtime, tenant, device)

    async def still_held(why: str):
        assert (await _try_open(runtime, tenant, device)).reason == "device_already_open", why

    queued = await _queue(runtime, tenant, device, "close_valve", {})
    await still_held("queued CLOSE")
    for state in ("publish_failed", "simulated"):
        cid = await _queue(runtime, tenant, device, "close_valve", {})
        await runtime.log_command(
            None, device, "close_valve", {}, "sent", tenant, command_id=cid, delivery_state=state
        )
        assert await _state(tenant, cid) == state
        await still_held(f"{state} CLOSE")
    published = await _publish(runtime, tenant, device, "close_valve", {})
    await still_held("CLOSE without an ack")
    # `rejected` (a replay or an expired command) settles nothing.
    assert not (await _ack(runtime, tenant, device, published, "rejected")).accepted
    await still_held("CLOSE refused as a replay")
    refused = await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _ack(runtime, tenant, device, refused, "unknown_command")).accepted
    assert await _state(tenant, refused) == "device_rejected"
    await still_held("CLOSE the device rejected")
    await _admin(
        "UPDATE device_commands_log SET ack_deadline = now() - interval '1 second' "
        "WHERE tenant_id = $1::uuid AND command_id = ANY ($2::text[])",
        tenant,
        [queued, published],
    )
    await _expire(runtime, tenant)
    assert await _state(tenant, published) == "expired"
    await still_held("CLOSE that expired without an ack")
    applied = await _publish(runtime, tenant, device, "stop", {})
    assert (await _ack(runtime, tenant, device, applied)).accepted
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_a_close_from_before_the_open_does_not_release_it(runtime, world):
    tenant, _field, device = world
    early = await _publish(runtime, tenant, device, "close_valve", {})
    await _opened(runtime, tenant, device)
    # Its ack arrives after the OPEN was published: it still closed nothing that came later.
    assert (await _ack(runtime, tenant, device, early)).accepted
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


async def test_a_close_sent_while_the_open_may_still_be_unpublished_does_not_release_it(
    runtime, world
):
    """The OPEN's publish was never recorded: it can still reach the wire until the publish window
    ends, so a CLOSE applied before that proves nothing about it."""
    tenant, _field, device = world
    lost = await _queue(runtime, tenant, device, "open_valve", {"duration_sec": 900})
    close = await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _ack(runtime, tenant, device, close)).accepted
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"
    await _age(tenant, lost, runtime.OPEN_PUBLISH_WINDOW_SEC + 5)
    assert (await _try_open(runtime, tenant, device)).may_publish


# ── the close path when the registry cannot be read ──
@pytest.fixture
async def unreachable():
    """A real pool with no server behind it: every loan fails at the socket."""
    pool = await asyncpg.create_pool(
        "postgresql://nobody:nothing@127.0.0.1:1/none", min_size=0, max_size=1, timeout=2
    )
    yield pool
    pool.terminate()


@pytest.fixture
async def exhausted():
    """A real pool whose only connection is on loan: the next loan never returns."""
    pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=1)
    async with pool.acquire():
        yield pool
    await pool.close()


class _Line:
    """A TCP line to the real PostgreSQL that can go silent: every socket stays open and nothing
    passes, in either direction. New connections are accepted and get no answer."""

    def __init__(self) -> None:
        self.silent, self.opened, self._flow, self._tasks = False, 0, asyncio.Event(), set()
        self._flow.set()

    async def __aenter__(self) -> _Line:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_exc) -> None:
        self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def dsn(self) -> str:
        url = urlsplit(_APP_DSN)
        port = self._server.sockets[0].getsockname()[1]
        return url._replace(netloc=f"{url.username}:{url.password}@127.0.0.1:{port}").geturl()

    def silence(self) -> None:
        self.silent = True
        self._flow.clear()

    def heal(self) -> None:
        self.silent = False
        self._flow.set()

    async def _serve(self, reader, writer) -> None:
        self.opened += 1
        self._tasks.add(asyncio.current_task())
        url = urlsplit(_APP_DSN)
        up_reader, up_writer = await asyncio.open_connection(url.hostname, url.port or 5432)

        async def pump(source, sink) -> None:
            try:
                while data := await source.read(65536):
                    await self._flow.wait()
                    sink.write(data)
                    await sink.drain()
            except OSError:
                pass
            finally:
                sink.close()

        await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))


@pytest.fixture
async def line():
    async with _Line() as line:
        yield line


def _lent(pool) -> int:
    return sum(holder._in_use is not None for holder in pool._holders)


def _logged_by_asyncpg(error: str) -> bool:
    """A connect given up during its handshake leaves a future with "unexpected connection_lost()
    call": its socket is closed by then and no task remains. And a return to the pool whose caller
    gave up runs on in a task of its own; when the service cuts its connection, nobody is left to
    read the error. Its place in the pool is free by then, which ``silenced`` checks itself.
    """
    return "unexpected connection_lost() call" in error or (
        "coro=<PoolConnectionHolder.release() done" in error
        and "exception=ConnectionDoesNotExistError(" in error
    )


@pytest.fixture
async def silenced(runtime, line, monkeypatch):
    """``await silenced(kind)``: the runtime's own pool behind a line that has just gone silent.

    ``established``: its connections are open and idle. ``new``: it has none left, so each loan
    connects. At the end no place of the pool may still be lent. Loop errors ("exception was
    never retrieved") are collected and must be none, but for two asyncpg logs itself
    (``_logged_by_asyncpg``).
    """
    loop, errors = asyncio.get_running_loop(), []
    loop.set_exception_handler(lambda _loop, context: errors.append(str(context)))
    pools = []

    async def start(kind: str = "established", size: int = 3):
        pool = await asyncpg.create_pool(line.dsn, min_size=size, max_size=size)
        pools.append(pool)
        if kind == "new":
            await pool.expire_connections()
            for holder in [await pool.acquire() for _ in range(size)]:
                await pool.release(holder)
            for holder in pool._holders:
                if holder._con is not None:
                    holder._con.terminate()
            await asyncio.sleep(0.05)
        monkeypatch.setattr(runtime, "_pool", pool)
        monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", STEP)
        line.silence()
        return pool

    yield start
    await asyncio.sleep(0.05)
    lent = [_lent(pool) for pool in pools]  # before terminate(), which would end them
    for pool in pools:
        pool.terminate()
    gc.collect()
    await asyncio.sleep(0)
    loop.set_exception_handler(None)
    assert lent == [0] * len(pools), "a loan was never returned"
    assert [e for e in errors if not _logged_by_asyncpg(e)] == []


#: The bound of one database step in the tests below (5 s in the service).
STEP = 0.4


def _service_tasks() -> int:
    """The running tasks, without the ones that carry the test's own line."""
    return sum("_Line." not in task.get_coro().__qualname__ for task in asyncio.all_tasks())


def _wire() -> list[str]:
    return [json.loads(raw)["cmd"] for _topic, raw in _Broker.published]


async def _until_sent(work, command: str = "CLOSE") -> tuple[asyncio.Task, float]:
    """Start ``work`` and return once ``command`` is on the broker, with the time it took."""
    clock = asyncio.get_running_loop().time
    start, task = clock(), asyncio.ensure_future(work)
    while command not in _wire() and not task.done() and clock() - start < 40 * STEP:
        await asyncio.sleep(0.01)
    return task, clock() - start


async def _usable(pool, size: int) -> None:
    """Every slot of the pool lends a working connection again."""
    async with asyncio.timeout(10):
        loans = [await pool.acquire() for _ in range(size)]
        assert [await conn.fetchval("SELECT 1") for conn in loans] == [1] * size
        for conn in loans:
            await pool.release(conn)


CLOSE_OK = (True, "ok_close:device_registry_error")


async def _seen(tenant: str, device: str, **columns) -> None:
    """The registry says: online and reporting now, then ``columns``."""
    await _admin(
        "UPDATE iot_devices SET status = 'online', last_seen_at = now() WHERE device_id = $1",
        device,
    )
    for column, value in columns.items():
        await _admin(f"UPDATE iot_devices SET {column} = $2 WHERE device_id = $1", device, value)


@pytest.mark.parametrize(
    ("columns", "reason"),
    [
        ({"status": "offline"}, "device_not_online"),
        ({"last_seen_at": None}, "device_last_seen_missing"),
        ({"last_seen_at": datetime(2026, 1, 1, tzinfo=UTC)}, "device_telemetry_stale"),
    ],
)
async def test_dispatch_close_is_not_held_for_liveness(runtime, world, columns, reason):
    tenant, field, device = world
    await _seen(tenant, device, **columns)
    assert await runtime._validate_dispatch_device(tenant, device, None, "close_valve") == (
        True,
        f"ok_close:{reason}",
        field,
    )
    ok, got, _f = await runtime._validate_dispatch_device(tenant, device, None, "open_valve")
    assert (ok, got) == (False, reason)


async def test_dispatch_close_needs_this_tenants_actuator_in_this_field(runtime, world):
    """M10: identity is not liveness. An unknown device, another tenant's, one that is not an
    actuator, or one in another field is refused a CLOSE too."""
    tenant, field, device = world
    await _seen(tenant, device)

    async def verdict(who, what, where=None):
        return (await runtime._validate_dispatch_device(who, what, where, "close_valve"))[:2]

    assert await verdict(tenant, device, field) == (True, "ok")
    assert await verdict(tenant, "valve-unknown") == (False, "device_not_found")
    assert await verdict(str(uuid.uuid4()), device) == (False, "device_not_found")
    assert await verdict(tenant, device, "fld_other") == (False, "device_field_mismatch")
    await _seen(tenant, device, type="water_meter")
    assert await verdict(tenant, device, field) == (False, "device_not_actuator")


async def test_dispatch_close_uses_the_last_registry_read_when_it_is_down(
    runtime, world, unreachable, monkeypatch
):
    tenant, field, device = world
    await _seen(tenant, device)
    live = runtime._pool

    async def verdict(who, what, where=None, command="close_valve"):
        return (await runtime._validate_dispatch_device(who, what, where, command))[:2]

    assert await verdict(tenant, device, command="open_valve") == (True, "ok")
    monkeypatch.setattr(runtime, "_pool", unreachable)
    refused = (False, "device_registry_error")
    assert await verdict(tenant, device) == CLOSE_OK
    assert await verdict(tenant, device, field) == CLOSE_OK
    assert await verdict(tenant, device, command="open_valve") == refused
    assert await verdict(str(uuid.uuid4()), device) == refused, "another tenant's cached device"
    assert await verdict(tenant, "valve-never-read") == refused
    # M6: the command names a field; the device was last read in another one.
    assert await verdict(tenant, device, "fld_other") == refused
    # M5: the last read says it is not an actuator.
    monkeypatch.setattr(runtime, "_pool", live)
    await _seen(tenant, device, type="water_meter")
    assert await verdict(tenant, device) == (False, "device_not_actuator")
    monkeypatch.setattr(runtime, "_pool", unreachable)
    assert await verdict(tenant, device) == refused


async def test_an_exhausted_pool_does_not_hold_a_close_on_any_path(
    runtime, world, exhausted, monkeypatch
):
    """Every loan is out: the registry read gives up in bounded time and the last read answers."""
    tenant, field, device = world
    await _seen(tenant, device)
    await runtime._registry_device(tenant, device)
    monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(runtime, "_pool", exhausted)
    async with asyncio.timeout(3):
        dispatched = await runtime._validate_dispatch_device(tenant, device, field, "close_valve")
        by_rule = await runtime._resolve_rule_valve(tenant, device, field, "close_valve")
        opening = await runtime._resolve_rule_valve(tenant, device, field, "open_valve")
    assert dispatched == (*CLOSE_OK, field)
    assert by_rule == (field, CLOSE_OK[1])
    assert opening == (None, "device_registry_error")


async def test_a_device_that_changed_tenant_brings_no_type_from_its_former_owner(
    runtime, world, manual, unreachable, monkeypatch
):
    """M20: the manual ownership read does not read the type. After the device moves to another
    tenant, the type read for the former owner is not carried into the new owner's entry."""
    tenant, _field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    new_owner = str(uuid.uuid4())
    await _seen(new_owner, device, tenant_id=uuid.UUID(new_owner), field_id=None)
    claims = {**CLAIMS, "tenant_id": new_owner}
    assert await runtime._authorize_device_control(claims, device, command="close_valve") is None
    monkeypatch.setattr(runtime, "_pool", unreachable)
    for owner in (new_owner, tenant):
        verdict = await runtime._validate_dispatch_device(owner, device, None, "close_valve")
        assert verdict[:2] == (False, "device_registry_error"), owner


async def _named_by(runtime, manual, stranger: str, device: str, path: str) -> None:
    """Another tenant names the device in a request of its own, on one of the paths that read it."""
    if path == "manual":
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as refused:
            await manual(stranger, device, "close_valve")
        assert refused.value.status_code == 404
    elif path == "telemetry":
        topic, body = f"sahool/{stranger}/f1/telemetry/soil_moisture", {"device_id": device}
        assert (
            await runtime._handle_telemetry_message(topic, json.dumps({**body, "value": 1})) is None
        )
    elif path == "dispatch":
        answer = await runtime._validate_dispatch_device(stranger, device, None, "close_valve")
        assert answer[:2] == (False, "device_not_found")
    else:
        answer = await runtime._resolve_rule_valve(stranger, device, "f1", "close_valve")
        assert answer == (None, "device_not_found")


@pytest.mark.parametrize("protocol", ["v2", "v1"])
@pytest.mark.parametrize("path", ["manual", "telemetry", "dispatch", "rules"])
async def test_another_tenants_request_takes_nothing_from_the_owner_and_learns_nothing(
    runtime, world, manual, silenced, monkeypatch, path, protocol
):
    """Row-level security shows the stranger no row. That says nothing about the owner: with the
    database silent and a kill switch engaged, the owner's CLOSE still goes out."""
    from fastapi import HTTPException

    tenant, field, device = world
    stranger = str(uuid.uuid4())
    if protocol == "v1":
        monkeypatch.setenv("ACTUATOR_LEGACY_V1_DEVICES", f"{tenant}:{device}")
        monkeypatch.setenv("CMD_HMAC_SECRET", "s" * 32)
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    known = dict(runtime._device_cache)
    await _named_by(runtime, manual, stranger, device, path)
    await _halt(tenant)
    await silenced()
    answers = []
    for named in (device, "valve-that-never-was"):
        with pytest.raises(HTTPException) as refused:
            await manual(stranger, named, "close_valve")
        answers.append((refused.value.status_code, refused.value.detail))
    assert answers[0] == answers[1] and answers[0][0] == 503, "the two must not be told apart"
    assert _Broker.published == []
    assert (await manual(tenant, device, "close_valve"))["sent"] is True
    [(_topic, raw)] = _Broker.published
    assert json.loads(raw)["cmd"] == "CLOSE" and (json.loads(raw).get("v") == 2) is (
        protocol == "v2"
    )
    assert (await runtime._validate_dispatch_device(tenant, device, field, "close_valve"))[:2] == (
        CLOSE_OK
    )
    assert runtime._device_cache == known


async def test_a_repeated_close_finds_its_field_after_another_tenants_request(
    runtime, world, manual, unreachable, monkeypatch
):
    """The CLOSE after an overtaken OPEN or a kill switch, for a caller that knew no field."""
    tenant, field, device = world
    await runtime._registry_device(tenant, device)
    await _named_by(runtime, manual, str(uuid.uuid4()), device, "manual")
    monkeypatch.setattr(runtime, "_pool", unreachable)
    await runtime._close_again(tenant, device, time.time_ns() // 1000)
    assert [json.loads(raw)["field"] for _topic, raw in _Broker.published] == [field]


@pytest.mark.parametrize("reader", ["new owner", "former owner"])
async def test_a_former_owner_cannot_close_a_moved_device_once_it_was_read(
    runtime, world, manual, unreachable, monkeypatch, reader
):
    from fastapi import HTTPException

    tenant, _field, device = world
    await _seen(tenant, device)
    await runtime._registry_device(tenant, device)
    new_owner = str(uuid.uuid4())
    await _seen(new_owner, device, tenant_id=uuid.UUID(new_owner), field_id=None)
    who = new_owner if reader == "new owner" else tenant
    assert bool(await runtime._registry_device(who, device)) is (reader == "new owner")
    monkeypatch.setattr(runtime, "_pool", unreachable)
    with pytest.raises(HTTPException) as refused:
        await manual(tenant, device, "close_valve")
    assert refused.value.status_code == 503 and _Broker.published == []


async def test_an_owner_whose_device_was_removed_cannot_close_it_from_memory(
    runtime, world, unreachable, monkeypatch
):
    tenant, _field, device = world
    await runtime._registry_device(tenant, device)
    await _admin("DELETE FROM iot_devices WHERE device_id = $1", device)
    assert await runtime._registry_device(tenant, device) is None
    assert device not in runtime._device_cache


async def test_ids_nobody_registered_take_no_room_in_the_memory(runtime, world, monkeypatch):
    tenant, _field, device = world
    monkeypatch.setattr(runtime, "_DEVICE_CACHE_MAX", 2)
    await runtime._registry_device(tenant, device)
    for who in (str(uuid.uuid4()), tenant):
        for _ in range(5):
            assert await runtime._registry_device(who, "valve-" + uuid.uuid4().hex) is None
    assert list(runtime._device_cache) == [device]


async def test_a_tenant_with_many_devices_pushes_out_its_own(runtime, monkeypatch):
    """Registered ones do take room. The tenant that holds the most makes it, oldest read first."""
    monkeypatch.setattr(runtime, "_DEVICE_CACHE_MAX", 6)

    def read(tenant: str, device: str) -> None:
        runtime._remember_device(
            tenant, device, {"tenant_id": tenant, "type": "actuator", "field_id": "f"}
        )

    for name in ("a1", "a2"):
        read("a", name)
    for number in range(20):
        read("b", f"b{number}")
        if number == 10:
            read("b", "b7")  # read again: not the oldest any more
    assert list(runtime._device_cache) == ["a1", "a2", "b16", "b17", "b18", "b19"]
    read("c", "c1")
    assert list(runtime._device_cache) == ["a1", "a2", "b17", "b18", "b19", "c1"]
    read("b", "b17")
    read("b", "b20")
    assert list(runtime._device_cache) == ["a1", "a2", "b19", "c1", "b17", "b20"]
    # Another tenant's row, which only a role that bypasses row-level security would show.
    runtime._remember_device("c", "a1", {"tenant_id": "a", "type": "actuator", "field_id": "x"})
    assert runtime._cached_close_target("a1", "a")["field_id"] == "f"
    # Two that hold the same: the one that reads gives up its own.
    runtime._device_cache.clear()
    for name in ("a1", "a2", "a3", "b1", "b2", "b3", "b4"):
        read(name[0], name)
    assert list(runtime._device_cache) == ["a1", "a2", "a3", "b2", "b3", "b4"]


async def test_a_manual_read_keeps_the_type_the_same_owner_was_read_with(
    runtime, world, manual, unreachable, monkeypatch
):
    tenant, field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    claims = {**CLAIMS, "tenant_id": tenant}
    assert await runtime._authorize_device_control(claims, device, command="close_valve") == field
    monkeypatch.setattr(runtime, "_pool", unreachable)
    verdict = await runtime._validate_dispatch_device(tenant, device, None, "close_valve")
    assert verdict[:2] == CLOSE_OK


@pytest.mark.parametrize("broken", ["unreachable", "exhausted"])
async def test_manual_close_is_sent_when_the_registry_cannot_be_read(
    runtime, world, manual, monkeypatch, unreachable, exhausted, broken
):
    """Unreachable, or a pool with nothing left to lend: a CLOSE to a device this tenant owned at
    the last read goes out within bounded time; an OPEN, or another tenant's CLOSE, does not."""
    from fastapi import HTTPException

    tenant, field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(
        runtime, "_pool", {"unreachable": unreachable, "exhausted": exhausted}[broken]
    )
    out = await asyncio.wait_for(manual(tenant, device, "close_valve"), timeout=8)
    assert out["sent"] is True and out["command_id"].startswith("safestop_v1_"), out
    [(_topic, raw)] = _Broker.published
    body = json.loads(raw)
    assert (body["cmd"], body["field"]) == ("CLOSE", field)
    for who, command, payload in (
        (tenant, "open_valve", {"duration_sec": 60}),
        (str(uuid.uuid4()), "close_valve", {}),
    ):
        with pytest.raises(HTTPException) as refused:
            await manual(who, device, command, payload)
        assert refused.value.status_code == 503
    assert len(_Broker.published) == 1


async def test_the_switch_seams_borrow_no_connection_for_a_close(
    runtime, exhausted, unreachable, monkeypatch
):
    """M4: an exhausted pool cannot hold a CLOSE; a failed loan holds an OPEN (fail closed)."""
    route = importlib.import_module("routers.commands")
    tenant = str(uuid.uuid4())
    for seam in (runtime._consult_killswitch, route._consult_killswitch):
        monkeypatch.setattr(runtime, "_pool", exhausted)
        answer = await asyncio.wait_for(seam(tenant, "f1", "valve-a", "close_valve"), timeout=1)
        assert answer == (False, None)
        monkeypatch.setattr(runtime, "_pool", unreachable)
        halted, _reason = await seam(tenant, "f1", "valve-a", "open_valve")
        assert halted is True


async def test_the_publisher_takes_a_close_field_from_the_last_read_only(
    runtime, world, unreachable, monkeypatch
):
    """A caller with no field (compensation of a field-less command): the v2 message needs one."""
    tenant, field, device = world
    await runtime._registry_device(tenant, device)
    monkeypatch.setattr(runtime, "_pool", unreachable)
    assert await runtime.send_mqtt_command(
        device, "close_valve", {}, command_id="cmd_c1", tenant_id=tenant, field_id=None
    )
    assert json.loads(_Broker.published[0][1])["field"] == field
    opened = await runtime.send_mqtt_command(
        device, "open_valve", {"duration_sec": 60}, command_id="cmd_o1", tenant_id=tenant
    )
    assert opened is False and len(_Broker.published) == 1, "an OPEN took its field from the cache"


def _decision_claim(path: str, *, replay: bool) -> dict:
    return {
        "accepted": True,
        "replay": replay,
        "claim_age_s": 0.0,
        "authoritative": True,
        "persisted": True,
        "execution_request_id": path.split("/")[-2],
        "plan_window_remaining_s": None,
        "later_close_requested_at": None,
    }


# ── the decision dispatch consumer on the real registry, switch and queue ──
@pytest.fixture
def dispatch(runtime, monkeypatch):
    """One consumer cycle over ``items``, then the repeat loop's turn for the same tenant;
    decision-service's HTTP answers are the test's."""
    monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)

    async def run(
        tenant: str, *items: dict, recovery: tuple = (), claim: dict | None = None
    ) -> SimpleNamespace:
        seen = SimpleNamespace(claims=[], receipts=[], processed=0, reasons=[])
        recovered_ids = {item["execution_request_id"] for item in recovery}

        async def decision(_client, method, path, _tenant, json_body=None):
            answer = {}
            if method == "GET":
                answer = {"items": list(recovery if "/recovery" in path else items)}
            elif path.endswith("/claim"):
                replay = path in seen.claims or path.split("/")[-2] in recovered_ids
                seen.claims.append(path)
                answer = {**_decision_claim(path, replay=replay), **(claim or {})}
            elif path.endswith("/receipt"):
                seen.receipts.append(json_body)
                seen.reasons.append(json_body["receipt_payload"].get("reason"))
            return SimpleNamespace(status_code=200, json=lambda: answer)

        monkeypatch.setattr(runtime, "_decision_request", decision)
        seen.processed = await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
        await runtime._repeat_for(tenant)
        return seen

    return run


def _item(device: str, command: str, payload: dict, **request) -> dict:
    return {
        "execution_request_id": "req-" + uuid.uuid4().hex,
        "target_id": device,
        "requested_at": "2026-12-23T08:00:00+00:00",
        "command_payload": {"device_id": device, "command": command, "payload": payload},
        **request,
    }


async def test_dispatch_sends_a_close_and_holds_an_open_when_the_database_is_down(
    runtime, world, dispatch, unreachable, monkeypatch
):
    """M14: the consultation before the claim borrows no connection for a CLOSE."""
    tenant, _field, device = world
    await runtime._registry_device(tenant, device)
    monkeypatch.setattr(runtime, "_pool", unreachable)
    seen = await dispatch(
        tenant,
        _item(device, "open_valve", {"duration_sec": 60}),
        _item(device, "close_valve", {}),
    )
    assert (seen.processed, len(seen.claims)) == (1, 1), "an OPEN was claimed with no switch read"
    [receipt] = seen.receipts
    assert receipt["receipt_status"] == "accepted", receipt
    assert receipt["receipt_payload"]["device_validation"] == CLOSE_OK[1]
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["CLOSE"]


async def test_dispatch_never_closes_an_unknown_or_foreign_device(runtime, world, dispatch):
    tenant, _field, device = world
    await _seen(tenant, device)
    unknown = await dispatch(tenant, _item("valve-unknown", "close_valve", {}))
    foreign = await dispatch(str(uuid.uuid4()), _item(device, "close_valve", {}))
    for seen in (unknown, foreign):
        [receipt] = seen.receipts
        assert receipt["receipt_status"] == "failed"
        assert receipt["receipt_payload"]["device_validation"] == "device_not_found"
    assert _Broker.published == []


async def test_dispatch_refuses_an_opening_without_a_duration_before_the_queue(
    runtime, world, dispatch
):
    tenant, _field, device = world
    await _seen(tenant, device)
    [receipt] = (await dispatch(tenant, _item(device, "open_valve", {}))).receipts
    assert receipt["receipt_status"] == "failed"
    assert receipt["receipt_payload"]["reason"] == (
        "unsupported_command:open_command_requires_duration_sec"
    )
    assert await _rows(tenant) == [] and _Broker.published == []


async def test_dispatch_records_the_claimed_plan_and_refuses_a_second_open(
    runtime, world, dispatch
):
    """N4: the recorded plan id is the claimed request's, not the requester's. And case 9 on this
    path: the second OPEN gets a failed receipt that names the reason."""
    tenant, _field, device = world
    await _seen(tenant, device)
    first = _item(
        device,
        "open_valve\t",
        {"duration_sec": 60, "execution_plan_id": "plan_forged"},
        execution_plan_id="plan_claimed",
    )
    first["command_payload"]["execution_plan_id"] = "plan_forged_outer"
    seen = await dispatch(tenant, first, _item(device, "open_valve", {"duration_sec": 900}))
    assert [r["receipt_status"] for r in seen.receipts] == ["accepted", "failed"], seen.receipts
    assert seen.receipts[1]["receipt_payload"]["reason"] == "device_already_open"
    [row] = await _rows(tenant)
    assert (row["command"], row["delivery_state"]) == ("open_valve", "published")
    assert json.loads(row["payload"])["execution_plan_id"] == "plan_claimed"
    assert len(_Broker.published) == 1


# ── the rules engine on the real tables ──
BAD_RULE_PAYLOADS = [
    ({"duration_sec": None}, "open_command_requires_duration_sec"),
    ({"duration_sec": 0}, "invalid_duration_sec"),
    ({"duration_sec": -60.0}, "invalid_duration_sec"),
    ({"duration_sec": "600"}, "invalid_duration_sec"),
    ({"duration_sec": True}, "invalid_duration_sec"),
    ({"duration_sec": [600]}, "invalid_duration_sec"),
    ({"duration_sec": 59.9}, "duration_sec_not_whole_seconds"),
    ({"duration_sec": 1801}, "duration_exceeds_device_max"),
    ({"duration_sec": 1e308}, "duration_exceeds_device_max"),
    ({"duration_sec": 10**400}, "duration_exceeds_device_max"),
    ({"duration_minutes": 10}, "non_canonical_duration_field:duration_minutes"),
    ([1, 2], "invalid_action_payload"),
]


@pytest.mark.parametrize(("payload", "reason"), BAD_RULE_PAYLOADS)
async def test_a_rule_with_a_bad_opening_is_refused_before_any_work(
    runtime, world, monkeypatch, payload, reason
):
    """Whatever the jsonb column can hold (NaN and infinity it cannot)."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", payload)
    touched = []

    async def record(*args, **_kw):
        touched.append(args)
        raise AssertionError("a refused rule reached the registry, the switch or the queue")

    for seam in ("_resolve_rule_valve", "_consult_killswitch", "_prepare_publication"):
        monkeypatch.setattr(runtime, seam, record)
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert (out[0]["rejected"], out[0]["sent"]) == (reason, False)
    assert touched == [] and _Broker.published == []
    [row] = await _rows(tenant)
    assert (row["status"], row["delivery_state"]) == ("rejected", None)
    assert json.loads(row["payload"])["reason"] == reason


async def test_a_rule_close_goes_out_and_an_open_is_held_when_the_database_fails_after_the_read(
    runtime, world, unreachable, monkeypatch
):
    """The rules were read, then the database went away: the switch, the registry and the queue
    are all unreachable. The CLOSE is sent from the last registry read; the OPEN is refused."""
    tenant, field, device = world
    await runtime._registry_device(tenant, device)
    await _add_rule(tenant, field, device, "close_valve", {})
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    live, real = runtime._pool, runtime._resolve_rule_valve

    async def resolve(*args):
        monkeypatch.setattr(runtime, "_pool", unreachable)
        return await real(*args)

    monkeypatch.setattr(runtime, "_resolve_rule_valve", resolve)
    # The OPEN first proves the refusal; the CLOSE does not depend on their order.
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field) or []
    monkeypatch.setattr(runtime, "_pool", live)
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["CLOSE"], out


async def test_a_rule_open_is_held_when_the_switch_cannot_be_read(
    runtime, world, unreachable, monkeypatch
):
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    real = runtime._resolve_rule_valve

    async def resolve(*args):
        found = await real(*args)
        monkeypatch.setattr(runtime, "_pool", unreachable)
        return found

    monkeypatch.setattr(runtime, "_resolve_rule_valve", resolve)
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out[0].get("halted") is True and _Broker.published == [], out


async def test_a_rule_skips_without_compensating_when_the_valve_is_already_open(runtime, world):
    """The refusal is not a failure: nothing was sent, so no earlier command is undone."""
    tenant, field, device = world
    second = "valve-second-" + uuid.uuid4().hex[:8]
    await _admin(
        "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, status) "
        "VALUES ($1, $2::uuid, $1, 'actuator', $3, 'online')",
        second,
        tenant,
        field,
    )
    try:
        await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 600})
        for target in (second, device):
            await _add_rule(tenant, field, target, "open_valve", {"duration_sec": 90})
        out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    finally:
        await _admin("DELETE FROM iot_devices WHERE device_id = $1", second)
    by = {o["device"]: o for o in out}
    assert by[second]["sent"] is True
    assert by[device]["reason"] == "device_already_open"
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["OPEN"]
    assert "compensation" not in {r["triggered_by"] for r in await _rows(tenant)}


async def test_a_rule_close_is_sent_whatever_its_stored_payload(runtime, world):
    """A CLOSE reads nothing from the payload, so one that is not an object does not stop it."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", [1, 2])
    [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out["sent"] is True and _wire() == ["CLOSE"]


@pytest.mark.parametrize("close_first", [True, False])
async def test_a_reading_that_closes_a_valve_does_not_open_it_too(runtime, world, close_first):
    """Two rules on one reading: whichever is stored first, the CLOSE goes out and the OPEN to the
    same valve does not follow it. Its dedup slot is free for the next reading."""
    tenant, field, device = world
    rules = [("close_valve", {}), ("open_valve", {"duration_sec": 90})]
    for command, payload in rules if close_first else rules[::-1]:
        await _add_rule(tenant, field, device, command, payload)
    out = {
        o["command"]: o for o in await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    }
    assert out["close_valve"]["sent"] is True
    assert (out["open_valve"]["sent"], out["open_valve"]["reason"]) == (
        False,
        "superseded_by_close",
    )
    assert _wire() == ["CLOSE"]
    assert (tenant, field, device, "open_valve") not in runtime._dedup_last_fired


async def test_a_rule_close_is_neither_skipped_nor_undone_by_a_failed_open(
    runtime, world, monkeypatch
):
    """The OPEN is stored first and its publish fails: on 98757303 that ended the evaluation."""
    tenant, field, device = world
    await _seen(tenant, device)
    await _add_rule(tenant, field, "valve-elsewhere", "open_valve", {"duration_sec": 60})
    await _add_rule(tenant, field, device, "close_valve", {})
    real = runtime._resolve_rule_valve

    async def resolve(tenant_id, target, *rest):
        return (field, "ok") if target != device else await real(tenant_id, target, *rest)

    async def no_broker(self):
        if len(_Broker.published):
            raise ConnectionError("the broker went away")
        return self

    monkeypatch.setattr(runtime, "_resolve_rule_valve", resolve)
    monkeypatch.setattr(_Broker, "__aenter__", no_broker)
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert [(o["command"], bool(o["sent"])) for o in out] == [
        ("close_valve", True),
        ("open_valve", False),
    ], out
    assert _wire() == ["CLOSE"]
    assert "compensation" not in {r["triggered_by"] for r in await _rows(tenant)}


async def test_compensation_sends_a_close_and_refuses_an_unbounded_open(runtime, world):
    tenant, field, device = world
    await runtime._registry_device(tenant, device)
    opened = {"device": device, "command": "open_valve", "payload": {"duration_sec": 60}}
    closed = {"device": device, "command": "close_valve", "payload": {}}
    await runtime._compensate([closed], tenant, "valve-b", "open_valve", field_id=field)
    [row] = await _rows(tenant)
    assert (row["command"], row["status"]) == ("open_valve", "rejected")
    assert json.loads(row["payload"])["reason"] == "open_command_requires_duration_sec"
    assert _Broker.published == []
    await runtime._compensate([opened], tenant, "valve-b", "open_valve", field_id=field)
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["CLOSE"]


async def test_a_refused_rule_is_recorded_once_per_window(runtime, world, monkeypatch):
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)
    for _ in range(5):
        out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert out[0]["rejected"] == "open_command_requires_duration_sec"
    assert len(await _rows(tenant)) == 1
    monkeypatch.setattr(runtime, "ACTUATOR_DEDUP_WINDOW_SEC", 0.0)
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert len(await _rows(tenant)) == 2, "a window of 0 records every refusal"
    # The longer of the two windows counts: the rule's own keeps the log as quiet.
    await _admin(
        "UPDATE automation_rules SET cooldown_sec = 3600 WHERE tenant_id = $1::uuid", tenant
    )
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert len(await _rows(tenant)) == 2


async def test_a_second_reason_of_the_same_window_is_recorded_too(runtime, world):
    tenant, field, device = world
    await _add_rule(tenant, field, device, "open_valve", {}, basis="farm_local")
    for basis in ("farm_local", "utc", "utc"):
        await _admin(
            "UPDATE automation_rules SET time_basis = $2 WHERE tenant_id = $1::uuid", tenant, basis
        )
        await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert [json.loads(r["payload"])["reason"] for r in await _rows(tenant)] == [
        "farm_timezone_missing",
        "open_command_requires_duration_sec",
    ]


# ── a CLOSE is sent in bounded time while the database says nothing ──
@pytest.mark.parametrize("kind", ["established", "new"])
@pytest.mark.parametrize("path", ["manual", "dispatch", "rules"])
async def test_a_close_is_sent_in_bounded_time_when_the_database_goes_silent(
    runtime, world, manual, dispatch, line, silenced, monkeypatch, path, kind
):
    """The sockets stay open and nothing answers. On 98757303 the CLOSE was still not sent after
    80 s: the statement was cancelled once and the return to the pool waited for the server to
    confirm it. Bound: two database steps (three for a rule, counting the rules read)."""
    tenant, field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    if path == "rules":
        await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
        await _add_rule(tenant, field, device, "close_valve", {})
        real = runtime._run_rules

        async def after_the_read(rows, *args, **kwargs):
            if not line.silent:
                pools.append(await silenced(kind))
            return await real(rows, *args, **kwargs)

        monkeypatch.setattr(runtime, "_run_rules", after_the_read)
        pools = []
        work = runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    else:
        pools = [await silenced(kind)]
        work = (
            manual(tenant, device, "close_valve")
            if path == "manual"
            else dispatch(
                tenant,
                _item(device, "open_valve", {"duration_sec": 60}),
                _item(device, "close_valve", {}),
            )
        )
    before = _service_tasks()
    task, took = await _until_sent(work)
    assert _wire() == ["CLOSE"], (path, kind, took, task)
    assert took < 2 * STEP + 0.5, (path, kind, took)
    out = await asyncio.wait_for(task, 20 * STEP)
    # Sent, not recorded: the answer says so on every path.
    if path == "manual":
        assert (out["sent"], out["queue_recorded"], out["delivery_state"]) == (
            True,
            False,
            "untracked",
        )
    elif path == "dispatch":
        [receipt] = [r for r in out.receipts if r["receipt_status"] == "accepted"]
        assert receipt["receipt_payload"]["reason"] == "emergency_close_without_queue"
    else:
        [close] = [o for o in out if o["command"] == "close_valve"]
        assert (close["sent"], close["queue_recorded"]) == (True, False)
    assert _wire() == ["CLOSE"], "an OPEN was sent with no switch read"
    # Nothing is left behind: no task waits on the dead connections, and the pool comes back.
    await asyncio.sleep(0.05)
    assert _service_tasks() == before
    line.heal()
    await _usable(pools[0], 3)


@pytest.mark.parametrize("path", ["manual", "dispatch", "rules"])
async def test_the_answer_is_bounded_when_the_silence_starts_after_the_publish(
    runtime, world, manual, dispatch, line, silenced, monkeypatch, path
):
    """The CLOSE is queued and published, then nothing answers: its outcome cannot be recorded.
    The caller is still answered in bounded time, and the answer still lists the CLOSE."""
    tenant, field, device = world
    await _seen(tenant, device)
    await _add_rule(tenant, field, device, "close_valve", {})
    pool = await silenced()
    line.heal()

    async def publish(_self, topic, message, qos=0):
        _Broker.published.append((topic, message))
        line.silence()

    monkeypatch.setattr(_Broker, "publish", publish)
    work = {
        "manual": lambda: manual(tenant, device, "close_valve"),
        "dispatch": lambda: dispatch(tenant, _item(device, "close_valve", {})),
        "rules": lambda: runtime.evaluate_rules("soil_moisture", 42.0, tenant, field),
    }[path]
    start = asyncio.get_running_loop().time()
    out = await asyncio.wait_for(asyncio.ensure_future(work()), 10 * STEP)
    assert asyncio.get_running_loop().time() - start < 2 * STEP + 0.5
    assert _wire() == ["CLOSE"]
    if path == "dispatch":
        assert out.receipts[0]["receipt_status"] == "accepted"
    else:
        answer = out if path == "manual" else out[0]
        assert (answer["sent"], answer["queue_recorded"]) == (True, True)
    line.heal()
    await _usable(pool, 3)


@pytest.mark.parametrize("moment", ["begin", "statement", "commit", "release"])
async def test_a_database_step_ends_at_its_bound_wherever_the_silence_starts(
    runtime, world, line, silenced, moment
):
    pool = await silenced()
    line.heal()

    async def step() -> None:
        async with runtime._db() as conn:
            if moment == "release":
                await conn.fetchval("SELECT 1")
                line.silence()
                return
            if moment == "begin":
                line.silence()
            async with conn.transaction():
                await conn.fetchval("SELECT 1")
                line.silence()
                if moment == "statement":
                    await conn.fetchval("SELECT 1")

    for _ in range(4):  # more often than the pool has connections: none stays lent
        line.heal()
        start = asyncio.get_running_loop().time()
        with contextlib.suppress(OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
            await asyncio.wait_for(asyncio.ensure_future(step()), 10 * STEP)
        assert asyncio.get_running_loop().time() - start < STEP + 0.3
    line.heal()
    await _usable(pool, 3)


@pytest.mark.parametrize("transaction", [True, False])
async def test_a_cancelled_step_ends_at_the_same_bound(runtime, line, silenced, transaction):
    """A caller that gives up (a disconnected client, a shutdown) waits for the cut, no longer."""
    pool = await silenced()

    async def step() -> None:
        async with runtime._db() as conn:
            async with conn.transaction() if transaction else contextlib.nullcontext():
                line.silence()
                await conn.fetchval("SELECT 1")

    line.heal()
    before = _service_tasks()
    start = asyncio.get_running_loop().time()
    task = asyncio.create_task(step())
    await asyncio.sleep(STEP / 4)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=10 * STEP)
    assert done and task.cancelled()
    assert asyncio.get_running_loop().time() - start < STEP + 0.3
    await asyncio.sleep(0.05)
    assert _service_tasks() == before, "a task still waits for the server"
    line.heal()
    await _usable(pool, 3)


@pytest.mark.parametrize("wait", ["timeout", "cancel"])
async def test_a_caller_that_gives_up_during_the_return_costs_no_connection(
    runtime, line, silenced, wait
):
    """Its statements are done, the line goes silent, and the return to the pool gets no answer.

    ``asyncio.timeout`` is how the CLOSE at the end of an opening gives up, before the cut is due.
    """
    pool = await silenced()

    async def step() -> None:
        async with asyncio.timeout(STEP / 4 if wait == "timeout" else None):
            async with runtime._db() as conn:
                await conn.fetchval("SELECT 1")
                line.silence()

    before = _service_tasks()
    for _ in range(pool.get_max_size() + 1):
        line.heal()
        task = asyncio.create_task(step())
        if wait == "cancel":
            await asyncio.sleep(STEP / 4)
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=STEP / 2)
        assert done, "the caller itself waits"
        assert task.cancelled() if wait == "cancel" else isinstance(task.exception(), TimeoutError)
        await asyncio.sleep(0.05)
        assert _lent(pool) == 0
        assert _service_tasks() == before, "a return still waits for the server"
    line.heal()
    await _usable(pool, 3)


async def test_the_service_pool_never_closes_a_connection_for_the_statements_it_has_run(
    runtime, monkeypatch
):
    """asyncpg does so on the return, after 50,000 of them, without a bound and beyond a cut."""

    class Asked(Exception):
        pass

    async def connect(_make, dsn, *, startup_what, **options):
        raise Asked(dsn, startup_what, options)

    monkeypatch.setattr(runtime, "DATABASE_URL", _APP_DSN)
    monkeypatch.setattr(runtime, "retry_startup_connect", connect)
    with pytest.raises(Asked) as asked:
        async with runtime.lifespan(runtime.app):
            pass
    assert asked.value.args[2]["max_queries"] >= 10**12


async def test_the_fixture_lets_only_the_two_known_asyncpg_logs_pass():
    async def release():
        raise error

    release.__qualname__ = "PoolConnectionHolder.release"
    for error, known in (
        (asyncpg.ConnectionDoesNotExistError("connection was closed"), True),
        (asyncpg.InternalClientError("called on a free connection holder"), False),
    ):
        task = asyncio.create_task(release())
        await asyncio.wait({task})
        assert _logged_by_asyncpg(str({"future": task})) is known, repr(task)
        assert task.exception() is error


async def test_many_steps_in_a_long_silence_leave_no_tasks_and_no_growth(
    runtime, world, manual, line, silenced
):
    tenant, _field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    pool = await silenced()
    before = _service_tasks()
    for _ in range(3):
        sent = await asyncio.gather(*(manual(tenant, device, "close_valve") for _ in range(8)))
        assert all(out["sent"] for out in sent)
    await asyncio.sleep(0.05)
    assert _service_tasks() == before
    assert pool.get_size() <= 3
    line.heal()
    await _usable(pool, 3)


async def test_a_dispatched_close_does_not_wait_for_the_openings_ahead_of_it(
    runtime, world, dispatch, exhausted, monkeypatch
):
    """The reviewer's case: every loan is out and openings are ahead. Each would wait a full step
    for its kill-switch consultation; the CLOSE is sent after its own two steps, and first."""
    tenant, _field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", STEP)
    monkeypatch.setattr(runtime, "_DISPATCH_OPENS_BUDGET_SEC", 2 * STEP)
    monkeypatch.setattr(runtime, "_pool", exhausted)
    opens = [_item(f"valve-{n}", "open_valve", {"duration_sec": 60}) for n in range(12)]
    task, took = await _until_sent(dispatch(tenant, *opens, _item(device, "close_valve", {})))
    assert _wire() == ["CLOSE"] and took < 2 * STEP + 0.3, took
    seen = await asyncio.wait_for(task, 10 * STEP)
    # The openings are held, not lost: none was claimed, and the cycle ended within its budget.
    assert len(seen.claims) == 1 and _wire() == ["CLOSE"]


async def test_no_close_waits_for_another_closes_database_steps(
    runtime, world, dispatch, line, silenced
):
    """More CLOSE commands than request slots and pool connections, all on a silent database."""
    tenant, _field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    await silenced()
    start = asyncio.get_running_loop().time()
    seen = await dispatch(tenant, *(_item(device, "close_valve", {}) for _ in range(30)))
    assert _wire() == ["CLOSE"] * 30 and seen.processed == 30
    assert asyncio.get_running_loop().time() - start < 2 * STEP + 1


async def test_dispatch_refuses_an_open_requested_before_a_close_to_the_same_valve(
    runtime, world, dispatch
):
    """The CLOSE no longer waits its turn, so the older OPEN must not be sent after it. A newer
    one is a new decision and still goes through the hold."""
    tenant, _field, device = world
    await _seen(tenant, device)
    older = _item(device, "open_valve", {"duration_sec": 60})
    newer = _item(
        device, "open_valve", {"duration_sec": 60}, requested_at="2026-12-23T10:00:00+00:00"
    )
    undated = _item(device, "open_valve", {"duration_sec": 60}, requested_at=None)
    same = _item(
        device, "open_valve", {"duration_sec": 60}, requested_at="2026-12-23T12:00:00+03:00"
    )
    close = _item(device, "close_valve", {}, requested_at="2026-12-23T09:00:00+00:00")
    seen = await dispatch(tenant, older, undated, same, newer, close)
    assert _wire() == ["CLOSE", "OPEN"], "the CLOSE, then the OPEN requested after it"
    refused = [r for r in seen.receipts if r["receipt_status"] == "failed"]
    assert [r["receipt_payload"]["reason"] for r in refused] == ["superseded_by_close"] * 3
    rows = [(r["command"], r["delivery_state"]) for r in await _rows(tenant)]
    assert rows == [("close_valve", "published"), ("open_valve", "published")]


async def _halt(tenant: str) -> None:
    await _admin(
        "INSERT INTO actuation_killswitch (tenant_id, scope, reason) "
        "VALUES ($1::uuid, 'tenant', 'drill')",
        tenant,
    )


async def _release(tenant: str) -> None:
    await _admin("DELETE FROM actuation_killswitch WHERE tenant_id = $1::uuid", tenant)


@pytest.mark.parametrize("knows", ["row", "memory", "decision-service"])
async def test_an_open_held_by_the_switch_is_not_sent_after_the_close_that_followed_it(
    runtime, world, dispatch, knows
):
    """The CLOSE is receipted and leaves the feed. The older OPEN, held by the kill switch, is
    still queued when the switch is released: it is refused then, not sent. Each source is enough
    alone: the CLOSE's row (after a restart, or on another replica), this process's memory (the
    CLOSE went out with no row), and the answer to the claim (neither is left)."""
    tenant, _field, device = world
    await _seen(tenant, device)
    await _halt(tenant)
    older = _item(device, "open_valve", {"duration_sec": 60})
    close = _item(device, "close_valve", {}, requested_at="2026-12-23T09:00:00+00:00")
    held = await dispatch(tenant, close, older)
    assert (_wire(), len(held.claims)) == (["CLOSE"], 1)
    await _release(tenant)
    if knows != "memory":
        runtime._closes.clear()
    if knows != "row":
        await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", tenant)
    answer = {"later_close_requested_at": "2026-12-23T09:00:00+00:00"}
    released = await dispatch(tenant, older, claim=answer if knows == "decision-service" else None)
    assert _wire() == ["CLOSE"] and released.reasons == ["superseded_by_close"]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("halted", [False, True])
async def test_an_open_beyond_the_page_is_not_sent_after_the_close_that_followed_it(
    runtime, world, monkeypatch, halted, restart
):
    """The reviewer's case: more openings than one page, and a CLOSE for the valve of one behind
    it. The CLOSE is listed first and sent in the first cycle, when that OPEN is not in view."""
    tenant, _field, device = world
    await _seen(tenant, device)
    if halted:
        await _halt(tenant)
    monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    monkeypatch.setattr(runtime, "_DISPATCH_FEED_LIMIT", 10)
    close = _item(device, "close_valve", {}, requested_at="2026-12-23T09:00:00+00:00")
    victim = _item(device, "open_valve", {"duration_sec": 60})
    others = [_item(f"valve-{n}", "open_valve", {"duration_sec": 60}) for n in range(12)]
    queue, reasons = [close, *others, victim], {}
    claims = set()

    async def decision(_client, method, path, _tenant, json_body=None):
        if method == "GET":
            answer = {"items": [] if "/recovery" in path else queue[:10], "closes_first": True}
        elif path.endswith("/claim"):
            answer = _decision_claim(path, replay=path in claims)
            claims.add(path)
        else:
            answer = {}
            if path.endswith("/receipt"):
                [done] = [i for i in queue if i["execution_request_id"] in path]
                queue.remove(done)
                reasons[done["execution_request_id"]] = json_body["receipt_payload"].get("reason")
        return SimpleNamespace(status_code=200, json=lambda: answer)

    monkeypatch.setattr(runtime, "_decision_request", decision)
    for _ in range(4):
        await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
        await _release(tenant)
        if restart:
            runtime._closes.clear()
    assert queue == [] and _wire() == ["CLOSE"]
    assert reasons[victim["execution_request_id"]] == "superseded_by_close"


@pytest.mark.parametrize(
    "outcome",
    ["published", "device_acked", "device_rejected", "publish_failed", "expired", "simulated"],
)
async def test_a_close_of_any_origin_and_outcome_refuses_the_older_open(
    runtime, world, dispatch, manual, monkeypatch, outcome
):
    """A manual CLOSE after the OPEN was requested, then a restart. Delivered or not, a person
    asked for a closed valve after asking for this OPEN. An OPEN requested later is not refused."""
    tenant, _field, device = world
    await _seen(tenant, device)
    before = datetime.now(UTC) - timedelta(seconds=30)
    # A field of that name in a manual payload says nothing about when the CLOSE came.
    closed = await manual(tenant, device, "close_valve", {"close_requested_us": 1})
    column = {
        "published": "published_at = published_at",
        "device_acked": "device_acked_at = now()",
        "device_rejected": "device_rejected_at = now()",
        "expired": "expired_at = now()",
    }.get(outcome, "published_at = NULL")
    if outcome in ("publish_failed", "simulated"):
        # Reached from `queued` only: write such a row in place of the published one.
        await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", tenant)
        cid = await _queue(runtime, tenant, device, "close_valve", {"close_requested_us": 1})
        await _admin(
            "UPDATE device_commands_log SET delivery_state = $2 WHERE command_id = $1", cid, outcome
        )
    else:
        await _admin(
            f"UPDATE device_commands_log SET delivery_state = $2, {column} WHERE command_id = $1",
            closed["command_id"],
            outcome,
        )
    runtime._closes.clear()
    older = _item(device, "open_valve", {"duration_sec": 60}, requested_at=before.isoformat())
    assert (await dispatch(tenant, older)).reasons == ["superseded_by_close"]
    assert _wire() == ["CLOSE"]
    after = datetime.now(UTC) + timedelta(seconds=1)
    newer = _item(device, "open_valve", {"duration_sec": 60}, requested_at=after.isoformat())
    [receipt] = (await dispatch(tenant, newer)).receipts
    assert receipt["receipt_status"] == "accepted" and _wire() == ["CLOSE", "OPEN"]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("dated", [True, False])
async def test_a_dispatched_close_counts_from_its_request_not_from_its_row(
    runtime, world, dispatch, dated, restart
):
    """An OPEN requested after the CLOSE and before the CLOSE was handled is a new decision. If
    the CLOSE carried no request time, the time it was handled is used, and the OPEN is refused."""
    tenant, _field, device = world
    await _seen(tenant, device)
    times = {} if dated else {"requested_at": None}
    await dispatch(tenant, _item(device, "close_valve", {"close_requested_us": 1}, **times))
    if restart:
        runtime._closes.clear()
    for at, reason in (
        ("2026-12-23T08:00:00+00:00", "superseded_by_close"),
        ("2026-12-23T08:00:00.000001+00:00", None if dated else "superseded_by_close"),
    ):
        item = _item(device, "open_valve", {"duration_sec": 60}, requested_at=at)
        assert (await dispatch(tenant, item)).reasons == [reason], at


async def test_a_close_to_another_device_or_tenant_refuses_nothing(runtime, world, dispatch):
    tenant, _field, device = world
    await _seen(tenant, device)
    later = {"requested_at": "2026-12-23T09:00:00+00:00"}
    await dispatch(tenant, _item("valve-other", "close_valve", {}, **later))
    await _queue(runtime, tenant, "valve-other", "close_valve", {})
    await dispatch(str(uuid.uuid4()), _item(device, "close_valve", {}, **later))
    item = _item(device, "open_valve", {"duration_sec": 60})
    assert (await dispatch(tenant, item)).receipts[0]["receipt_status"] == "accepted"


async def test_an_open_sent_before_the_close_is_still_receipted_as_sent(runtime, world, dispatch):
    """Its receipt was lost and the CLOSE came later: the OPEN did reach the broker."""
    tenant, _field, device = world
    await _seen(tenant, device)
    item = _item(device, "open_valve", {"duration_sec": 60})
    await dispatch(tenant, item)
    close = _item(device, "close_valve", {}, requested_at="2026-12-23T09:00:00+00:00")
    seen = await dispatch(tenant, close, recovery=(item,))
    assert {r["receipt_status"] for r in seen.receipts} == {"accepted"}
    assert seen.reasons == [None, "existing_published"] and _wire() == ["OPEN", "CLOSE"]


@pytest.mark.parametrize("kind", ["other replica", "no row, same process", "own OPEN only"])
async def test_a_close_that_overtakes_an_open_on_its_way_is_sent_again(
    runtime, world, dispatch, unreachable, monkeypatch, kind
):
    """The CLOSE is recorded and sent after the OPEN's check and before the OPEN's publish. No
    lock prevents it (a CLOSE waits for nothing), so the sender of the OPEN closes the valve."""
    tenant, _field, device = world
    await _seen(tenant, device)
    good = runtime._pool

    class Overtaken(_Broker):
        async def publish(self, topic, message, qos=0):
            if json.loads(message)["cmd"] == "OPEN" and kind != "own OPEN only":
                if kind == "no row, same process":
                    monkeypatch.setattr(runtime, "_pool", unreachable)
                queue = await runtime._prepare_publication(
                    tenant_id=tenant,
                    device_id=device,
                    command="close_valve",
                    payload={},
                    command_id="cmd_" + uuid.uuid4().hex,
                    triggered_by="manual",
                )
                assert queue.recorded is (kind == "other replica")
                assert await runtime.send_mqtt_command(
                    device, "close_valve", {}, tenant_id=tenant, field_id=_field
                )
                if kind == "other replica":
                    runtime._closes.clear()
            await super().publish(topic, message, qos)

    monkeypatch.setattr(runtime, "MQTTClient", Overtaken)
    item = _item(device, "open_valve", {"duration_sec": 60})
    seen = await dispatch(tenant, item)
    if kind == "own OPEN only":
        assert _wire() == ["OPEN"], "an OPEN nobody closed must stay open"
        return
    assert _wire() == ["CLOSE", "OPEN", "CLOSE"]
    monkeypatch.setattr(runtime, "_pool", good)
    if kind == "other replica":
        assert seen.receipts[0]["receipt_status"] == "accepted"
        rows = [(r["command"], r["delivery_state"]) for r in await _rows(tenant)]
        assert rows == [
            ("open_valve", "published"),
            ("close_valve", "queued"),
            ("close", "published"),
        ]


@pytest.mark.parametrize("memory", ["same process", "other replica", "no row"])
@pytest.mark.parametrize(
    "origin,moment",
    [
        ("manual", "before its row"),
        ("manual", "before its publish"),
        ("rules", "before its row"),
        ("rules", "before its publish"),
        ("compensation", "before its publish"),
        ("manual", "never"),
        ("rules", "never"),
        ("compensation", "never"),
    ],
)
async def test_a_close_during_a_manual_or_rule_open_is_the_last_word(
    runtime, world, manual, unreachable, monkeypatch, origin, moment, memory
):
    """These openings count from the moment they were asked for, not from their publish: the
    registry, the queue and the broker can each hold them while a CLOSE goes past."""
    tenant, field, device = world
    await _seen(tenant, device)
    prepare, good = runtime._prepare_publication, runtime._pool

    async def close():
        if memory == "no row":
            monkeypatch.setattr(runtime, "_pool", unreachable)
        queue = await prepare(
            tenant_id=tenant,
            device_id=device,
            command="close_valve",
            payload={},
            command_id="cmd_" + uuid.uuid4().hex,
            triggered_by="manual",
        )
        monkeypatch.setattr(runtime, "_pool", good)
        assert queue.recorded is (memory != "no row")
        assert await runtime.send_mqtt_command(
            device, "close_valve", {}, tenant_id=tenant, field_id=field
        )
        if memory == "other replica":
            runtime._closes.clear()

    async def prepare_later(**kwargs):
        if kwargs["command"] in ("open", "open_valve") and moment == "before its row":
            await asyncio.sleep(0.05)
            await close()
            await asyncio.sleep(0.05)
        return await prepare(**kwargs)

    class Overtaken(_Broker):
        async def publish(self, topic, message, qos=0):
            if json.loads(message)["cmd"] == "OPEN" and moment == "before its publish":
                await close()
            await super().publish(topic, message, qos)

    await close()  # An earlier CLOSE is no reason to close again.
    # Longer ago than one answer of a busy test database, which is how exact the comparison is.
    await _admin(
        "UPDATE device_commands_log SET sent_at = sent_at - interval '10 s' "
        "WHERE tenant_id = $1::uuid",
        tenant,
    )
    monkeypatch.setattr(runtime, "_prepare_publication", prepare_later)
    monkeypatch.setattr(runtime, "MQTTClient", Overtaken)
    if origin == "manual":
        assert (await manual(tenant, device, "open_valve", {"duration_sec": 60}))["sent"]
    elif origin == "rules":
        await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
        [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert out["sent"]
    else:
        prior = {"device": device, "command": "close", "payload": {"duration_sec": 60}}
        await runtime._compensate([prior], tenant, "other", "start", field_id=field)
    opened = ["CLOSE", "OPEN"] if moment == "never" else ["CLOSE", "CLOSE", "OPEN", "CLOSE"]
    assert _wire() == opened


async def test_a_close_sent_without_a_row_is_repeated_with_one(
    runtime, world, dispatch, manual, unreachable, monkeypatch
):
    """With the database down only this process knows of the CLOSE. When it answers again the
    CLOSE is recorded and sent once more, so that it also ends an OPEN another replica has sent
    meanwhile, and refuses the older OPEN after a restart."""
    tenant, _field, device = world
    await _seen(tenant, device)
    await runtime._validate_dispatch_device(tenant, device, None, "close_valve")
    good = runtime._pool
    monkeypatch.setattr(runtime, "_pool", unreachable)
    assert (await manual(tenant, device, "close_valve"))["queue_recorded"] is False
    after = datetime.now(UTC).isoformat()
    await dispatch(tenant)
    await dispatch(str(uuid.uuid4()))
    assert _wire() == ["CLOSE"], "nothing more is sent while there is no row to be had"
    monkeypatch.setattr(runtime, "_pool", good)
    await dispatch(str(uuid.uuid4()))
    assert _wire() == ["CLOSE"], "another tenant's cycle"
    await dispatch(tenant)
    await dispatch(tenant)
    assert _wire() == ["CLOSE", "CLOSE"], "once"
    [row] = await _rows(tenant)
    assert (row["command"], row["delivery_state"]) == ("close", "published")
    runtime._closes.clear()
    before = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    older = _item(device, "open_valve", {"duration_sec": 60}, requested_at=before)
    assert (await dispatch(tenant, older)).reasons == ["superseded_by_close"]
    # The repeated CLOSE counts from the first one: an OPEN requested in between is a new decision.
    newer = _item(device, "open_valve", {"duration_sec": 60}, requested_at=after)
    assert (await dispatch(tenant, newer)).receipts[0]["receipt_status"] == "accepted"


@pytest.mark.parametrize("end", ["broker back", "too old", "disabled mode"])
async def test_a_close_of_the_services_own_is_repeated_until_the_broker_takes_it(
    runtime, world, dispatch, monkeypatch, end
):
    """The CLOSE that follows an overtaken OPEN has no request behind it. When the broker does not
    take it, nobody else would send it again."""
    tenant, field, device = world
    await _seen(tenant, device)
    good, closed_us = runtime.MQTTClient, time.time_ns() // 1000 - 3000 * 1_000_000
    for broker in (_NoAnswer, _Down):
        monkeypatch.setattr(runtime, "MQTTClient", broker)
        await runtime._close_again(tenant, device, closed_us, field_id=field)
        await dispatch(tenant)
        assert list(runtime._closes_to_repeat.values()) == [closed_us]
    assert _wire() == []
    if end == "too old":
        monkeypatch.setattr(runtime, "_CLOSE_REPEAT_MAX_SEC", 2990)
        await dispatch(tenant)
    elif end == "disabled mode":
        monkeypatch.setattr(runtime, "ACTUATOR_MODE", "disabled")
        await dispatch(tenant)
    assert bool(runtime._closes_to_repeat) is (end == "broker back")
    monkeypatch.setattr(runtime, "MQTTClient", good)
    await dispatch(tenant)
    await dispatch(tenant)
    assert _wire() == (["CLOSE"] if end == "broker back" else [])


async def test_repeated_closes_do_not_hold_the_next_pass(runtime, world, dispatch, monkeypatch):
    """A slow broker and many of them: a check that is owed must not wait for the whole list, and
    one that fails must not keep the others from their turn."""
    tenant, field, _device = world
    monkeypatch.setattr(runtime, "_REPEAT_BUDGET_SEC", 0.1)

    class Slow(_Broker):
        async def publish(self, topic, message, qos=0):
            await asyncio.sleep(0.15)
            if "/v0/" in topic:
                raise TimeoutError("no PUBACK")
            await super().publish(topic, message, qos)

    monkeypatch.setattr(runtime, "MQTTClient", Slow)
    monkeypatch.setattr(runtime, "_device_field", lambda *_: asyncio.sleep(0, field))
    for device in ("v0", "v1", "v2"):
        runtime._note_close(tenant, device, time.time_ns() // 1000, repeat=True)
    left = []
    for _ in range(4):
        await dispatch(tenant)
        left.append([device for _tenant, device in runtime._closes_to_repeat])
    assert left == [["v1", "v2", "v0"], ["v2", "v0"], ["v0"], ["v0"]]


async def test_the_memory_of_closes_is_bounded_and_keeps_the_latest(runtime, monkeypatch, caplog):
    monkeypatch.setattr(runtime, "_CLOSES_MAX", 3)
    for device, moment in (("a", 5), ("b", 5), ("c", 5), ("a", 4), ("d", 5)):
        for repeat in (False, True):
            runtime._note_close("T", device, moment, repeat=repeat)
    for memory in (runtime._closes, runtime._closes_to_repeat):
        assert memory == {("t", "c"): 5, ("t", "a"): 5, ("t", "d"): 5}
    assert _errors(caplog, "the CLOSE to b was not sent again") == 1, "the debt that is given up"


async def test_a_tenant_with_many_closes_pushes_out_its_own(runtime, monkeypatch, caplog):
    monkeypatch.setattr(runtime, "_CLOSES_MAX", 5)
    for repeat in (False, True):
        for tenant, device in [("A", "a1"), ("A", "a2"), *(("b", f"b{n}") for n in range(9))]:
            runtime._note_close(tenant, device, 5, repeat=repeat)
        runtime._note_close("c", "c1", 5, repeat=repeat)
    for memory in (runtime._closes, runtime._closes_to_repeat):
        assert [device for _tenant, device in memory] == ["a1", "a2", "b7", "b8", "c1"]
    # Two that hold the same: the one that closes gives up its own.
    runtime._note_close("a", "a3", 5)
    assert [device for _tenant, device in runtime._closes] == ["a2", "b7", "b8", "c1", "a3"]


async def test_a_dispatched_close_to_a_device_of_nobody_here_is_not_remembered(
    runtime, world, dispatch, unreachable, monkeypatch
):
    """It is noted before the registry is asked, and forgotten when the registry says no. While
    the registry gives no answer the CLOSE is still wanted, so it stays."""
    tenant, _field, device = world
    await _seen(tenant, device)
    stranger = str(uuid.uuid4())
    named = [_item(device, "close_valve", {}), _item("valve-that-never-was", "close_valve", {})]
    await dispatch(stranger, *named)
    await dispatch(tenant, *named)
    assert _wire() == ["CLOSE"] and list(runtime._closes) == [(tenant, device)]
    monkeypatch.setattr(runtime, "_pool", unreachable)
    await dispatch(stranger, *named)
    assert len(runtime._closes) == 3


def _protocol(monkeypatch, protocol: str, tenant: str, device: str) -> None:
    if protocol == "v1":
        monkeypatch.setenv("ACTUATOR_LEGACY_V1_DEVICES", f"{tenant}:{device}")
        monkeypatch.setenv("CMD_HMAC_SECRET", "s" * 32)


async def _flood(runtime, monkeypatch, dispatch) -> None:
    """Another tenant's feed: twice as many made-up ids as the memory of closes holds."""
    stranger = str(uuid.uuid4())
    monkeypatch.setattr(runtime, "_CLOSES_MAX", 10)
    for _ in range(2):
        await dispatch(
            stranger, *(_item(f"no-{uuid.uuid4()}", "close_valve", {}) for _ in "0" * 10)
        )


@pytest.mark.parametrize("protocol", ["v2", "v1"])
@pytest.mark.parametrize("then", ["a stranger's flood", "a restart", "another replica"])
async def test_a_close_that_was_not_repeated_refuses_the_older_open(
    runtime, world, dispatch, process, monkeypatch, then, protocol
):
    """A CLOSE rule fires, an OPEN is asked for and held by the kill switch, the rule asks for its
    CLOSE again. That one is the same CLOSE and is not sent, but it came after the OPEN: when the
    switch is released the OPEN is refused, whoever remembers what."""
    tenant, field, device = world
    _protocol(monkeypatch, protocol, tenant, device)
    await _seen(tenant, device)
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)
    await _halt(tenant)
    closer = await process() if then == "another replica" else runtime

    async def rain() -> bool:
        [out] = await closer.evaluate_rules("soil_moisture", 42.0, tenant, field)
        return out.get("deduped", False)

    assert await rain() is False
    await asyncio.sleep(0.02)
    asked = datetime.now(UTC)
    older = _item(device, "open_valve", {"duration_sec": 60}, requested_at=asked.isoformat())
    await asyncio.sleep(0.02)
    assert await rain() is True
    assert (await dispatch(tenant, older)).claims == [], "held"
    if then == "a restart":
        runtime._closes.clear()
    elif then == "a stranger's flood":
        await _flood(runtime, monkeypatch, dispatch)
    await _release(tenant)
    assert (await dispatch(tenant, older)).reasons == ["superseded_by_close"]
    assert _wire() == ["CLOSE"]
    assert (json.loads(_Broker.published[0][1]).get("v") == 2) is (protocol == "v2")
    now = datetime.now(UTC).isoformat()
    newer = _item(device, "open_valve", {"duration_sec": 60}, requested_at=now)
    assert (await dispatch(tenant, newer)).receipts[0]["receipt_status"] == "accepted"


@pytest.mark.parametrize("protocol", ["v2", "v1"])
@pytest.mark.parametrize("forgets", ["a stranger's flood", "the memory of all closes"])
async def test_an_open_does_not_follow_a_close_that_waits_for_its_row(
    runtime, world, dispatch, manual, unreachable, monkeypatch, forgets, protocol
):
    """Sent while the database was down, so no row says so yet. The database answers again and the
    older OPEN has its turn before the CLOSE is repeated with a row."""
    tenant, _field, device = world
    _protocol(monkeypatch, protocol, tenant, device)
    await _seen(tenant, device)
    await runtime._validate_dispatch_device(tenant, device, None, "close_valve")
    older = _item(
        device, "open_valve", {"duration_sec": 60}, requested_at=datetime.now(UTC).isoformat()
    )
    good = runtime._pool
    monkeypatch.setattr(runtime, "_pool", unreachable)
    assert (await manual(tenant, device, "close_valve"))["queue_recorded"] is False
    if forgets == "a stranger's flood":
        await _flood(runtime, monkeypatch, dispatch)
    else:
        runtime._closes.clear()
    monkeypatch.setattr(runtime, "_pool", good)
    assert (await dispatch(tenant, older)).reasons == ["superseded_by_close"]
    assert _wire() == ["CLOSE", "CLOSE"], "the one that was sent, and its repeat with a row"
    runtime._closes.clear()
    assert runtime._closes_to_repeat == {}
    assert (await dispatch(tenant, older)).reasons == ["superseded_by_close"]


@pytest.mark.parametrize("protocol", ["v2", "v1"])
async def test_what_is_lost_when_the_process_ends_before_a_close_has_its_row(
    runtime, world, dispatch, manual, unreachable, monkeypatch, protocol
):
    """The limit in ADR-0048 (point 31). Nothing is left that says so, and the OPEN is sent. A v2
    device has seen the higher counter of the CLOSE and refuses it; a v1 message has no counter."""
    tenant, _field, device = world
    _protocol(monkeypatch, protocol, tenant, device)
    await _seen(tenant, device)
    await runtime._validate_dispatch_device(tenant, device, None, "close_valve")
    older = _item(
        device, "open_valve", {"duration_sec": 60}, requested_at=datetime.now(UTC).isoformat()
    )
    await asyncio.sleep(0.02)
    good = runtime._pool
    monkeypatch.setattr(runtime, "_pool", unreachable)
    await manual(tenant, device, "close_valve")
    runtime._closes.clear()
    runtime._closes_to_repeat.clear()
    monkeypatch.setattr(runtime, "_pool", good)
    await dispatch(tenant, older)
    assert _wire() == ["CLOSE", "OPEN"]
    closed, opened = (json.loads(raw).get("ctr") for _topic, raw in _Broker.published)
    assert closed > opened if protocol == "v2" else closed is None and opened is None


async def test_the_record_of_a_repeated_close_is_one_row_that_moves(runtime, world):
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)
    at = []
    for _ in range(4):
        await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        runtime._closes.clear()
        async with runtime._pool.acquire() as conn, conn.transaction():
            await runtime._set_tenant(conn, tenant)
            at.append(await runtime._closed_since(conn, tenant, device, 0))
    assert at == sorted(set(at)) and _wire() == ["CLOSE"]
    rows = [(r["command"], r["status"], r["delivery_state"]) for r in await _rows(tenant)]
    assert rows == [
        ("close_valve", "sent", "published"),
        ("close_valve", "close_asked_again", None),
    ]


async def test_a_close_that_cannot_be_recorded_as_repeated_is_sent(runtime, world):
    """Its id is another command's: that row is left alone, and the CLOSE is not dropped."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)
    taken = await _try_open(runtime, tenant, "valve-other", cid=f"close_asked_again_{device}")
    assert taken.recorded
    before = (await _rows(tenant))[0]
    for _ in range(2):
        [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        assert out["sent"] is True
    assert _wire() == ["CLOSE", "CLOSE"] and (await _rows(tenant))[0] == before


async def test_a_repeated_close_nobody_can_judge_is_sent(runtime, world, unreachable, monkeypatch):
    """The rules were read, then the database goes away: whether it was opened since is unknown."""
    tenant, field, device = world
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)
    await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    ask = runtime._ask_again

    async def asked(*args):
        monkeypatch.setattr(runtime, "_pool", unreachable)
        return await ask(*args)

    monkeypatch.setattr(runtime, "_ask_again", asked)
    [out] = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert out["sent"] is True and _wire() == ["CLOSE", "CLOSE"]


@pytest.mark.parametrize("moment", ["before the question", "after the question"])
async def test_an_open_of_another_replica_and_a_repeated_close_cannot_miss_each_other(
    runtime, world, manual, process, monkeypatch, moment
):
    """The OPEN was asked for before the CLOSE and gets its row, its publish and its check while the
    CLOSE that is not repeated is being recorded: right before the service asks whether the valve
    was opened, or right after. One of the two must see the other, so the record is committed by
    then."""
    tenant, field, device = world
    await _seen(tenant, device)
    await _add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)
    closer = await process()
    await closer.evaluate_rules("soil_moisture", 42.0, tenant, field)
    waits, go = asyncio.Event(), asyncio.Event()
    prepare, fetchval = runtime._prepare_publication, asyncpg.Connection.fetchval

    async def prepare_later(**kwargs):
        if kwargs["command"] == "open_valve":
            waits.set()
            await go.wait()
        return await prepare(**kwargs)

    monkeypatch.setattr(runtime, "_prepare_publication", prepare_later)
    opening = asyncio.create_task(manual(tenant, device, "open_valve", {"duration_sec": 60}))
    await waits.wait()
    await asyncio.sleep(0.02)

    async def asked(conn, query, *args, **kwargs):
        if query != closer._OPENED_SINCE_LAST_CLOSE_SQL or go.is_set():
            return await fetchval(conn, query, *args, **kwargs)
        if moment == "before the question":
            go.set()
            await opening
        answer = await fetchval(conn, query, *args, **kwargs)
        go.set()
        await opening
        return answer

    monkeypatch.setattr(asyncpg.Connection, "fetchval", asked)
    await closer.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert go.is_set() and _wire() == ["CLOSE", "OPEN", "CLOSE"]


# ── the check after an OPEN's publish, when the database gives no answer ──
@pytest.fixture
def elsewhere(runtime, world, monkeypatch):
    """A CLOSE through another replica: its row and its message, nothing in this process."""
    tenant, field, device = world

    async def close(to: str = device, of: str = tenant, state: str = "published") -> str:
        pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=1)
        mine, runtime._pool = runtime._pool, pool
        known = dict(runtime._closes)
        try:
            cid = await _publish(runtime, of, to, "close_valve", {})
            assert await _Broker.publish(None, f"sahool/actuator/{to}/command", _CLOSE) is None
        finally:
            runtime._pool = mine
            await pool.close()
        runtime._closes.clear()
        runtime._closes.update(known)
        return cid

    return close


_CLOSE = json.dumps({"cmd": "CLOSE", "id": "another replica"})


@pytest.fixture
async def overtaken(runtime, world, line, manual, elsewhere, monkeypatch):
    """``await overtaken(origin)``: an OPEN over a line that fails right after its publish.

    ``closed``: a CLOSE through another replica goes past while the OPEN is on its way, before
    its ``"row"`` or before its ``"publish"``. The line stays down until ``line.heal()``.
    """
    tenant, field, device = world
    await _seen(tenant, device)
    pool = await asyncpg.create_pool(line.dsn, min_size=2, max_size=2)
    monkeypatch.setattr(runtime, "_pool", pool)
    monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", STEP)

    prepare = runtime._prepare_publication

    async def run(origin: str, *, closed: str | None = "publish") -> None:
        async def prepare_later(**kwargs):
            if closed == "row":
                monkeypatch.setattr(runtime, "_prepare_publication", prepare)
                await asyncio.sleep(0.02)
                await elsewhere()
                await asyncio.sleep(0.02)
            return await prepare(**kwargs)

        monkeypatch.setattr(runtime, "_prepare_publication", prepare_later)

        class Failing(_Broker):
            async def publish(self, topic, message, qos=0):
                if json.loads(message)["cmd"] == "OPEN":
                    if closed == "publish":
                        await elsewhere()
                    line.silence()
                await super().publish(topic, message, qos)

        monkeypatch.setattr(runtime, "MQTTClient", Failing)
        if origin == "manual":
            assert (await manual(tenant, device, "open_valve", {"duration_sec": 1800}))["sent"]
        elif origin == "rules":
            await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 1800})
            await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
        elif origin == "compensation":
            prior = {"device": device, "command": "close", "payload": {"duration_sec": 1800}}
            await runtime._compensate([prior], tenant, "other", "start", field_id=field)
        else:
            monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
            item = _item(device, "open_valve", {"duration_sec": 1800})
            claimed = False

            async def decision(_client, method, path, _tenant, json_body=None):
                nonlocal claimed
                items = [item] if method == "GET" and "/recovery" not in path else []
                answer = {"items": items}
                if path.endswith("/claim"):
                    answer = _decision_claim(path, replay=claimed)
                    claimed = True
                return SimpleNamespace(status_code=200, json=lambda: answer)

            monkeypatch.setattr(runtime, "_decision_request", decision)
            await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
        monkeypatch.setattr(runtime, "MQTTClient", _Broker)

    yield run
    pool.terminate()


async def _repeating(runtime, monkeypatch, until, *, seconds: float = 10) -> None:
    """Run the service's own background tasks, as its lifespan starts them, until ``until()``."""
    monkeypatch.setattr(runtime, "DATABASE_URL", "")  # the pool is the test's
    monkeypatch.setattr(runtime, "_REPEAT_INTERVAL_SEC", 0.02)
    monkeypatch.setattr(runtime, "mqtt_sensor_listener", lambda: asyncio.sleep(0))
    monkeypatch.setattr(runtime, "mqtt_ack_listener", lambda: asyncio.sleep(0))
    app, pool = SimpleNamespace(state=SimpleNamespace()), runtime._pool
    before = asyncio.all_tasks()
    async with runtime.lifespan(app):
        async with asyncio.timeout(seconds):
            while not until():
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)  # long enough for several more turns
        # Not the lifespan's to close: the test still reads through it.
        runtime._pool = None
    runtime._pool = pool
    left = asyncio.all_tasks() - before - {asyncio.current_task()}
    for task in left:
        if "_Line." not in task.get_coro().__qualname__:
            task.cancel()


class _ClockOff:
    """The runtime's ``time`` module on a wall clock that is ``seconds`` off the database's."""

    def __init__(self, seconds: float) -> None:
        self._off = seconds

    def __getattr__(self, name: str):
        return getattr(time, name)

    def time(self) -> float:
        return time.time() + self._off

    def time_ns(self) -> int:
        return time.time_ns() + int(self._off * 1e9)


@pytest.mark.parametrize("skew", [-2, 2])
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_close_of_another_replica_is_placed_without_a_common_clock(
    runtime, world, manual, elsewhere, monkeypatch, skew, when
):
    """Its time is the database's, the OPEN's is this service's. Compared directly, a clock 2 s
    ahead leaves the valve open after a CLOSE that came during the OPEN, and one 2 s behind closes
    it for a CLOSE from before the OPEN."""
    tenant, _field, device = world
    await _seen(tenant, device)
    monkeypatch.setattr(runtime, "time", _ClockOff(skew))
    if when == "before":
        await elsewhere()
        await asyncio.sleep(0.5)

    class Meanwhile(_Broker):
        async def publish(self, topic, message, qos=0):
            if when == "during" and json.loads(message)["cmd"] == "OPEN":
                await elsewhere()
            await super().publish(topic, message, qos)

    monkeypatch.setattr(runtime, "MQTTClient", Meanwhile)
    answer = await manual(tenant, device, "open_valve", {"duration_sec": 60})
    assert answer["sent"] is True
    closed_again = when == "during"
    assert _wire() == (["CLOSE", "OPEN", "CLOSE"] if closed_again else ["CLOSE", "OPEN"])
    assert answer.get("closed_again") == ("superseded_by_close" if closed_again else None)


@pytest.mark.parametrize("dispatching", [True, False])
@pytest.mark.parametrize(
    "origin,before",
    [
        ("manual", "row"),
        ("manual", "publish"),
        ("rules", "row"),
        ("rules", "publish"),
        ("compensation", "publish"),
        ("dispatch", "publish"),
    ],
)
async def test_an_overtaken_open_is_closed_once_the_database_answers(
    runtime, world, line, overtaken, monkeypatch, origin, before, dispatching
):
    """The CLOSE went out through another replica and the database fails right after the OPEN's
    publish: this process cannot know yet. It asks again until it knows. The loop that asks is the
    service's own: it runs with the dispatch consumer off, for a tenant that is on no list, and
    while decision-service does not answer."""
    tenant, _field, device = world
    monkeypatch.setattr(runtime, "FEATURE_MANUAL_ACTUATOR_COMMANDS", "true")
    monkeypatch.setattr(runtime, "FEATURE_DISPATCH_ACTUATOR", "true" if dispatching else None)
    monkeypatch.setattr(runtime, "ACTUATOR_DISPATCH_TENANT_IDS", str(uuid.uuid4()))
    monkeypatch.setattr(runtime, "ACTUATOR_DISPATCH_POLL_SECONDS", 0.02)
    await overtaken(origin, closed=before)
    assert _wire() == ["CLOSE", "OPEN"]

    async def unanswered(*_a, **_k):
        raise OSError("decision-service is down")

    monkeypatch.setattr(runtime, "_decision_request", unanswered)
    asyncio.get_running_loop().call_later(2.5 * STEP, line.heal)
    await _repeating(runtime, monkeypatch, lambda: len(_wire()) > 2)
    assert _wire() == ["CLOSE", "OPEN", "CLOSE"], "closed once"
    assert (await _rows(tenant))[-1]["command"] == "close"
    assert (runtime._checks_owed, runtime._closes_to_repeat) == ({}, {})


async def test_with_every_path_off_nothing_is_repeated(runtime, monkeypatch):
    """The activation flags are off by default: no loop is started then."""
    for flag in ("MANUAL_ACTUATOR_COMMANDS", "AUTOMATION_RULES_ACTUATION", "DISPATCH_ACTUATOR"):
        monkeypatch.setattr(runtime, f"FEATURE_{flag}", None)
    turns = []
    monkeypatch.setattr(runtime, "_repeat_for", lambda tenant: turns.append(tenant))
    _owe(runtime, "t", "v")
    await _repeating(runtime, monkeypatch, lambda: True)
    assert turns == []


@pytest.mark.parametrize("origin", ["manual", "rules", "dispatch"])
async def test_an_outage_alone_closes_no_valve(runtime, world, line, overtaken, elsewhere, origin):
    """No CLOSE came after the OPEN was asked for: not to this device, only to another device, by
    another tenant, or before. The outage is no reason to close, during it or after it."""
    tenant, _field, device = world
    await elsewhere()  # before the OPEN was asked for
    await _admin(
        "UPDATE device_commands_log SET sent_at = sent_at - interval '10 s', payload = "
        "'{\"close_requested_us\": 5}', triggered_by = 'decision_dispatch' "
        "WHERE tenant_id = $1::uuid",
        tenant,
    )
    await overtaken(origin, closed=None)
    stranger = str(uuid.uuid4())
    try:
        await elsewhere(to="valve-other")
        await elsewhere(of=stranger)
        _Broker.published = [m for m in _Broker.published if json.loads(m[1])["cmd"] == "OPEN"]
        await runtime._repeat_for(tenant)
        assert len(runtime._checks_owed) == 1 and _wire() == ["OPEN"], "still no answer"
        line.heal()
        await runtime._repeat_for(stranger)
        assert len(runtime._checks_owed) == 1, "the check belongs to the tenant of the OPEN"
        await runtime._repeat_for(tenant)
        assert (runtime._checks_owed, _wire()) == ({}, ["OPEN"])
    finally:
        await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", stranger)


@pytest.mark.parametrize(
    "newer", ["published", "queued", "published, closed", "publish_failed", "blocked", "none"]
)
async def test_a_newer_opening_is_not_closed_for_the_older_one(
    runtime, world, line, overtaken, elsewhere, newer
):
    """The CLOSE that overtook the OPEN was applied, and another replica opened the valve again,
    before this process got its answer. That CLOSE has had its effect. An OPEN that is known not
    to have opened anything changes nothing, nor does one that a further CLOSE followed."""
    tenant, _field, device = world
    await overtaken("manual", closed=None)
    # The device applied the CLOSE and its ack is in: only then is another OPEN let through.
    await _admin(
        "UPDATE device_commands_log SET sent_at = sent_at - interval '40 s' "
        "WHERE tenant_id = $1::uuid",
        tenant,
    )
    [(key, owed)] = runtime._checks_owed.items()
    asked = owed.queue._replace(asked_us=owed.queue.asked_us - 40_000_000)
    runtime._checks_owed[key] = owed._replace(queue=asked)
    closed = await elsewhere()
    mine = runtime._pool
    async with asyncpg.create_pool(_APP_DSN, min_size=1, max_size=1) as other:
        runtime._pool = other
        assert (await _ack(runtime, tenant, device, closed)).accepted
        if newer.startswith("published"):
            await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
        elif newer in ("queued", "publish_failed"):
            cid = await _queue(runtime, tenant, device, "open_valve", {"duration_sec": 60})
            if newer == "publish_failed":
                await _admin(
                    "UPDATE device_commands_log SET delivery_state = $2, delivery_reason = $3 "
                    "WHERE command_id = $1",
                    cid,
                    newer,
                    runtime.cd.NOT_HANDED_TO_BROKER,
                )
        elif newer == "blocked":
            await runtime.log_command(None, device, "open_valve", {}, "blocked", tenant)
        if newer == "published, closed":
            await _queue(runtime, tenant, device, "close_valve", {})
        runtime._pool = mine
    runtime._closes.clear()
    line.heal()
    await runtime._repeat_for(tenant)
    stays = newer in ("published", "queued")
    assert _wire() == ["OPEN", "CLOSE"] + ([] if stays else ["CLOSE"])
    assert runtime._checks_owed == {}


async def test_the_same_device_and_command_id_under_two_tenants_owe_two_checks(
    runtime, world, line, monkeypatch, elsewhere
):
    """Each check reads its own tenant's rows. The CLOSE of one says nothing about the other."""
    tenant, field, device = world
    stranger = str(uuid.uuid4())
    good = runtime._pool
    try:
        queues = {}
        for who in (tenant, stranger):
            queues[who] = await _try_open(runtime, who, device, cid="cmd_shared")
            assert queues[who].may_publish
        await elsewhere(of=stranger)
        line.silence()
        silent = await asyncpg.create_pool(line.dsn, min_size=0, max_size=1)
        monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", STEP)
        monkeypatch.setattr(runtime, "_pool", silent)
        for who, queue in queues.items():
            await runtime._close_if_overtaken(who, device, "open", True, queue, field_id=field)
        assert len(runtime._checks_owed) == 2
        silent.terminate()
        monkeypatch.setattr(runtime, "_pool", good)
        for who, wire in ((tenant, ["CLOSE"]), (stranger, ["CLOSE", "CLOSE"])):
            await runtime._repeat_for(who)
            assert _wire() == wire
    finally:
        await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", stranger)


def _owe(runtime, tenant: str, device: str, *, ago: float = 0) -> None:
    """A check owed since ``ago`` seconds for an OPEN of this process."""
    queue = runtime._Publication(
        "cmd_" + uuid.uuid4().hex, True, True, None, None, time.time_ns() // 1000 - 5_000_000
    )
    runtime._owe_check(tenant, device, queue, None)
    key = (tenant, queue.command_id)
    runtime._checks_owed[key] = runtime._checks_owed[key]._replace(since=time.monotonic() - ago)


async def test_a_check_that_fails_takes_no_turn_from_the_others(runtime, world, monkeypatch):
    """One device whose check always fails, and later a database that never answers: the first goes
    last, and the second is asked once in a pass, not once for every device."""
    tenant, _field, _device = world
    asked = []

    async def overtaking(_tenant, device, _queue):
        asked.append(device)
        if device == "bad" or down:
            raise OSError("no answer")

    monkeypatch.setattr(runtime, "_overtaking_close", overtaking)
    down = False
    for device in ("bad", "v1", "v2"):
        _owe(runtime, tenant, device)
    for _ in range(2):
        await runtime._repeat_for(tenant)
    assert asked == ["bad", "v1", "v2", "bad"]
    assert [owed.device_id for owed in runtime._checks_owed.values()] == ["bad"]
    down = True
    asked.clear()
    _owe(runtime, tenant, "v1")
    for _ in range(3):
        await runtime._repeat_for(tenant)
    assert asked == ["bad", "v1", "bad"]


async def test_owed_checks_are_bounded_and_say_so(runtime, world, monkeypatch, caplog):
    """In number and in age: past the longest opening the valve has closed by itself. Both ends are
    errors in the log, and neither closes anything."""
    tenant, _field, _device = world

    async def no_answer(*_a):
        raise OSError("no answer")

    monkeypatch.setattr(runtime, "_overtaking_close", no_answer)
    monkeypatch.setattr(runtime, "_CLOSES_MAX", 3)
    for device in ("v0", "v1", "v2", "v3"):
        _owe(runtime, tenant, device)
    left = lambda: [owed.device_id for owed in runtime._checks_owed.values()]  # noqa: E731
    assert left() == ["v1", "v2", "v3"]
    assert _errors(caplog, "v0") == 1
    assert runtime._CHECK_OWED_MAX_SEC == runtime.MAX_OPEN_DURATION_SEC == 1800
    runtime._checks_owed.clear()
    for device, ago in (("new", 1700), ("old", 1801), ("older", 1900)):
        _owe(runtime, tenant, device, ago=ago)
    await runtime._repeat_for(tenant)
    assert left() == ["new"], "the age is looked at whether or not it is a device's turn"
    assert (_errors(caplog, "old "), _errors(caplog, "older ")) == (1, 1)
    assert _wire() == []


def _errors(caplog, text: str) -> int:
    return sum(r.levelname == "ERROR" and text in r.getMessage() for r in caplog.records)


async def test_a_new_close_does_not_wait_for_a_check_that_is_owed(
    runtime, world, line, silenced, monkeypatch
):
    """Many are owed and the database is silent: a CLOSE is sent within its own two steps."""
    tenant, field, device = world
    await _seen(tenant, device)
    assert (await runtime._validate_dispatch_device(tenant, device, None, "close_valve"))[0]
    for i in range(20):
        _owe(runtime, tenant, f"v{i}")
    await silenced(size=2)
    monkeypatch.setattr(runtime, "_REPEAT_INTERVAL_SEC", 0.0)
    loop_task = asyncio.create_task(runtime.repeat_loop())
    try:
        await asyncio.sleep(STEP / 2)
        monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
        close = _item(device, "close_valve", {})

        async def decision(_client, method, path, _tenant, json_body=None):
            items = [close] if method == "GET" and "/recovery" not in path else []
            return SimpleNamespace(status_code=200, json=lambda: {"items": items})

        monkeypatch.setattr(runtime, "_decision_request", decision)
        task, took = await _until_sent(
            runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
        )
        assert _wire() == ["CLOSE"] and took < 2 * STEP + 0.5
        await task
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
    line.heal()


async def test_a_failed_pass_does_not_end_the_repeat_loop(runtime, monkeypatch):
    """One tenant's error ends neither the loop nor another tenant's turn."""
    seen = []

    async def turn(tenant):
        seen.append(tenant)
        if tenant == "bad":
            raise ValueError("unexpected")

    monkeypatch.setattr(runtime, "_repeat_for", turn)
    monkeypatch.setattr(runtime, "_REPEAT_INTERVAL_SEC", 0.0)
    _owe(runtime, "bad", "v")
    runtime._note_close("good", "v", 1, repeat=True)
    task = asyncio.create_task(runtime.repeat_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert seen.count("bad") > 1 and seen.count("good") > 1


async def test_a_close_that_overtakes_an_open_of_unknown_outcome_is_sent_again(
    runtime, world, manual, elsewhere, monkeypatch
):
    """The broker took the OPEN and its confirmation was lost (``sent`` is None): the device may
    have it, so the check is due as after a confirmed one. An OPEN that was certainly not handed
    over opened nothing, and nothing is closed for it."""
    tenant, _field, device = world
    await _seen(tenant, device)

    class Unconfirmed(_Broker):
        async def publish(self, topic, message, qos=0):
            if json.loads(message)["cmd"] == "OPEN":
                await elsewhere()
                await super().publish(topic, message, qos)
                raise TimeoutError("PUBACK lost")
            await super().publish(topic, message, qos)

    monkeypatch.setattr(runtime, "MQTTClient", Unconfirmed)
    out = await manual(tenant, device, "open_valve", {"duration_sec": 60})
    assert (out["sent"], out["delivery_state"]) == (False, "queued")
    assert _wire() == ["CLOSE", "OPEN", "CLOSE"]


async def test_no_close_follows_an_open_that_was_not_handed_over(
    runtime, world, manual, elsewhere, monkeypatch
):
    tenant, _field, device = world
    await _seen(tenant, device)

    class Refused(_Broker):
        async def __aenter__(self):
            await elsewhere()
            raise OSError("broker down")

    monkeypatch.setattr(runtime, "MQTTClient", Refused)
    out = await manual(tenant, device, "open_valve", {"duration_sec": 60})
    assert (out["sent"], out["delivery_state"]) == (False, "publish_failed")
    assert _wire() == ["CLOSE"] and runtime._checks_owed == {}


async def test_repeating_stops_at_a_missing_row_and_not_at_a_failed_publish(
    runtime, world, unreachable, monkeypatch
):
    """No row: the database is down for all of them, so one attempt is enough for a pass. A CLOSE
    the broker refused says nothing about the next one."""
    tenant, field, _device = world
    prepare, tried = runtime._prepare_publication, []

    async def prepared(**kwargs):
        tried.append(kwargs["device_id"])
        return await prepare(**kwargs)

    monkeypatch.setattr(runtime, "_prepare_publication", prepared)
    monkeypatch.setattr(runtime, "_device_field", lambda *_: asyncio.sleep(0, field))
    for device in ("v0", "v1", "v2"):
        runtime._note_close(tenant, device, time.time_ns() // 1000, repeat=True)
    good = runtime._pool
    monkeypatch.setattr(runtime, "_pool", unreachable)
    await runtime._repeat_for(tenant)
    assert tried == ["v0"]
    monkeypatch.setattr(runtime, "_pool", good)
    monkeypatch.setattr(runtime, "MQTTClient", _Down)
    tried.clear()
    await runtime._repeat_for(tenant)
    assert tried == ["v1", "v2", "v0"]


# ── a dispatched CLOSE is not given up ──
class _Down(_Broker):
    async def __aenter__(self):
        raise OSError("broker down")


class _NoAnswer(_Broker):
    async def publish(self, topic, message, qos=0):
        raise TimeoutError("no PUBACK")


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("broker", [_Down, _NoAnswer])
async def test_a_close_the_broker_did_not_confirm_is_sent_again(
    runtime, world, dispatch, monkeypatch, broker, late
):
    """No receipt is written, for a receipt is final: the request stays on the recovery feed. The
    retry uses the same row, or, after its ack deadline, a wire id of its own."""
    tenant, _field, device = world
    await _seen(tenant, device)
    close = _item(device, "close_valve", {})
    monkeypatch.setattr(runtime, "MQTTClient", broker)
    for _ in range(2):
        seen = await dispatch(tenant, recovery=(close,))
        assert (len(seen.claims), seen.receipts, seen.processed) == (1, [], 0)
    monkeypatch.setattr(runtime, "MQTTClient", _Broker)
    if late:
        await _admin(
            "UPDATE device_commands_log SET ack_deadline = now() - interval '1 second' "
            "WHERE tenant_id = $1::uuid",
            tenant,
        )
        await _expire(runtime, tenant)
    seen = await dispatch(tenant, recovery=(close,))
    assert _wire() == ["CLOSE"] and seen.receipts[0]["receipt_status"] == "accepted"
    [row] = await _rows(tenant)
    assert row["delivery_state"] == ("expired" if late else "published")
    await dispatch(tenant)
    assert _wire() == ["CLOSE"], "its row is there: nothing to repeat"


async def test_a_close_recorded_as_not_published_is_sent_when_it_comes_back(
    runtime, world, dispatch
):
    """A row an earlier version left as ``publish_failed``, whose receipt was lost."""
    tenant, _field, device = world
    await _seen(tenant, device)
    close = _item(device, "close_valve", {})
    recorded = {"field_id": _field}
    assert await runtime.record_command_queued(
        tenant_id=tenant,
        device_id=device,
        command="close_valve",
        payload=recorded,
        command_id=close["execution_request_id"],
        triggered_by=runtime._DISPATCH_TRIGGERED_BY,
    )
    # The earlier version stored no request time: still the same command, not an id conflict.
    again = await runtime._prepare_publication(
        tenant_id=tenant,
        device_id=device,
        command="close_valve",
        payload={**recorded, "close_requested_us": 7},
        command_id=close["execution_request_id"],
        triggered_by=runtime._DISPATCH_TRIGGERED_BY,
        requested_us=7,
    )
    assert (again.reason, again.recorded) == ("retry_queued_close", True)
    await _admin(
        "UPDATE device_commands_log SET delivery_state = 'publish_failed' "
        "WHERE tenant_id = $1::uuid",
        tenant,
    )
    seen = await dispatch(tenant, recovery=(close,))
    assert _wire() == ["CLOSE"] and seen.receipts[0]["receipt_status"] == "accepted"


async def test_a_close_queued_by_an_earlier_version_is_recorded_as_published(
    runtime, world, dispatch
):
    """Its row has no request time, the retry has one: the outcome must still reach that row."""
    tenant, field, device = world
    await _seen(tenant, device)
    close = _item(device, "close_valve", {})
    assert await runtime.record_command_queued(
        tenant_id=tenant,
        device_id=device,
        command="close_valve",
        payload={"field_id": field},
        command_id=close["execution_request_id"],
        triggered_by=runtime._DISPATCH_TRIGGERED_BY,
    )
    seen = await dispatch(tenant, recovery=(close,))
    assert (seen.reasons, _wire()) == (["retry_queued_close"], ["CLOSE"])
    assert [r["delivery_state"] for r in await _rows(tenant)] == ["published"]


async def test_a_simulated_close_is_sent_once_the_mode_is_real(
    runtime, world, dispatch, monkeypatch
):
    """Handled in simulation, the receipt lost, then a restart in real mode: nothing was ever on
    the wire, so the CLOSE is still owed. While the mode is not real nothing is published, and a
    simulated OPEN is never sent later."""
    tenant, _field, device = world
    await _seen(tenant, device)
    close = _item(device, "close_valve", {})
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", "simulation")
    for _ in range(2):
        [receipt] = (await dispatch(tenant, recovery=(close,))).receipts
        assert receipt["receipt_status"] == "accepted"
        assert receipt["receipt_payload"]["published"] is False
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", "disabled")
    assert (await dispatch(tenant, recovery=(close,))).reasons == ["existing_simulated"]
    assert _wire() == []
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", "real")
    [receipt] = (await dispatch(tenant, recovery=(close,))).receipts
    assert _wire() == ["CLOSE"]
    assert receipt["receipt_status"] == "accepted" and receipt["receipt_payload"]["published"]
    assert [r["delivery_state"] for r in await _rows(tenant)] == ["simulated"], "a final state"


async def test_a_simulated_open_is_not_sent_once_the_mode_is_real(
    runtime, world, dispatch, monkeypatch
):
    tenant, _field, device = world
    await _seen(tenant, device)
    opening = _item(device, "open_valve", {"duration_sec": 60})
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", "simulation")
    await dispatch(tenant, opening)
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", "real")
    [receipt] = (await dispatch(tenant, recovery=(opening,))).receipts
    assert (receipt["receipt_status"], _wire()) == ("failed", [])


async def test_a_close_is_not_retried_where_nothing_is_ever_sent(
    runtime, world, dispatch, monkeypatch
):
    tenant, _field, device = world
    await _seen(tenant, device)
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", "disabled")
    seen = await dispatch(tenant, _item(device, "close_valve", {}))
    assert [r["receipt_status"] for r in seen.receipts] == ["failed"]


async def test_a_close_to_a_device_not_read_yet_waits_for_the_registry(
    runtime, world, dispatch, unreachable, monkeypatch
):
    """ "No answer" is not "not your device". A CLOSE gets no receipt and is sent once the registry
    answers; an OPEN is refused as before."""
    tenant, _field, device = world
    await _seen(tenant, device)
    good, validate = runtime._pool, runtime._validate_dispatch_device
    close = _item(device, "close_valve", {})
    opening = _item(device, "open_valve", {"duration_sec": 60})

    async def no_registry(*args):
        monkeypatch.setattr(runtime, "_pool", unreachable)
        try:
            return await validate(*args)
        finally:
            monkeypatch.setattr(runtime, "_pool", good)

    monkeypatch.setattr(runtime, "_validate_dispatch_device", no_registry)
    seen = await dispatch(tenant, close)
    assert (len(seen.claims), seen.receipts, _wire()) == (1, [], [])
    [refused] = (await dispatch(tenant, opening)).receipts
    assert refused["receipt_payload"]["device_validation"] == "device_registry_error"
    # Not sent yet, and already ahead of the OPEN requested before it.
    monkeypatch.setattr(
        runtime,
        "_validate_dispatch_device",
        lambda *args: (no_registry if args[3] == "close_valve" else validate)(*args),
    )
    seen = await dispatch(tenant, opening, recovery=(close,))
    assert (seen.reasons, _wire()) == (["superseded_by_close"], [])
    monkeypatch.setattr(runtime, "_validate_dispatch_device", validate)
    seen = await dispatch(tenant, recovery=(close,))
    assert _wire() == ["CLOSE"] and seen.receipts[0]["receipt_status"] == "accepted"


@pytest.mark.parametrize("protocol", ["v1", "v2"])
async def test_a_close_carries_no_payload_and_fits_the_device(
    runtime, world, manual, monkeypatch, protocol
):
    """The firmware's MQTT buffer is 1024 bytes: a CLOSE with a 3000-byte note was dropped there."""
    import cmd_signing_v2 as cs

    tenant, field, device = world
    await _seen(tenant, device)
    if protocol == "v1":
        monkeypatch.setenv("ACTUATOR_LEGACY_V1_DEVICES", f"{tenant}:{device}")
        monkeypatch.setenv("CMD_HMAC_SECRET", "s" * 40)
    note = {"note": "x" * 3000, "duration_ms": 5, "cmd": "OPEN"}
    assert (await manual(tenant, device, "close_valve", note))["sent"] is True
    [(_topic, raw)] = _Broker.published
    message = json.loads(raw)
    assert (message["cmd"], message["payload"]) == ("CLOSE", {}) and len(raw) < 512
    if protocol == "v1":
        signed = f"CLOSE|{message['ts']}|0".encode()
        assert message["sig"] == hmac.new(b"s" * 40, signed, hashlib.sha256).hexdigest()
    else:
        key = cs.derive_device_key(MASTER, tenant, device)
        state = cs.DeviceState(tenant=tenant, device=device, field=field, key_hex=key)
        assert cs.reference_apply(state, message, time_synced=False, now_ms=0) == cs.ACCEPT
    [row] = await _rows(tenant)
    assert json.loads(row["payload"]) == note, "the record keeps what was asked for"


@pytest.mark.parametrize("new_service", [True, False])
async def test_held_openings_do_not_hide_a_close_behind_a_full_page(
    runtime, world, monkeypatch, new_service
):
    """The kill switch holds more openings than one page carries. The current decision-service
    puts the CLOSE first (its SQL is proved in its own suite). An older one returns the oldest
    first: the held page is refused with receipts until the CLOSE comes into view."""
    tenant, _field, device = world
    await _seen(tenant, device)
    await _halt(tenant)
    monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    monkeypatch.setattr(runtime, "_DISPATCH_FEED_LIMIT", 10)
    close = _item(device, "close_valve", {}, requested_at="2026-12-23T09:00:00+00:00")
    queue = [_item(f"valve-{n}", "open_valve", {"duration_sec": 60}) for n in range(25)] + [close]
    receipts = []

    async def decision(_client, method, path, _tenant, json_body=None):
        if method == "GET" and "/recovery" in path:
            answer = {"items": []}
        elif method == "GET":
            assert "limit=10" in path, path
            rows = sorted(queue, key=lambda i: i is not close) if new_service else queue
            answer = {"items": rows[:10], **({"closes_first": True} if new_service else {})}
        else:
            answer = {}
            if path.endswith("/receipt"):
                receipts.append(json_body)
                [done] = [i for i in queue if i["execution_request_id"] in path]
                queue.remove(done)
        return SimpleNamespace(status_code=200, json=lambda: answer)

    monkeypatch.setattr(runtime, "_decision_request", decision)
    cycles = 0
    while not _wire() and cycles < 6:
        await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
        cycles += 1
    assert _wire() == ["CLOSE"]
    if new_service:  # a full page of held openings, and the service says no CLOSE is behind it
        await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
    held = [r["receipt_payload"]["reason"] for r in receipts if r["receipt_status"] == "failed"]
    if new_service:
        assert (cycles, held, len(queue)) == (1, [], 25), "held openings must stay queued"
    else:
        assert (cycles, held) == (3, ["killswitch_held_and_queue_full"] * 20)


async def test_held_openings_stay_queued_when_a_close_is_in_the_full_page(
    runtime, world, dispatch, monkeypatch
):
    """An older decision-service, a full page, and a CLOSE in view: nothing hides behind it."""
    tenant, _field, device = world
    await _seen(tenant, device)
    await _halt(tenant)
    monkeypatch.setattr(runtime, "_DISPATCH_FEED_LIMIT", 5)
    opens = [_item(f"valve-{n}", "open_valve", {"duration_sec": 60}) for n in range(4)]
    seen = await dispatch(tenant, *opens, _item(device, "close_valve", {}))
    assert _wire() == ["CLOSE"] and len(seen.claims) == len(seen.receipts) == 1


async def test_a_full_held_page_refuses_no_request_already_claimed(
    runtime, world, dispatch, monkeypatch
):
    """The held page is refused to see behind it. An OPEN on the recovery feed was sent, only its
    receipt is missing: "refused" would be false, and it is not on that page."""
    tenant, _field, device = world
    await _seen(tenant, device)
    sent = _item(device, "open_valve", {"duration_sec": 60})
    await dispatch(tenant, sent)
    await _halt(tenant)
    monkeypatch.setattr(runtime, "_DISPATCH_FEED_LIMIT", 5)
    opens = [_item(f"valve-{n}", "open_valve", {"duration_sec": 60}) for n in range(5)]
    seen = await dispatch(tenant, *opens, recovery=(sent,))
    assert seen.reasons == ["killswitch_held_and_queue_full"] * 5
    assert not any(sent["execution_request_id"] in path for path in seen.claims)


def _run_opening(device, field, number=2, **request):
    """One opening of a sealed automatic run (ADR-0060)."""
    payload = {"duration_sec": 60, "field_id": field, "run_opening": number}
    return _item(device, "open_valve", payload, execution_plan_id="plan-1", **request)


async def test_the_emergency_stop_refuses_an_opening_of_a_sealed_run_for_good(
    runtime, world, dispatch
):
    """It must not wait and open when the switch is released: the stop ended its run."""
    tenant, field, device = world
    await _seen(tenant, device)
    await _halt(tenant)
    single = _item(device, "open_valve", {"duration_sec": 60})
    seen = await dispatch(tenant, single, _run_opening(device, field))
    assert len(seen.claims) == 1, "an ordinary opening still waits in the queue"
    [receipt] = seen.receipts
    assert receipt["receipt_status"] == "failed"
    assert receipt["receipt_payload"]["reason"] == "killswitch:drill"
    assert receipt["receipt_payload"]["nothing_sent"] is True
    assert _wire() == [] and await _rows(tenant) == []


_STOP = (
    "INSERT INTO actuation_killswitch (tenant_id, scope, field_id, reason, active, engaged_at,"
    " expires_at) VALUES ($1::uuid, $2, $3, 'drill', $4, $5::timestamptz, $6::timestamptz)"
)


@pytest.mark.parametrize(
    ("scope", "of_field", "active", "after", "expired", "refused"),
    [
        ("tenant", None, False, 5, False, True),  # released before anybody looked
        ("tenant", None, True, 5, True, True),  # over by itself
        ("field", True, False, 5, False, True),
        ("field", False, False, 5, False, False),  # of another field
        ("tenant", None, False, -5, False, False),  # over before this opening was asked for
        ("tenant", None, True, -0.5, True, True),  # on when it was asked for, and over by itself
        ("tenant", None, True, -5, True, False),
        ("tenant", None, False, -0.5, True, False),  # released: nothing says that it was still on
    ],
)
async def test_a_stop_nobody_saw_still_ends_the_opening_it_followed(
    runtime, world, dispatch, scope, of_field, active, after, expired, refused
):
    """decision-service or this service was down while it was on. An ordinary opening has no run
    to end: it goes once the switch is released."""
    tenant, field, device = world
    await _seen(tenant, device)
    asked = datetime.now(UTC) - timedelta(seconds=30)
    engaged = asked + timedelta(seconds=after)
    where = None if of_field is None else field if of_field else "another-field"
    over = engaged + timedelta(seconds=1) if expired else None
    await _admin(_STOP, tenant, scope, where, active, engaged, over)
    seen = await dispatch(tenant, _run_opening(device, field, requested_at=asked.isoformat()))
    [receipt] = seen.receipts
    if refused:
        assert (receipt["receipt_status"], _wire()) == ("failed", [])
        assert "killswitch:drill" in receipt["receipt_payload"].values()
    else:
        assert (receipt["receipt_status"], _wire()) == ("accepted", ["OPEN"])


async def test_an_ordinary_opening_follows_a_released_stop(runtime, world, dispatch):
    tenant, field, device = world
    await _seen(tenant, device)
    asked = datetime.now(UTC) - timedelta(seconds=30)
    await _admin(_STOP, tenant, "tenant", None, False, asked + timedelta(seconds=5), None)
    payload = {"duration_sec": 60, "field_id": field}
    await dispatch(tenant, _item(device, "open_valve", payload, requested_at=asked.isoformat()))
    assert _wire() == ["OPEN"]


async def test_a_stop_engaged_and_released_at_the_last_moment_is_seen_at_the_broker(
    runtime, world, dispatch, monkeypatch
):
    tenant, field, device = world
    await _seen(tenant, device)
    item = _run_opening(device, field, requested_at=datetime.now(UTC).isoformat())

    async def water(*_a, **_k):  # the second verdict is asked at the broker
        if runtime._water_preopen_blocker.await_count == 2:
            await _admin(_STOP, tenant, "tenant", None, False, datetime.now(UTC), None)

    monkeypatch.setattr(runtime, "_water_preopen_blocker", AsyncMock(side_effect=water))
    seen = await dispatch(tenant, item)
    [receipt] = seen.receipts
    assert (receipt["receipt_status"], _wire()) == ("failed", [])
    assert "killswitch:drill" in receipt["receipt_payload"].values()


async def test_a_switch_nobody_can_read_leaves_the_runs_opening_waiting(
    runtime, world, dispatch, unreachable, monkeypatch
):
    """A database that is down is not an emergency stop: it must not end a run."""
    tenant, field, device = world
    monkeypatch.setattr(runtime, "_pool", unreachable)
    seen = await dispatch(tenant, _run_opening(device, field))
    assert (seen.claims, seen.receipts, _wire()) == ([], [], [])


@pytest.mark.parametrize("sent", [True, False])
async def test_the_emergency_stop_answers_an_opening_already_claimed(
    runtime, world, dispatch, sent
):
    """With a row of it the receipt says what happened; without one nothing was sent."""
    tenant, field, device = world
    await _seen(tenant, device)
    item = _run_opening(device, field)
    if sent:
        await dispatch(tenant, item)
        assert _wire() == ["OPEN"]
    item["claimed_at"] = "2026-12-23T08:00:01+00:00"
    await _halt(tenant)
    seen = await dispatch(tenant, recovery=(item,))
    [receipt] = seen.receipts
    said = receipt["receipt_payload"]
    assert _wire() == ["OPEN"] * sent
    if sent:
        assert (receipt["receipt_status"], said["published"]) == ("accepted", True)
    else:
        assert (receipt["receipt_status"], said["device_validation"]) == (
            "failed",
            "killswitch:drill",
        )
        assert said["nothing_sent"] is True


async def test_the_record_of_an_opening_keeps_its_number(runtime, world, dispatch):
    """The settlement of the run tells its openings apart by it."""
    tenant, field, device = world
    await _seen(tenant, device)
    await dispatch(tenant, _run_opening(device, field, 3))
    [row] = await _rows(tenant)
    recorded = json.loads(row["payload"])
    assert (recorded["run_opening"], recorded["execution_plan_id"]) == (3, "plan-1")


async def test_the_platform_is_told_which_opening_of_which_plan_is_asked_for(
    runtime, world, dispatch
):
    """Both names are decision-service's. What the requester wrote about the plan is not used."""
    tenant, field, device = world
    await _seen(tenant, device)
    ordinary = _item(
        device,
        "open_valve",
        {"duration_sec": 60, "field_id": field, "execution_plan_id": "plan-typed"},
    )
    for item, named in (
        (_run_opening(device, field), ("plan-1", 2)),
        (ordinary, (None, None)),
    ):
        runtime._water_preopen_blocker.reset_mock()
        await dispatch(tenant, item)
        asked = [call.kwargs for call in runtime._water_preopen_blocker.await_args_list]
        assert asked, "the opening was sent without the platform's verdict"
        assert {(q.get("execution_plan_id"), q.get("run_opening")) for q in asked} == {named}


@pytest.mark.parametrize("reason", [sealed_run.EVIDENCE_CHANGED, sealed_run.NOT_IN_FORCE])
async def test_an_opening_whose_run_no_longer_stands_is_refused_for_good(
    runtime, world, dispatch, monkeypatch, reason
):
    tenant, field, device = world
    await _seen(tenant, device)
    monkeypatch.setattr(runtime, "_water_preopen_blocker", AsyncMock(return_value=reason))
    seen = await dispatch(tenant, _run_opening(device, field))
    [receipt] = seen.receipts
    said = receipt["receipt_payload"]
    assert (receipt["receipt_status"], said["device_validation"]) == ("failed", reason)
    assert said["nothing_sent"] is True and _wire() == []


async def test_no_time_left_in_the_window_is_refused_and_proves_nothing_was_sent(
    runtime, world, dispatch
):
    """decision-service says so of an opening whose run was ended after it was claimed."""
    tenant, field, device = world
    await _seen(tenant, device)
    seen = await dispatch(
        tenant, _run_opening(device, field), claim={"plan_window_remaining_s": 0.0}
    )
    [receipt] = seen.receipts
    assert receipt["receipt_payload"]["reason"] == "duration_exceeds_plan_window"
    assert receipt["receipt_payload"]["nothing_sent"] is True and _wire() == []


async def test_a_full_page_with_an_unreadable_switch_says_so(
    runtime, world, dispatch, unreachable, monkeypatch
):
    """Nobody engaged the switch: the receipt must not say so."""
    tenant, _field, _device = world
    monkeypatch.setattr(runtime, "_pool", unreachable)
    monkeypatch.setattr(runtime, "_DISPATCH_FEED_LIMIT", 2)
    opens = [_item(f"valve-{n}", "open_valve", {"duration_sec": 60}) for n in range(2)]
    seen = await dispatch(tenant, *opens)
    assert seen.reasons == ["killswitch_unreadable_and_queue_full"] * 2 and _wire() == []


async def test_the_limits_of_a_cycle_in_production(runtime, world, monkeypatch):
    """The values the other tests replace. One page is the feed's maximum: a smaller one hides a
    CLOSE behind fewer openings when decision-service is an older one. Ten claims at a time: 30
    CLOSE requests to a decision-service that takes 0.1 s must not take 30 turns."""
    tenant, _field, device = world
    await _seen(tenant, device)
    source = (ROOT / "services" / "decision-service" / "main.py").read_text(encoding="utf-8")
    feed = source.split('@app.get("/v1/execution-requests")')[1].split("\n\n\n")[0]
    assert f"le={runtime._DISPATCH_FEED_LIMIT})" in feed
    assert 0 < runtime._DISPATCH_OPENS_BUDGET_SEC <= 10
    monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    closes = [_item(device, "close_valve", {}) for _ in range(30)]
    running = most = 0

    async def decision(_client, method, path, _tenant, json_body=None):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        items = closes if method == "GET" and "/recovery" not in path else []
        return SimpleNamespace(status_code=200, json=lambda: {"items": items})

    monkeypatch.setattr(runtime, "_decision_request", decision)
    await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
    assert most == 10 and _wire() == ["CLOSE"] * 30


async def test_a_step_on_a_silent_database_ends_within_the_production_bound(
    runtime, line, silenced, monkeypatch
):
    """The bound the service runs with (the tests above use a shorter one), and the cluster dedup
    store, which a rule's CLOSE waits for, is bounded by it too."""
    bound = runtime._DB_STEP_TIMEOUT_SEC
    await silenced()
    monkeypatch.setattr(runtime, "_DB_STEP_TIMEOUT_SEC", bound)
    start = asyncio.get_running_loop().time()
    async with asyncio.timeout(7):
        answer = await runtime._cluster_should_fire(str(uuid.uuid4()), "f", "valve", "close", 60)
    assert answer == (False, False)
    assert 4 < asyncio.get_running_loop().time() - start < 6


async def test_a_tenants_slow_openings_do_not_delay_another_tenants_cycle(runtime, monkeypatch):
    """One loop per tenant."""
    seen, blocked = [], asyncio.Event()

    async def once(_client, tenant_id, *, allowlist):
        seen.append(tenant_id)
        if tenant_id == "slow":
            await blocked.wait()

    monkeypatch.setattr(runtime, "run_dispatch_consumer_once", once)
    monkeypatch.setattr(runtime, "ACTUATOR_DISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runtime, "FEATURE_DISPATCH_ACTUATOR", "true")
    monkeypatch.setattr(runtime, "ACTUATOR_DISPATCH_TENANT_IDS", "slow,quick")
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "t" * 32)
    task = asyncio.create_task(runtime.dispatch_consumer_loop())
    await asyncio.sleep(0.3)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert seen.count("slow") == 1 and seen.count("quick") > 2, seen


# ── the identity of a dispatched CLOSE ──
@pytest.mark.parametrize("earlier", ["open_valve", "close_valve"])
async def test_a_dispatched_close_is_sent_under_a_key_already_used(
    runtime, world, dispatch, earlier
):
    """The requester reuses the idempotency key of an earlier command to the valve."""
    tenant, _field, device = world
    await _seen(tenant, device)

    def request(command: str, payload: dict) -> dict:
        item = _item(device, command, payload)
        item["command_payload"]["idempotency_key"] = "job-1"
        return item

    await dispatch(tenant, request(earlier, {"duration_sec": 60} if "open" in earlier else {}))
    _Broker.published.clear()
    close = request("close_valve", {})
    seen = await dispatch(tenant, close)
    assert _wire() == ["CLOSE"] and seen.receipts[0]["receipt_status"] == "accepted"
    assert json.loads(_Broker.published[0][1])["id"] == close["execution_request_id"]
    # The same request again (its receipt was lost) is recognised and not sent twice.
    again = await dispatch(tenant, close)
    assert _wire() == ["CLOSE"] and again.receipts[0]["receipt_status"] == "accepted"


async def test_a_close_whose_id_another_command_holds_is_still_sent(runtime, world):
    tenant, _field, device = world
    opened = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 60})
    before = await _rows(tenant)
    for command, payload in (("close_valve", {}), ("open_valve", {"duration_sec": 61})):
        queue = await runtime._prepare_publication(
            tenant_id=tenant,
            device_id=device,
            command=command,
            payload=payload,
            command_id=opened,
        )
        if command == "close_valve":
            assert queue.may_publish and queue.command_id.startswith("safestop_v1_")
            assert (queue.recorded, queue.reason) == (False, "emergency_close_without_queue")
        else:
            assert (queue.may_publish, queue.reason) == (False, "command_id_conflict")
    assert await _rows(tenant) == before


# ── the hold: which CLOSE ends it, on which clock, under which isolation ──
async def test_a_close_on_another_device_does_not_release_the_hold(runtime, world):
    tenant, _field, device = world
    await _opened(runtime, tenant, device)
    other = await _publish(runtime, tenant, "valve-other", "close_valve", {})
    assert (await _ack(runtime, tenant, "valve-other", other)).accepted
    refused = await _try_open(runtime, tenant, device)
    assert (refused.may_publish, refused.reason) == (False, "device_already_open")


@pytest.mark.parametrize("skew", [-120, 120])
async def test_the_publish_moment_is_the_databases(runtime, world, monkeypatch, skew):
    """A service clock two minutes off: the OPEN's publish is still on record after the CLOSE that
    came before it, so that CLOSE's late ack does not end the hold."""
    tenant, _field, device = world

    class _Skewed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=skew)

    monkeypatch.setattr(runtime, "datetime", _Skewed)
    earlier = await _publish(runtime, tenant, device, "close_valve", {})
    opened = await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 1800})
    conn = await asyncpg.connect(_ADMIN_DSN)
    try:
        off = await conn.fetchval(
            "SELECT extract(epoch FROM clock_timestamp() - published_at)::float8 "
            "FROM device_commands_log WHERE command_id = $1",
            opened,
        )
    finally:
        await conn.close()
    assert 0 <= off < 10, f"published_at is {off} s from the database clock"
    await _ack(runtime, tenant, device, earlier)
    assert (await _try_open(runtime, tenant, device)).reason == "device_already_open"


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
async def test_two_openings_publish_once_whatever_the_servers_default_isolation(
    runtime, world, monkeypatch, level
):
    """The second OPEN waits for the lock. Under a snapshot taken before the wait it would not see
    the row the first one committed, and both would be sent."""
    tenant, _field, device = world
    pool = await asyncpg.create_pool(
        _APP_DSN,
        min_size=2,
        max_size=4,
        server_settings={"default_transaction_isolation": level},
    )
    async with pool.acquire() as conn:
        assert await conn.fetchval("SHOW transaction_isolation") == level
    monkeypatch.setattr(runtime, "_pool", pool)
    try:
        answers = await asyncio.gather(*(_try_open(runtime, tenant, device) for _ in range(4)))
    finally:
        await pool.close()
    assert sorted(a.may_publish for a in answers) == [False, False, False, True], answers
    assert len([r for r in await _rows(tenant) if r["delivery_state"] == "queued"]) == 1


@pytest.mark.parametrize("row", ["an OPEN", "a CLOSE that is not repeated"])
async def test_the_queue_insert_is_durable_before_the_publish(runtime, world, monkeypatch, row):
    """On a server that defaults to asynchronous commit, the row that holds the next OPEN is
    still flushed before the caller may publish; so is the row that refuses an older one."""
    tenant, field, device = world
    rule = await _add_rule(tenant, field, device, "close_valve", {})
    pool = await asyncpg.create_pool(
        _APP_DSN, min_size=1, max_size=1, server_settings={"synchronous_commit": "off"}
    )
    monkeypatch.setattr(runtime, "_pool", pool)
    real, seen = runtime._set_tenant, []

    async def spy(conn, tenant_id):
        await real(conn, tenant_id)
        conn.add_query_logger(note)

    def note(record):
        seen.append(record.query)

    monkeypatch.setattr(runtime, "_set_tenant", spy)
    try:
        if row == "an OPEN":
            assert (await _try_open(runtime, tenant, device)).recorded
        else:
            # True: no CLOSE that was sent is on record. The row is written all the same.
            assert await runtime._ask_again(tenant, device, "close_valve", rule) is True
    finally:
        await pool.close()
    settings = [q for q in seen if "synchronous_commit" in q]
    assert settings and settings[0].split("=")[1].strip() == "on"
    [insert] = [i for i, q in enumerate(seen) if "INSERT INTO device_commands_log" in q]
    assert seen.index(settings[0]) < insert


# ── numbers JSON cannot carry ──
BAD = [float("nan"), float("inf"), {"deep": [1, float("-inf")]}, "a\ud800", ["\x00"], "\\\x00"]


@pytest.mark.parametrize(
    "bad", BAD, ids=["nan", "infinity", "nested", "surrogate", "nul", "backslash-nul"]
)
async def test_a_payload_json_cannot_carry(runtime, world, manual, bad):
    """An OPEN is refused with 422. A CLOSE needs none of its fields: the bad one is dropped, the
    answer names it, and the record holds the others: without a row, only this process would know
    of the CLOSE."""
    from fastapi import HTTPException

    tenant, _field, device = world
    await _seen(tenant, device)
    with pytest.raises(HTTPException) as refused:
        await manual(tenant, device, "open_valve", {"duration_sec": 60, "note": bad})
    assert refused.value.status_code == 422
    assert refused.value.detail["reason"] == "payload_not_storable_as_json"
    assert await _rows(tenant) == [] and _wire() == []

    out = await manual(tenant, device, "close_valve", {"note": bad, "by": "a\\u0000"})
    assert (out["sent"], out["queue_recorded"], out["dropped_fields"]) == (True, True, ["note"])
    [(_topic, raw)] = _Broker.published

    def no_constant(name):
        raise AssertionError(f"{name} on the wire")

    assert json.loads(raw, parse_constant=no_constant)["payload"] == {}
    [row] = await _rows(tenant)
    assert (row["delivery_state"], json.loads(row["payload"])) == ("published", {"by": "a\\u0000"})


@pytest.mark.parametrize("answer_takes, sent", [(0.0, 1), (2.2, 0)])
async def test_a_slow_claim_answer_uses_up_the_claim(
    runtime,
    world,
    dispatch,
    monkeypatch,
    answer_takes,
    sent,  # noqa: F811
):
    """decision-service may grant the claim at once and answer late: the claim is that old."""
    tenant, _field, device = world
    await _seen(tenant, device)
    monkeypatch.setattr(runtime, "OPEN_CLAIM_MAX_AGE_SEC", 2.0)

    class _Answer(dict):
        waited = False

        def __bool__(self):  # read by the fixture while it builds the answer to the claim
            if not self.waited:
                self.waited = True
                time.sleep(answer_takes)
            return True

    out = await dispatch(tenant, _item(device, "open", {"duration_sec": 60}), claim=_Answer())
    assert len(_Broker.published) == sent, out.receipts
    # An opening that gets as far as the broker replays its own claim once; a late one never asks.
    assert len(out.claims) == 1 + sent and len(set(out.claims)) == 1
