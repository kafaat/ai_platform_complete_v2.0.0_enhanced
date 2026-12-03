"""Legal reservation lifecycle and recovery operations backed by v197 transition function."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

TRANSITION_SQL = "SELECT * FROM transition_irrigation_reservation($1,$2,$3,$4,$5,$6)"
# A reservation whose own evaluation charged a period volume budget (an aquifer share) for its
# node is never expired by elapsed time. Every reservation is written with a dispatch request,
# and no production path records activation yet, so a 'reserved' row past its window may have
# drawn its water. Expiring it dropped its volume from the outstanding set and handed the share
# out again (measured: 20 m3 reserved and dispatched against a 30 m3 share, expired, then a
# second 20 m3 admitted = 40 m3 against 30). Such rows stay 'reserved', keep holding the share
# and are listed by HELD_FOR_RECONCILIATION_SQL until settlement or a recorded cancellation.
# Flow capacity alone is temporal (the window is over), so unbudgeted rows still expire.
_BUDGETED = """EXISTS (
    SELECT 1 FROM hydraulic_capacity_evaluations e
    WHERE e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
      AND (e.derating_factors -> 'period_volume_budgets') ? (r.resource_node_id::text))"""

# Consume only the existing compensation record for this exact tenant, evaluation and
# member. The record says execution may have occurred; elapsed time cannot prove
# otherwise. Do not treat an unrelated group's flag as evidence.
_PARTIAL_HELD = """EXISTS (
    SELECT 1 FROM events e
    WHERE e.tenant_id = r.tenant_id AND e.entity_type = 'operation'
      AND e.entity_id = r.evaluation_id::text
      AND e.event_type = 'irrigation.reservation.partially_terminal_recovered'
      AND e.payload -> 'reconciliation_required' = 'true'::jsonb
      AND (e.payload -> 'held_for_reconciliation_ids') ? (r.reservation_id::text))"""

EXPIRED_SQL = f"""SELECT r.reservation_id FROM irrigation_resource_reservations r
WHERE r.tenant_id=$1 AND r.state='reserved' AND upper(r.active_interval) <= $2
  AND NOT {_BUDGETED} AND NOT {_PARTIAL_HELD}
FOR UPDATE OF r SKIP LOCKED"""

LOCKED_PARTIAL_HOLDS_SQL = f"""SELECT r.reservation_id FROM irrigation_resource_reservations r
WHERE r.tenant_id=$1 AND r.reservation_id=ANY($2::uuid[]) AND {_PARTIAL_HELD}"""


HELD_FOR_RECONCILIATION_SQL = f"""SELECT r.reservation_id FROM irrigation_resource_reservations r
WHERE r.tenant_id=$1 AND r.state IN ('reserved', 'active') AND upper(r.active_interval) <= $2
  AND {_BUDGETED}
ORDER BY upper(r.active_interval), r.reservation_id
LIMIT $3"""


HELD_PARTIAL_RECOVERY_SQL = f"""SELECT r.reservation_id FROM irrigation_resource_reservations r
WHERE r.tenant_id=$1 AND r.state IN ('reserved', 'active') AND upper(r.active_interval) <= $2
  AND {_PARTIAL_HELD}
ORDER BY upper(r.active_interval), r.reservation_id
LIMIT $3"""


async def transition(
    conn: Any,
    *,
    tenant_id: UUID,
    reservation_id: UUID,
    target_state: str,
    reason: str | None = None,
    causation_id: UUID | None = None,
    correlation_id: UUID | None = None,
) -> Any:
    return await conn.fetchrow(
        TRANSITION_SQL,
        tenant_id,
        reservation_id,
        target_state,
        reason,
        causation_id,
        correlation_id,
    )


async def expire_due(conn: Any, *, tenant_id: UUID, now: datetime | None = None) -> int:
    """Hold candidate row locks and use a fresh snapshot for the reconciliation recheck."""
    if not conn.is_in_transaction():
        raise ValueError("EXPIRY_TRANSACTION_REQUIRED")
    if await conn.fetchval("SHOW transaction_isolation") != "read committed":
        raise ValueError("EXPIRY_READ_COMMITTED_REQUIRED")
    instant = now or datetime.now(UTC)
    rows = await conn.fetch(EXPIRED_SQL, tenant_id, instant)
    if not rows:
        return 0
    candidate_ids = [row["reservation_id"] for row in rows]
    # Compensation locks the same reservation rows. In READ COMMITTED, a new
    # statement sees a hold committed after the candidate query's snapshot.
    held_rows = await conn.fetch(LOCKED_PARTIAL_HOLDS_SQL, tenant_id, candidate_ids)
    held_ids = {row["reservation_id"] for row in held_rows}
    expiring_ids = [
        reservation_id for reservation_id in candidate_ids if reservation_id not in held_ids
    ]
    for reservation_id in expiring_ids:
        await transition(
            conn,
            tenant_id=tenant_id,
            reservation_id=reservation_id,
            target_state="expired",
            reason="interval_elapsed",
        )
    return len(expiring_ids)


async def held_for_reconciliation(
    conn: Any, *, tenant_id: UUID, now: datetime | None = None, limit: int | None = None
) -> list[UUID]:
    """Elapsed reserved or active budgeted rows awaiting reconciliation; bound the result."""
    if limit is not None and limit < 1:
        raise ValueError("reconciliation limit must be positive")
    instant = now or datetime.now(UTC)
    rows = await conn.fetch(HELD_FOR_RECONCILIATION_SQL, tenant_id, instant, limit)
    return [row["reservation_id"] for row in rows]


async def held_partial_recovery(
    conn: Any, *, tenant_id: UUID, now: datetime | None = None, limit: int = 1
) -> list[UUID]:
    """Elapsed live members named in an existing partial-recovery record."""
    if limit < 1:
        raise ValueError("partial recovery limit must be positive")
    instant = now or datetime.now(UTC)
    rows = await conn.fetch(HELD_PARTIAL_RECOVERY_SQL, tenant_id, instant, limit)
    return [row["reservation_id"] for row in rows]
