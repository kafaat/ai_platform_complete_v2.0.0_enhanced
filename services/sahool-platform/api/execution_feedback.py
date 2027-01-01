"""api/execution_feedback.py — رصد حلقة التنفيذ (Execution Feedback، read-only، P1)

يُغلق حلقة **Decision → Execution → Outcome** بصدق: لكلّ قرار مُدام، هل **نُفِّذ**
الأمر من دليل تنفيذ مرتبط به؟ وهل **طابقت النتيجةُ الخطّةَ** وفق قياس مستقل؟ **رصد قراءة فقط** — لا يُصدِر أمراً ولا يُعيد تنفيذاً.

حالة الحلقة (``loop_status``) لكلّ قرار:
  • ``closed_ok``           — نُفِّذ ونجحت نتيجته (حلقة مغلقة سليمة).
  • ``executed_off_plan``   — نُفِّذ لكنّ النتيجة لم تطابق الخطّة (إخفاق مقيس).
  • ``executed_unmeasured`` — نُفِّذ ولم تُقَس نتيجته بعد (needs_data للنتيجة).
  • ``execution_failed``    — سُجِّل فشل التنفيذ.
  • ``execution_unknown``   — لا قيد تنفيذ بعد (لم يُسلَّم/لم يُسجَّل — needs_data).

**نمط الصدق**: لا قيد تنفيذ ⇒ ``execution_unknown`` (لا «نُفِّذ» مفترَض)؛ لا نتيجة ⇒
``executed_unmeasured`` (لا «نجاح» مفترَض). الحالات تُشتقّ من سجلّات مُدامة فقط.
``calibrated`` غير منطبق ⇒ ``not_applicable``.

هذا الجزء نقيّ حتميّ (لا قاعدة، لا I/O) — قابل للاختبار offline؛ يستهلكه ``routers/execution_feedback``.
ويليه في الملفّ نفسه سجلّ الإرشاد الحقليّ (DOK)، وهو يقرأ القاعدة ويكتب فيها ومطفأ افتراضاً؛ وُضع هنا
لأنّه يتتبّع القرار إلى تنفيذه وأثره، وليبقى عدد وحدات المنصّة 689.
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
from core.impact_measurement import (
    ImpactObservation,
    ImpactStudy,
    evaluate_impact,
    validate_period_references,
)
from core.work_order_from_recommendation import OUTCOME_RESULTS, classify_recommendation
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StringConstraints

from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.feature_registry import is_enabled
from api.idempotency import request_digest, take_lock
from api.platform_runtime import _db_unavailable, tenant_connection
from api.task_irrigation_observations import Observation, PestVisit, SoilPlan, resolve_observation
from shared.farm_clock import farm_zone

_LOOP_AR = {
    "closed_ok": "حلقة مغلقة (نُفِّذ ونجح)",
    "executed_off_plan": "نُفِّذ لكن خالف الخطّة",
    "executed_unmeasured": "نُفِّذ ولم يُقَس بعد",
    "execution_failed": "فشل التنفيذ",
    "execution_unknown": "تنفيذ غير مُسجَّل بعد",
}
_LOOP_COLOR = {
    "closed_ok": "green",
    "executed_off_plan": "red",
    "executed_unmeasured": "amber",
    "execution_failed": "red",
    "execution_unknown": "gray",
}


def classify_loop(
    *, has_ledger: bool, execution_outcome: str | None, has_outcome: bool, outcome_success
) -> str:
    """يصنّف حالة حلقة قرار واحد من سجلّاته المُدامة — حتميّ شفّاف، لا افتراض.

    لا دليل تنفيذ نهائي ⇒ execution_unknown. فشل ⇒ execution_failed. نُفِّذ بلا نتيجة ⇒
    executed_unmeasured. نُفِّذ ونجح ⇒ closed_ok. نُفِّذ وأخفق ⇒ executed_off_plan.
    """
    if not has_ledger:
        return "execution_unknown"
    if (execution_outcome or "").lower() == "failed":
        return "execution_failed"
    if (execution_outcome or "").lower() != "executed":
        return "execution_unknown"  # acceptance/dispatch/running is not completed execution
    if not has_outcome or not isinstance(outcome_success, bool):
        return "executed_unmeasured"
    return "closed_ok" if outcome_success is True else "executed_off_plan"


def shape_execution_feedback(rows: list[dict], *, generated_at: str | None = None) -> dict:
    """يبني رصد حلقة التنفيذ من صفوف القرار المدموجة بتنفيذها/نتيجتها — نقيّ حتميّ.

    ``rows`` (best-effort، لكلّ قرار): ``decision_id``، ``decision_type``، ``field_id``،
    ``created_at``، ``execution_outcome`` (executed|failed|None)، ``executed_at``،
    ``exec_note_ar``، ``has_outcome`` (bool)، ``outcome_success`` (True|False|None).

    الناتج: ``decisions`` (لكلّ قرار loop_status + ar + color + note) + ``by_status`` +
    ``totals`` (executed/failed/measured/closed_ok) + ``closure_rate`` (closed_ok ÷ المُنفَّذة،
    None إن لا تنفيذ) + ``provenance``. صدق: لا قيد ⇒ unknown، لا نتيجة ⇒ unmeasured.
    """
    out: list[dict] = []
    by_status: dict[str, int] = {s: 0 for s in _LOOP_AR}
    executed = failed = measured = closed_ok = 0

    for r in rows or []:
        has_ledger = r.get("execution_outcome") is not None
        exec_outcome = r.get("execution_outcome")
        has_outcome = bool(r.get("has_outcome"))
        # An outcome linked only by a decision name cannot establish completed execution.
        is_executed = has_ledger and (exec_outcome or "").lower() == "executed"
        success = r.get("outcome_success") if is_executed and has_outcome else None
        if not isinstance(success, bool):
            success = None
        status = classify_loop(
            has_ledger=has_ledger,
            execution_outcome=exec_outcome,
            has_outcome=has_outcome,
            outcome_success=success,
        )
        by_status[status] += 1
        if is_executed:
            executed += 1
        if has_ledger and (exec_outcome or "").lower() == "failed":
            failed += 1
        if has_outcome and success is not None:
            measured += 1
        if status == "closed_ok":
            closed_ok += 1

        if status == "execution_unknown":
            note = "لم يتوفر دليل تنفيذ مرتبط بهذا القرار — لا يُفترَض تنفيذه."
            if r.get("execution_evidence", {}).get("status") == "unavailable":
                note = "مصدر إثبات التنفيذ المرتبط بهذا القرار غير متاح — لا يُفترَض تنفيذه."
            if r.get("execution_evidence", {}).get("status") == "no_measured_water":
                note = "اكتمل تشغيل مرتبط بهذا القرار ولم يُقَس فيه ماء — لا يُعدّ منفَّذاً."
        elif status == "executed_unmeasured":
            note = "نُفِّذ لكن لم تُقَس نتيجته بعد — لا يُفترَض نجاحه (needs_data للنتيجة)."
            if r.get("execution_evidence", {}).get("outcome_status") == "unavailable":
                note = "التطبيق المائي مثبت، لكن دليل الاستجابة الزراعية المستقلة غير متاح — لا يُفترَض نجاحها."
        else:
            note = None

        out.append(
            {
                "decision_id": r.get("decision_id"),
                "decision_type": r.get("decision_type"),
                "field_id": r.get("field_id"),
                "created_at": r.get("created_at"),
                "execution_outcome": (
                    exec_outcome if exec_outcome in {"executed", "failed"} else None
                ),
                "executed_at": r.get("executed_at"),
                "exec_note_ar": r.get("exec_note_ar"),
                "outcome_measured": has_outcome and success is not None,
                "outcome_success": success,
                "loop_status": status,
                "loop_status_ar": _LOOP_AR[status],
                "color": _LOOP_COLOR[status],
                "note_ar": note,
                **(
                    {"execution_evidence": r["execution_evidence"]}
                    if "execution_evidence" in r
                    else {}
                ),
            }
        )

    closure_rate = round(closed_ok / executed, 3) if executed else None

    return {
        "generated_at": generated_at,
        "decisions": out,
        "decision_count": len(out),
        "by_status": by_status,
        "totals": {
            "executed": executed,
            "failed": failed,
            "measured": measured,
            "closed_ok": closed_ok,
        },
        "closure_rate": closure_rate,
        "provenance": {
            "calibrated": "not_applicable",
            "note_ar": (
                "حالات الحلقة من أدلة تنفيذ ونتائج مرتبطة ومُدامة فقط؛ "
                "لا إثبات تنفيذ ⇒ unknown، لا نتيجة ⇒ unmeasured (لا "
                "افتراض نجاح). closure_rate = المغلقة بنجاح ÷ المُنفَّذة. رصد قراءة فقط لا تنفيذ."
            ),
        },
    }


def sealed_delivery(row, decision, tenant: str, state: dict, *, max_openings: int) -> dict:
    """Verify a completed sealed run without calling the learning writer or changing state.

    Use the immutable completion pointer, the booked opening rows, the authoritative plan
    and each opening's digest-bound physical receipt. A stopped run is not completion.
    """
    import json
    import math
    from datetime import UTC, datetime, timedelta

    from api.canonical_as_applied_irrigation import build_execution_receipt
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence, openings_digest
    from api.irrigation_closed_loop_runtime import (
        COMMAND_WINDOW_TOLERANCE_MINUTES,
        _plan_from_row,
        dispatched_plan_inputs,
    )
    from api.irrigation_state_guard import _as_recorded
    from shared import automatic_irrigation_run as automatic_run

    def obj(value):
        return json.loads(value) if isinstance(value, str) else value

    def time(value):
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError("completion time without zone")
        return result

    def require(condition):
        if not condition:
            raise ValueError("sealed execution evidence mismatch")

    candidate = obj(row["run_row"])
    openings, events = obj(row["openings"]), obj(row["events"])
    require(isinstance(openings, list) and 0 < len(openings) <= max_openings)
    require(isinstance(events, list) and len(events) == 1)
    event = events[0]
    pointer = event["payload"]
    require(
        set(pointer)
        == {"source", "openings", "signed_openings", "ledger_event_digest", "end_reason"}
    )
    require(event["source"] == "system" and pointer["source"] == "automatic_run")
    require(pointer["end_reason"] == automatic_run.RUN_COMPLETED)
    count = pointer["openings"]
    require(
        type(count) is int
        and type(pointer["signed_openings"]) is int
        and count == pointer["signed_openings"] == len(openings)
    )

    plan_id, did = candidate["execution_plan_id"], decision["decision_id"]
    run = state["automatic_run"]
    require(state.get("authoritative") is True and state.get("bound") is True)
    require(
        state["tenant_id"] == tenant
        and state["execution_plan_id"] == plan_id
        and state["decision_id"] == did
    )
    require(state["field_id"] == decision["field_id"] and state["season_id"])
    require(state["operation_type"] == automatic_run.OPERATION)
    require(
        run["end_reason"] == automatic_run.RUN_COMPLETED
        and type(run["opening_count"]) is int
        and run["opening_count"] == count
    )
    for key in ("execution_plan_id", "decision_id", "field_id", "dispatch_authorization_id"):
        require(run[key] == state[key])
    require(
        type(state["constraints"]["opening_count"]) is int
        and state["constraints"]["opening_count"] == count
    )
    requests = run["openings"]
    require(isinstance(requests, list) and len(requests) == count)
    require(all(type(r["run_opening"]) is int for r in requests))
    require(sorted(r["run_opening"] for r in requests) == list(range(1, count + 1)))
    require(len({r["execution_request_id"] for r in requests}) == count)
    owner_end = time(run["ended_at"])
    require(owner_end <= datetime.now(UTC))

    proved, run_ids, ledger_digests = [], [], []
    last_end = None
    margin = timedelta(minutes=COMMAND_WINDOW_TOLERANCE_MINUTES)
    for number, item in enumerate(openings, 1):
        stored, truth, booking = (item[key] for key in ("run_row", "truth_row", "booking"))
        require(type(stored["run_opening"]) is int and stored["run_opening"] == number)
        require(
            stored["tenant_id"] == tenant
            and stored["decision_id"] == did
            and stored["execution_plan_id"] == plan_id
        )
        require(
            stored["field_id"] == state["field_id"] and stored["season_id"] == state["season_id"]
        )
        require(
            stored["authorization_id"] == state["dispatch_authorization_id"]
            and stored["decision_content_digest"] == state["decision_value_digest"]
        )
        require(stored["actuator_device_id"] == run["actuator_device_id"])
        require(
            booking["run_id"] == stored["id"]
            and booking["water_ledger_event_digest"] == item["ledger_digest"]
        )
        require(
            booking["applied_depth_mm"] == item["booked_depth"]
            and booking["applied_volume_m3"] == item["booked_volume"]
        )
        require(_as_recorded(dict(stored), dict(truth)))
        plan = _plan_from_row(stored)
        require(not isinstance(plan, dict))
        # Bind the actual OPEN, not just the ordinal and the spelling of an ID. The producer's
        # receipt digest covers the command ID, controller, sequence, and observed timestamp.
        receipts = item["receipts"]
        require(isinstance(receipts, list) and len(receipts) == 1)
        receipt = receipts[0]
        receipt_id = receipt["receipt_id"]
        require(receipt_id.startswith("cmd:") and receipt_id[4:])
        require(receipt["state"] == "running" and receipt["controller_id"] == plan.controller_id)
        built = build_execution_receipt(
            tenant_id=tenant,
            field_id=plan.field_id,
            machine_id=plan.machine_id,
            controller_id=plan.controller_id,
            execution_plan_id=plan_id,
            receipt_id=receipt_id,
            state=receipt["state"],
            sequence_number=receipt["sequence_number"],
            observed_at=receipt["observed_at"],
            controller_command_digest=receipt["controller_command_digest"],
            payload_digest=receipt["payload_digest"],
        )
        require(
            built.receipt_digest == receipt["receipt_digest"]
            and built.receipt_digest in booking["truth"]["source_receipt_digests"]
        )
        signed = dispatched_plan_inputs(
            state,
            {
                "run_opening": number,
                "command_id": receipt_id[4:],
                "device_id": stored["actuator_device_id"],
                "field_id": stored["field_id"],
            },
        )
        for key in ("planned_volume_m3", "planned_depth_mm", "planned_area_ha", "run_opening"):
            require(getattr(plan, key) == signed[key])
        require(
            time(plan.planned_start_at) == time(signed["planned_start_at"])
            and time(plan.planned_end_at) == time(signed["planned_end_at"])
        )
        start, end = time(truth["actual_start_at"]), time(truth["actual_end_at"])
        require(
            time(built.observed_at) == start
            and time(plan.planned_start_at) - margin
            <= start
            < end
            <= time(plan.planned_end_at) + margin
        )
        require(end <= owner_end and (last_end is None or start >= last_end))
        last_end = end
        proved.append((plan, booking))
        run_ids.append(stored["id"])
        ledger_digests.append(item["ledger_digest"])
    require(len(set(run_ids)) == count and len(set(ledger_digests)) == count)
    require(
        time(event["occurred_at"]) == last_end
        and pointer["ledger_event_digest"] == openings_digest(ledger_digests)
    )
    evidence, _ = build_automatic_run_evidence(
        proved, signed_openings=count, end_reason=pointer["end_reason"]
    )
    require(
        all(
            math.isfinite(v) and v >= 0
            for v in (evidence.applied_volume_m3, evidence.actual_depth_mm)
        )
    )
    return {
        "source": "sealed_automatic_run/reconciled_water_ledger",
        "run_id": run_ids[0],
        "opening_run_ids": run_ids,
        "opening_count": count,
        "completion_event_id": event["event_id"],
        "execution_plan_id": plan_id,
        "season_id": state["season_id"],
        "measured_at": evidence.measured_at,
        "volume_quality": evidence.volume_quality,
        "measurement_status": "measured"
        if evidence.volume_quality == "measured_meter"
        else "derived",
        "planned_volume_m3": round(sum(plan.planned_volume_m3 for plan, _ in proved), 6),
        "applied_volume_m3": evidence.applied_volume_m3,
        "actual_depth_mm": evidence.actual_depth_mm,
        "as_applied_digest": evidence.source_digests["as_applied_digest"],
        "water_ledger_event_digest": evidence.source_digests["water_ledger_event_digest"],
    }


# ────────────────────────────────────────────────────────────────────────────
# Private field extension journal. One matched intervention per field-season.
#
# No actuator, distribution or accounting authority. The work order and its task
# stay with their owners. Scope is resolved from the server at every read/write.
# ────────────────────────────────────────────────────────────────────────────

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
    trial_arm: Literal["B", "C"] | None = None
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
    owner_economics: StrictBool = False
    current: ImpactObservation
    control: ImpactObservation


class Review(_Command):
    exposure_arm: Literal["B", "C"] | None = None
    exposure_ref: _Key | None = None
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


def extension_enabled() -> bool:
    """The journal is off by default; the shared routes ask before they look at its contract."""
    return is_enabled(_FLAG, os.getenv(_FLAG))


def _require_enabled():
    _check(extension_enabled(), "extension_disabled", 404)


def _on_the_farm(user, farm_id) -> bool:
    return allowed_on_server_farm(user, Permission.FIELD_VIEW, farm_id)


def _may_withdraw(user, events, cmd) -> bool:
    """The farmer named in the journal may always take the consent back.

    Losing access to the farm must not leave a permission nobody can end. Nothing else
    opens to them: no read, no other command.
    """
    return bool(_is_withdrawal(cmd) and events and str(user.user_id) == events[0]["farmer_id"])


def _is_withdrawal(cmd) -> bool:
    return isinstance(cmd, Consent) and not cmd.grant


def _in_the_journal(user, events) -> bool:
    """The owner, and whoever the journal names: farmer, agronomist or a chosen reviewer."""
    named = {events[0]["farmer_id"], events[0]["agronomist_id"]} | {
        e["reviewer_id"] for e in events if e["kind"] == "consent"
    }
    return user.role == UserRole.OWNER or str(user.user_id) in named


async def _scope(conn, user, field, season, *, require_farm=True):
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
        row and row["farm_id"] and (not require_farm or _on_the_farm(user, row["farm_id"])),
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


async def _check_untreated(conn, tenant, field_id, *windows):
    """Neither comparison period may contain an accepted intervention on the control.

    Both field-season identities and the days in the farm's local calendar are checked:
    a second record may have been opened over the same days. Read accepted responses
    once to evaluate the prior and current periods against the same history."""
    accepted = await conn.fetch(
        """SELECT season_id, recorded_at FROM extension_events
            WHERE tenant_id=$1::uuid AND field_id=$2
              AND kind='response' AND payload->>'decision'='accepted'""",
        tenant,
        field_id,
    )
    _check(
        not any(
            row["season_id"] == season_id or _in_season(season, row["recorded_at"])
            for row in accepted
            for season_id, season in windows
        ),
        "control_received_intervention",
        422,
    )


async def _study(conn, user, events, scope, field, after, now, *, calendar=None):
    from api.task_irrigation_observations import validate_withdrawals, validate_yield_reports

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
    if calendar is not None:
        for pair in (windows[:2], windows[2:]):
            calendar.append(
                (max(x["sowing_date"] for x in pair), min(x["season_end"] for x in pair))
            )
    # A running season still gathers yield, water and cost. Only two finished seasons compare.
    _check(
        all(window["status"] == "closed" for window in windows),
        "compared_seasons_must_be_closed",
        422,
    )
    await _check_untreated(
        conn,
        scope[0],
        study.control.field_id,
        (study.control_baseline.season_id, windows[1]),
        (study.control.season_id, windows[-1]),
    )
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
    spans = await validate_withdrawals(conn, study, now=now)
    await validate_yield_reports(
        conn, user, (study.baseline, study.control_baseline, study.current, study.control)
    )
    if after.get("owner_economics"):
        from api.farm_ledger_amounts import owner_economics

        # Only a persisted impact has a previous result. New submissions have none.
        previous = after.get("result", {}).get("owner_economics", {}).get("pump_registry")
        result["owner_economics"] = await owner_economics(
            conn,
            study,
            field["farm_id"],
            selected["task_id"],
            now,
            windows=windows,
            meter_spans=spans,
            recorded_pump_sha256=previous.get("sha256") if previous else None,
        )
    return result


async def _still_as_recorded(
    conn, user, events, scope, field, impact, now, *, calendar=None
) -> bool:
    """Whether today's records still give the comparison that was recorded.

    A later edit of the field, the season or the task does not erase a finished study: the
    stored result stays readable and is marked, and nobody can approve it until it matches.
    """
    try:
        current = await _study(conn, user, events, scope, field, impact, now, calendar=calendar)
        recorded = impact["result"]
        # A derived ratio was absent in R9. Still compare every original amount and digest.
        old = recorded.get("owner_economics", {}).get("task_bookings", [])
        new = current.get("owner_economics", {}).get("task_bookings", [])
        if old and all("booked_return_on_cost_pct" not in item for item in old):
            for item in new:
                item.pop("booked_return_on_cost_pct", None)
        return current == recorded
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise
    except (ValueError, OverflowError):
        pass
    return False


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


async def _exposure_current(conn, user, scope, events, now):
    from api.task_irrigation_observations import coverage_current

    sensor = _last(events, "sensor_coverage")
    task = _last(events, "recommendation")
    return bool(
        sensor
        and task
        and sensor.get("covered") is True
        and sensor["revision"] < task["revision"]
        and await coverage_current(conn, sensor, scope, now, user)
    )


async def _decide(conn, user, scope, field, events, cmd, now):
    actor = str(user.user_id)
    data = cmd.model_dump(mode="json")
    if isinstance(cmd, Register):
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

    enrollment = events[0]
    farmer, engineer = enrollment["farmer_id"], enrollment["agronomist_id"]
    if isinstance(cmd, Consent):
        # The owner may end a consent for a farmer who no longer can, never give one.
        _check(
            actor == farmer or (not cmd.grant and user.role == UserRole.OWNER),
            "farmer_required",
            403,
        )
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
                prior
                and prior["grant"]
                and prior["reviewer_id"] == cmd.reviewer_id
                and not cmd.expires_at,
                "consent_not_found",
            )
        return data

    if isinstance(cmd, Review):
        _check(_can_review(events, user, now), "independent_reviewer_required", 403)
        impact = _last(events, "impact")
        _check(
            await _still_as_recorded(conn, user, events, scope, field, impact, now),
            "stale_impact",
        )
        if cmd.exposure_ref or cmd.exposure_arm:
            _check(
                cmd.verdict == "reviewed"
                and cmd.exposure_ref
                and cmd.exposure_arm
                and cmd.exposure_arm == enrollment.get("trial_arm")
                and await _exposure_current(conn, user, scope, events, now),
                "current_exposure_evidence_required",
                422,
            )
            data["exposure_consent_id"] = _active(events, now)["event_id"]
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

        from api.task_irrigation_observations import validate_periods, validate_yield_reports

        validate_period_references(left, right)
        resolve_report_currency([left.currency, right.currency], None)
        prior = await _match_row(conn, user, left, field["farm_id"])
        prior_control = await _match_row(conn, user, right, field["farm_id"])
        await validate_periods(conn, (left, right), now=now)
        await validate_yield_reports(conn, user, (left, right))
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
        await _check_untreated(
            conn,
            scope[0],
            right.field_id,
            (right.season_id, prior_control),
            (cmd.control_season_id, control),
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
        conn, cmd, tenant_id=scope[0], field_id=scope[1], season_id=scope[2], now=now, user=user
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
    # Keep pre-upgrade retries byte-compatible without dropping existing null fields.
    document = req.model_dump(mode="json")
    command = document["extension"]
    for key in ("trial_arm", "seasonal_budget", "owner_economics", "exposure_ref", "exposure_arm"):
        if not command.get(key):
            command.pop(key, None)
    digest = request_digest(document)
    try:
        async with tenant_connection(user) as conn:
            await take_lock(
                conn,
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                request_digest(["extension", *scope]),
            )
            field = await _scope(conn, user, *scope[1:], require_farm=False)
            events = await _history(conn, scope, field["farm_id"])
            _check(
                _on_the_farm(user, field["farm_id"]) or _may_withdraw(user, events, req.extension),
                "extension_scope_not_found",
                404,
            )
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
            # Asked before the revision: whoever the journal does not name gets one answer,
            # with or without a journal.
            if isinstance(req.extension, Register):
                _check(user.role == UserRole.OWNER, "owner_required", 403)
            else:
                _check(events and _in_the_journal(user, events), "registration_required")
            # Ending a consent is always safe, and who lost the farm can't read the revision.
            _check(
                req.expected_revision == len(events) or _is_withdrawal(req.extension),
                "stale_revision",
            )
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


async def _owner_cohort(conn, user, farm_id, group_id, now):
    from core.impact_measurement import summarize_cohort

    tenant = str(user.tenant_id)
    rows = await conn.fetch(
        """SELECT field_id, season_id FROM extension_events
           WHERE tenant_id=$1::uuid AND kind='register'
             AND payload->>'farm_id'=$2 AND payload->>'group_id'=$3
           ORDER BY field_id, season_id LIMIT 101""",
        tenant,
        farm_id,
        group_id,
    )
    if len(rows) > 100:
        return None  # Never present a truncated cohort as the complete group.
    journals = []
    for row in rows:
        scope = tenant, row["field_id"], row["season_id"]
        try:
            field = await _scope(conn, user, *scope[1:])
            if field["farm_id"] != farm_id:
                return None
            history = await _history(conn, scope, farm_id)
        except HTTPException as exc:
            if exc.status_code not in (403, 404):
                raise
            return None
        impact = _last(history, "impact")
        calendar = []
        review = _last(history, "review")
        consent = _active(history, now)
        exposure_current = bool(
            review
            and review.get("exposure_ref")
            and consent
            and consent["reviewer_id"] == review["actor"]
            and consent["event_id"] == review.get("exposure_consent_id")
            and await _exposure_current(conn, user, scope, history, now)
        )
        journals.append(
            dict(
                row,
                tenant_id=tenant,
                farm_id=farm_id,
                events=history,
                exposure_current=exposure_current,
                calendar=calendar,
                impact_evidence_current=bool(impact)
                and await _still_as_recorded(
                    conn, user, history, scope, field, impact, now, calendar=calendar
                ),
            )
        )
    return summarize_cohort(
        journals, tenant_id=tenant, farm_id=farm_id, group_id=group_id, role=user.role.value
    )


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
        async with tenant_connection(user, read_only=True, consistent_snapshot=True) as conn:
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
                # Both may end the consent, and must name the reviewer it was given to.
                if user.role == UserRole.OWNER or actor == enrollment.get("farmer_id"):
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
            unchanged = impact and await _still_as_recorded(
                conn, user, events, scope, field, impact, now
            )
            review = _last(events, "review")
            if (
                unchanged
                and _can_review(events, user, now)
                and enrollment.get("trial_arm")
                and await _exposure_current(conn, user, scope, events, now)
            ):
                private["reviewable_arm"] = enrollment["trial_arm"]
            public_result = dict(impact["result"]) if impact else None
            if user.role == UserRole.OWNER and enrollment:
                if enrollment.get("group_id"):
                    private["cohort"] = await _owner_cohort(
                        conn, user, field["farm_id"], enrollment["group_id"], now
                    )
                soil = _last(events, "soil_plan")
                if soil and soil.get("seasonal_plan"):
                    # Preserve the historical event, but only serve a still-supported plan.
                    try:
                        reference = SoilPlan.model_validate(
                            {key: soil[key] for key in SoilPlan.model_fields if key in soil}
                        )
                        latest = await resolve_observation(
                            conn,
                            reference,
                            tenant_id=scope[0],
                            field_id=field_id,
                            season_id=season_id,
                            now=now,
                        )
                    except ValueError:
                        latest = None
                    if latest and all(soil.get(key) == value for key, value in latest.items()):
                        private["seasonal_plan"] = soil["seasonal_plan"]
            elif public_result:
                public_result.pop("owner_economics", None)
            return {
                **private,
                "field_id": field_id,
                "season_id": season_id,
                "revision": len(events),
                "advisory_only": True,
                "consent_active": bool(consent),
                "can_review": bool(unchanged) and _can_review(events, user, now),
                "review_status": review["verdict"]
                if review
                else ("pending" if events else "unregistered"),
                "counts": dict(Counter(e["kind"] for e in events)),
                "impact": public_result,
                "impact_evidence_current": bool(unchanged) if impact else None,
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
