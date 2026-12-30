"""معاينة التوزيع وسجله التاريخي. تبقى مسارات الكتابة المتقاعدة للرد على العملاء القدامى فقط."""

from __future__ import annotations

import hashlib
import json as _json
import logging
import os
import re
from typing import Annotated

from core.actuator_command import build_actuator_command
from core.agronomic_decision import DomainSignal, reconcile_decision, to_urgency
from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.cross_domain_optimization import optimize_irrigation
from core.decision_dispatch import DispatchDecision, evaluate_dispatch
from core.dispatch_notification import OPERATION_OF
from core.execution_ledger_entry import normalize_outcome
from core.guardrails import check_guardrails
from core.tenant_audit import AUDIT
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, FiniteFloat, TypeAdapter, field_validator

from api import farm_scope
from api.api_models import KeepsUndeclaredKeys, refuse_unbound_advice
from api.decision_sor_mode import get_platform_decision_sor_mode
from api.platform_runtime import _db_unavailable, require_permission, tenant_connection
from api.soil_hydraulic_client import read_reclamation_context
from shared.agronomy.numeric_validation import FiniteNumericInput

router = APIRouter()

# The farm questions about dispatch_decisions, asked here for every module: they move with it.
ON_VISIBLE_DISPATCH = farm_scope.on_visible_field("dispatch_decisions.field_id")
DISPATCH_SEEN = f"(SELECT {ON_VISIBLE_DISPATCH} FROM dispatch_decisions WHERE decision_id = $1)"

_TRUTHY = {"1", "true", "yes", "on"}


def _dispatch_enabled() -> bool:
    """هل ميزة موزِّع القرار مُفعَّلة؟ (مُطفأة افتراضاً — إنضاج تدريجيّ)."""
    return os.getenv("SAHOOL_DECISION_DISPATCH", "").strip().lower() in _TRUTHY


def _shape_dispatch_row(row) -> dict:
    """يحوّل صفّ dispatch_decisions إلى dict عرض — يفكّ JSONB ويُنسّق الوقت (نقيّ).

    asyncpg يعيد JSONB كنصّ خام (بلا codec) فنفكّه بـjson.loads؛ created_at →ISO.
    """

    def _loads(v):
        if v is None:
            return None
        return _json.loads(v) if isinstance(v, str) else v

    created = row["created_at"]
    return {
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "decision_id": row["decision_id"],
        "recommendation_id": row["recommendation_id"],
        "action_type": row["action_type"],
        "field_id": row["field_id"],
        "state": row["state"],
        "risk_level": row["risk_level"],
        "required_approvals": row["required_approvals"],
        "approvals_collected": row["approvals_collected"],
        "halt_breaches": _loads(row["halt_breaches"]),
        "warn_breaches": _loads(row["warn_breaches"]),
        "reason_ar": row["reason_ar"],
        "command": _loads(row["command"]),
        "exec_status": row["exec_status"],
        "created_by": row["created_by"],
        "created_at": created.isoformat() if created is not None else None,
    }


_SIGNAL_PARAMS = {
    "water_budget_pct": TypeAdapter(Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]),
    "water_mm": TypeAdapter(Annotated[float, Field(ge=0, allow_inf_nan=False)]),
    "window_days": TypeAdapter(Annotated[int, Field(ge=0)]),
    "needs_dry": TypeAdapter(bool),
}


class DomainSignalIn(BaseModel):
    """إشارة مجال واحد كمدخل API — تُطبَّع إلى core.agronomic_decision.DomainSignal."""

    domain: str  # weather | soil | irrigation | pest | economics | yield
    action: str = "none"  # irrigate | spray | reduce_water | …
    urgency: str = "none"  # none|low|moderate|high|critical (مرادفات تُطبَّع)
    params: dict = {}
    halt: bool = False
    reason_ar: str = ""
    confidence: float = Field(1.0, ge=0, le=1, allow_inf_nan=False)

    @field_validator("params")
    @classmethod
    def validate_decision_params(cls, value: dict) -> dict:
        normalized = dict(value)
        for key, adapter in _SIGNAL_PARAMS.items():
            if key in normalized:
                if key != "needs_dry" and isinstance(normalized[key], bool):
                    raise ValueError(f"{key} requires a number")
                normalized[key] = adapter.validate_python(normalized[key])
        return normalized


class UnifiedDecisionRequest(BaseModel):
    """مدخلات المصالحة الموحّدة: حقل + إشارات المجالات المتوازية لتُجمَع في قرار واحد.

    `min_mm_for_yield` (اختياريّ): إن وُجد، تُفعَّل أمثَلة الماء متعدّدة الأهداف (الشريحة 7)
    على إجراء الريّ — توازن كفاءة الماء وأمان الغلّة وتُرفَق المفاضلة في الناتج.
    """

    field_id: str
    signals: list[DomainSignalIn]
    min_mm_for_yield: float | None = Field(None, ge=0, allow_inf_nan=False)
    water_budget_mm: float | None = Field(None, ge=0, allow_inf_nan=False)


@router.post("/api/v1/decision/unified")
async def unified_decision_endpoint(
    req: UnifiedDecisionRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """مصالحة إشارات المجالات (طقس/تربة/ريّ/آفات/اقتصاد/غلّة) في قرار موحّد واحد.

    # DECISION-PATH: preview — مصالحة dry-run تُغذّي الموزِّع المحروس لاحقاً (لا تنفيذ).

    معاينة نقيّة (dry-run) — لا تنفيذ ولا كتابة قاعدة: تُجمِع التوصيات المتوازية وتُصالح
    تعارضاتها (الريّ↔الرشّ، قيد ميزانيّة الماء) بشفافيّة (reconciliations_ar). عند تمرير
    `min_mm_for_yield` تُطبَّق أمثَلة الماء متعدّدة الأهداف على إجراء الريّ (الشريحة 7).
    يمكن معاينة القرار عبر dispatch/evaluate. 404 إن مُطفأ.
    """
    if not _dispatch_enabled():
        raise HTTPException(
            status_code=404,
            detail="ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH).",
        )
    signals = [
        DomainSignal(
            domain=s.domain,
            action=s.action or "none",
            urgency=to_urgency(s.urgency),
            params=dict(s.params),
            halt=s.halt,
            reason_ar=s.reason_ar,
            confidence=s.confidence,
        )
        for s in req.signals
    ]
    decision = reconcile_decision(req.field_id, signals)
    out = decision.to_dict()

    # أمثَلة الماء متعدّدة الأهداف (الشريحة 7) — اختياريّة، تُطبَّق على إجراء الريّ المُصالَح.
    if req.min_mm_for_yield is not None and decision.is_ready:
        for action in out["action_plan"]:
            if "irrig" in action["action"] and "water_mm" in action.get("params", {}):
                opt = optimize_irrigation(
                    float(action["params"]["water_mm"]),
                    min_mm_for_yield=req.min_mm_for_yield,
                    budget_mm=req.water_budget_mm,
                )
                action["params"]["water_mm"] = opt.applied_water_mm
                action["optimization"] = opt.to_dict()
                break

    # Attach a read-only annotation after reconciliation. No new signal or command.
    read = await read_reclamation_context(user, req.field_id)
    if read:
        out["reclamation_evidence"] = read[1]
    out["reconciled_by"] = str(user.user_id)  # أثر: من طلب المصالحة
    out["dry_run"] = True  # معاينة فقط — لم يُنفَّذ شيء
    return out


class DispatchEvaluateRequest(FiniteNumericInput):
    """مدخلات معاينة قرار التوزيع: التوصية + سياق الحواجز (كلّه اختياريّ بحدود آمنة)."""

    recommendation_id: str
    action_type: str
    risk_level: str  # LOW | MEDIUM | HIGH | CRITICAL (مجهول ⇒ يُعامَل CRITICAL)
    field_id: str | None = None
    approvals_collected: int = 0
    # سياق الحواجز (يُمرَّر إلى check_guardrails كما هو):
    pesticide_phi_satisfied: bool | None = None
    has_governing_data: bool = True
    soil_ec_ds_m: FiniteFloat | None = None
    crop_salinity_threshold_ds_m: float | None = None
    soil_ec_method: str | None = None  # مستخلص soil_ec_ds_m؛ العتبة ECe (saturated_paste)
    deficit_salinity_risk: str | None = None
    zone_factor_calibrated: bool = False


def _preview_decision(req: DispatchEvaluateRequest) -> DispatchDecision:
    guardrail = check_guardrails(
        pesticide_phi_satisfied=req.pesticide_phi_satisfied,
        has_governing_data=req.has_governing_data,
        soil_ec_ds_m=req.soil_ec_ds_m,
        crop_salinity_threshold_ds_m=req.crop_salinity_threshold_ds_m,
        soil_ec_method=req.soil_ec_method,
        deficit_salinity_risk=req.deficit_salinity_risk,
        zone_factor_calibrated=req.zone_factor_calibrated,
    )
    return evaluate_dispatch(
        recommendation_id=req.recommendation_id,
        action_type=req.action_type,
        risk_level=req.risk_level,
        guardrail=guardrail,
        field_id=req.field_id,
        approvals_collected=req.approvals_collected,
    )


@router.post("/api/v1/decision/dispatch/evaluate")
def evaluate_dispatch_endpoint(
    req: DispatchEvaluateRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """معاينة (dry-run) لقرار التوزيع المحروس — لا تنفيذ. 404 إن كانت الميزة مُطفأة.

    تُشغّل الحواجز ثمّ الموزِّع وتُرجِع أثر التدقيق (state: blocked|pending_approval|ready،
    الخروق، الموافقات المطلوبة، السبب). يلزم مسار الخطة والتفويض المستقلّ للتنفيذ.
    """
    if not _dispatch_enabled():
        raise HTTPException(
            status_code=404,
            detail="ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH).",
        )
    decision = _preview_decision(req)
    audit = decision.to_audit()
    audit["evaluated_by"] = str(user.user_id)  # من عاين (أثر)
    audit["dry_run"] = True  # معاينة فقط — لم يُنفَّذ شيء
    return audit


class DispatchExecuteRequest(DispatchEvaluateRequest, KeepsUndeclaredKeys):
    """مدخلات تنفيذ القرار: نفس مدخلات المعاينة + هدف التنفيذ (جهاز/أمر/معاملات).

    تُحفظ حقول العميل للتوافق. يتطلب تنفيذ الأوامر تفويض الخادم عبر decision-service.
    """

    device_id: str | None = None
    command: str | None = None
    params: dict = {}


logger = logging.getLogger(__name__)


# What this platform gives a field (``fld_`` and twelve hex digits), a UUID, or a named and numbered
# plot. Any other text may be a key, a command or a name.
_FIELD_ID = re.compile(
    r"fld_[0-9a-f]{12}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[a-z]{1,16}[-_]z?[0-9]{1,4}"
)


def _audit_retirement(
    user,
    action: str,
    status: int,
    code: str,
    req: DispatchExecuteRequest | None = None,
    field_id: str | None = None,
):
    """Keep refusals in the tenant denial log, without retaining any command or free text.

    The field is the one the request names: a refusal comes before anybody checks that it exists
    or belongs to the caller. Text without the shape of a field number is kept as its digest, and
    an operation outside the closed list is only said to be that. No failure here changes a refusal.
    """
    if user is None:
        return
    detail = {"status_code": status, "reason_code": code, "executed": False}
    try:
        field_id = field_id or (req.field_id if req is not None else None)
        if field_id and _FIELD_ID.fullmatch(field_id):
            detail["requested_field_id"] = field_id
        elif field_id:
            detail["requested_field_id"] = "unreadable"
            ref = f"{user.tenant_id}\0{field_id}".encode("utf-8", "backslashreplace")
            detail["requested_field_digest"] = hashlib.sha256(ref).hexdigest()
        if req is not None:
            detail["operation"] = OPERATION_OF.get(req.action_type, "unlisted")
            ref = f"{user.tenant_id}\0{req.recommendation_id}"
            detail["recommendation_digest"] = hashlib.sha256(ref.encode()).hexdigest()
            preview = _preview_decision(req)
            detail["preview_state"] = preview.state.value
            detail["blocked_by"] = preview.halt_breaches
    except Exception as exc:  # noqa: BLE001
        logger.warning("retired dispatch detail unavailable: %s", type(exc).__name__)
    try:
        AUDIT.record(
            "retired_dispatch",
            tenant_id=str(user.tenant_id),
            user_id=str(user.user_id),
            resource="decision_dispatch",
            action=action,
            reason_ar="رُفض الطلب لأن مسار التنفيذ القديم متقاعد.",
            detail=detail,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("retired dispatch audit unavailable: %s", type(exc).__name__)


@router.post("/api/v1/decision/dispatch/execute")
async def execute_dispatch_endpoint(
    req: DispatchExecuteRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
) -> dict:
    """مسار متقاعد. تُحفظ الإحالة السابقة للعملاء بعد الانتقال إلى مالك القرار."""
    if not _dispatch_enabled():
        _audit_retirement(user, "execute", 404, "dispatch_disabled", req)
        raise HTTPException(
            status_code=404,
            detail="ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH).",
        )
    mode = get_platform_decision_sor_mode()
    if mode.strict_decision_service_required:
        # S4 end-state: this legacy endpoint combines a platform-owned persistence row with
        # kill-switch/queue behavior that the simple decision-service mirror endpoint cannot
        # preserve. Do not synthesize a lossy cutover. Governed execution must use the canonical
        # execution-plan → dispatch-authorization → execution-request chain instead.
        code = "legacy_dispatch_writer_retired_after_decision_sor_cutover"
        _audit_retirement(user, "execute", 409, code, req)
        raise HTTPException(
            status_code=409,
            detail={
                "code": code,
                "required_path": "decision-service governed execution chain",
            },
        )
    # Preserve the refusal and diagnostic preview for old clients that submit a
    # device command or claim approvals. Even a ready preview has no writer.
    if req and (req.approvals_collected or (req.device_id and req.command)):
        detail = {
            "code": "server_dispatch_authorization_required",
            "required_path": "/v1/dispatch-authorizations/{dispatch_authorization_id}/execute",
        }
        if req.device_id and req.command:
            decision = _preview_decision(req)
            if decision.executable:
                try:
                    detail["command_preview"] = build_actuator_command(
                        decision, device_id=req.device_id, command=req.command, params=req.params
                    ).to_dict()
                except ValueError as exc:
                    detail["command_error"] = str(exc)
        _audit_retirement(user, "execute", 409, detail["code"], req)
        raise HTTPException(status_code=409, detail=detail)
    _audit_retirement(user, "execute", 410, "legacy_dispatch_retired", req)
    raise HTTPException(status_code=410, detail={"code": "legacy_dispatch_retired"})


@router.post("/api/v1/decision/dispatch/consume")
async def consume_dispatch_queue(
    channel: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    user: UserSchema = Depends(require_permission(Permission.DECISION_DISPATCH_AUTHORIZE)),
    decision_id: str | None = None,
    field_id: str | None = None,
) -> dict:
    """لا استهلاك ولا إخطار. تبقى الصفوف التاريخية بحالتها المحفوظة."""
    if not _dispatch_enabled():
        _audit_retirement(user, "consume", 404, "dispatch_disabled", field_id=field_id)
        raise HTTPException(status_code=404, detail="ميزة موزِّع القرار غير مُفعَّلة.")
    _audit_retirement(user, "consume", 410, "legacy_consumer_retired", field_id=field_id)
    raise HTTPException(status_code=410, detail={"code": "legacy_consumer_retired"})


@router.get("/api/v1/decision/dispatch/decisions")
async def list_dispatch_decisions(
    field_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """أثر تدقيق قرارات التوزيع للمستأجِر (الأحدث أوّلاً) — معزول بـRLS، خلف العلم.

    قراءة فقط. 404 إن مُطفأ، 503 عند تعذّر القاعدة. field_id اختياريّ للتصفية.
    """
    if not _dispatch_enabled():
        raise HTTPException(
            status_code=404, detail="ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH)."
        )
    try:
        async with tenant_connection(user) as conn:
            if field_id:
                rows = await conn.fetch(
                    "SELECT * FROM dispatch_decisions WHERE field_id = $1 "
                    f"AND {ON_VISIBLE_DISPATCH} "
                    "ORDER BY created_at DESC LIMIT $2",
                    field_id,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    f"SELECT * FROM dispatch_decisions WHERE {ON_VISIBLE_DISPATCH} "
                    "ORDER BY created_at DESC LIMIT $1",
                    limit,
                )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة قرارات التوزيع", e) from e
    return {"decisions": [_shape_dispatch_row(r) for r in rows], "count": len(rows)}


@router.get("/api/v1/decision/dispatch/queue")
async def list_dispatch_queue(
    limit: int = Query(50, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """قراءة للمراجعة التاريخية لصفوف queued ضمن نطاق المستخدم، دون تسليم قناة أو إرسال جهاز."""
    if not _dispatch_enabled():
        raise HTTPException(
            status_code=404, detail="ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH)."
        )
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                "SELECT * FROM dispatch_decisions WHERE exec_status = 'queued' "
                f"AND {ON_VISIBLE_DISPATCH} "
                "ORDER BY created_at ASC LIMIT $1",
                limit,
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة طابور التوزيع", e) from e
    return {
        "queued": [_shape_dispatch_row(r) for r in rows],
        "count": len(rows),
        "queue_kind": "legacy_human_notifications",
        "legacy_writes_retired": True,
        "selective_handoff": False,
    }


def _shape_ledger_row(row) -> dict:
    """يحوّل صفّ execution_ledger إلى dict عرض — يفكّ JSONB ويُنسّق الوقت (نقيّ)."""
    detail = row["detail"]
    if isinstance(detail, str):
        detail = _json.loads(detail)
    recorded = row["recorded_at"]
    return {
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "ledger_id": row["ledger_id"],
        "decision_id": row["decision_id"],
        "action_type": row["action_type"],
        "field_id": row["field_id"],
        "channel": row["channel"],
        "outcome": row["outcome"],
        "note_ar": row["note_ar"],
        "detail": detail,
        "content_hash": row["content_hash"],
        "recorded_by": row["recorded_by"],
        "recorded_at": recorded.isoformat() if recorded is not None else None,
    }


class LedgerRecordRequest(KeepsUndeclaredKeys):
    """مدخلات تسجيل نتيجة تنفيذ قرار مُسلَّم: القرار + النتيجة + سياق بشريّ."""

    decision_id: str
    outcome: str  # executed | failed (غيرها ⇒ 400)
    channel: str | None = None
    note_ar: str = ""
    detail: dict = {}


@router.post("/api/v1/decision/ledger")
async def record_execution_outcome(
    req: LedgerRecordRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
) -> dict:
    """يُثبت المشغّل نتيجة طلب موثّق عبر verify-outcome."""
    if not _dispatch_enabled():
        _audit_retirement(user, "ledger", 404, "dispatch_disabled")
        raise HTTPException(status_code=404, detail="ميزة موزِّع القرار غير مُفعَّلة.")
    if req is not None:
        try:
            await refuse_unbound_advice(req)
        except HTTPException as exc:
            named = exc.detail if isinstance(exc.detail, dict) else {}
            code = named.get("code", "advice_refused")
            _audit_retirement(user, "ledger", exc.status_code, code)
            raise
        try:
            normalize_outcome(req.outcome)
        except ValueError as exc:
            _audit_retirement(user, "ledger", 400, "outcome_unknown")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit_retirement(user, "ledger", 410, "legacy_ledger_retired")
    raise HTTPException(status_code=410, detail={"code": "legacy_ledger_retired"})


@router.get("/api/v1/decision/ledger")
async def list_execution_ledger(
    field_id: str | None = None,
    decision_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """سجلّ التنفيذ للمستأجِر (الأحدث أوّلاً) — معزول بـRLS، خلف العلم.

    قراءة فقط. تصفية اختياريّة بـfield_id/decision_id. 404 إن مُطفأ، 503 عند تعذّر القاعدة.
    """
    if not _dispatch_enabled():
        raise HTTPException(
            status_code=404, detail="ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH)."
        )
    clauses, args = [farm_scope.ON_VISIBLE_LEDGER], []
    if field_id:
        args.append(field_id)
        clauses.append(f"field_id = ${len(args)}")
    if decision_id:
        args.append(decision_id)
        clauses.append(f"decision_id = ${len(args)}")
    where = " WHERE " + " AND ".join(clauses)
    args.append(limit)
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                f"SELECT * FROM execution_ledger{where} "
                f"ORDER BY recorded_at DESC LIMIT ${len(args)}",
                *args,
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة سجلّ التنفيذ", e) from e
    return {"ledger": [_shape_ledger_row(r) for r in rows], "count": len(rows)}
