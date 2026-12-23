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

import asyncio
import importlib
import importlib.util
import itertools
import json
import os
import sys
import types
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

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
    monkeypatch.setattr(runtime, "_REGISTRY_READ_TIMEOUT_SEC", 0.2)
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
    monkeypatch.setattr(runtime, "_REGISTRY_READ_TIMEOUT_SEC", 0.3)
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


# ── the decision dispatch consumer on the real registry, switch and queue ──
@pytest.fixture
def dispatch(runtime, monkeypatch):
    """One consumer cycle over ``items``; decision-service's HTTP answers are the test's."""
    monkeypatch.setattr(runtime, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)

    async def run(tenant: str, *items: dict) -> SimpleNamespace:
        seen = SimpleNamespace(claims=[], receipts=[], processed=0)

        async def decision(_client, method, path, _tenant, json_body=None):
            answer = {}
            if method == "GET":
                answer = {"items": [] if "/recovery" in path else list(items)}
            elif path.endswith("/claim"):
                seen.claims.append(path)
            elif path.endswith("/receipt"):
                seen.receipts.append(json_body)
            return SimpleNamespace(status_code=200, json=lambda: answer)

        monkeypatch.setattr(runtime, "_decision_request", decision)
        seen.processed = await runtime.run_dispatch_consumer_once(None, tenant, allowlist={"low"})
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
    await _publish(runtime, tenant, device, "open_valve", {"duration_sec": 600})
    await _add_rule(tenant, field, device, "close_valve", {})
    await _add_rule(tenant, field, device, "open_valve", {"duration_sec": 90})
    out = await runtime.evaluate_rules("soil_moisture", 42.0, tenant, field)
    by = {o["command"]: o for o in out}
    assert by["close_valve"]["sent"] is True
    assert by["open_valve"]["reason"] == "device_already_open"
    assert [json.loads(raw)["cmd"] for _t, raw in _Broker.published] == ["CLOSE"]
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
