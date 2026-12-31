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
    lock_field_water_sources,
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
    # that the planning gate blocks for quality now. This reads the field's sources before the
    # lock below. Safe today: both production callers took that lock before calling, so the sources
    # cannot change in between, and a manual start or the machine's check before OPEN reads the
    # quality again.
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

    async def activated_then_locked() -> None:
        # The gate is a network call: before the lock, never under it. Production callers took
        # the lock already and pass the answer they had first (``ask_before_locking``). The
        # binding is read again after this.
        await (activation_guard or build_activation_guard())()
        await lock_field_water_sources(conn, tenant_id, field_id)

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
        activation_guard=activated_then_locked,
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
