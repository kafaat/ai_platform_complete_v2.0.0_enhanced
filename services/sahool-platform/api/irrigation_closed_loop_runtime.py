"""Durable closed-loop return path for irrigation execution evidence.

Loads an authorized run, controller receipts and measured observations from the
server-owned database, derives canonical as-applied truth, then idempotently
reconciles only verified measured water into the daily water ledger.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any, NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from api.canonical_as_applied_irrigation import (
    HARDWARE_LIMIT_NOT_ON_RECORD,
    MANUAL_BOOKING_OVERLAP,
    METER_BRACKET_TOLERANCE_MINUTES,
    METER_FLOW_CONFLICT_METER_WINS,
    METER_OBSERVATION_TYPE,
    PROFILE_FIXED_BLOCK_VALVE,
    PROFILE_SWEPT_CONTROLLER,
    RUN_LENGTH_UNCERTAIN,
    START_RECEIPT_STATES,
    TERMINAL_RECEIPT_STATES,
    WATER_SOURCE_NOT_ON_RECORD,
    as_applied_truth_to_water_ledger_event,
    build_as_applied_observation,
    build_authorized_irrigation_plan,
    build_canonical_as_applied_irrigation_truth,
    build_execution_receipt,
    build_fixed_block_as_applied_truth,
    fixed_block_truth_digest,
    flow_rate_to_lps,
    meter_volume_to_m3,
)
from api.event_bus import EventSource
from api.persisted_canonical_repositories import decode_jsonb
from api.water_ledger_auto import AUTO_CREATED_BY
from api.water_ledger_compute import hold_until_next_pass, ledger_timezone, lock_field_ledger
from shared import automatic_irrigation_run as automatic_run
from shared.agronomy.numeric_validation import MIN_APPLICATION_EFFICIENCY

_logger = logging.getLogger(__name__)


def _rowdict(row: Any) -> dict[str, Any]:
    return dict(row or {})


def _timestamp(value: Any) -> datetime | None:
    """The truth carries ISO strings; asyncpg binds TIMESTAMPTZ only from datetime objects."""
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


async def _load_plan(conn, run_id: str):
    """The authorized plan, with its application profile (v316; absent column = swept)."""
    row = await conn.fetchrow("SELECT * FROM as_applied_irrigation_runs WHERE id=$1::uuid", run_id)
    if row is None:
        return None
    return _plan_from_row(_rowdict(row))


def _plan_from_row(r: dict[str, Any]):
    planned_start = r.get("planned_start_at") or r.get("created_at")
    planned_end = r.get("planned_end_at")
    if planned_end is None and planned_start is not None:
        planned_end = planned_start
        # Legacy run schema may not store the window; the caller must have persisted
        # an explicit end in a newer schema. Fail closed instead of inventing duration.
        return {"blocked": "AUTHORIZED_PLAN_TIME_WINDOW_REQUIRED"}
    return build_authorized_irrigation_plan(
        tenant_id=str(r["tenant_id"]),
        field_id=str(r["field_id"]),
        season_id=str(r["season_id"]),
        machine_id=str(r["machine_id"]),
        controller_id=str(r["controller_id"]),
        decision_id=str(r["decision_id"]),
        authorization_id=str(r["authorization_id"]),
        execution_plan_id=str(r["execution_plan_id"]),
        planned_start_at=planned_start,
        planned_end_at=planned_end,
        planned_depth_mm=float(r["planned_depth_mm"]),
        planned_volume_m3=float(
            r.get("planned_volume_m3")
            or float(r["planned_depth_mm"]) * float(r["planned_area_ha"]) * 10.0
        ),
        planned_area_ha=float(r["planned_area_ha"]),
        irrigation_capability_digest=str(r["irrigation_capability_digest"]),
        commissioning_certification_digest=str(r["commissioning_certification_digest"]),
        decision_content_digest=str(r["decision_content_digest"]),
        application_profile=str(r.get("application_profile") or PROFILE_SWEPT_CONTROLLER),
        run_opening=r.get("run_opening"),
    )


def run_is_as_recorded(run: dict[str, Any], truth: dict[str, Any]) -> bool:
    """Whether a stored run and its truth still say what was signed when they were written.

    The actuator is held by the controller id, the run's field, controller and window by the plan's
    digest, the plan by the truth's lineage, and the truth by its own digest. The columns a reader
    filters on must be the snapshot's; the digest does not hold the status, so the reasons that
    decide it, which it does hold, must be none. Pure; both rows as read, JSON columns decoded.
    """
    try:
        snapshot = truth["snapshot"]
        measured_plan = snapshot["source_lineage"]["plan_digest"]
        plan = _plan_from_row(run)
        digest = fixed_block_truth_digest(snapshot)
        same_times = all(
            truth[key] == _timestamp(snapshot.get(key))
            for key in ("actual_start_at", "actual_end_at")
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return (
        not isinstance(plan, dict)
        and plan.controller_id
        == actuator_controller_uuid(plan.tenant_id, str(run.get("actuator_device_id")))
        and plan.plan_digest == run["plan_digest"] == measured_plan
        and snapshot.get("blocking_reasons") == []
        and digest == truth["as_applied_digest"] == snapshot.get("as_applied_digest")
        and same_times
        and all(
            truth[key] == snapshot.get(key)
            for key in ("actual_runtime_minutes", "status", "verification_status", "limitations")
        )
    )


async def _load_receipts(conn, *, run_id: str, plan):
    rows = await conn.fetch(
        "SELECT * FROM as_applied_irrigation_receipts WHERE run_id=$1::uuid ORDER BY sequence_number",
        run_id,
    )
    return [
        build_execution_receipt(
            tenant_id=plan.tenant_id,
            field_id=plan.field_id,
            machine_id=plan.machine_id,
            controller_id=str(row["controller_id"]),
            execution_plan_id=plan.execution_plan_id,
            receipt_id=str(row["receipt_id"]),
            state=str(row["state"]),
            sequence_number=int(row["sequence_number"]),
            observed_at=row["observed_at"],
            controller_command_digest=str(row["controller_command_digest"]),
            payload_digest=str(row["payload_digest"]),
        )
        for row in rows
    ]


async def _load_observations(conn, *, run_id: str, plan):
    rows = await conn.fetch(
        "SELECT * FROM as_applied_irrigation_observations WHERE run_id=$1::uuid ORDER BY sequence_number",
        run_id,
    )
    return [
        build_as_applied_observation(
            tenant_id=plan.tenant_id,
            field_id=plan.field_id,
            machine_id=plan.machine_id,
            controller_id=str(row["controller_id"]),
            execution_plan_id=plan.execution_plan_id,
            observation_type=str(row["observation_type"]),
            sequence_number=int(row["sequence_number"]),
            observed_at=row["observed_at"],
            value=float(row["value"]),
            unit=str(row["unit"]),
            source_message_id=str(row["source_message_id"]),
            payload_digest=str(row["payload_digest"]),
        )
        for row in rows
    ]


async def reconcile_irrigation_run(
    conn,
    *,
    run_id: str,
    now: datetime | None = None,
    require_user_write_scope: bool = False,
    expected_field_id: str | None = None,
) -> dict[str, Any]:
    """Idempotently reconcile one execution run into canonical truth and ledger."""
    if require_user_write_scope and not await _caller_can_reconcile(conn, run_id):
        return {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}
    plan = await _load_plan(conn, run_id)
    if plan is None:
        return {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}
    if isinstance(plan, dict):
        return {"status": "blocked", "reason": plan["blocked"]}

    if expected_field_id is not None and plan.field_id != expected_field_id:
        return {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}

    run_id = str(UUID(str(run_id)))
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"irrigation-run:{run_id}")
    # Authorization can change while waiting for the run lock. Re-read the same
    # RLS-backed scope before any replay, retry, or new authoritative write.
    if require_user_write_scope and not await _caller_can_reconcile(conn, run_id):
        return {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}
    if expected_field_id is not None:
        # Do not replay another field's receipt if the mapping changed while waiting.
        plan = await _load_plan(conn, run_id)
        if plan is None or isinstance(plan, dict) or plan.field_id != expected_field_id:
            return {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}
    existing = await conn.fetchrow(
        "SELECT status, payload FROM irrigation_water_ledger_reconciliations WHERE run_id=$1::uuid",
        run_id,
    )
    if existing is not None:
        # jsonb يصل نصّاً (لا codec مُسجَّل على asyncpg) — `dict(str)` كان يرفع ValueError.
        payload = dict(decode_jsonb(existing["payload"], {}) or {})
        if existing.get("status") == UNBOOKED_RECONCILIATION_STATUS and payload.get("observed_at"):
            if await manual_irrigation_overlaps(conn, plan.field_id, payload.get("truth")):
                return {**payload, "status": "blocked", "reason": MANUAL_BOOKING_OVERLAP}
            # Verified water that never entered the ledger: a replay books it now (e.g. the
            # field's efficiency has since been set) instead of returning the old refusal.
            retried = await _retry_unbooked_reconciliation(conn, run_id=run_id, payload=payload)
            if retried.get("booking_retried") and not retried.get("idempotent_replay"):
                await _emit_automatic_completion(conn, plan, retried)
            return retried
        payload["idempotent_replay"] = True
        return payload

    receipts = await _load_receipts(conn, run_id=run_id, plan=plan)
    observations = await _load_observations(conn, run_id=run_id, plan=plan)
    # A fixed-block (valve) run is bounded by device-confirmed acks and measured by its meter or
    # flow; a swept controller keeps the M2.11 flow/pressure/runtime/position contract.
    if plan.application_profile == PROFILE_FIXED_BLOCK_VALVE:
        truth = build_fixed_block_as_applied_truth(
            plan=plan,
            receipts=receipts,
            observations=observations,
            now=now or datetime.now(UTC),
            **await _run_circumstances(conn, run_id=run_id, plan=plan),
        )
    else:
        truth = build_canonical_as_applied_irrigation_truth(
            plan=plan,
            receipts=receipts,
            observations=observations,
            now=now or datetime.now(UTC),
        )
    truth_dict = truth.to_dict()
    await _insert_truth(conn, run_id, truth)

    ledger_event = as_applied_truth_to_water_ledger_event(truth)
    if ledger_event.get("status") != "available":
        # Provisional: the planned volume is what the run is assumed to have applied until a
        # measurement arrives. Nothing is booked or settled, and no reconciliation row is
        # written, so a late measurement re-runs this and books the water exactly once.
        return {
            "status": "blocked",
            "reason": "AS_APPLIED_TRUTH_NOT_LEDGER_ELIGIBLE",
            "volume_quality": truth.volume_quality,
            "provisional_volume_m3": truth.provisional_volume_m3,
            "truth": truth_dict,
        }

    observed = datetime.fromisoformat(str(ledger_event["observed_at"]).replace("Z", "+00:00"))
    applied_depth = float(ledger_event["applied_depth_mm"])
    booking = await book_verified_irrigation(
        conn,
        field_id=plan.field_id,
        observed_at=observed,
        gross_depth_mm=applied_depth,
        reporter=f"as_applied:{truth.as_applied_digest}",
    )
    result = _with_booking(
        {
            "ledger_event_kind": "measured_as_applied",
            "run_id": run_id,
            "field_id": plan.field_id,
            "season_id": plan.season_id,
            "execution_plan_id": plan.execution_plan_id,
            "as_applied_digest": truth.as_applied_digest,
            "water_ledger_event_digest": ledger_event["ledger_event_digest"],
            "authorization_digest": plan.plan_digest,
            "execution_plan_digest": plan.plan_digest,
            "observed_at": observed.isoformat(),
            "applied_depth_mm": applied_depth,
            "applied_volume_m3": float(ledger_event["applied_volume_m3"]),
            "volume_quality": truth.volume_quality,
            "depletion_after_basis": "applied_balance_model",
            "truth": truth_dict,
        },
        booking,
    )
    inserted = await conn.execute(
        """
        INSERT INTO irrigation_water_ledger_reconciliations (
            tenant_id, run_id, field_id, season_id, execution_plan_id,
            as_applied_digest, ledger_event_digest, ledger_date,
            applied_depth_mm, applied_volume_m3, depletion_before_mm,
            depletion_after_mm, status, payload, reconciled_at
        ) VALUES (
            current_setting('app.current_tenant')::uuid, $1::uuid, $2, $3, $4,
            $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb,
            CASE WHEN $12::text = 'reconciled' THEN now() END
        ) ON CONFLICT (tenant_id, run_id) DO NOTHING
        """,
        run_id,
        plan.field_id,
        plan.season_id,
        plan.execution_plan_id,
        truth.as_applied_digest,
        ledger_event["ledger_event_digest"],
        booking["ledger_date"],
        applied_depth,
        float(ledger_event["applied_volume_m3"] or 0.0),
        booking["depletion_before_mm"],
        booking["depletion_after_mm"],
        result["status"],
        json.dumps(result, default=str),
    )
    if plan.application_profile == PROFILE_FIXED_BLOCK_VALVE:
        if inserted != "INSERT 0 1":
            # Never commit the preceding additive ledger upsert on a lost insert race.
            raise RuntimeError("AUTOMATIC_RECONCILIATION_CONFLICT")
        await _emit_automatic_completion(conn, plan, result)
    return result


async def _emit_automatic_completion(conn, plan, reconciliation: dict[str, Any]) -> None:
    """One event in the booking transaction, on insert or on the successful persisted retry."""
    if plan.application_profile != PROFILE_FIXED_BLOCK_VALVE or not reconciliation["ledger_booked"]:
        return
    if plan.run_opening is not None:
        return  # One opening is not the irrigation: ``_report_finished_runs`` says when the run is.
    # v318 has no dedup without a commands row. The locked reconciliation transition
    # owns idempotency. A run UUID must never be passed as a synthetic command_id.
    event_id = await conn.fetchval(
        """SELECT emit_event($1::text,$2::text,$3::text,$4::uuid,$5::jsonb,$6::text,
                             NULL::text,NULL::uuid,$7::timestamptz)""",
        "irrigation.execution.completed",
        "irrigation_execution_plan",
        plan.execution_plan_id,
        UUID(plan.tenant_id),
        json.dumps(
            {
                "source": "automatic",
                "run_id": reconciliation["run_id"],
                "ledger_event_digest": reconciliation["water_ledger_event_digest"],
            }
        ),
        EventSource.SYSTEM.value,
        _timestamp(reconciliation["observed_at"]),
    )
    if event_id is None:
        raise RuntimeError("AUTOMATIC_COMPLETION_EVENT_REQUIRED")


# Sealed runs of the tenant whose every recorded opening is booked and that have not told anybody.
# Page the tenant/plan index *before* joining to openings. Never age out an
# unreported plan, or lose an older opening of a plan crossing the dispatch cutoff.
# A null authorization advances the cursor past already reported or incomplete
# groups without an owner call. The two index ranges wrap at most once.
_UNREPORTED_RUNS_SQL = """
WITH forward_page AS MATERIALIZED (
    SELECT DISTINCT execution_plan_id FROM as_applied_irrigation_runs
    WHERE tenant_id = $1::uuid AND execution_plan_id > $2::text
    ORDER BY execution_plan_id LIMIT $3::int
), page AS (
    SELECT execution_plan_id FROM forward_page
    UNION ALL
    (SELECT DISTINCT execution_plan_id FROM as_applied_irrigation_runs
      WHERE tenant_id = $1::uuid AND execution_plan_id <= $2::text
      ORDER BY execution_plan_id LIMIT ($3::int - (SELECT count(*) FROM forward_page)))
)
SELECT p.execution_plan_id, booked.authorization_id
  FROM page p
  LEFT JOIN LATERAL (
    SELECT min(r.authorization_id) AS authorization_id
      FROM as_applied_irrigation_runs r
      LEFT JOIN irrigation_water_ledger_reconciliations w
        ON w.tenant_id = r.tenant_id AND w.run_id = r.id
       AND w.execution_plan_id = r.execution_plan_id AND w.field_id = r.field_id
       AND w.season_id = r.season_id
     WHERE r.tenant_id = $1::uuid AND r.execution_plan_id = p.execution_plan_id
       AND r.application_profile = 'fixed_block_valve'
       AND to_jsonb(r) ->> 'run_opening' IS NOT NULL
    HAVING bool_and(COALESCE(w.status = 'reconciled', false))
       AND min(r.authorization_id) = max(r.authorization_id)
  ) booked ON NOT EXISTS (
     SELECT 1 FROM events e WHERE e.tenant_id = $1::uuid
       AND e.entity_type = 'irrigation_execution_plan' AND e.entity_id = p.execution_plan_id
       AND e.event_type = 'irrigation.execution.completed'
  )
 ORDER BY (p.execution_plan_id <= $2::text), p.execution_plan_id
"""
# Every booked opening of a sealed run with its verified truth, in the order they ran.
_BOOKED_OPENINGS_SQL = """
SELECT r.*, w.payload AS booking, w.ledger_event_digest, w.applied_depth_mm, w.applied_volume_m3,
       t.actual_end_at AS ended
  FROM as_applied_irrigation_runs r
  JOIN irrigation_water_ledger_reconciliations w
    ON w.tenant_id = r.tenant_id AND w.run_id = r.id AND w.execution_plan_id = r.execution_plan_id
   AND w.field_id = r.field_id AND w.season_id = r.season_id
  JOIN canonical_as_applied_irrigation_truths t
    ON t.tenant_id = r.tenant_id AND t.run_id = r.id AND t.as_applied_digest = w.as_applied_digest
 WHERE r.tenant_id = $1::uuid AND r.execution_plan_id = $2
   AND r.application_profile = 'fixed_block_valve' AND to_jsonb(r) ->> 'run_opening' IS NOT NULL
   AND w.status = 'reconciled' AND w.reconciled_at IS NOT NULL
   AND t.status = 'verified' AND t.verification_status = 'verified' AND t.water_ledger_eligible
   AND t.snapshot = w.payload -> 'truth'
 ORDER BY t.actual_end_at, (to_jsonb(r) ->> 'run_opening')::int
"""
_RUN_REPORT = frozenset(
    {"source", "openings", "signed_openings", "ledger_event_digest", "end_reason"}
)


async def _emit_run_completion(
    conn, *, tenant_id: str, plan_id: str, state: dict[str, Any], now: datetime
) -> bool:
    """One completion for a whole sealed run, once it is over and all the water it used is booked."""
    from api.irrigation_automatic_reservation import NEVER_OPENED, OPENING_BOOKED, openings_of_run
    from api.irrigation_closed_loop_learning import holds_signed_openings, openings_digest

    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"irrigation-run:{plan_id}")
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM events WHERE tenant_id = $1::uuid AND entity_id = $2"
        " AND entity_type = 'irrigation_execution_plan'"
        " AND event_type = 'irrigation.execution.completed')",
        tenant_id,
        plan_id,
    ):
        return False
    over, openings, _ = await openings_of_run(
        conn, tenant_id=tenant_id, plan_id=plan_id, state=state, now=now
    )
    ran = [number for number, why in openings.items() if why != NEVER_OPENED]
    booked = await conn.fetch(_BOOKED_OPENINGS_SQL, tenant_id, plan_id)
    if (
        not over
        or not ran
        or sorted(str(row["run_opening"]) for row in booked) != sorted(map(str, ran))
        or any(openings[n] != OPENING_BOOKED for n in ran)
    ):
        return False
    run = state["automatic_run"]
    # decision-service keeps one authorization per plan for good, and the openings were read by it.
    # Water booked under another one is a contradiction: refused, not left out of the sum.
    approved = state.get("dispatch_authorization_id")
    if any(row["authorization_id"] != approved for row in booked) or (
        not holds_signed_openings(
            ran, signed=run["opening_count"], end_reason=run.get("end_reason")
        )
    ):
        # Its own worker would refuse the event, and the run's one event would be spent.
        raise _Unsettleable("AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH")
    event_id = await conn.fetchval(
        """SELECT emit_event($1::text,$2::text,$3::text,$4::uuid,$5::jsonb,$6::text,
                             NULL::text,NULL::uuid,$7::timestamptz)""",
        "irrigation.execution.completed",
        "irrigation_execution_plan",
        plan_id,
        UUID(tenant_id),
        json.dumps(
            {
                "source": "automatic_run",
                "openings": len(booked),
                "signed_openings": run["opening_count"],
                "ledger_event_digest": openings_digest([r["ledger_event_digest"] for r in booked]),
                "end_reason": run.get("end_reason") or "window_over",
            }
        ),
        EventSource.SYSTEM.value,
        booked[-1]["ended"],
    )
    if event_id is None:
        raise RuntimeError("AUTOMATIC_COMPLETION_EVENT_REQUIRED")
    return True


async def _report_finished_runs(
    user, *, current: _Pass, now: datetime, early: bool = False
) -> None:
    """Rotate through a bounded page. The cursor is a scheduling hint, never evidence."""
    from api.platform_runtime import tenant_connection

    tenant_id = str(user.tenant_id)
    limit = SETTLEMENT_RUNS_PER_TENANT
    cap = limit // 2 if early else limit
    attempted = current.completion_attempts.setdefault(tenant_id, set())
    remaining = current.deadline - time.monotonic()
    if current.owner_down or remaining <= 0 or len(attempted) >= cap:
        return
    budget = asyncio.timeout(min(5.0, remaining / 4) if early else remaining)
    pending = 0
    try:
        async with budget:
            cursor = _COMPLETION_CURSOR.get(tenant_id, "")
            async with tenant_connection(user) as conn:
                rows = await conn.fetch(_UNREPORTED_RUNS_SQL, tenant_id, cursor, 2 * limit)
            if not rows:
                _COMPLETION_CURSOR.pop(tenant_id, None)
                return
            pending = sum(
                bool(r["authorization_id"]) and r["execution_plan_id"] not in attempted
                for r in rows
            )
            # Keep rotation even when the first owner read fails, expires, or disagrees.
            for row in rows:
                if len(attempted) >= cap or current.over() or current.owner_down:
                    return
                plan_id = row["execution_plan_id"]
                _COMPLETION_CURSOR[tenant_id] = plan_id
                if not row["authorization_id"] or plan_id in attempted:
                    continue
                attempted.add(plan_id)
                pending -= 1
                try:
                    state = await _plan_state_in_pass(current, plan_id, tenant_id=tenant_id)
                    if (
                        not state.get("automatic_run")
                        or state.get("dispatch_authorization_id") != row["authorization_id"]
                    ):
                        continue
                    async with (
                        asyncio.timeout(SETTLEMENT_RUN_SECONDS),
                        tenant_connection(user) as conn,
                    ):
                        await _emit_run_completion(
                            conn, tenant_id=tenant_id, plan_id=plan_id, state=state, now=now
                        )
                except _Unsettleable as exc:
                    _logger.warning("sealed run %s not reported: %s", plan_id, exc)
                except Exception:  # noqa: BLE001 — leave the durable booking for the next pass
                    _logger.exception("sealed run %s could not be reported", plan_id)
    except TimeoutError:
        if not budget.expired():
            raise
    finally:
        if not early:
            current.deferred += pending


async def _insert_truth(conn, run_id: str, truth) -> None:
    truth_dict = truth.to_dict()
    await conn.execute(
        """
        INSERT INTO canonical_as_applied_irrigation_truths (
            tenant_id, run_id, status, verification_status, actual_start_at,
            actual_end_at, actual_runtime_minutes, actual_depth_mm, actual_area_ha,
            mean_flow_lps, mean_pressure_bar, position_coverage_percent,
            volume_variance_percent, depth_variance_mm, depth_variance_percent,
            completion_ratio, water_ledger_eligible, source_lineage,
            blocking_reasons, limitations, as_applied_digest, snapshot
        ) VALUES (
            current_setting('app.current_tenant')::uuid, $1::uuid, $2, $3, $4, $5,
            $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
            $17::jsonb, $18::jsonb, $19::jsonb, $20, $21::jsonb
        ) ON CONFLICT (tenant_id, as_applied_digest) DO NOTHING
        """,
        run_id,
        truth.status,
        truth.verification_status,
        _timestamp(truth.actual_start_at),
        _timestamp(truth.actual_end_at),
        truth.actual_runtime_minutes,
        truth.actual_depth_mm,
        truth.actual_area_ha,
        truth.mean_flow_lps,
        truth.mean_pressure_bar,
        truth.position_coverage_percent,
        truth.volume_variance_percent,
        truth.depth_variance_mm,
        truth.depth_variance_percent,
        truth.completion_ratio,
        truth.water_ledger_eligible,
        json.dumps(truth.source_lineage),
        json.dumps(truth.blocking_reasons),
        json.dumps(truth.limitations),
        truth.as_applied_digest,
        json.dumps(truth_dict, default=str),
    )


# A run whose verified water did not enter the ledger (no persisted efficiency, or the day held
# by another writer) is stored 'persisted' — a status v184's CHECK already allows — not
# 'reconciled'. Measured before: the skipped booking was stored 'reconciled' and a replay
# returned that payload, so the water could never be booked once the efficiency was set, and the
# closed loop completed with the water missing from the balance. Nothing was written to the
# ledger on such an attempt, so re-attempting cannot book the water twice.
UNBOOKED_RECONCILIATION_STATUS = "persisted"
VERIFIED_WATER_NOT_BOOKED = "VERIFIED_WATER_NOT_BOOKED"


def _with_booking(result: dict[str, Any], booking: dict[str, Any]) -> dict[str, Any]:
    """``result`` with the ledger booking's outcome (status follows whether it was booked)."""
    booked = bool(booking["ledger_booked"])
    depletion_after = booking["depletion_after_mm"]
    out = {key: value for key, value in result.items() if key != "reason"}
    out.update(
        {
            "status": "reconciled" if booked else UNBOOKED_RECONCILIATION_STATUS,
            "reconciled": booked,
            "ledger_date": booking["ledger_date"].isoformat(),
            "infiltrated_depth_mm": booking["infiltrated_depth_mm"],
            "application_efficiency": booking["application_efficiency"],
            "ledger_booked": booked,
            "ledger_limitations": booking["ledger_limitations"],
            "balance_recomputed_by_worker": booking.get("balance_recomputed_by_worker", False),
            "ledger_recomputed_dates": booking.get("ledger_recomputed_dates", []),
            "ledger_chain_stale_from": booking.get("ledger_chain_stale_from"),
            "depletion_before_mm": booking["depletion_before_mm"],
            # F2: «بعد» = قبل − المُطبَّق — حسابُ ميزانٍ لا رصدُ تربة. الاسم الصادق هو
            # applied_balance_depletion_mm؛ depletion_after_mm يبقى اسماً مستعاراً للمستهلكين.
            "applied_balance_depletion_mm": depletion_after,
            "depletion_after_mm": depletion_after,
        }
    )
    if not booked:
        out["reason"] = VERIFIED_WATER_NOT_BOOKED
    return out


async def _retry_unbooked_reconciliation(
    conn, *, run_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Book the verified water of a run stored 'persisted' (never booked), exactly once."""
    # Claim first: only the attempt that moves the row off 'persisted' books, so two replays
    # (even outside one transaction) cannot add the same water twice.
    claimed = await conn.fetchval(
        "UPDATE irrigation_water_ledger_reconciliations SET status='reconciled'"
        " WHERE run_id=$1::uuid AND status=$2 RETURNING 1",
        run_id,
        UNBOOKED_RECONCILIATION_STATUS,
    )
    if claimed is None:
        row = await conn.fetchrow(
            "SELECT payload FROM irrigation_water_ledger_reconciliations WHERE run_id=$1::uuid",
            run_id,
        )
        stored = dict(decode_jsonb(row["payload"], {}) or {}) if row is not None else payload
        return {**stored, "idempotent_replay": True}
    booking = await book_verified_irrigation(
        conn,
        field_id=str(payload["field_id"]),
        observed_at=datetime.fromisoformat(str(payload["observed_at"])),
        gross_depth_mm=float(payload["applied_depth_mm"]),
        reporter=f"as_applied:{payload['as_applied_digest']}",
    )
    result = {
        **_with_booking(payload, booking),
        "idempotent_replay": False,
        "booking_retried": True,
    }
    await conn.execute(
        "UPDATE irrigation_water_ledger_reconciliations SET status=$2, ledger_date=$3,"
        " depletion_before_mm=$4, depletion_after_mm=$5, payload=$6::jsonb,"
        " reconciled_at=CASE WHEN $2::text = 'reconciled' THEN now() END"
        " WHERE run_id=$1::uuid",
        run_id,
        result["status"],
        booking["ledger_date"],
        booking["depletion_before_mm"],
        booking["depletion_after_mm"],
        json.dumps(result, default=str),
    )
    return result


# ── Verified applied water → daily ledger (shared by the closed loop and the manual bridge) ──
#
# Measured on main: both writers subtracted the GROSS applied depth from the root-zone
# depletion (net 40 mm at efficiency 0.7 is 57.1 mm gross: Dr fell by 57.1, not 40), took the
# "before" balance from the latest ledger row of ANY date, dated the day in UTC instead of the
# ledger zone, and wrote created_by='as_applied:...' so the daily worker skipped the day
# (manual_entry_takes_precedence) and never added its ETc. Now:
#   * the depth entering the balance is gross x the field's persisted application efficiency
#     (fields.irrigation_efficiency_pct). Without it nothing enters the balance: the verified
#     gross depth is recorded in the reconciliation with an explicit limitation, and the day
#     stays an irrigation the ledger has no infiltrated figure for (no overstated refill);
#   * the figure is written as a REPORTED irrigation on the worker's row (W0-13 pattern:
#     irrigation_reported_by), so the worker keeps the day and recomputes ETc around it;
#   * the ledger date is the observation's date in WATER_LEDGER_TIMEZONE;
#   * "before" is the latest computed balance strictly before that date.
VERIFIED_REPORTER_PREFIXES = ("as_applied:", "manual_as_applied:")

_FIELD_EFFICIENCY_SQL = "SELECT irrigation_efficiency_pct FROM fields WHERE field_id = $1"
_PRIOR_BALANCE_SQL = (
    "SELECT depletion_mm FROM water_ledger"
    " WHERE field_id = $1 AND ledger_date < $2 AND depletion_mm IS NOT NULL"
    " ORDER BY ledger_date DESC LIMIT 1"
)
# Adds to an earlier verified report of the same day; a person's report, a farm-ledger
# projection or another writer's day is left alone (no row returned).
_VERIFIED_REPORT_UPSERT_SQL = (
    "INSERT INTO water_ledger"
    " (tenant_id, field_id, ledger_date, irrigation_mm, created_by, irrigation_reported_by,"
    " created_at, updated_at)"
    " VALUES (current_setting('app.current_tenant')::uuid, $1, $2, $3, $4, $5, now(), now())"
    " ON CONFLICT (field_id, ledger_date) DO UPDATE SET"
    " irrigation_mm = CASE WHEN water_ledger.irrigation_reported_by IS NOT NULL"
    " THEN COALESCE(water_ledger.irrigation_mm, 0) ELSE 0 END + EXCLUDED.irrigation_mm,"
    " irrigation_reported_by = EXCLUDED.irrigation_reported_by,"
    " irrigation_source = NULL,"
    " updated_at = now()"
    " WHERE water_ledger.created_by = EXCLUDED.created_by"
    " AND (water_ledger.irrigation_reported_by IS NULL"
    " OR water_ledger.irrigation_reported_by LIKE 'as_applied:%'"
    " OR water_ledger.irrigation_reported_by LIKE 'manual_as_applied:%')"
    " RETURNING 1"
)

#: A person's own balance for the day, and when they stated it (LEDGER_UPSERT_SQL).
_PERSONS_BALANCE_DAY_SQL = (
    "SELECT created_at FROM water_ledger WHERE field_id = $1 AND ledger_date = $2"
    " AND created_by IS DISTINCT FROM $3 AND depletion_mm IS NOT NULL"
)

APPLICATION_EFFICIENCY_UNKNOWN = (
    "application_efficiency_unknown — the verified gross depth is recorded, but no persisted "
    "application efficiency converts it to infiltrated depth, so it does not enter the root-zone "
    "balance (booking gross would overstate refill)."
)
APPLICATION_EFFICIENCY_IMPLAUSIBLE = (
    "application_efficiency_implausible — the efficiency on the field's record is below "
    f"{MIN_APPLICATION_EFFICIENCY:.0%}, likelier a typing error than a real field: the verified "
    "gross depth is recorded and does not enter the root-zone balance until the record is corrected."
)


def ledger_date_for(observed_at: datetime):
    """The ledger's local date of an observation (WATER_LEDGER_TIMEZONE, not UTC)."""
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    return observed_at.astimezone(ZoneInfo(ledger_timezone())).date()


def application_efficiency_fraction(pct: Any) -> float | None:
    """``fields.irrigation_efficiency_pct`` as a fraction in (0, 1]; anything else ⇒ None."""
    if pct is None or isinstance(pct, bool):
        return None
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return None
    return value / 100.0 if math.isfinite(value) and 0.0 < value <= 100.0 else None


async def book_verified_irrigation(
    conn, *, field_id: str, observed_at: datetime, gross_depth_mm: float, reporter: str
) -> dict[str, Any]:
    """Book verified applied water into the daily ledger without overstating refill."""
    ledger_date = ledger_date_for(observed_at)
    efficiency = application_efficiency_fraction(
        await conn.fetchval(_FIELD_EFFICIENCY_SQL, field_id)
    )
    before = await conn.fetchval(_PRIOR_BALANCE_SQL, field_id, ledger_date)
    before = None if before is None else float(before)
    out: dict[str, Any] = {
        "ledger_date": ledger_date,
        "gross_applied_depth_mm": float(gross_depth_mm),
        "application_efficiency": efficiency,
        "infiltrated_depth_mm": None,
        "depletion_before_mm": before,
        "depletion_after_mm": None,
        "ledger_booked": False,
        "ledger_limitations": [],
    }
    if efficiency is None:
        out["ledger_limitations"] = [APPLICATION_EFFICIENCY_UNKNOWN]
        return out
    if efficiency < MIN_APPLICATION_EFFICIENCY:
        out["ledger_limitations"] = [APPLICATION_EFFICIENCY_IMPLAUSIBLE]
        return out
    infiltrated = float(gross_depth_mm) * efficiency
    out["infiltrated_depth_mm"] = infiltrated
    await lock_field_ledger(conn, field_id)
    stored = await conn.fetchval(
        _VERIFIED_REPORT_UPSERT_SQL, field_id, ledger_date, infiltrated, AUTO_CREATED_BY, reporter
    )
    if stored is None:
        day = await conn.fetchrow(_PERSONS_BALANCE_DAY_SQL, field_id, ledger_date, AUTO_CREATED_BY)
        if day is None:
            why = (
                "ledger_day_owned_by_another_writer — a person's entry or report already holds "
                "this day's applied water; the verified depth is recorded here only."
            )
        elif day["created_at"] >= (
            observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)
        ):
            why = (
                "water_already_in_persons_balance — it ended before a person entered this day's "
                "depletion, which holds it; it is not subtracted again."
            )
        else:
            why = (
                "water_after_persons_balance — it ended after a person entered this day's "
                "depletion, which does not hold it and is not overwritten: the field's applied "
                "water stays volume_untracked until a person enters today's depletion, or, "
                "for water of today, another figure for today, the same figure with a new note in "
                "`decision` that says when it was checked, or tomorrow's depletion (the same entry "
                "sent again for the same day does not show that it follows the water)."
            )
        out["ledger_limitations"] = [why]
        return out
    out["ledger_booked"] = True
    out["depletion_after_mm"] = None if before is None else max(0.0, before - infiltrated)
    today = ledger_date_for(datetime.now(UTC))
    if ledger_date >= today:
        # Today (or later): the daily worker recomputes the day around the reported water.
        await hold_until_next_pass(conn, field_id=field_id, day=ledger_date)
        out.update(
            balance_recomputed_by_worker=True,
            ledger_recomputed_dates=[],
            ledger_chain_stale_from=None,
        )
        return out
    chain = await _recompute_past_chain(
        conn,
        field_id=field_id,
        booked_date=ledger_date,
        today=today,
        water_at=observed_at,
        water_ref=reporter,
    )
    out.update(chain)
    if chain["ledger_chain_stale_from"] is not None:
        out["ledger_limitations"] = [
            *out["ledger_limitations"],
            ledger_chain_stale_limitation(ledger_date, chain["ledger_chain_stale_from"]),
        ]
    return out


# ── A verified booking on a PAST day must reach the stored balance ──
#
# Measured: the upsert above changes only irrigation_mm. The daily worker (frozen) recomputes
# today alone and reads yesterday's STORED depletion as its start, so water booked on a day it
# had already computed (a run reconciled after midnight for yesterday) never entered the
# balance: that day's depletion and every later one stayed as if the field had not been
# watered. Main had stored before - applied on the day itself.
#
# Now the booked day and the worker's contiguous days after it, up to yesterday, are rebuilt
# with the worker's own pure rule (water_ledger_inputs.rebuild_ledger_row, the one its forecast
# rain reconciliation uses, on the TAW/RAW/ETc/rain stored with each row), under the same
# conditional UPDATE (the row must still hold the balance that was read). The worker then
# starts today from the corrected yesterday. A person's entry ends the walk (it anchors what
# follows). Where a computed day cannot be rebuilt (its start was a skipped-day estimate, or
# the booked day was never computed but later days were), that first stale day is marked with
# the note consumers already honour, ``irrigation_unknown_inherited``: its applied-water
# status becomes inherited_unknown, so the depletion from it on reads as an upper bound (it
# lacks this water) until the chain re-anchors - never a silently stale balance.
_PAST_CHAIN_SQL = (
    "SELECT ledger_date, depletion_mm, created_by, rain_source, rain_mm, etc_mm,"
    " irrigation_mm, decision, taw_mm, raw_mm FROM water_ledger"
    " WHERE field_id = $1 AND ledger_date >= $2 AND ledger_date < $3"
    " ORDER BY ledger_date FOR UPDATE"
)
#: ``updated_at`` tells the days after it that the balance they stand on has moved: a day whose
#: confidence or notes alone are written again keeps its time ($9: two balances are one within it).
_REBUILT_ROW_SQL = (
    "UPDATE water_ledger SET depletion_mm=$3, deficit_mm=$4, confidence=$5, decision=$6,"
    " updated_at=CASE WHEN abs(depletion_mm - $3::float8) <= $9::float8"
    " THEN updated_at ELSE now() END"
    " WHERE field_id=$1 AND ledger_date=$2 AND created_by=$7"
    " AND depletion_mm IS NOT DISTINCT FROM $8"
)
STALE_CHAIN_NOTE = "irrigation_unknown_inherited"
_STALE_MARK_SQL = (
    "UPDATE water_ledger SET decision = CASE"
    " WHEN decision = 'auto:daily_balance' THEN 'auto:' || $4::text"
    " WHEN ';' || substr(decision, 6) || ';' LIKE '%;' || $4::text || ';%' THEN decision"
    " ELSE decision || ';' || $4::text END,"
    " confidence = LEAST(COALESCE(confidence, $5::float8), $5::float8), updated_at=now()"
    " WHERE field_id=$1 AND ledger_date=$2 AND created_by=$3 AND decision LIKE 'auto:%'"
)
# The booked day keeps every flag it had. A verified booking covers ONE run, not the field's
# day: an unmeasured run on the same day stays unmeasured (irrigation_unobserved /
# irrigation_volume_untracked keep saying the depletion is an upper bound).


def ledger_chain_stale_limitation(booked_date, stale_from) -> str:
    return (
        f"ledger_chain_not_recomputed — the verified water is booked on {booked_date}, but the "
        f"stored balance from {stale_from} on could not be rebuilt from it (a skipped day or an "
        f"estimated start). That day is marked {STALE_CHAIN_NOTE}: its depletion and the later "
        "ones read as an upper bound until the chain re-anchors."
    )


def plan_verified_chain_recompute(
    rows,
    booked_date,
    auto_created_by: str = AUTO_CREATED_BY,
    *,
    water_at: datetime | None = None,
    water_ref: str | None = None,
):
    """Rebuild plan for a verified booking on a past day — pure.

    ``rows``: the field's ledger rows ascending, from before ``booked_date`` to yesterday (the
    booked row already carries the new ``irrigation_mm``). Returns ``(updates, stale_from,
    worker_carries)``: the rebuilt rows in order (each with ``expected_depletion_mm``), the
    first computed day whose stored balance still lacks the water (or ``None``), and whether
    the worker will count the water itself (the booked day was never computed and no computed
    day follows it, so the worker reads it as a skipped day's reported water).

    A day anchored on a calibrated reading starts from its measurement, not from the day before.
    On the booked day itself the water is applied to that measured start. On the next day the
    reading either followed the water (``water_at``, when it stopped), so the start already has
    it and the walk ends there, or it did not, and the anchor is withdrawn with its reason.
    ``water_at`` None is water of unknown time: nothing shows the reading followed it.
    """
    from api.water_ledger_auto import _BOOTSTRAP_NOTE, ledger_notes_from_decision, never_computed
    from api.water_ledger_inputs import (
        _finite,
        _row_rebuildable,
        booked_water_refusal,
        measured_start,
        rebuild_ledger_row,
    )

    updates: list[dict[str, Any]] = []
    previous = None
    carry: float | None = None
    booked_uncomputed = False
    unstated = False  # a person's row without a depletion: an older worker started anew after it
    for row in rows:
        day = row["ledger_date"]
        if day < booked_date:
            previous = row
            continue
        if row["created_by"] != auto_created_by:
            if row["depletion_mm"] is not None:
                return updates, None, False  # a person's entry anchors what follows
            carry, previous, unstated = None, row, True
            continue
        if never_computed(row, auto_created_by):  # it holds water only
            booked_uncomputed = booked_uncomputed or day == booked_date
            carry, previous = None, row
            continue
        contiguous = previous is not None and (day - previous["ledger_date"]).days == 1
        anchored = day != booked_date and measured_start(row) is not None
        withdrawn = None
        if anchored and (day - booked_date).days == 1:
            withdrawn = booked_water_refusal(row, water_at, water_ref)
        if day == booked_date:
            start = _finite(previous["depletion_mm"]) if contiguous else None
        elif anchored and withdrawn is None:
            start = None  # its own measured start
        elif carry is not None and contiguous:
            start = carry
        elif unstated and _BOOTSTRAP_NOTE in (ledger_notes_from_decision(row["decision"]) or []):
            return updates, None, False
        else:
            return updates, day, False  # its start predates the booked water
        fixed = None
        if _row_rebuildable(row, auto_created_by):
            fixed = rebuild_ledger_row(
                row,
                start_depletion_mm=start,
                rain_mm=float(row["rain_mm"]),
                rain_source=row["rain_source"],
                taw_mm=float(row["taw_mm"]),
                raw_mm=float(row["raw_mm"]),
                day_before=previous if contiguous else None,
                anchor_withdrawn=withdrawn,
            )
        if fixed is None:
            return updates, day, False
        updates.append({**fixed, "ledger_date": day, "expected_depletion_mm": row["depletion_mm"]})
        if anchored and withdrawn is None:
            return updates, None, False  # nothing after it rests on the booked water
        carry, previous = fixed["depletion_mm"], {**row, **fixed}
    return updates, None, booked_uncomputed


async def _recompute_past_chain(
    conn,
    *,
    field_id: str,
    booked_date,
    today,
    water_at: datetime | None = None,
    water_ref: str | None = None,
) -> dict[str, Any]:
    one = timedelta(days=1)
    rows = [
        dict(r) for r in await conn.fetch(_PAST_CHAIN_SQL, field_id, booked_date - one, today + one)
    ]
    past = [r for r in rows if r["ledger_date"] < today]
    updates, stale_from, worker_carries = plan_verified_chain_recompute(
        past, booked_date, water_at=water_at, water_ref=water_ref
    )
    recomputed, stale_from = await store_rebuilt_chain(conn, field_id, updates, stale_from)
    if stale_from is None and len(past) < len(rows):
        # Today is the worker's to compute again, and until its next pass the applied-water status
        # sees that its figure is older. A balance that followed a skipped day does not show it, so
        # it is marked.
        _plan, reached, _carries = plan_verified_chain_recompute(
            rows, booked_date, water_at=water_at, water_ref=water_ref
        )
        if reached == today:
            await store_rebuilt_chain(conn, field_id, [], today)
    return {
        "balance_recomputed_by_worker": worker_carries and stale_from is None,
        "ledger_recomputed_dates": recomputed,
        "ledger_chain_stale_from": None if stale_from is None else stale_from.isoformat(),
    }


async def store_rebuilt_chain(
    conn, field_id: str, updates, stale_from, note: str = STALE_CHAIN_NOTE
) -> tuple[list[str], Any]:
    """Write a rebuild plan and mark with ``note`` the first day that it could not reach."""
    from api.water_ledger_inputs import SAME_BALANCE_MM

    recomputed: list[str] = []
    for upd in updates:
        status = await conn.execute(
            _REBUILT_ROW_SQL,
            field_id,
            upd["ledger_date"],
            upd["depletion_mm"],
            upd["deficit_mm"],
            upd["confidence"],
            upd["decision"],
            AUTO_CREATED_BY,
            upd["expected_depletion_mm"],
            SAME_BALANCE_MM,
        )
        if not str(status).endswith(" 1"):  # changed since it was read
            stale_from = upd["ledger_date"]
            break
        recomputed.append(upd["ledger_date"].isoformat())
    if stale_from is not None:
        from api.water_ledger_auto import CONFIDENCE_BOOTSTRAP

        await conn.execute(
            _STALE_MARK_SQL,
            field_id,
            stale_from,
            AUTO_CREATED_BY,
            note,
            CONFIDENCE_BOOTSTRAP,
        )
    return recomputed, stale_from


def unbooked_manual_refusal(booking: dict[str, Any], *, gross_depth_mm: float) -> dict[str, Any]:
    """The 409 detail when a verified MANUAL execution's water did not enter the ledger.

    The manual reconciliation table is append-only and allows only 'reconciled', so an unbooked
    attempt writes nothing there: the execution stays 'verified' (no completion event). The same
    request books the water once the field's efficiency is set or corrected. It never books it on a day that a
    person's own entry holds, so that refusal is not retryable; the limitation says what to do.
    """
    return {
        "code": VERIFIED_WATER_NOT_BOOKED,
        "retryable": booking["infiltrated_depth_mm"] is None,
        "ledger_date": booking["ledger_date"].isoformat(),
        "applied_depth_mm": float(gross_depth_mm),
        "application_efficiency": booking["application_efficiency"],
        "ledger_booked": False,
        "ledger_limitations": booking["ledger_limitations"],
    }


def _finite_non_negative(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


async def finalize_irrigation_closed_loop(
    conn,
    *,
    run_id: str,
    measured_at: datetime,
    expected_depletion_after_mm: float,
    source_digests: dict[str, str],
    minimum_samples: int = 5,
    water_use_efficiency_kg_m3: float | None = None,
    energy_kwh: float | None = None,
    stress_days_observed: float | None = None,
    yield_t_ha: float | None = None,
    observed_depletion_after_mm: float | None = None,
) -> dict[str, Any]:
    """Complete the verified irrigation loop atomically without auto-adjusting models.

    ``observed_depletion_after_mm`` is an independent post-irrigation soil-moisture observation.
    Without it the after-value is the applied-balance model (before - applied), so the outcome is
    recorded but the learning proposal is blocked (``no_independent_measurement``).
    """
    from api.irrigation_closed_loop_learning import (
        DEPLETION_BASIS_MODEL,
        DEPLETION_BASIS_OBSERVED,
        build_irrigation_outcome_evidence,
    )

    if existing := await _locked_closure(conn, run_id):
        return existing

    reconciliation = await reconcile_irrigation_run(conn, run_id=run_id, now=measured_at)
    if reconciliation.get("status") != "reconciled":
        # The outcome is computed from booked (measured or derived) water only; a provisional
        # run says so instead of scoring the plan's volume as if it had been applied.
        blocked = {
            "status": "blocked",
            "reason": reconciliation.get("reason", "IRRIGATION_RECONCILIATION_REQUIRED"),
        }
        if reconciliation.get("volume_quality") is not None:
            blocked["volume_quality"] = reconciliation["volume_quality"]
        return blocked

    plan = await _load_plan(conn, run_id)
    if plan is None or isinstance(plan, dict):
        return {"status": "blocked", "reason": "AUTHORIZED_PLAN_REQUIRED"}
    if plan.run_opening is not None:  # one closure per plan: an opening may not take the run's
        return {"status": "blocked", "reason": "SEALED_RUN_IS_CLOSED_AS_A_WHOLE"}
    if plan.application_profile == PROFILE_FIXED_BLOCK_VALVE:
        # Either caller can win the run lock. Only the canonical booking backs
        # automatic delivery, never optional samples supplied by a direct caller.
        return await _close_automatic_delivery(conn, plan, reconciliation)
    before = reconciliation.get("depletion_before_mm")
    after = reconciliation.get(
        "applied_balance_depletion_mm", reconciliation.get("depletion_after_mm")
    )
    basis = DEPLETION_BASIS_MODEL
    observed = _finite_non_negative(observed_depletion_after_mm)
    if observed is not None:
        after, basis = observed, DEPLETION_BASIS_OBSERVED
    if before is None or after is None:
        return {"status": "blocked", "reason": "DEPLETION_MEASUREMENTS_REQUIRED"}

    outcome = build_irrigation_outcome_evidence(
        tenant_id=plan.tenant_id,
        field_id=plan.field_id,
        season_id=plan.season_id,
        decision_id=plan.decision_id,
        execution_plan_id=plan.execution_plan_id,
        measured_at=measured_at,
        planned_depth_mm=plan.planned_depth_mm,
        actual_depth_mm=float(reconciliation["applied_depth_mm"]),
        depletion_before_mm=float(before),
        depletion_after_mm=float(after),
        expected_depletion_after_mm=float(expected_depletion_after_mm),
        source_digests=source_digests,
        water_use_efficiency_kg_m3=water_use_efficiency_kg_m3,
        energy_kwh=energy_kwh,
        stress_days_observed=stress_days_observed,
        yield_t_ha=yield_t_ha,
        depletion_after_basis=basis,
    )
    return await _persist_irrigation_learning(conn, plan, reconciliation, outcome, minimum_samples)


async def _locked_closure(conn, run_id: str) -> dict[str, Any] | None:
    """Serialize worker redelivery and direct finalization on the same canonical run UUID."""
    run_id = str(UUID(str(run_id)))
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))", f"irrigation-learning:{run_id}"
    )
    existing = await conn.fetchrow(
        "SELECT payload FROM irrigation_closed_loop_records WHERE execution_plan_id=(SELECT execution_plan_id FROM as_applied_irrigation_runs WHERE id=$1::uuid)",
        run_id,
    )
    if existing is not None:
        return {
            "status": "replayed",
            "idempotent_replay": True,
            "payload": dict(decode_jsonb(existing["payload"], {}) or {}),
        }
    return None


async def metered_outcome_receipt(user, execution_request_id, request):
    """Attest the owner's completed, measured booking, never the caller's report.

    Only single-opening fixed blocks are unambiguous. Sealed multi-opening runs,
    flow estimates and any subsequently disputed evidence stay out of this path.
    """
    from api.platform_runtime import tenant_connection
    from shared import irrigation_outcome_receipt as proof

    if not proof.enabled() or not request["evidence_snapshot_id"].startswith("irrigation_"):
        return None
    tenant = str(user.tenant_id)
    async with tenant_connection(user) as conn:
        row = await conn.fetchrow(
            """SELECT r.*, w.payload AS booking, w.applied_volume_m3, w.ledger_event_digest,
                      t.snapshot, t.status, t.verification_status, t.as_applied_digest,
                      t.actual_start_at,t.actual_end_at,t.actual_runtime_minutes,t.limitations,
                      l.log_id, l.payload AS command_payload, l.command, l.device_acked_at,
                      a.receipt_digest, a.payload_digest, a.controller_command_digest
               FROM as_applied_irrigation_runs r
               JOIN irrigation_water_ledger_reconciliations w
                 ON w.tenant_id=r.tenant_id AND w.run_id=r.id
                AND w.execution_plan_id=r.execution_plan_id AND w.field_id=r.field_id
                AND w.season_id=r.season_id
               JOIN canonical_as_applied_irrigation_truths t
                 ON t.tenant_id=r.tenant_id AND t.run_id=r.id AND t.as_applied_digest=w.as_applied_digest
               JOIN events e ON e.tenant_id=r.tenant_id AND e.entity_id=r.execution_plan_id
                AND e.entity_type='irrigation_execution_plan' AND e.source='system'
                AND e.event_type='irrigation.execution.completed' AND t.actual_end_at=e.occurred_at
                AND e.payload=jsonb_build_object('source','automatic','run_id',r.id::text,
                                                 'ledger_event_digest',w.ledger_event_digest)
               JOIN device_commands_log l ON l.tenant_id=r.tenant_id AND l.device_id=r.actuator_device_id
                AND l.command_id=$2 AND l.delivery_state='device_acked' AND l.device_acked_at=t.actual_start_at
                AND l.payload->>'execution_plan_id'=r.execution_plan_id
               JOIN as_applied_irrigation_receipts a ON a.tenant_id=r.tenant_id AND a.run_id=r.id
                AND a.controller_id=r.controller_id AND a.receipt_id='cmd:' || l.command_id
                AND a.state='running' AND a.observed_at=l.device_acked_at
               WHERE r.tenant_id=$1::uuid AND r.execution_plan_id=$3 AND r.authorization_id=$4
                 AND r.decision_id=$5 AND 'irrigation_' || w.ledger_event_digest=$6
                 AND r.application_profile='fixed_block_valve' AND to_jsonb(r)->>'run_opening' IS NULL
                 AND w.status='reconciled' AND w.reconciled_at IS NOT NULL
                 AND t.status='verified' AND t.verification_status='verified' AND t.water_ledger_eligible
                 AND t.snapshot=w.payload->'truth'
                 AND NOT EXISTS (SELECT 1 FROM canonical_as_applied_irrigation_truths changed
                     WHERE changed.tenant_id=r.tenant_id AND changed.run_id=r.id
                       AND changed.blocking_reasons ? 'LATE_EVIDENCE_AFTER_BOOKING')""",
            tenant,
            execution_request_id,
            request["execution_plan_id"],
            request["dispatch_authorization_id"],
            request["decision_id"],
            request["evidence_snapshot_id"],
        )
        if not row:
            return None
        truth = dict(row)
        snapshot = truth["snapshot"] = decode_jsonb(row["snapshot"], {})
        truth["limitations"] = decode_jsonb(row["limitations"], [])
        if not run_is_as_recorded(dict(row), truth):
            return None
        booking = decode_jsonb(row["booking"], {})
        volume = row["applied_volume_m3"]
        meter = snapshot["measurement"]["meter"]
        device = str(row["actuator_device_id"])
        run_id = str(row["id"])
        if (
            _command_verb(row["command"]) != "open"
            or row["controller_command_digest"]
            != _sha(
                {"command_id": execution_request_id, "device_id": device, "cmd": row["command"]}
            )
            or row["payload_digest"]
            != _sha(
                {
                    "log_id": row["log_id"],
                    "payload": decode_jsonb(row["command_payload"], {}),
                    "acked": row["device_acked_at"],
                }
            )
            or row["receipt_digest"] not in snapshot["source_receipt_digests"]
            or booking.get("run_id") != run_id
            or booking.get("water_ledger_event_digest") != row["ledger_event_digest"]
            or booking.get("as_applied_digest") != row["as_applied_digest"]
            or not isinstance(meter, dict)
            or meter.get("reliable") is not True
            or not (
                0
                < volume
                == booking.get("applied_volume_m3")
                == meter.get("volume_m3")
                == snapshot["actual_volume_m3"]
            )
        ):
            return None
        plan = _plan_from_row(dict(row))
        rebuilt = build_fixed_block_as_applied_truth(
            plan=plan,
            receipts=await _load_receipts(conn, run_id=run_id, plan=plan),
            observations=await _load_observations(conn, run_id=run_id, plan=plan),
            now=datetime.now(UTC),
            **await _run_circumstances(conn, run_id=run_id, plan=plan),
        )
        if (
            not rebuilt.water_ledger_eligible
            or rebuilt.as_applied_digest != row["as_applied_digest"]
            or rebuilt.actual_volume_m3 != volume
        ):
            return None
        scope = proof.binding(
            tenant_id=tenant,
            field_id=row["field_id"],
            season_id=row["season_id"],
            device_id=device,
            request_id=execution_request_id,
            verified_by=user.user_id,
            request=request,
        )
        return proof.issue(
            scope,
            ack_digest=row["receipt_digest"],
            truth_digest=row["as_applied_digest"],
            volume_m3=float(volume),
        )


async def record_automatic_execution_outcome(conn, envelope: dict[str, Any]) -> dict[str, Any]:
    """Accept an outbox pointer only. Never book water or consume sensor values from a message."""
    payload = envelope["payload"]
    if payload.get("source") == "automatic_run":
        return await _record_sealed_run_outcome(conn, envelope)
    if (
        payload.get("source") != "automatic"
        or set(payload) != {"source", "run_id", "ledger_event_digest"}
        or envelope.get("entity_type") != "irrigation_execution_plan"
    ):
        raise ValueError("AUTOMATIC_COMPLETION_POINTER_REQUIRED")
    run_id = str(UUID(str(payload["run_id"])))
    row = await conn.fetchrow(
        """SELECT e.entity_id, e.payload AS pointer, r.*, w.payload AS booking,
                  w.ledger_event_digest, w.applied_depth_mm, w.applied_volume_m3
           FROM events e
           JOIN as_applied_irrigation_runs r ON r.tenant_id=e.tenant_id
             AND r.execution_plan_id=e.entity_id AND r.id=$3::uuid
           JOIN irrigation_water_ledger_reconciliations w ON w.tenant_id=r.tenant_id
             AND w.run_id=r.id AND w.execution_plan_id=r.execution_plan_id
             AND w.field_id=r.field_id AND w.season_id=r.season_id
           JOIN canonical_as_applied_irrigation_truths t ON t.tenant_id=r.tenant_id
             AND t.run_id=r.id AND t.as_applied_digest=w.as_applied_digest
           WHERE e.tenant_id=$1::uuid AND e.event_id=$2::uuid
             AND e.event_type='irrigation.execution.completed'
             AND e.entity_type='irrigation_execution_plan' AND e.source='system'
             AND r.application_profile='fixed_block_valve'
             AND to_jsonb(r) ->> 'run_opening' IS NULL
             AND w.status='reconciled' AND w.reconciled_at IS NOT NULL
             AND t.status='verified' AND t.verification_status='verified' AND t.water_ledger_eligible
             AND t.snapshot=w.payload->'truth' AND t.actual_end_at=e.occurred_at""",
        envelope["tenant_id"],
        envelope["event_id"],
        run_id,
    )
    if row is None:
        return {"status": "blocked", "reason": "AUTOMATIC_COMPLETION_NOT_VISIBLE"}
    booking = decode_jsonb(row["booking"], {})
    if (
        row["entity_id"] != envelope.get("entity_id")
        or decode_jsonb(row["pointer"], {}) != payload
        or row["ledger_event_digest"] != payload["ledger_event_digest"]
        or booking.get("water_ledger_event_digest") != row["ledger_event_digest"]
        or booking.get("applied_depth_mm") != row["applied_depth_mm"]
        or booking.get("applied_volume_m3") != row["applied_volume_m3"]
        or booking.get("run_id") != run_id
    ):
        raise ValueError("AUTOMATIC_COMPLETION_POINTER_MISMATCH")
    if existing := await _locked_closure(conn, run_id):
        return existing
    plan = _plan_from_row(dict(row))
    if isinstance(plan, dict) or plan.plan_digest != row["plan_digest"]:
        raise ValueError("AUTOMATIC_COMPLETION_PLAN_MISMATCH")
    return await _close_automatic_delivery(conn, plan, booking)


async def _record_sealed_run_outcome(conn, envelope: dict[str, Any]) -> dict[str, Any]:
    """The delivery of a sealed run, read again from its own bookings: the event only points."""
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence, openings_digest

    payload, plan_id = envelope["payload"], envelope.get("entity_id")
    if set(payload) != _RUN_REPORT or envelope.get("entity_type") != "irrigation_execution_plan":
        raise ValueError("AUTOMATIC_COMPLETION_POINTER_REQUIRED")
    pointer = await conn.fetchval(
        "SELECT payload FROM events WHERE tenant_id = $1::uuid AND event_id = $2::uuid"
        " AND event_type = 'irrigation.execution.completed' AND source = 'system'"
        " AND entity_type = 'irrigation_execution_plan' AND entity_id = $3",
        envelope["tenant_id"],
        envelope["event_id"],
        plan_id,
    )
    if pointer is None:
        return {"status": "blocked", "reason": "AUTOMATIC_COMPLETION_NOT_VISIBLE"}
    rows = [
        _rowdict(row)
        for row in await conn.fetch(_BOOKED_OPENINGS_SQL, envelope["tenant_id"], plan_id)
    ]
    if (
        decode_jsonb(pointer, {}) != payload
        or len(rows) != payload["openings"]
        or openings_digest([r["ledger_event_digest"] for r in rows])
        != payload["ledger_event_digest"]
    ):
        raise ValueError("AUTOMATIC_COMPLETION_POINTER_MISMATCH")
    if existing := await _locked_closure(conn, str(rows[0]["id"])):
        return existing
    openings = []
    for row in rows:
        plan, booking = _plan_from_row(row), decode_jsonb(row["booking"], {})
        if isinstance(plan, dict) or plan.plan_digest != row["plan_digest"]:
            raise ValueError("AUTOMATIC_COMPLETION_PLAN_MISMATCH")
        if (
            booking.get("run_id") != str(row["id"])
            or booking.get("water_ledger_event_digest") != row["ledger_event_digest"]
            or booking.get("applied_depth_mm") != row["applied_depth_mm"]
            or booking.get("applied_volume_m3") != row["applied_volume_m3"]
        ):
            raise ValueError("AUTOMATIC_COMPLETION_POINTER_MISMATCH")
        openings.append((plan, booking))
    outcome, booking = build_automatic_run_evidence(
        openings, signed_openings=payload["signed_openings"], end_reason=payload["end_reason"]
    )
    return await _persist_irrigation_learning(conn, openings[0][0], booking, outcome, 5)


async def _close_automatic_delivery(conn, plan, booking):
    from api.irrigation_closed_loop_learning import build_automatic_delivery_evidence

    outcome = build_automatic_delivery_evidence(plan=plan, reconciliation=booking)
    return await _persist_irrigation_learning(conn, plan, booking, outcome, 5)


async def _persist_irrigation_learning(conn, plan, reconciliation, outcome, minimum_samples):
    from api.irrigation_closed_loop_learning import (
        build_irrigation_closed_loop_record,
        propose_governed_irrigation_learning,
    )

    truth = reconciliation["truth"]
    ledger_event = {
        **reconciliation,
        "status": "persisted",
        "reconciled": True,
        "tenant_id": plan.tenant_id,
        "decision_id": plan.decision_id,
        "authorization_digest": reconciliation["authorization_digest"],
        "execution_plan_digest": reconciliation["execution_plan_digest"],
    }
    closed = build_irrigation_closed_loop_record(
        tenant_id=plan.tenant_id,
        field_id=plan.field_id,
        season_id=plan.season_id,
        decision_id=plan.decision_id,
        authorization_id=plan.authorization_id,
        execution_plan_id=plan.execution_plan_id,
        decision_status="completed",
        approval_status="approved",
        execution_status="completed",
        as_applied_truth=truth,
        water_ledger_event=ledger_event,
        outcome_evidence=outcome,
    )
    if not closed.verified:
        raise ValueError("IRRIGATION_CLOSURE_BLOCKED:" + ",".join(closed.blocking_reasons))
    await conn.execute(
        """INSERT INTO irrigation_outcome_evidence
        (tenant_id,field_id,season_id,decision_id,execution_plan_id,measured_at,outcome_status,source_digests,payload,outcome_evidence_digest)
        VALUES (current_setting('app.current_tenant')::uuid,$1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9)
        ON CONFLICT (tenant_id,outcome_evidence_digest) DO NOTHING""",
        plan.field_id,
        plan.season_id,
        plan.decision_id,
        plan.execution_plan_id,
        _timestamp(outcome.measured_at),
        outcome.outcome_status,
        json.dumps(outcome.source_digests),
        json.dumps(outcome.to_dict(), default=str),
        outcome.outcome_evidence_digest,
    )
    closed_payload = closed.to_dict()
    await conn.execute(
        """INSERT INTO irrigation_closed_loop_records
        (tenant_id,field_id,season_id,decision_id,authorization_id,execution_plan_id,lifecycle_status,verified,water_ledger_reconciled,outcome_verified,learning_eligible,source_lineage,blocking_reasons,closed_loop_digest,payload)
        VALUES (current_setting('app.current_tenant')::uuid,$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12::jsonb,$13,$14::jsonb)
        ON CONFLICT (tenant_id,execution_plan_id) DO NOTHING""",
        plan.field_id,
        plan.season_id,
        plan.decision_id,
        plan.authorization_id,
        plan.execution_plan_id,
        closed.lifecycle_status,
        closed.verified,
        closed.water_ledger_reconciled,
        closed.outcome_verified,
        closed.learning_eligible,
        json.dumps(closed.source_lineage),
        json.dumps(closed.blocking_reasons),
        closed.closed_loop_digest,
        json.dumps(closed_payload, default=str),
    )
    # sample_count يعدّ حلقاتِ الحقل-الموسم نفسه (وحدةٌ واحدة لا عيّناتٌ مستقلّة)؛ الحدّ ≥ 1 (F5).
    minimum_samples = max(1, int(minimum_samples))
    sample_count = int(
        await conn.fetchval(
            "SELECT count(*) FROM irrigation_closed_loop_records WHERE field_id=$1 AND season_id=$2 AND learning_eligible",
            plan.field_id,
            plan.season_id,
        )
        or 0
    )
    proposal = propose_governed_irrigation_learning(
        closed_loop=closed,
        outcome_evidence=outcome,
        minimum_samples=minimum_samples,
        sample_count=sample_count,
    )
    await conn.execute(
        """INSERT INTO irrigation_learning_proposals
        (tenant_id,field_id,season_id,proposal_id,status,review_required,auto_adjust,proposed_parameter_changes,source_lineage,evidence_digest,proposal_digest)
        VALUES (current_setting('app.current_tenant')::uuid,$1,$2,$3,$4,TRUE,FALSE,$5::jsonb,$6::jsonb,$7,$8)
        ON CONFLICT (tenant_id,proposal_id) DO NOTHING""",
        plan.field_id,
        plan.season_id,
        proposal.proposal_id,
        proposal.status,
        json.dumps(proposal.proposed_parameter_changes),
        json.dumps(proposal.source_lineage),
        proposal.evidence_digest,
        proposal.proposal_digest,
    )
    event_id = await conn.fetchval(
        """SELECT emit_event($1::text,$2::text,$3::text,$4::uuid,$5::jsonb,$6::text,NULL::text,$7::uuid,now())""",
        "irrigation.closed_loop.completed",
        "irrigation_execution_plan",
        plan.execution_plan_id,
        UUID(plan.tenant_id),
        json.dumps(
            {"closed_loop": closed_payload, "learning_proposal": proposal.to_dict()}, default=str
        ),
        # ``source`` is the constrained enum, not a module name — see EventSource.
        EventSource.SYSTEM.value,
        None,
    )
    if event_id is None and plan.application_profile == PROFILE_FIXED_BLOCK_VALVE:
        raise RuntimeError("AUTOMATIC_CLOSURE_EVENT_REQUIRED")
    return {
        "status": "completed",
        "applied_depth_mm": float(reconciliation["applied_depth_mm"]),
        "applied_volume_quality": reconciliation.get("volume_quality"),
        "closed_loop": closed_payload,
        "learning_proposal": proposal.to_dict(),
        "event_id": str(event_id) if event_id else None,
    }


# ── Manual irrigation completion (IRRIGATION-EXECUTION-COMPLETED-HAS-NO-PRODUCER-01) ────────────
# The reconcile of a VERIFIED manual execution now emits ``irrigation.execution.completed`` with
# ``source='manual'``. Its consumer records what is actually known, separating the owner's three
# questions instead of collapsing them into one "success": was it executed as approved? did the
# outcome improve? how much is attributable? Only the first is answerable from this chain.
MANUAL_COMPLETION_REQUIRED = frozenset(
    {
        "execution_id",
        "execution_plan_id",
        "decision_id",
        "field_id",
        "season_id",
        "planned_depth_mm",
        "applied_depth_mm",
        "observed_at",
        "ledger_event_digest",
        "source_digests",
    }
)
MANUAL_DEVIATION_TOLERANCE = 0.15


class ManualOutcomeNotReady(Exception):  # noqa: N818 — transient by contract (NAK, not term)
    """The reconciliation the event points at is not visible yet (out-of-order / late delivery).
    Not a ValueError on purpose: the worker NAKs and retries instead of terminating the message."""


async def record_manual_execution_outcome(
    conn, *, tenant_id: str, event_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    missing = sorted(MANUAL_COMPLETION_REQUIRED - payload.keys())
    if missing:
        raise ValueError(f"MANUAL_COMPLETION_FIELDS_REQUIRED:{','.join(missing)}")
    reconciliation = await conn.fetchrow(
        """SELECT r.ledger_event_digest, r.applied_depth_mm,
                  (SELECT c.payload #> '{plan_recheck,violations}'
                     FROM irrigation_manual_execution_events c
                    WHERE c.tenant_id=r.tenant_id AND c.execution_id=r.execution_id
                      AND c.from_state='stopped' AND c.to_state='confirmed') AS plan_violations
             FROM irrigation_manual_ledger_reconciliations r
            WHERE r.execution_id=$1::uuid""",
        str(payload["execution_id"]),
    )
    if reconciliation is None:
        raise ManualOutcomeNotReady("MANUAL_RECONCILIATION_NOT_VISIBLE")
    if str(reconciliation["ledger_event_digest"]).strip() != str(payload["ledger_event_digest"]):
        raise ValueError("MANUAL_COMPLETION_DIGEST_MISMATCH")

    # The reconciled depth is authoritative; a payload that keeps the valid digest but carries
    # another applied depth is forged or corrupted, not a different measurement.
    applied = float(reconciliation["applied_depth_mm"])
    if abs(float(payload["applied_depth_mm"]) - applied) > 1e-6:
        raise ValueError("MANUAL_COMPLETION_APPLIED_DEPTH_MISMATCH")
    # The measurement happened when the producer observed it, not when this delivery arrived.
    measured_at = datetime.fromisoformat(str(payload["observed_at"]))
    if measured_at.tzinfo is None:
        raise ValueError("MANUAL_COMPLETION_OBSERVED_AT_NOT_TZ_AWARE")
    planned = float(payload["planned_depth_mm"])
    deviation = (applied - planned) / planned if planned > 0 else None
    within = deviation is not None and abs(deviation) <= MANUAL_DEVIATION_TOLERANCE
    # ADR-0046: real use is confirmed even when the approval no longer covered it, so the right
    # depth alone does not say the run was the approved one.
    violations = reconciliation.get("plan_violations") or []
    if isinstance(violations, str):
        violations = json.loads(violations)
    adherence = "yes" if within else "deviated_with_stated_reason"
    body = {
        "source": "manual",
        "execution_id": str(payload["execution_id"]),
        "planned_depth_mm": planned,
        "applied_depth_mm": applied,
        "deviation_pct": None if deviation is None else round(deviation, 4),
        "deviation_reason": payload.get("deviation_reason"),
        "questions": {
            "executed_as_approved": {
                "answer": "outside_the_approval" if violations else adherence,
                "basis": "verified manual as-applied vs the approved plan (±15%)",
                **({"plan_violations": violations} if violations else {}),
            },
            "outcome_improved": {
                "answer": "not_measured",
                "basis": "no post-irrigation observation is produced in this chain",
            },
            "attributable_effect": {
                "answer": "not_established",
                "basis": "no comparison (control/baseline) exists for this execution",
            },
        },
        "cost": {"status": "not_computed", "basis": "no tariff or metered energy in this chain"},
    }
    digest_input = {"event_id": event_id, "source_digests": payload["source_digests"], **body}
    digest = (
        __import__("hashlib")
        .sha256(
            json.dumps(digest_input, sort_keys=True, separators=(",", ":"), default=str).encode()
        )
        .hexdigest()
    )
    inserted = await conn.fetchval(
        """INSERT INTO irrigation_outcome_evidence (
               tenant_id, field_id, season_id, decision_id, execution_plan_id, measured_at,
               outcome_status, source_digests, payload, outcome_evidence_digest
           ) VALUES ($1::uuid,$2,$3,$4,$5,$9,'degraded',$6::jsonb,$7::jsonb,$8)
           ON CONFLICT (tenant_id, outcome_evidence_digest) DO NOTHING
           RETURNING id""",
        tenant_id,
        str(payload["field_id"]),
        str(payload["season_id"]),
        str(payload["decision_id"]),
        str(payload["execution_plan_id"]),
        json.dumps(payload["source_digests"], sort_keys=True),
        json.dumps(body, sort_keys=True),
        digest,
        measured_at,
    )
    # 'degraded', not 'verified': adherence is proven; outcome and attribution are not.
    return {
        "status": "recorded" if inserted is not None else "replay",
        "outcome_status": "degraded",
        "outcome_evidence_digest": digest,
        "executed_as_approved": body["questions"]["executed_as_approved"]["answer"],
    }


async def _caller_can_reconcile(conn, run_id: str) -> bool:
    """Evaluate the caller's v287 write scope using the current SQL statement snapshot."""
    # The runs table is tenant-scoped, but fields also have farm-scope RLS.
    # Reuse field visibility and v287's farm-less write restriction; do not
    # require the v287 functions when the migration/flag is not active.
    allowed = await conn.fetchval(
        "SELECT current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on' "
        "OR EXISTS (SELECT 1 FROM as_applied_irrigation_runs r "
        "JOIN fields f ON f.field_id = r.field_id AND f.tenant_id = r.tenant_id "
        "WHERE r.id = $1::uuid AND (current_setting('app.current_role', true) = 'owner' "
        "OR f.farm_id IS NOT NULL))",
        run_id,
    )
    return allowed is True


async def reconcile_irrigation_run_for_user(
    conn, *, run_id: str, expected_field_id: str | None = None
) -> dict[str, Any]:
    """Apply the authenticated caller's v287 write scope before and after the run lock."""
    return await reconcile_irrigation_run(
        conn, run_id=run_id, require_user_write_scope=True, expected_field_id=expected_field_id
    )


# ── The producer of automatic as-applied evidence (APPLIED-IRRIGATION-NEVER-MEASURED-01) ──────
#
# Measured on main: as_applied_irrigation_runs/receipts/observations were read by the reconcile
# above and written by nothing, so automatic irrigation never reached the ledger as measured
# water. This is their one writer for a governed fixed-block (valve) dispatch. It reads only
# evidence other owners already persisted, under the caller's tenant (RLS):
#   * device_commands_log (actuator-service): the OPEN and CLOSE commands of the dispatch and the
#     signed device ack (delivery_state 'device_acked', device_acked_at) that confirms each;
#   * device_telemetry of the field's registered water meters (iot_devices.type 'water_meter'):
#     totalizer readings (sensor WATER_METER_TOTAL_SENSOR) and flow (WATER_FLOW_RATE_SENSOR),
#     normalised by explicit unit tables (an unknown or ambiguous unit is refused, not stored).
# Every row is keyed so a replayed ack or reading inserts nothing (ON CONFLICT DO NOTHING on the
# v178 unique keys); the reconcile then books measured/derived water once, through the same
# book_verified_irrigation path the manual confirm uses. Nothing is dispatched from here.
WATER_METER_TOTAL_SENSOR = "water_meter_total"
WATER_FLOW_RATE_SENSOR = "water_flow_rate"
OPEN_COMMANDS = frozenset({"open", "open_valve", "on", "start", "start_irrigation", "irrigate"})
CLOSE_COMMANDS = frozenset({"close", "close_valve", "off", "stop", "stop_irrigation"})
# A command bound to a plan must be acknowledged within this margin of the plan's window.
COMMAND_WINDOW_TOLERANCE_MINUTES = 30

# The catalogue, not information_schema: a table the role cannot read is not a missing migration.
_V316_READY_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid ="
    " to_regclass('as_applied_irrigation_runs') AND attname = 'application_profile'"
    " AND NOT attisdropped)"
)
_UPSERT_AUTOMATIC_RUN_SQL = """
INSERT INTO as_applied_irrigation_runs (
    tenant_id, field_id, season_id, machine_id, controller_id, decision_id, authorization_id,
    execution_plan_id, plan_digest, planned_depth_mm, planned_volume_m3, planned_area_ha,
    irrigation_capability_digest, commissioning_certification_digest, decision_content_digest,
    planned_start_at, planned_end_at, application_profile, actuator_device_id
) VALUES (
    current_setting('app.current_tenant')::uuid, $1, $2, $3::uuid, $4::uuid, $5, $6, $7, $8,
    $9, $10, $11, $12, $13, $14, $15, $16, $17, $18
) ON CONFLICT DO NOTHING
RETURNING id
"""
# One opening of a sealed run (v335). ``to_jsonb(r)`` reads the column where a database may not
# have it yet: there every run is the whole plan.
_INSERT_RUN_OPENING_SQL = _UPSERT_AUTOMATIC_RUN_SQL.replace(
    "actuator_device_id\n)", "actuator_device_id, run_opening\n)"
).replace("$18\n)", "$18, $19\n)")
_V335_READY_SQL = _V316_READY_SQL.replace("application_profile", "run_opening")
_EXISTING_RUN_SQL = (
    "SELECT id, plan_digest, application_profile, actuator_device_id"
    " FROM as_applied_irrigation_runs r WHERE execution_plan_id = $1"
    " AND (to_jsonb(r) ->> 'run_opening')::int IS NOT DISTINCT FROM $2::int"
)
_COMMAND_SQL = (
    "SELECT log_id, device_id, command, payload, delivery_state, device_acked_at"
    " FROM device_commands_log WHERE command_id = $1"
)
_INSERT_RECEIPT_SQL = """
INSERT INTO as_applied_irrigation_receipts (
    tenant_id, run_id, controller_id, receipt_id, state, sequence_number, observed_at,
    controller_command_digest, payload_digest, receipt_digest
) VALUES (current_setting('app.current_tenant')::uuid, $1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8,
          $9)
ON CONFLICT DO NOTHING
RETURNING 1
"""
# A meter counts for a run only if it is DECLARED to measure that actuator's block:
# iot_devices.metadata ->> 'measures_actuator' = the actuator's device id (the binding is set
# when the meter is registered; no hydraulic-graph table links a meter to a valve today). A
# meter of the field that is not bound to the actuator never counts; two bound meters are two
# series, which the builder refuses as ambiguous instead of adding them.
METER_BINDING_KEY = "measures_actuator"
_METER_TELEMETRY_SQL = """
SELECT t.telemetry_id, t.device_id, t.sensor_type, t.value, t.unit, t.recorded_at
  FROM device_telemetry t
  JOIN iot_devices d ON d.device_id = t.device_id AND d.tenant_id = t.tenant_id
 WHERE d.field_id = $1 AND d.type = 'water_meter' AND t.sensor_type = ANY($2::text[])
   AND d.metadata ->> 'measures_actuator' = $5
   AND t.recorded_at >= $3 AND t.recorded_at <= $4
 ORDER BY t.recorded_at, t.telemetry_id
"""
_RECEIPT_OWNER_SQL = (
    "SELECT c.run_id::text FROM as_applied_irrigation_receipts c"
    " WHERE c.controller_id = $1::uuid AND c.receipt_id = $2"
)
# The confirmed (or, without a close, the planned) intervals of the actuator's OTHER runs: a
# meter bracket overlapping one of them would book that run's water as well.
_OTHER_RUN_INTERVALS_SQL = """
SELECT r.id, r.planned_start_at, r.planned_end_at,
       min(c.observed_at) FILTER (WHERE c.state = ANY($2::text[])) AS opened,
       max(c.observed_at) FILTER (WHERE c.state = ANY($3::text[])) AS closed
  FROM as_applied_irrigation_runs r
  JOIN as_applied_irrigation_runs me ON me.id = $1::uuid
  LEFT JOIN as_applied_irrigation_receipts c ON c.run_id = r.id AND c.tenant_id = r.tenant_id
 WHERE r.application_profile = 'fixed_block_valve' AND r.id <> me.id
   AND r.actuator_device_id = me.actuator_device_id
 GROUP BY r.id, r.planned_start_at, r.planned_end_at
"""


async def _other_run_intervals(conn, run_id: str) -> list[tuple[datetime, datetime]]:
    out = []
    for row in await conn.fetch(
        _OTHER_RUN_INTERVALS_SQL,
        run_id,
        sorted(START_RECEIPT_STATES),
        sorted(TERMINAL_RECEIPT_STATES),
    ):
        start = row["opened"] or row["planned_start_at"]
        # Without a confirmed close the valve was open at most the device's fail-safe maximum: a
        # plan window (two hours for the deficit bridge) is when it may open, not how long it was.
        end = row["closed"] or (
            start
            + min(
                row["planned_end_at"] - row["planned_start_at"],
                timedelta(seconds=ACTUATOR_MAX_OPEN_SECONDS),
            )
            if start is not None and row["planned_end_at"] and row["planned_start_at"]
            else None
        )
        if start is not None and end is not None:
            out.append((start, end))
    return out + await _actuator_command_intervals(conn, run_id)


# N3 (re-review of #2010): registered runs alone made the overlap check depend on the order in
# which runs were produced — the run reconciled first did not see a neighbour not yet registered
# and absorbed its water. The actuator's own acked commands are the order-free record of when
# its valve was open: every OPEN ack (of another plan, or of no plan: a manual or rule command)
# starts an interval that the next CLOSE ack ends, or its signed duration, or the device's
# fail-safe maximum. The run's own commands are skipped: its plan's, and of a sealed run only those
# of its own opening, because the plan's other openings are other water.
ACTUATOR_MAX_OPEN_SECONDS = 1800  # the firmware's VALVE_MAX_OPEN_MS fail-safe
_COMMAND_SCAN_MARGIN_MINUTES = 120
_ACTUATOR_COMMANDS_SQL = """
SELECT l.command, l.payload, l.device_acked_at
  FROM device_commands_log l
  JOIN as_applied_irrigation_runs me ON me.id = $1::uuid
 WHERE l.device_id = me.actuator_device_id AND l.delivery_state = 'device_acked'
   AND l.device_acked_at IS NOT NULL
   AND l.device_acked_at >= me.planned_start_at - make_interval(mins => $2)
   AND l.device_acked_at <= me.planned_end_at + make_interval(mins => $2)
 ORDER BY l.device_acked_at, l.log_id
"""


def command_open_intervals(
    commands: list[dict[str, Any]], *, own_plan_id: str, own_opening: int | None = None
) -> list[tuple[datetime, datetime]]:
    """Open intervals of an actuator from its acked commands, excluding one run's — pure."""
    out: list[tuple[datetime, datetime]] = []
    opened: datetime | None = None
    limit: datetime | None = None
    for cmd in commands:
        payload = decode_jsonb(cmd.get("payload"), {}) or {}
        if (
            isinstance(payload, dict)
            and payload.get("execution_plan_id") == own_plan_id
            and (own_opening is None or payload.get("run_opening") == own_opening)
        ):
            continue
        at, verb = cmd["device_acked_at"], _command_verb(cmd.get("command"))
        if opened is not None and at >= limit:  # it closed on its own timer before this
            out.append((opened, limit))
            opened = None
        if verb in OPEN_COMMANDS and opened is None:
            seconds = payload.get("duration_sec") if isinstance(payload, dict) else None
            ok = isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0
            opened = at
            limit = at + timedelta(
                seconds=min(float(seconds), ACTUATOR_MAX_OPEN_SECONDS)
                if ok
                else ACTUATOR_MAX_OPEN_SECONDS
            )
        elif verb in CLOSE_COMMANDS and opened is not None:
            out.append((opened, at))
            opened = None
    if opened is not None:
        out.append((opened, limit))
    return out


async def _actuator_command_intervals(conn, run_id: str) -> list[tuple[datetime, datetime]]:
    row = await conn.fetchrow(
        "SELECT execution_plan_id, (to_jsonb(r) ->> 'run_opening')::int AS run_opening"
        " FROM as_applied_irrigation_runs r WHERE id=$1::uuid",
        run_id,
    )
    if row is None:
        return []
    commands = await conn.fetch(_ACTUATOR_COMMANDS_SQL, run_id, _COMMAND_SCAN_MARGIN_MINUTES)
    return command_open_intervals(
        [dict(c) for c in commands],
        own_plan_id=str(row["execution_plan_id"]),
        own_opening=row["run_opening"],
    )


# What the hardware can deliver: the capability graph the run was authorized with. A blocked graph
# carries flow 0 for "unknown", so 0 is no limit on record.
_MAXIMUM_FLOW_SQL = """
SELECT maximum_flow_lps FROM canonical_irrigation_capability_graphs
 WHERE field_id = $1 AND season_id = $2 AND capability_digest = $3 AND maximum_flow_lps > 0
 ORDER BY created_at LIMIT 1
"""
# The other valves whose water this run's meter also measured. A meter row names one valve
# (metadata 'measures_actuator'), so two valves share a meter when it was bound to the other one
# before or after this run (its readings are in that valve's runs), or when the same physical meter
# is registered twice (another meter row reported the same totals at the same instants).
_SHARED_METER_ACTUATORS_SQL = """
WITH me AS (SELECT * FROM as_applied_irrigation_runs WHERE id = $1::uuid
), mine AS (
    SELECT DISTINCT split_part(source_message_id, '|', 2) AS meter
      FROM as_applied_irrigation_observations WHERE run_id = $1::uuid
), bound AS (
    SELECT d.metadata ->> 'measures_actuator' AS actuator FROM iot_devices d JOIN mine
        ON mine.meter = d.device_id
    UNION
    SELECT r.actuator_device_id FROM me JOIN as_applied_irrigation_runs r
        ON r.actuator_device_id <> me.actuator_device_id
       AND r.planned_start_at < me.planned_end_at + make_interval(mins => $2)
       AND r.planned_end_at > me.planned_start_at - make_interval(mins => $2)
     WHERE EXISTS (SELECT 1 FROM as_applied_irrigation_observations o JOIN mine
                      ON mine.meter = split_part(o.source_message_id, '|', 2)
                    WHERE o.run_id = r.id)
    UNION
    SELECT twin.metadata ->> 'measures_actuator' FROM mine
      JOIN device_telemetry t ON t.device_id = mine.meter AND t.sensor_type = $3
       AND t.recorded_at BETWEEN (SELECT min(observed_at) FROM as_applied_irrigation_observations
                                   WHERE run_id = $1::uuid)
                             AND (SELECT max(observed_at) FROM as_applied_irrigation_observations
                                   WHERE run_id = $1::uuid)
      JOIN iot_devices twin ON twin.type = 'water_meter' AND twin.device_id <> mine.meter
       AND twin.metadata ->> 'measures_actuator' IS NOT NULL
      JOIN device_telemetry s ON s.device_id = twin.device_id AND s.sensor_type = t.sensor_type
       AND s.recorded_at = t.recorded_at AND s.value = t.value
     GROUP BY twin.device_id, twin.metadata HAVING count(DISTINCT t.value) > 1
)
SELECT actuator FROM bound, me WHERE actuator IS NOT NULL AND actuator <> me.actuator_device_id
"""
_ACKED_COMMANDS_AROUND_SQL = """
SELECT l.command, l.payload, l.device_acked_at
  FROM device_commands_log l JOIN as_applied_irrigation_runs me ON me.id = $1::uuid
 WHERE l.device_id = $2 AND l.delivery_state = 'device_acked' AND l.device_acked_at IS NOT NULL
   AND l.device_acked_at BETWEEN me.planned_start_at - make_interval(mins => $3)
                             AND me.planned_end_at + make_interval(mins => $3)
 ORDER BY l.device_acked_at, l.log_id
"""
# A manual irrigation a person verified as measured ('reconciled' once it is in the ledger). It
# names the field and when the water ran, never a valve or a meter device: nothing on record can
# say whether it is this run's water or other water.
_MANUAL_INTERVALS_SQL = """
SELECT started_at, stopped_at FROM irrigation_manual_executions
 WHERE field_id = $1 AND state IN ('verified', 'reconciled')
   AND started_at < $3 AND stopped_at > $2
"""


async def manual_irrigation_overlaps(conn, field_id: str, truth: Any) -> bool:
    """Whether a verified manual irrigation of the field ran while this truth's valve was open."""
    start = _timestamp((truth or {}).get("actual_start_at"))
    end = _timestamp((truth or {}).get("actual_end_at"))
    if start is None or end is None:
        return False
    return bool(await conn.fetch(_MANUAL_INTERVALS_SQL, field_id, start, end))


_RUN_OPEN_RECEIPT_SQL = """
SELECT substr(receipt_id, length('cmd:') + 1) FROM as_applied_irrigation_receipts
 WHERE run_id = $1::uuid AND state = ANY($2::text[]) AND receipt_id LIKE 'cmd:%'
 ORDER BY observed_at, sequence_number LIMIT 1
"""
# When it went on the wire (an acked command always has it). Not queued_at or sent_at, which is the
# row's own insertion: a command waiting in a queue moves no water while it waits.
_COMMAND_SENT_SQL = "SELECT published_at FROM device_commands_log WHERE command_id = $1"


async def _run_circumstances(conn, *, run_id: str, plan) -> dict[str, Any]:
    """What else is on record about the time this valve was open: the builder's named holds."""
    from api.irrigation_automatic_reservation import opened_without_a_recorded_source

    # Read from the run's own OPEN, so every reconcile of the run (not only the producer's) knows
    # when the valve could first have opened and whether flow x time may measure it.
    open_id = await conn.fetchval(_RUN_OPEN_RECEIPT_SQL, run_id, sorted(START_RECEIPT_STATES))
    ending = await closing_command(conn, open_id) if open_id else {}
    maximum = await conn.fetchval(
        _MAXIMUM_FLOW_SQL, plan.field_id, plan.season_id, plan.irrigation_capability_digest
    )
    shared: list[tuple[datetime, datetime]] = []
    for row in await conn.fetch(
        _SHARED_METER_ACTUATORS_SQL, run_id, _COMMAND_SCAN_MARGIN_MINUTES, WATER_METER_TOTAL_SENSOR
    ):
        commands = await conn.fetch(
            _ACKED_COMMANDS_AROUND_SQL, run_id, row["actuator"], _COMMAND_SCAN_MARGIN_MINUTES
        )
        shared += command_open_intervals([dict(c) for c in commands], own_plan_id="")
    margin = timedelta(minutes=_COMMAND_SCAN_MARGIN_MINUTES)
    manual = await conn.fetch(
        _MANUAL_INTERVALS_SQL,
        plan.field_id,
        _timestamp(plan.planned_start_at) - margin,
        _timestamp(plan.planned_end_at) + margin,
    )
    return {
        "other_run_intervals": await _other_run_intervals(conn, run_id),
        "maximum_flow_lps": None if maximum is None else float(maximum),
        "open_sent_at": await conn.fetchval(_COMMAND_SENT_SQL, open_id) if open_id else None,
        "flow_time_excluded": ending.get("flow_excluded"),
        "shared_meter_intervals": shared,
        "manual_intervals": [(m["started_at"], m["stopped_at"]) for m in manual],
        "water_source_unrecorded": await opened_without_a_recorded_source(conn, plan=plan),
    }


_INSERT_OBSERVATION_SQL = """
INSERT INTO as_applied_irrigation_observations (
    tenant_id, run_id, controller_id, observation_type, sequence_number, observed_at, value, unit,
    source_message_id, payload_digest, observation_digest
) VALUES (current_setting('app.current_tenant')::uuid, $1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8,
          $9, $10)
ON CONFLICT DO NOTHING
RETURNING 1
"""


def _sha(payload: Any) -> str:
    import hashlib

    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def actuator_controller_uuid(tenant_id: str, device_id: str) -> str:
    """The stable controller UUID of a valve actuator (its device id is text, the column a UUID)."""
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, f"sahool:actuator:{tenant_id}:{device_id}"))


def _sequence(source_id: int, evidence_key: str, code: int) -> int:
    """A per-controller unique, replay-stable sequence: source row id, run salt, evidence kind.

    v178 keys receipts and observations UNIQUE per (controller, sequence). One meter reading can
    bound two consecutive runs (the end of one, the start of the next), so the run is salted in.
    """
    salt = int(_sha(evidence_key)[:6], 16)  # 24 bits
    return (int(source_id) << 28) | (salt << 4) | (code & 0xF)


def _command_verb(command: Any) -> str:
    return str(command or "").strip().lower()


# decision-service allows one execution request per plan (migrations 003/004/005), so the CLOSE of a
# dispatched OPEN is always another plan's command, a manual one or a rule's: it can never name the
# OPEN's plan. What ends the run is physical: the first CLOSE this actuator's device acknowledged
# after it acknowledged the OPEN, sent after that OPEN was, with no other OPEN that may have run in
# between, and soon enough that the device's fail-safe maximum still explains the gap.
_CLOSING_COMMAND_SQL = """
WITH o AS (
    SELECT tenant_id, log_id, device_id, device_acked_at, payload,
           COALESCE(published_at, queued_at, sent_at) AS sent
      FROM device_commands_log
     WHERE command_id = $1 AND delivery_state = 'device_acked' AND device_acked_at IS NOT NULL
), c AS (
    SELECT o.*, x.command_id AS close_id, x.log_id AS close_log, x.device_acked_at AS closed_at
      FROM o JOIN device_commands_log x ON x.tenant_id = o.tenant_id AND x.device_id = o.device_id
     WHERE x.delivery_state = 'device_acked' AND x.command_id IS NOT NULL
       AND lower(btrim(x.command)) = ANY($3::text[])
       AND x.device_acked_at > o.device_acked_at
       AND x.device_acked_at <= o.device_acked_at + make_interval(secs => $4)
       AND COALESCE(x.queued_at, x.sent_at) >= o.sent
     ORDER BY x.device_acked_at, x.log_id LIMIT 1
)
SELECT c.close_id, c.closed_at, c.device_acked_at AS opened_at, c.payload AS open_payload,
       EXISTS (
           SELECT 1 FROM device_commands_log b
            WHERE b.tenant_id = c.tenant_id AND b.device_id = c.device_id AND b.log_id <> c.log_id
              AND lower(btrim(b.command)) = ANY($2::text[])
              AND COALESCE(b.delivery_state, 'untracked')
                  NOT IN ('publish_failed', 'simulated', 'device_rejected')
              AND NOT (b.delivery_state IS NULL AND b.status = ANY($5::text[]))
              AND COALESCE(b.device_acked_at, b.published_at, b.queued_at, b.sent_at)
                  BETWEEN c.device_acked_at AND c.closed_at
       ) AS opened_again,
       u.state AS other_close_state, u.may_have_acted_at
  FROM c LEFT JOIN LATERAL (
       SELECT COALESCE(b.delivery_state, 'untracked') AS state,
              GREATEST(c.device_acked_at, COALESCE(b.published_at, b.queued_at, b.sent_at))
                  AS may_have_acted_at
         FROM device_commands_log b
        WHERE b.tenant_id = c.tenant_id AND b.device_id = c.device_id AND b.log_id <> c.close_log
          AND lower(btrim(b.command)) = ANY($3::text[])
          AND COALESCE(b.published_at, b.queued_at, b.sent_at) < c.closed_at
          AND CASE COALESCE(b.delivery_state, 'untracked')
              WHEN 'device_acked' THEN b.device_acked_at > c.device_acked_at
              WHEN 'untracked' THEN b.status <> ALL($5::text[])
                   AND b.sent_at >= c.device_acked_at - make_interval(mins => $6)
              WHEN 'queued' THEN b.ack_deadline >= c.device_acked_at
              WHEN 'published' THEN b.ack_deadline >= c.device_acked_at
              WHEN 'expired' THEN b.ack_deadline >= c.device_acked_at
              ELSE FALSE END
        ORDER BY 2, b.log_id LIMIT 1
  ) u ON TRUE
"""
# Statuses of a command that was never sent (delivery_state NULL: written before v238 or outside
# the tracked path). Any other untracked command may have reached the device.
_NEVER_SENT_STATUSES = ["failed", "rejected", "blocked", "close_asked_again"]
CLOSE_SEARCH_MARGIN_MINUTES = 30
# The device closes itself when the OPEN's duration elapses. Past it by more than this share, the
# acked interval is longer than the water ran: a meter still measures it, mean flow x time does not.
# The same share is what another CLOSE may shorten the run by before its end counts as uncertain.
DEVICE_TIMER_OVERSHOOT_FRACTION = 0.05


def _open_limit_seconds(payload: Any) -> float:
    """How long the device lets this OPEN run: its duration, or the fail-safe maximum."""
    decoded = decode_jsonb(payload, {}) or {}
    seconds = decoded.get("duration_sec") if isinstance(decoded, dict) else None
    ok = isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0
    return min(float(seconds), ACTUATOR_MAX_OPEN_SECONDS) if ok else ACTUATOR_MAX_OPEN_SECONDS


async def closing_command(conn, open_command_id: str) -> dict[str, Any]:
    """The acked CLOSE that ended this acked OPEN, or why none does. Caller holds the tenant.

    ``command_id`` is None with a ``reason`` when there is no such CLOSE. ``flow_excluded`` names
    why flow x time may not measure the interval even though its ends are device-confirmed: the
    device's own timer ended it, or another CLOSE may have acted inside it (sent before the OPEN
    but confirmed after it, never confirmed, or never tracked).
    """
    row = await conn.fetchrow(
        _CLOSING_COMMAND_SQL,
        open_command_id,
        sorted(OPEN_COMMANDS),
        sorted(CLOSE_COMMANDS),
        float(ACTUATOR_MAX_OPEN_SECONDS + CLOSE_SEARCH_MARGIN_MINUTES * 60),
        _NEVER_SENT_STATUSES,
        CLOSE_SEARCH_MARGIN_MINUTES,
    )
    if row is None:
        return {"command_id": None, "reason": "NO_DEVICE_CONFIRMED_CLOSE"}
    if row["opened_again"]:
        return {"command_id": None, "reason": "ANOTHER_OPEN_BEFORE_CLOSE"}
    elapsed = (row["closed_at"] - row["opened_at"]).total_seconds()
    limit = _open_limit_seconds(row["open_payload"])
    flow_excluded = None
    if elapsed > limit * (1.0 + DEVICE_TIMER_OVERSHOOT_FRACTION):
        flow_excluded = RUN_LENGTH_UNCERTAIN[0]
    elif row["other_close_state"] is not None:
        # Repeating a CLOSE seconds before its first ack moves the end by less than the margin
        # already allowed above; anything earlier makes the length of the run unknown.
        uncertain = (row["closed_at"] - row["may_have_acted_at"]).total_seconds()
        if uncertain > elapsed * DEVICE_TIMER_OVERSHOOT_FRACTION:
            flow_excluded = RUN_LENGTH_UNCERTAIN[
                1 if row["other_close_state"] == "device_acked" else 2
            ]
    return {
        "command_id": str(row["close_id"]),
        "at": row["closed_at"],
        "flow_excluded": flow_excluded,
    }


async def _record_command_receipt(
    conn,
    *,
    run_id: str,
    plan,
    device_id: str,
    command_id: str,
    expect: frozenset,
    state: str,
    ends_run: bool = False,
) -> dict[str, Any]:
    """Record one command's device ack as a receipt of this run.

    ``ends_run``: ``closing_command`` found this CLOSE to be the physical end of the run's
    confirmed OPEN. That binds it instead of a plan id it cannot carry, and bounds it in time.
    """
    row = await conn.fetchrow(_COMMAND_SQL, command_id)
    if row is None:
        return {"confirmed": False, "reason": "COMMAND_NOT_FOUND"}
    if str(row["device_id"]) != device_id:
        return {"confirmed": False, "reason": "COMMAND_DEVICE_MISMATCH"}
    if _command_verb(row["command"]) not in expect:
        return {"confirmed": False, "reason": "COMMAND_KIND_MISMATCH"}
    if row["delivery_state"] != "device_acked" or row["device_acked_at"] is None:
        # Published or simulated is not executed: only a signed device ack confirms the edge.
        return {"confirmed": False, "reason": f"NOT_DEVICE_ACKED:{row['delivery_state']}"}
    payload = decode_jsonb(row["payload"], {}) or {}
    if not ends_run and (
        not isinstance(payload, dict) or payload.get("execution_plan_id") != plan.execution_plan_id
    ):
        # The dispatch must name the plan it executes; a command of another (or no) plan does
        # not bound this run's interval.
        return {"confirmed": False, "reason": "COMMAND_NOT_BOUND_TO_PLAN"}
    if not ends_run and payload.get("run_opening") != plan.run_opening:
        return {"confirmed": False, "reason": "COMMAND_IS_ANOTHER_OPENING"}
    acked_at = row["device_acked_at"]
    margin = timedelta(minutes=COMMAND_WINDOW_TOLERANCE_MINUTES)
    if not ends_run and not (
        _timestamp(plan.planned_start_at) - margin
        <= acked_at
        <= _timestamp(plan.planned_end_at) + margin
    ):
        return {"confirmed": False, "reason": "COMMAND_OUTSIDE_PLAN_WINDOW"}
    command_digest = _sha({"command_id": command_id, "device_id": device_id, "cmd": row["command"]})
    payload_digest = _sha(
        {"log_id": row["log_id"], "payload": decode_jsonb(row["payload"], {}), "acked": acked_at}
    )
    receipt = build_execution_receipt(
        tenant_id=plan.tenant_id,
        field_id=plan.field_id,
        machine_id=plan.machine_id,
        controller_id=plan.controller_id,
        execution_plan_id=plan.execution_plan_id,
        # Keyed by the command alone: one command confirms one run of this actuator, ever.
        receipt_id=f"cmd:{command_id}",
        state=state,
        sequence_number=_sequence(row["log_id"], plan.evidence_key, 0 if state == "running" else 1),
        observed_at=acked_at,
        controller_command_digest=command_digest,
        payload_digest=payload_digest,
    )
    inserted = await conn.fetchval(
        _INSERT_RECEIPT_SQL,
        run_id,
        plan.controller_id,
        receipt.receipt_id,
        receipt.state,
        receipt.sequence_number,
        _timestamp(receipt.observed_at),
        receipt.controller_command_digest,
        receipt.payload_digest,
        receipt.receipt_digest,
    )
    if inserted is None:
        owner = await conn.fetchval(_RECEIPT_OWNER_SQL, plan.controller_id, receipt.receipt_id)
        if owner is not None and owner != run_id:
            return {"confirmed": False, "reason": "COMMAND_ALREADY_USED_BY_ANOTHER_RUN"}
    return {"confirmed": True, "at": acked_at, "inserted": inserted is not None}


def _normalise_reading(row: Any) -> tuple[str, float, str] | str:
    """``(observation_type, value, unit)`` of a telemetry row, or the refusal reason."""
    try:
        if row["sensor_type"] == WATER_METER_TOTAL_SENSOR:
            return (
                METER_OBSERVATION_TYPE,
                meter_volume_to_m3(float(row["value"]), row["unit"]),
                "m3",
            )
        return "flow", flow_rate_to_lps(float(row["value"]), row["unit"]), "lps"
    except ValueError as exc:
        return str(exc)


async def _record_meter_observations(
    conn,
    *,
    run_id: str,
    plan,
    start: datetime,
    end: datetime,
    actuator_device_id: str,
) -> dict[str, Any]:
    around = timedelta(minutes=METER_BRACKET_TOLERANCE_MINUTES)
    rows = await conn.fetch(
        _METER_TELEMETRY_SQL,
        plan.field_id,
        [WATER_METER_TOTAL_SENSOR, WATER_FLOW_RATE_SENSOR],
        start - around,
        end + around,
        actuator_device_id,
    )
    refused: list[str] = []
    inserted = 0
    seen: set[str] = set()
    for row in rows:
        normalised = _normalise_reading(row)
        if isinstance(normalised, str):
            refused.append(f"{row['device_id']}@{row['recorded_at'].isoformat()}:{normalised}")
            continue
        kind, value, unit = normalised
        if kind == "flow" and not start <= row["recorded_at"] <= end:
            continue  # flow outside the confirmed interval says nothing about this run
        # The reading's identity is what the device said and when, not the row it landed in: a
        # reading posted twice is one reading. A different value at the same instant is kept as
        # a separate (conflicting) reading so the builder can name the conflict.
        source = (
            f"{plan.evidence_key}|{row['device_id']}|{row['sensor_type']}|"
            f"{row['recorded_at'].isoformat()}|{value!r}"
        )
        if source in seen:
            continue
        seen.add(source)
        observation = build_as_applied_observation(
            tenant_id=plan.tenant_id,
            field_id=plan.field_id,
            machine_id=plan.machine_id,
            controller_id=plan.controller_id,
            execution_plan_id=plan.execution_plan_id,
            observation_type=kind,
            sequence_number=_sequence(
                row["telemetry_id"], plan.evidence_key, 2 if kind == "flow" else 3
            ),
            observed_at=row["recorded_at"],
            value=value,
            unit=unit,
            source_message_id=source,
            payload_digest=_sha(
                {
                    "device_id": row["device_id"],
                    "sensor_type": row["sensor_type"],
                    "raw_value": str(row["value"]),
                    "raw_unit": row["unit"],
                    "recorded_at": row["recorded_at"],
                }
            ),
        )
        stored = await conn.fetchval(
            _INSERT_OBSERVATION_SQL,
            run_id,
            plan.controller_id,
            observation.observation_type,
            observation.sequence_number,
            _timestamp(observation.observed_at),
            observation.value,
            observation.unit,
            observation.source_message_id,
            observation.payload_digest,
            observation.observation_digest,
        )
        inserted += 1 if stored is not None else 0
    return {"observations_inserted": inserted, "readings_refused": refused}


async def record_automatic_irrigation_as_applied(
    conn,
    *,
    plan,
    actuator_device_id: str,
    open_command_id: str,
    close_command_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Produce the as-applied evidence of one automatic valve run, then reconcile it. Idempotent.

    ``plan`` is the authorized plan (``build_authorized_irrigation_plan``) of the dispatch; its
    digests come from the caller's authorization, never from here. Call it again when a late
    ack or reading arrives: new evidence is appended, replays insert nothing, and the water is
    booked once — a provisional run books nothing, so the first measurement is the only booking.
    Returns the producer's account and the reconcile result (volume_quality, booking).
    """
    if not await conn.fetchval(_V316_READY_SQL):
        return {"status": "blocked", "reason": "AS_APPLIED_PRODUCER_MIGRATION_V316_REQUIRED"}
    tenant = await conn.fetchval("SELECT current_setting('app.current_tenant', true)")
    if not tenant or str(tenant) != str(plan.tenant_id):
        return {"status": "blocked", "reason": "AS_APPLIED_TENANT_MISMATCH"}
    if plan.application_profile != PROFILE_FIXED_BLOCK_VALVE:
        return {"status": "blocked", "reason": "AS_APPLIED_PLAN_PROFILE_NOT_VALVE"}
    if plan.controller_id != actuator_controller_uuid(plan.tenant_id, actuator_device_id):
        return {"status": "blocked", "reason": "AS_APPLIED_CONTROLLER_NOT_ACTUATOR"}
    numbered = plan.run_opening is not None
    if numbered and not await conn.fetchval(_V335_READY_SQL):
        return {"status": "blocked", "reason": "AS_APPLIED_RUN_OPENING_MIGRATION_V335_REQUIRED"}
    run_id = await conn.fetchval(
        _INSERT_RUN_OPENING_SQL if numbered else _UPSERT_AUTOMATIC_RUN_SQL,
        plan.field_id,
        plan.season_id,
        plan.machine_id,
        plan.controller_id,
        plan.decision_id,
        plan.authorization_id,
        plan.execution_plan_id,
        plan.plan_digest,
        plan.planned_depth_mm,
        plan.planned_volume_m3,
        plan.planned_area_ha,
        plan.irrigation_capability_digest,
        plan.commissioning_certification_digest,
        plan.decision_content_digest,
        _timestamp(plan.planned_start_at),
        _timestamp(plan.planned_end_at),
        PROFILE_FIXED_BLOCK_VALVE,
        actuator_device_id,
        *([plan.run_opening] if numbered else []),
    )
    if run_id is None:
        existing = await conn.fetchrow(_EXISTING_RUN_SQL, plan.execution_plan_id, plan.run_opening)
        if existing is None:
            return {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}
        if (
            str(existing["plan_digest"]).strip() != plan.plan_digest
            or existing["application_profile"] != PROFILE_FIXED_BLOCK_VALVE
            or existing["actuator_device_id"] != actuator_device_id
        ):
            return {"status": "blocked", "reason": "AS_APPLIED_RUN_PLAN_CONFLICT"}
        run_id = existing["id"]
    run_id = str(run_id)
    account: dict[str, Any] = {"run_id": run_id}
    opened = await _record_command_receipt(
        conn,
        run_id=run_id,
        plan=plan,
        device_id=actuator_device_id,
        command_id=open_command_id,
        expect=OPEN_COMMANDS,
        state="running",
    )
    account["open"] = {k: v for k, v in opened.items() if k != "at"}
    closed: dict[str, Any] = {"confirmed": False, "reason": "CLOSE_COMMAND_NOT_GIVEN"}
    flow_excluded: str | None = None
    if close_command_id:
        ending = await closing_command(conn, open_command_id) if opened.get("confirmed") else {}
        ends_run = ending.get("command_id") == close_command_id
        flow_excluded = ending.get("flow_excluded") if ends_run else None
        closed = await _record_command_receipt(
            conn,
            run_id=run_id,
            plan=plan,
            device_id=actuator_device_id,
            command_id=close_command_id,
            expect=CLOSE_COMMANDS,
            state="completed",
            ends_run=ends_run,
        )
    account["close"] = {k: v for k, v in closed.items() if k != "at"}
    if opened.get("confirmed") and closed.get("confirmed"):
        account.update(
            await _record_meter_observations(
                conn,
                run_id=run_id,
                plan=plan,
                start=opened["at"],
                end=closed["at"],
                actuator_device_id=actuator_device_id,
            )
        )
        if flow_excluded:
            account["flow_excluded"] = flow_excluded
    else:
        # No device-confirmed interval: telemetry cannot be attributed to this run. The firmware's
        # duration auto-close is broadcast on the local mesh only, so it never confirms the end.
        account["telemetry"] = "NOT_ATTRIBUTABLE_WITHOUT_CONFIRMED_INTERVAL"
    reconciliation = await reconcile_irrigation_run(conn, run_id=run_id, now=now)
    if reconciliation.get("idempotent_replay") and account.get("observations_inserted"):
        # Booked once already (e.g. derived): later evidence never books the water a second
        # time. Its truth is recorded (unbookable) and the difference is returned as a conflict
        # next to the booked figure, so reconciliation sees it instead of a silent overwrite.
        account["late_evidence_after_booking"] = await _record_late_evidence(
            conn, run_id=run_id, booked=reconciliation, now=now
        )
    result = {
        "status": reconciliation.get("status"),
        "volume_quality": reconciliation.get("volume_quality")
        or (reconciliation.get("truth") or {}).get("volume_quality"),
        "producer": account,
        "reconciliation": reconciliation,
    }
    if numbered:
        # The hold is for the whole run, and is settled once, when the run is over.
        from api.irrigation_automatic_reservation import settle_run_opening

        water = await settle_run_opening(conn, plan=plan)
        return result if water is None else {**result, "water_reservation": water}
    # ADR-0058: the record just written settles the water this dispatch reserved, in this
    # transaction. ``None`` (no reservation, none needed) leaves the answer as it was.
    from api.irrigation_automatic_reservation import settle_automatic_irrigation

    water = await settle_automatic_irrigation(
        conn,
        plan=plan,
        opened=bool(opened.get("confirmed")),
        reconciliation=reconciliation,
        volume_quality=result["volume_quality"],
        late_evidence=account.get("late_evidence_after_booking"),
    )
    return result if water is None else {**result, "water_reservation": water}


LATE_EVIDENCE_AFTER_BOOKING = "LATE_EVIDENCE_AFTER_BOOKING"


async def _record_late_evidence(
    conn, *, run_id: str, booked: dict[str, Any], now: datetime | None
) -> dict[str, Any]:
    """The truth the evidence gives now, stored unbookable, and its gap to what was booked."""
    import dataclasses

    plan = await _load_plan(conn, run_id)
    later = build_fixed_block_as_applied_truth(
        plan=plan,
        receipts=await _load_receipts(conn, run_id=run_id, plan=plan),
        observations=await _load_observations(conn, run_id=run_id, plan=plan),
        now=now or datetime.now(UTC),
        **await _run_circumstances(conn, run_id=run_id, plan=plan),
    )
    recorded = dataclasses.replace(
        later,
        status="blocked",
        verification_status="unverified",
        water_ledger_eligible=False,
        blocking_reasons=sorted({*later.blocking_reasons, LATE_EVIDENCE_AFTER_BOOKING}),
    )
    await _insert_truth(conn, run_id, recorded)
    booked_m3 = booked.get("applied_volume_m3")
    return {
        "status": "RECORDED_NOT_REBOOKED",
        "booked_volume_m3": booked_m3,
        "booked_quality": booked.get("volume_quality"),
        "later_volume_m3": later.actual_volume_m3,
        "later_quality": later.volume_quality,
        "later_refused": list(later.blocking_reasons),
        "difference_m3": (
            None
            if later.actual_volume_m3 is None or booked_m3 is None
            else later.actual_volume_m3 - float(booked_m3)
        ),
        "as_applied_digest": later.as_applied_digest,
    }


# ── The scheduled settlement of dispatched runs (ADR-0049, wiring) ──────────────────────────
#
# Measured on this branch's base: nothing called the producer above, so a device-confirmed automatic
# irrigation reached neither the as-applied tables nor the ledger. The platform scheduler now runs
# one sweep. Per tenant (ids from the jobs pool, everything else under the tenant's RLS), it takes
# the OPEN commands that decision dispatch sent and the device acknowledged, reads each plan from
# decision-service, which alone stores it, and calls the producer. There is no cursor and no queue:
# the work is what the durable rows say is unsettled, so a restart, a missed tick or a late ack is
# picked up by the next one. Water is booked once because every write is keyed (see the producer).
SETTLEMENT_TASK_NAME = "automatic_irrigation_settlement"
SETTLEMENT_LOOKBACK_DAYS = 7
_DISPATCH_TRIGGERED_BY = "decision_dispatch"  # actuator-service's marker for dispatched commands
_OWNER_UNAVAILABLE_STATUSES = frozenset({401, 403, 429, 502, 503, 504})

# One pass is bounded. The slowest it can take is SETTLEMENT_PASS_SECONDS plus one run.
SETTLEMENT_PASS_SECONDS = 60.0
SETTLEMENT_RUN_SECONDS = 15.0  # one run's own transaction; past it, it is rolled back and named
PLAN_STATE_SECONDS = 5.0  # one answer of decision-service
OWNER_DOWN_AFTER = 2  # consecutive unanswered reads; one bad plan alone is not an outage
SETTLEMENT_RUNS_PER_TENANT = 200


class _Pass:
    """What one pass over the tenants shares: its deadline, and whether decision-service answers."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + SETTLEMENT_PASS_SECONDS
        self.owner_failures = 0
        self.owner_down: str | None = None
        self.deferred = 0
        self.unsettled: dict[str, set[str]] = {}
        self.completion_attempts: dict[str, set[str]] = {}

    def over(self) -> bool:
        return time.monotonic() >= self.deadline


_PASS: ContextVar[_Pass | None] = ContextVar("automatic_irrigation_settlement_pass", default=None)
# Per tenant, when this process last tried each command still unsettled. New work goes first,
# then the longest untried, so refused runs take turns and never hold back a new one. Losing it
# (a restart) costs only the order: every run counts as new once.
_TRIED: dict[str, dict[str, int]] = {}
_COMPLETION_CURSOR: dict[str, str] = {}
_TRY_NUMBER = count(1)
_FIRST_TENANT = 0  # where the next pass starts, so no tenant is always last

# Unsettled: no reconciliation yet, or verified water that could not be booked ('persisted',
# however old), or a booked run whose bound meter delivered a reading after the booking, or whose
# field got a manual booking for the same time after it. Recent commands are read per registered
# device, which idx_devcmd_device (device_id, sent_at DESC) serves; older ones of a run whose water
# is still unbooked, by that run's device.
_UNSETTLED_DISPATCHES_SQL = """
WITH l AS (
    SELECT x.* FROM iot_devices d JOIN device_commands_log x
        ON x.device_id = d.device_id AND x.tenant_id = d.tenant_id
     WHERE x.sent_at >= $3::timestamptz - interval '1 day'
    UNION ALL
    SELECT x.* FROM irrigation_water_ledger_reconciliations p
      JOIN as_applied_irrigation_runs q ON q.tenant_id = p.tenant_id AND q.id = p.run_id
      JOIN device_commands_log x
        ON x.tenant_id = q.tenant_id AND x.device_id = q.actuator_device_id
       AND x.payload ->> 'execution_plan_id' = q.execution_plan_id
       AND x.payload ->> 'run_opening' IS NOT DISTINCT FROM to_jsonb(q) ->> 'run_opening'
     WHERE p.status = 'persisted' AND x.sent_at < $3::timestamptz - interval '1 day'
)
SELECT l.command_id, l.device_id, l.device_acked_at,
       l.payload ->> 'execution_plan_id' AS execution_plan_id, l.payload ->> 'field_id' AS field_id,
       l.payload ->> 'run_opening' AS run_opening, r.id::text AS run_id
  FROM l
  LEFT JOIN as_applied_irrigation_runs r
    ON r.tenant_id = l.tenant_id AND r.execution_plan_id = l.payload ->> 'execution_plan_id'
   AND to_jsonb(r) ->> 'run_opening' IS NOT DISTINCT FROM l.payload ->> 'run_opening'
  LEFT JOIN irrigation_water_ledger_reconciliations w
    ON w.tenant_id = r.tenant_id AND w.run_id = r.id
 WHERE l.triggered_by = $1 AND l.delivery_state = 'device_acked'
   AND l.device_acked_at IS NOT NULL AND l.command_id IS NOT NULL
   AND lower(btrim(l.command)) = ANY($2::text[])
   AND (w.status = 'persisted' OR (l.device_acked_at >= $3 AND (w.run_id IS NULL OR EXISTS (
        SELECT 1 FROM irrigation_manual_ledger_reconciliations b JOIN irrigation_manual_executions m
          ON m.tenant_id = b.tenant_id AND m.execution_id = b.execution_id
         WHERE b.tenant_id = r.tenant_id AND b.field_id = r.field_id
           AND b.reconciled_at > w.created_at
           AND m.started_at < (w.payload #>> '{truth,actual_end_at}')::timestamptz
           AND m.stopped_at > (w.payload #>> '{truth,actual_start_at}')::timestamptz) OR EXISTS (
        SELECT 1 FROM iot_devices d JOIN device_telemetry t
          ON t.tenant_id = d.tenant_id AND t.device_id = d.device_id
         WHERE d.tenant_id = l.tenant_id AND d.type = 'water_meter'
           AND d.metadata ->> 'measures_actuator' = l.device_id
           AND t.received_at > w.created_at
           AND t.recorded_at >= l.device_acked_at - make_interval(mins => $4)
           AND t.recorded_at <= l.device_acked_at + make_interval(secs => $5)))))
 ORDER BY l.device_acked_at, l.log_id
"""
_RUN_OPENED_BY_ANOTHER_SQL = """
SELECT EXISTS (SELECT 1 FROM as_applied_irrigation_receipts
                WHERE run_id = $1::uuid AND state = ANY($2::text[]) AND receipt_id <> $3)
"""
# The capability graph and commissioning certificate on record when the dispatch was authorized.
_CAPABILITY_AT_SQL = """
SELECT capability_digest, machine_id::text AS machine_id
  FROM canonical_irrigation_capability_graphs
 WHERE field_id = $1 AND season_id = $2 AND created_at <= $3
 ORDER BY created_at DESC, capability_id DESC LIMIT 1
"""
_CERTIFICATE_AT_SQL = """
SELECT certificate_digest FROM irrigation_commissioning_certificates_v2
 WHERE field_id = $1 AND capability_graph_digest = $2
   AND status IN ('pass', 'degraded', 'superseded')
   AND created_at <= $3 AND valid_until > $3
 ORDER BY commissioning_version DESC, created_at DESC LIMIT 1
"""


def _not_on_record_digest(evidence: str) -> str:
    """The digest of the statement that this evidence was not on record at authorization.

    v178 requires a digest and real water must still be booked. A constant, recomputable statement
    says "none was found"; it cannot be mistaken for a certificate's digest, and the sweep names it.
    """
    return _sha({"evidence": evidence, "status": "NOT_ON_RECORD_AT_AUTHORIZATION"})


CAPABILITY_NOT_ON_RECORD = _not_on_record_digest("irrigation_capability_graph")
COMMISSIONING_NOT_ON_RECORD = _not_on_record_digest("irrigation_commissioning_certificate")


class _Unsettleable(Exception):
    """A dispatched run that cannot be settled now; ``str()`` is the reason the sweep reports."""


def settlement_enabled() -> bool:
    return os.getenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _approved_depth_mm(constraints: Any) -> float:
    """The depth the plan approved: the tightest of its stated limits (never the command's)."""
    limits = []
    for key in ("max_irrigation_mm", "max_amount_mm"):
        value = constraints.get(key) if isinstance(constraints, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            limits.append(float(value))
    if not limits or min(limits) <= 0:
        raise _Unsettleable("PLAN_APPROVES_NO_DEPTH")
    return min(limits)


def _signed_opening(constraints: Any, *, opening: dict[str, Any]) -> dict[str, Any]:
    """One opening's equal share of what the sealed run approved (ADR-0060), never the command's."""
    terms = constraints if isinstance(constraints, dict) else {}

    def signed(key: str) -> float:
        value = terms.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _Unsettleable("PLAN_APPROVES_NO_VOLUME")
        if not math.isfinite(value) or value <= 0:
            raise _Unsettleable("PLAN_APPROVES_NO_VOLUME")
        return float(value)

    volume = signed("planned_volume_m3") / signed("opening_count")
    area = signed("irrigated_area_ha")
    return {
        "planned_volume_m3": volume,
        "planned_area_ha": area,
        "planned_depth_mm": volume / (area * 10.0),
        "run_opening": opening.get("run_opening"),
    }


def dispatched_plan_inputs(state: dict[str, Any], command: dict[str, Any]) -> dict[str, Any]:
    """What decision-service approved for this command, or why it is not this plan's — pure.

    Whether the plan has expired or its approval was withdrawn since is deliberately not asked: the
    device confirmed that the valve opened, so the water is booked either way.
    """
    operation = str(state.get("operation_type") or "").strip().lower()
    number = command.get("run_opening")
    if operation == automatic_run.OPERATION:
        if number is None:
            raise _Unsettleable("COMMAND_NAMES_NO_OPENING_OF_THE_RUN")
        openings = (state.get("automatic_run") or {}).get("openings") or []
        request = next((o for o in openings if str(o.get("run_opening")) == str(number)), {})
        approved = _signed_opening(state.get("constraints"), opening=request)
    elif operation != "irrigation":
        raise _Unsettleable("PLAN_IS_NOT_IRRIGATION")
    elif number is not None:
        raise _Unsettleable("PLAN_IS_NOT_AN_AUTOMATIC_RUN")
    else:
        request, approved = state.get("execution_request") or {}, None
    if not state.get("dispatch_authorization_id") or not request:
        raise _Unsettleable("PLAN_HAS_NO_AUTHORIZED_DISPATCH")
    # The actuator names a command by the request's idempotency key, or by the request itself.
    raw = request.get("command_payload")
    raw = raw if isinstance(raw, dict) else {}
    inner = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
    wire_id = (
        inner.get("idempotency_key")
        or raw.get("idempotency_key")
        or request["execution_request_id"]
    )
    if str(wire_id) != str(command["command_id"]) or str(
        request.get("target_id") or ""
    ).strip() != str(command["device_id"]):
        raise _Unsettleable("COMMAND_IS_NOT_THE_PLANS_DISPATCH")
    field_id = state.get("field_id")
    if not field_id or (command.get("field_id") or field_id) != field_id:
        raise _Unsettleable("DECISION_FIELD_UNKNOWN_OR_DIFFERENT")
    if not state.get("season_id"):
        raise _Unsettleable("DECISION_SEASON_UNKNOWN")
    if not state.get("planned_start") or not state.get("planned_end"):
        raise _Unsettleable("PLAN_WINDOW_UNKNOWN")
    if any(str(zone) != field_id for zone in state.get("target_zone_ids") or []):
        raise _Unsettleable("PLAN_ZONE_AREA_UNKNOWN")  # only a whole field has a recorded area
    digest = state.get("decision_value_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        raise _Unsettleable("PLAN_DECISION_VERSION_UNKNOWN")
    return {
        "field_id": field_id,
        "season_id": str(state["season_id"]),
        "decision_id": str(state["decision_id"]),
        "authorization_id": str(state["dispatch_authorization_id"]),
        "execution_plan_id": str(state["execution_plan_id"]),
        "planned_start_at": state["planned_start"],
        "planned_end_at": state["planned_end"],
        **(approved or {"planned_depth_mm": _approved_depth_mm(state.get("constraints"))}),
        "decision_content_digest": digest,
        "authorized_at": _timestamp(state["authorized_at"]),
    }


async def _authorized_valve_plan(conn, *, tenant_id: str, device_id: str, inputs: dict[str, Any]):
    """The authorized plan of a dispatched valve run, completed from this tenant's own records."""
    plan = dict(inputs)
    if "planned_area_ha" not in plan:
        area = await conn.fetchval(
            "SELECT area_ha FROM fields WHERE field_id = $1", inputs["field_id"]
        )
        if area is None or float(area) <= 0:
            raise _Unsettleable("FIELD_AREA_UNKNOWN")
        plan["planned_area_ha"] = float(area)
        plan["planned_volume_m3"] = inputs["planned_depth_mm"] * float(area) * 10.0
    controller_id = actuator_controller_uuid(tenant_id, device_id)
    authorized_at = plan.pop("authorized_at")
    graph = await conn.fetchrow(
        _CAPABILITY_AT_SQL, inputs["field_id"], inputs["season_id"], authorized_at
    )
    certificate = graph and await conn.fetchval(
        _CERTIFICATE_AT_SQL,
        inputs["field_id"],
        str(graph["capability_digest"]).strip(),
        authorized_at,
    )
    return build_authorized_irrigation_plan(
        tenant_id=tenant_id,
        # A fixed block's valve is its own machine unless a capability graph names one.
        machine_id=graph["machine_id"] if graph else controller_id,
        controller_id=controller_id,
        irrigation_capability_digest=(
            str(graph["capability_digest"]).strip() if graph else CAPABILITY_NOT_ON_RECORD
        ),
        commissioning_certification_digest=(
            str(certificate).strip() if certificate else COMMISSIONING_NOT_ON_RECORD
        ),
        application_profile=PROFILE_FIXED_BLOCK_VALVE,
        **plan,
    )


async def _read_plan_state(plan_id: str, *, tenant_id: str) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.decision_service_client import get_execution_plan_state

    try:
        async with asyncio.timeout(PLAN_STATE_SECONDS):
            return await get_execution_plan_state(plan_id, tenant_id=tenant_id)
    except TimeoutError as exc:
        raise _Unsettleable("PLAN_STATE_UNAVAILABLE:504") from exc
    except HTTPException as exc:
        raise _Unsettleable(f"PLAN_STATE_UNAVAILABLE:{exc.status_code}") from exc


# Limitations of a booked truth a person should see beside the booking.
_SHOWN_WHEN_SETTLED = (
    METER_FLOW_CONFLICT_METER_WINS,
    HARDWARE_LIMIT_NOT_ON_RECORD,
    WATER_SOURCE_NOT_ON_RECORD,
)


def _settlement_outcome(command: dict[str, Any], result: dict[str, Any], *, waiting: str | None):
    """One command's line in the sweep's account — pure."""
    producer = result.get("producer") or {}
    reconciliation = result.get("reconciliation") or {}
    truth = reconciliation.get("truth") or {}
    reasons: list[str] = []
    if result.get("status") == "reconciled":
        outcome = "settled"
        reasons = [r for r in _SHOWN_WHEN_SETTLED if r in (truth.get("limitations") or [])]
    elif waiting:
        outcome, reasons = "waiting", [waiting]
    else:
        outcome = "unsettled"
        opened = producer.get("open") or {}
        closed = producer.get("close") or {}
        reasons = [
            *(r for r in (result.get("reason"), reconciliation.get("reason")) if r),
            *(e["reason"] for e in (opened, closed) if e.get("reason")),
            *(truth.get("blocking_reasons") or []),
            *(truth.get("limitations") or []),
            *(producer.get("readings_refused") or []),
            *(reconciliation.get("ledger_limitations") or []),
        ]
    if producer.get("flow_excluded"):
        reasons.append(producer["flow_excluded"])
    out = {
        "execution_plan_id": command["execution_plan_id"],
        "command_id": command["command_id"],
        "outcome": outcome,
        "reasons": list(dict.fromkeys(reasons)),
    }
    if outcome == "settled":
        out["volume_quality"] = result.get("volume_quality")
        out["applied_volume_m3"] = reconciliation.get("applied_volume_m3")
        out["replay"] = bool(reconciliation.get("idempotent_replay"))
        # Shown, never hidden: the water is booked in full, and the excess over the approval named.
        overrun = (truth.get("measurement") or {}).get("overrun_m3")
        if overrun:
            out["overrun_m3"] = overrun
        if producer.get("late_evidence_after_booking"):
            out["late_evidence"] = producer["late_evidence_after_booking"]
    if result.get("water_reservation"):
        out["water_reservation"] = result["water_reservation"]
    return out


async def settle_dispatched_command(
    user, command: dict[str, Any], *, state: dict[str, Any] | None, now: datetime
) -> dict[str, Any]:
    """Settle one dispatched OPEN in its own tenant transaction: all of its rows, or none."""
    from api.irrigation_automatic_reservation import note_approval_not_standing
    from api.platform_runtime import tenant_connection

    async with tenant_connection(user) as conn:
        if command["run_id"]:
            # The run's own row is the plan from now on: decision-service, the field's area and
            # the certificates may change later, and a changed digest must not refuse the run.
            plan = await _load_plan(conn, command["run_id"])
            if isinstance(plan, dict):
                raise _Unsettleable(plan["blocked"])
            # Its plan was checked against its own command when it was registered. Another command
            # naming the same plan would add its opening, and its water, to this run.
            if await conn.fetchval(
                _RUN_OPENED_BY_ANOTHER_SQL,
                command["run_id"],
                sorted(START_RECEIPT_STATES),
                f"cmd:{command['command_id']}",
            ):
                raise _Unsettleable("PLAN_ALREADY_RAN_WITH_ANOTHER_COMMAND")
        else:
            plan = await _authorized_valve_plan(
                conn,
                tenant_id=str(user.tenant_id),
                device_id=str(command["device_id"]),
                inputs=dispatched_plan_inputs(state or {}, command),
            )
        ending = await closing_command(conn, command["command_id"])
        close_id, waiting = ending.get("command_id"), None
        around = timedelta(minutes=METER_BRACKET_TOLERANCE_MINUTES)
        if close_id and now < ending["at"] + around:
            # The meter reading that ends the bracket may still be on its way. Settling now could
            # book flow x time first, and a booked run is never booked again. The run and its
            # OPEN are recorded meanwhile, so the next advice knows that water was applied.
            close_id, waiting = None, "METER_BRACKET_STILL_OPEN"
        elif not close_id and now < command["device_acked_at"] + timedelta(
            minutes=CLOSE_SEARCH_MARGIN_MINUTES, seconds=ACTUATOR_MAX_OPEN_SECONDS
        ):
            waiting = ending["reason"]
        result = await record_automatic_irrigation_as_applied(
            conn,
            plan=plan,
            actuator_device_id=str(command["device_id"]),
            open_command_id=str(command["command_id"]),
            close_command_id=close_id,
            now=now,
        )
        # After the settlement: the run's lock is always taken before the reservation's.
        await note_approval_not_standing(
            conn, plan=plan, state=state, water=result.get("water_reservation")
        )
        outcome = _settlement_outcome(command, result, waiting=waiting)
        if outcome["outcome"] == "settled" and await manual_irrigation_overlaps(
            conn, plan.field_id, result["reconciliation"].get("truth")
        ):
            # Booked first, then a person's booking for the same time was added to it.
            outcome["reasons"].append(MANUAL_BOOKING_OVERLAP)
        if not close_id and not waiting:
            outcome["reasons"].insert(0, ending["reason"])
        not_on_record = [
            name
            for name, digest, absent in (
                ("CAPABILITY_GRAPH", plan.irrigation_capability_digest, CAPABILITY_NOT_ON_RECORD),
                (
                    "COMMISSIONING_CERTIFICATE",
                    plan.commissioning_certification_digest,
                    COMMISSIONING_NOT_ON_RECORD,
                ),
            )
            if digest == absent
        ]
        if not_on_record:
            outcome["evidence_not_on_record"] = not_on_record
        return outcome


async def settle_tenant_dispatches(user, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Settle one tenant's unsettled dispatched OPENs; one failure never stops the next.

    At most ``SETTLEMENT_RUNS_PER_TENANT`` of them and never past the pass's deadline: never tried
    first (newest first), then the longest untried. The rest are left to the next pass, counted.
    No connection is held while decision-service is asked.
    """
    from api.irrigation_automatic_reservation import (
        sweep_held_water,
        water_held_by_unrecorded_run,
        water_still_held,
    )
    from api.platform_runtime import tenant_connection

    now = now or datetime.now(UTC)
    current = _PASS.get() or _Pass()
    # Give durable completions time even if the sweep consumes the remaining pass.
    # Keep the late call for water booked by this very sweep.
    if not current.over() and not current.owner_down:
        try:
            await _report_finished_runs(user, current=current, now=now, early=True)
        except Exception:  # noqa: BLE001 — a reporting failure must not prevent settlement
            _logger.exception("early sealed run reporting failed")
    async with tenant_connection(user) as conn:
        still_held = await sweep_held_water(conn, tenant_id=str(user.tenant_id))
        openings = await water_still_held(conn, tenant_id=str(user.tenant_id))
        rows = await conn.fetch(
            _UNSETTLED_DISPATCHES_SQL,
            _DISPATCH_TRIGGERED_BY,
            sorted(OPEN_COMMANDS),
            now - timedelta(days=SETTLEMENT_LOOKBACK_DAYS),
            METER_BRACKET_TOLERANCE_MINUTES,
            float(
                ACTUATOR_MAX_OPEN_SECONDS
                + (CLOSE_SEARCH_MARGIN_MINUTES + METER_BRACKET_TOLERANCE_MINUTES) * 60
            ),
        )
    found = {row["command_id"] for row in rows}
    rows = [*rows, *(row for row in still_held if row["command_id"] not in found)]
    asked = {row["execution_plan_id"] for row in rows}  # accounted for as runs, below
    # A sealed run's hold is settled apart from its openings, and may be ready in this same pass.
    openings = [r for r in openings if r["run_opening"] or r["execution_plan_id"] not in asked]
    tenant_id = str(user.tenant_id)
    current.unsettled[tenant_id] = {row["command_id"] for row in rows} | {
        row["authorization_id"] for row in openings
    }
    before = _TRIED.pop(tenant_id, {})
    tried = {key: at for key, at in before.items() if key in current.unsettled[tenant_id]}
    if rows or openings:
        _TRIED[tenant_id] = tried
    queue = sorted(
        rows, key=lambda r: (tried.get(r["command_id"], 0), -r["device_acked_at"].timestamp())
    )
    out: list[dict[str, Any]] = []
    for position, row in enumerate(queue):
        if position >= SETTLEMENT_RUNS_PER_TENANT or current.over():
            current.deferred += len(queue) - position
            break
        command = dict(row)
        try:
            state = None
            if not command["execution_plan_id"]:
                raise _Unsettleable("COMMAND_NAMES_NO_PLAN")
            if command["run_id"] is None:
                if current.owner_down:  # one outage costs the pass two timeouts, not one per run
                    out.append(_failed_outcome(command, current.owner_down))
                    continue  # it was not tried: it keeps its place in the queue
                state = await _plan_state_in_pass(
                    current, command["execution_plan_id"], tenant_id=tenant_id
                )
            async with asyncio.timeout(SETTLEMENT_RUN_SECONDS):
                item = await settle_dispatched_command(user, command, state=state, now=now)
            out.append(item)
        except _Unsettleable as exc:
            out.append(_failed_outcome(command, str(exc)))
        except Exception as exc:  # noqa: BLE001 — its transaction rolled back; the rest go on
            _logger.exception("automatic settlement failed for %s", command["command_id"])
            out.append(_failed_outcome(command, f"SETTLEMENT_ERROR:{type(exc).__name__}"))
        tried[command["command_id"]] = next(_TRY_NUMBER)
    unrecorded = [i for i in out if i["outcome"] == "unsettled" and "water_reservation" not in i]
    if unrecorded:  # their reservation stays held; say so beside the reason
        async with tenant_connection(user) as conn:
            for item in unrecorded:
                water = await water_held_by_unrecorded_run(
                    conn,
                    tenant_id=str(user.tenant_id),
                    execution_plan_id=item["execution_plan_id"],
                )
                if water:
                    item["water_reservation"] = water
    out += await _account_for_held_water(user, openings, current=current, tried=tried, now=now)
    await _report_finished_runs(user, current=current, now=now)
    return out


async def _account_for_held_water(
    user, openings: list[Any], *, current: _Pass, tried: dict[str, int], now: datetime
) -> list[dict[str, Any]]:
    """Return the water of commands that were never sent, and name every other one still held.

    A sealed run's water is settled here, once nothing more can open. decision-service is asked only
    about those runs and about openings actuator-service has no record of, the longest untried
    first, as long as the pass lasts and it answers.
    """
    from api.irrigation_automatic_reservation import (
        held_reason,
        return_unsent_water,
        settle_ended_run,
    )
    from api.platform_runtime import tenant_connection

    tenant_id = str(user.tenant_id)
    out: list[dict[str, Any]] = []
    for row in sorted(openings, key=lambda r: tried.get(r["authorization_id"], 0)):
        state: dict[str, Any] | str | None = None
        reasons: list[str] | None = None
        water: dict[str, Any] | None = None
        if row["delivery_state"] is None or row["run_opening"]:
            if current.over():
                current.deferred += 1
                continue
            try:
                if current.owner_down:
                    raise _Unsettleable(current.owner_down)
                tried[row["authorization_id"]] = next(_TRY_NUMBER)
                state = await _plan_state_in_pass(
                    current, row["execution_plan_id"], tenant_id=tenant_id
                )
                if state.get("automatic_run"):
                    async with (
                        asyncio.timeout(SETTLEMENT_RUN_SECONDS),
                        tenant_connection(user) as conn,
                    ):
                        water, reasons = await settle_ended_run(
                            conn, tenant_id=tenant_id, row=row, state=state, now=now
                        )
                elif await return_unsent_water(
                    user,
                    authorization_id=row["authorization_id"],
                    plan_id=row["execution_plan_id"],
                    state=state,
                    now=now,
                ):
                    continue
            except _Unsettleable as exc:
                state = str(exc)
            except Exception as exc:  # noqa: BLE001 — it stays held; the rest go on
                _logger.exception("held water of %s could not be decided", row["authorization_id"])
                state = f"SETTLEMENT_ERROR:{type(exc).__name__}"
        if reasons is None:
            reason = held_reason(row, state, now=now)
            reasons = [] if reason is None else [reason]
        if water and water.get("reservation_held"):
            reasons = [water["status"].upper()]
        if not reasons and not water:
            continue
        out.append(
            {
                "execution_plan_id": row["execution_plan_id"],
                "command_id": row["command_id"],
                "dispatch_authorization_id": row["authorization_id"],
                "field_id": row["field_id"],
                "held_since": row["held_since"].isoformat(),
                "outcome": "held" if reasons else "settled",
                "reasons": reasons,
                "water_reservation": water
                or {
                    "status": "held_opening_not_settled",
                    "aquifer_reservation_id": str(row["reservation_id"]),
                    "state": row["state"],
                    "reservation_held": True,
                    "flags": ["AQUIFER_SETTLEMENT_REQUIRED"],
                },
            }
        )
    return out


async def _plan_state_in_pass(current: _Pass, plan_id: str, *, tenant_id: str) -> dict[str, Any]:
    try:
        state = await _read_plan_state(plan_id, tenant_id=tenant_id)
    except _Unsettleable as exc:
        if int(str(exc).rsplit(":", 1)[-1]) in _OWNER_UNAVAILABLE_STATUSES:
            current.owner_failures += 1
            if current.owner_failures >= OWNER_DOWN_AFTER:
                current.owner_down = str(exc)
        else:
            current.owner_failures = 0  # it answered: this plan is refused, the service is up
        raise
    current.owner_failures = 0
    return state


def _failed_outcome(command: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "execution_plan_id": command["execution_plan_id"],
        "command_id": command["command_id"],
        "outcome": "unsettled",
        "reasons": [reason],
    }


# What the last pass of this process said about each command. A run can stay unsettled for days and
# the sweep runs every few minutes: each run is logged and put in the 50-entry automation ledger
# when its account changes, so it neither floods the log nor pushes the other jobs' runs out.
_REPORTED: dict[str, str] = {}


def _changed(command_id: str, account: Any, seen: dict[str, str]) -> bool:
    seen[command_id] = json.dumps(account, sort_keys=True, default=str)
    return _REPORTED.get(command_id) != seen[command_id]


async def run_settlement_sweep(jobs_pool, *, now: datetime | None = None) -> dict[str, int]:
    """One bounded pass over the tenants. Returns the count per outcome, logged when not all zero.

    ``deferred`` runs and ``tenants_deferred`` were not reached in time; the next pass starts with
    the first tenant this one did not reach.
    """
    global _FIRST_TENANT
    from core.automation_ledger import LEDGER
    from core.canonical_schemas import UserRole, UserSchema

    from api.scheduler import list_sweep_tenant_ids

    counts = {
        "settled": 0,
        "waiting": 0,
        "unsettled": 0,
        "held": 0,
        "deferred": 0,
        "tenants_failed": 0,
        "tenants_deferred": 0,
    }
    seen: dict[str, str] = {}
    news = False
    tenants = sorted(await list_sweep_tenant_ids(jobs_pool, sweep=SETTLEMENT_TASK_NAME))
    start = _FIRST_TENANT % len(tenants) if tenants else 0
    tenants = tenants[start:] + tenants[:start]
    _FIRST_TENANT = start + 1
    current = _Pass()
    rec = LEDGER.start_run(SETTLEMENT_TASK_NAME, 0)
    for position, tenant_id in enumerate(tenants):
        if current.over():
            counts["tenants_deferred"] = len(tenants) - position
            _FIRST_TENANT = start + position
            break
        user = UserSchema(
            user_id="system-scheduler",
            tenant_id=tenant_id,
            role=UserRole.OWNER,
            name_ar="نظام الجدولة",
        )
        token = _PASS.set(current)
        try:
            outcomes = await settle_tenant_dispatches(user, now=now)
        except Exception as exc:  # noqa: BLE001 — one tenant never stops the others
            counts["tenants_failed"] += 1
            rec.mark_tenant_errored(tenant_id, type(exc).__name__)
            news |= _changed(f"tenant:{tenant_id}", type(exc).__name__, seen)
            _logger.warning(
                "automatic settlement: tenant %s skipped: %s", tenant_id, type(exc).__name__
            )
            continue
        finally:
            _PASS.reset(token)
        rec.add_fields(len(outcomes))
        for item in outcomes:
            outcome = item["outcome"]
            counts[outcome] += 1
            if outcome in ("unsettled", "held"):
                rec.mark_errored(item["execution_plan_id"], "; ".join(item["reasons"]))
            elif outcome == "waiting":
                rec.mark_skipped()
            else:
                rec.mark_evaluated()
            key = item.get("dispatch_authorization_id") or item["command_id"]
            if _changed(f"{tenant_id}:{key}", item, seen):
                news = True
                water = item.get("water_reservation") or {}
                loud = (
                    outcome in ("unsettled", "held")
                    or item.get("overrun_m3")
                    or item.get("late_evidence")
                    or (outcome == "settled" and item["reasons"])
                    or water.get("flags")
                )
                _logger.log(
                    logging.WARNING if loud else logging.INFO,
                    "automatic irrigation %s: tenant=%s %s",
                    outcome,
                    tenant_id,
                    item,
                )
    counts["deferred"] = current.deferred
    served = set(tenants)
    for retired in _COMPLETION_CURSOR.keys() - served:
        del _COMPLETION_CURSOR[retired]
    for key in list(_REPORTED):  # keep the accounts of runs this pass did not reach
        owner, _, rest = key.partition(":")
        if owner == "tenant":
            gone = rest in current.unsettled or rest not in served
        else:
            gone = owner not in served or rest not in current.unsettled.get(owner, {rest})
        if gone:
            del _REPORTED[key]
    _REPORTED.update(seen)
    if news:
        rec.finish()
    if counts["deferred"] or counts["tenants_deferred"]:
        _logger.warning("automatic settlement pass left work to the next one: %s", counts)
    elif any(counts.values()):
        _logger.info("automatic settlement pass: %s", counts)
    return counts


# ── the runner of a sealed run (ADR-0060) ───────────────────────────────────────────────────
RUNNER_TASK_NAME = "automatic_irrigation_runner"
RUNNER_PASS_SECONDS = 25.0  # a pass ends before the next one of this process is due
# No window is longer than a day (ADR-0060): a run still live after it, that no pass could advance,
# is ended rather than left to block its field.
RUN_GIVEN_UP_SEC = 25 * 3600
_FIRST_RUN_TENANT = 0  # as ``_FIRST_TENANT``, for the runner
_NEXT_RUN: dict[str, str] = {}  # per tenant, the first run its last pass had no time for
# decision-service's refusals of an opening that a later pass may ask for again.
_OPENING_NOT_YET = frozenset(
    {"automatic_run_soak_not_over", "automatic_run_opening_before_not_confirmed"}
)
# The actuator's names for an opening that came too late to be sent. When rain or a newer decision
# is why it was asked to close, people are told that instead.
_OVERTAKEN = frozenset({"superseded_by_close", "duration_exceeds_plan_window"})
_OPENING_COMMAND_SQL = """
SELECT l.command_id, l.device_id, l.device_acked_at,
       l.payload ->> 'execution_plan_id' AS execution_plan_id, l.payload ->> 'field_id' AS field_id,
       l.payload ->> 'run_opening' AS run_opening, r.id::text AS run_id
  FROM device_commands_log l
  LEFT JOIN as_applied_irrigation_runs r
    ON r.tenant_id = l.tenant_id AND r.execution_plan_id = l.payload ->> 'execution_plan_id'
   AND to_jsonb(r) ->> 'run_opening' = l.payload ->> 'run_opening'
 WHERE l.device_id = $1 AND l.payload ->> 'execution_plan_id' = $2
   AND l.payload ->> 'run_opening' = $3::text AND lower(btrim(l.command)) = ANY($4::text[])
   AND l.triggered_by = $5 AND l.delivery_state = 'device_acked' AND l.device_acked_at IS NOT NULL
 ORDER BY l.log_id DESC LIMIT 1
"""
# Its verified volume. 'persisted' is verified too: the field's balance could not take it, because a
# person had stated that day's.
_OPENING_MEASURED_SQL = """
SELECT w.applied_volume_m3::float8
  FROM as_applied_irrigation_runs r
  JOIN irrigation_water_ledger_reconciliations w
    ON w.tenant_id = r.tenant_id AND w.run_id = r.id AND w.status IN ('reconciled', 'persisted')
 WHERE r.execution_plan_id = $1 AND to_jsonb(r) ->> 'run_opening' = $2::text
"""


class RunStep(NamedTuple):
    """What one pass does: ``wait``, ``close`` and wait, ``measure``, ``open`` or ``end``."""

    do: str
    #: Why it ends, or the number of the opening to ask for.
    what: Any = None
    #: Ask the valve to close before the run ends.
    close: bool = False
    #: It may be open, so somebody has to go and look at it.
    look: bool = True


def next_run_step(run: dict[str, Any], seen: dict[str, Any], *, now: datetime) -> RunStep:
    """Pure: the next step of a live run, from its owner's record and the platform's own.

    ``run``: decision-service's record. ``seen``: ``stopped``, ``window_end``, ``bound``,
    ``share_m3``, ``opened_at`` (the device's confirmation), ``closing`` (``closing_command``),
    ``booked_m3``, ``measured`` (a measurement was tried) and ``changed``: rain or a newer decision,
    by name.

    With ``changed`` an opening that may still be open is closed first and measured, and only then
    does the run end. The last opening counts as it was signed when it was over before that.

    The next opening is asked for only after the one before it was confirmed open, confirmed closed
    and measured near what was signed, and the soil has soaked. Anything else ends the run, by
    name: a run that was stopped is never resumed, the rest of its water needs a new decision.
    """
    last = run["openings"][-1]
    duration = timedelta(seconds=run["opening_duration_sec"])
    end, changed = seen["window_end"], seen["changed"]
    if seen["stopped"]:
        return RunStep("end", "emergency_stop", True)
    receipt = last.get("receipt") or {}
    if last["state"] == "failed":
        reason = str(receipt.get("reason") or "")
        named = reason if re.fullmatch(r"[a-z][a-z0-9_]{2,63}", reason) else "opening_refused"
        if changed and reason in _OVERTAKEN:
            named = changed
        # Refused for the opening before it, which nobody saw end: nothing was sent, and the valve may
        # still be open.
        earlier = reason == "earlier_close_unconfirmed"
        return RunStep("end", named, earlier or receipt.get("nothing_sent") is not True)
    opened = seen["opened_at"]
    if opened is None:
        if last["claimed_at"] is None:
            if now >= end:
                return RunStep("end", "window_over")
            # Not handed out when this was read. The CLOSE is for one handed out meanwhile.
            return RunStep("end", changed, True, False) if changed else RunStep("wait")
        if last["claim_age_s"] > automatic_run.OPENING_ANSWER_GRACE_SEC:
            return RunStep("end", "opening_not_confirmed", True)
        return RunStep("close" if changed else "wait")
    closing = seen["closing"] or {}
    grace = timedelta(seconds=automatic_run.CLOSE_CONFIRMATION_GRACE_SEC)
    if not closing.get("command_id"):
        if closing.get("reason") == "ANOTHER_OPEN_BEFORE_CLOSE":
            return RunStep("end", "field_valve_opened_by_another_command", True)
        if now > opened + duration + grace:
            return RunStep("end", "close_unconfirmed", True)
        return RunStep("close" if changed else "wait")
    closed = closing["at"]
    slack = max(duration * DEVICE_TIMER_OVERSHOOT_FRACTION, timedelta(seconds=10))
    cut_short = closed < opened + duration - slack
    if cut_short and not changed:
        # Somebody, or the valve itself, ended it: whoever did may not want the next one either.
        return RunStep("end", "opening_cut_short")
    more = last["run_opening"] < run["opening_count"]
    if closed > opened + duration + grace and more:
        # The last opening is judged by its volume alone: no water is left to withhold.
        return RunStep("end", "closed_late")
    booked = seen["booked_m3"]
    if booked is None:
        if now < closed + timedelta(minutes=METER_BRACKET_TOLERANCE_MINUTES):
            return RunStep("wait")
        if not seen["measured"]:
            return RunStep("measure")
        return RunStep("end", changed or "opening_not_measured")
    if changed and (cut_short or more):
        return RunStep("end", changed)
    share = seen["share_m3"]
    if abs(booked - share) > automatic_run.OPENING_VOLUME_TOLERANCE * share:
        return RunStep("end", "opening_volume_not_as_signed")
    if not more:
        # Its receipt may still be on its way; the owner calls a run complete only with all of them.
        if last["state"] == "accepted":
            return RunStep("end", automatic_run.RUN_COMPLETED)
        return RunStep("end", "opening_not_confirmed") if now >= end else RunStep("wait")
    if not seen["bound"]:
        return RunStep("end", "approval_not_standing")
    soaked = closed + timedelta(seconds=run["soak_sec"])
    if max(now, soaked) + duration > end:
        return RunStep("end", "window_over")
    if now < soaked or last["state"] != "accepted":
        return RunStep("wait")
    return RunStep("open", last["run_opening"] + 1)


def _run_request(
    run: dict[str, Any], verb: str, *, key: str, number: int | None = None
) -> dict[str, Any]:
    """The command of one opening, or the run's one CLOSE, on the valve and zone it started with."""
    first = run["openings"][0]["command_payload"]
    inner = first.get("payload") if isinstance(first.get("payload"), dict) else {}
    zone = first.get("zone_id") or inner.get("zone_id")
    body: dict[str, Any] = {"execution_plan_id": run["execution_plan_id"]}
    if number is not None:
        body["duration_sec"] = run["opening_duration_sec"]
        body[automatic_run.OPENING_KEY] = number
    return {
        "dispatch_authorization_id": run["dispatch_authorization_id"],
        "execution_plan_id": run["execution_plan_id"],
        "decision_id": run["decision_id"],
        "target_type": "equipment",
        "target_id": run["actuator_device_id"],
        "operation_type": automatic_run.OPERATION,
        "command_payload": {
            "command": verb,
            "device_id": run["actuator_device_id"],
            "field_id": run["field_id"],
            **({"zone_id": zone} if zone else {}),
            "payload": body,
        },
        "idempotency_key": f"run:{run['dispatch_authorization_id']}:{key}",
    }


async def _see_run(user, run: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """What the platform's records say of the run's last opening, and whether it was stopped."""
    from api.irrigation_automatic_reservation import effective_rain_since
    from api.platform_runtime import tenant_connection
    from shared.actuation_killswitch import FAIL_CLOSED_REASON, is_actuation_halted

    last, device = run["openings"][-1], run["actuator_device_id"]
    signed = _signed_opening(state.get("constraints"), opening=last)
    seen: dict[str, Any] = {
        "window_end": _timestamp(state["planned_end"]),
        "bound": state.get("bound") is True,
        "changed": automatic_run.NEWER_DECISION if state.get("newer_decision_id") else None,
        "share_m3": signed["planned_volume_m3"],
        "opened_at": None,
        "closing": None,
        "booked_m3": None,
        "measured": False,
    }
    async with tenant_connection(user) as conn:
        # Since the run started, not since this opening: a stop that was released in between has
        # stopped the run all the same.
        halted, why = await is_actuation_halted(
            conn,
            str(user.tenant_id),
            field_id=run["field_id"],
            valve_id=device,
            since=_timestamp(run["started_at"]) - timedelta(seconds=60),  # two clocks
        )
        if halted and why == FAIL_CLOSED_REASON:
            raise _Unsettleable("EMERGENCY_STOP_UNREADABLE")  # not a stop: look again
        seen["stopped"] = halted
        if not seen["changed"] and await effective_rain_since(
            conn,
            tenant_id=str(user.tenant_id),
            field_id=run["field_id"],
            decided_at=state["decided_at"],
        ):
            seen["changed"] = automatic_run.RAINED_SINCE
        seen["command"] = await conn.fetchrow(
            _OPENING_COMMAND_SQL,
            device,
            run["execution_plan_id"],
            str(last["run_opening"]),
            sorted(OPEN_COMMANDS),
            _DISPATCH_TRIGGERED_BY,
        )
        if seen["command"] is not None:
            seen["opened_at"] = seen["command"]["device_acked_at"]
            seen["closing"] = await closing_command(conn, seen["command"]["command_id"])
            seen["booked_m3"] = await conn.fetchval(
                _OPENING_MEASURED_SQL, run["execution_plan_id"], str(last["run_opening"])
            )
    return seen


def _run_alert(run: dict[str, Any], why: str, *, look: bool) -> tuple[str, str, str]:
    """Severity, title and message for the people of the field — pure."""
    number, count_ = run["openings"][-1]["run_opening"], run["opening_count"]
    message = (
        f"توقّف الريّ الآليّ للحقل {run['field_id']} عند الفتحة {number} من {count_}، والسبب: {why}. "
        "لن يُستأنف: ما بقي من الماء يحتاج قراراً جديداً، فاطلب توصية جديدة بعد حجز الماء المستعمل."
    )
    if not look:
        return "warning", "توقّف ريّ آليّ قبل اكتماله", message
    return (
        "critical",
        "تحقّق من إغلاق صمّام الريّ",
        f"{message} لم يتأكّد إغلاق الصمّام {run['actuator_device_id']}: تحقّق منه في الحقل الآن.",
    )


async def _alert_run_stopped(user, run: dict[str, Any], step: RunStep) -> None:
    from api.platform_runtime import _emit_domain_event, tenant_connection

    look = step.close and step.look
    severity, title, message = _run_alert(run, step.what, look=look)
    # One alert per run: a pass that is repeated, or a second replica, finds it there. A valve that
    # may still be open is said even when a milder alert was written before.
    what = "open" if look else "stopped"
    name = uuid5(NAMESPACE_URL, f"{user.tenant_id}:{run['dispatch_authorization_id']}:{what}")
    alert_id = f"alr_{name.hex}"
    async with tenant_connection(user) as conn:
        added = await conn.fetchval(
            "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity, title_ar,"
            " message_ar, status) VALUES ($1, $2::uuid, $3, 'other', $4, $5, $6, 'active')"
            " ON CONFLICT (alert_id) DO NOTHING RETURNING alert_id",
            alert_id,
            str(user.tenant_id),
            run["field_id"],
            severity,
            title,
            message,
        )
        if added:
            await _emit_domain_event(
                conn,
                user,
                "ALERT_CREATED",
                "alert",
                alert_id,
                {"severity": severity, "alert_type": "other", "field_id": run["field_id"]},
            )


async def _ask_the_valve_to_close(
    user, run: dict[str, Any]
) -> tuple[str, Exception | None, datetime | None]:
    """What became of the run's one CLOSE, the error of one that has to be asked for again, and when
    decision-service took it: asked for again, it answers with the first one's time."""
    from fastapi import HTTPException

    from api.irrigation_automatic_reservation import ask_to_close_a_run, refusal_reason

    try:
        taken = await ask_to_close_a_run(
            _run_request(run, "close", key="close"), run=run, user=user
        )
    except HTTPException as exc:
        # A 4xx is final: the window is over, or a CLOSE was asked for already.
        again = exc.status_code >= 500 or exc.status_code in (408, 425, 429)
        return (
            f"refused:{refusal_reason(exc.detail) or exc.status_code}",
            exc if again else None,
            None,
        )
    return "asked", None, _timestamp(taken["requested_at"])


async def _end_run(user, run: dict[str, Any], step: RunStep) -> dict[str, Any]:
    """Close the valve if it may be open, tell people, then end the run, in that order.

    The run stays on the owner's list until the last step, so a pass that fails in between is
    simply repeated: the CLOSE and the alert are keyed by the run.
    """
    from api.decision_service_client import end_automatic_run

    tenant_id, authorization = str(user.tenant_id), run["dispatch_authorization_id"]
    out: dict[str, Any] = {"outcome": "ended", "reason": step.what}
    unasked = None
    if step.close:
        out["close"], unasked, _ = await _ask_the_valve_to_close(user, run)
        if not step.look and unasked is None:
            # Nobody had taken the opening when it was read. If it is taken now it was handed out in
            # between, and it is closed and measured like any other. A claim that commits after this
            # look is refused by the actuator, which finds the CLOSE before it asks the valve.
            state = await _read_plan_state(run["execution_plan_id"], tenant_id=tenant_id)
            if state["automatic_run"]["openings"][-1]["claimed_at"] is not None:
                return {"outcome": "waiting", "close": out["close"]}
    if step.what != automatic_run.RUN_COMPLETED:
        await _alert_run_stopped(user, run, step)
    if unasked is not None:
        raise unasked
    # Refused when another pass asked for one more opening since ``run`` was read: look again.
    await end_automatic_run(
        authorization,
        step.what,
        tenant_id=tenant_id,
        ended_by=user.user_id,
        last_opening=run["openings"][-1]["run_opening"],
    )
    return out


async def advance_automatic_run(
    user, run: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Take one live run one step further; what was done, by name."""
    from fastapi import HTTPException

    from api.irrigation_automatic_reservation import (
        AutomaticReservationRefused,
        ask_for_next_opening,
        refusal_reason,
    )

    now = now or datetime.now(UTC)
    tenant_id = str(user.tenant_id)
    state = await _read_plan_state(run["execution_plan_id"], tenant_id=tenant_id)
    run = state.get("automatic_run") or run  # the list was read once, before the runs ahead of it
    if run.get("ended_at"):
        return {"outcome": "waiting"}
    seen = await _see_run(user, run, state)
    step = next_run_step(run, seen, now=now)
    if step.do == "measure":
        try:
            async with asyncio.timeout(SETTLEMENT_RUN_SECONDS):
                await settle_dispatched_command(user, dict(seen["command"]), state=state, now=now)
        except _Unsettleable as exc:  # its own records refuse it, now and at the next pass
            _logger.warning("opening %s not measured: %s", seen["command"]["command_id"], exc)
        seen = {**await _see_run(user, run, state), "measured": True}
        step = next_run_step(run, seen, now=now)
    if step.do == "close":
        # Keyed by the run: the valve is sent one CLOSE, and every later pass gets that one's time.
        close, unasked, asked_at = await _ask_the_valve_to_close(user, run)
        if unasked is not None:
            raise unasked
        grace = timedelta(seconds=automatic_run.CLOSE_CONFIRMATION_GRACE_SEC)
        if asked_at is None or now > asked_at + grace:
            # Refused for good, or not confirmed in time. The valve still closes by its own timer and
            # the run is still followed, but somebody has to go and look now.
            await _alert_run_stopped(user, run, RunStep("end", seen["changed"], True))
        return {"outcome": "waiting", "close": close}
    if step.do == "wait":
        return {"outcome": "waiting"}
    if step.do == "end":
        return await _end_run(user, run, step)
    try:
        await ask_for_next_opening(
            _run_request(run, "open", key=str(step.what), number=step.what),
            run=run,
            plan=state,
            user=user,
            now=now,
        )
    except AutomaticReservationRefused as exc:
        if exc.status_code >= 500:
            raise
        return await _end_run(user, run, RunStep("end", str(exc).lower()))
    except HTTPException as exc:
        reason = refusal_reason(exc.detail)
        if exc.status_code != 409 or reason in _OPENING_NOT_YET:
            raise
        return await _end_run(user, run, RunStep("end", reason))
    return {"outcome": "opening_asked", "run_opening": step.what}


async def run_live_automatic_runs(jobs_pool, *, now: datetime | None = None) -> dict[str, int]:
    """One bounded pass over the tenants' live runs; a run that fails waits for the next pass."""
    global _FIRST_RUN_TENANT
    from core.canonical_schemas import UserRole, UserSchema

    from api.decision_service_client import list_live_automatic_runs
    from api.scheduler import list_sweep_tenant_ids

    counts = {"waiting": 0, "opening_asked": 0, "ended": 0, "failed": 0, "deferred": 0}
    deadline = time.monotonic() + RUNNER_PASS_SECONDS
    tenants = sorted(await list_sweep_tenant_ids(jobs_pool, sweep=RUNNER_TASK_NAME))
    start = _FIRST_RUN_TENANT % len(tenants) if tenants else 0
    _FIRST_RUN_TENANT = start + 1
    tenants = tenants[start:] + tenants[:start]
    for position, tenant_id in enumerate(tenants):
        if time.monotonic() >= deadline:
            counts["deferred"] += len(tenants) - position
            _FIRST_RUN_TENANT = start + position
            break
        user = UserSchema(
            user_id="system-scheduler",
            tenant_id=tenant_id,
            role=UserRole.OWNER,
            name_ar="نظام الجدولة",
        )
        try:
            async with asyncio.timeout(PLAN_STATE_SECONDS):
                runs = await list_live_automatic_runs(tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001 — one tenant never stops the others
            counts["failed"] += 1
            _logger.warning("automatic runs of %s not read: %s", tenant_id, type(exc).__name__)
            continue
        first = _NEXT_RUN.pop(tenant_id, None)
        names = [run["dispatch_authorization_id"] for run in runs]
        turn = names.index(first) if first in names else 0
        runs = runs[turn:] + runs[:turn]
        for number, run in enumerate(runs):
            if time.monotonic() >= deadline:
                # Its next pass begins here, after the other tenants had their turn.
                _NEXT_RUN[tenant_id] = run["dispatch_authorization_id"]
                counts["deferred"] += len(runs) - number
                break
            try:
                try:
                    done = await advance_automatic_run(user, run, now=now)
                except Exception:
                    if run["age_s"] < RUN_GIVEN_UP_SEC:
                        raise
                    done = await _end_run(user, run, RunStep("end", "run_not_followed", True))
            except Exception as exc:  # noqa: BLE001 — it stays live; the next pass looks again
                counts["failed"] += 1
                _logger.warning(
                    "automatic run %s of %s not advanced: %s %s",
                    run["dispatch_authorization_id"],
                    tenant_id,
                    type(exc).__name__,
                    exc,
                )
                continue
            counts[done["outcome"]] += 1
            if done["outcome"] != "waiting":
                _logger.log(
                    logging.INFO
                    if done.get("reason", automatic_run.RUN_COMPLETED)
                    == automatic_run.RUN_COMPLETED
                    else logging.WARNING,
                    "automatic run: tenant=%s field=%s authorization=%s %s",
                    tenant_id,
                    run["field_id"],
                    run["dispatch_authorization_id"],
                    done,
                )
    return counts


def register_runner_task(scheduler, cluster_singleton, *, pool_getter=None) -> bool:
    """Register the runner; False (nothing registered) while it is off."""
    if not automatic_run.automatic_runner_enabled():
        return False
    if not settlement_enabled():
        # Without it an ended run would keep the well's water for ever.
        _logger.error(
            "the automatic irrigation runner needs AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED"
        )
        return False
    _register_sweep(
        scheduler,
        cluster_singleton,
        name=RUNNER_TASK_NAME,
        interval=float(automatic_run.RUNNER_PERIOD_SEC),
        sweep=run_live_automatic_runs,
        pool_getter=pool_getter,
    )
    return True


def _register_sweep(scheduler, cluster_singleton, *, name, interval, sweep, pool_getter) -> None:
    def _jobs_pool():
        from api import main as platform_main

        return platform_main._JOBS_POOL or platform_main._DB_POOL

    getter = pool_getter or _jobs_pool

    # The scheduler's cluster lock keeps a jobs connection and the admission lock every scheduled
    # job of this pool shares, for as long as its function runs. So it covers only the claim of
    # this period; the pass, which asks decision-service over HTTP, runs after both are released.
    # Two passes may then overlap. Every write is keyed, and a run is ended only at the opening the
    # pass saw (``_end_run``).
    claimed: list[bool] = []

    async def _claim() -> None:
        claimed.append(True)

    claim = cluster_singleton(_claim, task_name=name, pool_getter=getter)

    async def _run() -> None:
        claimed.clear()
        await claim()
        pool = getter()
        if claimed and pool is not None:
            await sweep(pool)

    if hasattr(claim, "bind_period"):
        _run.bind_period = claim.bind_period  # type: ignore[attr-defined]
    scheduler.register(name, interval, _run)


def register_settlement_task(scheduler, cluster_singleton, *, pool_getter=None) -> bool:
    """Register the sweep with the platform scheduler; False (nothing registered) while off."""
    if not settlement_enabled():
        return False
    _register_sweep(
        scheduler,
        cluster_singleton,
        name=SETTLEMENT_TASK_NAME,
        interval=float(os.getenv("AUTOMATIC_IRRIGATION_SETTLEMENT_SECONDS", "300")),
        sweep=run_settlement_sweep,
        pool_getter=pool_getter,
    )
    return True
