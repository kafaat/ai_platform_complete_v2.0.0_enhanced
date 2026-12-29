"""Bind a reported withdrawal to all recorded runs in its field and season.

The caller supplies the authorized study and the same tenant-scoped transaction
as the report. Missing water stays missing. A single verified irrigation cannot
stand in for a season containing other runs or manual applications.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from core.extension_impact import ImpactObservation, ImpactStudy

from api.extension_observations import FlowMeter, resolve_observation
from api.idempotency import request_digest

# Start from all attempted runs. Starting from the reconciled subset would silently
# drop a run with no truth, a correction, a failed meter or a pending reconciliation.
_RUNS = """
SELECT ARRAY(SELECT r.id FROM as_applied_irrigation_runs r
              WHERE r.tenant_id=$1::uuid AND r.field_id=$2 AND r.season_id=$3
              ORDER BY r.id) AS run_ids,
       EXISTS(SELECT 1 FROM irrigation_manual_executions m
               WHERE m.tenant_id=$1::uuid AND m.field_id=$2 AND m.season_id=$3
                 AND (m.started_at IS NOT NULL OR m.stopped_at IS NOT NULL
                      OR m.state IN ('started','stopped','confirmed','verified','reconciled')))
            AS manual
"""


def meter_bundle_ref(run_ids: Iterable[str | UUID]) -> str:
    """One run keeps its UUID. Multiple runs use an order-independent reference."""
    ids = sorted(str(UUID(str(run_id))) for run_id in run_ids)
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("distinct_meter_runs_required")
    return ids[0] if len(ids) == 1 else "bundle:" + request_digest({"run_ids": ids})


async def validate_withdrawals(conn, study: ImpactStudy, *, now: datetime) -> None:
    """Fail closed before saving measured-period ratios or independently reviewing them."""
    await validate_periods(
        conn, (study.baseline, study.current, study.control_baseline, study.control), now=now
    )


async def validate_periods(conn, rows: Iterable[ImpactObservation], *, now: datetime) -> None:
    if now.utcoffset() is None:
        raise ValueError("aware_clock_required")
    seen: set[str] = set()
    for row in rows:
        if row.metered_m3 is None:
            continue
        scope = (row.tenant_id, row.field_id, row.season_id)
        inventory = await conn.fetchrow(_RUNS, *scope)
        if inventory["manual"] or row.observed_at > now:
            raise ValueError("incomplete_meter_coverage")
        runs = inventory["run_ids"]
        if row.meter_ref != meter_bundle_ref(runs):
            raise ValueError("meter_bundle_mismatch")
        volumes = []
        windows = []
        for run in runs:
            result = await resolve_observation(
                conn,
                FlowMeter(kind="flow_meter", run_id=run),
                tenant_id=row.tenant_id,
                field_id=row.field_id,
                season_id=row.season_id,
                now=row.observed_at,
            )
            digest = result["as_applied_digest"]
            if not digest or digest in seen or result["meter_ref"] != str(run):
                raise ValueError("duplicate_or_misbound_meter_evidence")
            seen.add(digest)
            volumes.append(result["metered_m3"])
            windows.append(
                (
                    datetime.fromisoformat(result["meter_start_at"]),
                    datetime.fromisoformat(result["meter_end_at"]),
                )
            )
        # Without evidence of separate counters, overlapping brackets could count water twice.
        previous_end = None
        for start, end in sorted(windows):
            if start >= end or end > row.observed_at or previous_end and start < previous_end:
                raise ValueError("ambiguous_meter_intervals")
            previous_end = end
        try:
            total = math.fsum(volumes)
        except OverflowError as exc:
            raise ValueError("invalid_meter_total") from exc
        if not math.isclose(total, row.metered_m3, rel_tol=1e-12):
            raise ValueError("meter_total_mismatch")
