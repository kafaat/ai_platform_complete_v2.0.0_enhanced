"""v307 producer calls. No runtime grants are added and no actuator is called."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import HTTPException


@asynccontextmanager
async def platform_caller(conn, tenant):
    """Keep the caller role inside a savepoint so a failed call restores it too."""
    async with conn.transaction():
        previous, bound = await conn.fetchrow(
            "SELECT current_setting('role'), current_setting('app.current_tenant',true)"
        )
        if not tenant or bound != str(tenant):
            raise PermissionError("owner_call_tenant_mismatch")
        await conn.execute("SET LOCAL ROLE sahool_r27_call_platform")
        yield
        await conn.execute("SELECT set_config('role',$1::text,true)", previous)


def _decode(value):
    return json.loads(value) if isinstance(value, str) else value


def _conflict():
    raise HTTPException(409, "command_identity_conflict")


async def _lock_batch(conn, kind, keys):
    """Acquire in a stable order, including a duplicate replay in reverse order."""
    if len(set(keys)) != len(keys) or any(not isinstance(k, str) or not k.strip() for k in keys):
        _conflict()
    for key in sorted(keys):
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1::text,0))", kind + ":" + key
        )


async def previous_plan(conn, tenant, field, plan):
    """An identical retry returns its original plan. Never link it to a new empty plan."""
    commands = plan.get("commands") or []
    if not commands:
        return None
    keys = [cmd.get("idempotency_key") for cmd in commands]
    await _lock_batch(conn, "outbox", keys)
    rows = await conn.fetch(
        """SELECT o.execution_plan_id, o.idempotency_key, o.command_id, o.actuator_type,
                  o.protocol, o.target_id, o.command, o.field_id, p.recommendation_id,
                  p.source_state_id, p.mode, p.status, p.safety_gate, p.verification_plan,
                  (SELECT count(*) FROM actuator_command_outbox a
                   WHERE a.tenant_id=$1 AND a.execution_plan_id=p.id) AS n
             FROM actuator_command_outbox o JOIN autonomous_execution_plan p
               ON p.id=o.execution_plan_id AND p.tenant_id=o.tenant_id AND p.field_id=o.field_id
            WHERE o.tenant_id=$1 AND o.idempotency_key=ANY($2::text[])""",
        tenant,
        keys,
    )
    if not rows:
        return None
    if len(rows) != len(commands) or len({r["execution_plan_id"] for r in rows}) != 1:
        _conflict()
    by_key = {c["idempotency_key"]: c for c in commands}
    for row in rows:
        cmd = by_key[row["idempotency_key"]]
        if (
            row["field_id"] != field
            or row["n"] != len(commands)
            or any(
                row[k] != str(cmd.get(k))
                for k in ("command_id", "actuator_type", "protocol", "target_id")
            )
            or any(
                row[k] != str(plan.get(k))
                for k in ("recommendation_id", "source_state_id", "mode", "status")
            )
            or _decode(row["command"]) != cmd.get("command")
            or _decode(row["safety_gate"]) != plan.get("safety_gate", {})
            or _decode(row["verification_plan"]) != plan.get("verification_plan", {})
        ):
            _conflict()
    return rows[0]["execution_plan_id"]


async def enqueue_command(conn, tenant, field, plan_id, cmd):
    async with platform_caller(conn, tenant):
        await conn.execute(
            "SELECT public.write_actuator_command_outbox_enqueue("
            "$1::uuid,$2::uuid,$3::uuid,$4::text,$5::text,$6::text,$7::text,$8::jsonb,$9::text)",
            tenant,
            field,
            plan_id,
            str(cmd["command_id"]),
            str(cmd["actuator_type"]),
            str(cmd["protocol"]),
            str(cmd["target_id"]),
            json.dumps(cmd["command"], allow_nan=False),
            cmd["idempotency_key"],
        )
    # A conflicting global idempotency key may belong to a different tenant. The
    # function uses ON CONFLICT DO NOTHING. No receipt here means no local commit.
    if not await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM actuator_command_outbox
               WHERE tenant_id=$1 AND field_id=$2 AND execution_plan_id=$3
                 AND command_id=$4 AND idempotency_key=$5)""",
        tenant,
        field,
        plan_id,
        cmd["command_id"],
        cmd["idempotency_key"],
    ):
        _conflict()


async def record_dispatches(conn, tenant, field, execution, batch):
    """Keep terminal and claimed dispatches immutable on a producer replay."""
    results = batch.get("results") or []
    await _lock_batch(conn, "dispatch:" + str(tenant), [r.get("envelope_id") for r in results])
    for result in results:
        expected = (
            field,
            execution["execution_id"],
            batch["dispatch_batch_id"],
            result["command_id"],
            result["protocol"],
            result["target_id"],
        )
        previous = await conn.fetchrow(
            """SELECT field_id, execution_id, dispatch_batch_id, command_id, protocol, target_id
                 FROM iot_command_dispatch WHERE tenant_id=$1 AND envelope_id=$2""",
            tenant,
            result["envelope_id"],
        )
        if previous:
            if tuple(previous) != expected:
                _conflict()
            continue
        async with platform_caller(conn, tenant):
            await conn.execute(
                "SELECT public.write_iot_command_dispatch_dispatch("
                "$1::uuid,$2::uuid,$3::text,$4::text,$5::text,$6::text,$7::text,$8::text,"
                "$9::text,$10::boolean,$11::text,$12::jsonb,$13::jsonb)",
                tenant,
                field,
                execution["execution_id"],
                batch["dispatch_batch_id"],
                result["envelope_id"],
                result["command_id"],
                result["protocol"],
                result["target_id"],
                result["status"],
                bool(result.get("physical_effect")),
                result.get("reason"),
                json.dumps(result.get("adapter_receipt") or {}, allow_nan=False),
                json.dumps(result.get("verification_contract") or {}, allow_nan=False),
            )
    return len(results)
