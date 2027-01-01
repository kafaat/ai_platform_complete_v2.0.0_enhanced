"""Single governed entry point: intent → authoritative resolution → atomic reservation intent.

Shared-aquifer share (IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01): when the target's field
draws on a well (``aquifer_allocation_blocker``), the path's origin ``source`` node carries
the aquifer budget and the adapter receives ``aquifer_period_budget_resolver`` with the
planned ``budget_digest``; approved budgets only. A known well origin without a field
assignment is refused. Non-well origins reserve as before.
Everything here before the adapter is a read on the caller's tenant-scoped connection; the
adapter's ``activation_guard`` still precedes every tenant GUC, lock and write.

The second half is what manual and automatic irrigation share around that entry point and around
``settle_aquifer_reservation`` (v298). It owns no table, no lifecycle and no policy:
``irrigation_manual_execution`` and ``irrigation_automatic_reservation`` keep their own states,
refusal types and names (``reason_prefix``), so neither path changes the other's.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from functools import partial
from typing import Any
from uuid import UUID

from api.canonical_well_capability import AQUIFER_ALLOCATION_UNVERIFIED
from api.irrigation_activation_gate import activation_guard as build_activation_guard
from api.irrigation_authoritative_resolver import resolve_authoritative_intent
from api.irrigation_reservation_adapter import (
    CapacityNotAdmissible,
    ExecutionRequestPort,
    ReservationOutcome,
    reserve_and_request_dispatch_db,
)
from api.irrigation_source_binding import (
    aquifer_allocation_blocker,
    aquifer_period_budget_resolver,
    remaining_aquifer_allocation,
)

# A management zone's field (v14). Several rows of one zone must agree on a single field.
ZONE_FIELD_SQL = """
SELECT DISTINCT field_id FROM management_zones
WHERE tenant_id = $1::uuid AND zone_id = $2
LIMIT 2
"""

# Lock the binding first, then read the current source type in a fresh statement.
LOCK_ORIGIN_NODE_SQL = """
SELECT water_source_id FROM irrigation_hydraulic_nodes
WHERE tenant_id = $1 AND project_id = $2 AND id = $3 AND node_type = $4
FOR SHARE
"""

LOCK_ORIGIN_SOURCE_SQL = """
SELECT source_type FROM irrigation_water_sources
WHERE tenant_id = $1 AND id = $2
FOR SHARE
"""


async def _target_field_id(conn: Any, *, tenant_id: UUID, target_type: str, target_id: str) -> str:
    if target_type == "field":
        return target_id
    if target_type == "management_zone":
        rows = await conn.fetch(ZONE_FIELD_SQL, str(tenant_id), target_id)
        if len(rows) == 1 and rows[0]["field_id"]:
            return str(rows[0]["field_id"])
    raise ValueError("AQUIFER_TARGET_FIELD_UNRESOLVED")


async def _validate_unbudgeted_origin(
    conn: Any,
    tenant_id: UUID,
    project_id: UUID,
    origin_id: UUID,
    origin_type: str,
    *,
    field_id: str,
    start: datetime,
    end: datetime,
) -> None:
    # PostgreSQL holds these locks through the caller's commit. Protect both the
    # node's source ID and the linked source's classification from concurrent edits.
    node = await conn.fetchrow(LOCK_ORIGIN_NODE_SQL, tenant_id, project_id, origin_id, origin_type)
    if node is None:
        raise ValueError("WATER_SOURCE_BINDING_UNRESOLVED")
    source_id = node["water_source_id"]
    if source_id is not None:
        source_type = await conn.fetchval(LOCK_ORIGIN_SOURCE_SQL, tenant_id, source_id)
        if source_type is None:
            raise ValueError("WATER_SOURCE_BINDING_UNRESOLVED")
        if source_type == "well":
            raise ValueError("AQUIFER_FIELD_SOURCE_BINDING_REQUIRED")
    # The activation round trip and advisory-lock wait may have changed the field
    # binding since initial resolution. Never admit a newly budgeted field using
    # the previously unbudgeted resource set.
    blocker = await aquifer_allocation_blocker(
        conn, field_id, tenant_id=str(tenant_id), start=start, end=end
    )
    if blocker == AQUIFER_ALLOCATION_UNVERIFIED:
        raise ValueError("AQUIFER_FIELD_SOURCE_BINDING_REQUIRED")
    if blocker is not None:
        raise ValueError("WATER_SOURCE_BINDING_UNRESOLVED")


async def reserve_authoritative_intent(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    target_type: str,
    target_id: str,
    target_version_id: str,
    requested_start: datetime,
    requested_end: datetime,
    requested_flow_m3h: Decimal,
    execution_ref_type: str,
    execution_ref_id: str,
    calculation_model_version: str,
    execution_port: ExecutionRequestPort,
    correlation_id: UUID,
    activation_guard=None,
    aquifer_budget_digest: str | None = None,
    idempotency_key: str | None = None,
    opening_flow_m3h: Decimal | None = None,
) -> ReservationOutcome:
    """Reserve one target's resolved path; a well field also charges its aquifer share.

    ``aquifer_budget_digest`` is the ``budget_digest`` of the ``remaining_aquifer_allocation``
    view the plan was made from. It is required when the field draws on a well
    (``AQUIFER_BUDGET_DIGEST_REQUIRED``) and ignored otherwise.
    ``idempotency_key`` defaults to the adapter's ``<ref type>:<ref id>``; a caller that may
    reserve again for one execution after an earlier reservation was released names its own.
    ``opening_flow_m3h``: see ``reserve_and_request_dispatch_db``.
    Unless explicitly injected by an internal test, use the existing owner activation
    adapter; it reads the enforcement flag fresh and refuses before reservation writes.
    """
    resolved = await resolve_authoritative_intent(
        conn,
        tenant_id=tenant_id,
        project_id=project_id,
        target_type=target_type,
        target_id=target_id,
        target_version_id=target_version_id,
        at_time=requested_start,
        requested_end=requested_end,
        requested_flow_m3h=requested_flow_m3h,
    )
    field_id = await _target_field_id(
        conn, tenant_id=tenant_id, target_type=target_type, target_id=target_id
    )
    blocker = await aquifer_allocation_blocker(
        conn, field_id, tenant_id=str(tenant_id), start=requested_start, end=requested_end
    )
    # DECISION-02: no water is reserved, for a manual or an automatic execution, from a source
    # that the planning gate blocks for quality now.
    from api.irrigation_runtime_orchestrator import water_quality_action_blocker

    if hazard := await water_quality_action_blocker(
        conn, tenant_id=str(tenant_id), field_id=field_id, wait_for_writers=False
    ):
        raise ValueError(hazard)
    resources = resolved.resources
    resolve_budget = None
    validate_locked_resources = None
    if blocker == AQUIFER_ALLOCATION_UNVERIFIED:
        if not isinstance(aquifer_budget_digest, str) or not aquifer_budget_digest.strip():
            raise ValueError("AQUIFER_BUDGET_DIGEST_REQUIRED")
        # The path runs origin → terminal: the origin is the only node that may carry it.
        if not resolved.node_types or resolved.node_types[0] != "source":
            raise ValueError("AQUIFER_BUDGET_NODE_NOT_SOURCE")
        resources = (
            replace(resources[0], requires_period_volume_budget=True),
            *resources[1:],
        )
        resolve_budget = aquifer_period_budget_resolver(
            tenant_id=str(tenant_id),
            field_id=field_id,
            start=requested_start,
            end=requested_end,
            expected_budget_digest=aquifer_budget_digest,
            allow_synthetic=False,
        )
    elif blocker is not None:
        # "water_source_binding_unresolved": no tenant scope or a failed read — never guess.
        raise ValueError("WATER_SOURCE_BINDING_UNRESOLVED")
    elif resolved.node_types:
        validate_locked_resources = partial(
            _validate_unbudgeted_origin,
            conn,
            tenant_id,
            project_id,
            resolved.path_node_ids[0],
            resolved.node_types[0],
            field_id=field_id,
            start=requested_start,
            end=requested_end,
        )
    return await reserve_and_request_dispatch_db(
        conn,
        tenant_id=tenant_id,
        project_id=project_id,
        requested_start=requested_start,
        requested_end=requested_end,
        resources=resources,
        execution_ref_type=execution_ref_type,
        execution_ref_id=execution_ref_id,
        calculation_model_version=calculation_model_version,
        execution_port=execution_port,
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
        canonical_hydraulic_capability_id=resolved.capability_id,
        capability_digest=resolved.capability_digest,
        activation_guard=(
            activation_guard if activation_guard is not None else build_activation_guard()
        ),
        validate_locked_resources=validate_locked_resources,
        resolve_period_volume_budget=resolve_budget,
        opening_flow_m3h=opening_flow_m3h,
    )


# ── what an execution does around that entry point, manual or automatic ─────────────────────
RESERVATION_FLOW_PLACES = Decimal("0.0001")  # irrigation_resource_reservations numeric(14,4)

FIELD_TARGET_BINDING_SQL = """
SELECT DISTINCT project_id, target_version_id FROM irrigation_target_bindings
WHERE tenant_id = $1::uuid AND target_type = 'field' AND target_id = $2
  AND valid_from < $4 AND (valid_to IS NULL OR valid_to > $3)
LIMIT 2
"""

# The execution's reservation rows, locked in a stable order, with the aquifer each was charged.
_EXECUTION_RESERVATIONS_SQL = """
SELECT r.reservation_id, r.evaluation_id, r.state, r.reserved_flow_m3h,
       lower(r.active_interval) AS starts_at, upper(r.active_interval) AS ends_at,
       r.aquifer_settled_proven_m3, r.aquifer_settled_budget_id,
       e.derating_factors -> 'period_volume_budgets'
         -> (r.resource_node_id::text) ->> 'shared_resource_id' AS shared_resource_id
FROM irrigation_resource_reservations r
JOIN hydraulic_capacity_evaluations e
  ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
WHERE r.tenant_id = $1::uuid AND r.execution_ref_type = '{ref_type}'
  AND r.execution_ref_id = $2
ORDER BY r.reservation_id
FOR UPDATE OF r
"""
# One fixed statement per caller; the reference type is never a runtime value.
EXECUTION_RESERVATIONS_SQL = {
    ref_type: _EXECUTION_RESERVATIONS_SQL.replace("{ref_type}", ref_type)
    for ref_type in ("manual_execution", "execution_request")
}


class ExecutionReservationPort:
    """The reservation adapter's request port for an execution that needs no outbox intent.

    The execution that consumes the reservation already exists (a manual execution) or is
    requested from decision-service by its own governed route (a dispatch authorization), so the
    port writes nothing and the returned reference only names that execution.
    """

    def __init__(self, kind: str) -> None:
        self._kind = kind

    async def request_dispatch(self, conn: Any, *, execution_ref_id: str, **_: Any) -> str:
        return f"{self._kind}:{execution_ref_id}"

    async def mark_dispatch_failed(self, conn: Any, **_: Any) -> None:
        return None


def flow_over_window(volume_m3: Any, start: datetime, end: datetime) -> Decimal:
    """The volume spread over the window, rounded UP to the column's precision.

    The reserved volume is never below the plan (and exceeds it by < 1e-4 m³/h × window).
    """
    hours = Decimal(str((end - start).total_seconds())) / Decimal(3600)
    return (Decimal(str(volume_m3)) / hours).quantize(
        RESERVATION_FLOW_PLACES, rounding=ROUND_CEILING
    )


def reserved_m3(reservation: Any) -> Decimal:
    seconds = Decimal(str((reservation["ends_at"] - reservation["starts_at"]).total_seconds()))
    return (Decimal(str(reservation["reserved_flow_m3h"])) * seconds / Decimal(3600)).quantize(
        Decimal("0.001")
    )


async def execution_reservations(
    conn: Any, *, tenant_id: str, execution_ref_type: str, execution_ref_id: str
) -> list[Any]:
    return list(
        await conn.fetch(
            EXECUTION_RESERVATIONS_SQL[execution_ref_type], str(tenant_id), str(execution_ref_id)
        )
    )


async def reserve_field_volume(
    conn: Any,
    *,
    tenant_id: str,
    field_id: str,
    start: datetime,
    end: datetime,
    flow: Decimal,
    execution_ref_type: str,
    execution_ref_id: str,
    correlation_id: UUID,
    calculation_model_version: str,
    execution_port: Any,
    refusal: type[Exception],
    reason_prefix: str,
    aquifer_budget_digest: str | None = None,
    activation_guard: Any = None,
    idempotency_key: str | None = None,
    opening_flow: Decimal | None = None,
) -> dict[str, Any]:
    """Reserve a well field's planned volume through the governed reservation entry point.

    ``aquifer_budget_digest`` is the digest the plan was made from. Without it the current
    approved budget is read here and its digest recorded as ``read_at_reservation``; the resolver
    re-verifies it under the aquifer lock either way. Every refusal raises ``refusal(<name>)``.
    """
    targets = await conn.fetch(FIELD_TARGET_BINDING_SQL, str(tenant_id), field_id, start, end)
    if len(targets) != 1:
        raise refusal(
            f"{reason_prefix}_HYDRAULIC_TARGET_{'UNBOUND' if not targets else 'AMBIGUOUS'}"
        )
    digest_source = "planned"
    try:
        if not (isinstance(aquifer_budget_digest, str) and aquifer_budget_digest.strip()):
            view = await remaining_aquifer_allocation(
                conn, tenant_id=str(tenant_id), field_id=field_id, start=start, end=end
            )
            if view is None or not view.operational_authority:
                raise refusal("AQUIFER_APPROVED_BUDGET_REQUIRED")
            aquifer_budget_digest = view.budget_digest
            digest_source = "read_at_reservation"
        outcome = await reserve_authoritative_intent(
            conn,
            tenant_id=UUID(str(tenant_id)),
            project_id=targets[0]["project_id"],
            target_type="field",
            target_id=field_id,
            target_version_id=targets[0]["target_version_id"],
            requested_start=start,
            requested_end=end,
            requested_flow_m3h=flow,
            execution_ref_type=execution_ref_type,
            execution_ref_id=str(execution_ref_id),
            calculation_model_version=calculation_model_version,
            execution_port=execution_port,
            correlation_id=correlation_id,
            activation_guard=activation_guard,
            aquifer_budget_digest=aquifer_budget_digest,
            idempotency_key=idempotency_key,
            opening_flow_m3h=opening_flow,
        )
    except CapacityNotAdmissible as exc:
        raise refusal(exc.admission.blocking_code or "CAPACITY_NOT_ADMISSIBLE") from exc
    except ValueError as exc:
        raise refusal(str(exc)) from exc
    return {
        "evaluation_id": outcome.evaluation_id,
        "reservation_ids": list(outcome.reservation_ids),
        "reserved_from": start.isoformat(),
        "reserved_until": end.isoformat(),
        "reserved_flow_m3h": str(flow),
        "aquifer_budget_digest": aquifer_budget_digest,
        "aquifer_budget_digest_source": digest_source,
    }


async def settle_measured_use(
    conn: Any,
    *,
    tenant_id: str,
    rows: list[Any],
    charged: Any,
    volume: Decimal,
    flags: list[str],
    correlation_id: UUID,
    release_reason: str,
    refusal: type[Exception],
) -> dict[str, Any]:
    """Book the measured use against the active charged reservation; release its path's siblings.

    * the budget takes the volume in full and the unused remainder returns to the share;
    * use above the aquifer share is refused by v170 (``AQUIFER_PROVEN_USE_EXCEEDS_SHARE``): the
      reservation stays ``active`` and counted, and the answer says ``pending_share_exceeded``.
    """
    from api.irrigation_reservation_lifecycle import transition
    from api.irrigation_source_binding import settle_aquifer_reservation

    reserved = reserved_m3(charged)
    try:
        settled = await settle_aquifer_reservation(
            conn,
            tenant_id=str(tenant_id),
            reservation_id=charged["reservation_id"],
            proven_m3=volume,
            correlation_id=correlation_id,
        )
    except ValueError as exc:
        if str(exc) != "AQUIFER_PROVEN_USE_EXCEEDS_SHARE":
            raise refusal(str(exc)) from exc
        return {
            "status": "pending_share_exceeded",
            "measured_m3": str(volume),
            "reservation_held": True,
            "flags": [*flags, "AQUIFER_SHARE_EXCEEDED"],
        }
    for reservation in rows:
        if (
            reservation["state"] == "active"
            and reservation["reservation_id"] != charged["reservation_id"]
        ):
            await transition(
                conn,
                tenant_id=UUID(str(tenant_id)),
                reservation_id=reservation["reservation_id"],
                target_state="released",
                reason=release_reason,
                correlation_id=correlation_id,
            )
    return {
        "status": "settled",
        "proven_m3": str(settled.proven_m3),
        "budget_id": settled.budget_id,
        "budget_used_m3_after": str(settled.used_m3_after),
        "released_unused_m3": str(max(Decimal(0), reserved - volume)),
        "overrun_m3": str(max(Decimal(0), volume - reserved)),
        "flags": flags,
    }


# Shared battery holds extend the same platform reservation authority. This is
# an internal recommendation-only transaction; it has no dispatcher or route.
# The caller supplies owner-approved requests (not an API/client request body).
# v352 preserves all receipts across observations, preventing stale-refresh
# reclamation until a separately qualified metered settlement policy exists.
class SharedBatteryReservationUnavailable(ValueError):
    """The owner-scoped energy hold cannot be proved; no reservation granted."""


_SHARED_BATTERY_LIMIT = 128
_SHARED_BATTERY_WRITE_LOCK_SQL = """
SELECT b.id, p.field_id, p.season_id,
       to_jsonb(b)->'shared_energy_reservation_ledger' AS ledger
  FROM irrigation_battery_systems b
  JOIN irrigation_energy_systems e ON e.tenant_id=b.tenant_id AND e.id=b.energy_system_id
  JOIN irrigation_projects p ON p.tenant_id=e.tenant_id AND p.id=e.project_id
  JOIN fields f ON f.field_id=p.field_id AND f.tenant_id=p.tenant_id
  JOIN seasons s ON s.season_id=p.season_id AND s.field_id=f.field_id
    AND s.tenant_id=p.tenant_id AND s.status='active'
 WHERE b.tenant_id=$1 AND e.project_id=$2 AND b.energy_system_id=$3
   AND NULLIF(current_setting('app.current_tenant', true), '')=$1::text
   AND (current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on'
        OR current_setting('app.current_role', true) = 'owner' OR f.farm_id IS NOT NULL)
 ORDER BY b.id LIMIT 2 FOR UPDATE OF b, e FOR SHARE OF p, f, s
"""
_SHARED_BATTERY_READ_LOCK_SQL = """
SELECT b.id, p.field_id, p.season_id,
       to_jsonb(b)->'shared_energy_reservation_ledger' AS ledger
  FROM irrigation_battery_systems b
  JOIN irrigation_energy_systems e ON e.tenant_id=b.tenant_id AND e.id=b.energy_system_id
  JOIN irrigation_projects p ON p.tenant_id=e.tenant_id AND p.id=e.project_id
  JOIN fields f ON f.field_id=p.field_id AND f.tenant_id=p.tenant_id
  JOIN seasons s ON s.season_id=p.season_id AND s.field_id=f.field_id
    AND s.tenant_id=p.tenant_id AND s.status='active'
 WHERE b.tenant_id=$1 AND e.project_id=$2 AND b.energy_system_id=$3
   AND NULLIF(current_setting('app.current_tenant', true), '')=$1::text
   AND (current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on'
        OR current_setting('app.current_role', true) = 'owner' OR f.farm_id IS NOT NULL)
 ORDER BY b.id LIMIT 2 FOR SHARE OF b, e, p, f, s
"""
_SHARED_BATTERY_CAPABILITY_SQL = """
SELECT payload, capability_digest, status, operational_eligible
  FROM canonical_energy_capabilities
 WHERE tenant_id=$1 AND project_id=$2 AND energy_system_id=$3
 ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
"""
_SHARED_BATTERY_APPEND_SQL = """
UPDATE irrigation_battery_systems
   SET shared_energy_reservation_ledger = shared_energy_reservation_ledger || $4::jsonb
 WHERE tenant_id=$1 AND energy_system_id=$2 AND id=$3
   AND shared_energy_reservation_ledger=$5::jsonb
 RETURNING id
"""


def _energy_hold_digest(value: Any) -> str:
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _energy_hold_object(value: Any) -> dict[str, Any]:
    import json

    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise SharedBatteryReservationUnavailable("energy_hold_ledger_or_payload_required")
    return value


def _energy_hold_time(value: Any) -> datetime:
    from datetime import UTC

    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise SharedBatteryReservationUnavailable("energy_hold_timezone_required")
    return value.astimezone(UTC)


def _energy_hold_units(value: Any) -> int:
    if isinstance(value, bool):
        raise SharedBatteryReservationUnavailable("energy_hold_invalid_amount")
    amount = Decimal(str(value)) * 1_000_000
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise SharedBatteryReservationUnavailable("energy_hold_micro_kwh_required")
    return int(amount)


def _energy_hold_valid_key(key: Any) -> bool:
    return isinstance(key, str) and bool(key.strip()) and len(key) <= 128 and "\x00" not in key


def _energy_hold_validate_ledger(ledger: dict[str, Any], scope: dict[str, str]) -> int:
    """Return exact lifetime charged micro-kWh, not merely active grants."""
    from datetime import timedelta

    if len(ledger) > _SHARED_BATTERY_LIMIT:
        raise SharedBatteryReservationUnavailable("energy_hold_ledger_limit")
    total = 0
    for key, receipt in ledger.items():
        if (
            not _energy_hold_valid_key(key)
            or not isinstance(receipt, dict)
            or receipt.get("idempotency_key") != key
            or receipt.get("status") != "held"
            or receipt.get("execution_allowed") is not False
            or receipt.get("recommendation_only") is not True
            or any(receipt.get(k) != v for k, v in scope.items())
            or receipt.get("reservation_digest")
            != _energy_hold_digest({k: v for k, v in receipt.items() if k != "reservation_digest"})
        ):
            raise SharedBatteryReservationUnavailable("energy_hold_ledger_invalid_receipt")
        charge = receipt.get("reserved_micro_kwh")
        expiry = _energy_hold_time(receipt.get("valid_until"))
        actions = receipt.get("actions")
        if (
            type(charge) is not int
            or charge <= 0
            or _energy_hold_units(receipt.get("reserved_kwh")) != charge
            or type(receipt.get("minimum_off_minutes")) is not int
            or receipt["minimum_off_minutes"] < 0
        ):
            raise SharedBatteryReservationUnavailable("energy_hold_ledger_invalid_charge")
        if not isinstance(actions, list) or not 1 <= len(actions) <= 8:
            raise SharedBatteryReservationUnavailable("energy_hold_ledger_invalid_actions")
        action_units = 0
        seen = set()
        for action in actions:
            if (
                not isinstance(action, dict)
                or action.get("field_id") != scope["field_id"]
                or action.get("season_id") != scope["season_id"]
                or not _energy_hold_valid_key(action.get("request_id"))
                or action["request_id"] in seen
                or type(action.get("runtime_minutes")) is not int
                or not 1 <= action["runtime_minutes"] <= 60
                or _energy_hold_time(action["hour"]) + timedelta(minutes=action["runtime_minutes"])
                > expiry
                or not isinstance(action.get("required_load_ids"), list)
                or not action["required_load_ids"]
            ):
                raise SharedBatteryReservationUnavailable("energy_hold_ledger_invalid_action")
            seen.add(action["request_id"])
            units = _energy_hold_units(action.get("battery_energy_kwh"))
            if units <= 0:
                raise SharedBatteryReservationUnavailable("energy_hold_invalid_action_energy")
            action_units += units
        if action_units != charge:
            raise SharedBatteryReservationUnavailable("energy_hold_ledger_amount_mismatch")
        total += charge
    return total


async def _shared_battery_current_owner(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    energy_system_id: UUID,
    battery_id: UUID,
    field_id: str,
    season_id: str,
    energy_capability_digest: str,
    battery_observation_digest: str,
    write: bool,
    now: datetime | None = None,
) -> tuple[dict[str, str], dict[str, Any], dict[str, Any], dict[str, Any], datetime]:
    """Resolve source under its owner row lock; never choose an older snapshot."""
    from api.canonical_energy_microgrid_capability import PRODUCT_VERSION, energy_matches_loads
    from api.persisted_canonical_repositories import (
        CapabilityInputsUnavailable,
        load_certified_battery_observation,
        load_certified_energy_loads,
    )
    from shared.owner_calls import required as owner_calls_required

    if owner_calls_required():
        raise SharedBatteryReservationUnavailable("energy_hold_fixed_owner_routines_required")
    if not conn.is_in_transaction():
        raise SharedBatteryReservationUnavailable("energy_hold_tenant_transaction_required")
    tenant_id, project_id, energy_system_id, battery_id = (
        UUID(str(value)) for value in (tenant_id, project_id, energy_system_id, battery_id)
    )
    db = conn
    # The system lock prevents a new row/parent-key reference from slipping past
    # the single-battery ownership check during an append. Lock the owner, not
    # the observation digest or per-project request key. Use a constant query.
    if write:
        rows = await db.fetch(
            _SHARED_BATTERY_WRITE_LOCK_SQL, tenant_id, project_id, energy_system_id
        )
    else:
        rows = await db.fetch(
            _SHARED_BATTERY_READ_LOCK_SQL, tenant_id, project_id, energy_system_id
        )
    if len(rows) != 1 or str(rows[0]["id"]) != str(battery_id):
        raise SharedBatteryReservationUnavailable("energy_hold_single_physical_owner_required")
    row = rows[0]
    if (
        not field_id
        or not season_id
        or str(row["field_id"]) != str(field_id)
        or str(row["season_id"]) != str(season_id)
    ):
        raise SharedBatteryReservationUnavailable("energy_hold_field_season_scope_mismatch")
    ledger = _energy_hold_object(row["ledger"])  # Missing v352 column is fail-closed.
    # Clock must be evaluated after the potentially blocking row lock. An input
    # clock may only move this boundary forward, never revive an expired hold.
    clock = _energy_hold_time(await db.fetchval("SELECT clock_timestamp()"))
    if now is not None:
        clock = max(clock, _energy_hold_time(now))
    try:
        source = await load_certified_battery_observation(
            conn,
            tenant_id=tenant_id,
            project_id=project_id,
            energy_system_id=energy_system_id,
            now=clock,
        )
        loads = await load_certified_energy_loads(
            conn,
            tenant_id=tenant_id,
            project_id=project_id,
            energy_system_id=energy_system_id,
        )
    except CapabilityInputsUnavailable as exc:
        raise SharedBatteryReservationUnavailable(
            "energy_hold_current_owner_evidence_required"
        ) from exc
    obs = source["canonical_observation"]
    cap_row = await db.fetchrow(
        _SHARED_BATTERY_CAPABILITY_SQL, tenant_id, project_id, energy_system_id
    )
    if cap_row is None or cap_row["status"] != "verified" or not cap_row["operational_eligible"]:
        raise SharedBatteryReservationUnavailable("energy_hold_latest_verified_energy_required")
    payload = _energy_hold_object(cap_row["payload"])
    evidence = payload.get("evidence")
    if (
        str(cap_row["capability_digest"]) != energy_capability_digest
        or payload.get("product_version") != PRODUCT_VERSION
        or payload.get("capability_digest") != energy_capability_digest
        or payload.get("tenant_id") != str(tenant_id)
        or payload.get("project_id") != str(project_id)
        or payload.get("energy_system_id") != str(energy_system_id)
        or not isinstance(evidence, dict)
        or source["exclusive_project_id"] != str(project_id)
        or source["battery_observation_digest"] != battery_observation_digest
        or evidence.get("battery_observation_digest") != battery_observation_digest
        or evidence.get("battery_observation") != obs
        or evidence.get("battery_digest") != source["source_observation_digest"]
        or obs.get("battery_id") != str(battery_id)
        or not energy_matches_loads(payload, loads, now=clock)
    ):
        raise SharedBatteryReservationUnavailable("energy_hold_current_capability_mismatch")
    scope = {
        "tenant_id": str(tenant_id),
        "project_id": str(project_id),
        "field_id": str(field_id),
        "season_id": str(season_id),
        "energy_system_id": str(energy_system_id),
        "battery_id": str(battery_id),
        "physical_identity_digest": source["physical_identity_digest"],
    }
    _energy_hold_validate_ledger(ledger, scope)
    return scope, ledger, source, payload, clock


def _energy_hold_current(
    receipt: dict[str, Any],
    source: dict[str, Any],
    payload: dict[str, Any],
    clock: datetime,
) -> bool:
    return (
        receipt.get("energy_capability_digest") == payload.get("capability_digest")
        and receipt.get("battery_observation_digest") == source["battery_observation_digest"]
        and receipt.get("battery_evidence_digest") == source["source_observation_digest"]
        and clock
        < _energy_hold_time(receipt["valid_until"])
        <= _energy_hold_time(source["canonical_observation"]["valid_until"])
    )


def _energy_hold_cooldown(actions, profiles, ledger):
    """Match v352: each receipt owns its rest, pairs use the longer of the two."""
    import math
    from datetime import timedelta

    rest = max(
        math.ceil(profiles[i]["minimum_off_minutes"])
        for action in actions
        for i in action["required_load_ids"]
    )
    first = min(_energy_hold_time(a["hour"]) for a in actions)
    for receipt in ledger.values():
        gap = max(rest, receipt["minimum_off_minutes"])
        for previous in receipt["actions"]:
            end = _energy_hold_time(previous["hour"]) + timedelta(
                minutes=previous["runtime_minutes"]
            )
            if first < end + timedelta(minutes=gap):
                raise SharedBatteryReservationUnavailable("energy_hold_shared_pump_rest_conflict")
    return rest


async def reserve_shared_battery_energy(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    energy_system_id: UUID,
    battery_id: UUID,
    idempotency_key: str,
    energy_capability_digest: str,
    battery_observation_digest: str,
    plan_digest: str,
    requested_kwh: Any,
    valid_until: datetime | str,
    field_id: str,
    season_id: str,
    plan: dict[str, Any],
    owner_requests: list[dict[str, Any]],
) -> dict[str, Any]:
    """Hold an entire owner-approved replayed recommendation atomically.

    Candidate/internal only: there is no qualified approved-request producer or
    route for this entry point. The caller must supply the complete approved
    request set in the same tenant transaction; tenant scope alone is NOT proof
    of demand approval. Do not bind a client payload to this parameter. The first held plan exclusively
    owns the physical source until its expiry (including inter-window rest).
    Prior receipts stay charged after expiry/refresh, even without measured use.
    Idempotency returns the exact active receipt only; it never extends expiry.
    """
    import json
    from datetime import timedelta

    from api.canonical_energy_microgrid_capability import (
        reproduce_shared_battery_recommendation,
    )
    from shared.owner_calls import owner_db

    try:
        if not _energy_hold_valid_key(idempotency_key) or not isinstance(plan, dict):
            raise SharedBatteryReservationUnavailable("energy_hold_idempotency_or_plan_required")
        scope, ledger, source, payload, clock = await _shared_battery_current_owner(
            conn,
            tenant_id=tenant_id,
            project_id=project_id,
            energy_system_id=energy_system_id,
            battery_id=battery_id,
            field_id=field_id,
            season_id=season_id,
            energy_capability_digest=energy_capability_digest,
            battery_observation_digest=battery_observation_digest,
            write=True,
        )
        expiry = _energy_hold_time(valid_until)
        charge = _energy_hold_units(requested_kwh)
        prior = ledger.get(idempotency_key)
        # Active replay can arrive after the plan's first window started; replay
        # the original solver clock, but always check CURRENT BMS and capability.
        replay_clock = _energy_hold_time(prior["created_at"]) if prior else clock
        replay = reproduce_shared_battery_recommendation(payload, owner_requests, now=replay_clock)
        if (
            replay.get("status") != "available"
            or replay != plan
            or replay.get("plan_digest") != plan_digest
            or _energy_hold_units(replay.get("battery_energy_kwh")) != charge
            or charge <= 0
            or replay.get("battery_id") != scope["battery_id"]
            or replay.get("battery_observation_digest") != battery_observation_digest
            or replay.get("energy_capability_digest") != energy_capability_digest
            or not clock
            < expiry
            <= _energy_hold_time(source["canonical_observation"]["valid_until"])
        ):
            raise SharedBatteryReservationUnavailable("energy_hold_reproduced_plan_mismatch")
        if prior:
            # The pure reference solver can take time; recheck the DB clock even
            # on a no-write retry (the append trigger cannot protect this path).
            clock = max(
                clock, _energy_hold_time(await owner_db(conn).fetchval("SELECT clock_timestamp()"))
            )
            if (
                _energy_hold_current(prior, source, payload, clock)
                and prior["plan_digest"] == plan_digest
                and prior["request_set_digest"] == replay["request_set_digest"]
                and prior["reserved_micro_kwh"] == charge
                and _energy_hold_time(prior["valid_until"]) == expiry
            ):
                return prior
            raise SharedBatteryReservationUnavailable("energy_hold_idempotency_conflict_or_stale")
        if len(ledger) >= _SHARED_BATTERY_LIMIT:
            raise SharedBatteryReservationUnavailable("energy_hold_ledger_limit")
        # A second simultaneous held plan cannot safely re-use the shared pump,
        # even if nominal kWh remain. It must be jointly optimized in one plan.
        # The old plan remains exclusive after a BMS refresh until its expiry.
        if any(_energy_hold_time(r["valid_until"]) > clock for r in ledger.values()):
            raise SharedBatteryReservationUnavailable("energy_hold_physical_plan_conflict")
        actions = [
            dict(action, field_id=scope["field_id"], season_id=scope["season_id"])
            for action in replay["actions"]
        ]
        if not actions or any(
            not clock <= _energy_hold_time(a["hour"])
            or _energy_hold_time(a["hour"]) + timedelta(minutes=a["runtime_minutes"]) > expiry
            for a in actions
        ):
            raise SharedBatteryReservationUnavailable("energy_hold_action_outside_validity")
        # Enforce cross-plan request uniqueness, and a conservative cooldown
        # based on today's complete certified owner load set.
        old_actions = [a for r in ledger.values() for a in r["actions"]]
        old_ids = {a["request_id"] for a in old_actions}
        if any(a["request_id"] in old_ids for a in actions):
            raise SharedBatteryReservationUnavailable("energy_hold_request_already_charged")
        rest = _energy_hold_cooldown(actions, payload["evidence"]["load_profiles"], ledger)
        total = _energy_hold_validate_ledger(ledger, scope)
        budget = min(
            _energy_hold_units(source["canonical_observation"]["available_discharge_energy_kwh"]),
            _energy_hold_units(payload["evidence"]["battery_horizon_ac_budget_kwh"]),
        )
        if total + charge > budget:
            raise SharedBatteryReservationUnavailable("energy_hold_budget_exceeded")
        receipt = {
            **scope,
            "status": "held",
            "schema_version": "shared_battery_reservation.v1",
            "recommendation_only": True,
            "execution_allowed": False,
            "idempotency_key": idempotency_key,
            "energy_capability_digest": energy_capability_digest,
            "battery_observation_digest": battery_observation_digest,
            "battery_evidence_digest": source["source_observation_digest"],
            "plan_digest": plan_digest,
            "request_set_digest": replay["request_set_digest"],
            "reserved_kwh": charge / 1_000_000,
            "reserved_micro_kwh": charge,
            "minimum_off_minutes": rest,
            "created_at": clock.isoformat(),
            "valid_until": expiry.isoformat(),
            "actions": actions,
        }
        receipt["reservation_digest"] = _energy_hold_digest(receipt)
        _energy_hold_validate_ledger({**ledger, idempotency_key: receipt}, scope)
        saved = await owner_db(conn).fetchval(
            _SHARED_BATTERY_APPEND_SQL,
            UUID(scope["tenant_id"]),
            UUID(scope["energy_system_id"]),
            UUID(scope["battery_id"]),
            json.dumps({idempotency_key: receipt}, allow_nan=False),
            json.dumps(ledger, allow_nan=False),
        )
        if str(saved) != scope["battery_id"]:
            raise SharedBatteryReservationUnavailable("energy_hold_atomic_append_failed")
        return receipt
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, SharedBatteryReservationUnavailable):
            raise
        raise SharedBatteryReservationUnavailable("energy_hold_invalid_input_or_evidence") from exc


async def read_shared_battery_reservation(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    energy_system_id: UUID,
    battery_id: UUID,
    field_id: str,
    season_id: str,
    energy_capability_digest: str,
    battery_observation_digest: str,
    idempotency_key: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Read a unique, current owner receipt; never trusts a caller-supplied receipt.

    A lock and a DB clock are required; an ambiguous, stale or malformed hold
    provides no battery authorization. Read-only recommendation, not dispatch.
    """
    from shared.owner_calls import owner_db

    try:
        scope, ledger, source, payload, clock = await _shared_battery_current_owner(
            conn,
            tenant_id=tenant_id,
            project_id=project_id,
            energy_system_id=energy_system_id,
            battery_id=battery_id,
            field_id=field_id,
            season_id=season_id,
            energy_capability_digest=energy_capability_digest,
            battery_observation_digest=battery_observation_digest,
            write=False,
            now=now,
        )
        budget = min(
            _energy_hold_units(source["canonical_observation"]["available_discharge_energy_kwh"]),
            _energy_hold_units(payload["evidence"]["battery_horizon_ac_budget_kwh"]),
        )
        if _energy_hold_validate_ledger(ledger, scope) > budget:
            return None
        clock = max(
            clock, _energy_hold_time(await owner_db(conn).fetchval("SELECT clock_timestamp()"))
        )
        active = [r for r in ledger.values() if _energy_hold_current(r, source, payload, clock)]
        if len(active) != 1 or (
            idempotency_key is not None and active[0]["idempotency_key"] != idempotency_key
        ):
            return None
        return active[0]
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


# Offline qualification models, not owner authorization or DB procedures.
_SIMULATION_SCOPE_FIELDS = {
    "tenant_id",
    "project_id",
    "field_id",
    "season_id",
    "energy_system_id",
    "battery_id",
    "physical_identity_digest",
}


def _energy_simulation_sha256(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _energy_simulation_scope(scope: dict[str, str]) -> None:
    if (
        not isinstance(scope, dict)
        or set(scope) != _SIMULATION_SCOPE_FIELDS
        or not all(_energy_hold_valid_key(value) for value in scope.values())
        or not _energy_simulation_sha256(scope["physical_identity_digest"])
    ):
        raise SharedBatteryReservationUnavailable("energy_simulation_scope_required")


def _energy_simulation_evidence(
    evidence: dict[str, Any], scope: dict[str, str], schema_version: str
) -> None:
    # A self-hash detects fixture mutation; it does NOT authenticate evidence.
    if (
        not isinstance(evidence, dict)
        or evidence.get("schema_version") != schema_version
        or evidence.get("qualification_scope") != "synthetic_simulation_only"
        or evidence.get("scope") != scope
        or evidence.get("evidence_digest")
        != _energy_hold_digest({k: v for k, v in evidence.items() if k != "evidence_digest"})
    ):
        raise SharedBatteryReservationUnavailable("energy_simulation_synthetic_evidence_required")


def _energy_simulation_result(**values: Any) -> dict[str, Any]:
    return {
        "status": "pass_scoped",
        "qualification_scope": "synthetic_simulation_only",
        "recommendation_only": True,
        "execution_allowed": False,
        "operational_eligible": False,
        "owner_authorization_proven": False,
        "reservation_allowed": False,
        **values,
    }


def simulate_shared_battery_approved_demand(
    *,
    scope: dict[str, str],
    payload: dict[str, Any],
    snapshot: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Exercise complete approved-demand ingestion, but ONLY with synthetic evidence.

    The supplied manifest models a durable owner-approved snapshot. No self-hash
    proves real approval, completeness, tenancy, or meter provenance. There is
    deliberately no reservation call, endpoint, database access, or owner grant.
    The real source must resolve approvals atomically with the existing hold.
    """
    from datetime import timedelta

    from api.canonical_energy_microgrid_capability import (
        reproduce_shared_battery_recommendation,
    )

    try:
        _energy_simulation_scope(scope)
        _energy_simulation_evidence(snapshot, scope, "shared_battery_demand_simulation.v1")
        clock = _energy_hold_time(now)
        approved_at = _energy_hold_time(snapshot["approved_at"])
        expires = _energy_hold_time(snapshot["valid_until"])
        if (
            not approved_at <= clock < expires
            or any(payload[k] != scope[k] for k in ("tenant_id", "project_id", "energy_system_id"))
            or payload["evidence"]["battery_observation"]["battery_id"] != scope["battery_id"]
            or snapshot["energy_capability_digest"] != payload["capability_digest"]
        ):
            raise SharedBatteryReservationUnavailable("energy_simulation_snapshot_stale_or_unbound")
        ids = snapshot["approved_request_ids"]
        approvals = snapshot["approvals"]
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 8
            or any(not _energy_hold_valid_key(rid) for rid in ids)
            or len(set(ids)) != len(ids)
            or not isinstance(approvals, list)
            or len(approvals) != len(ids)
        ):
            raise SharedBatteryReservationUnavailable(
                "energy_simulation_complete_request_set_required"
            )
        requests, seen, approval_ids = [], set(), set()
        for approval in approvals:
            request = approval["request"]
            rid = request["request_id"]
            approval_id = approval["approval_id"]
            if (
                approval["status"] != "approved"
                or approval["scope"] != scope
                or not _energy_hold_valid_key(approval_id)
                or approval_id in approval_ids
                or not _energy_hold_valid_key(rid)
                or rid in seen
                or rid not in ids
                or approval["request_digest"] != _energy_hold_digest(request)
                or any(
                    request[k] != scope[k] for k in ("tenant_id", "project_id", "energy_system_id")
                )
                or not approved_at <= _energy_hold_time(approval["approved_at"]) <= clock
                or not clock < _energy_hold_time(approval["valid_until"]) <= expires
            ):
                raise SharedBatteryReservationUnavailable("energy_simulation_approval_invalid")
            # Approval must cover even the latest eligible end, not only solve time.
            if any(
                _energy_hold_time(hour) + timedelta(minutes=request["runtime_minutes"])
                > _energy_hold_time(approval["valid_until"])
                for hour in request["eligible_hours"]
            ):
                raise SharedBatteryReservationUnavailable(
                    "energy_simulation_approval_window_invalid"
                )
            seen.add(rid)
            approval_ids.add(approval_id)
            requests.append(request)
        if seen != set(ids):
            raise SharedBatteryReservationUnavailable(
                "energy_simulation_complete_request_set_required"
            )
        replay = reproduce_shared_battery_recommendation(payload, requests, now=clock)
        if (
            replay.get("status") != "available"
            or replay.get("recommendation_only") is not True
            or replay.get("execution_allowed") is not False
            or (
                set(replay["unscheduled_request_ids"])
                | {action["request_id"] for action in replay["actions"]}
            )
            != seen
        ):
            raise SharedBatteryReservationUnavailable("energy_simulation_replay_unavailable")
        # Expose only a simulation projection, never the authoritative replay
        # object or plan_digest. The hold port requires the exact canonical
        # replay, so this projection cannot be supplied in its place.
        projection = {
            "schema_version": "shared_battery_demand_projection_simulation.v1",
            "status": "simulated",
            "qualification_scope": "synthetic_simulation_only",
            "recommendation_only": True,
            "execution_allowed": False,
            "reservation_allowed": False,
            "operational_eligible": False,
            "projected_battery_energy_kwh": replay["battery_energy_kwh"],
            "projected_remaining_energy_kwh": replay["remaining_energy_kwh"],
            "projected_unscheduled_request_ids": replay["unscheduled_request_ids"],
            "projected_actions": [
                {
                    "synthetic_request_id": action["request_id"],
                    "window_start": action["hour"],
                    "projected_runtime_minutes": action["runtime_minutes"],
                    "projected_discharge_micro_kwh": _energy_hold_units(
                        action["battery_energy_kwh"]
                    ),
                }
                for action in replay["actions"]
            ],
        }
        projection["simulation_plan_digest"] = _energy_hold_digest(projection)
        return _energy_simulation_result(
            snapshot_digest=snapshot["evidence_digest"],
            approved_request_count=len(seen),
            plan=projection,
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, SharedBatteryReservationUnavailable):
            raise
        raise SharedBatteryReservationUnavailable("energy_simulation_invalid_input") from exc


def _validate_settlement_actions(
    ledger: dict[str, Any], intervals: list[tuple[datetime, datetime, str]]
) -> None:
    """Recheck v352 action constraints from the offline ledger in hold order."""
    from datetime import timedelta

    seen_requests = set()
    previous_end = None
    previous_rest = 0
    for _, _, key in intervals:
        hold = ledger[key]
        rest = hold["minimum_off_minutes"]
        # Preserve the recorded action order. Adjacent checks suffice because
        # each gap must already cover both actions' rest requirements.
        for action in hold["actions"]:
            start = _energy_hold_time(action["hour"])
            runtime = action["runtime_minutes"]
            if action["request_id"] in seen_requests:
                raise SharedBatteryReservationUnavailable("energy_simulation_duplicate_request")
            seen_requests.add(action["request_id"])
            if previous_end is not None and start - previous_end < timedelta(
                minutes=max(previous_rest, rest)
            ):
                raise SharedBatteryReservationUnavailable("energy_simulation_rest_conflict")
            previous_end = start + timedelta(minutes=runtime)
            previous_rest = rest

            power = action.get("expected_total_power_kw")
            energy = action["battery_energy_kwh"]
            if type(power) not in (int, float) or type(energy) not in (int, float):
                raise SharedBatteryReservationUnavailable("energy_simulation_invalid_action_units")
            kw = Decimal(str(power))
            # Integer micro-kWh must cover the full demand, including fractions.
            if (
                not kw.is_finite()
                or kw <= 0
                or _energy_hold_units(energy) * 60 < kw * runtime * 1_000_000
            ):
                raise SharedBatteryReservationUnavailable("energy_simulation_action_underfunded")


def simulate_shared_battery_measured_settlement(
    *,
    scope: dict[str, str],
    ledger: dict[str, Any],
    final_measurements: list[dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """Project unused holds conservatively; never release or modify any energy.

    This hypothetical owner-policy model charges measured AC discharge over the
    whole exclusive hold interval (not only scheduled actions). Unmeasured,
    active, ambiguous or overrun holds grant no credit. The projection does not
    use or increase the latest BMS budget; no recharge or refresh is inferred.
    Persisted v352 lifetime accounting and existing owner routines are unchanged.
    """
    from itertools import pairwise

    try:
        _energy_simulation_scope(scope)
        clock = _energy_hold_time(now)
        if not isinstance(ledger, dict):
            raise SharedBatteryReservationUnavailable("energy_simulation_ledger_required")
        total = _energy_hold_validate_ledger(ledger, scope)
        if not isinstance(final_measurements, list) or len(final_measurements) > len(ledger):
            raise SharedBatteryReservationUnavailable("energy_simulation_measurement_count_invalid")
        intervals = []
        for key, hold in ledger.items():
            start = _energy_hold_time(hold["created_at"])
            end = _energy_hold_time(hold["valid_until"])
            if (
                not start < end
                or hold.get("schema_version") != "shared_battery_reservation.v1"
                or not _energy_simulation_sha256(hold.get("battery_observation_digest"))
                or any(_energy_hold_time(a["hour"]) < start for a in hold["actions"])
            ):
                raise SharedBatteryReservationUnavailable("energy_simulation_hold_interval_invalid")
            intervals.append((start, end, key))
        intervals.sort()
        if any(a[1] > b[0] for a, b in pairwise(intervals)):
            raise SharedBatteryReservationUnavailable("energy_simulation_ambiguous_hold_intervals")

        _validate_settlement_actions(ledger, intervals)

        seen_holds, seen_ids, seen_samples = set(), set(), set()
        measured = hypothetical_unused = settled_charge = 0
        for measurement in final_measurements:
            _energy_simulation_evidence(
                measurement, scope, "shared_battery_measurement_simulation.v1"
            )
            key = measurement["idempotency_key"]
            hold = ledger[key]
            measured_units = measurement["measured_micro_kwh"]
            measure_id = measurement["measurement_id"]
            sample_digest = measurement["meter_sample_digest"]
            start = _energy_hold_time(measurement["interval_start"])
            end = _energy_hold_time(measurement["interval_end"])
            finished = _energy_hold_time(measurement["finalized_at"])
            if (
                key in seen_holds
                or not _energy_hold_valid_key(measure_id)
                or measure_id in seen_ids
                or not _energy_simulation_sha256(sample_digest)
                or sample_digest in seen_samples
                or measurement["status"] != "final"
                or measurement["quantity"] != "ac_discharge_micro_kwh"
                or measurement["reservation_digest"] != hold["reservation_digest"]
                or measurement["battery_observation_digest"] != hold["battery_observation_digest"]
                or start != _energy_hold_time(hold["created_at"])
                or end != _energy_hold_time(hold["valid_until"])
                or not start < end <= finished <= clock
                or type(measured_units) is not int
                or measured_units < 0
            ):
                raise SharedBatteryReservationUnavailable("energy_simulation_measurement_invalid")
            charge = hold["reserved_micro_kwh"]
            if measured_units > charge:
                raise SharedBatteryReservationUnavailable("energy_simulation_measurement_overrun")
            seen_holds.add(key)
            seen_ids.add(measure_id)
            seen_samples.add(sample_digest)
            measured += measured_units
            settled_charge += charge
            hypothetical_unused += charge - measured_units
        return _energy_simulation_result(
            policy_approved=False,
            lifetime_charged_micro_kwh=total,
            synthetic_measured_micro_kwh=measured,
            unresolved_charged_micro_kwh=total - settled_charge,
            hypothetical_unused_micro_kwh=hypothetical_unused,
            hypothetical_retained_micro_kwh=total - hypothetical_unused,
            applied_release_micro_kwh=0,
            ledger_digest=_energy_hold_digest(ledger),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, SharedBatteryReservationUnavailable):
            raise
        raise SharedBatteryReservationUnavailable("energy_simulation_invalid_input") from exc
