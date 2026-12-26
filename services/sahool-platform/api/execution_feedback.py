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

نقيّ حتميّ (لا قاعدة، لا I/O) — قابل للاختبار offline؛ يستهلكه ``routers/execution_feedback``.
"""

from __future__ import annotations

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
