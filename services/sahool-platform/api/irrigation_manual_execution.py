"""IRR-X1.2 governed manual irrigation execution lifecycle.

Keeps recommendation, approval, execution, confirmation, as-applied truth and
ledger reconciliation as distinct legal states. No vendor adapter is required.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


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
    model_config = ConfigDict(extra="forbid")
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
def approved_plan_violation(
    row: dict[str, Any],
    state: dict[str, Any],
    *,
    now: datetime,
    executed_from: datetime | None = None,
    executed_until: datetime | None = None,
) -> str | None:
    """Why the manual execution may not proceed against the live plan state — or None.

    ``row`` is the local manual execution; ``state`` is decision-service's
    ``GET /v1/execution-plans/{id}``. At start the window is checked against ``now``; at confirm
    the EXECUTED times must lie inside the approved window (a measurement confirmed after the
    window closes is not lost, but one taken outside it is refused).
    """
    if state.get("status") != "ok" or state.get("authoritative") is not True:
        return "APPROVED_PLAN_STATE_NOT_AUTHORITATIVE"
    if state.get("execution_plan_id") != row.get("execution_plan_id"):
        return "APPROVED_PLAN_IDENTITY_MISMATCH"
    if state.get("decision_id") != row.get("decision_id"):
        return "APPROVED_DECISION_IDENTITY_MISMATCH"
    if state.get("plan_digest") != row.get("plan_digest"):
        return "APPROVED_PLAN_DIGEST_CHANGED"
    if state.get("review_state") != "approved":
        return "APPROVAL_WITHDRAWN"
    if not state.get("decision_value_digest") or state.get("decision_value_digest") != state.get(
        "current_decision_value_digest"
    ):
        return "APPROVED_DECISION_VERSION_CHANGED"
    if state.get("bound") is not True:
        return "APPROVED_PLAN_NOT_BOUND"
    valid_from, valid_until = row.get("valid_from"), row.get("valid_until")
    if executed_from is None and executed_until is None:
        if valid_until is None or valid_until <= now:
            return "EXECUTION_WINDOW_EXPIRED"
        if valid_from is not None and now < valid_from:
            return "EXECUTION_WINDOW_NOT_OPEN"
    else:
        if valid_from is None or valid_until is None:
            return "EXECUTION_WINDOW_UNKNOWN"
        if executed_from is None or executed_until is None:
            return "EXECUTED_TIMES_REQUIRED"
        if executed_from < valid_from or executed_until > valid_until:
            return "EXECUTED_OUTSIDE_APPROVED_WINDOW"
    # The local projection is not the authority for the execution window. v190
    # checks those columns at INSERT, but its UPDATE guard protects only the
    # four provenance identifiers. Re-read the owner fields before any action.
    if state.get("operation_type") != "manual_irrigation":
        return "APPROVED_PLAN_OPERATION_MISMATCH"
    if state.get("plan_state") != "planned":
        return "APPROVED_PLAN_STATE_MISMATCH"
    try:
        owner_from = datetime.fromisoformat(state["planned_start"])
        owner_until = datetime.fromisoformat(state["planned_end"])
    except (KeyError, TypeError, ValueError):
        return "APPROVED_PLAN_WINDOW_UNVERIFIED"
    if (
        owner_from.utcoffset() is None
        or owner_until.utcoffset() is None
        or owner_until <= owner_from
    ):
        return "APPROVED_PLAN_WINDOW_UNVERIFIED"
    if (valid_from, valid_until) != (owner_from, owner_until):
        return "APPROVED_PLAN_WINDOW_MISMATCH"
    return None


class ApprovedPlanRefused(Exception):  # noqa: N818 — a refusal with a named reason, not a fault
    """The live approved-plan re-check refused the action; ``str(exc)`` is the named reason."""


async def live_plan_recheck(
    row: Any,
    tenant_id: str,
    *,
    fetch_state: Any,
    executed_from: datetime | None = None,
    executed_until: datetime | None = None,
) -> dict[str, Any]:
    """Re-read the approved plan from decision-service at the moment of action and fail closed.

    The decision-service verdict is the authorization; an unreachable or mirror-mode service
    refuses the action (no local default). ``fetch_state(plan_id, tenant_id=...)`` raises an
    exception carrying ``status_code`` when the service refuses. Returns the digests that were
    verified, recorded on the lifecycle event as evidence.
    """
    try:
        state = await fetch_state(row["execution_plan_id"], tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 — any failure to read the live state refuses the action
        code = getattr(exc, "status_code", None)
        raise ApprovedPlanRefused(
            "APPROVED_PLAN_NOT_FOUND" if code == 404 else "APPROVED_PLAN_RECHECK_UNAVAILABLE"
        ) from exc
    from datetime import UTC

    violation = approved_plan_violation(
        dict(row),
        state,
        now=datetime.now(UTC),
        executed_from=executed_from,
        executed_until=executed_until,
    )
    if violation:
        raise ApprovedPlanRefused(violation)
    return {
        "execution_plan_id": state["execution_plan_id"],
        "plan_digest": state["plan_digest"],
        "decision_value_digest": state["decision_value_digest"],
        "review_state": state["review_state"],
        "operation_type": state["operation_type"],
        "plan_state": state["plan_state"],
        "planned_start": state["planned_start"],
        "planned_end": state["planned_end"],
    }


class ManualExecutionConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: ManualExecutionConfirmation
