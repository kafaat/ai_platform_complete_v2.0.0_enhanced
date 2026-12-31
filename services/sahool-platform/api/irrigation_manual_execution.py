"""IRR-X1.2 governed manual irrigation execution lifecycle.

Keeps recommendation, approval, execution, confirmation, as-applied truth and
ledger reconciliation as distinct legal states. No vendor adapter is required.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class ManualExecutionState(StrEnum):
    RECOMMENDED = "recommended"
    APPROVED = "approved"
    STARTED = "started"
    STOPPED = "stopped"
    CONFIRMED = "confirmed"
    VERIFIED = "verified"
    RECONCILED = "reconciled"
    CANCELLED = "cancelled"


class ManualExecutionMode(StrEnum):
    RECOMMENDATION_ONLY = "recommendation_only"
    MANUAL_ESTIMATED = "manual_estimated"
    MANUAL_MEASURED = "manual_measured"


ALLOWED_TRANSITIONS: dict[ManualExecutionState, set[ManualExecutionState]] = {
    ManualExecutionState.RECOMMENDED: {
        ManualExecutionState.APPROVED,
        ManualExecutionState.CANCELLED,
    },
    ManualExecutionState.APPROVED: {ManualExecutionState.STARTED, ManualExecutionState.CANCELLED},
    ManualExecutionState.STARTED: {ManualExecutionState.STOPPED},
    ManualExecutionState.STOPPED: {ManualExecutionState.CONFIRMED, ManualExecutionState.CANCELLED},
    ManualExecutionState.CONFIRMED: {ManualExecutionState.VERIFIED},
    ManualExecutionState.VERIFIED: {ManualExecutionState.RECONCILED},
    ManualExecutionState.RECONCILED: set(),
    ManualExecutionState.CANCELLED: set(),
}


class ManualRecommendationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str
    tenant_id: str
    field_id: str
    season_id: str
    system_id: str
    recommendation_id: str
    recommendation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    mode: ManualExecutionMode
    target_depth_mm: float = Field(gt=0)
    target_volume_m3: float = Field(gt=0)
    nominal_flow_m3_h: float | None = Field(default=None, gt=0)
    valid_from: datetime
    valid_until: datetime
    created_by: str

    @model_validator(mode="after")
    def validate_mode(self) -> ManualRecommendationInput:
        if self.valid_until <= self.valid_from:
            raise ValueError("EXECUTION_WINDOW_INVALID")
        if self.mode == ManualExecutionMode.MANUAL_ESTIMATED and self.nominal_flow_m3_h is None:
            raise ValueError("NOMINAL_FLOW_REQUIRED_FOR_ESTIMATED_MODE")
        return self


class ManualExecutionConfirmation(BaseModel):
    # A meter reading or flow of ±inf passed every bound (inf > 0) and failed in PostgreSQL as a
    # 500; every measurement must be a finite number (refused as 422 at the request boundary).
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    started_at: datetime
    stopped_at: datetime
    completion_ratio: float = Field(gt=0, le=1)
    meter_start_m3: float | None = Field(default=None, ge=0)
    meter_end_m3: float | None = Field(default=None, ge=0)
    measured_flow_m3_h: float | None = Field(default=None, gt=0)
    estimated_flow_m3_h: float | None = Field(default=None, gt=0)
    manual_volume_m3: float | None = Field(default=None, gt=0)
    interruptions_minutes: float = Field(default=0, ge=0)
    pressure_bar: float | None = Field(default=None, ge=0)
    evidence_digests: list[str] = Field(default_factory=list)
    notes: str | None = None
    # IRRIGATION-MANUAL-DEVIATION-UNEXPLAINED-01: required when |actual − target| / target exceeds
    # DEVIATION_REASON_TOLERANCE (owner decision 2026-10-06: 15%).
    deviation_reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_confirmation(self) -> ManualExecutionConfirmation:
        if self.stopped_at <= self.started_at:
            raise ValueError("EXECUTION_TIME_WINDOW_INVALID")
        if (self.meter_start_m3 is None) != (self.meter_end_m3 is None):
            raise ValueError("METER_READING_PAIR_REQUIRED")
        if self.meter_start_m3 is not None and self.meter_end_m3 is not None:
            if self.meter_end_m3 < self.meter_start_m3:
                raise ValueError("METER_READING_REGRESSION")
        # Interruptions that swallow the run contradict a measured flow: water ran, so the volume
        # is unknown and must not settle as a proven zero.
        running = self.stopped_at - self.started_at - timedelta(minutes=self.interruptions_minutes)
        by_flow = self.measured_flow_m3_h is not None and self.meter_start_m3 is None
        if running < timedelta(0) or (by_flow and not running):
            raise ValueError("INTERRUPTIONS_EXCEED_RUNTIME")
        for digest in self.evidence_digests:
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                raise ValueError("INVALID_EVIDENCE_DIGEST")
        return self


class ManualAsAppliedResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str
    mode: ManualExecutionMode
    quality: str
    actual_runtime_h: float
    actual_volume_m3: float
    actual_depth_mm: float
    completion_ratio: float
    completion_ratio_applied: bool
    target_depth_mm: float
    deviation_pct: float | None
    deviation_reason: str | None
    ledger_eligible: bool
    blocking_reasons: list[str]
    as_applied_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ManualConfirmationResult(ManualAsAppliedResult):
    """The confirm response: the as-applied truth plus what DECISION-01 did to the reservation.

    ``aquifer_settlement`` is not part of the as-applied digest and is never stored in
    ``as_applied`` (outcome measurement re-derives that digest over every stored key); it is
    recorded on the append-only confirm event.
    """

    aquifer_settlement: dict[str, Any] | None = None
    # What no longer matched the approval when the real use was recorded (ADR-0046); the same
    # names are on the confirm event's ``plan_recheck``.
    plan_violations: list[str] = Field(default_factory=list)


# Owner decision (2026-10-06): an execution deviating more than 15% from the planned depth must
# carry a stated reason — the same tolerance as the controller path's variance gate.
DEVIATION_REASON_TOLERANCE = 0.15


class DeviationReasonRequired(ValueError):
    """Confirmation refused: the deviation exceeds the tolerance and no reason was given."""


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def transition_manual_execution(
    current: ManualExecutionState, target: ManualExecutionState
) -> ManualExecutionState:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise ValueError(f"INVALID_MANUAL_EXECUTION_TRANSITION:{current.value}->{target.value}")
    return target


def derive_manual_as_applied(
    recommendation: ManualRecommendationInput,
    confirmation: ManualExecutionConfirmation,
) -> ManualAsAppliedResult:
    runtime_h = (confirmation.stopped_at - confirmation.started_at).total_seconds() / 3600.0
    runtime_h = max(0.0, runtime_h - confirmation.interruptions_minutes / 60.0)
    blockers: list[str] = []
    quality = "estimated"
    volume: float | None = None

    if confirmation.meter_start_m3 is not None and confirmation.meter_end_m3 is not None:
        volume = confirmation.meter_end_m3 - confirmation.meter_start_m3
        quality = "measured_meter"
    elif confirmation.measured_flow_m3_h is not None:
        volume = confirmation.measured_flow_m3_h * runtime_h
        quality = "measured_flow"
    elif confirmation.manual_volume_m3 is not None:
        volume = confirmation.manual_volume_m3
        quality = "operator_declared"
        blockers.append("OPERATOR_DECLARED_VOLUME_REQUIRES_INDEPENDENT_MEASUREMENT")
    elif confirmation.estimated_flow_m3_h is not None:
        volume = confirmation.estimated_flow_m3_h * runtime_h
        quality = "estimated"
    elif recommendation.nominal_flow_m3_h is not None:
        volume = recommendation.nominal_flow_m3_h * runtime_h
        quality = "estimated_nominal"
    else:
        blockers.append("NO_VOLUME_EVIDENCE")
        volume = 0.0

    # MANUAL-COMPLETION-RATIO-SCALES-MEASURED-VOLUME-01: النسبةُ تقديرُ المشغِّل، فلا تمسّ حجماً هو نفسُه
    # مشاهدة. قراءةُ العدّاد وحاصلُ التدفّق المقيس في زمن التشغيل الصافي (الانقطاعاتُ مطروحةٌ أعلاه) والحجمُ
    # المُعلَن تبقى كما هي؛ والنسبة تصحّح التقديرَين المبنيَّين على تدفّقٍ غير مقيس فقط. كان الضربُ عامّاً،
    # فقراءةُ عدّادٍ بـ0.5 تُنصَّف وتبقى «measured_meter» مؤهَّلةً للدفتر.
    # لا تقديرَ يُحجَّم حين لا دليلَ حجمٍ أصلاً (الصفر المُعلَن مع NO_VOLUME_EVIDENCE) — مراجعة Copilot.
    completion_ratio_applied = (
        quality in ("estimated", "estimated_nominal") and "NO_VOLUME_EVIDENCE" not in blockers
    )
    if completion_ratio_applied:
        volume *= confirmation.completion_ratio
    area_ha = recommendation.target_volume_m3 / (recommendation.target_depth_mm * 10.0)
    depth = volume / (area_ha * 10.0) if area_ha > 0 else 0.0
    measured = quality.startswith("measured")
    ledger_eligible = measured and not blockers and volume > 0
    if recommendation.mode == ManualExecutionMode.MANUAL_MEASURED and not measured:
        blockers.append("MEASURED_MODE_REQUIRES_MEASURED_EVIDENCE")
        ledger_eligible = False

    target = float(recommendation.target_depth_mm)
    deviation = (depth - target) / target if target > 0 else None
    reason = (confirmation.deviation_reason or "").strip() or None
    if deviation is not None and abs(deviation) > DEVIATION_REASON_TOLERANCE and reason is None:
        raise DeviationReasonRequired(
            f"DEVIATION_REASON_REQUIRED:{deviation:+.1%} exceeds ±{DEVIATION_REASON_TOLERANCE:.0%}"
        )

    body = {
        "execution_id": recommendation.execution_id,
        "mode": recommendation.mode.value,
        "quality": quality,
        "actual_runtime_h": round(runtime_h, 4),
        "actual_volume_m3": round(volume, 3),
        "actual_depth_mm": round(depth, 4),
        "completion_ratio": confirmation.completion_ratio,
        "completion_ratio_applied": completion_ratio_applied,
        "target_depth_mm": round(target, 4),
        "deviation_pct": None if deviation is None else round(deviation, 4),
        "deviation_reason": reason,
        "ledger_eligible": ledger_eligible,
        "blocking_reasons": sorted(set(blockers)),
    }
    return ManualAsAppliedResult(**body, as_applied_digest=_digest(body))


# IRRIGATION-MANUAL-EXECUTION-NOT-RECHECKED-AT-ACTION-01 — owner decision (2026-10-06): the approved
# decision IS the authorization. At start and again at confirm the platform re-reads the live plan
# state from decision-service; any change fails closed. No separate dispatch authorization for the
# manual path (that would mix manual confirmation with machine-dispatch authorization).
def approved_plan_violations(
    row: dict[str, Any],
    state: dict[str, Any],
    *,
    now: datetime,
    executed_from: datetime | None = None,
    executed_until: datetime | None = None,
) -> list[str]:
    """Everything in the live plan state that differs from what the manual execution was
    approved as, most fundamental first.

    ``row`` is the local manual execution; ``state`` is decision-service's
    ``GET /v1/execution-plans/{id}``. At start the window is checked against ``now``; at confirm
    the EXECUTED times are compared with the approved window. A state that is not authoritative,
    or that belongs to another plan or decision, says nothing further and ends the list.
    """
    if state.get("status") != "ok" or state.get("authoritative") is not True:
        return ["APPROVED_PLAN_STATE_NOT_AUTHORITATIVE"]
    if state.get("execution_plan_id") != row.get("execution_plan_id"):
        return ["APPROVED_PLAN_IDENTITY_MISMATCH"]
    if state.get("decision_id") != row.get("decision_id"):
        return ["APPROVED_DECISION_IDENTITY_MISMATCH"]
    found: list[str] = []
    if state.get("plan_digest") != row.get("plan_digest"):
        found.append("APPROVED_PLAN_DIGEST_CHANGED")
    if state.get("review_state") != "approved":
        found.append("APPROVAL_WITHDRAWN")
    if not state.get("decision_value_digest") or state.get("decision_value_digest") != state.get(
        "current_decision_value_digest"
    ):
        found.append("APPROVED_DECISION_VERSION_CHANGED")
    if state.get("bound") is not True:
        found.append("APPROVED_PLAN_NOT_BOUND")
    valid_from, valid_until = row.get("valid_from"), row.get("valid_until")
    if executed_from is None and executed_until is None:
        if valid_until is None or valid_until <= now:
            found.append("EXECUTION_WINDOW_EXPIRED")
        elif valid_from is not None and now < valid_from:
            found.append("EXECUTION_WINDOW_NOT_OPEN")
    elif valid_from is None or valid_until is None:
        found.append("EXECUTION_WINDOW_UNKNOWN")
    elif executed_from is None or executed_until is None:
        found.append("EXECUTED_TIMES_REQUIRED")
    elif executed_from < valid_from or executed_until > valid_until:
        found.append("EXECUTED_OUTSIDE_APPROVED_WINDOW")
    # The local projection is not the authority for the execution window. v190
    # checks those columns at INSERT, but its UPDATE guard protects only the
    # four provenance identifiers. Re-read the owner fields before any action.
    if state.get("operation_type") != "manual_irrigation":
        found.append("APPROVED_PLAN_OPERATION_MISMATCH")
    if state.get("plan_state") != "planned":
        found.append("APPROVED_PLAN_STATE_MISMATCH")
    try:
        owner_from = datetime.fromisoformat(state["planned_start"])
        owner_until = datetime.fromisoformat(state["planned_end"])
    except (KeyError, TypeError, ValueError):
        return [*found, "APPROVED_PLAN_WINDOW_UNVERIFIED"]
    if (
        owner_from.utcoffset() is None
        or owner_until.utcoffset() is None
        or owner_until <= owner_from
    ):
        found.append("APPROVED_PLAN_WINDOW_UNVERIFIED")
    elif (valid_from, valid_until) != (owner_from, owner_until):
        found.append("APPROVED_PLAN_WINDOW_MISMATCH")
    return found


def approved_plan_violation(
    row: dict[str, Any], state: dict[str, Any], **window: Any
) -> str | None:
    """The first of :func:`approved_plan_violations`, or None: why a start is refused."""
    return next(iter(approved_plan_violations(row, state, **window)), None)


# DECISION-01: an execution that legally started drew real water, and no later change to its plan,
# approval or window undraws it. At confirm these are recorded beside the use, never a refusal.
# Any other name refuses (ADR-0046 decides each one): the plan or decision is not proven to be the
# execution's own, or the request is incomplete.
CONFIRM_RECORDED_VIOLATIONS = frozenset(
    {
        "APPROVED_PLAN_DIGEST_CHANGED",
        "APPROVAL_WITHDRAWN",
        "APPROVED_DECISION_VERSION_CHANGED",
        "APPROVED_PLAN_NOT_BOUND",
        "EXECUTED_OUTSIDE_APPROVED_WINDOW",
        "APPROVED_PLAN_OPERATION_MISMATCH",
        "APPROVED_PLAN_STATE_MISMATCH",
        "APPROVED_PLAN_WINDOW_UNVERIFIED",
        "APPROVED_PLAN_WINDOW_MISMATCH",
    }
)
# The form fills the reported times from the recorded start and stop, cut to the minute; the margin
# also covers a button pressed late and clock skew, and catches a wrong hour, day or time zone.
EXECUTED_TIMES_TOLERANCE = timedelta(minutes=15)


def executed_times_contradict_run(row: Any, executed_from: datetime, executed_until: datetime):
    """The reported run must lie inside the recorded start and stop (± the tolerance)."""
    started, stopped = row.get("started_at"), row.get("stopped_at")
    return (
        started is None
        or stopped is None
        or executed_from < started - EXECUTED_TIMES_TOLERANCE
        or executed_until > stopped + EXECUTED_TIMES_TOLERANCE
    )


class ApprovedPlanRefused(Exception):  # noqa: N818 — a refusal with a named reason, not a fault
    """The live approved-plan re-check refused the action; ``str(exc)`` is the named reason, and
    ``detail`` what the route answers: for advice that no longer holds, with words for a person."""

    def __init__(self, reason: str, *, status_code: int = 409, detail: Any = None) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.detail = detail or reason


# The states that ask decision-service about the plan. A stop or a cancellation asks nothing.
_ASKS_THE_PLAN = frozenset(
    {
        ManualExecutionState.RECOMMENDED,
        ManualExecutionState.APPROVED,
        ManualExecutionState.STARTED,
        ManualExecutionState.CONFIRMED,
    }
)


async def _decision_cites_advice(state: dict[str, Any], tenant_id: str) -> bool:
    """Whether the plan's decision is known to cite advice, from a decision-service too old to say
    so with the plan. It lists the newest 200 decisions of a field; one it does not list, or a list
    it does not give, tells nothing. An answer that is no such list raises."""
    from fastapi import HTTPException

    from api.decision_service_client import decision_get_json
    from shared.ai.advice_audit_receipt import RECEIPT_KEY

    params = {"field_id": state.get("field_id"), "limit": 200}
    try:
        listed = await decision_get_json("/v1/decisions", tenant_id=tenant_id, params=params)
    except HTTPException:
        return False
    for decision in listed["decisions"]:
        if decision["decision_id"] == state.get("decision_id"):
            value = decision["decision_value"]
            value = json.loads(value) if isinstance(value, str) else value
            return value is not None and value.get(RECEIPT_KEY) is not None
    return False


async def _advice_refusal(
    conn: Any, state: dict[str, Any], tenant_id: str, *, starting: bool
) -> str | None:
    """Why the advice behind an approved plan may no longer be acted on, or ``None`` (ADR-0055).

    A manual run asks for no execution request, so it is asked here: decision-service says what it
    refuses, and names the receipt whose field only the platform sees. ``CHECK_UNAVAILABLE`` when
    that cannot be read. The caller's transaction outlives the failed read. ``starting`` is false
    for a run that is over: the farm's own age of advice was asked before its start (ADR-0064).
    """
    from api.decision_service_client import asked_advice_refusal
    from shared.ai.advice_audit_receipt import CHECK_UNAVAILABLE

    try:
        if "advice_check" not in state:
            return CHECK_UNAVAILABLE if await _decision_cites_advice(state, tenant_id) else None
        refusal, question = (state["advice_check"][key] for key in ("refusal", "question"))
        if refusal is not None:
            return refusal if isinstance(refusal, str) and refusal else CHECK_UNAVAILABLE
        if question is None:
            return None
        async with conn.transaction():
            return await asked_advice_refusal(conn, question, tenant_id, starting=starting)
    except Exception:  # noqa: BLE001 -- whatever went wrong, nobody said that the advice holds
        return CHECK_UNAVAILABLE


def _refuse_advice(reason: str) -> None:
    from api.decision_service_client import advice_refusal_detail
    from shared.ai.advice_audit_receipt import CHECK_UNAVAILABLE

    if reason == CHECK_UNAVAILABLE:
        raise ApprovedPlanRefused(reason, status_code=503)
    detail = advice_refusal_detail(reason)
    raise ApprovedPlanRefused(detail["reason"], detail=detail)


async def live_plan_recheck(
    row: Any,
    tenant_id: str,
    *,
    fetch_state: Any,
    conn: Any,
    target: ManualExecutionState,
    executed_from: datetime | None = None,
    executed_until: datetime | None = None,
) -> dict[str, Any]:
    """Re-read the approved plan from decision-service at the moment of action and fail closed.

    The decision-service verdict is the authorization; an unreachable or mirror-mode service
    refuses the action (no local default). ``fetch_state(plan_id, tenant_id=...)`` raises an
    exception carrying ``status_code`` when the service refuses. Returns what was read, recorded
    on the lifecycle event as evidence, with the ``violations`` a confirm records instead of
    refusing. A confirm whose reported times contradict the recorded run is refused, so that a
    typing error is corrected before anything is booked.

    ``target`` is the state asked for. A run is created (``recommended``), approved and started only
    while the advice behind its plan holds; the rest is asked at start and at confirm. ``{}`` for a
    transition that asks nothing, or of which nothing is kept.
    """
    if target not in _ASKS_THE_PLAN:
        return {}
    try:
        state = await fetch_state(row["execution_plan_id"], tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 — any failure to read the live state refuses the action
        code = getattr(exc, "status_code", None)
        raise ApprovedPlanRefused(
            "APPROVED_PLAN_NOT_FOUND" if code == 404 else "APPROVED_PLAN_RECHECK_UNAVAILABLE"
        ) from exc
    from datetime import UTC

    over = target == ManualExecutionState.CONFIRMED
    void = await _advice_refusal(conn, state, tenant_id, starting=not over)
    if void and not over:
        _refuse_advice(void)
    if target in (ManualExecutionState.RECOMMENDED, ManualExecutionState.APPROVED):
        return {}
    violations = approved_plan_violations(
        dict(row),
        state,
        now=datetime.now(UTC),
        executed_from=executed_from,
        executed_until=executed_until,
    )
    confirming = executed_from is not None and executed_until is not None
    for violation in violations:
        if not confirming or violation not in CONFIRM_RECORDED_VIOLATIONS:
            raise ApprovedPlanRefused(violation)
    if confirming and executed_times_contradict_run(dict(row), executed_from, executed_until):
        raise ApprovedPlanRefused("EXECUTED_TIMES_CONTRADICT_RECORDED_RUN")
    evidence = (
        "execution_plan_id",
        "plan_digest",
        "decision_value_digest",
        "review_state",
        "operation_type",
        "plan_state",
        "planned_start",
        "planned_end",
    )
    # Water that ran on advice that no longer holds is recorded with the reason, never refused.
    violations += [void] if void else []
    return {**{key: state.get(key) for key in evidence}, "violations": violations}


class ManualExecutionConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: ManualExecutionConfirmation
    recovery_farm_id: str | None = Field(None, min_length=1, max_length=50)
    recovery_field_id: str | None = Field(None, min_length=1, max_length=50)


# ── DECISION-01 (owner, 2026-12-23): manual irrigation reserves and settles water ─────────────
# A manual execution on a well field reserves its planned volume through the SAME reservation
# authority as automatic irrigation (``reserve_authoritative_intent``: activation gate, hydraulic
# capacity, shared-aquifer share under the aquifer lock) and settles through the SAME
# ``settle_aquifer_reservation`` (v298 books the proven use into the budget). Nothing here is a
# second reservation path or a second water ledger: the reservation rows are linked to the
# execution by ``execution_ref_type='manual_execution'`` and ``execution_ref_id=execution_id``.
#
#   approve  → reserve the planned volume over the remaining approved window (well fields)
#   start    → the reservation becomes ``active``; no live reservation ⇒ the start is refused
#   confirm  → measured volume ⇒ settle (remainder released; overrun booked and flagged);
#              estimated volume ⇒ provisional: no booking, the reservation stays held;
#              use no settlement booked stays subtracted from the aquifer's balance
#   cancel   → before start, the reservation is released; after start, settlement is required
#   no stop  → the reservation stays ``active`` and counted (budgeted rows never expire)
MANUAL_RESERVATION_REF_TYPE = "manual_execution"
MANUAL_RESERVATION_MODEL_VERSION = "manual-irrigation-reservation/1"
MEASURED_QUALITIES = frozenset({"measured_meter", "measured_flow"})


class ManualReservationRefused(Exception):  # noqa: N818 — a refusal with a named reason
    """The manual reservation step refused; ``str(exc)`` is the named reason.

    ``status_code`` is the HTTP status the route answers with (409 unless stated).
    """

    def __init__(self, reason: str, status_code: int = 409) -> None:
        super().__init__(reason)
        self.status_code = status_code


class ManualExecutionTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_state: ManualExecutionState
    # DECISION-01: approve may name the aquifer budget digest the plan was made from; without it
    # the current approved budget is read at reservation and recorded as such.
    aquifer_budget_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # DECISION-01 emergency exception: a documented start of a well field without a live
    # reservation. Recorded on the start event; its use is reconciled, never booked silently.
    # Stripped before its length is checked: a blank reason documents nothing.
    emergency_reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=500)]
        | None
    ) = None


def manual_reservation_window(row: Any, now: datetime) -> tuple[datetime, datetime, Decimal]:
    """The reserved interval and flow: the remaining approved window carries the planned volume.

    The flow is the planned volume spread over the window, rounded UP to the column's precision,
    so the reserved volume is never below the plan (and exceeds it by < 1e-4 m³/h × window).
    """
    from api.irrigation_authoritative_reservation import flow_over_window

    start = max(now, row["valid_from"])
    end = row["valid_until"]
    if end <= start:
        raise ManualReservationRefused("EXECUTION_WINDOW_EXPIRED")
    return start, end, flow_over_window(row["target_volume_m3"], start, end)


async def reserve_manual_execution(
    conn: Any,
    *,
    tenant_id: str,
    row: Any,
    now: datetime,
    aquifer_budget_digest: str | None = None,
    activation_guard: Any = None,
) -> dict[str, Any]:
    """Reserve a well field's planned manual volume through the governed reservation entry point.

    ``aquifer_budget_digest`` is the digest the plan was made from. The manual plan readback does
    not carry one yet (IRRIGATION-MANUAL-READBACK-LACKS-HYDRAULIC-TARGET-AND-BUDGET-DIGEST-01), so
    without it the current approved budget is read here and its digest recorded as
    ``read_at_reservation``; the resolver re-verifies it under the aquifer lock either way.
    """
    from uuid import UUID

    from api.irrigation_authoritative_reservation import (
        ExecutionReservationPort,
        reserve_field_volume,
    )

    start, end, flow = manual_reservation_window(row, now)
    return await reserve_field_volume(
        conn,
        tenant_id=str(tenant_id),
        field_id=row["field_id"],
        start=start,
        end=end,
        flow=flow,
        execution_ref_type=MANUAL_RESERVATION_REF_TYPE,
        execution_ref_id=str(row["execution_id"]),
        correlation_id=UUID(str(row["execution_id"])),
        calculation_model_version=MANUAL_RESERVATION_MODEL_VERSION,
        # Manual irrigation is not a machine dispatch (owner decision 2026-10-06): no outbox
        # intent is written and no execution request is created.
        execution_port=ExecutionReservationPort("manual-execution"),
        refusal=ManualReservationRefused,
        reason_prefix="AQUIFER_MANUAL",
        aquifer_budget_digest=aquifer_budget_digest,
        activation_guard=activation_guard,
    )


async def _manual_reservations(conn: Any, tenant_id: str, execution_id: str) -> list[Any]:
    from api.irrigation_authoritative_reservation import execution_reservations

    return await execution_reservations(
        conn,
        tenant_id=str(tenant_id),
        execution_ref_type=MANUAL_RESERVATION_REF_TYPE,
        execution_ref_id=str(execution_id),
    )


def _charged(rows: list[Any]) -> Any | None:
    charged = [r for r in rows if r["shared_resource_id"]]
    if len(charged) > 1:
        raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_AMBIGUOUS")
    return charged[0] if charged else None


async def activate_manual_reservation(
    conn: Any, *, tenant_id: str, execution_id: str, now: datetime, row: Any
) -> dict[str, Any]:
    """At start: the execution's aquifer-charged reservation must be live; it becomes ``active``.

    No reservation (or one never charged to the aquifer) refuses with
    ``AQUIFER_MANUAL_RESERVATION_REQUIRED``. A reservation that is no longer held — the charged
    row or any row of its hydraulic path expired, cancelled or released — refuses with
    ``AQUIFER_MANUAL_RESERVATION_NOT_LIVE``: activating part of a path would start irrigation on
    capacity nobody holds. One whose window has closed refuses with
    ``AQUIFER_MANUAL_RESERVATION_LAPSED``. One charged to another aquifer than the field draws on
    now refuses with ``AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED``; that read comes after the
    reservation lock and holds the field's assignment until commit, so a reassignment cannot slip
    between it and the activation. Nothing is written on refusal.
    """
    from uuid import UUID

    from api.irrigation_authoritative_reservation import reserved_m3
    from api.irrigation_reservation_lifecycle import transition

    rows = await _manual_reservations(conn, tenant_id, execution_id)
    charged = _charged(rows)
    if charged is None:
        raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_REQUIRED")
    if any(r["state"] != "reserved" for r in rows):
        raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_NOT_LIVE")
    if charged["ends_at"] <= now:
        raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_LAPSED")
    aquifer, _ = await _field_aquifer(conn, tenant_id=tenant_id, row=row, now=now)
    if aquifer != charged["shared_resource_id"]:
        raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED")
    live = [r for r in rows if r["state"] == "reserved"]
    for reservation in live:
        await transition(
            conn,
            tenant_id=UUID(str(tenant_id)),
            reservation_id=reservation["reservation_id"],
            target_state="active",
            reason="manual_execution_started",
            correlation_id=UUID(str(execution_id)),
        )
    return {
        "evaluation_id": str(charged["evaluation_id"]),
        "aquifer_reservation_id": str(charged["reservation_id"]),
        "shared_resource_id": aquifer,
        "activated_reservation_ids": [str(r["reservation_id"]) for r in live],
        "reserved_m3": str(reserved_m3(charged)),
    }


async def _field_aquifer(
    conn: Any, *, tenant_id: str, row: Any, now: datetime
) -> tuple[str | None, list[str]]:
    from api.irrigation_source_binding import field_aquifer

    try:
        return await field_aquifer(
            conn,
            tenant_id=str(tenant_id),
            field_id=row["field_id"],
            season_id=row["season_id"],
            start=now,
            end=row["valid_until"],
        )
    except ValueError as exc:
        raise ManualReservationRefused(str(exc)) from exc


async def emergency_unreserved_start(
    conn: Any,
    *,
    tenant_id: str,
    execution_id: str,
    row: Any,
    now: datetime,
    emergency_reason: str,
    refused_reason: str,
) -> dict[str, Any]:
    """The start event's record of an emergency: the aquifer really drawn from and the plan.

    A reservation still held on another aquifer than the one now drawn from will never be used:
    it is released here, as a cancellation before the start would.
    """
    aquifer, sources = await _field_aquifer(conn, tenant_id=tenant_id, row=row, now=now)
    record: dict[str, Any] = {
        "exception": "AQUIFER_EMERGENCY_UNRESERVED_START",
        "refused_reason": refused_reason,
        "emergency_reason": emergency_reason,
        "shared_resource_id": aquifer,
        "water_source_ids": sources,
        "planned_m3": str(row["target_volume_m3"]),
    }
    held = {
        r["shared_resource_id"]
        for r in await _manual_reservations(conn, tenant_id, execution_id)
        if r["shared_resource_id"] and r["state"] == "reserved"
    }
    if aquifer is not None and held and aquifer not in held:
        record["released"] = await release_manual_reservation(
            conn,
            tenant_id=tenant_id,
            execution_id=execution_id,
            reason="manual_emergency_start_on_another_aquifer",
        )
    return record


async def release_manual_reservation(
    conn: Any, *, tenant_id: str, execution_id: str, reason: str, after_start: bool = False
) -> dict[str, Any] | None:
    """On cancellation: release the reservations not yet used; refuse to drop drawn water.

    An ``active`` aquifer-charged reservation means irrigation started: it leaves only through
    settlement (v298), so the cancellation is refused with
    ``AQUIFER_MANUAL_SETTLEMENT_REQUIRED`` and the operator confirms the measured use instead.
    """
    from uuid import UUID

    from api.irrigation_reservation_lifecycle import transition

    rows = await _manual_reservations(conn, tenant_id, execution_id)
    if not rows:
        return None
    charged = _charged(rows)
    if after_start or (charged is not None and charged["state"] == "active"):
        # ``after_start``: whatever state the rows are in, the execution ran and holds its use.
        raise ManualReservationRefused("AQUIFER_MANUAL_SETTLEMENT_REQUIRED")
    released = []
    for reservation in rows:
        if reservation["state"] in ("reserved", "active"):
            await transition(
                conn,
                tenant_id=UUID(str(tenant_id)),
                reservation_id=reservation["reservation_id"],
                target_state="cancelled",
                reason=reason,
                correlation_id=UUID(str(execution_id)),
            )
            released.append(str(reservation["reservation_id"]))
    return {"released_reservation_ids": released, "reason": reason}


def _volume_basis(as_applied: ManualAsAppliedResult) -> str:
    if as_applied.quality in MEASURED_QUALITIES:
        return "measured"
    return "none" if "NO_VOLUME_EVIDENCE" in as_applied.blocking_reasons else "estimated"


async def settle_manual_execution(
    conn: Any,
    *,
    tenant_id: str,
    execution_id: str,
    as_applied: ManualAsAppliedResult,
    emergency_reason: str | None = None,
    emergency_start: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """At confirm: book measured use against the reservation, or keep it held. Idempotent.

    * measured (meter or measured flow) — ``settle_aquifer_reservation`` books the volume into the
      budget and releases the reservation, so the unused remainder returns to the share. Use above
      the reservation is booked in full and flagged ``MANUAL_USE_EXCEEDED_RESERVATION``.
    * use above the aquifer share — v170 refuses the booking (``AQUIFER_PROVEN_USE_EXCEEDS_SHARE``).
      The reservation stays ``active`` and counted, the measured volume is returned and recorded
      on the execution's append-only event, flagged ``AQUIFER_SHARE_EXCEEDED``: never hidden,
      never booked as less than it was. Owner reconciliation follows.
    * estimated, declared or missing volume — ``provisional_unconfirmed``: an estimate is never
      booked as proven use; the reservation stays held until reconciled.
    * a repeated call on a settled reservation writes nothing and returns ``replayed``.
    * no reservation — ``None``, or for an emergency start the unreserved use is recorded as a
      documented exception pending reconciliation, on the aquifer ``emergency_start`` (the start
      event's record) names as drawn from.

    Use returned here and not booked is subtracted from the aquifer's balance until a settlement
    books it (``irrigation_source_binding.UNBOOKED_USE_SQL`` reads it from the confirm event).
    """
    from uuid import UUID

    from api.irrigation_authoritative_reservation import reserved_m3, settle_measured_use

    volume = Decimal(str(as_applied.actual_volume_m3))
    measured = as_applied.quality in MEASURED_QUALITIES
    basis = _volume_basis(as_applied)
    drawn = {
        key: emergency_start[key]
        for key in ("shared_resource_id", "water_source_ids")
        if emergency_start and key in emergency_start
    }
    rows = await _manual_reservations(conn, tenant_id, execution_id)
    charged = _charged(rows)
    if charged is None:
        if emergency_reason is None:
            return None
        return {
            "status": "exception_unreserved_pending_reconciliation",
            "emergency_reason": emergency_reason,
            "volume_m3": str(volume),
            "volume_basis": basis,
            "quality": as_applied.quality,
            **drawn,
            "flags": ["AQUIFER_EMERGENCY_UNRESERVED_USE"],
        }
    reserved = reserved_m3(charged)
    base = {
        "aquifer_reservation_id": str(charged["reservation_id"]),
        "evaluation_id": str(charged["evaluation_id"]),
        "shared_resource_id": charged["shared_resource_id"],
        "reserved_m3": str(reserved),
        "quality": as_applied.quality,
    }
    if charged["state"] == "released" and charged["aquifer_settled_proven_m3"] is not None:
        return {
            **base,
            "status": "replayed",
            "proven_m3": str(charged["aquifer_settled_proven_m3"]),
            "budget_id": str(charged["aquifer_settled_budget_id"]),
        }
    flags = []
    if volume > reserved:
        flags.append("MANUAL_USE_EXCEEDED_RESERVATION")
    if charged["state"] != "active":
        held = charged["state"] == "reserved"
        if emergency_reason is None:
            if held:
                raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_NOT_ACTIVE")
            return {
                **base,
                "status": "use_unbooked_reservation_terminal",
                "reservation_state": charged["state"],
                "volume_m3": str(volume),
                "reservation_held": False,
                "flags": [*flags, "AQUIFER_USE_WITHOUT_LIVE_RESERVATION"],
            }
        # An emergency start past a reservation that was not activated. A lapsed one is still
        # counted (budgeted rows never expire); a cancelled or expired one holds nothing. Either
        # way the use is a documented exception awaiting reconciliation.
        return {
            **base,
            **drawn,
            "status": (
                "exception_unactivated_pending_reconciliation"
                if held
                else "exception_unreserved_pending_reconciliation"
            ),
            "reservation_state": charged["state"],
            "emergency_reason": emergency_reason,
            "volume_m3": str(volume),
            "volume_basis": basis,
            "reservation_held": held,
            "flags": [*flags, "AQUIFER_EMERGENCY_UNRESERVED_USE"],
        }
    if not measured:
        return {
            **base,
            "status": "provisional_unconfirmed",
            "estimated_m3": str(volume),
            "reservation_held": True,
            "flags": flags,
        }
    return {
        **base,
        **await settle_measured_use(
            conn,
            tenant_id=str(tenant_id),
            rows=rows,
            charged=charged,
            volume=volume,
            flags=flags,
            correlation_id=UUID(str(execution_id)),
            release_reason="manual_execution_settled",
            refusal=ManualReservationRefused,
        ),
    }


# ── DECISION-01 route steps: the manual-execution routes call these and stay thin ──────────────
# Only approved → started is the start: a field observation is appended to the same events with the
# execution's current state on both sides, so ``to_state`` alone would read it as a later start.
EMERGENCY_START_SQL = """
SELECT payload FROM irrigation_manual_execution_events
WHERE execution_id=$1::uuid AND from_state='approved' AND to_state='started'
  AND payload->>'emergency_reason' IS NOT NULL
"""


async def _reserve_for_approval(
    conn: Any, *, tenant_id: str, row: Any, now: datetime, aquifer_budget_digest: str | None
) -> dict[str, Any] | None:
    """Approving a well field's manual execution reserves its planned volume.

    Non-well fields are unchanged (the start still applies the owner water-source gate). A
    refused reservation refuses the approval: nothing is approved without its water.
    """
    from api.canonical_well_capability import AQUIFER_ALLOCATION_UNVERIFIED
    from api.idempotency import WriteInProgress
    from api.irrigation_activation_gate import IrrigationActivationNotEnabled, ask_before_locking
    from api.irrigation_source_binding import aquifer_allocation_blocker, lock_field_water_sources

    async def on_well() -> bool:
        blocker = await aquifer_allocation_blocker(
            conn,
            row["field_id"],
            tenant_id=str(tenant_id),
            season_id=row["season_id"],
            start=max(now, row["valid_from"]),
            end=row["valid_until"],
        )
        return blocker == AQUIFER_ALLOCATION_UNVERIFIED

    gate = await ask_before_locking() if await on_well() else None
    # No wait: the execution's row is held here, and a cancel needs it.
    await lock_field_water_sources(conn, tenant_id, row["field_id"], wait=False)
    if not await on_well():
        return None
    if gate is None:  # it became a well field between the two reads: the gate was not asked
        raise WriteInProgress()
    try:
        return await reserve_manual_execution(
            conn,
            tenant_id=str(tenant_id),
            row=row,
            now=now,
            aquifer_budget_digest=aquifer_budget_digest,
            activation_guard=gate,
        )
    except IrrigationActivationNotEnabled as exc:
        raise ManualReservationRefused("IRR_F01_RESERVATION_NOT_ACTIVATED", 403) from exc


async def _start_gate(
    conn: Any, *, tenant_id: str, row: Any, execution_id: str, emergency_reason: str | None
) -> dict[str, Any] | None:
    """The start's owner water-source gate. A well field starts only on its live aquifer
    reservation, which becomes active here; without one the start is refused, unless the operator
    declares an emergency: then the unreserved start is a recorded exception."""
    from datetime import UTC

    from api.canonical_well_capability import AQUIFER_ALLOCATION_UNVERIFIED
    from api.irrigation_source_binding import aquifer_allocation_blocker, lock_field_water_sources

    # No wait: the execution's row is held here, and a cancel needs it.
    await lock_field_water_sources(conn, tenant_id, row["field_id"], wait=False)
    # Manual confirmation is not a machine-dispatch request: the reservation is the manual
    # path's own governed lifecycle, so a known well never bypasses the MPC water-source gate.
    now = datetime.now(UTC)
    if now >= row["valid_until"]:
        raise ManualReservationRefused("EXECUTION_WINDOW_EXPIRED")
    blocker = await aquifer_allocation_blocker(
        conn,
        row["field_id"],
        tenant_id=str(tenant_id),
        season_id=row["season_id"],
        start=now,
        end=row["valid_until"],
    )
    if blocker is None:
        # The field left its well after approval: its aquifer reservation would sit unactivated
        # and could later be cancelled after water was drawn. Refuse; cancelling before the
        # start releases it with a recorded reason, and the plan is made again.
        rows = await _manual_reservations(conn, tenant_id, execution_id)
        if any(r["state"] in ("reserved", "active") for r in rows):
            raise ManualReservationRefused("AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED")
        return None
    if blocker != AQUIFER_ALLOCATION_UNVERIFIED:
        raise ManualReservationRefused(blocker)
    try:
        return await activate_manual_reservation(
            conn, tenant_id=str(tenant_id), execution_id=execution_id, now=now, row=row
        )
    except ManualReservationRefused as exc:
        if emergency_reason is None:
            raise
        return await emergency_unreserved_start(
            conn,
            tenant_id=str(tenant_id),
            execution_id=execution_id,
            row=row,
            now=now,
            emergency_reason=emergency_reason,
            refused_reason=str(exc),
        )


async def manual_transition_reservation(
    conn: Any,
    *,
    tenant_id: str,
    row: Any,
    execution_id: str,
    current: ManualExecutionState,
    target: ManualExecutionState,
    req: ManualExecutionTransitionRequest,
) -> dict[str, Any] | None:
    """What a legal manual transition does to the execution's water reservation.

    approve reserves, start activates (or records the emergency exception), cancel releases;
    every other transition leaves it. A start is also refused while the field's water source is
    blocked for quality. On :class:`ManualReservationRefused` the caller's transaction rolls back.
    """
    from datetime import UTC

    if req.aquifer_budget_digest is not None and target != ManualExecutionState.APPROVED:
        raise ManualReservationRefused("AQUIFER_BUDGET_DIGEST_ONLY_AT_APPROVAL", 422)
    if req.emergency_reason is not None and target != ManualExecutionState.STARTED:
        raise ManualReservationRefused("EMERGENCY_REASON_ONLY_AT_START", 422)
    if target == ManualExecutionState.APPROVED:
        return await _reserve_for_approval(
            conn,
            tenant_id=tenant_id,
            row=row,
            now=datetime.now(UTC),
            aquifer_budget_digest=req.aquifer_budget_digest,
        )
    if target == ManualExecutionState.CANCELLED:
        # After a start, water was drawn. An emergency start held no reservation, and any
        # reservation of a started execution holds its use: either way the execution leaves only
        # through a confirmed (settled or recorded) use, never by cancellation.
        if current == ManualExecutionState.STOPPED and await conn.fetchval(
            EMERGENCY_START_SQL, execution_id
        ):
            raise ManualReservationRefused("AQUIFER_MANUAL_SETTLEMENT_REQUIRED")
        return await release_manual_reservation(
            conn,
            tenant_id=tenant_id,
            execution_id=execution_id,
            reason=f"manual_execution_cancelled_from_{current.value}",
            after_start=current == ManualExecutionState.STOPPED,
        )
    if target == ManualExecutionState.STARTED:
        from api.irrigation_runtime_orchestrator import water_quality_action_blocker

        reservation = await _start_gate(
            conn,
            tenant_id=tenant_id,
            row=row,
            execution_id=execution_id,
            emergency_reason=req.emergency_reason,
        )
        # Last, after every lock wait above: a water hazard recorded since the approval stops the
        # start. The emergency reason covers a missing reservation, never harmful water. The
        # refusal rolls the activation back with the transition's transaction.
        if hazard := await water_quality_action_blocker(
            conn, tenant_id=str(tenant_id), field_id=row["field_id"]
        ):
            raise ManualReservationRefused(hazard)
        return reservation
    return None


def manual_reservation_fields(
    reservation: dict[str, Any] | None, emergency_reason: str | None = None
) -> dict[str, Any]:
    """The reservation evidence a transition event (and, without the reason, its answer) carries."""
    fields: dict[str, Any] = {}
    if reservation is not None:
        fields["water_reservation"] = reservation
    if emergency_reason is not None:
        fields["emergency_reason"] = emergency_reason
    return fields


async def settle_confirmed_manual_execution(
    conn: Any, *, tenant_id: str, execution_id: str, as_applied: ManualAsAppliedResult
) -> dict[str, Any] | None:
    """At confirm: settle by the measured use (or keep it held for an estimate), in a savepoint.

    A settlement fault never drops the confirmed use: the refusal is returned, recorded on the
    confirm event, and the reservation stays counted until reconciled.
    """
    start = await conn.fetchval(EMERGENCY_START_SQL, execution_id)
    start = (json.loads(start) if isinstance(start, str) else start) or {}
    try:
        async with conn.transaction():
            return await settle_manual_execution(
                conn,
                tenant_id=str(tenant_id),
                execution_id=execution_id,
                as_applied=as_applied,
                emergency_reason=start.get("emergency_reason"),
                emergency_start=start.get("water_reservation"),
            )
    except ManualReservationRefused as exc:
        return {
            "status": "settlement_refused",
            "reason": str(exc),
            "volume_m3": str(as_applied.actual_volume_m3),
            "volume_basis": _volume_basis(as_applied),
            "reservation_held": True,
        }


async def append_execution_event(conn, user, execution_id, from_state, to_state, body) -> None:
    """Append-only lifecycle event with its actor; the digest is over the canonical body."""
    await conn.execute(
        """INSERT INTO irrigation_manual_execution_events
           (tenant_id,execution_id,from_state,to_state,actor_id,payload,event_digest)
           VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6::jsonb,$7) ON CONFLICT DO NOTHING""",
        str(user.tenant_id),
        execution_id,
        from_state,
        to_state,
        str(user.user_id),
        json.dumps(body),
        hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
    )


async def store_manual_transition(
    conn, user, execution_id, current, target, plan_recheck, reservation, emergency_reason
) -> None:
    """Write a validated transition and its audit event together under the execution lock."""
    column = {
        ManualExecutionState.APPROVED: "approved_at",
        ManualExecutionState.STARTED: "started_at",
        ManualExecutionState.STOPPED: "stopped_at",
        ManualExecutionState.VERIFIED: "verified_at",
        ManualExecutionState.RECONCILED: "reconciled_at",
    }.get(target)
    if column:
        await conn.execute(
            f"UPDATE irrigation_manual_executions SET state=$2, {column}=now(), updated_at=now() WHERE execution_id=$1::uuid",
            execution_id,
            target.value,
        )
    else:
        await conn.execute(
            "UPDATE irrigation_manual_executions SET state=$2, updated_at=now() WHERE execution_id=$1::uuid",
            execution_id,
            target.value,
        )
    event_body = {
        "execution_id": execution_id,
        "from": current.value,
        "to": target.value,
        "actor": str(user.user_id),
    }
    if plan_recheck:
        event_body["plan_recheck"] = plan_recheck
    event_body.update(manual_reservation_fields(reservation, emergency_reason))
    await append_execution_event(conn, user, execution_id, current.value, target.value, event_body)


def recommendation_from_execution(row) -> ManualRecommendationInput:
    """Reconstruct the signed plan inputs from the locked execution, never from a browser."""
    return ManualRecommendationInput(
        execution_id=str(row["execution_id"]),
        tenant_id=str(row["tenant_id"]),
        field_id=row["field_id"],
        season_id=row["season_id"],
        system_id=row["system_id"],
        recommendation_id=row["recommendation_id"],
        recommendation_digest=row["recommendation_digest"],
        mode=row["execution_mode"],
        target_depth_mm=float(row["target_depth_mm"]),
        target_volume_m3=float(row["target_volume_m3"]),
        nominal_flow_m3_h=float(row["nominal_flow_m3_h"])
        if row["nominal_flow_m3_h"] is not None
        else None,
        valid_from=row["valid_from"],
        valid_until=row["valid_until"],
        created_by=str(row["created_by"]),
    )


async def store_manual_confirmation(
    conn, user, execution_id, confirmation, result, plan_recheck, settlement
) -> None:
    """Persist the checked observation and disclose its settlement on the same audit event."""
    await conn.execute(
        """UPDATE irrigation_manual_executions SET state='confirmed', confirmed_at=now(),
           started_at=$2, stopped_at=$3, completion_ratio=$4, confirmation=$5::jsonb,
           as_applied=$6::jsonb, as_applied_digest=$7, ledger_eligible=$8, updated_at=now()
           WHERE execution_id=$1::uuid""",
        execution_id,
        confirmation.started_at,
        confirmation.stopped_at,
        confirmation.completion_ratio,
        confirmation.model_dump_json(),
        result.model_dump_json(),
        result.as_applied_digest,
        result.ledger_eligible,
    )
    # IRRIGATION-MANUAL-CONFIRM-HAS-NO-ACTOR-01: actor, plan re-check and deviation.
    event_body = {
        "execution_id": execution_id,
        "from": ManualExecutionState.STOPPED.value,
        "to": ManualExecutionState.CONFIRMED.value,
        "actor": str(user.user_id),
        "as_applied_digest": result.as_applied_digest,
        "deviation_pct": result.deviation_pct,
        "deviation_reason": result.deviation_reason,
        "plan_recheck": plan_recheck,
        **({"aquifer_settlement": settlement} if settlement is not None else {}),
    }
    await append_execution_event(
        conn,
        user,
        execution_id,
        ManualExecutionState.STOPPED.value,
        ManualExecutionState.CONFIRMED.value,
        event_body,
    )


async def store_manual_verification(conn, user, execution_id, verification_request, result) -> None:
    """Record successful independent verification and its actor on the locked execution."""
    await conn.execute(
        """UPDATE irrigation_manual_executions
           SET state='verified', verified_at=$2, verified_by=$3,
               verification=$4::jsonb, verification_digest=$5, updated_at=now()
           WHERE execution_id=$1::uuid""",
        execution_id,
        result.verified_at,
        result.reviewer_id,
        json.dumps(
            {
                **verification_request.model_dump(mode="json"),
                **result.model_dump(mode="json"),
            }
        ),
        result.verification_digest,
    )
    event_body = {
        "execution_id": execution_id,
        "from": "confirmed",
        "to": "verified",
        "actor": str(user.user_id),
        "verification_digest": result.verification_digest,
    }
    await append_execution_event(conn, user, execution_id, "confirmed", "verified", event_body)
