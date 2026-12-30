"""api/routers/learning.py — التعلّم والمعايرة (Learning & Calibration)
====================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد
تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from api.api_models import ExternalPriorBlendRequest
from api.calibration_ingest import evaluate_prediction_candidate
from api.harvest_models import yield_prediction_scope
from api.learning_feedback import (
    ON_VISIBLE_RECOMMENDATION_OUTCOME,
    list_pending_learning_proposals,
    read_learning_proposal,
    record_learning_proposal_review,
)
from api.platform_runtime import (
    _db_unavailable,
    get_current_user,
    require_permission,
    tenant_connection,
)

router = APIRouter()

# صفوف تقييم معايرة توقّع الغلّة (evaluate_prediction_candidate في api/calibration_ingest.py).
SCOPED_YIELD_ROWS_SQL = """
SELECT ro.outcome_id, ro.field_id, ro.season_id, ro.farm_id, ro.crop,
       ro.predicted_yield_t_ha, ro.actual_yield_t_ha, ro.matured_within_lag,
       ro.outcome_recorded_at, r.issued_at, r.recommendation
FROM recommendation_outcomes ro
JOIN recommendations r ON r.tenant_id=ro.tenant_id AND r.rec_id=ro.recommendation_id
  AND r.field_id=ro.field_id AND r.farm_id=ro.farm_id AND r.crop=ro.crop
JOIN fields f ON f.field_id=ro.field_id AND f.tenant_id=ro.tenant_id
JOIN seasons s ON s.tenant_id=ro.tenant_id AND s.field_id=ro.field_id AND s.season_id=ro.season_id
WHERE ro.tenant_id=$1::uuid AND ro.crop=$2
  AND r.provenance->'yield_prediction_context' = $3::jsonb
  AND s.cultivar IS NOT DISTINCT FROM $4::text
  AND ro.outcome_recorded_at <= $5
  AND NOT EXISTS (
      SELECT 1 FROM recommendations duplicate
      WHERE duplicate.tenant_id=r.tenant_id AND duplicate.rec_id=r.rec_id
        AND duplicate.id<>r.id
  )
ORDER BY r.issued_at, ro.outcome_id
"""


@router.post("/api/v1/learning/external-prior-blend")
def external_prior_blend(
    req: ExternalPriorBlendRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يمزج سابقة خارجيّة منشورة ببيانات اليمن بوزن تدرّجي n/(n+K) — تظافر قرائن صادق.

    للاستفادة من مشاريع/أوراق خارجيّة (مثل CropSight-US) لمحاصيل تُزرَع في اليمن:
    السابقة الخارجيّة قرينة ضعيفة متلاشية (ثقة ≤50%، غير متحقّقة محلّيّاً)، تتلاشى
    كلّما تراكم محلّي. محصول غير مزروع في اليمن ⇒ غير منطبق (لا استيراد قيمة أجنبيّة).
    دون الحجم المطلوب: تلميح يُصعَّد لمرشد عبر human_escalation.
    """
    from core.engines.external_prior_blend import blend_external_prior

    return blend_external_prior(
        req.external_prior,
        req.local_estimate,
        req.n_local,
        crop_grown_in_yemen=req.crop_grown_in_yemen,
        external_credibility=req.external_credibility,
    )


@router.get("/api/v1/learning/activation-status")
async def learning_activation_status(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """حالة بوّابة تفعيل التعلّم للمستأجر — مدفوعة بتدفّق البيانات (v49).

    تُحسب الأعداد حيّاً من recommendation_outcomes عبر RLS: إجماليّ التوصيات،
    المكتملة (نتيجة مسجّلة)، المقبولة، وضمن نافذة النضج. قبل العتبة: خاملة بصدق
    (لا تتظاهر بتعلّم لم يبدأ). جدول غير مفعَّل ⇒ لقطة صفريّة صريحة.
    """
    import asyncpg as _asyncpg
    from core.learning_activation import DataFlowSnapshot, evaluate_activation

    tenant = str(getattr(user, "tenant_id", ""))
    total = completed = accepted = within_lag = 0
    schema_ready = True
    try:
        async with tenant_connection(user) as conn:
            try:
                async with conn.transaction():  # savepoint — يعزل غياب الجدول
                    row = await conn.fetchrow(
                        f"""SELECT COUNT(*) AS total,
                                  COUNT(*) FILTER (WHERE actual_yield_t_ha IS NOT NULL) AS completed,
                                  COUNT(*) FILTER (WHERE accepted) AS accepted,
                                  COUNT(*) FILTER (
                                      WHERE matured_within_lag AND actual_yield_t_ha IS NOT NULL
                                  ) AS within_lag
                           FROM recommendation_outcomes
                           WHERE {ON_VISIBLE_RECOMMENDATION_OUTCOME}"""
                    )
                total = int(row["total"] or 0)
                completed = int(row["completed"] or 0)
                accepted = int(row["accepted"] or 0)
                within_lag = int(row["within_lag"] or 0)
            except (_asyncpg.UndefinedTableError, _asyncpg.UndefinedColumnError):
                schema_ready = False
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("حالة تفعيل التعلّم", e) from e

    snapshot = DataFlowSnapshot(
        tenant_id=tenant,
        completed_outcomes=completed,
        total_recommendations=total,
        accepted_recommendations=accepted,
        outcomes_within_lag=within_lag,
    )
    result = evaluate_activation(snapshot)
    result["schema_ready"] = schema_ready
    result["live_data_wired"] = schema_ready
    result["data_source_note_ar"] = (
        "الأعداد تُحسب حيّاً من recommendation_outcomes عبر RLS (v49 مُفعَّل). "
        "البوّابة مدفوعة بالبيانات: خاملة بصدق حتى تتراكم نتائج كافية وناضجة."
        if schema_ready
        else "جدول recommendation_outcomes غير مفعَّل — لقطة صفريّة صريحة (خاملة)."
    )
    return result


async def _read_prediction_outcomes(user: UserSchema, crop_id: str | None):
    """Return tenant-scoped persisted pairs, or None when their schema is unavailable."""
    import asyncpg as _asyncpg

    async with tenant_connection(user) as conn:
        try:
            async with conn.transaction():  # savepoint — يعزل غياب الجدول
                # وحدة التكرار = المزرعة (farm_id) لا المستأجِر: تحت RLS يكون
                # tenant_id ثابتاً، فعدّه لا يقيس الاستقلال (تفادي pseudoreplication).
                q = (
                    "SELECT predicted_yield_t_ha AS pred, actual_yield_t_ha AS act, "
                    "crop AS crop_id, farm_id::text AS fid, accepted, matured_within_lag "
                    "FROM recommendation_outcomes "
                    "WHERE predicted_yield_t_ha IS NOT NULL "
                    "AND actual_yield_t_ha IS NOT NULL "
                    f"AND {ON_VISIBLE_RECOMMENDATION_OUTCOME}"
                )
                params: list = []
                if crop_id:
                    q += " AND crop = $1"
                    params.append(crop_id)
                return await conn.fetch(q, *params)
        except (_asyncpg.UndefinedColumnError, _asyncpg.UndefinedTableError):
            return None


async def _evaluate_scoped_prediction(user, crop_id, region, cultivar, model_version, cutoff):
    now = datetime.now(UTC)
    if (
        not all(value and value.strip() for value in (crop_id, region, model_version))
        or cutoff is None
        or cutoff.utcoffset() is None
        or cutoff >= now
    ):
        raise HTTPException(
            422, detail="scoped_calibration_requires_crop_region_model_and_past_cutoff"
        )
    cutoff = cutoff.astimezone(UTC)
    scope = yield_prediction_scope(
        crop_id=crop_id, region=region, cultivar=cultivar, model_version=model_version
    )
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                SCOPED_YIELD_ROWS_SQL,
                str(user.tenant_id),
                crop_id,
                json.dumps(scope),
                cultivar,
                now,
            )
    except Exception as exc:
        raise _db_unavailable("تقييم تصحيح تنبؤ الغلة", exc) from exc
    return evaluate_prediction_candidate(rows, scope=scope, cutoff=cutoff)


@router.get("/api/v1/learning/prediction-calibration")
async def prediction_calibration_status(
    crop_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
    region: str | None = None,
    cultivar: str | None = None,
    model_version: str | None = None,
    cutoff: datetime | None = None,
):
    """حالة معايرة التنبّؤ من التاريخ المتراكم (الانحياز المنهجي + التصحيح التدريجي).

    يحلّل أزواج (توقّع,نتيجة) التاريخيّة: هل نُفرط/نُقلّل منهجيّاً؟ ويطبّق تصحيحاً
    متدرّجاً (shrinkage). قبل عيّنة كافية: لا تصحيح (النموذج الأساسي كما هو).

    جدول recommendation_outcomes مُفعَّل (v49)؛ يُحلّل أزواجه الفعليّة عبر RLS.
    بلا أزواج كافية (≥3، ≥2 مزرعة) يُرجِع «عيّنة غير كافية» بصدق (correction_factor=1.0).
    """
    if any(value is not None for value in (region, cultivar, model_version, cutoff)):
        return await _evaluate_scoped_prediction(
            user, crop_id, region, cultivar, model_version, cutoff
        )

    from core.learning.prediction_calibration import (
        PredictionPair,
        analyze_systematic_bias,
    )
    from core.outcome_reconciler import recommendation_outcome_eligibility

    pairs: list = []
    excluded: dict[str, int] = {}
    try:
        rows = await _read_prediction_outcomes(user, crop_id)
        schema_ready = rows is not None
        # F9: سياسةُ الأهليّة المشتركة (U02) قبل المعايرة — نتيجةٌ غير ناضجة أو غير منتهية
        # لا تدخل الانحياز. دقّةُ التوقّع لا تشترط القبول (كما في learning_feedback).
        for r in rows or ():
            verdict = recommendation_outcome_eligibility(
                {
                    "predicted_yield_t_ha": r["pred"],
                    "actual_yield_t_ha": r["act"],
                    "matured_within_lag": r["matured_within_lag"],
                },
                require_acceptance=False,
            )
            if verdict["eligible"]:
                pairs.append(
                    PredictionPair(float(r["pred"]), float(r["act"]), r["crop_id"], r["fid"])
                )
            else:
                reason = str(verdict["reason"])
                excluded[reason] = excluded.get(reason, 0) + 1
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("معايرة التنبّؤ", e) from e

    result = analyze_systematic_bias(pairs)
    # live_data_wired = جاهزيّة الربط/المخطّط (لا وجود الأزواج)؛ has_pairs منفصل.
    result["schema_ready"] = schema_ready
    result["live_data_wired"] = schema_ready
    result["has_pairs"] = bool(pairs)
    result["excluded_count"] = sum(excluded.values())
    result["excluded_reasons"] = excluded
    result["data_source_note_ar"] = (
        "الأزواج من recommendation_outcomes (توقّع تاريخي + نتيجة فعليّة) عبر RLS "
        "(v49 مُفعَّل)، ووحدة التكرار = المزرعة (farm_id) لا المستأجِر (تفادي "
        "pseudoreplication). بلا أزواج كافية: «عيّنة غير كافية» بصدق (لا تصحيح)."
    )
    return result


# ── مراجعة مرشَّحات التعلّم المحكومة (G14 / F-D02) ─────────────────────────────────────
# ``governed_model_promotion_candidates`` و``irrigation_learning_proposals`` تُكتبان بـ
# ``review_required`` و``auto_promote``/``auto_adjust`` = FALSE ولم يكن لهما مسارُ مراجعة.
# مساران: القائمة المعلَّقة، وتسجيلُ قرارٍ بهويّةٍ وزمنٍ وسبب. **التسجيلُ ليس تطبيقاً**: لا
# ترقيةَ ولا تعديلَ ولا استدعاءَ لسجلّ النماذج أو محرّك الريّ (``applied: False`` دائماً).
# الصلاحية ``DECISION_MODEL_ACTIVATION_APPROVE`` — صلاحيّةُ مراجعة تفعيل النماذج نفسُها
# (``decision_review.review_model_activation_request_boundary``)؛ لا دورَ جديد.
LearningProposalKind = Literal["model_promotion", "irrigation"]


class LearningProposalReview(BaseModel):
    """قرار المراجِع: ``accept``/``reject`` مع سببٍ غير فارغ."""

    decision: Literal["accept", "reject"]
    reason: str = Field(min_length=1, max_length=2000)
    # مرشَّحٌ مجمَّع يحمل ``pool_digest`` في دليله: الاعتمادُ يُسمّي البصمةَ التي رآها المراجِع.
    reviewed_proposal_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reviewed_pool_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reason required")
        return value.strip()


@router.get("/api/v1/learning/governed-proposals")
async def list_governed_learning_proposals(
    kind: LearningProposalKind | None = None,
    proposal_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_ACTIVATION_APPROVE)),
):
    """المرشَّحات المعلَّقة (غير ``approved``/``rejected``) للمستأجِر — قراءةٌ فقط تحت RLS."""
    try:
        async with tenant_connection(user) as conn:
            if proposal_id is not None:
                if not kind or not proposal_id.strip():
                    raise HTTPException(422, "proposal kind and id required")
                try:
                    items = [await read_learning_proposal(conn, kind, proposal_id)]
                except LookupError as exc:
                    raise HTTPException(404, "learning proposal not found") from exc
            else:
                items = await list_pending_learning_proposals(conn, kind=kind, limit=limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قائمة مرشَّحات التعلّم", e) from e
    return {
        "tenant_id": str(user.tenant_id),
        "items": items,
        "count": len(items),
        "read_only": True,
    }


@router.post("/api/v1/learning/governed-proposals/{kind}/{proposal_id}/review")
async def review_governed_learning_proposal(
    kind: LearningProposalKind,
    proposal_id: str,
    req: LearningProposalReview,
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_ACTIVATION_APPROVE)),
):
    """يسجّل قرار المراجِع ولا يطبّقه: ``status`` + ``reviewed_by`` + ``reviewed_at`` وحدثُ السبب.

    مستأجِرٌ آخر/معرّفٌ مجهول ⇒ 404 (RLS). القرارُ نفسه ثانيةً ⇒ إعادةٌ بلا حدثٍ ثانٍ؛ المعاكس ⇒ 409.
    انتقالٌ مرفوض (اعتمادٌ من غير ``review_ready``، بصمةُ مجمّعٍ لا تطابق) ⇒ 409.
    """
    try:
        async with tenant_connection(user) as conn:
            return await record_learning_proposal_review(
                conn,
                kind=kind,
                proposal_id=proposal_id,
                decision=req.decision,
                reason=req.reason,
                reviewed_by=str(user.user_id),
                tenant_id=str(user.tenant_id),
                reviewed_pool_digest=req.reviewed_pool_digest,
                reviewed_proposal_digest=req.reviewed_proposal_digest,
                expected_digest=req.expected_digest,
            )
    except LookupError as e:
        raise HTTPException(status_code=404, detail="learning proposal not found") from e
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق (لا قرارَ مُسجَّلٌ جزئيّاً)
        raise _db_unavailable("تسجيل مراجعة مرشَّح التعلّم", e) from e
