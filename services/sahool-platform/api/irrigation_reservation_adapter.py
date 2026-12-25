"""IRR-F01 DB adapter contract — reserve-and-request-dispatch over the existing DB.

This binds the pure reservation kernel (``irrigation_capacity_reservation``) to the
platform-owned v195 tables and the EXISTING execution-request / outbox path. It adds
no execution SoR: the reservation/evaluation rows are platform-owned; the dispatch
request is delegated to an injected :class:`ExecutionRequestPort` whose real
implementation writes the existing outbox (``emit_event``) so the existing worker
creates the existing ``execution_request`` — i.e. a committed reservation means
``dispatch_requested``, and the actuator receipt alone means ``dispatched``.

Ordering (all inside the caller's transaction, per the IRR-F01 review):
    set tenant GUC → acquire ordered advisory locks → fresh per-resource overlap
    read + kernel admission → INSERT evaluation → INSERT reservations + events →
    execution_port.request_dispatch (outbox intent) → caller commits.

On an actuator failure AFTER commit, recovery is forward compensation
(:func:`compensate_dispatch_failure`) — reservation → cancelled, execution request
→ dispatch_failed — never a retroactive rollback. A group whose members are PARTLY
terminal is recovered under the same locked group: live members are released only when
their cancellation is provable for the whole group; see :func:`compensate_dispatch_failure`.

The concrete SQL targets platform-owned tables only; live execution (and the
ExecutionRequestPort's outbox binding) is exercised by the deferred Phase-4
PostgreSQL integration gate, not here.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from api.irrigation_capacity_reservation import (
    CapacityAdmission,
    PeriodVolumeBudget,
    ReservationWindow,
    ResourcePolicy,
    ResourceRef,
    advisory_lock_key,
    evaluate_admission,
    ordered_resources,
)

# --- concrete SQL over platform-owned v195 tables ------------------------------

SET_TENANT_SQL = "SELECT set_config('app.current_tenant', $1, true)"

ADVISORY_XACT_LOCK_SQL = "SELECT pg_advisory_xact_lock($1)"

# Existing reserved/active windows on one resource node overlapping the request, with the flow of an
# open valve where the reserved one is an average (a run of several openings).
OVERLAP_WINDOWS_SQL = """
SELECT lower(r.active_interval) AS starts_at,
       upper(r.active_interval) AS ends_at,
       r.reserved_flow_m3h,
       e.derating_factors ->> 'opening_flow_m3h' AS opening_flow_m3h
FROM irrigation_resource_reservations r
JOIN hydraulic_capacity_evaluations e
  ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
WHERE r.tenant_id = $1
  AND r.resource_node_id = $2
  AND r.state IN ('reserved', 'active')
  AND r.active_interval && tstzrange($3, $4, '[)')
"""

# Outstanding reservations charged to one SHARED period budget (for example an aquifer drawn
# by several wells, each on its own node). A reservation belongs to the shared resource when
# its own evaluation recorded that resource for the reservation's node, so each reservation is
# counted once, at the node that carried the budget. Evaluations are immutable (v205).
SHARED_RESOURCE_WINDOWS_SQL = """
SELECT lower(r.active_interval) AS starts_at,
       upper(r.active_interval) AS ends_at,
       r.reserved_flow_m3h,
       NULL::text AS opening_flow_m3h
FROM irrigation_resource_reservations r
JOIN hydraulic_capacity_evaluations e
  ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
WHERE r.tenant_id = $1
  AND r.state IN ('reserved', 'active')
  AND r.active_interval && tstzrange($3, $4, '[)')
  AND e.derating_factors -> 'period_volume_budgets'
        -> (r.resource_node_id::text) ->> 'shared_resource_id' = $2::text
"""

INSERT_EVALUATION_SQL = """
INSERT INTO hydraulic_capacity_evaluations (
    tenant_id, project_id, canonical_hydraulic_capability_id,
    execution_ref_type, execution_ref_id, requested_interval, requested_flow_m3h,
    maximum_safe_flow_m3h, derated_available_flow_m3h, peak_reserved_flow_m3h,
    remaining_allocatable_flow_m3h, bottleneck_node_id, eligible,
    blocking_reasons, warnings, derating_factors, capability_digest,
    telemetry_snapshot_version, calculation_model_version, correlation_id
) VALUES (
    $1, $2, $3, $4, $5, tstzrange($6, $7, '[)'), $8,
    $9, $10, $11, $12, $13, $14,
    $15::jsonb, $16::jsonb, $17::jsonb, $18, $19, $20, $21
)
RETURNING evaluation_id
"""

INSERT_RESERVATION_SQL = """
INSERT INTO irrigation_resource_reservations (
    tenant_id, project_id, evaluation_id, execution_ref_type, execution_ref_id,
    resource_node_id, resource_policy, reserved_flow_m3h, active_interval,
    idempotency_key, correlation_id
) VALUES (
    $1, $2, $3, $4, $5, $6, $7, $8, tstzrange($9, $10, '[)'), $11, $12
)
RETURNING reservation_id
"""

INSERT_RESERVATION_EVENT_SQL = """
INSERT INTO irrigation_resource_reservation_events (
    tenant_id, reservation_id, event_type, causation_id, correlation_id, payload
) VALUES ($1, $2, $3, $4, $5, $6::jsonb)
"""

CANCEL_RESERVATION_SQL = """
UPDATE irrigation_resource_reservations
SET state = 'cancelled', released_at = NOW(), release_reason = $3
WHERE tenant_id = $1 AND reservation_id = $2
  AND state IN ('reserved', 'active')
"""

# Partial recovery releases only a member that is still provably unexecuted: the
# predicate repeats the classification so a stale read can never cancel an active row.
CANCEL_UNEXECUTED_RESERVATION_SQL = """
UPDATE irrigation_resource_reservations
SET state = 'cancelled', released_at = NOW(), release_reason = $3
WHERE tenant_id = $1 AND reservation_id = $2
  AND state = 'reserved' AND activated_at IS NULL
"""

# Activation history is execution evidence even if the row state says otherwise.
EXECUTION_EVIDENCE_EVENTS_SQL = """
SELECT DISTINCT reservation_id FROM irrigation_resource_reservation_events
WHERE tenant_id = $1 AND reservation_id = ANY($2::uuid[])
  AND event_type IN ('activated', 'released')
"""

# v298 (O8): an active member that charged an aquifer leaves 'active' only through
# settle_aquifer_reservation, so compensation must not cancel it.
AQUIFER_CHARGED_ACTIVE_SQL = """
SELECT r.reservation_id FROM irrigation_resource_reservations r
JOIN hydraulic_capacity_evaluations e
  ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
WHERE r.tenant_id = $1 AND r.reservation_id = ANY($2::uuid[]) AND r.state = 'active'
  AND e.derating_factors -> 'period_volume_budgets' -> (r.resource_node_id::text)
        ->> 'shared_resource_id' IS NOT NULL
"""

TERMINAL_STATES = frozenset({"released", "expired", "cancelled"})
LIVE_STATES = frozenset({"reserved", "active"})

COMPENSATED = "COMPENSATED"
PARTIALLY_TERMINAL_RECOVERED = "PARTIALLY_TERMINAL_RECOVERED"


def _window(row: Any) -> ReservationWindow:
    return ReservationWindow(
        row["starts_at"],
        row["ends_at"],
        Decimal(str(row["reserved_flow_m3h"])),
        Decimal(row["opening_flow_m3h"] or 0),
    )


class CapacityNotAdmissible(Exception):
    """Raised when a locked resource fails admission — the transaction must abort."""

    def __init__(self, resource_node_id: str, admission: CapacityAdmission) -> None:
        super().__init__(f"{resource_node_id}: {admission.blocking_code}")
        self.resource_node_id = resource_node_id
        self.admission = admission


@dataclass(frozen=True, slots=True)
class ResourceRequest:
    resource_node_id: UUID
    policy: ResourcePolicy
    reserved_flow_m3h: Decimal
    derated_capacity_m3h: Decimal | None
    requires_period_volume_budget: bool = False


@dataclass(frozen=True, slots=True)
class ReservationOutcome:
    evaluation_id: str
    reservation_ids: tuple[str, ...]
    dispatch_intent_id: str

    @property
    def dispatch_request_ref(self) -> str:
        """Backward-compatible alias; this is an outbox INTENT, not an execution receipt."""
        return self.dispatch_intent_id


@dataclass(frozen=True, slots=True)
class CompensationOutcome:
    """What one compensation call did to the evaluation group (ids sorted as text).

    ``replayed`` marks an exact repeat of an operation already applied: nothing was written.
    """

    outcome: str
    terminal_reservation_ids: tuple[str, ...]
    released_reservation_ids: tuple[str, ...]
    held_for_reconciliation_ids: tuple[str, ...]
    dispatch_failed_emitted: bool
    replayed: bool = False


class ExecutionRequestPort(Protocol):
    """The existing execution-request/outbox boundary — NOT a new execution SoR.

    The real implementation writes the existing outbox (``emit_event`` on the same
    transaction connection) so the existing worker creates the existing
    ``execution_request``. It never marks anything ``dispatched``.
    """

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
    ) -> str: ...

    async def mark_dispatch_failed(
        self,
        conn: Any,
        *,
        execution_request_ref: str,
        reason: str,
        correlation_id: str | None = None,
    ) -> None: ...

    # Optional (partial recovery only; a port without them refuses that path before any
    # write): ``find_partial_terminal_recovery(conn, *, tenant_id, evaluation_id)`` and
    # ``record_partial_terminal_recovery(conn, *, tenant_id, evaluation_id, payload,
    # correlation_id)`` — the group's single outbox record and reconciliation flag.


async def reserve_and_request_dispatch_db(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    requested_start: datetime,
    requested_end: datetime,
    resources: Sequence[ResourceRequest],
    execution_ref_type: str,
    execution_ref_id: str,
    calculation_model_version: str,
    execution_port: ExecutionRequestPort,
    correlation_id: UUID,
    canonical_hydraulic_capability_id: str | None = None,
    capability_digest: str | None = None,
    telemetry_snapshot_version: str | None = None,
    idempotency_key: str | None = None,
    activation_guard: Callable[[], Awaitable[None]] | None = None,
    after_locks_acquired: Callable[[], Awaitable[None]] | None = None,
    validate_locked_resources: Callable[[], Awaitable[None]] | None = None,
    resolve_period_volume_budget: (
        Callable[[Any, ResourceRequest], Awaitable[PeriodVolumeBudget | None]] | None
    ) = None,
    opening_flow_m3h: Decimal | None = None,
) -> ReservationOutcome:
    """Lock-before-evaluate reserve + dispatch-REQUEST inside the caller's tx.

    ``activation_guard`` is the IRR-F01 activation enforcement seam (default ``None`` =
    off, so the current mirror deployment is unchanged). When the caller wires it (to the
    ``irr_f01_reservation`` gate's ``enforce_enabled``), it is awaited BEFORE any tenant
    GUC / advisory lock / DB write, so a disabled or revoked gate refuses the reservation
    at its source — never at the delivery inbox alone. A raised exception propagates
    unchanged (the caller maps it to a 403), and NOTHING is written.

    ``after_locks_acquired`` is a test-only deterministic injection point (default
    ``None``; production callers never pass it): it is awaited once, with every
    advisory lock held but BEFORE the fresh overlap read, so a concurrency test can
    interleave a second transaction and certify end-to-end serialization without sleeps.

    ``validate_locked_resources`` lets the governed caller validate mutable resource
    bindings and hold their row locks after activation and before admission or writes.

    The caller must use a PostgreSQL READ COMMITTED transaction (READ UNCOMMITTED
    has equivalent statement snapshots). After a lock wait, admission must see
    the preceding holder's committed reservations, including legacy peak-capacity rows.

    Period volume is opt-in, not an authority grant. Only an owner-side resolver may
    mark a resource as requiring a budget and supply the current approved quota net of
    settled use. Resolution and settlement must share the same lock and transaction
    contract. No existing groundwater eligibility gate is changed by this seam.

    A budget whose ``shared_resource_id`` is set (an aquifer drawn by several wells, each on
    its own node) is charged with every outstanding reservation recorded against that shared
    resource (``SHARED_RESOURCE_WINDOWS_SQL``), while peak flow stays per node. At most one
    resource of a request may carry a given shared budget (``SHARED_RESOURCE_BUDGET_DUPLICATED``).

    ``opening_flow_m3h``: what the valve passes while it is open, when the requested flow is an
    average over the window. It counts as this request's load on every node of the path, and is
    kept with the evaluation so that later requests see it as well.
    """

    if not resources:
        raise ValueError("NO_HYDRAULIC_RESOURCES")
    if requested_end <= requested_start:
        raise ValueError("REQUEST_INTERVAL_INVALID")
    # Reject duplicate resource requests before any lock/write — a caller asking to
    # reserve the same node twice in one request is a bug, not a silent dedup.
    resource_ids = [r.resource_node_id for r in resources]
    if len(resource_ids) != len(set(resource_ids)):
        raise ValueError("DUPLICATE_HYDRAULIC_RESOURCE")

    needs_period_budget = any(r.requires_period_volume_budget for r in resources)
    if needs_period_budget and resolve_period_volume_budget is None:
        raise ValueError("PERIOD_VOLUME_BUDGET_REQUIRED")

    # Activation enforcement AT THE SOURCE: gate the reservation before any side effect.
    # A disabled/revoked gate raises here, so no lock is taken and no row is written.
    if activation_guard is not None:
        await activation_guard()

    if not conn.is_in_transaction():
        raise ValueError(
            "PERIOD_VOLUME_TRANSACTION_REQUIRED"
            if needs_period_budget
            else "RESERVATION_TRANSACTION_REQUIRED"
        )
    # The lock covers a fresh admission read and all writes through the caller's commit.
    isolation = await conn.fetchval("SELECT current_setting('transaction_isolation')")
    if isolation not in ("read committed", "read uncommitted"):
        raise ValueError(
            "PERIOD_VOLUME_FRESH_SNAPSHOT_REQUIRED"
            if needs_period_budget
            else "RESERVATION_FRESH_SNAPSHOT_REQUIRED"
        )

    tenant = str(tenant_id)
    await conn.execute(SET_TENANT_SQL, tenant)

    # Deterministic, deadlock-safe lock order over the distinct resources.
    ordered = ordered_resources(
        ResourceRef(tenant_id, "hydraulic_node", r.resource_node_id, r.policy) for r in resources
    )
    for ref in ordered:
        await conn.execute(ADVISORY_XACT_LOCK_SQL, advisory_lock_key(ref))

    # All advisory locks held, nothing read/written yet — deterministic test interleave point.
    if after_locks_acquired is not None:
        await after_locks_acquired()
    if validate_locked_resources is not None:
        await validate_locked_resources()

    idem = idempotency_key or f"{execution_ref_type}:{execution_ref_id}"
    reservation_ids: list[str] = []
    peak_over_all = Decimal("0")

    # After locks are held, evaluate every resource against a FRESH overlap read.
    period_evidence: dict[str, dict[str, str]] = {}
    shared_budgets: set[str] = set()
    for req in resources:
        budget = None
        period_existing = None
        read_start, read_end = requested_start, requested_end
        if req.requires_period_volume_budget:
            if resolve_period_volume_budget is None:
                raise ValueError("PERIOD_VOLUME_BUDGET_REQUIRED")
            budget = await resolve_period_volume_budget(conn, req)
            if budget is None:
                raise ValueError("PERIOD_VOLUME_BUDGET_REQUIRED")
            evidence = {
                "starts_at": budget.starts_at.isoformat(),
                "ends_at": budget.ends_at.isoformat(),
                "available_m3": str(budget.available_m3),
                "evidence_ref": budget.evidence_ref,
            }
            if budget.shared_resource_id is None:
                # Include sequential reservations anywhere in the quota period, not
                # just reservations concurrent with this request.
                read_start, read_end = budget.starts_at, budget.ends_at
            else:
                # Two budgeted nodes of one request would each miss the other's
                # not-yet-inserted reservation, then both rows would be counted later.
                if budget.shared_resource_id in shared_budgets:
                    raise ValueError("SHARED_RESOURCE_BUDGET_DUPLICATED")
                shared_budgets.add(budget.shared_resource_id)
                evidence["shared_resource_id"] = budget.shared_resource_id
                shared_rows = await conn.fetch(
                    SHARED_RESOURCE_WINDOWS_SQL,
                    tenant,
                    budget.shared_resource_id,
                    budget.starts_at,
                    budget.ends_at,
                )
                period_existing = [_window(r) for r in shared_rows]
            period_evidence[str(req.resource_node_id)] = evidence
        rows = await conn.fetch(
            OVERLAP_WINDOWS_SQL, tenant, req.resource_node_id, read_start, read_end
        )
        existing = [_window(r) for r in rows]
        admission = evaluate_admission(
            policy=req.policy,
            existing=existing,
            requested_start=requested_start,
            requested_end=requested_end,
            requested_flow_m3h=req.reserved_flow_m3h,
            derated_capacity_m3h=req.derated_capacity_m3h,
            period_volume_budget=budget,
            period_existing=period_existing,
            opening_flow_m3h=opening_flow_m3h,
        )
        if not admission.eligible:
            raise CapacityNotAdmissible(str(req.resource_node_id), admission)
        peak_over_all = max(peak_over_all, admission.peak_with_request_m3h)

    factors: dict[str, Any] = {}
    if period_evidence:
        factors["period_volume_budgets"] = period_evidence
    if opening_flow_m3h is not None:
        factors["opening_flow_m3h"] = str(opening_flow_m3h)

    # A caller may catch a port error and still commit its outer transaction.
    # Keep evaluation, reservation events and outbox intent in one savepoint.
    async with conn.transaction():
        evaluation_id = await conn.fetchval(
            INSERT_EVALUATION_SQL,
            tenant_id,
            project_id,
            canonical_hydraulic_capability_id,
            execution_ref_type,
            execution_ref_id,
            requested_start,
            requested_end,
            max((r.reserved_flow_m3h for r in resources), default=Decimal("0")),
            min(
                (r.derated_capacity_m3h for r in resources if r.derated_capacity_m3h is not None),
                default=None,
            ),  # maximum_safe_flow_m3h from authoritative capability resolution
            min(
                (r.derated_capacity_m3h for r in resources if r.derated_capacity_m3h is not None),
                default=None,
            ),
            peak_over_all,
            max(
                Decimal("0"),
                min(
                    (
                        r.derated_capacity_m3h
                        for r in resources
                        if r.derated_capacity_m3h is not None
                    ),
                    default=peak_over_all,
                )
                - peak_over_all,
            ),
            None,  # bottleneck_node_id remains unset unless a per-node envelope proves it
            True,
            json.dumps([]),
            json.dumps([]),
            json.dumps(factors),
            capability_digest,
            telemetry_snapshot_version,
            calculation_model_version,
            correlation_id,
        )

        for req in resources:
            reservation_id = await conn.fetchval(
                INSERT_RESERVATION_SQL,
                tenant_id,
                project_id,
                evaluation_id,
                execution_ref_type,
                execution_ref_id,
                req.resource_node_id,
                req.policy.value,
                req.reserved_flow_m3h,
                requested_start,
                requested_end,
                idem,
                correlation_id,
            )
            reservation_ids.append(str(reservation_id))
            await conn.execute(
                INSERT_RESERVATION_EVENT_SQL,
                tenant_id,
                reservation_id,
                "reserved",
                None,
                correlation_id,
                json.dumps({"resource_node_id": str(req.resource_node_id)}),
            )

        dispatch_intent_id = await execution_port.request_dispatch(
            conn,
            tenant_id=tenant,
            evaluation_id=str(evaluation_id),
            reservation_ids=reservation_ids,
            execution_ref_type=execution_ref_type,
            execution_ref_id=execution_ref_id,
            correlation_id=str(correlation_id),
        )

    return ReservationOutcome(
        evaluation_id=str(evaluation_id),
        reservation_ids=tuple(reservation_ids),
        dispatch_intent_id=dispatch_intent_id,
    )


def _bind_mark_failed(
    execution_port: ExecutionRequestPort,
    conn: Any,
    *,
    execution_request_ref: str,
    reason: str,
    correlation_id: Any,
) -> tuple[Callable[..., Awaitable[None]], dict[str, Any]]:
    mark_failed = execution_port.mark_dispatch_failed
    kwargs: dict[str, Any] = {
        "execution_request_ref": execution_request_ref,
        "reason": reason,
        "correlation_id": str(correlation_id) if correlation_id else None,
    }
    signature = inspect.signature(mark_failed)
    try:
        signature.bind(conn, **kwargs)
    except TypeError:
        # Legacy ports predate correlation_id. Select the signature before any writes.
        del kwargs["correlation_id"]
        signature.bind(conn, **kwargs)
    return mark_failed, kwargs


def _sorted_text(values: Sequence[Any]) -> tuple[str, ...]:
    return tuple(sorted(str(value) for value in values))


async def compensate_dispatch_failure(
    conn: Any,
    *,
    tenant_id: UUID,
    reservation_ids: Sequence[str],
    execution_request_ref: str,
    execution_port: ExecutionRequestPort,
    reason: str,
) -> CompensationOutcome:
    """Record a failed dispatch atomically within the caller's transaction.

    Integrity rule (IRR-DISPATCH-COMPENSATION-GROUP-01, unchanged): the caller names the
    COMPLETE evaluation group; its rows are locked ``FOR UPDATE`` in ``reservation_id``
    order inside a savepoint, and every state change, audit event and outbox write goes
    through this connection, so a raised error (including a port error the caller
    catches) leaves no partial effect. A terminal member is never modified.

    Partly terminal groups (IRR-DISPATCH-PARTIAL-TERMINAL-RECOVERY-01). When some members
    are terminal (released/expired/cancelled) and others are live, the live members used
    to keep holding shared capacity indefinitely: ``expire_due`` only expires
    ``'reserved'`` rows, never ``'active'`` ones. Under the same row locks the live
    members are classified by the evidence the platform SoR holds about the WHOLE group,
    because every member belongs to one dispatch:

    * **execution evidence** — a member that is ``'active'`` or ``'released'``, has
      ``activated_at`` set, or has an ``activated``/``released`` event (a member
      ``cancelled`` after activation included). One member carrying it proves the
      dispatch was actuated, so a sibling that still reads ``'reserved'`` is not proof of
      non-execution: its activation receipt may be pending or lost (no production path
      records activations yet, so a missing receipt is not evidence of absence).
    * **provably cancellable** — a live ``'reserved'`` member with no evidence of its own,
      in a group where NO member carries execution evidence (every terminal member is
      ``'expired'``, or ``'cancelled'`` without activation). The dispatch never engaged a
      resource (activation is the actuator receipt; delivery of the outbox dispatch INTENT
      is not), and once the member is ``cancelled`` the v205 transition refuses any later
      activation, so the execution can never consume the capacity handed back.
    * **may have executed / unresolved** — every live member of a group with execution
      evidence. These are HELD: no state change, capacity stays reserved, and they are
      named in the group's reconciliation record. Nothing is released in such a group.

    Released members get ``cancelled`` rows and ``cancelled`` events whose payload carries
    ``outcome = PARTIALLY_TERMINAL_RECOVERED``. The port writes exactly one
    ``partially_terminal_recovered`` outbox record per group listing terminal, released
    and held members (``reconciliation_required`` when any member is held). The request
    is declared ``dispatch_failed`` exactly when members are released, i.e. when no member
    of the group carries execution evidence; otherwise that claim would contradict a
    member that ran. An exact replay returns the recorded outcome without writing; a
    different operation on a recovered group is ``COMPENSATION_CONFLICT``. A group that is
    entirely terminal and was never recovered stays a conflict, and a port that cannot
    record the outcome refuses the partial path before any write.

    Known open gaps (not closed here): IRR-DISPATCH-ALL-LIVE-ACTIVE-CANCEL-01 — the
    whole-group-live path still cancels ``'active'`` members outright (pre-existing
    behaviour; holding them instead is a contract change awaiting a decision), so the
    evidence rule above applies only once a member is terminal.
    IRR-DISPATCH-HELD-RECONCILIATION-CONSUMER-01 — nothing consumes the reconciliation
    record yet (the dispatch relay and the decision-service inbox accept only
    ``dispatch_requested``/``dispatch_failed``), so held members stay held until an
    operator resolves them through ``transition_irrigation_reservation``.
    """

    if not conn.is_in_transaction():
        raise ValueError("COMPENSATION_TRANSACTION_REQUIRED")
    ids = sorted(UUID(value) for value in reservation_ids)
    if not ids:
        raise ValueError("COMPENSATION_RESERVATIONS_REQUIRED")
    if len(set(ids)) != len(ids):
        raise ValueError("COMPENSATION_DUPLICATE_RESERVATION")

    # The request reference identifies this operation. The tenant predicate on the
    # locked rows determines which reservations the operation may change.
    scope_sha256 = hashlib.sha256(b"".join(rid.bytes for rid in ids)).hexdigest()
    identity = {
        "reason": reason,
        "execution_request_ref": execution_request_ref,
        "reservation_scope_sha256": scope_sha256,
    }
    payload = json.dumps(identity)
    async with conn.transaction():
        await conn.execute(SET_TENANT_SQL, str(tenant_id))
        requested = await conn.fetch(
            """SELECT evaluation_id FROM irrigation_resource_reservations
               WHERE tenant_id = $1 AND reservation_id = ANY($2::uuid[])""",
            tenant_id,
            ids,
        )
        if len(requested) != len(ids):
            raise ValueError("COMPENSATION_RESERVATION_NOT_FOUND")
        evaluations = {row["evaluation_id"] for row in requested}
        if len(evaluations) != 1:
            raise ValueError("COMPENSATION_GROUP_MISMATCH")
        evaluation_id = evaluations.pop()
        # One dispatch is emitted for the complete evaluation. Acquire locks in the
        # same order even when callers supply different subsets or ordering.
        rows = await conn.fetch(
            """SELECT reservation_id, evaluation_id, execution_ref_type, execution_ref_id,
                      correlation_id, state, activated_at
               FROM irrigation_resource_reservations
               WHERE tenant_id = $1 AND evaluation_id = $2
               ORDER BY reservation_id FOR UPDATE""",
            tenant_id,
            evaluation_id,
        )
        if [row["reservation_id"] for row in rows] != ids:
            raise ValueError("COMPENSATION_CONFLICT")
        groups = {
            (
                row["evaluation_id"],
                row["execution_ref_type"],
                row["execution_ref_id"],
                row["correlation_id"],
            )
            for row in rows
        }
        if len(groups) != 1:
            raise ValueError("COMPENSATION_GROUP_MISMATCH")

        states = {row["state"] for row in rows}
        correlation_id = rows[0]["correlation_id"]
        if states == {"cancelled"}:
            matching = await conn.fetchval(
                """SELECT count(*) FROM irrigation_resource_reservation_events
                   WHERE tenant_id = $1 AND reservation_id = ANY($2::uuid[])
                     AND event_type = 'cancelled' AND causation_id IS NULL AND payload = $3::jsonb""",
                tenant_id,
                ids,
                payload,
            )
            if matching == len(ids):
                return CompensationOutcome(
                    outcome=COMPENSATED,
                    terminal_reservation_ids=(),
                    released_reservation_ids=_sorted_text(ids),
                    held_for_reconciliation_ids=(),
                    dispatch_failed_emitted=True,
                    replayed=True,
                )
        if not states <= TERMINAL_STATES | LIVE_STATES:
            raise ValueError("COMPENSATION_CONFLICT")

        if states <= LIVE_STATES:
            # Whole group live: the original full compensation. It cancels an 'active' member
            # too (IRR-DISPATCH-ALL-LIVE-ACTIVE-CANCEL-01, open), except one that charged an
            # aquifer: v298 (O8) keeps it active and counted until it is settled.
            if "active" in states and await conn.fetch(AQUIFER_CHARGED_ACTIVE_SQL, tenant_id, ids):
                raise ValueError("COMPENSATION_AQUIFER_SETTLEMENT_REQUIRED")
            mark_failed, kwargs = _bind_mark_failed(
                execution_port,
                conn,
                execution_request_ref=execution_request_ref,
                reason=reason,
                correlation_id=correlation_id,
            )
            for rid in ids:
                await conn.execute(CANCEL_RESERVATION_SQL, tenant_id, rid, reason)
                await conn.execute(
                    INSERT_RESERVATION_EVENT_SQL,
                    tenant_id,
                    rid,
                    "cancelled",
                    None,
                    correlation_id or rid,
                    payload,
                )
            await mark_failed(conn, **kwargs)
            return CompensationOutcome(
                outcome=COMPENSATED,
                terminal_reservation_ids=(),
                released_reservation_ids=_sorted_text(ids),
                held_for_reconciliation_ids=(),
                dispatch_failed_emitted=True,
            )

        # At least one terminal member: partial recovery, or its exact replay.
        find_record = getattr(execution_port, "find_partial_terminal_recovery", None)
        write_record = getattr(execution_port, "record_partial_terminal_recovery", None)
        if find_record is not None:
            # Read under the group's row locks: a concurrent recovery has committed by now.
            recorded = await find_record(
                conn, tenant_id=str(tenant_id), evaluation_id=str(evaluation_id)
            )
            if recorded is not None:
                if any(recorded.get(key) != value for key, value in identity.items()):
                    raise ValueError("COMPENSATION_CONFLICT")
                return CompensationOutcome(
                    outcome=PARTIALLY_TERMINAL_RECOVERED,
                    terminal_reservation_ids=tuple(recorded["terminal_reservation_ids"]),
                    released_reservation_ids=tuple(recorded["released_reservation_ids"]),
                    held_for_reconciliation_ids=tuple(recorded["held_for_reconciliation_ids"]),
                    dispatch_failed_emitted=bool(recorded["dispatch_failed_emitted"]),
                    replayed=True,
                )
        if states <= TERMINAL_STATES:
            # Nothing live to recover and no recovery on record: terminal history stays.
            raise ValueError("COMPENSATION_CONFLICT")
        if find_record is None or write_record is None:
            raise ValueError("COMPENSATION_PARTIAL_RECOVERY_UNSUPPORTED")

        evidenced = {
            row["reservation_id"]
            for row in await conn.fetch(EXECUTION_EVIDENCE_EVENTS_SQL, tenant_id, ids)
        }

        def executed(row: Any) -> bool:
            return (
                row["state"] in ("active", "released")
                or row["activated_at"] is not None
                or row["reservation_id"] in evidenced
            )

        terminal = [row["reservation_id"] for row in rows if row["state"] in TERMINAL_STATES]
        live = [row for row in rows if row["state"] in LIVE_STATES]
        # Classified per GROUP, not per member: one member's execution evidence means the
        # dispatch ran, so no 'reserved' sibling is provably unexecuted.
        emit_failed = not any(executed(row) for row in rows)
        if emit_failed:
            released = [row["reservation_id"] for row in live]
            held: list[Any] = []
        else:
            released = []
            held = [row["reservation_id"] for row in live]
        if emit_failed:
            mark_failed, kwargs = _bind_mark_failed(
                execution_port,
                conn,
                execution_request_ref=execution_request_ref,
                reason=reason,
                correlation_id=correlation_id,
            )

        outcome = CompensationOutcome(
            outcome=PARTIALLY_TERMINAL_RECOVERED,
            terminal_reservation_ids=_sorted_text(terminal),
            released_reservation_ids=_sorted_text(released),
            held_for_reconciliation_ids=_sorted_text(held),
            dispatch_failed_emitted=emit_failed,
        )
        release_payload = json.dumps({**identity, "outcome": PARTIALLY_TERMINAL_RECOVERED})
        for rid in released:
            status = await conn.execute(CANCEL_UNEXECUTED_RESERVATION_SQL, tenant_id, rid, reason)
            if status != "UPDATE 1":
                raise ValueError("COMPENSATION_CONFLICT")
            await conn.execute(
                INSERT_RESERVATION_EVENT_SQL,
                tenant_id,
                rid,
                "cancelled",
                None,
                correlation_id or rid,
                release_payload,
            )
        await write_record(
            conn,
            tenant_id=str(tenant_id),
            evaluation_id=str(evaluation_id),
            payload={
                **identity,
                "evaluation_id": str(evaluation_id),
                "outcome": PARTIALLY_TERMINAL_RECOVERED,
                "terminal_reservation_ids": list(outcome.terminal_reservation_ids),
                "released_reservation_ids": list(outcome.released_reservation_ids),
                "held_for_reconciliation_ids": list(outcome.held_for_reconciliation_ids),
                "reconciliation_required": bool(held),
                "dispatch_failed_emitted": emit_failed,
                "correlation_id": str(correlation_id) if correlation_id else None,
                "causation_id": execution_request_ref,
            },
            correlation_id=str(correlation_id) if correlation_id else None,
        )
        if emit_failed:
            await mark_failed(conn, **kwargs)
        return outcome
