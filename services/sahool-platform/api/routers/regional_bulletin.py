"""api/routers/regional_bulletin.py — نشرة حالة المحاصيل الإقليميّة (V66.1، وصل end-to-end).

يصل منطق النشرة الصرف (``core.regional_bulletin``) بنقطة HTTP مُقيَّدة بالمستأجِر (RLS).
يجمّع NDVI الحاليّ لكلّ حقل (ما اعتمدته raster-service في ``imagery_automation_fields``) مع محافظة الحقل
(``fields.gov``) ثمّ يبني النشرة على مستوى المحافظة/المديريّة مع أرضيّة الخصوصيّة.

صدق: القاعدة غير مفعّلة ⇒ نشرة فارغة + سبب (لا قيود مخترَعة)؛ لا NDVI لحقل ⇒ حالته
``unknown`` (لا تخمين). العزل بالمستأجِر عبر ``tenant_connection`` (RLS)، والخصوصيّة
عبر أرضيّة k-anonymity في المنطق الصرف. الاستعلام يُغطّى باختبارات التكامل (لا الوحدة).
"""

from __future__ import annotations

import logging

from core.authorization import Permission, farm_restriction
from core.canonical_schemas import UserSchema
from core.regional_bulletin import (
    MIN_FIELDS_PRIVACY,
    build_regional_bulletin,
    bulletin_rows_to_records,
)
from fastapi import APIRouter, Depends, HTTPException, Query

from api import platform_runtime
from api.farm_scope import FARM_SCOPE_UNAVAILABLE, require_server_farm_scope
from api.platform_runtime import require_permission, tenant_connection

router = APIRouter()
logger = logging.getLogger("sahool.regional_bulletin")

# NDVI لكلّ حقل مع محافظته (RLS): القيمة التي اعتمدتها raster-service ما دامت تصف اليوم، وإلّا NULL.
# The historical mean and the scene count came from ``zonal_stats``, which records neither the
# scene nor the measured share of the field and which nothing writes: a comparison drawn from it
# could not be shown to rest on approved images. No store of approved history is readable for a
# whole tenant yet, so the comparison is absent, hence ``unknown``, and the answer says why.
_BULLETIN_SQL = f"""
SELECT f.field_id,
       f.gov,
       f.tenant_id,
       i.ndvi AS ndvi_current
FROM fields f
LEFT JOIN LATERAL (
    SELECT {platform_runtime._CURRENT_NDVI}
    FROM imagery_automation_fields a
    WHERE a.field_id = f.field_id AND a.tenant_id = f.tenant_id
) i ON TRUE
WHERE $1::text[] IS NULL OR f.farm_id IS NULL OR f.farm_id = ANY($1::text[])
"""
_NDVI_BASIS = {
    "current": "raster_approved_and_recent",
    "history": "unavailable",
    "note": "المقارنة بالتاريخ محجوبة: لا سجلّ قراءات معتمدة على مستوى المستأجر بعد.",
}


def _farm_scope(user: UserSchema) -> list[str] | None:
    """Farms the caller may aggregate over: None means every farm of the tenant.

    RLS scopes the query to the tenant (and, under SAHOOL_FARM_SCOPE_ENFORCE, to granted farms).
    F180-N06 (ADR-0053): the scope comes from the server only (``require_server_farm_scope``
    hydrates it inside the connection, whatever the flag), so an absent scope is refused, never
    read as "every farm": an owner keeps every farm, a non-owner gets exactly its grants and no
    grant means no farm. Farm-less fields are not farm-scoped (v287) and stay in, which the SQL's
    ``f.farm_id IS NULL`` keeps."""
    if not user.farm_scope_loaded:
        raise HTTPException(status_code=503, detail=FARM_SCOPE_UNAVAILABLE)
    allowed = farm_restriction(user)
    return None if allowed is None else sorted(f for f in allowed if f)


@router.get("/api/v1/regional/bulletin")
async def regional_bulletin(
    period: str | None = Query(None, description="وسم فترة اختياريّ للنشرة"),
    # The server floor is a minimum, not a default: below it is refused, not honoured.
    min_fields_privacy: int = Query(
        MIN_FIELDS_PRIVACY, ge=MIN_FIELDS_PRIVACY, le=100, description="أرضيّة k-anonymity"
    ),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """نشرة حالة المحاصيل الإقليميّة (محافظة → مديريّات) — معزولة بالمستأجِر + آمنة الخصوصيّة.

    صدق: القاعدة غير مفعّلة ⇒ نشرة فارغة موثَّقة؛ المجموعات دون أرضيّة الخصوصيّة مكتومة
    بلا أرقام؛ لا معرّفات حقول في المخرَج؛ لا NDVI ⇒ حالة ``unknown`` (لا تخمين).
    """
    if platform_runtime._DB_POOL is None:
        return {
            **build_regional_bulletin([], period=period, min_fields_privacy=min_fields_privacy),
            "ndvi_basis": _NDVI_BASIS | {"current": "unavailable"},
            "note_db": "القاعدة غير مفعّلة (DATABASE_URL) — لا بيانات حقول للتجميع",
        }
    try:
        async with tenant_connection(user) as conn:
            await require_server_farm_scope(conn, user)
            rows = await conn.fetch(_BULLETIN_SQL, _farm_scope(user))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — تعذّر القاعدة ⇒ 503 موثَّق (لا اختلاق)
        logger.warning("regional bulletin query failed: %s", exc)
        raise HTTPException(status_code=503, detail="تعذّر بناء النشرة الإقليميّة مؤقّتاً") from exc

    records = bulletin_rows_to_records([dict(r) for r in rows])
    return {
        **build_regional_bulletin(records, period=period, min_fields_privacy=min_fields_privacy),
        "ndvi_basis": _NDVI_BASIS,
    }
