"""api/routers/learning_summary.py — نقطة تلخيص حلقة التعلّم (Learning Dashboard data)

تُغلق رأس عرض حلقة التعلّم: لوحة الرصد تحتاج لقطةً مُجمَّعة لحالة الحلقة المُدامة
(Decision→Outcome→Evidence) لكلّ منطقة — وهي قراءة فقط فوق جداول قائمة (decision_record
v78، outcome_record v79). محروسة بعلم `FEATURE_LEARNING_DASHBOARD` (مُطفأ افتراضاً ⇒ 404؛
نمط الإغلاق المرن كـdecision_dispatch — إنضاج تدريجيّ).

  • `GET /api/v1/learning/summary` — لكلّ منطقة (+ إجماليّ): عدد القرارات المُدامة، عدد
    النتائج، نسبة النجاح (من outcome_record.success)، مستوى الدليل/عدّ العيّنات نحو
    field_verified (عبر evidence_from_persisted_outcomes)، آخر نشاط.

النمط محفوظ (كـdecision_record/decision_dispatch): قراءة async عبر tenant_connection
(معزولة بـRLS)، 503 عبر _db_unavailable، require_permission(RECOMMENDATION_VIEW).
الصدق: التجميع نقيّ (summarize_learning) — counts/success_rate حقيقيّة من القاعدة؛ الناقص
⇒ None/0 لا تلفيق؛ calibrated=false للعتبات التقديريّة. مسار القراءة تكامليّ (يتطلّب
Postgres، مُختبَر كـdecision_dispatch لا وحدويّاً)؛ منطق التجميع مُختبَر وحدويّاً بلا قاعدة.
"""

from __future__ import annotations

import json as _json
import os

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, StrictBool, ValidationError

from api.decision_service_client import decision_get_json
from api.decision_sor_mode import get_platform_decision_sor_mode
from api.farm_scope import (
    FARM_SCOPE_UNAVAILABLE,
    on_visible_field,
    visible_fields,
)
from api.learning_summary import summarize_learning_with_reconciled_outcomes
from api.platform_runtime import _db_unavailable, require_permission, tenant_connection
from api.routers.decision_dispatch import ON_VISIBLE_DISPATCH
from api.routers.decision_record import ON_VISIBLE_DECISION, ON_VISIBLE_OUTCOME

router = APIRouter()

_TRUTHY = {"1", "true", "yes", "on"}


def _learning_dashboard_enabled() -> bool:
    """هل لوحة رصد حلقة التعلّم مُفعَّلة؟ (مُطفأة افتراضاً — إنضاج تدريجيّ، إغلاق مرن)."""
    return os.getenv("FEATURE_LEARNING_DASHBOARD", "").strip().lower() in _TRUTHY


def _loads(v):
    """asyncpg يعيد JSONB كنصّ خام (بلا codec) ⇒ نفكّه؛ None/dict يمرّان كما هما."""
    if v is None:
        return None
    return _json.loads(v) if isinstance(v, str) else v


class _DecisionRow(BaseModel):
    tenant_id: str
    field_id: str | None = None  # absent from an older decision-service: not shown to a non-owner
    region: str | None
    created_at: AwareDatetime


class _OutcomeRow(_DecisionRow):
    outcome_id: str
    decision_id: str
    field_id: str | None
    success: StrictBool | None


class _YieldRow(BaseModel):
    tenant_id: str
    outcome_id: int
    recommendation_id: str
    decision_id: str | None
    field_id: str | None
    farm_id: str | None
    season_id: str | None
    crop: str | None
    accepted: StrictBool
    matured_within_lag: StrictBool
    predicted_yield_t_ha: float | None
    actual_yield_t_ha: float | None
    issued_at: AwareDatetime
    outcome_recorded_at: AwareDatetime | None


class _LearningInputs(BaseModel):
    decisions: list[_DecisionRow]
    outcomes: list[_OutcomeRow]
    recommendations: list[_YieldRow]
    dispatch_links: dict[str, str]


def _validated_owner_inputs(inputs: dict, tenant: str) -> _LearningInputs:
    """Pure: the decision-service snapshot, or 503 (not authoritative for this tenant) / 502."""
    if inputs.get("authoritative") is not True or inputs.get("tenant_id") != tenant:
        raise HTTPException(503, "authoritative learning data unavailable for tenant")
    try:
        snapshot = _LearningInputs.model_validate(inputs)
    except ValidationError as exc:
        raise HTTPException(502, "invalid learning snapshot from decision-service") from exc
    if any(
        row.tenant_id != tenant
        for rows in (snapshot.decisions, snapshot.outcomes, snapshot.recommendations)
        for row in rows
    ):
        raise HTTPException(502, "learning snapshot contains a different tenant")
    return snapshot


def _owner_learning_result(
    snapshot: _LearningInputs, regions: dict[str, str | None] | None
) -> dict:
    """Pure: summarize the owner snapshot; the platform contributes only field → region.

    ``regions`` is None when no recommendation names a field (no platform read happened).
    """
    recommendations = [row.model_dump() for row in snapshot.recommendations]
    if regions is not None:
        for row in recommendations:
            row["region"] = regions.get(row["field_id"])
    result = summarize_learning_with_reconciled_outcomes(
        [row.model_dump() for row in snapshot.decisions],
        [row.model_dump() for row in snapshot.outcomes],
        recommendations,
        dispatch_links=snapshot.dispatch_links,
    )
    _isoformat_stamps(result)
    return result


async def _owner_summary(user: UserSchema) -> dict:
    tenant = str(user.tenant_id)
    snapshot = _validated_owner_inputs(
        await decision_get_json(
            "/v1/learning/summary", tenant_id=tenant, params={"dashboard_inputs": "true"}
        ),
        tenant,
    )
    named = [*snapshot.decisions, *snapshot.outcomes, *snapshot.recommendations]
    seen = await visible_fields(user, [row.field_id for row in named])
    if seen is not None:
        if any("field_id" not in row.model_fields_set for row in snapshot.decisions):
            # An older decision-service names no field: said, not summarized as zero decisions.
            raise HTTPException(503, FARM_SCOPE_UNAVAILABLE)
        for name in ("decisions", "outcomes", "recommendations"):
            rows = [row for row in getattr(snapshot, name) if row.field_id in seen]
            setattr(snapshot, name, rows)
    fields = sorted({row.field_id for row in snapshot.recommendations if row.field_id})
    regions: dict[str, str | None] | None = None
    if fields:
        try:
            async with tenant_connection(user) as conn:
                records = await conn.fetch(
                    "SELECT field_id, region FROM fields WHERE tenant_id=$1::uuid "
                    "AND field_id=ANY($2::text[])",
                    tenant,
                    fields,
                )
        except Exception as exc:
            raise _db_unavailable("قراءة مناطق الحقول", exc) from exc
        regions = {r["field_id"]: r["region"] for r in records}
    return _owner_learning_result(snapshot, regions)


@router.get("/api/v1/learning/summary")
async def get_learning_summary(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """يُجمِّع حالة حلقة التعلّم المُدامة للوحة الرصد — قراءة فقط، معزول بـRLS.

    لكلّ منطقة (+ إجماليّ): عدد القرارات/النتائج، نسبة النجاح من outcome_record.success،
    مستوى الدليل/العيّنات نحو field_verified، آخر نشاط. 404 إن كان العلم مُطفأ (إغلاق مرن).
    503 عند تعذّر القاعدة. التجميع نقيّ (summarize_learning)؛ counts حقيقيّة، الناقص ⇒ None/0.
    """
    if not _learning_dashboard_enabled():
        raise HTTPException(
            status_code=404,
            detail="ميزة لوحة حلقة التعلّم غير مُفعَّلة (اضبط FEATURE_LEARNING_DASHBOARD).",
        )
    if get_platform_decision_sor_mode().strict_decision_service_required:
        return await _owner_summary(user)
    try:
        async with tenant_connection(user) as conn:
            drows = await conn.fetch(
                f"SELECT region, created_at FROM decision_record WHERE {ON_VISIBLE_DECISION}"
            )
            orows = await conn.fetch(
                "SELECT outcome_id, tenant_id, field_id, region, decision_id, success, metrics, "
                f"planned, actual, stage, created_at FROM outcome_record WHERE {ON_VISIBLE_OUTCOME}"
            )
            # Optional v49/v66 bridge: these tables may be absent in partial deployments.
            # Absence must not hide outcome_record evidence or turn the dashboard into 503.
            # كلُّ قراءة اختياريّة داخل نقطة حفظ (معاملة متداخلة): خطأُ «جدول غائب» كان يُفسِد
            # معاملةَ tenant_connection الخارجيّة فيفشل الالتزامُ ويعود 503 رغم الالتقاط
            # (Copilot على #1001).
            rorows = []
            dispatch_rows = []
            try:
                async with conn.transaction():
                    # v49 بلا عمود region — يُشتقّ من الحقل (fields.region) كي تُجمَّع صفوفُ
                    # تعلّم الغلّة تحت منطقتها لا تحت `_unspecified` (Copilot على #1001).
                    rorows = await conn.fetch(
                        "SELECT ro.outcome_id, ro.tenant_id, ro.field_id, ro.farm_id, ro.season_id, ro.crop, "
                        "ro.recommendation_id, ro.predicted_yield_t_ha, ro.actual_yield_t_ha, "
                        "ro.accepted, ro.matured_within_lag, ro.issued_at, ro.outcome_recorded_at, "
                        "f.region AS region FROM recommendation_outcomes ro "
                        "LEFT JOIN fields f ON f.field_id = ro.field_id "
                        f"WHERE {on_visible_field('ro.field_id')}"
                    )
            except Exception:  # noqa: BLE001 — optional bridge table; absence ⇒ zero yield-learning rows
                rorows = []
            try:
                async with conn.transaction():
                    dispatch_rows = await conn.fetch(
                        "SELECT recommendation_id, decision_id FROM dispatch_decisions "
                        f"WHERE {ON_VISIBLE_DISPATCH}"
                    )
            except Exception:  # noqa: BLE001 — optional link table; absence ⇒ no soft linking
                dispatch_rows = []
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة حلقة التعلّم", e) from e

    # تطبيع الصفوف لمدخلات التجميع النقيّ (metrics JSONB ⇒ dict؛ created_at كما هو).
    decision_rows = [{"region": r["region"], "created_at": r["created_at"]} for r in drows]
    outcome_rows = [
        {
            "outcome_id": r["outcome_id"],
            "tenant_id": str(r["tenant_id"]) if r["tenant_id"] is not None else None,
            "field_id": r["field_id"],
            "region": r["region"],
            "decision_id": r["decision_id"],
            "success": r["success"],
            "metrics": _loads(r["metrics"]) or {},
            "planned": _loads(r["planned"]),
            "actual": _loads(r["actual"]),
            "stage": r["stage"],
            "created_at": r["created_at"],
        }
        for r in orows
    ]
    recommendation_outcomes = [
        {
            "outcome_id": r["outcome_id"],
            "tenant_id": str(r["tenant_id"]) if r["tenant_id"] is not None else None,
            "field_id": r["field_id"],
            "farm_id": r["farm_id"],  # U01: وحدةُ التكرار تصل إلى أعداد الاستقلال
            "region": r["region"],  # من fields.region (v49 بلا منطقة)
            "season_id": r["season_id"],
            "crop": r["crop"],
            "recommendation_id": r["recommendation_id"],
            "predicted_yield_t_ha": r["predicted_yield_t_ha"],
            "actual_yield_t_ha": r["actual_yield_t_ha"],
            "accepted": r["accepted"],
            "matured_within_lag": r["matured_within_lag"],
            "issued_at": r["issued_at"],
            "outcome_recorded_at": r["outcome_recorded_at"],
        }
        for r in rorows
    ]
    dispatch_links = {
        r["recommendation_id"]: r["decision_id"]
        for r in dispatch_rows
        if r["recommendation_id"] and r["decision_id"]
    }

    summary = summarize_learning_with_reconciled_outcomes(
        decision_rows,
        outcome_rows,
        recommendation_outcomes,
        dispatch_links=dispatch_links,
    )
    # تنسيق الطوابع الزمنيّة (datetime ⇒ ISO) في اللقطة المُجمَّعة — التجميع نفسه يبقى نقيّاً.
    _isoformat_stamps(summary)
    return summary


_STAMP_KEYS = ("last_decision_at", "last_outcome_at", "last_activity_at")


def _isoformat_stamps(summary: dict) -> None:
    """ينسّق طوابع كلّ منطقة + الإجماليّ إلى ISO (datetime ⇒ str) في المكان — لا منطق تجميع.

    التجميع النقيّ (summarize_learning) يمرّر created_at كما وَرَد (datetime من asyncpg)؛
    نُنسّقه هنا في طبقة الموجِّه (حدود I/O) لإبقاء منطق التجميع حتميّاً بلا اعتماد نوعٍ زمنيّ.
    """

    def _iso(snap: dict) -> None:
        for k in _STAMP_KEYS:
            v = snap.get(k)
            if v is not None and hasattr(v, "isoformat"):
                snap[k] = v.isoformat()

    for region_snap in summary.get("regions", []):
        _iso(region_snap)
    if summary.get("overall"):
        _iso(summary["overall"])
