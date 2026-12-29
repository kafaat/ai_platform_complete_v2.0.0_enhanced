"""Nursery command and evidence owner. Must run inside platform_runtime.tenant_connection.

A farm row serializes physical tray transfers, defect reports and dispatches across
batches. Immutable events hold both input and the resulting projection. The client
cannot select the actor, tenant, event clock, inferred device, or projection.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from core import farm_operations_ledger as ledger
from core.authorization import Permission
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.command_store import CommandStore
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.idempotency import _idempotent
from shared.ai.structured_advisory import digest
from shared.nursery import economics, lifecycle, measurements
from shared.nursery.advice import advice

_OWNERS = {
    name: module for module in (lifecycle, measurements, economics) for name in module.COMMANDS
}
_REVIEW = {
    "resolve_rejection",
    "clear_hold",
    "release",
    "approve_calibration",
    "revoke_calibration",
    "withdraw_seed_certificate",
}


class NurseryCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    farm_id: str = Field(min_length=1, max_length=50, pattern=r"^[^\x00-\x1f\x7f]+$")
    nursery_batch_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._:-]+$")
    expected_revision: int = Field(ge=0, le=2**63 - 2)
    kind: str = Field(min_length=1, max_length=40)
    body: dict


def _permission(kind):
    if kind in _REVIEW:
        return Permission.DECISION_APPROVE
    if kind in economics.COMMANDS:
        return Permission.FINANCE_MANAGE
    if kind in {"transplant", "census"}:
        return Permission.FIELD_EDIT
    return Permission.INVENTORY_MANAGE


async def _scope(conn, user, farm, permission, *, write):
    await require_server_farm_scope(conn, user)
    if not allowed_on_server_farm(user, permission, farm):
        raise HTTPException(403, "nursery_access_denied")
    # Use the same lock order (farm, inventory or activity) for every command.
    sql = "SELECT 1 FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2"
    if not await conn.fetchval(
        sql + (" FOR UPDATE" if write else " FOR SHARE"), str(user.tenant_id), farm
    ):
        raise HTTPException(404, "nursery_farm_not_found")


async def _latest(conn, scope):
    row = await conn.fetchrow(
        """SELECT revision, snapshot FROM nursery_events
           WHERE tenant_id=$1::uuid AND farm_id=$2 AND batch_id=$3
           ORDER BY revision DESC LIMIT 1""",
        *scope,
    )
    if row:
        return row["revision"], json.loads(row["snapshot"])
    return 0, dict(zip(("tenant_id", "farm_id", "batch_id"), scope, strict=True))


async def _hydrate_tray(conn, scope, state, tray_id):
    # Read the last move across batches, including retirement and sanitization.
    item = await conn.fetchval(
        """SELECT snapshot->'trays'->($3::text) FROM nursery_events
           WHERE tenant_id=$1::uuid AND farm_id=$2
             AND payload ? 'tray_id' AND payload->>'tray_id'=$3
           ORDER BY event_id DESC LIMIT 1""",
        *scope[:2],
        tray_id,
    )
    if item:
        state.setdefault("trays", {})[tray_id] = json.loads(item)


async def _controls(conn, scope, state, at):
    """Farm-wide damage invalidates previous clearance even after a repair.

    A task is safe again only after repair and a subsequent completed inspection.
    Every affected batch needs an inspection after the last damage.
    """
    defects = await conn.fetch(
        """SELECT payload->>'task' AS task,
                  max(recorded_at) FILTER (WHERE payload->>'action'='damage') AS damaged,
                  max(recorded_at) FILTER (WHERE payload->>'action'='repair') AS repaired
           FROM nursery_events WHERE tenant_id=$1::uuid AND farm_id=$2 AND kind='maintenance'
           GROUP BY payload->>'task'""",
        *scope[:2],
    )
    gaps = []
    for row in defects:
        damage = row["damaged"]
        if not damage:
            continue
        fixed = row["repaired"]
        done = state.get("maintenance", {}).get(row["task"], {}).get("complete")
        if not fixed or fixed <= damage or not done or datetime.fromisoformat(done["at"]) <= fixed:
            gaps.append("farm_damage")
        if state.get("released_at") and datetime.fromisoformat(state["released_at"]) <= damage:
            state["released"] = 0

    withdrawn = await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM nursery_events
              WHERE tenant_id=$1::uuid AND snapshot->>'inventory_batch_id'=$2 AND kind='withdraw_seed_certificate'
              AND payload->>'certificate_ref'=$3)""",
        scope[0],
        state["inventory_batch_id"],
        state["certificate_ref"],
    )
    if withdrawn:
        gaps.append("seed_certificate_withdrawn")
    if state["certificate_expiry"] < at.date().isoformat():
        gaps.append("seed_certificate_expired")
    if state.get("calibrations"):
        revoked = await conn.fetch(
            """SELECT DISTINCT payload->>'certificate_id' AS cert FROM nursery_events
               WHERE tenant_id=$1::uuid AND farm_id=$2 AND kind='revoke_calibration'
                 AND payload->>'certificate_id'=ANY($3::text[])""",
            *scope[:2],
            list(state["calibrations"]),
        )
        for row in revoked:
            state["calibrations"][row["cert"]]["status"] = "revoked"
    gaps.extend(measurements.release_gaps(state, at))
    if (
        state.get("review")
        and state.get("released")
        and at >= datetime.fromisoformat(state["review"]["valid_until"])
    ):
        gaps.append("inspection_required")
    if gaps:
        state["released"] = 0
    return sorted(set(gaps))


async def _check_seed_certificate(conn, tenant, body, batch):
    # The caller already holds the tenant/lot lock. Serialize a certificate's
    # first use on different lots too. A new review can change the grade,
    # never the lot's identity. Quantities and sowing receipts vary by batch.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 1))",
        f"nursery:{tenant}:{body.certificate_ref}",
    )
    receipt = {key: batch[key] for key in ("item_id", "unit", "supplier", "batch_code")}
    receipt["expiry_date"] = batch["expiry_date"].isoformat()
    lot = {"crop_id": body.crop_id, "variety_id": body.variety_id, "inventory_receipt": receipt}
    certificate = body.model_dump(mode="json", exclude={"quantity", "evidence_ref"})
    if await conn.fetchval(
        """SELECT EXISTS (
               SELECT 1 FROM nursery_events
               WHERE tenant_id=$1::uuid AND kind='sow'
                 AND ((payload->>'inventory_batch_id'=$2 AND NOT snapshot @> $3::jsonb)
                   OR (payload->>'certificate_ref'=$4 AND NOT payload @> $5::jsonb))
           )""",
        tenant,
        body.inventory_batch_id,
        json.dumps(lot),
        body.certificate_ref,
        json.dumps(certificate, allow_nan=False),
    ):
        raise HTTPException(409, "seed_certificate_conflict")


async def _seed_stock(conn, scope, body, at, key):
    batch = await conn.fetchrow(
        """SELECT b.item_id, b.batch_code, b.supplier, b.expiry_date, coalesce(b.unit,i.unit) AS unit
           FROM inventory_batches b JOIN inventory_items i ON i.item_id=b.item_id AND i.tenant_id=b.tenant_id
           WHERE b.tenant_id=$1::uuid AND b.batch_id=$2 AND i.category='seed'
           AND b.received_at <= $3 AND b.expiry_date >= $3
           AND btrim(b.supplier) <> '' AND btrim(b.batch_code) <> ''
           FOR UPDATE OF b FOR SHARE OF i""",
        scope[0],
        body.inventory_batch_id,
        at.date(),
    )
    if not batch or batch["unit"] not in {"unit", "seed", "seeds"}:
        raise HTTPException(409, "verified_counted_seed_lot_required")
    await _check_seed_certificate(conn, scope[0], body, batch)
    line = ledger.InventoryDeductionLine(
        body.inventory_batch_id, batch["item_id"], batch["unit"], Decimal(body.quantity)
    )
    try:
        (receipt,) = await ledger.apply_inventory_deduction(
            conn, tenant_id=scope[0], operation_id=str(key), plan=[line]
        )
    except ledger.InventoryDeductionRefused as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    return dict(
        receipt,
        batch_code=batch["batch_code"],
        supplier=batch["supplier"],
        expiry_date=batch["expiry_date"].isoformat(),
    )


async def _activity(conn, scope, planting):
    # The planting is an existing, completed field activity, never another
    # consumption of the original stock. Only a count of seedlings is accepted.
    row = await conn.fetchrow(
        """SELECT a.version,a.details,a.input_journal,a.performed_on
           FROM activities a JOIN fields f USING(tenant_id,field_id)
           JOIN seasons s ON s.tenant_id=a.tenant_id AND s.field_id=a.field_id AND s.season_id=a.season_id
           WHERE a.tenant_id=$1::uuid AND f.farm_id=$2 AND a.activity_id=$3
             AND a.field_id=$4 AND a.season_id=$5 AND a.status='done' AND a.activity_type='planting'
           FOR SHARE OF a,f,s""",
        *scope[:2],
        planting["evidence_ref"],
        planting["field_id"],
        planting["season_id"],
    )
    if row:
        details = json.loads(row["details"])
        journal = json.loads(row["input_journal"])
        if (
            isinstance(details, dict)
            and type(details.get("quantity")) in (int, float)
            and details["quantity"] == planting["quantity"]
            and details.get("unit") == "seedlings"
            and details.get("nursery_batch_id") == scope[2]
            and not details.get("inventory_batch_id")
            and not any(
                item.get("inventory_batch_id") for item in journal if isinstance(item, dict)
            )
            and row["performed_on"] is not None
        ):
            return row["version"], row["performed_on"]
    raise HTTPException(409, "planting_evidence_mismatch")


async def _check_plantings(conn, scope, state):
    for planting in state.get("plantings", {}).values():
        version, _ = await _activity(conn, scope, planting)
        if version != planting["activity_version"]:
            raise HTTPException(409, "planting_evidence_changed")


def _receipt(batch, revision, request_id):
    return {
        "batch_id": batch,
        "revision": revision,
        "request_id": str(request_id),
        "persisted": True,
    }


async def _remaining(conn, scope, line, *, adding=False):
    rows = await conn.fetch(
        """SELECT payload FROM nursery_events
            WHERE tenant_id=$1::uuid AND farm_id=$2 AND kind='cost'
              AND payload->>'pool_ref'=$3""",
        *scope[:2],
        line["pool_ref"],
    )
    charges = [json.loads(row["payload"]) for row in rows]
    if adding:
        charges.append(line)
    try:
        return economics.unallocated(line, charges)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


async def _balances(conn, scope, state):
    shared = {
        line["pool_ref"]: line
        for line in state.get("economics", {}).get("costs", [])
        if line.get("pool_ref")
    }
    return {ref: str(await _remaining(conn, scope, line)) for ref, line in shared.items()}


def _independent(state, actor):
    checks = [row["complete"] for row in state["maintenance"].values()]
    checks.extend(state["measurements"].values())
    checks.extend(state.get("lux_by_location", {}).values())
    checks.extend(t["tray_use"] for t in state["trays"].values() if t["status"] == "active")
    return all(row["actor"].casefold() != actor.casefold() for row in checks)


async def append(conn, user, req: NurseryCommand, idem, *, deduct):
    if not idem:
        raise HTTPException(428, "nursery_idempotency_key_required")
    key = UUID(idem)
    owner = _OWNERS.get(req.kind)
    if owner is None:
        raise HTTPException(422, "unknown_nursery_command")
    try:
        body = owner.COMMANDS[req.kind].model_validate(req.body)
    except ValidationError as exc:
        raise HTTPException(422, "invalid_nursery_payload") from exc
    actor = str(user.user_id)
    scope = (str(user.tenant_id), req.farm_id, req.nursery_batch_id)
    await _scope(conn, user, scope[1], _permission(req.kind), write=True)
    raw = body.model_dump(mode="json", exclude_none=True)

    # Reserve the same key as every other farm operation in this transaction.
    async def persist():
        return await _record(conn, scope, actor, req, key, owner, body, raw, deduct)

    return await _idempotent(
        CommandStore(None, conn=conn),
        str(key),
        persist,
        command_type="farm_ledger.nursery.append",
        actor_id=actor,
        tenant_id=scope[0],
        payload={"batch_id": scope[2]},
        request_digest=digest([scope, actor, req.expected_revision, req.kind, raw]),
    )


async def _record(conn, scope, actor, req, key, owner, body, raw, deduct):
    previous = await conn.fetchrow(
        """SELECT actor_id,farm_id,batch_id,revision,kind,payload FROM nursery_events
           WHERE tenant_id=$1::uuid AND request_id=$2""",
        scope[0],
        key,
    )
    if previous:
        if (
            previous["actor_id"],
            previous["farm_id"],
            previous["batch_id"],
            previous["revision"],
            previous["kind"],
            json.loads(previous["payload"]),
        ) != (actor, *scope[1:], req.expected_revision + 1, req.kind, raw):
            raise HTTPException(409, "nursery_idempotency_conflict")
        return _receipt(scope[2], previous["revision"], key)

    revision, state = await _latest(conn, scope)
    if req.expected_revision != revision:
        raise HTTPException(409, "nursery_revision_conflict")
    at = (await conn.fetchval("SELECT clock_timestamp()")).astimezone(UTC)
    if req.kind != "sow" and revision == 0:
        raise HTTPException(409, "sow_first")
    if req.kind == "sow" and not deduct:
        raise HTTPException(409, "inventory_deduction_disabled")
    if req.kind.startswith("tray_"):
        await _hydrate_tray(conn, scope, state, body.tray_id)
    if req.kind in {
        "withdraw_seed_certificate",
        "sow",
        "release",
        "clear_hold",
        "dispatch",
        "sale",
        "free",
        "transfer",
        "close",
        "transplant",
    }:
        # A seed lot can supply several farms. Serialize withdrawals across them.
        lot = body.inventory_batch_id if req.kind == "sow" else state["inventory_batch_id"]
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"nursery:{scope[0]}:{lot}"
        )
    if req.kind in {"release", "dispatch", "clear_hold"}:
        if req.kind != "dispatch":
            state["released"] = 0
        if gaps := await _controls(conn, scope, state, at):
            raise HTTPException(409, {"reason": "nursery_inspection_incomplete", "gaps": gaps})
        if req.kind != "dispatch" and not _independent(state, actor):
            raise HTTPException(409, "independent_review_required")
    if req.kind in {"sale", "free", "transfer", "close", "transplant"}:
        if state.get("hold"):
            raise HTTPException(409, "batch_on_hold")
        gaps = await _controls(conn, scope, state, at)
        calibration_withdrawn = any(
            state["calibrations"][row["certificate_id"]]["status"] == "revoked"
            for row in state.get("measurements", {}).values()
        )
        if "seed_certificate_withdrawn" in gaps or calibration_withdrawn:
            raise HTTPException(409, "withdrawn_evidence")
    if req.kind == "cost" and raw.get("pool_ref"):
        await _remaining(conn, scope, raw, adding=True)
    if req.kind == "close" and any(
        Decimal(x) for x in (await _balances(conn, scope, state)).values()
    ):
        raise HTTPException(409, "shared_expense_unallocated")
    if req.kind in {"census", "transplant", "close"}:
        await _check_plantings(conn, scope, state)
    try:
        owner.apply(state, req.kind, body, actor, at)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

    if req.kind in {"release", "clear_hold"}:
        state["review"] = {
            "checklist": "NUR-11.v1",
            "revision": revision,
            "at": at.isoformat(),
            "reviewer": actor,
            "evidence_ref": body.evidence_ref,
            "valid_until": (at + measurements.FRESHNESS).isoformat(),
        }
    if req.kind == "sow":
        if "seed_certificate_withdrawn" in await _controls(conn, scope, state, at):
            raise HTTPException(409, "seed_certificate_withdrawn")
        state["inventory_receipt"] = await _seed_stock(conn, scope, body, at, key)
    if req.kind == "transplant":
        planting = state["plantings"][body.planting_id]
        version, day = await _activity(conn, scope, planting)
        planting.update(activity_version=version, performed_on=day.isoformat())
        try:
            lifecycle.validate_planting_dates(state, body.shipment_id, at.date())
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    inserted = await conn.fetchval(
        """INSERT INTO nursery_events (tenant_id,farm_id,batch_id,revision,request_id,
                 actor_id,recorded_at,kind,payload,snapshot)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb)
           ON CONFLICT DO NOTHING RETURNING revision""",
        *scope,
        revision + 1,
        key,
        actor,
        at,
        req.kind,
        json.dumps(raw, allow_nan=False),
        json.dumps(state, allow_nan=False),
    )
    # A conflict must abort the whole tenant transaction, including a sow deduction.
    if not inserted:
        raise HTTPException(409, "nursery_duplicate_reference")
    return _receipt(scope[2], inserted, key)


async def read(conn, user, farm, batch, compare_to=None):
    if not farm or not batch:
        raise HTTPException(422, "farm_and_nursery_batch_required")
    await _scope(conn, user, farm, Permission.INVENTORY_VIEW, write=False)
    finance = allowed_on_server_farm(user, Permission.FINANCE_MANAGE, farm)
    if compare_to and not finance:
        raise HTTPException(403, "nursery_finance_permission_required")
    scope = (str(user.tenant_id), farm, batch)
    revision, state = await _latest(conn, scope)
    if not revision:
        raise HTTPException(404, "nursery_batch_not_found")
    await _check_plantings(conn, scope, state)
    at = (await conn.fetchval("SELECT clock_timestamp()")).astimezone(UTC)
    gaps = await _controls(conn, scope, state, at)
    metrics = economics.metrics(state) if finance else None
    result = {
        "revision": revision,
        "state": state,
        "gaps": gaps,
        "advice": advice(state, at, gaps, metrics),
    }
    if finance:
        result["metrics"] = metrics
        result["unallocated_expenses"] = await _balances(conn, scope, state)
    else:
        state.pop("economics", None)
    if compare_to:
        other = (*scope[:2], compare_to)
        other_revision, baseline = await _latest(conn, other)
        if not other_revision:
            raise HTTPException(404, "nursery_batch_not_found")
        await _check_plantings(conn, other, baseline)
        try:
            result["comparison"] = economics.compare(baseline, state)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result["baseline_revision"] = other_revision
    return result
