"""What manual and automatic irrigation share when an execution holds and settles aquifer water.

One authority (IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01, DECISION-01): water is reserved only
through ``reserve_authoritative_intent`` and booked only through ``settle_aquifer_reservation``
(v298). This module holds the steps both callers need around them; it owns no table, no lifecycle
and no policy. ``irrigation_manual_execution`` and ``irrigation_automatic_reservation`` keep their
own states, refusal types and names (``reason_prefix``), so neither path changes the other's.

An execution's rows are found by ``(execution_ref_type, execution_ref_id)``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any
from uuid import UUID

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
) -> dict[str, Any]:
    """Reserve a well field's planned volume through the governed reservation entry point.

    ``aquifer_budget_digest`` is the digest the plan was made from. Without it the current
    approved budget is read here and its digest recorded as ``read_at_reservation``; the resolver
    re-verifies it under the aquifer lock either way. Every refusal raises ``refusal(<name>)``.
    """
    from api.irrigation_authoritative_reservation import reserve_authoritative_intent
    from api.irrigation_reservation_adapter import CapacityNotAdmissible
    from api.irrigation_source_binding import remaining_aquifer_allocation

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
