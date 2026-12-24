"""Single governed entry point: intent → authoritative resolution → atomic reservation intent.

Shared-aquifer share (IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01): when the target's field
draws on a well (``aquifer_allocation_blocker``), the path's origin ``source`` node carries
the aquifer budget and the adapter receives ``aquifer_period_budget_resolver`` with the
planned ``budget_digest``; approved budgets only. A known well origin without a field
assignment is refused. Non-well origins reserve as before.
Everything here before the adapter is a read on the caller's tenant-scoped connection; the
adapter's ``activation_guard`` still precedes every tenant GUC, lock and write.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID

from api.canonical_well_capability import AQUIFER_ALLOCATION_UNVERIFIED
from api.irrigation_activation_gate import activation_guard as build_activation_guard
from api.irrigation_authoritative_resolver import resolve_authoritative_intent
from api.irrigation_reservation_adapter import (
    ExecutionRequestPort,
    ReservationOutcome,
    reserve_and_request_dispatch_db,
)
from api.irrigation_source_binding import (
    aquifer_allocation_blocker,
    aquifer_period_budget_resolver,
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
) -> ReservationOutcome:
    """Reserve one target's resolved path; a well field also charges its aquifer share.

    ``aquifer_budget_digest`` is the ``budget_digest`` of the ``remaining_aquifer_allocation``
    view the plan was made from. It is required when the field draws on a well
    (``AQUIFER_BUDGET_DIGEST_REQUIRED``) and ignored otherwise.
    ``idempotency_key`` defaults to the adapter's ``<ref type>:<ref id>``; a caller that may
    reserve again for one execution after an earlier reservation was released names its own.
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
    )
