"""Authoritative IRR-F01 target→path→resource/capability resolver.

Callers provide only an execution intent. Resource identities, policies, and capacities are
read inside the same transaction from v196/v171/v175; caller-supplied resource lists are not
an authority boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.canonical_hydraulic_capability import (
    HYDRAULIC_REQUALIFICATION_REQUIRED,
)
from api.canonical_hydraulic_capability import (
    PRODUCT_VERSION as HYDRAULIC_PRODUCT_VERSION,
)
from api.irrigation_capacity_reservation import ResourcePolicy
from api.irrigation_path_query import PERSISTED_UPSTREAM_PATH_CTE, PathStatus
from api.irrigation_reservation_adapter import ResourceRequest

TARGET_SQL = """
SELECT b.terminal_node_id, b.target_version_id, b.valid_from, b.valid_to
FROM irrigation_target_bindings b
WHERE b.tenant_id=$1 AND b.project_id=$2 AND b.target_type=$3 AND b.target_id=$4
  AND b.valid_from < $5 AND (b.valid_to IS NULL OR b.valid_to > $6)
LIMIT 2
"""
NODE_SQL = """
SELECT id,node_type,asset_ref FROM irrigation_hydraulic_nodes
WHERE tenant_id=$1 AND project_id=$2 AND id=ANY($3::uuid[])
"""
CAPABILITY_SQL = """
SELECT capability_id,maximum_deliverable_flow_lps,capability_digest,
       payload->>'product_version' AS product_version
FROM canonical_hydraulic_capabilities
WHERE tenant_id=$1 AND project_id=$2 AND status IN ('verified','degraded')
  AND operational_eligible=true
ORDER BY created_at DESC LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class ResolvedHydraulicIntent:
    terminal_node_id: UUID
    path_node_ids: tuple[UUID, ...]
    resources: tuple[ResourceRequest, ...]
    capability_id: str
    capability_digest: str
    # ``node_type`` of each ``path_node_ids`` entry, origin first (``source`` or ``reservoir``).
    node_types: tuple[str, ...] = ()


_POLICY_BY_NODE = {
    "valve": ResourcePolicy.EXCLUSIVE,
    "zone": ResourcePolicy.EXCLUSIVE,
    "machine_inlet": ResourcePolicy.EXCLUSIVE,
    "source": ResourcePolicy.SHARED_CAPACITY,
    "reservoir": ResourcePolicy.SHARED_CAPACITY,
    "pump": ResourcePolicy.SHARED_CAPACITY,
    "filter": ResourcePolicy.SHARED_CAPACITY,
    "junction": ResourcePolicy.SHARED_CAPACITY,
}


async def _resolve_target_terminal(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    target_type: str,
    target_id: str,
    target_version_id: str,
    at_time: datetime,
    requested_end: datetime,
) -> UUID:
    """Require one version-pinned binding for the entire half-open reservation window."""
    if requested_end <= at_time:
        raise ValueError("REQUEST_INTERVAL_INVALID")
    # The open-binding unique index does not exclude overlapping closed histories.
    # Do not filter versions before checking ambiguity: a successor inside the window
    # can invalidate even an apparently covering requested version.
    bindings = await conn.fetch(
        TARGET_SQL, tenant_id, project_id, target_type, target_id, requested_end, at_time
    )
    if not bindings:
        raise ValueError("TARGET_BINDING_NOT_FOUND")
    if len(bindings) != 1:
        raise ValueError("TARGET_BINDING_AMBIGUOUS")
    binding = bindings[0]
    if binding["target_version_id"] != target_version_id:
        raise ValueError("TARGET_BINDING_NOT_FOUND")
    if binding["valid_from"] > at_time or (
        binding["valid_to"] is not None and binding["valid_to"] < requested_end
    ):
        raise ValueError("TARGET_BINDING_WINDOW_UNCOVERED")
    return UUID(str(binding["terminal_node_id"]))


async def resolve_authoritative_intent(
    conn: Any,
    *,
    tenant_id: UUID,
    project_id: UUID,
    target_type: str,
    target_id: str,
    target_version_id: str,
    at_time: datetime,
    requested_end: datetime,
    requested_flow_m3h: Decimal,
) -> ResolvedHydraulicIntent:
    terminal = await _resolve_target_terminal(
        conn,
        tenant_id=tenant_id,
        project_id=project_id,
        target_type=target_type,
        target_id=target_id,
        target_version_id=target_version_id,
        at_time=at_time,
        requested_end=requested_end,
    )
    rows = await conn.fetch(PERSISTED_UPSTREAM_PATH_CTE, tenant_id, project_id, terminal, 32)
    if any(bool(r["cycle"]) for r in rows):
        raise ValueError(PathStatus.INVALID_CYCLE.value)
    source_rows = [r for r in rows if r["node_type"] in ("source", "reservoir")]
    if not source_rows:
        raise ValueError(PathStatus.UNREACHABLE.value)
    paths = {tuple(reversed(tuple(r["path"]))) for r in source_rows}
    if len(paths) != 1:
        raise ValueError(PathStatus.MULTIPLE.value)
    path = next(iter(paths))
    nodes = await conn.fetch(NODE_SQL, tenant_id, project_id, list(path))
    by_id = {UUID(str(r["id"])): r for r in nodes}
    if len(by_id) != len(path):
        raise ValueError("PATH_NODE_MISSING")
    cap = await conn.fetchrow(CAPABILITY_SQL, tenant_id, project_id)
    if cap is None or cap["maximum_deliverable_flow_lps"] is None:
        raise ValueError("VERIFIED_CAPABILITY_NOT_FOUND")
    if cap["product_version"] != HYDRAULIC_PRODUCT_VERSION:
        raise ValueError(HYDRAULIC_REQUALIFICATION_REQUIRED)
    capacity = Decimal(str(cap["maximum_deliverable_flow_lps"])) * Decimal("3.6")
    resources = tuple(
        ResourceRequest(
            UUID(str(node_id)),
            _POLICY_BY_NODE[by_id[UUID(str(node_id))]["node_type"]],
            requested_flow_m3h,
            capacity,
        )
        for node_id in path
    )
    return ResolvedHydraulicIntent(
        UUID(str(terminal)),
        tuple(UUID(str(x)) for x in path),
        resources,
        str(cap["capability_id"]),
        str(cap["capability_digest"]),
        tuple(str(by_id[UUID(str(node_id))]["node_type"]) for node_id in path),
    )
