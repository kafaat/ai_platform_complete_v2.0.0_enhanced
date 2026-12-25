"""api/routers/onboarding.py — التهيئة الأوّليّة (Onboarding)
==========================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد
تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends

from api.api_models import OnboardingSubmitRequest
from api.command_store import CommandStore
from api.farm_scope import on_visible_field, refuse_ungranted_field
from api.idempotency import _idem_key, _idempotent, model_digest
from api.onboarding import get_questionnaire
from api.onboarding import validate_response as _ob_validate
from api.platform_runtime import get_current_user, get_pool, tenant_connection

router = APIRouter()

# Farm scope (ADR-0053): a manager sees the answers on his farms, and always his own.
_ON_VISIBLE_ANSWER = (
    f"({on_visible_field('onboarding_responses.field_id')} "
    "OR farmer_id = current_setting('app.current_user_id', true))"
)


@router.get("/api/v1/onboarding/questionnaire")
async def onboarding_questionnaire(
    phase: int | None = None,
    user: UserSchema = Depends(get_current_user),
):
    """يُرجع تعريف الاستبيان (phase=1 للإلزامي فقط، بلا معامل للكلّ).

    مصمّم للسياق اليمني: offline-first، RTL، أسئلة إلزاميّة قليلة."""
    return get_questionnaire(phase=phase)


@router.post("/api/v1/onboarding/responses")
async def submit_onboarding(
    req: OnboardingSubmitRequest,
    idem: str | None = Depends(_idem_key),
    # خدمة ذاتيّة لإعداد المستأجِر — مفتوحة عمداً لأيّ مستخدم مُصادَق (معزولة بالمستأجِر/RLS، لا حارس صلاحيّة).
    user: UserSchema = Depends(get_current_user),
):
    """يحفظ ردّ الاستبيان (عبر tenant_connection — RLS مُطبَّق).

    يتحقّق من اكتمال الحقول الإلزاميّة ويُرجع الناقص إن وُجد."""
    check = _ob_validate(req.answers)
    import json as _json

    async with tenant_connection(user) as conn:
        if req.field_id is not None:
            await refuse_ungranted_field(conn, user, req.field_id)

        async def _work():
            row = await conn.fetchrow(
                """INSERT INTO onboarding_responses
                     (tenant_id, farmer_id, field_id, answers, is_complete, answered_count)
                   VALUES ($1::uuid, $2, $3, $4::jsonb, $5, $6)
                   RETURNING id""",
                str(user.tenant_id),
                str(user.user_id),
                req.field_id,
                _json.dumps(req.answers, ensure_ascii=False),
                check["valid"],
                check["answered"],
            )
            return {
                "id": row["id"] if row else None,
                "valid": check["valid"],
                "missing_required": check["missing"],
                "answered_count": check["answered"],
            }

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="onboarding.submit",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"field_id": req.field_id},
                request_digest=model_digest(req),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/onboarding/responses")
async def list_onboarding(
    field_id: str | None = None,
    user: UserSchema = Depends(get_current_user),
):
    """يسرد ردود الاستبيان للمستأجر (عبر tenant_connection — RLS مُطبَّق)."""
    async with tenant_connection(user) as conn:
        if field_id:
            rows = await conn.fetch(
                "SELECT id, field_id, is_complete, answered_count, created_at "
                f"FROM onboarding_responses WHERE field_id = $1 AND {_ON_VISIBLE_ANSWER} "
                "ORDER BY created_at DESC",
                field_id,
            )
        else:
            rows = await conn.fetch(
                "SELECT id, field_id, is_complete, answered_count, created_at "
                f"FROM onboarding_responses WHERE {_ON_VISIBLE_ANSWER} "
                "ORDER BY created_at DESC LIMIT 100"
            )
    return {"responses": [dict(r) for r in rows]}
