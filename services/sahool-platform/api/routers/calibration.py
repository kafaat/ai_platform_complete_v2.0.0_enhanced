"""api/routers/calibration.py — كشف ملفّات المعايرة الإقليميّة (#382)

GET فقط (قراءة بنية ثابتة): يكشف الملفّ العامّ وملفّات المناطق اليمنيّة الخمس مع
وسم `validated` صريح — فيرى المستخدم أيّ القيم مُعايَرة ميدانيّاً وأيّها افتراضات عامّة.

محفوظ النمط: مُسجَّل في main (يمرّ حارس التفكيك). `Depends(get_current_user)` اتّساقاً.
"""

from __future__ import annotations

import json as _json
from datetime import UTC, datetime

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api import farm_scope
from api.adaptive_calibration import propose_calibration_adjustment
from api.api_models import (
    AdaptApplyRequest,
    AdaptFromEvidenceRequest,
    EvidenceReviewRequest,
    FeedbackRequest,
    ProposeValuesRequest,
)
from api.calibration import all_regions, apply_region_override, get_calibration, normalize_region
from api.calibration_ingest import (
    GuardedIrrigationCalibrationRequest,
    IrrigationCalibrationRequest,
    _json_value,
    consume_stress_review,
    evidence_digest,
    guarded_irrigation_calibration,
    irrigation_calibration_effect,
    irrigation_calibration_scope,
    record_irrigation_calibration,
    resolve_irrigation_calibration,
    validate_region_calibration,
)
from api.calibration_ingest import resolve_stress_review as _resolve_stress_review
from api.calibration_ingest import save_stress_review as _save_stress_review
from api.decision_lineage import ensure_decision_id, lineage_stage
from api.evidence_registry import evidence_from_persisted_outcomes
from api.field_context import _field_season_context, active_season_row
from api.learning_feedback import learning_feedback
from api.platform_runtime import (
    _db_unavailable,
    _emit_domain_event,
    get_current_user,
    require_permission,
    tenant_connection,
)

router = APIRouter()


# ── قراءة دفعة نتائج الإجهاد لمراجعة الدليل (كانت api/calibration_evidence_review.py) ──
# الاستعلام هنا لا في calibration_ingest: هذا الملفّ يقرأ outcome_record أصلاً، فلا موقعَ وصولٍ
# جديداً (scripts/architecture/s5_exec_01_edge_freeze.py). الحفظ والحلّ والاستهلاك في
# calibration_ingest ويأخذان هذا القارئ معاملاً.


async def read_stress_cohort(conn, tenant, region, refs):
    # Writers do not normalize outcome_record.region: the field outcome form sends none
    # (NULL) and others may store 'إب' for 'ibb'. Scope by the field's normalized governorate;
    # a stored region must normalize to the same key.
    records = await conn.fetch(
        """SELECT o.outcome_id, o.decision_id, o.field_id, o.region, o.planned, o.actual,
                  o.created_at, o.metrics, f.gov
           FROM outcome_record o
           JOIN fields f ON f.field_id=o.field_id AND f.tenant_id=o.tenant_id
           WHERE o.tenant_id=$1::uuid AND o.outcome_id=ANY($2::varchar[])
           ORDER BY o.outcome_id FOR SHARE OF o""",
        tenant,
        sorted(refs),
    )
    if len(records) != len(refs):
        raise HTTPException(409, detail="review_outcomes_missing_or_out_of_scope")
    samples = []
    cohort = []
    decisions = set()
    fields = set()
    for row in records:
        if normalize_region(row["gov"])[0] != region:
            raise HTTPException(409, detail="review_field_region_mismatch")
        if row["region"] is not None and normalize_region(row["region"])[0] != region:
            raise HTTPException(409, detail="review_outcome_region_mismatch")
        predicted = _json_value(row["planned"]).get("predicted_stress_days")
        observed = _json_value(row["actual"]).get("observed_stress_days")
        if type(predicted) is not int or type(observed) is not int or min(predicted, observed) < 0:
            raise HTTPException(422, detail="review_requires_paired_stress_days")
        # The reviewer vouches for what was observed, not for what the decision had predicted.
        recorded = (_json_value(row["metrics"]) or {}).get("outcome_provenance") or {}
        labels = recorded.get("planned_sources") or {}
        if labels.get("predicted_stress_days") != "decision_record":
            raise HTTPException(422, detail="review_requires_prediction_from_the_decision")
        if not row["decision_id"] or row["decision_id"] in decisions:
            raise HTTPException(422, detail="review_requires_distinct_decisions")
        decisions.add(row["decision_id"])
        fields.add(row["field_id"])
        stamp = row["created_at"].isoformat()
        cohort.append(
            {
                "outcome": row["outcome_id"],
                "decision": row["decision_id"],
                "field": row["field_id"],
                "predicted": predicted,
                "observed": observed,
                "created_at": stamp,
                "observation_ref": refs[row["outcome_id"]],
            }
        )
        samples.append(
            {
                "field_id": row["field_id"],
                "tenant_id": tenant,
                "created_at": stamp,
                "metrics": {
                    "n_evaluated": 1,
                    "n_success": int(observed <= predicted),
                    "success_flags": [],
                },
            }
        )
    evidence = evidence_from_persisted_outcomes(region, samples, reviewed=True)
    if len(fields) < 2 or evidence["evidence_level"] != "field_verified":
        raise HTTPException(422, detail="review_requires_complete_multifield_cohort")
    delta = sum(row["observed"] - row["predicted"] for row in cohort) / len(cohort)
    return evidence, delta, evidence_digest(cohort)


async def save_stress_review(conn, tenant, region, actor, req, baseline):
    return await _save_stress_review(conn, tenant, region, actor, req, baseline, read_stress_cohort)


async def resolve_stress_review(conn, tenant, region, review_id, baseline):
    return await _resolve_stress_review(
        conn, tenant, region, review_id, baseline, read_stress_cohort
    )


# F8: كتابةُ المعايرة المُدامة (تطبيق تكيّف · تثبيت تجاوز · حذفه) تغيّر قرارات المستأجِر كلّها —
# لا تكفيها المصادقة؛ تلزم صلاحيةُ تشغيل المعايرة (CALIBRATION_RUN) نفسها التي تحرس TrueUp.


# ── سجلّ تدقيق المعايرة (Calibration Audit Trail, v84) ─────────────────────────
# يُدوّن كلّ تغيير معايرة (تثبيت/عَكْس/تطبيق تكيّف) في جدول append-only calibration_audit
# مع لقطة القيم قبل/بعد + المصدر + المنفِّذ — فيصبح «من غيّر المعايرة ومتى وماذا» متتبَّعاً.
async def _read_override_values(conn, region: str) -> dict | None:
    """يقرأ القيم المُدامة الحاليّة لمنطقة (قبل upsert/delete) لتدقيق old_values —
    best-effort: لا تجاوز/تعذّر القراءة ⇒ None (لا تلفيق)."""
    try:
        row = await conn.fetchrow(
            "SELECT override_values FROM calibration_override WHERE region = $1", region
        )
    except Exception:  # noqa: BLE001 — قراءة تدقيق best-effort لا تكسر الكتابة
        return None
    if row is None:
        return None
    ov = row["override_values"]
    if isinstance(ov, str):
        ov = _json.loads(ov)
    return ov


async def _append_calibration_audit(
    conn,
    user: UserSchema,
    region: str,
    action: str,
    old_values: dict | None,
    new_values: dict | None,
    source_ar: str | None,
) -> None:
    """يُدرِج قيد تدقيق append-only ضمن **نفس معاملة** نقطة الكتابة (بعد كتابة
    calibration_override مباشرةً)، داخل **savepoint** best-effort: نجاحه ذرّيّ مع
    الكتابة الأصليّة، وفشله (مثلاً غياب الجدول قبل تطبيق v84) يُبتلَع ولا يُجهض الكتابة
    الأصليّة. الصدق: append-only (لا UPDATE/DELETE للسجلّ)؛ old_values قد تكون None إن
    لم تُقرأ القيم السابقة (لا تلفيق). يُصدِر CALIBRATION_AUDIT_RECORDED.
    """
    try:
        async with conn.transaction():  # SAVEPOINT داخل معاملة tenant_connection
            await conn.execute(
                """INSERT INTO calibration_audit
                    (tenant_id, region, action, old_values, new_values, source_ar, actor)
                   VALUES ($1::uuid, $2, $3, $4::jsonb, $5::jsonb, $6, $7)""",
                str(user.tenant_id),
                region,
                action,
                _json.dumps(old_values) if old_values is not None else None,
                _json.dumps(new_values) if new_values is not None else None,
                source_ar,
                str(user.user_id),
            )
        await _emit_domain_event(
            conn,
            user,
            "CALIBRATION_AUDIT_RECORDED",
            "calibration_audit",
            region,
            {"region": region, "action": action},
        )
    except Exception:  # noqa: BLE001 — تدقيق best-effort: فشله لا يكسر الكتابة الأصليّة
        pass


@router.get("/api/v1/calibration")
def list_calibration(user: UserSchema = Depends(get_current_user)):
    """كلّ ملفّات المعايرة (العامّ + المناطق اليمنيّة) مع وسم التحقّق."""
    return {
        "generic": get_calibration(None).to_dict(),
        "regions": [get_calibration(r).to_dict() for r in all_regions()],
        "validated_count": sum(get_calibration(r).validated for r in all_regions()),
        "note_ar": "المناطق غير المُتحقَّقة ترث الافتراضات العامّة — تحتاج قياسات ميدانيّة",
    }


@router.get("/api/v1/calibration/{region}")
def get_region_calibration(region: str, user: UserSchema = Depends(get_current_user)):
    """ملفّ معايرة منطقة واحدة (يطبّع العربيّة؛ المجهولة ⇒ العامّ)."""
    return get_calibration(region).to_dict()


# قارئٌ واحد لصفوف الدليل المُدام (ثلاثُ نقاط): يختار هويّةَ الوحدة كاملةً — field_id وtenant_id —
# فتصحّ أعدادُ الاستقلال (Copilot على #1001: كان tenant_id يُسقَط في القرّاء الثلاثة).
_PERSISTED_EVIDENCE_SQL = (
    "SELECT metrics, created_at, field_id, tenant_id FROM outcome_record WHERE region = $1 "
    "ORDER BY created_at ASC"
)

# U01: لا مسارَ مراجعةٍ موثوق في API بعد — `field_verified` يشترط قراراً مراجَعاً لا يُقرأ ولا
# يُخزَّن لهذه الصفوف، فبوّابةُ التكيّف من الدليل المُدام تبقى عند `field_sample_complete` **صراحةً**.
_REVIEW_GATE = {
    "reviewed": False,
    "reason_ar": (
        "يلزم معرّف مراجعة مختصّ سارية مرتبطة بنتائج الإجهاد المحفوظة. "
        "بوابة التطبيق مغلقة حتى تُحدَّد المراجعة."
    ),
}


def _persisted_evidence_rows(db_rows) -> list[dict]:
    rows: list[dict] = []
    for r in db_rows:
        m = r["metrics"]
        if isinstance(m, str):
            m = _json.loads(m)
        created = r["created_at"]
        rows.append(
            {
                "metrics": m,
                "created_at": created.isoformat() if created else None,
                "field_id": r["field_id"],
                "tenant_id": str(r["tenant_id"]) if r["tenant_id"] is not None else None,
            }
        )
    return rows


@router.get("/api/v1/calibration/{region}/evidence/persisted")
async def get_persisted_region_evidence(
    region: str,
    user: UserSchema = Depends(get_current_user),
):
    """دليل المنطقة التراكميّ المُدام — يُجمّع نتائج outcome_record المحفوظة (P0-2).

    يُغلق فجوة «دليل عابر»: بدل تمرير النتائج في الطلب (المسار المُتقاعد POST …/evidence)، يقرأ هنا
    النتائج **المُدامة** للمستأجِر في هذه المنطقة (معزولة بـRLS) ويجمّعها — فيتراكم الدليل
    نحو عتبة التحقّق عبر الزمن، ويُغذّي /feedback و/adapt-from-evidence بدليل حقيقيّ. قراءة فقط؛ 503 عند
    تعذّر القاعدة. مسار قراءة (يتطلّب Postgres؛ مُختبَر تكامليّاً). الصدق: المنطق نفسه
    (evidence_from_persisted_outcomes ⇒ aggregate_evidence) — لا عتبة مكرّرة.
    """
    prof = get_calibration(region)
    try:
        async with tenant_connection(user) as conn:
            db_rows = await conn.fetch(_PERSISTED_EVIDENCE_SQL, prof.region)
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة دليل المنطقة المُدام", e) from e

    rows = _persisted_evidence_rows(db_rows)

    return evidence_from_persisted_outcomes(
        prof.region,
        rows,
        expert_calibrated=prof.evidence_level == "expert_opinion",
    )


@router.post("/api/v1/calibration/feedback")
def compute_learning_feedback(
    req: FeedbackRequest,
    user: UserSchema = Depends(get_current_user),
):
    """حلقة التغذية الراجعة: تقترح أين المعايرة ضعيفة وأيّ المعاملات تحتاج مراجعة بشريّة.

    صدق: اقتراحات فقط — `auto_adjust=False` صريح؛ القرار للإنسان (Adaptive لاحقاً).
    """
    return learning_feedback([r.model_dump() for r in req.evidence_records])


@router.post("/api/v1/calibration/{region}/adapt-from-evidence")
async def propose_region_adaptation_from_evidence(
    region: str,
    req: AdaptFromEvidenceRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يقترح تعديل المعايرة محروساً بدليل **مُدام** متراكم (لا حمولة طلب).

    يُغلق حلقة التعلّم: يقرأ نتائج outcome_record المحفوظة للمنطقة (معزولة بـRLS) ويبني منها
    الدليل التراكميّ، ثمّ يطبّق بوّابة التكيّف عليه — فيعتمد القرار على دليل حقيقيّ مُتراكم عبر
    الزمن لا على نتائج مُمرَّرة في الطلب. صدق: applied=False (يقترح ولا يطبّق)؛ البوّابة كما هي.
    مسار قراءة (يتطلّب Postgres؛ مُختبَر تكامليّاً).
    """
    prof = get_calibration(region)
    try:
        async with tenant_connection(user) as conn:
            effective, ev, delta, gate = await _adaptation_evidence(conn, user, prof, req.review_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("قراءة دليل المنطقة للتكيّف", exc) from exc

    out = propose_calibration_adjustment(effective, ev, mean_stress_delta=delta)
    did = ensure_decision_id(req.decision_id)
    out["decision_id"] = did
    out["lineage"] = lineage_stage(did, "adaptation", region=prof.region)
    out["evidence_source"] = "persisted_outcomes"
    out["evidence_used"] = ev
    out["review_gate"] = gate
    return out


@router.post("/api/v1/calibration/{region}/adapt-from-evidence/apply")
async def apply_region_adaptation_from_evidence(
    region: str,
    req: AdaptApplyRequest,
    user: UserSchema = Depends(require_permission(Permission.CALIBRATION_RUN)),
):
    """يُطبّق تكيّف المعايرة المحروس بالدليل المُدام على متجر المعايرة (v80) — يُغلق الحلقة.

    يربط طرفَي الحلقة: نتيجة⇒دليل⇒تكيّف⇒**معايرة مُدامة**⇒قرارات لاحقة. لا يُدِيم إلا إذا:
    (أ) confirm=True صريح (موافقة بشريّة)، (ب) الاقتراح auto_apply_eligible (دليل
    field_verified + ≥العتبة + إشارة اتّجاه + تغيير فعليّ)، (ج) القيم تجتاز حدود الأمان.
    غير ذلك ⇒ لا إدامة، يُرجِع الاقتراح كما هو (applied=False). الخطوة محدودة ومقصوصة (±0.05)
    وعكوسيّة (DELETE override). 422 بلا تأكيد/خارج الأمان، 503 عند تعذّر القاعدة. مسار كتابة.
    """
    did = ensure_decision_id(req.decision_id)
    if not req.confirm:
        raise HTTPException(
            status_code=422,
            detail="تطبيق التكيّف يتطلّب تأكيداً صريحاً (confirm=true) — مبدأ الصدق (لا تطبيق خفيّ).",
        )
    prof = get_calibration(region)
    accepted: dict | None = None
    source_ar: str | None = None
    try:
        async with tenant_connection(user) as conn:
            old_values = await _read_override_values(conn, prof.region)
            effective, ev, delta, gate = await _adaptation_evidence(
                conn, user, prof, req.review_id, old_values=old_values or {}
            )
            proposal = propose_calibration_adjustment(effective, ev, mean_stress_delta=delta)
            proposal["decision_id"] = did
            proposal["lineage"] = lineage_stage(did, "adaptation", region=prof.region)
            proposal["evidence_used"] = ev
            proposal["review_gate"] = gate

            # غير مؤهَّل (محروس/بلا إشارة/بلا تغيير) ⇒ لا إدامة، نُعيد الاقتراح كما هو.
            if not gate["reviewed"] or proposal.get("status") != "auto_apply_eligible":
                proposal["applied"] = False
                return proposal

            new_values = {p["parameter"]: p["proposed"] for p in proposal["proposals"]}
            source_ar = req.source_ar or (
                f"تكيّف آليّ محروس بدليل field_verified ({ev.get('sample_count', 0)} عيّنة) — {prof.region}"
            )
            # بوّابة أمان ثانية: القيم المقترَحة (المقصوصة) تجتاز حدود calibration_ingest.
            vres = validate_region_calibration(
                prof.region, {**(old_values or {}), **new_values}, source_ar=source_ar
            )
            if not (vres["validated"] and vres["ready_to_persist"]):
                proposal["applied"] = False
                proposal["validation"] = vres
                raise HTTPException(status_code=422, detail=proposal)
            accepted = vres["accepted"]

            # Reject a concurrent edit instead of activating a proposal against a stale baseline.
            persisted = await conn.fetchval(
                """WITH updated AS (
                       UPDATE calibration_override
                       SET override_values = $3::jsonb, source_ar = $4,
                           validated = TRUE, updated_at = now()
                       WHERE tenant_id = $1::uuid AND region = $2
                         AND override_values = $6::jsonb
                       RETURNING TRUE AS saved
                   ), inserted AS (
                       INSERT INTO calibration_override
                           (tenant_id, region, override_values, source_ar, validated, created_by)
                       SELECT $1::uuid, $2, $3::jsonb, $4, TRUE, $5
                       WHERE $6::jsonb IS NULL
                       ON CONFLICT (tenant_id, region) DO NOTHING
                       RETURNING TRUE AS saved
                   )
                   SELECT saved FROM updated UNION ALL SELECT saved FROM inserted""",
                str(user.tenant_id),
                prof.region,
                _json.dumps(accepted),
                source_ar,
                str(user.user_id),
                _json.dumps(old_values) if old_values is not None else None,
            )
            if not persisted:
                raise HTTPException(409, detail="calibration_override_changed")
            await consume_stress_review(
                conn, str(user.tenant_id), prof.region, str(user.user_id), gate, did, accepted
            )
            await _emit_domain_event(
                conn,
                user,
                "CALIBRATION_OVERRIDE_SET",
                "calibration_override",
                prof.region,
                {"region": prof.region, "fields": list(new_values), "via": "adaptation"},
                critical=True,  # حوكمة المعايرة — fail-closed
            )
            # تدقيق append-only: تطبيق تكيّف آليّ محروس بالدليل (نفس المعاملة، best-effort).
            # old_values = التجاوز السابق المقروء قبل الـupsert (None إن لم يوجد)؛ new = المُدام.
            await _append_calibration_audit(
                conn, user, prof.region, "adaptation_applied", old_values, accepted, source_ar
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("تطبيق تكيّف المعايرة", e) from e

    proposal["applied"] = True  # أُدِيم فعلاً في متجر المعايرة (عكوسيّ عبر DELETE)
    proposal["persisted_override"] = accepted
    proposal["source_ar"] = source_ar
    proposal["resolved"] = apply_region_override(prof.region, accepted, source_ar=source_ar)
    return proposal


@router.post("/api/v1/calibration/{region}/propose-values")
def propose_region_values(
    region: str,
    req: ProposeValuesRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يتحقّق من قيم معايرة مقترَحة لمنطقة ضدّ حدود زراعيّة آمنة — يقترح ولا يكتب.

    صدق: لا يُلفّق قيمة ولا يكتب إلى `_REGION_OVERRIDES`؛ يُرجِع `override_block`
    مُتحقَّقة لينسخها التشغيل يدويّاً بعد المراجعة (الاستمرار خطوة منفصلة).
    """
    return validate_region_calibration(
        region,
        {k: v for k, v in req.model_dump().items() if k != "source_ar" and v is not None},
        source_ar=req.source_ar,
    )


# ── المعايرة الإقليميّة المُدارة DB-backed (يُكمل البند 3) ─────────────────────────
# بدل تعديل _REGION_OVERRIDES في الكود، يُدِيم المستأجِر قيمه المُتحقَّقة في القاعدة
# (calibration_override، معزول بـRLS) — قابل للإدارة والتدقيق والعكس، بلا تلفيق.


@router.post("/api/v1/calibration/{region}/override")
async def set_region_override(
    region: str,
    req: ProposeValuesRequest,
    user: UserSchema = Depends(require_permission(Permission.CALIBRATION_RUN)),
):
    """يُدِيم قيم معايرة مُتحقَّقة لمنطقة (المستأجِر) في القاعدة — معايرة مُدارة DB-backed.

    يتحقّق أوّلاً (validate_region_calibration: حدود زراعيّة آمنة + مصدر provenance)؛ لا
    يُدِيم إلا قيماً **مقبولة مع مصدر** (upsert على tenant×region) + حدث CALIBRATION_OVERRIDE_SET.
    422 إن رُفِض حقل أو غاب المصدر (لا تلفيق، يُرجِع تفصيل التحقّق). 503 عند تعذّر القاعدة.
    مسار كتابة (يتطلّب Postgres). الصدق: يُدِيم المقبول فقط؛ القرار يبقى للمستخدم (لا تعديل خفيّ).
    """
    submitted = {k: v for k, v in req.model_dump().items() if k != "source_ar" and v is not None}
    result = validate_region_calibration(region, submitted, source_ar=req.source_ar)
    if not (result["validated"] and result["ready_to_persist"]):
        # لم يُتحقَّق (رفض/نقص مصدر) ⇒ لا إدامة؛ نُعيد سبب الرفض للمستخدم.
        raise HTTPException(status_code=422, detail=result)

    prof = get_calibration(region)
    accepted = result["accepted"]
    try:
        async with tenant_connection(user) as conn:
            # نقرأ القيم السابقة قبل الـupsert لتدقيق old_values (best-effort؛ تبقى
            # None إن لم يوجد تجاوز سابق أو تعذّرت القراءة — لا تلفيق).
            old_values = await _read_override_values(conn, prof.region)
            # إعادةُ إرسال التجاوز نفسِه لا تغيّر صفّاً ⇒ لا حدث ولا قيد تدقيق.
            written = await conn.fetchval(
                """INSERT INTO calibration_override AS c
                    (tenant_id, region, override_values, source_ar, validated, created_by)
                   VALUES ($1::uuid, $2, $3::jsonb, $4, TRUE, $5)
                   ON CONFLICT (tenant_id, region) DO UPDATE SET
                     override_values = EXCLUDED.override_values,
                     source_ar       = EXCLUDED.source_ar,
                     validated       = TRUE,
                     updated_at      = now()
                   WHERE (c.override_values, c.source_ar, c.validated)
                     IS DISTINCT FROM (EXCLUDED.override_values, EXCLUDED.source_ar, TRUE)
                   RETURNING region""",
                str(user.tenant_id),
                prof.region,
                _json.dumps(accepted),
                req.source_ar,
                str(user.user_id),
            )
            if written is not None:
                await _emit_domain_event(
                    conn,
                    user,
                    "CALIBRATION_OVERRIDE_SET",
                    "calibration_override",
                    prof.region,
                    {"region": prof.region, "fields": list(accepted.keys())},
                    critical=True,  # حوكمة المعايرة — fail-closed
                )
                # تدقيق append-only: تثبيت تجاوز (نفس المعاملة، best-effort). new=المقبول.
                await _append_calibration_audit(
                    conn, user, prof.region, "override_set", old_values, accepted, req.source_ar
                )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("إدامة معايرة المنطقة", e) from e

    return {
        "region": prof.region,
        "persisted": True,
        "accepted": accepted,
        "source_ar": req.source_ar,
        "resolved": apply_region_override(prof.region, accepted, source_ar=req.source_ar),
    }


@router.get("/api/v1/calibration/{region}/resolved")
async def get_resolved_region_calibration(
    region: str,
    user: UserSchema = Depends(get_current_user),
    raw_field_id: str | None = None,
):
    """ملفّ المنطقة بعد دمج تجاوز المستأجِر المُدام (إن وُجد) — معزول بـRLS.

    لا تجاوز مُدام ⇒ القاعدة الموروثة (override_source=inherited، validated=false). تجاوز
    مُدام ⇒ القيم المُعايَرة مطبَّقة (override_source=db_override). 503 عند تعذّر القاعدة.
    مسار قراءة (يتطلّب Postgres؛ مُختبَر تكامليّاً). الصدق: المنطق نفسه (apply_region_override).
    """
    prof = get_calibration(region)
    try:
        async with tenant_connection(user) as conn:
            if raw_field_id is not None:
                return await _raw_state(conn, user, prof.region, raw_field_id)
            row = await conn.fetchrow(
                "SELECT override_values, source_ar FROM calibration_override WHERE region = $1",
                prof.region,
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة معايرة المنطقة المُدامة", e) from e

    if row is None:
        return apply_region_override(prof.region, {})  # القاعدة الموروثة (لا تجاوز)
    ov = row["override_values"]
    if isinstance(ov, str):
        ov = _json.loads(ov)
    return apply_region_override(prof.region, ov, source_ar=row["source_ar"])


@router.get("/api/v1/calibration/overrides/all")
async def list_region_overrides(user: UserSchema = Depends(get_current_user)):
    """تجاوزات المعايرة المُدامة للمستأجِر (كلّ المناطق) — معزولة بـRLS، قراءة فقط.

    لإدارة الملفّات المُعايَرة (أيّ المناطق صار لها قيم مُدامة ومصدرها). 503 عند تعذّر القاعدة.
    """
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                "SELECT region, override_values, source_ar, validated, updated_at "
                "FROM calibration_override ORDER BY region"
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة تجاوزات المعايرة", e) from e

    items = []
    for r in rows:
        ov = r["override_values"]
        if isinstance(ov, str):
            ov = _json.loads(ov)
        updated = r["updated_at"]
        items.append(
            {
                "region": r["region"],
                "override_values": ov,
                "source_ar": r["source_ar"],
                "validated": r["validated"],
                "updated_at": updated.isoformat() if updated is not None else None,
            }
        )
    return {"overrides": items, "count": len(items)}


@router.delete("/api/v1/calibration/{region}/override")
async def delete_region_override(
    region: str,
    user: UserSchema = Depends(require_permission(Permission.CALIBRATION_RUN)),
):
    """يحذف تجاوز المنطقة المُدام ويعيدها للوراثة العامّة — عكوسيّة (مبدأ الصدق). معزول بـRLS.

    لا حالة خفيّة دائمة: المعايرة المُدارة قابلة للعكس متى تبيّن خطؤها. 503 عند تعذّر القاعدة.
    """
    prof = get_calibration(region)
    try:
        async with tenant_connection(user) as conn:
            # نقرأ السابق قبل الحذف لتدقيق old_values (best-effort — لا تلفيق).
            old_values = await _read_override_values(conn, prof.region)
            deleted = await conn.fetchval(
                "DELETE FROM calibration_override WHERE region = $1 RETURNING region", prof.region
            )
            # تدقيق append-only: عَكْس/حذف التجاوز (نفس المعاملة، best-effort).
            # old=السابق، new=None (عاد للوراثة العامّة). لا تجاوزَ قائم ⇒ لا قيد ولا حدث.
            if deleted is not None:
                await _append_calibration_audit(
                    conn, user, prof.region, "reverted", old_values, None, None
                )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("حذف معايرة المنطقة", e) from e
    return {"region": prof.region, "reverted": True}


def _audit_row(r) -> dict:
    """يُشكّل صفّ تدقيق نقيّاً (يفكّ JSONB إن جاء نصّاً، يطبّع التواريخ ISO) — للقراءة."""
    old = r["old_values"]
    if isinstance(old, str):
        old = _json.loads(old)
    new = r["new_values"]
    if isinstance(new, str):
        new = _json.loads(new)
    created = r["created_at"]
    return {
        "audit_id": str(r["audit_id"]),
        "region": r["region"],
        "action": r["action"],
        "old_values": old,
        "new_values": new,
        "source_ar": r["source_ar"],
        "actor": r["actor"],
        "created_at": created.isoformat() if created is not None else None,
    }


@router.get("/api/v1/calibration/{region}/audit")
async def get_region_calibration_audit(
    region: str,
    user: UserSchema = Depends(get_current_user),
):
    """سجلّ تدقيق المعايرة لمنطقة المستأجِر (الأحدث أوّلاً، معزول بـRLS) — قراءة فقط.

    يكشف كلّ تغيير معايرة مُدوَّن (override_set/reverted/adaptation_applied) مع لقطة القيم
    قبل/بعد + المصدر + المنفِّذ + الزمن — append-only فلا يُعدَّل ولا يُمحى. 503 عند تعذّر
    القاعدة. مسار قراءة (يتطلّب Postgres؛ مُختبَر تكامليّاً).
    """
    prof = get_calibration(region)
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                "SELECT audit_id, region, action, old_values, new_values, source_ar, actor, "
                "created_at FROM calibration_audit WHERE region = $1 "
                "AND action IN ('override_set', 'reverted', 'adaptation_applied') "
                "ORDER BY created_at DESC",
                prof.region,
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة سجلّ تدقيق المعايرة", e) from e

    items = [_audit_row(r) for r in rows]
    return {"region": prof.region, "audit": items, "count": len(items)}


async def _authorize_raw_field(conn, user, field_id):
    from core.authorization import has_permission

    if not has_permission(user, Permission.CALIBRATION_RUN):
        raise HTTPException(403, "calibration_permission_required")
    await farm_scope.require_server_farm_scope(conn, user)
    field = await conn.fetchrow(
        "SELECT farm_id::text AS farm_id FROM fields WHERE field_id=$1 AND tenant_id=$2::uuid FOR SHARE",
        field_id,
        str(user.tenant_id),
    )
    if not field or not farm_scope.allowed_on_stored_farm(
        user, Permission.CALIBRATION_RUN, field["farm_id"]
    ):
        raise HTTPException(404, "field_not_found")


async def _raw_context(conn, user, field_id):
    await _authorize_raw_field(conn, user, field_id)
    _, _, crop, stage, _ = await _field_season_context(conn, field_id)
    season = await active_season_row(conn, field_id)
    scope = await irrigation_calibration_scope(
        conn, str(user.tenant_id), field_id, season, crop, stage
    )
    if not scope:
        raise HTTPException(409, "irrigation_calibration_scope_unavailable")
    return scope, season, crop


async def _raw_state(conn, user, region, field_id):
    scope, season, crop = await _raw_context(conn, user, field_id)
    if scope["region"] != region:
        raise HTTPException(409, "review_field_region_mismatch")
    active = await resolve_irrigation_calibration(
        conn, str(user.tenant_id), scope, now=datetime.now(UTC)
    )
    effect = (
        await irrigation_calibration_effect(conn, field_id, season, crop)
        if active
        else {"takes_effect": False, "reason": "inactive"}
    )
    return {
        "scope": scope,
        "version": (active or {}).get("version"),
        "raw_fraction": (active or {}).get("raw_fraction"),
        "valid_until": (active or {}).get("valid_until"),
        "effect": effect,
    }


@router.post("/api/v1/calibration/fields/{field_id}/irrigation-raw")
async def change_field_irrigation_calibration(
    field_id: str,
    req: IrrigationCalibrationRequest | GuardedIrrigationCalibrationRequest,
    user: UserSchema = Depends(require_permission(Permission.CALIBRATION_RUN)),
):
    """Preview or record the reviewer's activation or revocation for the current growing stage."""
    try:
        async with tenant_connection(user) as conn:
            if isinstance(req, GuardedIrrigationCalibrationRequest):
                return await guarded_irrigation_calibration(conn, user, field_id, req)
            scope, season, crop = await _raw_context(conn, user, field_id)
            out = await record_irrigation_calibration(
                conn, str(user.tenant_id), str(user.user_id), scope, req
            )
            effect = (
                await irrigation_calibration_effect(conn, field_id, season, crop)
                if req.action == "activate"
                else {"takes_effect": False, "reason": "revoked"}
            )
            return {**out, "effect": effect}
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("تفعيل أو إلغاء معايرة الري", exc) from exc


async def _adaptation_evidence(conn, user, prof, review_id, *, old_values=None):
    if old_values is None:
        old_values = await _read_override_values(conn, prof.region) or {}
    effective = apply_region_override(prof.region, old_values)
    if review_id is not None:
        ev, delta, gate = await resolve_stress_review(
            conn, str(user.tenant_id), prof.region, review_id, effective
        )
        return effective, ev, delta, gate
    db_rows = await conn.fetch(_PERSISTED_EVIDENCE_SQL, prof.region)
    ev = evidence_from_persisted_outcomes(
        prof.region,
        _persisted_evidence_rows(db_rows),
        expert_calibrated=prof.evidence_level == "expert_opinion",
    )
    return effective, ev, None, _REVIEW_GATE


@router.post("/api/v1/calibration/{region}/evidence/review")
async def review_region_stress_evidence(
    region: str,
    req: EvidenceReviewRequest,
    user: UserSchema = Depends(require_permission(Permission.CALIBRATION_RUN)),
):
    prof = get_calibration(region)
    if prof.region == "_generic":
        raise HTTPException(422, detail="stress_review_requires_known_region")
    try:
        async with tenant_connection(user) as conn:
            old_values = await _read_override_values(conn, prof.region) or {}
            baseline = apply_region_override(prof.region, old_values)
            return await save_stress_review(
                conn, str(user.tenant_id), prof.region, str(user.user_id), req, baseline
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("مراجعة دليل الإجهاد", exc) from exc
