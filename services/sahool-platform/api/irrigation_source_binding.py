"""H5.1 server-authoritative field↔water-source binding resolution (pure DB logic).

The salinity gate must derive the water source from SoR, never from client input. This module
owns the exact SQL and the decision-grade sample-selection policy, and is imported by BOTH the
served MPC recommendation route (which wraps it in a tenant-scoped connection) and the real-PG
certification test (which drives it against a live database as a restricted NOBYPASSRLS role).
Keeping the SQL here — not inlined in the router — means the certification test exercises the
REAL query, not a copy.

Resolution rule: for a field at instant ``now``, the active bindings are the rows with
``status='active'`` whose validity window covers ``now``, ordered by ``priority`` (lower = primary).
Every active source is returned so a sensitive gate can fail closed on the worst of a blend. For
each source, the latest DECISION-GRADE water-quality sample observed at or before ``now`` is
selected (estimated/measured are excluded — see canonical_well_capability.DECISION_GRADE_SAMPLE_QUALITIES); when only lower-grade
samples observed at or before ``now`` exist that fact is surfaced so the verdict can distinguish
"no sample" from "unvalidated". This is observation-time selection, not a reconstruction of
when evidence was ingested or certified.

The blend actually applied to the field is summarised by ``summarize_blend_water_quality``: EC of
the blend from the declared mixing ratios, and SAR only from blended ion concentrations. It is
advisory provenance — the gate above still fails closed on the worst active source.

Shared-aquifer budget over the EXISTING allocation source (v170 + v293),
IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01: the section at the end of this module, next to
``aquifer_allocation_blocker`` whose well predicate it shares.

Design: ``docs/farmland/AQUIFER_BUDGET_DESIGN.md``. A budget is an
``irrigation_water_allocations`` row with ``budget_kind`` set (v293): an authority, a version,
a validity, an explicit ``quota_period`` and an aquifer identity (``shared_resource_ref``).
No second allocation store and no second reservation lifecycle exist here:

* ``remaining_aquifer_allocation`` is the read both MPC paths use. It resolves the field's
  well source the way ``aquifer_allocation_blocker`` does, picks the one budget row whose
  period and validity contain the window, and reports
  ``remaining = share − proven use − unsettled reservations − unbooked use`` in m³.
* ``aquifer_period_budget_resolver`` plugs into the existing ``resolve_period_volume_budget``
  seam of the reservation adapter's ``reserve_and_request_dispatch_db``. It locks the
  aquifer (after the adapter's node locks), re-reads the row ``FOR SHARE``, re-verifies the
  planned version, and hands the adapter ``share − proven use − unbooked use``; the adapter
  adds every outstanding reservation charged to the same aquifer under that lock. The governed entry
  point ``irrigation_authoritative_reservation.reserve_authoritative_intent`` passes it for
  every field that draws on a well (approved budgets only, planned ``budget_digest``
  required). Its callers are manual irrigation (ADR-0046) and, behind
  ``AUTOMATIC_IRRIGATION_RESERVATION_ENABLED``, automatic irrigation (ADR-0058); both settle
  through ``settle_aquifer_reservation``. ``revoke_aquifer_budget`` has no production caller
  (IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01).
* ``settle_aquifer_reservation`` moves one reservation's proven volume into
  ``daily_used_m3`` and the reservation ``active → released`` (v205 transition function) in
  one savepoint, so consumption is never counted as both used and reserved.

A ``declared_synthetic`` budget is readable (``operational_authority=False``) but the
reservation resolver refuses it unless the caller declares ``allow_synthetic=True``.

* ``aquifer_plan_budget`` is the planning read for a window that spans several quota
  periods (a daily plan's days, an hourly plan's 48 h). It walks the periods in order with
  ``remaining_aquifer_allocation`` (so each period is the same row and version a reservation
  re-verifies) and reports the smallest remaining share: a plan whose whole volume fits the
  smallest period fits every period. ``approved_aquifer_plan_budget`` is the operational
  form both MPC paths use: approved periods only, any read failure is no budget.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Literal

from core.irrigation_water_analysis import BLEND_ION_FIELDS, compute_blend_water_quality
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.canonical_well_capability import (
    AQUIFER_ALLOCATION_UNVERIFIED,
    DECISION_GRADE_SAMPLE_QUALITIES,
    wq_source_state_sql,
)
from api.irrigation_capacity_reservation import (
    PeriodVolumeBudget,
    ResourcePolicy,
    ResourceRef,
    advisory_lock_key,
)
from api.irrigation_reservation_adapter import (
    ADVISORY_XACT_LOCK_SQL,
    SET_TENANT_SQL,
    SHARED_RESOURCE_WINDOWS_SQL,
    ResourceRequest,
)
from api.irrigation_reservation_lifecycle import transition
from api.lexicographic_irrigation_mpc import DECISION_DEPTH_PLACES

# Sorted for a deterministic bound parameter (list, not set — asyncpg binds text[]).
DECISION_GRADE_SAMPLE_QUALITY_LIST = sorted(DECISION_GRADE_SAMPLE_QUALITIES)

# Resolve active bindings and their evidence in one tenant-scoped statement, over the
# (tenant_id, water_source_id, sampled_at) index. The latest eligible sample observed no later than
# the evaluation instant is kept even if its EC is missing. For equal sample times, prefer missing
# EC, then highest EC, so conflicting evidence cannot select a less restrictive result; id breaks
# a stable tie. During the v312 rollout, nullable ion keys are decoded
# from the selected sample: a missing column is SQL NULL, and observed zeros stay numeric.
# Keep the tenant, sample selection and salinity evidence in the same statement.
# DECISION-02: which samples count (corrections, rejections) and the three hazards that block
# without waiting come from one definition shared with the writer (wq_source_state_sql).
ACTIVE_BINDINGS_SQL = f"""
SELECT a.water_source_id,
       a.priority,
       a.mixing_ratio,
       s.maximum_allowed_ec_ds_m,
       latest.id AS sample_id,
       latest.ec_ds_m,
       latest.sampled_at,
       latest.quality,
       CASE WHEN latest.quality = 'certified' AND latest.ph BETWEEN 0 AND 14
                 AND latest.evidence->>'writer' = 'wat11_water_quality_samples'
                 AND btrim(latest.laboratory) <> ''
                 AND btrim(latest.evidence->>'report_ref') <> ''
                 AND (btrim(latest.evidence->>'decision_grade_approved_by') <> ''
                      OR (btrim(latest.evidence->>'second_approver') <> ''
                          AND latest.evidence->>'first_approver' <> latest.evidence->>'second_approver'))
                 -- Salinity's same-instant tie breaker has no authority to pick a pH.
                 AND NOT state.latest_time_tie
            THEN latest.ph END AS certified_lab_ph,
       ions.sodium_meq_l,
       ions.calcium_meq_l,
       ions.magnesium_meq_l,
       ions.boron_mg_l,
       ions.chloride_mg_l,
       latest.id IS NULL AND state.any_sample AS non_decision_grade_sample_present,
       state.pending_hazard AS pending_hazard_present,
       state.unvalidated_hazard AS unvalidated_hazard_present,
       state.late_hazard AS late_hazard_present,
       state.stop_review_recorders
FROM field_irrigation_source_assignments a
JOIN irrigation_water_sources s
  ON s.id = a.water_source_id AND s.tenant_id = a.tenant_id
CROSS JOIN LATERAL (
    {wq_source_state_sql("a.tenant_id", "a.water_source_id", "s.maximum_allowed_ec_ds_m")}
) state
LEFT JOIN irrigation_water_quality_samples latest
  ON latest.id = state.latest_id AND latest.tenant_id = a.tenant_id
LEFT JOIN LATERAL jsonb_to_record(to_jsonb(latest)) AS ions(
    sodium_meq_l numeric, calcium_meq_l numeric, magnesium_meq_l numeric,
    boron_mg_l numeric, chloride_mg_l numeric
) ON true
WHERE a.field_id = $1
  AND a.status = 'active'
  AND a.valid_from <= $2
  AND (a.valid_to IS NULL OR a.valid_to > $2)
ORDER BY a.priority, a.water_source_id
"""


async def aquifer_allocation_blocker(
    conn: Any,
    field_id: str,
    *,
    tenant_id: str,
    start: datetime,
    end: datetime,
    season_id: str | None = None,
    raise_on_read_error: bool = False,
) -> str | None:
    """Block unresolved well allocation, including a current-season persisted well graph."""
    import asyncpg

    try:
        has_well = await conn.fetchval(
            """
            SELECT CASE WHEN current_setting('app.current_tenant', true) = $4::text
            THEN EXISTS (
                SELECT 1 FROM field_irrigation_source_assignments a
                JOIN irrigation_water_sources s
                  ON (s.id, s.tenant_id) = (a.water_source_id, a.tenant_id)
                WHERE a.tenant_id = ($4::text)::uuid AND a.field_id = $1
                  AND a.status = 'active' AND s.source_type = 'well'
                  AND a.valid_from < $3 AND (a.valid_to IS NULL OR a.valid_to > $2)
            ) END
            """,
            field_id,
            start,
            end,
            str(tenant_id),
        )
        if has_well is False and season_id is not None:
            # A well graph survives missing/expired source assignments. Daily MPC
            # must not regain eligibility by losing that separate binding row.
            has_well = await conn.fetchval(
                """
                SELECT COALESCE((
                    SELECT well_id IS NOT NULL
                    FROM canonical_irrigation_capability_graphs
                    WHERE tenant_id::text = $1 AND field_id = $2 AND season_id = $3
                    ORDER BY created_at DESC
                    LIMIT 1
                ), FALSE)
                """,
                str(tenant_id),
                field_id,
                season_id,
            )
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        if raise_on_read_error:
            raise
        return "water_source_binding_unresolved"
    if has_well is None:
        return "water_source_binding_unresolved"
    return AQUIFER_ALLOCATION_UNVERIFIED if has_well else None


async def source_assignment_transition_blocker(
    conn: Any,
    field_id: str,
    *,
    tenant_id: str,
    start: datetime,
    end: datetime,
    expected_source_ids: set[str] | None = None,
    raise_on_read_error: bool = False,
) -> str | None:
    """A single source proof cannot authorize a window spanning an assignment change.

    The interval is half-open. A boundary at its end does not affect the plan. If the
    caller supplied the sources from a prior quality read, also reject a changed binding.
    This is a conservative planning guard, not a reservation or a forecast of quality.
    """
    import asyncpg

    if start >= end:
        return "water_source_binding_unresolved"
    try:
        changed = await conn.fetchval(
            """
            SELECT CASE WHEN current_setting('app.current_tenant', true) = $4::text
            THEN EXISTS (
                SELECT 1 FROM field_irrigation_source_assignments a
                WHERE a.tenant_id = ($4::text)::uuid AND a.field_id = $1
                  AND a.status = 'active'
                  AND (
                      (a.valid_from > $2 AND a.valid_from < $3)
                      OR (a.valid_to > $2 AND a.valid_to < $3)
                  )
            ) OR (
                $5::text[] IS NOT NULL AND ARRAY(
                    SELECT DISTINCT a.water_source_id::text
                    FROM field_irrigation_source_assignments a
                    WHERE a.tenant_id = ($4::text)::uuid AND a.field_id = $1
                      AND a.status = 'active' AND a.valid_from <= $2
                      AND (a.valid_to IS NULL OR a.valid_to > $2)
                    ORDER BY a.water_source_id::text
                ) <> $5::text[]
            ) END
            """,
            field_id,
            start,
            end,
            str(tenant_id),
            None if expected_source_ids is None else sorted(expected_source_ids),
        )
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        if raise_on_read_error:
            raise
        return "water_source_binding_unresolved"
    if changed is True:
        return "water_source_assignment_changes_in_horizon"
    if changed is not False:
        return "water_source_binding_unresolved"
    return None


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _sample_ion(value: Any) -> float | None:
    """An observed concentration in meq/L, or unknown; never infer or impute."""
    return _nonnegative_sample_number(value)


def _nonnegative_sample_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    # A nonzero NUMERIC below binary64 range must not appear as an observed zero.
    if not math.isfinite(number) or number < 0 or (number == 0 and value != 0):
        return None
    return number


def pending_hazard_from_row(row: Any, key: str = "pending_hazard_present") -> bool:
    """DECISION-02: a row that cannot prove there is no pending or unvalidated hazard blocks."""
    return row.get(key, True) is not False


async def resolve_active_bindings(
    conn: Any, field_id: str, *, now: datetime, include_lab_ph: bool = False
) -> list[dict[str, Any]]:
    """Resolve active water-source bindings and decision-grade samples as of ``now``.

    ``conn`` is any object exposing asyncpg's ``fetch`` already scoped
    to the caller's tenant (RLS via ``app.current_tenant``). Returns one dict per active source,
    ordered by priority. Never raises for an empty result — an empty list means "no active binding".
    """
    rows = await conn.fetch(ACTIVE_BINDINGS_SQL, field_id, now, DECISION_GRADE_SAMPLE_QUALITY_LIST)
    bindings: list[dict[str, Any]] = []
    for row in rows:
        water_quality: dict[str, Any] | None = None
        if row["quality"] is not None:
            sampled_at = row["sampled_at"]
            water_quality = {
                "ec_ds_m": _float(row["ec_ds_m"]),
                "sampled_at": sampled_at.isoformat()
                if hasattr(sampled_at, "isoformat")
                else str(sampled_at),
                "quality": row["quality"],
                **{
                    k: _sample_ion(row.get(k))
                    for k in (*BLEND_ION_FIELDS, "boron_mg_l", "chloride_mg_l")
                },
            }
            if include_lab_ph:
                # Preserve the same authoritative sample and its corrections. No pH
                # is copied from a different sample, estimated or blended.
                water_quality["certified_lab_ph"] = _nonnegative_sample_number(
                    row.get("certified_lab_ph")
                )
        sample_id = row.get("sample_id")
        bindings.append(
            {
                "water_source_id": str(row["water_source_id"]),
                "water_quality_sample_id": str(sample_id) if sample_id is not None else None,
                "priority": int(row["priority"]),
                "mixing_ratio": _float(row["mixing_ratio"]),
                "maximum_allowed_ec_ds_m": _float(row["maximum_allowed_ec_ds_m"]),
                "water_quality": water_quality,
                "non_decision_grade_sample_present": row["non_decision_grade_sample_present"],
                "pending_hazard_present": pending_hazard_from_row(row),
                "unvalidated_hazard_present": pending_hazard_from_row(
                    row, "unvalidated_hazard_present"
                ),
                "late_hazard_present": pending_hazard_from_row(row, "late_hazard_present"),
                "stop_review_recorders": list(row.get("stop_review_recorders") or []),
            }
        )
    return bindings


def summarize_blend_water_quality(
    bindings: list[dict[str, Any]], *, round_for_display: bool = True
) -> dict[str, Any]:
    """EC/SAR of the water actually applied: the active sources blended by ``mixing_ratio``.

    EC is the volume-weighted mean of each source's decision-grade EC. SAR is computed only from
    blended Na/Ca/Mg (meq/L) — never as a weighted mean of per-source SARs, which is a different
    and wrong number. Nullable v312 ion concentrations come exclusively from the same
    selected decision-grade sample. Unknown ions stay unknown: no reconstruction
    from per-source SAR or older samples, and no fabricated zero concentrations.

    Advisory only: it does NOT relax the per-source gate (``gate_effect`` says so explicitly).
    """
    components = []
    for b in bindings:
        wq = b.get("water_quality") or {}
        components.append(
            {
                "source_id": b.get("water_source_id"),
                "mixing_ratio": b.get("mixing_ratio"),
                "ec_ds_m": wq.get("ec_ds_m"),
                **{k: wq.get(k) for k in (*BLEND_ION_FIELDS, "boron_mg_l", "chloride_mg_l")},
            }
        )
    out = compute_blend_water_quality(components, round_for_display=round_for_display)
    out["gate_effect"] = "advisory_worst_source_gate_unchanged"
    return out


# ── Shared-aquifer budget over the EXISTING allocation source (v170 + v293) ──────────────────
# Design: docs/farmland/AQUIFER_BUDGET_DESIGN.md. Folded into this module (rather than a new
# api/aquifer_budget.py) so the platform module-growth ratchet stays at its baseline; the read
# path shares FIELD_WELL_SOURCES_SQL's predicate with aquifer_allocation_blocker above.

SCHEMA_VERSION = "aquifer_allocation_view.v1"
PLAN_SCHEMA_VERSION = "aquifer_plan_budget.v1"
BUDGET_KIND_APPROVED = "approved"
BUDGET_KIND_SYNTHETIC = "declared_synthetic"
AQUIFER_LOCK_RESOURCE_TYPE = "aquifer_shared_resource"
# Fixed namespace: the aquifer reference is text, the lock key scheme takes a UUID.
_AQUIFER_LOCK_NAMESPACE = uuid.UUID("5d1f7a52-6a0e-4c3e-9a51-3f0b1c9e2a93")
_VOLUME_PLACES = 6
# v293 ck_water_allocation_budget_shared_resource_canonical: one spelling per aquifer.
_CANONICAL_SHARED_RESOURCE = re.compile(r"[a-z0-9][a-z0-9:._-]*")

# The well sources a field draws on over the window — the same predicate as
# aquifer_allocation_blocker above, so gate and budget agree.
FIELD_WELL_SOURCES_SQL = """
SELECT DISTINCT a.water_source_id, a.valid_from, a.valid_to
FROM field_irrigation_source_assignments a
JOIN irrigation_water_sources s
  ON (s.id, s.tenant_id) = (a.water_source_id, a.tenant_id)
WHERE a.tenant_id = $1::uuid AND a.field_id = $2
  AND a.status = 'active' AND s.source_type = 'well'
  AND a.valid_from < $4 AND (a.valid_to IS NULL OR a.valid_to > $3)
ORDER BY a.water_source_id
"""

# The single live budget row of a source whose quota period and validity contain the window.
# v293's exclusion constraint leaves at most one budget row per source per instant.
_BUDGET_ROW_COLUMNS = """
SELECT id, water_source_id, season_id, daily_allocation_m3, daily_used_m3,
       budget_kind, budget_authority_ref, budget_version, shared_resource_ref,
       budget_valid_from, budget_valid_to,
       lower(quota_period) AS period_start, upper(quota_period) AS period_end,
       budget_approved_by, budget_approved_at
FROM irrigation_water_allocations
"""
ACTIVE_BUDGET_SQL = (
    _BUDGET_ROW_COLUMNS
    + """
WHERE tenant_id = $1::uuid AND water_source_id = $2
  AND budget_kind IS NOT NULL AND budget_revoked_at IS NULL
  AND quota_period @> tstzrange($3, $4, '[)')
  AND budget_valid_from <= $3 AND budget_valid_to >= $4
"""
)
ACTIVE_BUDGET_FOR_SHARE_SQL = ACTIVE_BUDGET_SQL + "FOR SHARE\n"

# The live budget periods of a source that overlap a window, in order. v293's exclusion
# constraint makes them disjoint, so walking them either covers the window or shows a gap.
OVERLAPPING_BUDGET_PERIODS_SQL = """
SELECT lower(quota_period) AS period_start, upper(quota_period) AS period_end
FROM irrigation_water_allocations
WHERE tenant_id = $1::uuid AND water_source_id = $2
  AND budget_kind IS NOT NULL AND budget_revoked_at IS NULL
  AND quota_period && tstzrange($3, $4, '[)')
ORDER BY lower(quota_period)
"""

# The budgeted hydraulic node. An aquifer share is drawn at a supply ('source') node, never at
# a valve, zone or junction, and only at the node of the field's own well source: v297 (O7)
# binds a source node to its water source with a composite FK (water_source_id, tenant_id).
# The adapter's advisory locks serialize reservations, not direct owner edits.
# Keep the node binding and its source classification stable until caller commit.
BUDGETED_NODE_SQL = """
SELECT node_type, water_source_id FROM irrigation_hydraulic_nodes
WHERE tenant_id = $1::uuid AND id = $2
FOR SHARE
"""
BUDGETED_SOURCE_SQL = """
SELECT source_type FROM irrigation_water_sources
WHERE tenant_id = $1::uuid AND id = $2
FOR SHARE
"""

# Settlement: the reservation, its state and the budget its evaluation charged it to.
RESERVATION_BINDING_SQL = """
SELECT r.reservation_id, r.state, lower(r.active_interval) AS starts_at,
       upper(r.active_interval) AS ends_at,
       e.derating_factors -> 'period_volume_budgets'
         -> (r.resource_node_id::text) ->> 'shared_resource_id' AS shared_resource_id
FROM irrigation_resource_reservations r
JOIN hydraulic_capacity_evaluations e
  ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
WHERE r.tenant_id = $1::uuid AND r.reservation_id = $2
"""
LOCK_RESERVATION_SQL = """
SELECT state FROM irrigation_resource_reservations
WHERE tenant_id = $1::uuid AND reservation_id = $2 FOR UPDATE
"""
# Revoked rows still receive proven use: the water was drawn while the budget stood.
SETTLEMENT_BUDGET_SQL = """
SELECT id FROM irrigation_water_allocations
WHERE tenant_id = $1::uuid AND shared_resource_ref = $2 AND budget_kind IS NOT NULL
  AND quota_period @> tstzrange($3, $4, '[)')
FOR UPDATE
"""
# v298 (O8): the settlement the reservation guard requires; v298 books proven_m3 when it is written.
BUDGET_USED_SQL = """
SELECT daily_used_m3 FROM irrigation_water_allocations WHERE tenant_id = $1::uuid AND id = $2
"""
RECORD_SETTLEMENT_SQL = """
UPDATE irrigation_resource_reservations
SET aquifer_settled_budget_id = $3, aquifer_settled_proven_m3 = $4,
    aquifer_settled_xact = pg_current_xact_id(), aquifer_settled_at = NOW()
WHERE tenant_id = $1::uuid AND reservation_id = $2 AND state = 'active'
"""
REVOKE_BUDGET_SQL = """
UPDATE irrigation_water_allocations
SET budget_revoked_at = NOW(), budget_revocation_reason = $4, updated_at = NOW()
WHERE tenant_id = $1::uuid AND shared_resource_ref = $2 AND budget_version = $3
  AND budget_kind IS NOT NULL AND budget_revoked_at IS NULL
"""


# Real use of a manual run that no settlement has booked, from its append-only events: water above
# the share (v170 refuses to book it) and emergency use. A run belongs to the period of its
# recorded start (approved → started; an observation repeats the current state on both sides), on
# the aquifer that start names. An emergency whose aquifer was unknown at the start names its well
# sources instead, and counts against the budget of each.
UNBOOKED_USE_SQL = """
SELECT s.payload #>> '{water_reservation,planned_m3}' AS planned_m3,
       c.event_id IS NOT NULL AS confirmed,
       s.payload #>> '{water_reservation,exception}' IS NOT NULL AS emergency,
       COALESCE(c.payload #>> '{aquifer_settlement,measured_m3}',
                c.payload #>> '{aquifer_settlement,estimated_m3}',
                c.payload #>> '{aquifer_settlement,volume_m3}') AS used_m3,
       c.payload #>> '{aquifer_settlement,volume_basis}' AS volume_basis,
       r.state, r.reserved_flow_m3h, lower(r.active_interval) AS starts_at,
       upper(r.active_interval) AS ends_at
FROM irrigation_manual_execution_events s
LEFT JOIN irrigation_manual_execution_events c
  ON c.tenant_id = s.tenant_id AND c.execution_id = s.execution_id
 AND c.from_state = 'stopped' AND c.to_state = 'confirmed'
LEFT JOIN (irrigation_resource_reservations r
           JOIN hydraulic_capacity_evaluations e
             ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
            AND e.derating_factors -> 'period_volume_budgets'
                  -> (r.resource_node_id::text) ->> 'shared_resource_id' = $2::text)
  ON r.tenant_id = s.tenant_id AND r.execution_ref_type = 'manual_execution'
 AND r.execution_ref_id = s.execution_id::text
WHERE s.tenant_id = $1::uuid AND s.from_state = 'approved' AND s.to_state = 'started'
  AND s.occurred_at >= $3 AND s.occurred_at < $4
  AND r.aquifer_settled_xact IS NULL
  AND (s.payload #>> '{water_reservation,shared_resource_id}' = $2::text
       OR (s.payload #>> '{water_reservation,shared_resource_id}' IS NULL
           AND s.payload #> '{water_reservation,water_source_ids}' ? $5::text))
"""

# The well sources a field draws on, locked so that ending an assignment waits for the caller's
# commit; the read that follows is a fresh statement. A field whose assignment is missing is still
# placed by the well of its season's latest capability graph, as in aquifer_allocation_blocker.
LOCK_FIELD_ASSIGNMENTS_SQL = """
SELECT 1 FROM field_irrigation_source_assignments
WHERE tenant_id = $1::uuid AND field_id = $2 FOR SHARE
"""
GRAPH_WELL_SOURCE_SQL = """
SELECT w.water_source_id FROM canonical_irrigation_capability_graphs g
JOIN irrigation_wells w ON (w.id, w.tenant_id) = (g.well_id, g.tenant_id)
WHERE g.tenant_id = $1::uuid AND g.field_id = $2 AND g.season_id = $3
ORDER BY g.created_at DESC LIMIT 1
"""
# v293 leaves one budget row per source per instant, revoked ones included: the identity of the
# aquifer outlives its budget's revocation.
SOURCE_AQUIFER_SQL = """
SELECT shared_resource_ref FROM irrigation_water_allocations
WHERE tenant_id = $1::uuid AND water_source_id = $2 AND budget_kind IS NOT NULL
  AND quota_period @> $3::timestamptz
"""


async def lock_field_water_sources(
    conn: Any, tenant_id: Any, field_id: str, *, wait: bool = True
) -> None:
    """Order a decision on the field's water source against every change of that source.

    v353's triggers take the same key for any writer of the field's assignments or of the type of
    a source it draws on, so what is read after this call holds until the caller's commit. Take it
    before the hydraulic nodes, the source rows and the aquifer. Never for a stop, a close or a
    settlement: those must not wait for a person editing sources. Waits at most ``LOCK_WAIT_S``.
    ``wait=False`` for a caller that already holds a row a stop needs (``fields``, or a manual
    execution): it is refused at once, so the stop does not wait behind it.
    """
    from api.idempotency import WriteInProgress, take_lock

    key = f"field-water-source:{uuid.UUID(str(tenant_id))}:{field_id}"
    if wait:
        await take_lock(conn, "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)
    elif not await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))", key):
        raise WriteInProgress()


class AquiferBudgetUnresolvable(ValueError):
    """The field's budget cannot be identified without guessing (e.g. two well sources)."""


@dataclass(frozen=True, slots=True)
class AquiferAllocationView:
    schema_version: str
    budget_id: str
    budget_version: str
    budget_kind: str
    operational_authority: bool
    shared_resource_id: str
    water_source_id: str
    season_id: str
    field_id: str
    window_start: datetime
    window_end: datetime
    period_start: datetime
    period_end: datetime
    valid_from: datetime
    valid_to: datetime
    share_m3: Decimal
    used_m3: Decimal
    unsettled_reserved_m3: Decimal
    remaining_m3: Decimal
    deficit_m3: Decimal
    authority_ref: str
    approved_by: str
    approved_at: datetime
    budget_digest: str
    digest: str
    # Recorded real use that no settlement has booked, already subtracted from remaining_m3.
    unbooked_use_m3: Decimal = Decimal(0)

    def to_dict(self) -> dict[str, Any]:
        return {key: _jsonable(value) for key, value in asdict(self).items()}


@dataclass(frozen=True, slots=True)
class AquiferSettlement:
    budget_id: str
    reservation_id: str
    shared_resource_id: str
    proven_m3: Decimal
    used_m3_after: Decimal


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        {k: _jsonable(v) for k, v in payload.items()}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _require_zoned(start: datetime, end: datetime) -> None:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("AQUIFER_TIMESTAMP_UNZONED")
    if end <= start:
        raise ValueError("AQUIFER_WINDOW_INVALID")


def aquifer_lock_key(tenant_id: str, shared_resource_id: str) -> int:
    """The advisory-lock key every reserver and settler of one aquifer takes.

    The reference must already be canonical (the database refuses any other spelling), so a
    case or whitespace variant can never take a second lock for the same aquifer.
    """
    if not isinstance(shared_resource_id, str) or not _CANONICAL_SHARED_RESOURCE.fullmatch(
        shared_resource_id
    ):
        raise ValueError("AQUIFER_SHARED_RESOURCE_NOT_CANONICAL")
    resource = uuid.uuid5(_AQUIFER_LOCK_NAMESPACE, shared_resource_id)
    return advisory_lock_key(
        ResourceRef(
            uuid.UUID(str(tenant_id)),
            AQUIFER_LOCK_RESOURCE_TYPE,
            resource,
            ResourcePolicy.SHARED_CAPACITY,
        )
    )


async def _require_tenant_scope(conn: Any, tenant_id: str) -> None:
    scope = await conn.fetchval("SELECT current_setting('app.current_tenant', true)")
    if scope != str(tenant_id):
        raise ValueError("AQUIFER_TENANT_SCOPE_REQUIRED")


async def _field_well_source(
    conn: Any, tenant_id: str, field_id: str, start: datetime, end: datetime
) -> Any | None:
    rows = await conn.fetch(FIELD_WELL_SOURCES_SQL, str(tenant_id), field_id, start, end)
    if not rows:
        return None
    sources = {row["water_source_id"] for row in rows}
    if len(sources) > 1:
        raise AquiferBudgetUnresolvable("AQUIFER_MULTIPLE_WELL_SOURCES")
    cursor = start
    for row in sorted(rows, key=lambda row: row["valid_from"]):
        if row["valid_from"] > cursor:
            break
        valid_to = row["valid_to"]
        if valid_to is None or valid_to >= end:
            return rows[0]["water_source_id"]
        cursor = max(cursor, valid_to)
    raise AquiferBudgetUnresolvable("AQUIFER_WELL_SOURCE_WINDOW_INCOMPLETE")


def _budget_digest(row: Any) -> str:
    return _digest(
        {
            "budget_id": str(row["id"]),
            "budget_version": row["budget_version"],
            "budget_kind": row["budget_kind"],
            "authority_ref": row["budget_authority_ref"],
            "shared_resource_id": row["shared_resource_ref"],
            "water_source_id": str(row["water_source_id"]),
            "season_id": row["season_id"],
            "share_m3": Decimal(row["daily_allocation_m3"]),
            "period_start": row["period_start"],
            "period_end": row["period_end"],
            "valid_from": row["budget_valid_from"],
            "valid_to": row["budget_valid_to"],
            "approved_by": row["budget_approved_by"],
            "approved_at": row["budget_approved_at"],
        }
    )


def _clipped_volume(
    starts_at: datetime, ends_at: datetime, flow: Decimal, start: datetime, end: datetime
) -> Fraction:
    delta = min(end, ends_at) - max(start, starts_at)
    micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return Fraction(flow) * max(0, micros) / 3_600_000_000


def _round_up(value: Fraction) -> Decimal:
    scale = 10**_VOLUME_PLACES
    return Decimal(math.ceil(value * scale)).scaleb(-_VOLUME_PLACES)


def _recorded_m3(value: Any) -> Fraction:
    try:
        volume = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        volume = Decimal("NaN")
    if not volume.is_finite() or volume < 0:
        raise AquiferBudgetUnresolvable("AQUIFER_UNBOOKED_USE_UNVERIFIED")
    return Fraction(volume)


async def _unbooked_use_m3(conn: Any, tenant_id: str, budget: Any) -> Decimal:
    """The m³ drawn on the budget's aquifer in its period and not booked by any settlement.

    A run whose reservation is still held counts only above that reservation, which the balance
    already subtracts. An emergency run counts its planned volume until its confirmation states
    one. A volume that cannot be read as a finite, non-negative number fails closed.
    """
    rows = await conn.fetch(
        UNBOOKED_USE_SQL,
        str(tenant_id),
        budget["shared_resource_ref"],
        budget["period_start"],
        budget["period_end"],
        str(budget["water_source_id"]),
    )
    total = Fraction(0)
    for run in rows:
        if run["confirmed"] and run["volume_basis"] != "none":
            used = _recorded_m3(run["used_m3"])
        elif run["emergency"]:
            used = _recorded_m3(run["planned_m3"])
        else:
            continue  # running on its reservation, which is counted as reserved
        held = Fraction(0)
        if run["state"] in ("reserved", "active"):
            held = _clipped_volume(
                run["starts_at"],
                run["ends_at"],
                run["reserved_flow_m3h"],
                budget["period_start"],
                budget["period_end"],
            )
        total += max(Fraction(0), used - held)
    from api.irrigation_automatic_reservation import unbooked_automatic_use_m3

    # ADR-0058: the automatic path records its own; one term here, never a second subtraction.
    total += Fraction(
        await unbooked_automatic_use_m3(
            conn,
            tenant_id=str(tenant_id),
            shared_resource_id=budget["shared_resource_ref"],
            period_start=budget["period_start"],
            period_end=budget["period_end"],
        )
    )
    return _round_up(total)


async def field_aquifer(
    conn: Any, *, tenant_id: str, field_id: str, season_id: str, start: datetime, end: datetime
) -> tuple[str | None, list[str]]:
    """The aquifer the field draws on now and its well sources, held until the caller commits.

    The aquifer is ``None`` when several well sources cover ``[start, end)`` or the source has no
    budget row (revoked ones count) at ``start``: it is never guessed. A failed read raises.
    """
    import asyncpg

    try:
        await conn.fetch(LOCK_FIELD_ASSIGNMENTS_SQL, str(tenant_id), field_id)
        rows = await conn.fetch(FIELD_WELL_SOURCES_SQL, str(tenant_id), field_id, start, end)
        if not rows:
            rows = await conn.fetch(GRAPH_WELL_SOURCE_SQL, str(tenant_id), field_id, season_id)
        sources = {row["water_source_id"] for row in rows}
        aquifer = None
        if len(sources) == 1:
            aquifer = await conn.fetchval(SOURCE_AQUIFER_SQL, str(tenant_id), *sources, start)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        raise AquiferBudgetUnresolvable("water_source_binding_unresolved") from exc
    return aquifer, sorted(str(source) for source in sources)


async def remaining_aquifer_allocation(
    conn: Any, *, tenant_id: str, field_id: str, start: datetime, end: datetime
) -> AquiferAllocationView | None:
    """The field's shared-aquifer share for ``[start, end)``, or ``None``.

    ``None`` means no active budget (approved or declared synthetic) covers the whole window:
    no well source, no budget row, a revoked or expired one, or a window that crosses a quota
    period (ask per period). ``conn`` must already be scoped to ``tenant_id``. Volumes are
    m³ as ``Decimal``; unsettled reservations and unbooked use (``_unbooked_use_m3``) are each
    rounded up to 1e-6 m³. This is a planning read. A reservation that passes ``aquifer_period_budget_resolver`` re-verifies it under the
    aquifer lock; ``reserve_authoritative_intent`` does so for every well field.
    """
    _require_zoned(start, end)
    await _require_tenant_scope(conn, tenant_id)
    source = await _field_well_source(conn, tenant_id, field_id, start, end)
    if source is None:
        return None
    row = await conn.fetchrow(ACTIVE_BUDGET_SQL, str(tenant_id), source, start, end)
    if row is None:
        return None
    period_start, period_end = row["period_start"], row["period_end"]
    windows = await conn.fetch(
        SHARED_RESOURCE_WINDOWS_SQL,
        str(tenant_id),
        row["shared_resource_ref"],
        period_start,
        period_end,
    )
    unsettled = _round_up(
        sum(
            (
                _clipped_volume(
                    w["starts_at"],
                    w["ends_at"],
                    Decimal(str(w["reserved_flow_m3h"])),
                    period_start,
                    period_end,
                )
                for w in windows
            ),
            Fraction(0),
        )
    )
    share = Decimal(row["daily_allocation_m3"])
    used = Decimal(row["daily_used_m3"])
    unbooked = await _unbooked_use_m3(conn, tenant_id, row)
    balance = share - used - unsettled - unbooked
    fields: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "budget_id": str(row["id"]),
        "budget_version": row["budget_version"],
        "budget_kind": row["budget_kind"],
        "operational_authority": row["budget_kind"] == BUDGET_KIND_APPROVED,
        "shared_resource_id": row["shared_resource_ref"],
        "water_source_id": str(row["water_source_id"]),
        "season_id": row["season_id"],
        "field_id": field_id,
        "window_start": start,
        "window_end": end,
        "period_start": period_start,
        "period_end": period_end,
        "valid_from": row["budget_valid_from"],
        "valid_to": row["budget_valid_to"],
        "share_m3": share,
        "used_m3": used,
        "unsettled_reserved_m3": unsettled,
        "remaining_m3": max(Decimal(0), balance),
        "deficit_m3": max(Decimal(0), -balance),
        "authority_ref": row["budget_authority_ref"],
        "approved_by": row["budget_approved_by"],
        "approved_at": row["budget_approved_at"],
        "budget_digest": _budget_digest(row),
        "unbooked_use_m3": unbooked,
    }
    return AquiferAllocationView(**fields, digest=_digest(fields))


@dataclass(frozen=True, slots=True)
class AquiferPlanBudget:
    """The shared-aquifer volume a plan over ``[window_start, window_end)`` may use.

    ``remaining_m3`` is the smallest ``remaining_m3`` of the covered periods: a plan whose
    total volume fits it fits every period, wherever its volume lands. ``periods`` are the
    per-period views, each carrying the ``budget_digest`` a reservation must re-verify.
    """

    schema_version: str
    field_id: str
    window_start: datetime
    window_end: datetime
    periods: tuple[AquiferAllocationView, ...]
    remaining_m3: Decimal
    operational_authority: bool
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "field_id": self.field_id,
            "window_start": _jsonable(self.window_start),
            "window_end": _jsonable(self.window_end),
            "remaining_m3": _jsonable(self.remaining_m3),
            "binding_rule": "smallest_period_remaining",
            "operational_authority": self.operational_authority,
            "digest": self.digest,
            "periods": [view.to_dict() for view in self.periods],
        }


async def aquifer_plan_budget(
    conn: Any, *, tenant_id: str, field_id: str, start: datetime, end: datetime
) -> AquiferPlanBudget | None:
    """The field's shared-aquifer budget for a plan over ``[start, end)``, or ``None``.

    ``None`` unless active budget periods cover the whole window without a gap: a period
    with no budget, a revoked or expired one, or a change of well source inside the window
    leaves part of the plan without an approved share, and a plan is never split into a
    budgeted part and an unbudgeted part. Two well sources raise
    ``AquiferBudgetUnresolvable`` as in ``remaining_aquifer_allocation``.
    """
    _require_zoned(start, end)
    await _require_tenant_scope(conn, tenant_id)
    source = await _field_well_source(conn, tenant_id, field_id, start, end)
    if source is None:
        return None
    rows = await conn.fetch(OVERLAPPING_BUDGET_PERIODS_SQL, str(tenant_id), source, start, end)
    views: list[AquiferAllocationView] = []
    cursor = start
    for row in rows:
        if cursor >= end:
            break
        if row["period_start"] > cursor:
            return None
        segment_end = min(end, row["period_end"])
        view = await remaining_aquifer_allocation(
            conn, tenant_id=tenant_id, field_id=field_id, start=cursor, end=segment_end
        )
        if view is None:
            return None
        views.append(view)
        cursor = segment_end
    if cursor < end or not views:
        return None
    remaining = min(view.remaining_m3 for view in views)
    authority = all(view.operational_authority for view in views)
    return AquiferPlanBudget(
        schema_version=PLAN_SCHEMA_VERSION,
        field_id=field_id,
        window_start=start,
        window_end=end,
        periods=tuple(views),
        remaining_m3=remaining,
        operational_authority=authority,
        digest=_digest(
            {
                "schema_version": PLAN_SCHEMA_VERSION,
                "field_id": field_id,
                "window_start": start,
                "window_end": end,
                "remaining_m3": remaining,
                "operational_authority": authority,
                "period_digests": [view.digest for view in views],
            }
        ),
    )


async def approved_aquifer_plan_budget(
    conn: Any, *, tenant_id: str, field_id: str, start: datetime, end: datetime
) -> AquiferPlanBudget | None:
    """``aquifer_plan_budget`` for an operational recommendation, fail-closed.

    Only a budget whose every period is ``approved`` counts: a declared synthetic budget
    certifies software, never a real share. An ambiguous field, a missing tenant scope or a
    database error is reported as no budget, so the caller keeps its
    ``AQUIFER_ALLOCATION_UNVERIFIED`` block instead of guessing.
    """
    import asyncpg

    try:
        plan = await aquifer_plan_budget(
            conn, tenant_id=tenant_id, field_id=field_id, start=start, end=end
        )
    except (ValueError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        return None
    if plan is None or not plan.operational_authority:
        return None
    return plan


def aquifer_period_budget_resolver(
    *,
    tenant_id: str,
    field_id: str,
    start: datetime,
    end: datetime,
    expected_budget_digest: str,
    allow_synthetic: bool = False,
) -> Callable[[Any, ResourceRequest], Awaitable[PeriodVolumeBudget | None]]:
    """A ``resolve_period_volume_budget`` for the existing reservation adapter.

    Mark exactly one resource of the request ``requires_period_volume_budget=True``; it must
    be a ``source`` node (``AQUIFER_BUDGET_NODE_NOT_SOURCE``) bound to the field's own well
    source (v297: ``AQUIFER_BUDGET_NODE_SOURCE_UNBOUND`` / ``AQUIFER_BUDGET_NODE_SOURCE_MISMATCH``). Inside the adapter's
    transaction (node locks already held) the resolver locks the aquifer, re-reads the budget
    row ``FOR SHARE`` so a concurrent revocation waits for this transaction, refuses any
    version other than the planned one and refuses a declared synthetic budget unless
    ``allow_synthetic``. It returns ``share − proven use − unbooked use`` (an unverifiable
    volume raises ``AQUIFER_UNBOOKED_USE_UNVERIFIED``); the adapter charges the
    aquifer-wide outstanding reservations against it. ``None`` (no active budget) makes the
    adapter refuse with ``PERIOD_VOLUME_BUDGET_REQUIRED``.

    ``expected_budget_digest`` is required: it is the ``budget_digest`` of the
    ``remaining_aquifer_allocation`` view the plan was made from. Re-verification at
    reservation time is therefore never optional; a budget re-versioned between planning and
    reservation is refused (``AQUIFER_BUDGET_VERSION_CHANGED``), not silently accepted.
    """
    _require_zoned(start, end)
    if not isinstance(expected_budget_digest, str) or not expected_budget_digest.strip():
        raise ValueError("AQUIFER_BUDGET_DIGEST_REQUIRED")

    async def resolve(conn: Any, request: ResourceRequest) -> PeriodVolumeBudget | None:
        await _require_tenant_scope(conn, tenant_id)
        node = await conn.fetchrow(BUDGETED_NODE_SQL, str(tenant_id), request.resource_node_id)
        if node is None or node["node_type"] != "source":
            raise ValueError("AQUIFER_BUDGET_NODE_NOT_SOURCE")
        source = await _field_well_source(conn, tenant_id, field_id, start, end)
        if source is None:
            return None
        # O7 (v297): the charged node must be proven to draw on the field's own well source.
        if node["water_source_id"] is None:
            raise ValueError("AQUIFER_BUDGET_NODE_SOURCE_UNBOUND")
        if str(node["water_source_id"]) != str(source):
            raise ValueError("AQUIFER_BUDGET_NODE_SOURCE_MISMATCH")
        # A concurrent reclassification after the field-source read must not
        # leave a stale well identity in the admitted reservation.
        source_type = await conn.fetchval(BUDGETED_SOURCE_SQL, str(tenant_id), source)
        if source_type != "well":
            raise ValueError("AQUIFER_BUDGET_NODE_SOURCE_MISMATCH")
        seen = await conn.fetchrow(ACTIVE_BUDGET_SQL, str(tenant_id), source, start, end)
        if seen is None:
            return None
        shared = seen["shared_resource_ref"]
        await conn.execute(ADVISORY_XACT_LOCK_SQL, aquifer_lock_key(tenant_id, shared))
        row = await conn.fetchrow(ACTIVE_BUDGET_FOR_SHARE_SQL, str(tenant_id), source, start, end)
        if row is None:
            return None
        budget_digest = _budget_digest(row)
        if row["shared_resource_ref"] != shared or budget_digest != expected_budget_digest:
            raise ValueError("AQUIFER_BUDGET_VERSION_CHANGED")
        if row["budget_kind"] != BUDGET_KIND_APPROVED and not allow_synthetic:
            raise ValueError("AQUIFER_BUDGET_SYNTHETIC_NOT_OPERATIONAL")
        available = (
            Decimal(row["daily_allocation_m3"])
            - Decimal(row["daily_used_m3"])
            - await _unbooked_use_m3(conn, tenant_id, row)
        )
        return PeriodVolumeBudget(
            starts_at=row["period_start"],
            ends_at=row["period_end"],
            available_m3=max(Decimal(0), available),
            evidence_ref=(f"aquifer-budget:{row['id']}:{row['budget_version']}:{budget_digest}"),
            shared_resource_id=shared,
        )

    return resolve


async def _require_fresh_transaction(conn: Any, code: str) -> None:
    if not conn.is_in_transaction():
        raise ValueError(f"{code}_TRANSACTION_REQUIRED")
    isolation = await conn.fetchval("SELECT current_setting('transaction_isolation')")
    if isolation not in ("read committed", "read uncommitted"):
        raise ValueError(f"{code}_FRESH_SNAPSHOT_REQUIRED")


async def settle_aquifer_reservation(
    conn: Any,
    *,
    tenant_id: str,
    reservation_id: uuid.UUID,
    proven_m3: Decimal,
    correlation_id: uuid.UUID | None = None,
) -> AquiferSettlement:
    """Record a reservation's proven volume and release it, atomically.

    The reservation must be ``active`` and charged to an aquifer budget. Under the aquifer
    lock the budget row (revoked or not) is locked ``FOR UPDATE``; recording the settlement on
    the reservation row (``aquifer_settled_*``) makes v298 book ``proven_m3`` into the budget's
    ``daily_used_m3``, and the reservation moves to ``released`` through the v205 transition
    function, inside one savepoint: either all happen or none. v298 (O8) refuses every other
    way out of ``active`` for an aquifer-charged reservation. A second settlement finds
    the reservation released and is refused. Proven use above the share is refused by v170's
    CHECK (``AQUIFER_PROVEN_USE_EXCEEDS_SHARE``); nothing is written and the reservation stays
    counted.
    """
    if not isinstance(proven_m3, Decimal) or not proven_m3.is_finite() or proven_m3 < 0:
        raise ValueError("AQUIFER_PROVEN_USE_INVALID")
    await _require_fresh_transaction(conn, "AQUIFER_SETTLEMENT")
    await conn.execute(SET_TENANT_SQL, str(tenant_id))
    binding = await conn.fetchrow(RESERVATION_BINDING_SQL, str(tenant_id), reservation_id)
    if binding is None:
        raise ValueError("AQUIFER_RESERVATION_NOT_FOUND")
    shared = binding["shared_resource_id"]
    if not shared:
        raise ValueError("AQUIFER_RESERVATION_NOT_BUDGETED")
    await conn.execute(ADVISORY_XACT_LOCK_SQL, aquifer_lock_key(tenant_id, shared))
    state = await conn.fetchval(LOCK_RESERVATION_SQL, str(tenant_id), reservation_id)
    if state != "active":
        raise ValueError("AQUIFER_SETTLEMENT_REQUIRES_ACTIVE")
    budget_id = await conn.fetchval(
        SETTLEMENT_BUDGET_SQL, str(tenant_id), shared, binding["starts_at"], binding["ends_at"]
    )
    if budget_id is None:
        raise ValueError("AQUIFER_SETTLEMENT_BUDGET_MISSING")
    import asyncpg

    try:
        async with conn.transaction():
            # v298 books proven_m3 into the budget when the settlement is written.
            recorded = await conn.execute(
                RECORD_SETTLEMENT_SQL, str(tenant_id), reservation_id, budget_id, proven_m3
            )
            if recorded != "UPDATE 1":
                raise ValueError("AQUIFER_SETTLEMENT_REQUIRES_ACTIVE")
            used = await conn.fetchval(BUDGET_USED_SQL, str(tenant_id), budget_id)
            await transition(
                conn,
                tenant_id=uuid.UUID(str(tenant_id)),
                reservation_id=reservation_id,
                target_state="released",
                reason=f"aquifer_use_settled:{proven_m3}m3",
                causation_id=budget_id,
                correlation_id=correlation_id,
            )
    except asyncpg.CheckViolationError as exc:
        raise ValueError("AQUIFER_PROVEN_USE_EXCEEDS_SHARE") from exc
    return AquiferSettlement(
        budget_id=str(budget_id),
        reservation_id=str(reservation_id),
        shared_resource_id=shared,
        proven_m3=proven_m3,
        used_m3_after=Decimal(used),
    )


async def revoke_aquifer_budget(
    conn: Any, *, tenant_id: str, shared_resource_id: str, budget_version: str, reason: str
) -> int:
    """Revoke every live row of one budget version; returns the number of rows revoked.

    Takes the aquifer lock so revocation and reservation serialize. Revocation stops new
    reservations and makes the MPC read return ``None``; it does not cancel reservations
    already made (owner decision, design §6 O4). Who may revoke is not enforced here (O1).
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("AQUIFER_REVOCATION_REASON_REQUIRED")
    await _require_fresh_transaction(conn, "AQUIFER_REVOCATION")
    await conn.execute(SET_TENANT_SQL, str(tenant_id))
    await conn.execute(ADVISORY_XACT_LOCK_SQL, aquifer_lock_key(tenant_id, shared_resource_id))
    status = await conn.execute(
        REVOKE_BUDGET_SQL, str(tenant_id), shared_resource_id, budget_version, reason
    )
    return int(status.split()[-1])


def aquifer_depth_cap_mm(remaining_m3: Decimal, area_ha: float) -> float:
    """أكبرُ عمقٍ (مم) لا يتجاوز حجمُه على مساحة الحقل الحصّةَ المتبقّية: ``عمق × مساحة × 10 ≤ متبقٍّ``.

    يُقرَّب إلى الأسفل **بدقّة النشر** (``DECISION_DEPTH_PLACES`` = منزلتان: ``to_dict`` يُقرِّب
    ``first_action_depth_mm`` و``horizon_total_irrigation_mm`` بـ``round(x, 2)``، وذلك قد يصعد).
    سقفٌ من مضاعفات 0.01 مم لا يرفعه تقريبُ النشر فوقه، فلا يَنشُر القرارُ ولا المرشَّحُ المحكوم
    حجماً جوفيّاً أكبرَ من المتبقّي. الحسابُ كسرٌ مضبوط (لا تقريبَ قسمة)، ثمّ يُفحَص بعد
    التحويل إلى ``float`` فلا يرفعه تمثيلُ الفاصلة العائمة فوق الحصّة.
    """
    volume_per_mm = Fraction(area_ha) * 10
    remaining = Fraction(remaining_m3)
    scale = 10**DECISION_DEPTH_PLACES
    cap = Fraction(math.floor(remaining / volume_per_mm * scale), scale)
    depth = float(cap)
    while depth > 0 and Fraction(depth) * volume_per_mm > remaining:
        depth = math.nextafter(depth, 0.0)
    return depth


# D01. These are commands on the field's water ledger. They never create a
# metered run, a well, a commissioning certificate or a pumping allocation.
class RegisterWaterSource(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source_action: Literal["register"]
    name: str = Field(min_length=1, max_length=120)
    source_type: Literal["well", "reservoir", "canal", "river", "municipal", "rainwater", "other"]
    maximum_allowed_ec_ds_m: Decimal = Field(
        ge=0, allow_inf_nan=False, max_digits=12, decimal_places=6
    )
    limit_ref: str = Field(min_length=1, max_length=200)

    @field_validator("name", "limit_ref")
    @classmethod
    def valid_text(cls, value):
        if "\x00" in value:
            raise ValueError("invalid_source_text")
        return value


class SourceShare(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: uuid.UUID
    # Decimal fractions (not percentages). Priority follows the submitted order.
    mixing_ratio: Decimal = Field(gt=0, le=1, allow_inf_nan=False, decimal_places=6)


class ReplaceSourceMix(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_action: Literal["replace_mix"]
    expected_revision: str = Field(pattern="^[a-f0-9]{64}$")
    sources: list[SourceShare] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def valid_mix(self):
        if len({part.source_id for part in self.sources}) != len(self.sources):
            raise ValueError("duplicate_water_source")
        if sum(part.mixing_ratio for part in self.sources) != 1:
            raise ValueError("source_fractions_must_total_one")
        return self


async def _source_farm(conn, user, field_id, *, write):
    from core.authorization import Permission

    from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
    from api.idempotency import short_lock_waits

    await require_server_farm_scope(conn, user)
    async with short_lock_waits(conn):
        farm = await conn.fetchval(
            "SELECT farm_id::text FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 "
            + ("FOR UPDATE" if write else "FOR SHARE"),
            str(user.tenant_id),
            field_id,
        )
    permission = Permission.IRRIGATION_MANAGE if write else Permission.IRRIGATION_VIEW
    if not farm or not allowed_on_server_farm(user, permission, farm):
        raise HTTPException(404, "water_field_unavailable")
    return farm


# No inference from a well, region, name or tenant alone. Older projects
# without a farm require explicit attribution by their owner before selection.
_SOURCE_ROWS = """
SELECT s.id::text AS source_id, s.name, s.source_type, s.maximum_allowed_ec_ds_m,
       s.updated_at, p.lifecycle_state,
       COALESCE(s.evidence->>'status', 'active') AS status
FROM irrigation_water_sources s
JOIN irrigation_projects p ON p.tenant_id=s.tenant_id AND p.id=s.project_id
WHERE s.tenant_id=$1::uuid AND p.farm_id=$2 AND (p.field_id IS NULL OR p.field_id=$3)
ORDER BY s.name, s.id
"""

_ASSIGNMENTS = """
SELECT id::text, water_source_id::text AS source_id, priority, mixing_ratio,
       valid_from, valid_to, updated_at
FROM field_irrigation_source_assignments
WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active'
  AND (valid_to IS NULL OR valid_to>$3)
ORDER BY priority, water_source_id, id
"""


def _selectable(row):
    return row["status"] == "active" and row["lifecycle_state"] not in (
        "retired",
        "blocked",
        "maintenance",
    )


def _mix_revision(tenant, field, farm, rows):
    from api.idempotency import request_digest

    return request_digest([tenant, field, farm, [[str(v) for v in row.values()] for row in rows]])


async def field_source_view(conn, user, field_id: str):
    from core.authorization import Permission, has_permission

    tenant = str(user.tenant_id)
    farm = await _source_farm(conn, user, field_id, write=False)
    now = await conn.fetchval("SELECT clock_timestamp()")
    catalog = await conn.fetch(_SOURCE_ROWS, tenant, farm, field_id)
    rows = await conn.fetch(_ASSIGNMENTS, tenant, field_id, now)
    visible = {s["source_id"] for s in catalog}
    if any(r["source_id"] not in visible for r in rows):
        raise HTTPException(409, "source_scope_requires_review")
    from api.irrigation_runtime_orchestrator import _current_salinity_proof, _salinity_blocker

    active = [dict(r) for r in rows if r["valid_from"] <= now]
    proof = await _current_salinity_proof(
        conn, field_id=field_id, now=now, raise_on_read_error=True
    )
    can_approve = has_permission(user, Permission.IRRIGATION_MANAGE) and has_permission(
        user, Permission.DECISION_APPROVE
    )
    return {
        "field_id": field_id,
        "farm_id": farm,
        "revision": _mix_revision(tenant, field_id, farm, rows),
        "salinity_blocker": _salinity_blocker(proof),
        "verdicts": (proof or {}).get("source_verdicts", []),
        "pending": await _pending_reviews(conn, user, active) if can_approve and active else [],
        "can_manage": has_permission(user, Permission.FIELD_EDIT)
        and has_permission(user, Permission.IRRIGATION_MANAGE),
        "can_sample": has_permission(user, Permission.IRRIGATION_MANAGE),
        "can_approve": can_approve,
        "sources": [{**dict(s), "selectable": _selectable(s)} for s in catalog],
        "assignments": active,
        "scheduled_change": any(r["valid_from"] > now or r["valid_to"] is not None for r in rows),
    }


async def change_field_sources(conn, user, field_id, req, key):
    from api.command_store import CommandStore
    from api.idempotency import _idempotent, conflict_means_try_again, model_digest, take_lock
    from api.platform_runtime import get_pool

    if not key:
        raise HTTPException(400, "source_idempotency_key_required")
    tenant, actor = str(user.tenant_id), str(user.user_id)
    # Re-check access even on idempotent replay. Serialise competing edits
    # before looking at the version and using the database's wall clock.
    farm = await _source_farm(conn, user, field_id, write=True)

    async def work():
        if isinstance(req, RegisterWaterSource):
            await take_lock(
                conn,
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"water-source:{tenant}:{farm}",
            )
            existing = await conn.fetch(_SOURCE_ROWS, tenant, farm, field_id)
            if any(r["name"].strip().casefold() == req.name.casefold() for r in existing):
                raise HTTPException(409, "source_name_already_registered")
            # The existing source table requires a project FK. A dedicated
            # farm-scoped draft has no commissioned capacity or operational state.
            project = await conn.fetchval(
                """INSERT INTO irrigation_projects (tenant_id,farm_id,name,evidence)
                   VALUES ($1::uuid,$2,$3,$4::jsonb) RETURNING id""",
                tenant,
                farm,
                req.name,
                json.dumps({"registered_by": actor, "kind": "source_registry"}),
            )
            source = await conn.fetchrow(
                """INSERT INTO irrigation_water_sources
                   (tenant_id,project_id,name,source_type,maximum_allowed_ec_ds_m,evidence)
                   VALUES ($1::uuid,$2,$3,$4,$5,$6::jsonb) RETURNING id, updated_at""",
                tenant,
                project,
                req.name,
                req.source_type,
                req.maximum_allowed_ec_ds_m,
                json.dumps({"limit_ref": req.limit_ref, "registered_by": actor}),
            )
            return {
                "field_id": field_id,
                "source_id": str(source["id"]),
                "revision": source["updated_at"].isoformat(),
                "status": "registered",
            }

        # ``fields`` is held since _source_farm, and with farm scope on a stop needs it: from here
        # nothing waits. The field's lock comes before any row a reservation of the field reads.
        await lock_field_water_sources(conn, tenant, field_id, wait=False)
        catalog = await conn.fetch(
            _SOURCE_ROWS + " FOR SHARE OF s,p NOWAIT", tenant, farm, field_id
        )
        allowed = {s["source_id"] for s in catalog if _selectable(s)}
        if any(str(s.source_id) not in allowed for s in req.sources):
            raise HTTPException(409, "source_not_selectable")
        now = await conn.fetchval("SELECT clock_timestamp()")
        old = await conn.fetch(_ASSIGNMENTS + " FOR UPDATE NOWAIT", tenant, field_id, now)
        if _mix_revision(tenant, field_id, farm, old) != req.expected_revision:
            raise HTTPException(409, "source_assignment_changed")
        if any(row["valid_from"] >= now or row["valid_to"] is not None for row in old):
            raise HTTPException(409, "source_has_scheduled_change")
        await conn.execute(
            """UPDATE field_irrigation_source_assignments SET valid_to=$3, updated_at=$3
               WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active'
                 AND valid_from<$3 AND valid_to IS NULL""",
            tenant,
            field_id,
            now,
        )
        await conn.executemany(
            """INSERT INTO field_irrigation_source_assignments
               (tenant_id,field_id,water_source_id,priority,mixing_ratio,valid_from,note)
               VALUES ($1::uuid,$2,$3,$4,$5,$6,$7)""",
            [
                (tenant, field_id, s.source_id, i, s.mixing_ratio, now, f"command:{key}")
                for i, s in enumerate(req.sources, 1)
            ],
        )
        current = await conn.fetch(_ASSIGNMENTS, tenant, field_id, now)
        return {
            "field_id": field_id,
            "status": "assigned",
            "valid_from": now.isoformat(),
            "revision": _mix_revision(tenant, field_id, farm, current),
            "source_ids": [r["source_id"] for r in current],
        }

    async with conflict_means_try_again():
        return await _idempotent(
            CommandStore(get_pool(), conn=conn),
            key,
            work,
            command_type="water_source." + req.source_action,
            actor_id=actor,
            tenant_id=tenant,
            payload={"field_id": field_id, "farm_id": farm},
            request_digest=model_digest(req, [field_id, farm]),
        )


async def _pending_reviews(conn, user, active):
    """Use the writer's adjudication of corrections and rejections, without exposing actor ids."""
    from api.canonical_well_capability import (
        WQ_DECISION_GRADE_QUALITY_LIST,
        WQ_OBSERVATIONS,
        water_quality_approval_problem,
        wq_judged_samples_ctes,
    )

    reviews = await conn.fetch(
        f"""SELECT q.id, q.water_source_id, q.sampled_at, q.laboratory, q.evidence,
                   to_jsonb(q) AS observations
            FROM unnest($2::uuid[]) AS src(id)
            CROSS JOIN LATERAL (
                WITH {wq_judged_samples_ctes("$1::uuid", "src.id")}
                SELECT id FROM judged WHERE awaiting
            ) j
            JOIN irrigation_water_quality_samples q ON q.tenant_id=$1::uuid AND q.id=j.id
            ORDER BY q.sampled_at DESC, q.id""",
        str(user.tenant_id),
        [r["source_id"] for r in active],
        WQ_DECISION_GRADE_QUALITY_LIST,
    )
    pending = []
    for review in reviews:
        evidence, data = review["evidence"], review["observations"]
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        if isinstance(data, str):
            data = json.loads(data)
        pending.append(
            {
                "sample_id": str(review["id"]),
                "source_id": str(review["water_source_id"]),
                "sampled_at": review["sampled_at"],
                "laboratory": review["laboratory"],
                "report_ref": evidence.get("report_ref"),
                "quality": evidence.get("proposed_quality"),
                "risks": evidence.get("risk_reasons", []),
                "observed": {k: data[k] for k in WQ_OBSERVATIONS if data.get(k) is not None},
                "independent": water_quality_approval_problem(evidence, str(user.user_id)) is None,
            }
        )
    return pending


async def require_sample_scope(conn, user, source_id, field_id, revision, key):
    """Authorize before replay. Existing unassigned tenant projects keep their original API."""
    from core.authorization import Permission

    from api.farm_scope import allowed_on_server_farm, require_server_farm_scope

    tenant = str(user.tenant_id)
    farm = await _source_farm(conn, user, field_id, write=False) if field_id is not None else None
    row = await conn.fetchrow(
        """SELECT p.farm_id, p.field_id, p.lifecycle_state,
                  p.evidence->>'kind' AS kind, COALESCE(s.evidence->>'status','active') AS status
           FROM irrigation_water_sources s
           JOIN irrigation_projects p ON p.id=s.project_id AND p.tenant_id=s.tenant_id
           WHERE s.tenant_id=$1::uuid AND s.id=$2::uuid FOR SHARE OF s,p""",
        tenant,
        source_id,
    )
    if not row:
        raise HTTPException(404, "water source not found")
    if row["farm_id"]:
        await require_server_farm_scope(conn, user)
        if not allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, row["farm_id"]):
            raise HTTPException(404, "water source not found")
    if farm is None:
        if revision is not None or row["kind"] == "source_registry":
            raise HTTPException(422, "source_field_required")
        return
    if not key:
        raise HTTPException(400, "source_idempotency_key_required")
    if row["farm_id"] != farm or row["field_id"] not in (None, field_id) or not _selectable(row):
        raise HTTPException(404, "water source not found")
    now = await conn.fetchval("SELECT clock_timestamp()")
    rows = await conn.fetch(_ASSIGNMENTS, tenant, field_id, now)
    if revision != _mix_revision(tenant, field_id, farm, rows) or not any(
        r["source_id"] == source_id and r["valid_from"] <= now for r in rows
    ):
        raise HTTPException(409, "source_assignment_changed")
