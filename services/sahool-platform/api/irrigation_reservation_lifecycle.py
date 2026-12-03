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

EXPIRED_SQL = f"""SELECT r.reservation_id FROM irrigation_resource_reservations r
WHERE r.tenant_id=$1 AND r.state='reserved' AND upper(r.active_interval) <= $2
  AND NOT {_BUDGETED}
FOR UPDATE OF r SKIP LOCKED"""

HELD_FOR_RECONCILIATION_SQL = f"""SELECT r.reservation_id FROM irrigation_resource_reservations r
WHERE r.tenant_id=$1 AND r.state IN ('reserved', 'active') AND upper(r.active_interval) <= $2
  AND {_BUDGETED}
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
    instant = now or datetime.now(UTC)
    rows = await conn.fetch(EXPIRED_SQL, tenant_id, instant)
    for row in rows:
        await transition(
            conn,
            tenant_id=tenant_id,
            reservation_id=row["reservation_id"],
            target_state="expired",
            reason="interval_elapsed",
        )
    return len(rows)


async def held_for_reconciliation(
    conn: Any, *, tenant_id: UUID, now: datetime | None = None, limit: int | None = None
) -> list[UUID]:
    """Elapsed reserved or active budgeted rows awaiting reconciliation; bound the result."""
    if limit is not None and limit < 1:
        raise ValueError("reconciliation limit must be positive")
    instant = now or datetime.now(UTC)
    rows = await conn.fetch(HELD_FOR_RECONCILIATION_SQL, tenant_id, instant, limit)
    return [row["reservation_id"] for row in rows]
