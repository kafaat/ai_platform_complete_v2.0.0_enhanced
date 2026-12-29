"""Private field extension journal. One matched intervention per field-season.

No actuator, distribution or accounting authority. The work order and its task
stay with their owners. Scope is resolved from the server at every read/write.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserRole
from core.extension_impact import ImpactObservation, ImpactStudy, evaluate_impact
from core.work_order_from_recommendation import OUTCOME_RESULTS, classify_recommendation
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StringConstraints

from api.extension_observations import Observation, PestVisit, resolve_observation
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.feature_registry import is_enabled
from api.idempotency import request_digest, take_lock
from api.platform_runtime import _db_unavailable, tenant_connection
from shared.farm_clock import farm_zone

_FLAG = "SAHOOL_EXTENSION_EVIDENCE"
_Key = Annotated[
    str, StringConstraints(min_length=1, max_length=50, pattern=r"^[^\x00-\x1f\x7f]+$")
]
_Reason = Annotated[
    str, StringConstraints(min_length=3, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")
]


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Register(_Command):
    kind: Literal["register"]
    group_id: _Key
    farmer_id: _Key
    lead_farmer: StrictBool
    agronomist_id: _Key


class Consent(_Command):
    kind: Literal["consent"]
    reviewer_id: _Key
    purpose: Literal["impact_review"]
    grant: StrictBool
    expires_at: AwareDatetime | None = None


class Baseline(_Command):
    kind: Literal["baseline"]
    baseline: ImpactObservation
    control_baseline: ImpactObservation
    control_season_id: _Key


class Recommendation(_Command):
    kind: Literal["recommendation"]
    work_order_id: UUID
    scouting_reason: _Reason | None = None


class Response(_Command):
    kind: Literal["response"]
    task_id: UUID
    decision: Literal["accepted", "rejected"]
    reason: _Reason


class Verification(_Command):
    kind: Literal["verification"]
    task_id: UUID
    decision: Literal["observed", "disputed"]
    evidence_ref: _Key
    reason: _Reason


class Impact(_Command):
    kind: Literal["impact"]
    current: ImpactObservation
    control: ImpactObservation


class Review(_Command):
    kind: Literal["review"]
    verdict: Literal["reviewed", "disputed"]
    reason: _Reason


class ExtensionRequest(_Command):
    field_id: _Key
    season_id: _Key
    event_id: UUID
    expected_revision: int = Field(strict=True, ge=0, le=2147483646)
    extension: Annotated[
        Register
        | Consent
        | Baseline
        | Recommendation
        | Response
        | Verification
        | Impact
        | Review
        | Observation,
        Field(discriminator="kind"),
    ]


def _check(condition, reason="extension_conflict", status=409):
    if not condition:
        raise HTTPException(status, reason)


def _require_enabled():
    _check(is_enabled(_FLAG, os.getenv(_FLAG)), "extension_disabled", 404)


async def _scope(conn, user, field, season):
    await require_server_farm_scope(conn, user)
    row = await conn.fetchrow(
        """SELECT f.farm_id,f.area_ha,f.soil_type,s.crops::text AS crops,s.irrigation_type,
                  s.status,s.sowing_date,s.season_end,a.timezone
             FROM fields f JOIN seasons s USING(tenant_id,field_id)
             JOIN farms a ON a.tenant_id=f.tenant_id AND a.farm_id=f.farm_id
            WHERE f.tenant_id=$1::uuid AND f.field_id=$2 AND s.season_id=$3""",
        str(user.tenant_id),
        field,
        season,
    )
    _check(
        row
        and row["farm_id"]
        and allowed_on_server_farm(user, Permission.FIELD_VIEW, row["farm_id"]),
        "extension_scope_not_found",
        404,
    )
    return row


async def _history(conn, scope, farm_id):
    rows = await conn.fetch(
        """SELECT revision, event_id::text, actor_id, recorded_at, payload::text
             FROM extension_events WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
            ORDER BY revision""",
        *scope,
    )
    _check(
        not rows or json.loads(rows[0]["payload"]).get("farm_id") == farm_id,
        "extension_scope_not_found",
        404,
    )
    return [
        dict(
            json.loads(row["payload"]),
            actor=row["actor_id"],
            at=row["recorded_at"],
            revision=row["revision"],
            event_id=row["event_id"],
        )
        for row in rows
    ]


def _last(events, kind):
    return next((e for e in reversed(events) if e["kind"] == kind), None)


def _active(events, now):
    consent = _last(events, "consent")
    if consent and consent["grant"] and datetime.fromisoformat(consent["expires_at"]) > now:
        return consent
    return None


def _can_review(events, user, now):
    consent = _active(events, now)
    actor = str(user.user_id)
    return bool(
        consent
        and consent["reviewer_id"] == actor
        and has_permission(user, Permission.INSPECTION_REVIEW)
        and _last(events, "impact")
        and not _last(events, "review")
        and all(actor != e["actor"] and actor != e.get("executor") for e in events)
    )


def _in_season(scope, instant):
    zone = farm_zone(scope["timezone"])
    return bool(
        zone
        and scope["sowing_date"]
        and scope["season_end"]
        and scope["sowing_date"] <= instant.astimezone(zone).date() <= scope["season_end"]
    )


def _paired_windows(prior, prior_control, current, control):
    for left, right in ((prior, prior_control), (current, control)):
        _check(
            left["sowing_date"]
            and right["sowing_date"]
            and left["season_end"]
            and right["season_end"]
            and max(left["sowing_date"], right["sowing_date"])
            <= min(left["season_end"], right["season_end"]),
            "matched_seasons_must_overlap",
            422,
        )
    _check(
        prior["status"] == prior_control["status"] == "closed"
        and max(prior["season_end"], prior_control["season_end"])
        < min(current["sowing_date"], control["sowing_date"]),
        "previous_period_must_end_first",
        422,
    )


def _season_has_crop(scope, crop):
    crops = json.loads(scope["crops"] or "null")
    return (
        isinstance(crops, list)
        and all(isinstance(item, str) and item.strip() for item in crops)
        and crop in crops
    )


async def _match_row(conn, user, row, farm_id):
    _check(row.tenant_id == str(user.tenant_id), "extension_scope_not_found", 404)
    scope = await _scope(conn, user, row.field_id, row.season_id)
    _check(scope["farm_id"] == farm_id, "control_requires_same_farm", 422)
    _check(
        _in_season(scope, row.observed_at)
        and scope["area_ha"] is not None
        and float(scope["area_ha"]) == row.area_ha
        and scope["soil_type"] == row.soil_class
        and _season_has_crop(scope, row.crop_id)
        and scope["irrigation_type"] == row.irrigation_method,
        "report_field_mismatch",
        422,
    )
    return scope


async def _study(conn, user, events, scope, field, after, now):
    from api.extension_withdrawals import validate_withdrawals

    before = _last(events, "baseline")
    _check(
        before and after["control"]["season_id"] == before["control_season_id"], "control_changed"
    )
    study = ImpactStudy(
        baseline=before["baseline"],
        control_baseline=before["control_baseline"],
        current=after["current"],
        control=after["control"],
    )
    result = evaluate_impact(
        study,
        tenant_id=scope[0],
        field_id=scope[1],
        season_id=scope[2],
        intervention_at=_last(events, "response")["at"],
        as_of=now,
    )
    windows = [
        await _match_row(conn, user, row, field["farm_id"])
        for row in (study.baseline, study.control_baseline, study.current, study.control)
    ]
    _paired_windows(*windows)
    selected = _last(events, "recommendation")
    verification = _last(events, "verification")
    task = await _task(conn, scope, field, events, selected["work_order_id"])
    _check(
        task["status"] == "completed"
        and task["completed_at"]
        and _in_season(field, task["completed_at"])
        and task["completed_at"].isoformat() == verification["completed_at"]
        and _task_link(task).items() <= selected.items()
        and request_digest(json.loads(task["outcome"] or "{}")) == verification["outcome_digest"],
        "stale_execution_evidence",
    )
    await validate_withdrawals(conn, study, now=now)
    return result


def _assignment_basis(stored, wo_type, issued_season_id):
    """Only an agronomist may request a separate inspection of an issued summary."""
    if (
        not isinstance(stored, dict)
        or stored.get("status", "issued") != "issued"
        or stored.get("quality_grade") == "BLOCKED"
        or stored.get("guardrail_blocked")
    ):
        return None
    kind, reason = classify_recommendation(stored)
    if kind is not None and kind == wo_type:
        return "stored_action"
    # Recommendation.to_log_dict has no work-order type. Never infer one from
    # a headline or treat an unrecognized action as an inspection request.
    summary_keys = {"status", "headline", "confidence", "quality_grade", "predicted_yield_t_ha"}
    if (
        wo_type == "scouting"
        and reason == "no_action_text"
        and issued_season_id
        and summary_keys
        <= stored.keys()
        <= summary_keys | {"yield_forecast", "season_id", "crop", "crop_id"}
        and stored["quality_grade"] in ("HIGH", "MEDIUM", "LOW")
        and stored["confidence"] in ("high", "medium", "low")
        and isinstance(stored["headline"], str)
        and stored["headline"].strip()
    ):
        return "agronomist_scouting"
    return None


async def _visit_follow_up(conn, scope, task, events, crop):
    """The agronomist's private follow-up is bound to the reviewed visit, not an engine result."""
    visit = next((e for e in events if e["event_id"] == task["visit_id"]), None)
    _check(
        visit
        and visit["kind"] == "pest_visit"
        and visit.get("follow_up_reason")
        and visit["actor"] == events[0]["agronomist_id"]
        and visit["crop_id"] == crop
        and visit["status"] == "reviewed_visit"
        and task["wo_type"] == "scouting"
        and task["task_id"] != visit["visit_task_id"]
        and task["recommendation_row"] is None,
        "visit_follow_up_required",
    )
    ref = PestVisit.model_validate({key: visit[key] for key in PestVisit.model_fields})
    try:
        current = await resolve_observation(
            conn,
            ref,
            tenant_id=scope[0],
            field_id=scope[1],
            season_id=scope[2],
            now=await conn.fetchval("SELECT clock_timestamp()"),
        )
    except ValueError as exc:
        raise HTTPException(409, "stale_visit_follow_up") from exc
    _check(all(visit.get(k) == v for k, v in current.items()), "stale_visit_follow_up")
    return {
        **task,
        "assignment_basis": "reviewed_visit",
        "recommendation_row": visit["event_id"],
        "source_digest": request_digest(current),
        "scouting_reason": visit["follow_up_reason"],
    }


async def _task(conn, scope, field, events, work_order_id):
    # The task owner only writes season_id for certain task types. For a legacy task the
    # stored order or recommendation must carry the season explicitly.
    rows = await conn.fetch(
        """SELECT w.recommendation_id, w.wo_type, w.payload->'outcome' AS outcome,
                  t.task_id::text, t.status, t.completed_at, r.id::text AS recommendation_row,
                  r.content_digest, r.recommendation::text AS rec, r.crop,
                  v.event_id::text AS visit_id,
                  CASE WHEN r.provenance->>'extension_issued_season_id'=$3
                       THEN r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}'
                  END AS issued_season_id
             FROM work_orders w
             JOIN field_tasks t ON t.tenant_id=w.tenant_id AND t.field_id=w.field_id
              AND t.task_id::text=w.payload->>'field_task_id' AND t.task_type=w.wo_type
             LEFT JOIN recommendations r ON r.tenant_id=w.tenant_id AND r.field_id=w.field_id
              AND r.rec_id=w.recommendation_id AND r.delivered IS TRUE
             LEFT JOIN extension_events v ON v.tenant_id=w.tenant_id AND v.field_id=w.field_id
              AND v.season_id=$3 AND v.kind='pest_visit'
              AND w.recommendation_id='visit:'||v.event_id::text
            WHERE (r.id IS NOT NULL OR v.event_id IS NOT NULL)
              AND w.tenant_id=$1::uuid AND w.field_id=$2 AND w.work_order_id=$4::uuid
              AND (r.farm_id IS NULL OR r.farm_id='' OR r.farm_id=$5)
              AND w.status <> 'cancelled' AND t.source_event_type='WORK_ORDER_CREATED'
              AND t.source_agent='work-order'
              AND COALESCE(t.season_id, w.payload->>'season_id', r.recommendation->>'season_id',
                  r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}',v.season_id)=$3
              AND COALESCE(r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}',$3)=$3
              AND COALESCE(w.payload->>'season_id',$3)=$3
              AND COALESCE(r.recommendation->>'season_id',$3)=$3 LIMIT 2""",
        *scope,
        work_order_id,
        field["farm_id"],
    )
    _check(len(rows) == 1, "unbound_recommendation_task")
    task = dict(rows[0])
    crop = _last(events, "baseline")["baseline"]["crop_id"]
    _check(_season_has_crop(field, crop), "recommendation_context_mismatch")
    if task["visit_id"]:
        return await _visit_follow_up(conn, scope, task, events, crop)
    stored = json.loads(task["rec"] or "null")
    task["assignment_basis"] = _assignment_basis(stored, task["wo_type"], task["issued_season_id"])
    _check(
        task["assignment_basis"] is not None
        and task["crop"] == crop
        and all(stored.get(k, crop) == crop for k in ("crop", "crop_id")),
        "recommendation_context_mismatch",
    )
    task["source_digest"] = request_digest(stored)
    return task


def _task_link(task):
    return {
        k: task[k]
        for k in (
            "task_id",
            "recommendation_id",
            "recommendation_row",
            "content_digest",
            "wo_type",
            "source_digest",
            "assignment_basis",
        )
    }


async def _validate_pending(conn, scope, field, events, recommendation):
    task = await _task(conn, scope, field, events, recommendation["work_order_id"])
    _check(
        task["status"] == "pending"
        and not task["outcome"]
        and _task_link(task).items() <= recommendation.items(),
        "task_changed",
    )


async def _decide(conn, user, scope, field, events, cmd, now):
    actor = str(user.user_id)
    data = cmd.model_dump(mode="json")
    if isinstance(cmd, Register):
        _check(user.role == UserRole.OWNER, "owner_required", 403)
        _check(
            not events and cmd.farmer_id != cmd.agronomist_id and actor != cmd.agronomist_id,
            "registration_conflict",
        )
        # These are auth subjects, not the unrelated ids of platform.users.
        for person in (cmd.farmer_id, cmd.agronomist_id):
            if person != actor:
                _check(
                    await conn.fetchval(
                        """SELECT true FROM farm_access_grants WHERE tenant_id=$1::uuid
                         AND farm_id=$2 AND user_id=$3 AND is_active""",
                        scope[0],
                        field["farm_id"],
                        person,
                    ),
                    "farm_member_required",
                    422,
                )
        return {**data, "farm_id": field["farm_id"]}

    _check(events, "registration_required")
    enrollment = events[0]
    farmer, engineer = enrollment["farmer_id"], enrollment["agronomist_id"]
    if isinstance(cmd, Consent):
        _check(actor == farmer, "farmer_required", 403)
        _check(cmd.reviewer_id not in {farmer, engineer}, "distinct_reviewer_required", 422)
        if cmd.grant:
            _check(
                cmd.expires_at and now < cmd.expires_at <= now + timedelta(days=365),
                "finite_review_window_required",
                422,
            )
        else:
            prior = _last(events, "consent")
            _check(
                prior and prior["reviewer_id"] == cmd.reviewer_id and not cmd.expires_at,
                "consent_not_found",
            )
        return data

    if isinstance(cmd, Review):
        _check(_can_review(events, user, now), "independent_reviewer_required", 403)
        impact = _last(events, "impact")
        _check(
            await _study(conn, user, events, scope, field, impact, now) == impact["result"],
            "stale_impact",
        )
        return {**data, "impact_event_id": impact["event_id"]}

    _check(not _last(events, "impact"), "study_closed")
    recommendation = _last(events, "recommendation")
    response = _last(events, "response")
    if isinstance(cmd, Response):
        _check(actor == farmer, "farmer_required", 403)
        if cmd.decision == "accepted":
            _check(field["status"] == "active" and _in_season(field, now), "inactive_season")
        _check(
            recommendation
            and recommendation["task_id"] == str(cmd.task_id)
            and (not response or response["revision"] < recommendation["revision"]),
            "no_pending_recommendation",
        )
        # A refusal concerns the exact journal assignment. It never authorizes or
        # changes the underlying order, even after the evidence becomes stale.
        if cmd.decision == "accepted":
            await _validate_pending(conn, scope, field, events, recommendation)
        return data

    _check(
        actor == engineer and user.role == UserRole.AGRONOMIST, "assigned_agronomist_required", 403
    )
    if isinstance(cmd, Baseline):
        _check(not recommendation and not _last(events, "baseline"), "baseline_already_locked")
        left, right = cmd.baseline, cmd.control_baseline
        _check(
            left.field_id == scope[1]
            and right.field_id != scope[1]
            and left.season_id != scope[2]
            and right.season_id != cmd.control_season_id
            and max(left.observed_at, right.observed_at) < now
            and left.period_id
            and left.period_id == right.period_id
            and left.evidence_id != right.evidence_id,
            "invalid_baseline",
            422,
        )
        from core.farm_operations_ledger import resolve_report_currency

        from api.extension_withdrawals import validate_periods

        resolve_report_currency([left.currency, right.currency], None)
        prior = await _match_row(conn, user, left, field["farm_id"])
        prior_control = await _match_row(conn, user, right, field["farm_id"])
        await validate_periods(conn, (left, right), now=now)
        control = await _scope(conn, user, right.field_id, cmd.control_season_id)
        _paired_windows(prior, prior_control, field, control)
        for target in (field, control):
            _check(
                target["farm_id"] == field["farm_id"]
                and _season_has_crop(target, left.crop_id)
                and target["soil_type"] == left.soil_class == right.soil_class
                and target["irrigation_type"] == left.irrigation_method == right.irrigation_method
                and left.crop_id == right.crop_id,
                "invalid_control",
                422,
            )
        return data
    if isinstance(cmd, Recommendation):
        _check(_last(events, "baseline"), "baseline_required")
        _check(
            not recommendation
            or (
                response
                and response["revision"] > recommendation["revision"]
                and response["decision"] == "rejected"
            ),
            "intervention_already_selected",
        )
        task = await _task(conn, scope, field, events, cmd.work_order_id)
        _check(task["status"] == "pending" and not task["outcome"], "task_not_pending")
        _check(
            bool(cmd.scouting_reason) == (task["assignment_basis"] == "agronomist_scouting"),
            "scouting_reason_mismatch",
        )
        if task["assignment_basis"] == "reviewed_visit":
            data["scouting_reason"] = task["scouting_reason"]
        return {**data, **_task_link(task)}
    if isinstance(cmd, Verification):
        _check(
            response
            and response["decision"] == "accepted"
            and response["task_id"] == str(cmd.task_id)
            and not _last(events, "verification"),
            "accepted_task_required",
        )
        task = await _task(conn, scope, field, events, recommendation["work_order_id"])
        outcome = json.loads(task["outcome"] or "{}")
        _check(
            _task_link(task).items() <= recommendation.items()
            and task["status"] == "completed"
            and task["completed_at"]
            and _in_season(field, task["completed_at"])
            and response["at"] <= task["completed_at"] <= now
            and outcome.get("task_id") == str(cmd.task_id)
            and outcome.get("source") == "task_close"
            and outcome.get("recommendation_id") == task["recommendation_id"]
            and outcome.get("recorded_by")
            and outcome["recorded_by"] != actor
            and outcome.get("result") in OUTCOME_RESULTS
            and outcome.get("evidence_ref")
            and outcome["evidence_ref"] != cmd.evidence_ref,
            "independent_execution_evidence_required",
        )
        return {
            **data,
            "executor": outcome["recorded_by"],
            "outcome_digest": request_digest(outcome),
            "result": outcome["result"],
            "reported_evidence": outcome["evidence_ref"],
            "completed_at": task["completed_at"].isoformat(),
        }
    if isinstance(cmd, Impact):
        verification = _last(events, "verification")
        _check(verification and verification["decision"] == "observed", "verification_required")
        _check(
            cmd.current.observed_at >= datetime.fromisoformat(verification["completed_at"]),
            "premature_outcome",
        )
        return {**data, "result": await _study(conn, user, events, scope, field, data, now)}
    result = await resolve_observation(
        conn, cmd, tenant_id=scope[0], field_id=scope[1], season_id=scope[2], now=now
    )
    if isinstance(cmd, PestVisit) and cmd.follow_up_reason:
        baseline = _last(events, "baseline")
        _check(
            baseline
            and result["status"] == "reviewed_visit"
            and baseline["baseline"]["crop_id"] == result["crop_id"]
            and field["status"] == "active"
            and _in_season(field, now),
            "reviewed_visit_required",
        )
    return result


async def record_extension(user, req: ExtensionRequest):
    _require_enabled()
    scope = (str(user.tenant_id), req.field_id, req.season_id)
    digest = request_digest(req.model_dump(mode="json"))
    try:
        async with tenant_connection(user) as conn:
            await take_lock(
                conn,
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                request_digest(["extension", *scope]),
            )
            field = await _scope(conn, user, *scope[1:])
            events = await _history(conn, scope, field["farm_id"])
            previous = await conn.fetchrow(
                """SELECT actor_id,request_digest,revision FROM extension_events
                    WHERE tenant_id=$1::uuid AND event_id=$2::uuid""",
                scope[0],
                req.event_id,
            )
            if previous:
                _check(
                    previous["actor_id"] == str(user.user_id)
                    and previous["request_digest"] == digest,
                    "event_id_reused",
                )
                return {
                    "revision": previous["revision"],
                    "event_id": str(req.event_id),
                    "replayed": True,
                }
            _check(req.expected_revision == len(events), "stale_revision")
            now = await conn.fetchval("SELECT clock_timestamp()")
            payload = await _decide(conn, user, scope, field, events, req.extension, now)
            revision = len(events) + 1
            saved = await conn.fetchval(
                """INSERT INTO extension_events
                    (tenant_id,field_id,season_id,event_id,revision,actor_id,recorded_at,kind,request_digest,payload)
                   VALUES ($1::uuid,$2,$3,$4::uuid,$5,$6,$7,$8,$9,$10::jsonb)
                   ON CONFLICT DO NOTHING RETURNING revision""",
                *scope,
                req.event_id,
                revision,
                str(user.user_id),
                now,
                req.extension.kind,
                digest,
                json.dumps(payload, allow_nan=False),
            )
            _check(saved, "extension_duplicate")
            return {
                "revision": revision,
                "event_id": str(req.event_id),
                "replayed": False,
                "observation": payload if payload.get("execution_authorized") is False else None,
            }
    except HTTPException:
        raise
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "invalid_extension_evidence") from exc
    except Exception as exc:
        raise _db_unavailable("حفظ سجل الإرشاد", exc) from exc


async def read_extension(user, field_id, season_id):
    _require_enabled()
    _check(field_id and field_id.strip() and season_id.strip(), "field_and_season_required", 422)
    analyst = has_permission(user, Permission.ANALYTICS_VIEW) and has_permission(
        user, Permission.INSPECTION_REVIEW
    )
    _check(
        analyst or user.role == UserRole.WORKER,
        "analytics_review_required",
        403,
    )
    scope = (str(user.tenant_id), field_id, season_id)
    try:
        async with tenant_connection(user, read_only=True) as conn:
            field = await _scope(conn, user, field_id, season_id)
            events = await _history(conn, scope, field["farm_id"])
            now = await conn.fetchval("SELECT clock_timestamp()")
            consent = _active(events, now)
            actor = str(user.user_id)
            enrollment = events[0] if events else {}
            member = actor in {enrollment.get("farmer_id"), enrollment.get("agronomist_id")}
            private = {}
            if user.role == UserRole.OWNER or member:
                pending = _last(events, "recommendation")
                response = _last(events, "response")
                awaiting = pending and (not response or pending["revision"] > response["revision"])
                stale = False
                if awaiting:
                    try:
                        await _validate_pending(conn, scope, field, events, pending)
                        stale = field["status"] != "active" or not _in_season(field, now)
                    except HTTPException as exc:
                        if exc.status_code != 409:
                            raise
                        stale = True
                private = {
                    "pending_task_stale": stale,
                    "pending_task_type": pending["wo_type"] if awaiting else None,
                    "pending_scouting_reason": pending.get("scouting_reason")
                    if awaiting and not stale
                    else None,
                    "group_id": enrollment.get("group_id"),
                    "lead_farmer": enrollment.get("lead_farmer"),
                    "agronomist_id": enrollment.get("agronomist_id"),
                    "pending_task_id": pending["task_id"] if awaiting else None,
                    "decision_reason": response["reason"] if response else None,
                    "farmer_decision": response["decision"] if response else None,
                }
                if actor == enrollment.get("farmer_id"):
                    private["reviewer_id"] = consent["reviewer_id"] if consent else None
                    private["expires_at"] = consent["expires_at"] if consent else None
            if not analyst:
                _check(actor == enrollment.get("farmer_id"), "farmer_required", 403)
                return {
                    **private,
                    "revision": len(events),
                    "field_id": field_id,
                    "season_id": season_id,
                    "consent_active": bool(consent),
                    "advisory_only": True,
                }
            if events:
                _check(
                    user.role == UserRole.OWNER
                    or member
                    or (consent and consent["reviewer_id"] == actor),
                    "review_access_denied",
                    403,
                )
            impact = _last(events, "impact")
            result = None
            if impact:
                result = await _study(conn, user, events, scope, field, impact, now)
                _check(result == impact["result"], "stale_impact")
            review = _last(events, "review")
            return {
                **private,
                "field_id": field_id,
                "season_id": season_id,
                "revision": len(events),
                "advisory_only": True,
                "consent_active": bool(consent),
                "can_review": _can_review(events, user, now),
                "review_status": review["verdict"]
                if review
                else ("pending" if events else "unregistered"),
                "counts": dict(Counter(e["kind"] for e in events)),
                "impact": result,
                "events": [
                    {
                        "revision": e["revision"],
                        "event_id": e["event_id"],
                        "kind": e["kind"],
                        "recorded_at": e["at"].astimezone(UTC).isoformat(),
                    }
                    for e in events
                ],
            }
    except HTTPException:
        raise
    except (ValueError, OverflowError) as exc:
        raise HTTPException(409, "stale_extension_evidence") from exc
    except Exception as exc:
        raise _db_unavailable("قراءة سجل الإرشاد", exc) from exc
