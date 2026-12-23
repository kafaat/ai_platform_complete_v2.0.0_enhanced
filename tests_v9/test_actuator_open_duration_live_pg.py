"""ACTUATOR-OPEN-WITHOUT-DURATION-01 — the rules path on a live PostgreSQL, as the restricted role.

The rules engine is the one path that reads the opening command from the database
(``automation_rules.action_payload``, jsonb) and writes its outcome back
(``device_commands_log``). Measured here with the real pool (``TEST_DATABASE_URL``, NOSUPERUSER
NOBYPASSRLS), the real registry, the real kill-switch read and the real queue writers; only the
broker is replaced by a recorder:

* a rule that opens without a duration is recorded ``rejected`` (with its reason) and leaves no
  ``queued`` row and nothing on the broker;
* a rule with a bounded duration is queued, published, and the v2 message carries
  ``payload.duration_ms`` — the field the firmware closes the valve by. asyncpg returns jsonb as
  text; before this change every rule payload reached the wire check as a string and raised;
* a close rule is published while a tenant kill switch is engaged; an opening one is held.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import types
import uuid
from pathlib import Path

import pytest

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


async def _add_rule(tenant: str, field: str, device: str, command: str, payload: dict) -> str:
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        return str(
            await admin.fetchval(
                """INSERT INTO automation_rules
                     (tenant_id, field_id, name, trigger_sensor, trigger_operator,
                      trigger_threshold, action_device, action_command, action_payload)
                   VALUES ($1::uuid, $2, 'r', 'soil_moisture', '>', 10, $3, $4, $5::jsonb)
                   RETURNING rule_id""",
                tenant,
                field,
                device,
                command,
                json.dumps(payload),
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
                "SELECT rule_id::text, command, status, payload, command_id, delivery_state "
                "FROM device_commands_log ORDER BY sent_at"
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
    # A CLOSE is never refused by this rule, and once sent the valve may open again.
    await _publish(runtime, tenant, device, "close_valve", {})
    assert (await _try_open(runtime, tenant, device)).may_publish


async def test_an_open_whose_duration_elapsed_does_not_hold_the_next(runtime, world):
    tenant, _field, device = world
    first = await _publish(runtime, tenant, device, "open", {"duration_sec": 30})
    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        # Seed the clock as the owner: published ten minutes ago, so its 30 s have elapsed.
        await admin.execute(
            "UPDATE device_commands_log SET published_at = now() - interval '10 minutes' "
            "WHERE tenant_id = $1::uuid AND command_id = $2",
            tenant,
            first,
        )
    finally:
        await admin.close()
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
