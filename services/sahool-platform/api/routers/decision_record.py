"""api/routers/decision_record.py — إدامة سلسلة النَّسَب (Decision→Outcome، P0-1/P0-3)

الفجوة المركزيّة (من تدقيق المعماريّة): المنصّة **تعرف كيف تتّخذ القرار** وتُسَكّ لكلّ
قرار `decision_id` ونَسَباً (طبقة المرحلة ١، نقيّة)، لكنّ القرار ونتيجته الميدانيّة
**لا يُدامان** في قاعدة البيانات — فلا سلسلة قابلة للتدقيق والتراكم المعرفيّ تربط القرار
بأثره (Decision→Outcome→Evidence→Learning). هذا الموجِّه يُغلق رأس السلسلة بالإدامة:

  • `POST …/decision/record` — يُدِيم رأس القرار في `decision_record` (v78) + حدث
    `DECISION_RECORDED` عبر outbox ضمن المعاملة (تدقيق/بثّ).
  • `POST …/outcome/record` — يقيس النتيجة (الطبقة النقيّة `measure_outcome`) **ثمّ**
    يُدِيمها في `outcome_record` (v79) مربوطةً بـ`decision_id` + حدث `OUTCOME_MEASURED`.
  • `GET …/decision/{decision_id}/lineage` — يُعيد بناء السلسلة المُدامة (القرار +
    نتائجه) للمستأجِر — معزولة بـRLS.

**النمط محفوظ** (كـdecision_dispatch): كتابة async عبر `tenant_connection` (معاملة +
RLS) + `_emit_domain_event` (outbox، best-effort داخل savepoint) + `_db_unavailable`
(503 موثَّق) + `require_permission`. الصدق: لا يستبدل المنطق النقيّ (الحساب يبقى نقيّاً)؛
يُدِيم ناتجه. `success`/`confidence` الناقصان ⇒ NULL لا تلفيق. مسار الكتابة يتطلّب
Postgres (مُختبَر تكامليّاً كـdecision_dispatch، لا وحدويّاً).
"""

from __future__ import annotations

import json as _json
import logging
import os
import uuid as _uuid
from urllib.parse import quote

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.outcome_reconciler import OutcomeLabelConflict, reconcile_planned_with_decision
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from api import farm_scope
from api.api_models import DecisionRecordRequest, KeepsUndeclaredKeys, refuse_unbound_advice
from api.decision_lineage import (
    decision_is_executable as _decision_is_executable,
)
from api.decision_lineage import ensure_decision_id, lineage_stage
from api.decision_lineage import (
    replayed_decision_matches as _replayed_decision_matches,
)
from api.decision_service_client import (
    AdviceChecked,
    bind_cited_advice,
    owner_write_confirmed,
    read_decision_owner,
)
from api.decision_service_client import record_decision as _mirror_decision_to_service
from api.decision_service_client import record_outcome as _mirror_outcome_to_service
from api.decision_sor_mode import (
    assert_platform_may_write_decision_sor,
    get_platform_decision_sor_mode,
)
from api.outcome_measurement import (
    OutcomeReplayScopeError,
    group_outcomes_by_decision,
    prepare_outcome_payload,
    require_same_outcome_scope,
)
from api.outcome_measurement import (
    historical_replay_view as _historical_replay_view,
)
from api.outcome_measurement import (
    outcome_provenance_view as _outcome_provenance_view,
)
from api.outcome_measurement import (
    shape_outcome_row as _shape_outcome_row,
)
from api.platform_runtime import (
    _db_unavailable,
    _emit_domain_event,
    require_permission,
    tenant_connection,
)
from shared.agronomy.numeric_validation import FiniteNumericInput

router = APIRouter()
logger = logging.getLogger(__name__)
# The farm questions about the two tables, asked here for every module: they move with the tables.
ON_VISIBLE_DECISION = farm_scope.on_visible_field("decision_record.field_id")
# An outcome that names no field is on its decision's field.
ON_VISIBLE_OUTCOME = farm_scope.on_visible_field(
    "COALESCE(outcome_record.field_id, (SELECT d.field_id FROM decision_record d "
    "WHERE d.decision_id = outcome_record.decision_id))"
)
# Whether the caller may see the row $1; NULL when there is none.
DECISION_SEEN = f"(SELECT {ON_VISIBLE_DECISION} FROM decision_record WHERE decision_id = $1)"
OUTCOME_SEEN = f"(SELECT {ON_VISIBLE_OUTCOME} FROM outcome_record WHERE outcome_id = $1)"


async def _mirror_to_decision_service(fn, payload: dict, *, tenant_id: str, label: str) -> None:
    """جسر انتقاليّ (INTERIM BRIDGE): مِرْآة **غير موثوقة** (best-effort) إلى decision-service.

    المنصّة هي مصدر السجلّ المؤقّت (Source of Record): كتابة قاعدة البيانات المحليّة تمّت
    ونجحت **قبل** استدعاء هذه الدالّة، وهي وحدها ما تُبنى عليه استجابة الطلب. هذه المِرْآة
    نسخة تشغيليّة إلى decision-service (ليست مصدر السجلّ بعدُ) — **يجب ألّا ترفع أبداً** إلى
    مسار الطلب: أيّ فشل يُسجَّل ويُرصَد فقط، ولا يفقد بيانات المنصّة ولا يُفشِل الطلب.
    """
    try:
        await fn(payload, tenant_id=tenant_id)
    except Exception as e:  # noqa: BLE001 — مِرْآة best-effort: الفشل يُسجَّل ولا يُفشِل الطلب
        logger.warning(
            "decision-service mirror (%s) فشلت — كتابة المنصّة موثوقة ومحفوظة: %s", label, e
        )


_TRUTHY = {"1", "true", "yes", "on"}

# مصدر الملكيّة الموثوق (جدول fields عبر دالّة SECURITY DEFINER). نقرؤه محليّاً —
# لا نعبر استيراداً بين الخدمات (نمط raster-service/db_persist محفوظ، لا مشترك).
DATABASE_URL = os.getenv("DATABASE_URL", "")


def _auto_persist_enabled() -> bool:
    """هل إدامة القرار **الاستشاريّ** التلقائيّة عند المصدر مُفعَّلة؟ (مُطفأة افتراضاً).

    العلم يحكم القرارات الاستشاريّة فقط؛ القرار **القابل للتنفيذ** يُدام دائماً
    (إلزاميّ، fail-closed) بغضّ النظر عن العلم — auditability غير قابلة للتفاوض."""
    return os.getenv("SAHOOL_AUTO_PERSIST_DECISIONS", "").strip().lower() in _TRUTHY


class OwnerLookupUnavailable(Exception):
    """تعذّر إثبات ملكيّة الحقل رغم أنّ القاعدة **مُهيّأة** (DATABASE_URL مضبوط) —
    اتّصال/استعلام فاشل أو الدالّة غائبة. يُميَّز عن «وضع بلا قاعدة» (DATABASE_URL غير
    مضبوط) كي يستطيع المسار fail-closed عند تعذّر الإثبات فقط، دون كسر التشغيل بلا قاعدة."""


async def _field_owner_tenant(field_id: str) -> str | None:
    """مالك الحقل (tenant_id نصّاً) من المصدر الموثوق عبر `sahool_field_owner_tenant`.

    تعاقُد الإرجاع (مطابق لـraster-service/db_persist.field_owner_tenant):
    - نصّ المالك إن وُجد الحقل في fields.
    - None إن: (أ) DATABASE_URL غير مضبوط (وضع بلا قاعدة مقصود — لا حجب) أو (ب) الحقل
      غير موجود فعلاً (استعلام نجح بلا صفّ).
    - يرفع OwnerLookupUnavailable إن كان DATABASE_URL **مضبوطاً** لكن تعذّر الاتّصال/
      الاستعلام/الدالّة غائبة ⇒ لا يمكن إثبات الملكيّة ⇒ يقرّر المنادي fail-closed (503)."""
    if not DATABASE_URL:
        return None  # وضع بلا قاعدة مقصود (DB-less/CI) — لا مصدر ملكيّة، لا حجب
    try:
        import asyncpg
    except ImportError:  # القاعدة مضبوطة لكنّ السائق غائب ⇒ لا يمكن الإثبات
        raise OwnerLookupUnavailable("asyncpg غير متاح") from None
    try:
        conn = await asyncpg.connect(DATABASE_URL, statement_cache_size=0)
    except Exception as e:  # noqa: BLE001 — DATABASE_URL مضبوط لكنّ الاتّصال فشل
        raise OwnerLookupUnavailable(f"connect failed for field {field_id}") from e
    try:
        owner = await conn.fetchval("SELECT sahool_field_owner_tenant($1)", field_id)
        return str(owner) if owner else None  # مالك، أو None = غير موجود فعلاً
    except Exception as e:  # noqa: BLE001 — DB مُهيّأة لكن الاستعلام/الدالّة تعذّرا
        logger.warning("field_owner_tenant unavailable (%s): %s", field_id, type(e).__name__)
        raise OwnerLookupUnavailable(str(e)) from e
    finally:
        await conn.close()


async def _assert_field_ownership(user: UserSchema, field_id: str | None) -> None:
    """يرفض كتابة قرار على حقلٍ لا يملكه المنادي (دفاع عميق فوق RLS، fail-closed).

    - field_id فارغ ⇒ لا حقل لِيُتحقَّق (قرار بلا حقل) — يمرّ.
    - بلا DATABASE_URL (DB-less/CI) ⇒ المالك None ⇒ لا حجب (يحفظ خضرة CI).
    - الحقل غير موجود (None رغم القاعدة) ⇒ 404 (لا نكتب قراراً على حقل مجهول).
    - المالك ≠ مستأجِر المنادي ⇒ 403 (لا نكتب قراراً على حقل غيره — صدق + أمان).
    - OwnerLookupUnavailable ⇒ 503 (تعذّر الإثبات ⇒ fail-closed، لا نكتب على غموض)."""
    if not field_id:
        return
    try:
        owner = await _field_owner_tenant(field_id)
    except OwnerLookupUnavailable as e:
        raise _db_unavailable("إثبات ملكيّة الحقل", e) from e
    if owner is None:
        if not DATABASE_URL:
            return  # وضع بلا قاعدة — لا مصدر ملكيّة، لا حجب (CI)
        raise HTTPException(status_code=404, detail="الحقل غير موجود")
    if str(owner) != str(user.tenant_id):
        raise HTTPException(status_code=403, detail="غير مصرَّح: الحقل ليس ضمن مستأجِرك")


_REPLAY_CONFLICT_DETAIL = "decision_id_payload_mismatch: القرار مُسجَّل بمحتوى مختلف"


async def stored_decision(conn, decision_id: str):
    """The stored decision this tenant may see (RLS): the one reader behind every replay check."""
    sql = "SELECT field_id, decision_type, stage, decision_value, created_at FROM decision_record "
    return await conn.fetchrow(sql + "WHERE decision_id = $1", decision_id)


async def persist_decision_if_enabled(
    user: UserSchema,
    *,
    decision_id: str,
    decision_type: str,
    decision_value: dict,
    field_id: str | None = None,
    region: str | None = None,
    confidence: float | None = None,
    executable: bool | None = None,
) -> bool:
    """يُدِيم القرار في decision_record — **إلزاميّ للقابل للتنفيذ، اختياريّ للاستشاريّ**.

    قرار قابل للتنفيذ (executable = actionable AND governance_permits_dispatch) **يجب**
    أن يُدام أيّاً كان حال SAHOOL_AUTO_PERSIST_DECISIONS — لا يُتصرَّف بقرارٍ بلا سجلّ دائم
    (صدق: auditability غير قابلة للتفاوض). فشل إدامة قرار قابل للتنفيذ ⇒ fail-closed
    (يُرفع 503 لا يُمضى كأنّه سُجِّل). القرار الاستشاريّ يبقى محكوماً بالعلم (best-effort:
    إطفاء العلم/تعذّر القاعدة لا يكسر إصداره).

    قبل أيّ إدراج: فحص ملكيّة الحقل (`sahool_field_owner_tenant`) — لا يُكتَب قرار على حقلٍ
    لا يملكه المنادي (403/404)، وتعذّر الإثبات ⇒ 503. بلا DATABASE_URL ⇒ لا حجب (CI).
    """
    is_executable = _decision_is_executable(decision_value, executable)
    if not is_executable and not _auto_persist_enabled():
        return False  # استشاريّ والعلم مُطفأ ⇒ لا إدامة (best-effort، لا مسّ بالقاعدة)

    # فحص الملكيّة قبل أيّ كتابة (يرفع 403/404/503). لا يلمس القاعدة بلا DATABASE_URL.
    await _assert_field_ownership(user, field_id)
    beside = {"decision_id": decision_id, "decision_type": decision_type, "region": region}
    decision_value = await bind_cited_advice(
        decision_value, user=user, field_id=field_id, beside=beside
    )

    conf = confidence if isinstance(confidence, (int, float)) else None
    try:
        async with tenant_connection(user) as conn:
            assert_platform_may_write_decision_sor("decision_record")
            if field_id is not None:
                await farm_scope.refuse_ungranted_field(conn, user, field_id)
            inserted = await conn.fetchval(
                """INSERT INTO decision_record
                    (decision_id, tenant_id, field_id, decision_type, region,
                     stage, decision_value, confidence, created_by)
                   VALUES ($1, $2::uuid, $3, $4, $5, 'decision', $6::jsonb, $7, $8)
                   ON CONFLICT (decision_id) DO NOTHING RETURNING decision_id""",
                decision_id,
                str(user.tenant_id),
                field_id,
                decision_type,
                region,
                _json.dumps(decision_value),
                conf,
                str(user.user_id),
            )
            if inserted is None and not _replayed_decision_matches(
                await stored_decision(conn, decision_id),
                decision_value=decision_value,
                field_id=field_id,
                decision_type=decision_type,
                stage="decision",
            ):
                raise HTTPException(status_code=409, detail=_REPLAY_CONFLICT_DETAIL)
            if inserted is not None:  # إعادةٌ مطابقة ⇒ لا كتابة ⇒ لا حدث
                await _emit_domain_event(
                    conn,
                    user,
                    "DECISION_RECORDED",
                    "decision_record",
                    decision_id,
                    {
                        "decision_type": decision_type,
                        "field_id": field_id,
                        "region": region,
                        "confidence": conf,
                    },
                    critical=True,  # رأس سلسلة النَّسَب — fail-closed
                )
        # الجسر الانتقاليّ: كتابة المنصّة أعلاه موثوقة ومحفوظة؛ نعكسها best-effort فقط.
        await _mirror_to_decision_service(
            _mirror_decision_to_service,
            AdviceChecked(
                {
                    "decision_id": decision_id,
                    "field_id": field_id,
                    "decision_type": decision_type,
                    "region": region,
                    "stage": "decision",
                    "decision_value": decision_value,
                    "confidence": conf,
                    "created_by": str(user.user_id),
                }
            ),
            tenant_id=str(user.tenant_id),
            label=f"auto-persist decision {decision_id}",
        )
        return True
    except HTTPException:
        raise  # 403/404/503 من فحص الملكيّة لا يُبتلَع
    except Exception as e:  # noqa: BLE001
        if is_executable:
            # قرار قابل للتنفيذ بلا سجلّ ⇒ fail-closed: لا نُمضي كأنّه سُجِّل (503 موثَّق).
            logger.error("إدامة قرار قابل للتنفيذ %s فشلت — fail-closed: %s", decision_id, e)
            raise _db_unavailable("إدامة قرار قابل للتنفيذ", e) from e
        # استشاريّ: أثر جانبيّ — فشل الإدامة لا يكسر إصدار القرار.
        logger.warning("auto-persist decision %s تخطّي: %s", decision_id, e)
        return False


def _shape_decision_row(row) -> dict:
    """يحوّل صفّ decision_record إلى dict عرض — يفكّ JSONB ويُنسّق الوقت (نقيّ)."""
    val = row["decision_value"]
    if isinstance(val, str):
        val = _json.loads(val)
    created = row["created_at"]
    return {
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "decision_id": row["decision_id"],
        "field_id": row["field_id"],
        "decision_type": row["decision_type"],
        "region": row["region"],
        "stage": row["stage"],
        "decision_value": val,
        "confidence": row["confidence"],
        "created_by": row["created_by"],
        "created_at": created.isoformat() if created is not None else None,
    }


@router.post("/api/v1/decision/record")
async def record_decision(
    req: DecisionRecordRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
) -> dict:
    """يُدِيم رأس القرار في decision_record + حدث DECISION_RECORDED (تدقيق/بثّ).

    يُغلق فجوة «قرار يُحسَب ويُنسى»: يجعل القرار متتبَّعاً بمعرّف موحّد ليُربَط به القياس
    لاحقاً. 503 عند تعذّر القاعدة. مسار كتابة (يتطلّب Postgres). الصدق: confidence الناقص
    يُدام NULL لا يُفبرَك؛ decision_value يُدام كما عُرِض دون إعادة حساب.
    """
    did = ensure_decision_id(req.decision_id)
    lineage = lineage_stage(did, "decision", field_id=req.field_id, region=req.region)
    # ADR-0055: قبل أيّ فرع كتابة — القيمة المختومة هي ما يُخزَّن ويُقارَن ويُعكَس.
    decision_value = await bind_cited_advice(
        req.decision_value,
        user=user,
        field_id=req.field_id,
        beside=req.beside("decision_value"),
    )
    service_payload = AdviceChecked(
        decision_id=did,
        field_id=req.field_id,
        decision_type=req.decision_type,
        region=req.region,
        stage=lineage["stage"],
        decision_value=decision_value,
        confidence=req.confidence,
        created_by=str(user.user_id),
    )
    mode = get_platform_decision_sor_mode()
    if mode.strict_decision_service_required:
        await farm_scope.refuse_ungranted_write(user, field_id=req.field_id)
        service_result = await _mirror_decision_to_service(
            service_payload, tenant_id=str(user.tenant_id)
        )
        if not owner_write_confirmed(service_result, decision_id=did, tenant=str(user.tenant_id)):
            raise HTTPException(503, "decision-service لم يثبت كتابة القرار السلطوية")
        return {
            "decision_id": did,
            "lineage": lineage,
            "persisted": True,
            "authoritative_store": "decision-service",
            "replayed": bool(service_result.get("replayed", False)),
            "recorded_by": str(user.user_id),
        }
    try:
        async with tenant_connection(user) as conn:
            assert_platform_may_write_decision_sor("decision_record")
            await farm_scope.refuse_ungranted_field(conn, user, req.field_id)
            inserted = await conn.fetchval(
                """INSERT INTO decision_record
                    (decision_id, tenant_id, field_id, decision_type, region,
                     stage, decision_value, confidence, created_by)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7::jsonb, $8, $9)
                   ON CONFLICT (decision_id) DO NOTHING RETURNING decision_id""",
                did,
                str(user.tenant_id),
                req.field_id,
                req.decision_type,
                req.region,
                lineage["stage"],
                _json.dumps(decision_value),
                req.confidence,
                str(user.user_id),
            )
            if inserted is None and not _replayed_decision_matches(
                await stored_decision(conn, did),
                decision_value=decision_value,
                field_id=req.field_id,
                decision_type=req.decision_type,
                stage=lineage["stage"],
            ):
                raise HTTPException(status_code=409, detail=_REPLAY_CONFLICT_DETAIL)
            if inserted is not None:  # إعادةٌ مطابقة ⇒ لا كتابة ⇒ لا حدث
                await _emit_domain_event(
                    conn,
                    user,
                    "DECISION_RECORDED",
                    "decision_record",
                    did,
                    {
                        "decision_type": req.decision_type,
                        "field_id": req.field_id,
                        "region": req.region,
                        "confidence": req.confidence,
                    },
                    critical=True,  # رأس سلسلة النَّسَب — fail-closed
                )
    except HTTPException:  # إعادةٌ بمحتوى مختلف، أو مزرعةٌ غير ممنوحة، ليست عطل قاعدة
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("إدامة القرار", e) from e

    # الجسر الانتقاليّ: كتابة المنصّة أعلاه هي المصدر الموثوق وقد التُزِمت (committed).
    # المِرْآة إلى decision-service best-effort ولا تُفشِل الطلب أبداً.
    await _mirror_to_decision_service(
        _mirror_decision_to_service,
        service_payload,
        tenant_id=str(user.tenant_id),
        label=f"decision/record {did}",
    )
    return {
        "decision_id": did,
        "lineage": lineage,
        "persisted": True,
        "authoritative_store": "sahool-platform",
        "replayed": inserted is None,
        "recorded_by": str(user.user_id),
    }


class OutcomePlannedIn(BaseModel):
    recommended_irrigation_mm: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    predicted_stress_days: int | None = Field(default=None, ge=0)
    expected_yield_t_ha: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    season_budget_mm: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class OutcomeActualIn(BaseModel):
    actual_irrigation_mm: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    observed_stress_days: int | None = Field(default=None, ge=0)
    actual_yield_t_ha: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    actual_water_used_mm: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class OutcomeRecordRequest(KeepsUndeclaredKeys, FiniteNumericInput):
    """مدخلات إدامة نتيجة قرار: المُخطَّط + المرصود، مربوطان بـdecision_id (نَسَب).

    `decision_id` يربط القياس بالقرار المُدام (إن وُجد) — وإن غاب يُسَكّ (قياس مستقلّ).
    """

    decision_id: str | None = None
    field_id: str | None = None
    region: str | None = None
    planned: OutcomePlannedIn = Field(default_factory=OutcomePlannedIn)
    actual: OutcomeActualIn = Field(default_factory=OutcomeActualIn)
    idempotency_key: str | None = None  # لاتكرار: إعادة POST بنفس المفتاح لا تُكرّر العيّنة


def _require_same_outcome_scope(canonical, expected, stored=None):
    try:
        return require_same_outcome_scope(canonical, expected, stored)
    except OutcomeReplayScopeError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc


@router.post("/api/v1/outcome/record")
async def record_outcome(
    req: OutcomeRecordRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
) -> dict:
    """Persist measured outcomes and their outbox event; retry returns the original receipt.

    Unknown/unverified labels never settle learning; the tenant's owner is authoritative.
    """
    await refuse_unbound_advice(req)
    planned, actual = req.planned.model_dump(), req.actual.model_dump()
    requested_id = bool((req.decision_id or "").strip())
    did = ensure_decision_id(req.decision_id)
    outcome_id = "out_" + _uuid.uuid4().hex[:16]
    service_payload = {
        "outcome_id": outcome_id,
        "decision_id": did,
        "field_id": req.field_id,
        "region": req.region,
        "planned": planned,
        "actual": actual,
        "created_by": str(user.user_id),
        "idempotency_key": req.idempotency_key,
    }
    mode = get_platform_decision_sor_mode()
    if mode.strict_decision_service_required:
        await farm_scope.refuse_ungranted_write(user, did if requested_id else None, req.field_id)
        stored = None
        if requested_id:
            # The decision-service is the sole source of the planned label after cutover.
            # Read its immutable decision head; never reconcile against the platform mirror.
            path = f"/v1/decisions/{quote(did, safe='')}/lineage"
            owner = await read_decision_owner(path, user, {"limit": 1}, decision_id=did)
            if "decision" not in owner:
                raise HTTPException(503, "authoritative decision head unavailable")
            stored = owner["decision"]
            if stored is not None and (
                not isinstance(stored, dict) or stored.get("decision_id") != did
            ):
                raise HTTPException(503, "authoritative decision head identity mismatch")
            if stored is None and not req.field_id:
                raise HTTPException(404, "decision not found")
        try:
            planned, planned_sources = reconcile_planned_with_decision(
                stored=stored, client_planned=planned, field_id=req.field_id
            )
        except OutcomeLabelConflict as e:
            raise HTTPException(status_code=422, detail=e.detail) from e
        service_payload = prepare_outcome_payload(
            service_payload, stored, planned, planned_sources, requested_id
        )
        metrics, success = service_payload["metrics"], service_payload["success"]
        service_result = await _mirror_outcome_to_service(
            service_payload, tenant_id=str(user.tenant_id)
        )
        canonical_outcome_id = service_result.get("outcome_id")
        replayed = service_result.get("replayed") is True
        reply_decision_id = service_result.get("decision_id")
        if (
            replayed
            and service_result.get("authoritative") is True
            and (
                service_result.get("persisted") is True
                and service_result.get("tenant_id") == str(user.tenant_id)
                and reply_decision_id != did
            )
        ):
            if requested_id or not isinstance(reply_decision_id, str) or not reply_decision_id:
                raise HTTPException(409, "idempotency_key_in_use")
            # A measurement without an explicit decision ID minted a fresh ID on this retry.
            # The idempotency key names the original unlinked measurement, not a new decision.
            did = reply_decision_id
        if not owner_write_confirmed(service_result, decision_id=did, tenant=str(user.tenant_id)):
            raise HTTPException(503, "decision-service لم يثبت كتابة النتيجة السلطوية")
        if not canonical_outcome_id:
            raise HTTPException(status_code=503, detail="decision-service لم يُعد outcome_id")
        canonical = service_result.get("outcome")
        if not isinstance(canonical, dict) or (
            canonical.get("decision_id") != did
            or canonical.get("outcome_id") != canonical_outcome_id
            or not isinstance(canonical.get("metrics"), dict)
            or "success" not in canonical
        ):
            raise HTTPException(503, "authoritative outcome receipt unavailable")
        if replayed and canonical.get("field_id"):
            seen = await farm_scope.visible_fields(user, [canonical["field_id"]])
            if seen is not None and canonical["field_id"] not in seen:
                raise HTTPException(409, "idempotency_key_in_use")
        historical = _require_same_outcome_scope(canonical, metrics["outcome_provenance"], stored)
        if historical and not replayed:
            raise HTTPException(503, "authoritative outcome receipt unavailable")
        if replayed and metrics["outcome_provenance"]["decision_link_status"] == "linked":
            await farm_scope.refuse_hidden_replay(user, canonical_outcome_id)
        if historical:
            canonical = _historical_replay_view(canonical)
        # Never echo locally calculated metrics in place of the authoritative receipt.
        return {
            **canonical,
            **_outcome_provenance_view(canonical["metrics"]),
            "lineage": lineage_stage(
                did, "outcome", field_id=canonical.get("field_id"), region=canonical.get("region")
            ),
            "persisted": True,
            "authoritative_store": "decision-service",
            "replayed": replayed,
            "recorded_by": canonical.get("created_by"),
        }
    try:
        async with tenant_connection(user) as conn:
            assert_platform_may_write_decision_sor("outcome_record")
            stored = await farm_scope.decision_of_outcome(
                conn, user, did if requested_id else None, req.field_id
            )
            try:
                planned, planned_sources = reconcile_planned_with_decision(
                    stored=dict(stored) if stored is not None else None,
                    client_planned=planned,
                    field_id=req.field_id,
                )
            except OutcomeLabelConflict as e:
                raise HTTPException(status_code=422, detail=e.detail) from e
            service_payload = prepare_outcome_payload(
                service_payload, stored, planned, planned_sources, requested_id
            )
            metrics, success = service_payload["metrics"], service_payload["success"]
            lineage = lineage_stage(
                did, "outcome", field_id=service_payload["field_id"], region=req.region
            )
            inserted = await conn.fetchval(
                """INSERT INTO outcome_record
                    (outcome_id, tenant_id, decision_id, field_id, region,
                     stage, planned, actual, metrics, success, created_by, idempotency_key)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6,
                     $7::jsonb, $8::jsonb, $9::jsonb, $10, $11, $12)
                   ON CONFLICT (tenant_id, idempotency_key)
                     WHERE idempotency_key IS NOT NULL
                   DO NOTHING
                   RETURNING outcome_id""",
                outcome_id,
                str(user.tenant_id),
                did,
                service_payload["field_id"],
                req.region,
                lineage["stage"],
                _json.dumps(planned),
                _json.dumps(actual),
                _json.dumps(metrics),
                success,
                str(user.user_id),
                req.idempotency_key,
            )
            # تكرار (نفس idempotency_key) ⇒ لم يُدرَج جديد؛ نُعيد القياس القائم بلا حدث.
            if inserted is None and req.idempotency_key is not None:
                existing = await conn.fetchrow(
                    "SELECT * FROM outcome_record WHERE idempotency_key = $1 "
                    f"AND {ON_VISIBLE_OUTCOME} ORDER BY created_at ASC LIMIT 1",
                    req.idempotency_key,
                )
                if existing is not None:
                    out = _shape_outcome_row(existing)
                    historical = _require_same_outcome_scope(
                        out, metrics["outcome_provenance"], stored
                    )
                    if historical:
                        out = _historical_replay_view(out)
                    out["lineage"] = lineage_stage(
                        out["decision_id"],
                        "outcome",
                        field_id=out["field_id"],
                        region=out["region"],
                    )
                    out |= {"persisted": True, "replayed": True}  # صدق: لم تُكرَّر العيّنة
                    return out
                raise HTTPException(409, "idempotency_key_in_use")  # نتيجةُ مزرعةٍ غير ممنوحة
            await _emit_domain_event(
                conn,
                user,
                "OUTCOME_MEASURED",
                "outcome_record",
                outcome_id,
                {"decision_id": did, "field_id": service_payload["field_id"], "success": success},
                critical=True,  # نتيجة القرار (سلسلة النَّسَب) — fail-closed
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("إدامة نتيجة القرار", e) from e

    # الجسر الانتقاليّ: كتابة outcome_record أعلاه موثوقة ومحفوظة؛ نعكسها best-effort فقط.
    await _mirror_to_decision_service(
        _mirror_outcome_to_service,
        service_payload,
        tenant_id=str(user.tenant_id),
        label=f"outcome/record {outcome_id}",
    )
    return {
        "outcome_id": outcome_id,
        "decision_id": did,
        "lineage": lineage,
        "metrics": metrics,
        "success": success,
        "persisted": True,
        "authoritative_store": "sahool-platform",
        "replayed": False,
        "recorded_by": str(user.user_id),
        **_outcome_provenance_view(metrics),
    }


@router.get("/api/v1/decision/{decision_id}/lineage")
async def get_decision_lineage(
    decision_id: str,
    limit: int = Query(50, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """يُعيد بناء سلسلة النَّسَب المُدامة لقرار: القرار (إن أُدِيم) + نتائجه — معزولة بـRLS.

    قراءة فقط. القرار المفقود (لم يُدَم/لمستأجِر آخر) ⇒ decision=None لا 404 (النتائج قد
    تكون أُدِيمت عبر المسار النقيّ). 503 عند تعذّر القاعدة.
    """
    if get_platform_decision_sor_mode().strict_decision_service_required:
        path = f"/v1/decisions/{quote(decision_id, safe='')}/lineage"
        read = farm_scope.visible_lineage(user, read_decision_owner)
        return await read(path, user, {"limit": limit}, decision_id=decision_id)
    try:
        async with tenant_connection(user) as conn:
            drow = await conn.fetchrow(
                f"SELECT * FROM decision_record WHERE decision_id = $1 AND {ON_VISIBLE_DECISION}",
                decision_id,
            )
            orows = await conn.fetch(
                f"SELECT * FROM outcome_record WHERE decision_id = $1 AND {ON_VISIBLE_OUTCOME} "
                "ORDER BY created_at ASC LIMIT $2",
                decision_id,
                limit,
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة سلسلة النَّسَب", e) from e

    outcomes = [_shape_outcome_row(r) for r in orows]
    stages_present = []
    if drow is not None:
        stages_present.append("decision")
    if outcomes:
        stages_present.append("outcome")
    return {
        "decision_id": decision_id,
        "decision": _shape_decision_row(drow) if drow is not None else None,
        "outcomes": outcomes,
        "outcome_count": len(outcomes),
        "stages_present": stages_present,
    }


@router.get("/api/v1/decision/records")
async def list_decision_records(
    field_id: str | None = None,
    decision_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """يسرد قرارات المستأجِر المُدامة (الأحدث أوّلاً) — معزولة بـRLS.

    قراءة فقط. تصفية اختياريّة بـfield_id/decision_type (WHERE ديناميكيّ). 503 عند
    تعذّر القاعدة. مسار القراءة تكامليّ (يتطلّب Postgres، كـdecision_dispatch).
    """
    if get_platform_decision_sor_mode().strict_decision_service_required:
        params = {"field_id": field_id, "decision_type": decision_type, "limit": limit}
        read = farm_scope.visible_lineage(user, read_decision_owner)
        return await read("/v1/decisions", user, params, decode_decisions=True)
    clauses, args = [ON_VISIBLE_DECISION], []
    if field_id:
        args.append(field_id)
        clauses.append(f"field_id = ${len(args)}")
    if decision_type:
        args.append(decision_type)
        clauses.append(f"decision_type = ${len(args)}")
    where = " WHERE " + " AND ".join(clauses)
    args.append(limit)
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                f"SELECT * FROM decision_record{where} ORDER BY created_at DESC LIMIT ${len(args)}",
                *args,
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة سجلّ القرارات", e) from e
    return {"decisions": [_shape_decision_row(r) for r in rows], "count": len(rows)}


def _group_outcomes_by_decision(decision_ids, orows):
    return group_outcomes_by_decision(decision_ids, orows)


@router.get("/api/v1/field/{field_id}/lineage")
async def get_field_lineage(
    field_id: str,
    limit: int = Query(50, ge=1, le=200),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
) -> dict:
    """يجمّع سلسلة حقل: قراراته المُدامة (الأحدث أوّلاً)، ولكلّ قرار نتائجه المربوطة.

    قراءة فقط، معزول بـRLS. النتائج التي لا قرار مُدام لها (حُسِبت عبر المسار النقيّ بلا
    إدامة رأس) تُكشَف تحت orphan_outcomes — صدق: لا تُخفى. 503 عند تعذّر القاعدة. مسار
    القراءة تكامليّ (يتطلّب Postgres، كـdecision_dispatch).
    """
    if get_platform_decision_sor_mode().strict_decision_service_required:
        path = f"/v1/fields/{quote(field_id, safe='')}/lineage"
        read = farm_scope.visible_lineage(user, read_decision_owner)
        return await read(path, user, {"limit": limit}, field_id=field_id)
    try:
        async with tenant_connection(user) as conn:
            drows = await conn.fetch(
                f"SELECT * FROM decision_record WHERE field_id = $1 AND {ON_VISIBLE_DECISION} "
                "ORDER BY created_at DESC LIMIT $2",
                field_id,
                limit,
            )
            orows = await conn.fetch(
                f"SELECT * FROM outcome_record WHERE field_id = $1 AND {ON_VISIBLE_OUTCOME} "
                "ORDER BY created_at ASC",
                field_id,
            )
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة سجلّ القرارات", e) from e

    grouped, orphans = _group_outcomes_by_decision([d["decision_id"] for d in drows], orows)
    decisions = [{**_shape_decision_row(d), "outcomes": grouped[d["decision_id"]]} for d in drows]
    return {
        "field_id": field_id,
        "decisions": decisions,
        "orphan_outcomes": orphans,
        "count": len(drows),
    }
