"""IRR-F01 Gate B — the real ExecutionRequestPort bound to the existing outbox.

Implements the ``ExecutionRequestPort`` used by ``irrigation_reservation_adapter``:
a committed reservation writes an ``irrigation.reservation.dispatch_requested`` event
through the EXISTING ``emit_event`` outbox on the SAME transaction connection — so the
reservation and the dispatch INTENT are atomic. It does NOT create a new execution SoR
and does NOT mark anything ``dispatched``: the existing outbox worker delivers the event
and creates the existing ``execution_request`` (that live delivery + decision-service
handoff is the remaining Gate-B integration step). Compensation emits
``irrigation.reservation.dispatch_failed``. Recovery of a partly terminal group records one
``irrigation.reservation.partially_terminal_recovered`` event per evaluation group; that record
is also the explicit reconciliation flag for the members it keeps held. No consumer reads that
flag yet (IRR-DISPATCH-HELD-RECONCILIATION-CONSUMER-01, open): held members are resolved by an
operator through ``transition_irrigation_reservation``.

The event type strings are registered EventType members
(``IRRIGATION_RESERVATION_DISPATCH_REQUESTED`` / ``_FAILED``) so downstream catalog and
routing stay consistent.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from core.event_schema import new_event, validate_envelope

from api.event_bus import EventType

# emit_event(event_type, entity_type, entity_id, tenant_id, payload, source, actor_id,
#            command_id, occurred_at) -> event_id (NULL on idempotent duplicate).
_EMIT_EVENT_SQL = """
SELECT emit_event(
    $1::text, $2::text, $3::text, $4::uuid, $5::jsonb, $6::text, $7::text, $8::uuid, $9::timestamptz
)
"""

# events.entity_type is a CHECK'd coarse category (v11 + v51:
# field/farm/operation/equipment/sensor/well/sample/season/user/activity/soil_lab_test).
# A reservation dispatch is an operational intent → 'operation'. Using an out-of-set
# value would be rejected by the CHECK (and, as a non-critical emit, silently swallowed).
# The fine-grained meaning lives in event_type (irrigation.reservation.dispatch_requested).
_ENTITY_TYPE = "operation"

# Without a command id emit_event suppresses nothing (v318), so this readback is what
# keeps one intent per evaluation. Read all its tenant-bound intents before emitting;
# filtering by payload here would hide a conflicting prior intent. LEFT JOIN
# also exposes an orphaned event.
_DISPATCH_INTENT_READBACK_SQL = """
SELECT e.event_id, o.nats_subject,
       (e.payload = $5::jsonb AND e.source = 'system'
        AND e.actor_id IS NULL AND e.command_id IS NULL) AS intent_matches
FROM events e
LEFT JOIN event_outbox o ON o.event_id = e.event_id
WHERE e.tenant_id = $1 AND e.entity_type = $2 AND e.entity_id = $3
  AND e.event_type = $4
ORDER BY e.event_id, o.outbox_id LIMIT 2
"""

# The partial-recovery record of one evaluation group (entity_id = evaluation_id). The
# compensation adapter reads it under the group's row locks to make replays exact.
_PARTIAL_RECOVERY_SQL = """
SELECT payload FROM events
WHERE tenant_id = $1 AND entity_type = $2 AND entity_id = $3 AND event_type = $4
ORDER BY seq
"""


async def _emit(
    conn: Any,
    *,
    event_type: str,
    entity_id: str,
    tenant_id: str,
    payload: dict[str, Any],
    correlation_id: str | None,
    occurred_at: datetime,
) -> str | None:
    envelope = new_event(
        event_type,
        _ENTITY_TYPE,
        entity_id,
        tenant_id,
        payload=payload,
        source="system",
        correlation_id=correlation_id,
    )
    errors = validate_envelope(envelope)
    if errors:
        raise ValueError(f"invalid reservation dispatch envelope: {'; '.join(errors)}")
    args = envelope.to_emit_args()
    event_id = await conn.fetchval(
        _EMIT_EVENT_SQL,
        args["event_type"],
        args["entity_type"],
        str(args["entity_id"]),
        UUID(args["tenant_id"]),
        json.dumps(args["payload"]),
        args["source"],
        args["actor_id"],
        UUID(args["command_id"]) if args["command_id"] else None,
        occurred_at,
    )
    return str(event_id) if event_id is not None else None


class EmitEventExecutionRequestPort:
    """Writes the dispatch INTENT to the existing outbox, atomic with the reservation."""

    def __init__(self, *, now: datetime | None = None) -> None:
        self._now = now

    def _timestamp(self) -> datetime:
        return self._now or datetime.now(UTC)

    async def request_dispatch(
        self,
        conn: Any,
        *,
        tenant_id: str,
        evaluation_id: str,
        reservation_ids: Sequence[str],
        execution_ref_type: str,
        execution_ref_id: str,
        correlation_id: str,
    ) -> str:
        payload = {
            "evaluation_id": evaluation_id,
            "reservation_ids": list(reservation_ids),
            "execution_ref_type": execution_ref_type,
            "execution_ref_id": execution_ref_id,
            "state": "dispatch_requested",
            "correlation_id": correlation_id,
            "causation_id": evaluation_id,
        }
        event_type = EventType.IRRIGATION_RESERVATION_DISPATCH_REQUESTED.value

        async def readback() -> str | None:
            rows = await conn.fetch(
                _DISPATCH_INTENT_READBACK_SQL,
                UUID(tenant_id),
                _ENTITY_TYPE,
                evaluation_id,
                event_type,
                json.dumps(payload),
            )
            if not rows:
                return None
            if (
                len(rows) != 1
                or not rows[0]["intent_matches"]
                or rows[0]["nats_subject"] != f"sahool.events.{event_type}"
            ):
                raise ValueError("DISPATCH_INTENT_READBACK_UNVERIFIED")
            return str(rows[0]["event_id"])

        # The reservation adapter owns the transaction and admission locks.
        # Do not let an exact replay create another intent on a later day.
        existing = await readback()
        if existing is not None:
            return existing

        event_id = await _emit(
            conn,
            event_type=event_type,
            entity_id=evaluation_id,
            tenant_id=tenant_id,
            payload=payload,
            correlation_id=correlation_id,
            occurred_at=self._timestamp(),
        )
        if event_id is not None:
            return event_id

        # NULL means emit_event suppressed it: the persisted intent has to be read back.
        existing = await readback()
        if existing is None:
            raise ValueError("DISPATCH_INTENT_READBACK_UNVERIFIED")
        return existing

    async def mark_dispatch_failed(
        self,
        conn: Any,
        *,
        execution_request_ref: str,
        reason: str,
        correlation_id: str | None = None,
    ) -> None:
        tenant_id = await conn.fetchval("select current_setting('app.current_tenant', true)")
        if not tenant_id:
            raise ValueError("dispatch-failed emit requires app.current_tenant")
        await _emit(
            conn,
            event_type=EventType.IRRIGATION_RESERVATION_DISPATCH_FAILED.value,
            entity_id=execution_request_ref,
            tenant_id=tenant_id,
            payload={
                "execution_request_ref": execution_request_ref,
                "reason": reason,
                "correlation_id": correlation_id,
                "causation_id": execution_request_ref,
            },
            correlation_id=correlation_id,
            occurred_at=self._timestamp(),
        )

    async def find_partial_terminal_recovery(
        self, conn: Any, *, tenant_id: str, evaluation_id: str
    ) -> dict[str, Any] | None:
        """Return the recorded partial recovery of this evaluation group, if any."""
        rows = await conn.fetch(
            _PARTIAL_RECOVERY_SQL,
            UUID(tenant_id),
            _ENTITY_TYPE,
            evaluation_id,
            EventType.IRRIGATION_RESERVATION_PARTIALLY_TERMINAL_RECOVERED.value,
        )
        if not rows:
            return None
        if len(rows) != 1:
            # One record per group is the contract; two means the group lost its lock.
            raise ValueError("PARTIAL_RECOVERY_RECORD_DUPLICATED")
        payload = rows[0]["payload"]
        return json.loads(payload) if isinstance(payload, str) else dict(payload)

    async def record_partial_terminal_recovery(
        self,
        conn: Any,
        *,
        tenant_id: str,
        evaluation_id: str,
        payload: Mapping[str, Any],
        correlation_id: str | None = None,
    ) -> str:
        """Write the group's partial-recovery record (and reconciliation flag) to the outbox."""
        event_id = await _emit(
            conn,
            event_type=EventType.IRRIGATION_RESERVATION_PARTIALLY_TERMINAL_RECOVERED.value,
            entity_id=evaluation_id,
            tenant_id=tenant_id,
            payload=dict(payload),
            correlation_id=correlation_id,
            occurred_at=self._timestamp(),
        )
        if event_id is None:
            # emit_event deduplicated the write: the record would silently be missing.
            raise ValueError("PARTIAL_RECOVERY_RECORD_NOT_WRITTEN")
        return event_id
