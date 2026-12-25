"""Read-only execution feedback: authoritative decisions and bound physical delivery.

v68 execution_ledger.decision_id belongs to the *dispatch* namespace (v66/v235),
not decision_record. Never join these by spelling. Owner lineage does not yet
publish independent outcome verification with execution-request identity; report
it as unavailable rather than infer success from an outcome, ACK, or water delivery.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.decision_service_client import get_execution_plan_state, read_decision_owner
from api.decision_sor_mode import get_platform_decision_sor_mode
from api.execution_feedback import sealed_delivery, shape_execution_feedback
from api.farm_scope import visible_rows
from api.platform_runtime import _db_unavailable, require_permission, tenant_connection
from api.routers.decision_record import ON_VISIBLE_DECISION

router = APIRouter()

_TRUTHY = {"1", "true", "yes", "on"}
_MAX_DECISIONS = 200
_MAX_DELIVERIES = 32
_MAX_OPENINGS = 64
_DB_READ_TIMEOUT_S = 4.0
_OWNER_PLAN_CONCURRENCY = 8
_OWNER_PLAN_TIMEOUT_S = 2.0
_OWNER_PLAN_BUDGET_S = 8.0
_LOG = logging.getLogger(__name__)


def _execution_feedback_enabled() -> bool:
    return os.getenv("FEATURE_EXECUTION_FEEDBACK", "").strip().lower() in _TRUTHY


# The older unnumbered automatic delivery authority consumed by the learning worker:
# a canonical verified as-applied truth plus its reconciled water-ledger booking. A sealed
# run needs its aggregate receipt; one numbered opening cannot prove whole-run completion.
_IRRIGATION = """
    SELECT to_jsonb(r) AS run_row, to_jsonb(t) AS truth_row, w.payload AS booking,
           w.ledger_event_digest AS ledger_digest, t.actual_end_at AS sort_at
      FROM as_applied_irrigation_runs r
      JOIN seasons s ON s.tenant_id=r.tenant_id AND s.field_id=r.field_id AND s.season_id=r.season_id
      JOIN irrigation_water_ledger_reconciliations w ON w.tenant_id=r.tenant_id
       AND w.run_id=r.id AND w.execution_plan_id=r.execution_plan_id
       AND w.field_id=r.field_id AND w.season_id=r.season_id
      JOIN canonical_as_applied_irrigation_truths t ON t.tenant_id=r.tenant_id
       AND t.run_id=r.id AND t.as_applied_digest=w.as_applied_digest
     WHERE r.tenant_id=$1::uuid AND r.decision_id=ANY($2::text[])
       AND r.application_profile='fixed_block_valve' AND to_jsonb(r)->>'run_opening' IS NULL
       AND w.status='reconciled' AND w.reconciled_at IS NOT NULL AND t.water_ledger_eligible
       AND t.status='verified' AND t.verification_status='verified' AND t.snapshot=w.payload->'truth'
     ORDER BY t.actual_end_at DESC, r.id LIMIT $3
"""


# A bounded candidate set even if a run is incomplete. Include *all* stored openings (also
# any unnumbered conflict) with their specific booking, truth and canonical OPEN receipt;
# a missing or extra row/event cannot silently turn into completion.
_SEALED = """
    WITH candidates AS (
        SELECT r.execution_plan_id, r.decision_id, max(r.created_at) AS latest
          FROM as_applied_irrigation_runs r
          JOIN seasons s ON s.tenant_id=r.tenant_id AND s.field_id=r.field_id AND s.season_id=r.season_id
         WHERE r.tenant_id=$1::uuid AND r.decision_id=ANY($2::text[])
           AND r.application_profile='fixed_block_valve' AND to_jsonb(r)->>'run_opening' IS NOT NULL
         GROUP BY r.execution_plan_id, r.decision_id
         ORDER BY latest DESC, r.execution_plan_id LIMIT $3
    )
    SELECT jsonb_build_object('execution_plan_id', c.execution_plan_id, 'decision_id', c.decision_id) AS run_row,
           c.latest AS sort_at, o.openings, e.events
      FROM candidates c
      CROSS JOIN LATERAL (
        SELECT COALESCE(jsonb_agg(to_jsonb(b) ORDER BY b.ended, b.run_id), '[]'::jsonb) AS openings
          FROM (
            SELECT to_jsonb(r) AS run_row, to_jsonb(t) AS truth_row, w.payload AS booking,
                   w.ledger_event_digest AS ledger_digest, w.applied_depth_mm AS booked_depth,
                   w.applied_volume_m3 AS booked_volume, t.actual_end_at AS ended, r.id AS run_id,
                   p.receipts
              FROM as_applied_irrigation_runs r
              LEFT JOIN irrigation_water_ledger_reconciliations w ON w.tenant_id=r.tenant_id
               AND w.run_id=r.id AND w.execution_plan_id=r.execution_plan_id
               AND w.field_id=r.field_id AND w.season_id=r.season_id
               AND w.status='reconciled' AND w.reconciled_at IS NOT NULL
              LEFT JOIN canonical_as_applied_irrigation_truths t ON t.tenant_id=r.tenant_id
               AND t.run_id=r.id AND t.as_applied_digest=w.as_applied_digest
               AND t.status='verified' AND t.verification_status='verified' AND t.water_ledger_eligible
               AND t.snapshot=w.payload->'truth'
              CROSS JOIN LATERAL (
                SELECT COALESCE(jsonb_agg(to_jsonb(p)), '[]'::jsonb) AS receipts FROM (
                  SELECT q.* FROM as_applied_irrigation_receipts q
                   WHERE q.tenant_id=r.tenant_id AND q.run_id=r.id AND q.state='running'
                     AND (t.snapshot->'source_receipt_digests') ? q.receipt_digest::text
                   LIMIT 2
                ) p
              ) p
             WHERE r.tenant_id=$1::uuid AND r.execution_plan_id=c.execution_plan_id
             ORDER BY t.actual_end_at, r.id LIMIT $4
          ) b
      ) o
      CROSS JOIN LATERAL (
        SELECT COALESCE(jsonb_agg(to_jsonb(p)), '[]'::jsonb) AS events FROM (
          SELECT event_id, payload, occurred_at, source FROM events
           WHERE tenant_id=$1::uuid AND entity_id=c.execution_plan_id
             AND entity_type='irrigation_execution_plan' AND event_type='irrigation.execution.completed'
           LIMIT 2
        ) p
      ) e
      ORDER BY c.latest DESC, c.execution_plan_id
"""


def _object(value):
    value = json.loads(value) if isinstance(value, str) else value
    if not isinstance(value, dict):
        raise ValueError("execution evidence is not an object")
    return value


async def _bound_delivery(row, decision, tenant: str) -> dict | None:
    """Re-use the producer's evidence check, then bind the owner plan to the visible head."""
    from api.irrigation_closed_loop_learning import build_automatic_delivery_evidence
    from api.irrigation_closed_loop_runtime import _plan_from_row
    from api.irrigation_state_guard import _as_recorded

    try:
        run = _object(row["run_row"])
        plan_id = run["execution_plan_id"]
        if not isinstance(plan_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", plan_id):
            return None
        if "openings" in row:
            state = await get_execution_plan_state(plan_id, tenant_id=tenant)
            return sealed_delivery(row, decision, tenant, state, max_openings=_MAX_OPENINGS)
        truth = _object(row["truth_row"])
        booking = _object(row["booking"])
        if (
            run["tenant_id"] != tenant
            or run["decision_id"] != decision["decision_id"]
            or not decision.get("field_id")
            or run["field_id"] != decision["field_id"]
            or not run["season_id"]
            or booking.get("run_id") != run["id"]
            or booking.get("water_ledger_event_digest") != row["ledger_digest"]
            or not _as_recorded(dict(run), dict(truth))
        ):
            return None
        plan = _plan_from_row(run)
        if isinstance(plan, dict):
            return None
        state = await get_execution_plan_state(plan_id, tenant_id=tenant)
        if not (
            not state.get("automatic_run")
            and state.get("authoritative") is True
            and state.get("bound") is True
            and state.get("tenant_id") == tenant
            and state.get("execution_plan_id") == plan_id
            and state.get("decision_id") == run["decision_id"]
            and state.get("field_id") == run["field_id"]
            and state.get("season_id") == run["season_id"]
            and state.get("dispatch_authorization_id") == run["authorization_id"]
            and state.get("decision_value_digest") == run["decision_content_digest"]
        ):
            return None
        evidence = build_automatic_delivery_evidence(plan=plan, reconciliation=booking)
        return {
            "source": "canonical_as_applied_irrigation_truths/reconciled_water_ledger",
            "run_id": run["id"],
            "execution_plan_id": plan_id,
            "season_id": run["season_id"],
            "measured_at": evidence.measured_at,
            "volume_quality": evidence.volume_quality,
            "measurement_status": "measured"
            if evidence.volume_quality == "measured_meter"
            else "derived",
            "planned_volume_m3": plan.planned_volume_m3,
            "applied_volume_m3": evidence.applied_volume_m3,
            "actual_depth_mm": evidence.actual_depth_mm,
            "as_applied_digest": truth["as_applied_digest"],
            "water_ledger_event_digest": row["ledger_digest"],
        }
    except (HTTPException, KeyError, TypeError, ValueError, AttributeError):
        # Per-run owner/evidence unavailable. Another proven run may still be displayed.
        return None


async def _collect_bound_deliveries(rows, decisions_by, tenant):
    """Bound the work and latency of the per-plan owner fanout; never default a timeout to failure."""
    sem = asyncio.Semaphore(_OWNER_PLAN_CONCURRENCY)

    async def check(row, did):
        async with sem:
            try:
                return await asyncio.wait_for(
                    _bound_delivery(row, decisions_by[did], tenant), timeout=_OWNER_PLAN_TIMEOUT_S
                )
            except TimeoutError:
                return None
            except Exception as exc:  # noqa: BLE001 — explicitly unavailable per checked item
                _LOG.warning("execution evidence check unavailable: %s", type(exc).__name__)
                return None

    tasks = {}
    malformed = False
    opening_cap = set()
    for row in rows[:_MAX_DELIVERIES]:
        try:
            did = _object(row["run_row"])["decision_id"]
        except (KeyError, TypeError, ValueError):
            malformed = True
            continue
        if not isinstance(did, str):
            malformed = True
            continue
        if did in decisions_by:
            if "openings" in row:
                entries = (
                    json.loads(row["openings"])
                    if isinstance(row["openings"], str)
                    else row["openings"]
                )
                if isinstance(entries, list) and len(entries) > _MAX_OPENINGS:
                    opening_cap.add(did)
                    continue
            tasks[asyncio.create_task(check(row, did))] = did
    evidence_by: dict[str, list[dict]] = {}
    unavailable = set(opening_cap)
    truncated = len(rows) > _MAX_DELIVERIES or malformed or bool(opening_cap)
    if not tasks:
        return evidence_by, unavailable, truncated
    try:
        done, pending = await asyncio.wait(tasks, timeout=_OWNER_PLAN_BUDGET_S)
        truncated = truncated or bool(pending)
        unavailable.update(tasks[t] for t in pending)
        # Iterate in record order, not scheduling order.
        for task, did in tasks.items():
            if task not in done:
                continue
            delivery = task.result()
            if delivery is None:
                unavailable.add(did)
            else:
                evidence_by.setdefault(did, []).append(delivery)
    finally:
        # Also clean up on request cancellation; no background owner lookups left behind.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return evidence_by, unavailable, truncated


@router.get("/api/v1/execution/feedback")
async def execution_feedback_endpoint(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    if not _execution_feedback_enabled():
        raise HTTPException(
            404, "ميزة رصد حلقة التنفيذ غير مُفعَّلة (اضبط FEATURE_EXECUTION_FEEDBACK)."
        )
    tenant = str(user.tenant_id)
    strict = get_platform_decision_sor_mode().strict_decision_service_required
    evidence_rows = []
    try:
        if strict:
            owner = await read_decision_owner("/v1/decisions", user, {"limit": _MAX_DECISIONS})
            decisions = owner.get("decisions")
            if (
                not isinstance(decisions, list)
                or len(decisions) > _MAX_DECISIONS
                or owner.get("count") != len(decisions)
                or any(
                    not isinstance(d, dict)
                    or not isinstance(d.get("decision_id"), str)
                    or not d["decision_id"]
                    for d in decisions
                )
                or len({d["decision_id"] for d in decisions}) != len(decisions)
            ):
                raise HTTPException(502, "invalid authoritative decision listing")
            decision_window_may_be_truncated = len(decisions) == _MAX_DECISIONS
            decisions = await visible_rows(user, decisions)
            if decisions:
                async with (
                    asyncio.timeout(_DB_READ_TIMEOUT_S),
                    tenant_connection(user, read_only=True) as conn,
                ):
                    ids = [str(d["decision_id"]) for d in decisions]
                    standalone = await conn.fetch(_IRRIGATION, tenant, ids, _MAX_DELIVERIES + 1)
                    sealed = await conn.fetch(
                        _SEALED, tenant, ids, _MAX_DELIVERIES + 1, _MAX_OPENINGS + 1
                    )
                    evidence_rows = sorted(
                        [*standalone, *sealed], key=lambda row: row["sort_at"], reverse=True
                    )
        else:
            async with tenant_connection(user, read_only=True) as conn:
                decisions = [
                    dict(d)
                    for d in await conn.fetch(
                        "SELECT decision_id, decision_type, field_id, created_at FROM decision_record "
                        f"WHERE tenant_id=$1::uuid AND {ON_VISIBLE_DECISION} "
                        f"ORDER BY created_at DESC LIMIT {_MAX_DECISIONS}",
                        tenant,
                    )
                ]
                decision_window_may_be_truncated = len(decisions) == _MAX_DECISIONS
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — no empty success when an input source fails
        raise _db_unavailable("رصد حلقة التنفيذ", e) from e

    decisions_by = {str(d["decision_id"]): d for d in decisions}
    evidence_by, mismatches, truncated = await _collect_bound_deliveries(
        evidence_rows, decisions_by, tenant
    )
    # The owner fanout must not hold a platform connection. Recheck the same grants immediately
    # before building the response: a farm move/revocation during that fanout must not leave the
    # formerly visible decision or its delivery in the result, or inflate its totals.
    if strict and decisions:
        try:
            decisions = await visible_rows(user, decisions)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — no stale visibility fallback
            raise _db_unavailable("رصد حلقة التنفيذ", exc) from exc
        decisions_by = {str(d["decision_id"]): d for d in decisions}
        mismatches.intersection_update(decisions_by)
    rows = []
    for did, d in decisions_by.items():
        deliveries = evidence_by.get(did, [])
        # A run that ended with no water measured is proven, and proves no irrigation.
        proofs = [p for p in deliveries if p["applied_volume_m3"] > 0]
        status = "verified_delivery" if proofs else "unavailable"
        if deliveries and not proofs:
            status = "no_measured_water"
        elif strict and not proofs and did not in mismatches and not truncated:
            status = "no_bound_automatic_delivery"
        created = d.get("created_at")
        rows.append(
            {
                "decision_id": did,
                "decision_type": d.get("decision_type"),
                "field_id": d.get("field_id"),
                "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
                "execution_outcome": "executed" if proofs else None,
                "executed_at": max(p["measured_at"] for p in proofs) if proofs else None,
                # Delivery (even meter-verified) is not an independent crop-response outcome.
                "has_outcome": False,
                "outcome_success": None,
                "execution_evidence": {
                    "status": status,
                    "deliveries": deliveries,
                    "outcome_status": "unavailable",
                    "partial": truncated or did in mismatches,
                },
            }
        )
    out = shape_execution_feedback(rows, generated_at=datetime.now(UTC).isoformat())
    out["tenant_id"] = tenant
    # The independent outcome source is unavailable: zero would falsely look like a measured closure rate.
    out["closure_rate"] = None
    out["provenance"].update(
        {
            "decision_source": "decision-service" if strict else "platform_sor",
            "execution_scope": "verified_automatic_water_delivery_only"
            if strict
            else "unavailable",
            "excluded_execution_scopes": ["unfinished_numbered_runs", "manual", "non_irrigation"]
            if strict
            else ["all_execution"],
            "decision_window_limit": _MAX_DECISIONS,
            "decision_window_may_be_truncated": decision_window_may_be_truncated,
            "execution_evidence_truncated": truncated,
            "sealed_opening_limit": _MAX_OPENINGS,
            "execution_evidence_unavailable_count": len(mismatches),
            "independent_outcome_source": "unavailable",
            "execution_failure_source": "unavailable",
            "note_ar": (
                "تغطية جزئية: ماء آلي مثبت وصل الحقل، وقد يقلّ عن المخطَّط (الحجمان في كلّ قرار)؛ "
                "لا تشمل الجولات المرقّمة غير المكتملة أو المتوقفة أو الري اليدوي أو المسارات الأخرى. "
                "مصدر قياس الاستجابة الزراعية وحصر إخفاقات التنفيذ غير متاح؛ لا تُحسب نسبة الإغلاق."
                if strict
                else "قرارات المنصّة القديمة فقط؛ لا رابط تنفيذ موثوق، ومصدر النتائج المستقلة غير متاح."
            ),
        }
    )
    return out
