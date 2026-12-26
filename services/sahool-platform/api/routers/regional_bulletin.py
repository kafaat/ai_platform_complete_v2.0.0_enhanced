"""api/routers/regional_bulletin.py — نشرة حالة المحاصيل الإقليميّة (V66.1، وصل end-to-end).

يصل منطق النشرة الصرف (``core.regional_bulletin``) بنقطة HTTP مُقيَّدة بالمستأجِر (RLS).
يجمّع NDVI لكلّ حقل (الحاليّ + المتوسّط التاريخيّ من سلسلة الراستر المعتمدة للمراجعة الحالية) مع محافظة الحقل
(``fields.gov``) ثمّ يبني النشرة على مستوى المحافظة/المديريّة مع أرضيّة الخصوصيّة.

صدق: القاعدة غير مفعّلة ⇒ نشرة فارغة + سبب (لا قيود مخترَعة)؛ لا NDVI لحقل ⇒ حالته
``unknown`` (لا تخمين). العزل بالمستأجِر عبر ``tenant_connection`` (RLS)، والخصوصيّة
عبر أرضيّة k-anonymity في المنطق الصرف. الاستعلام يُغطّى باختبارات التكامل (لا الوحدة).
"""

from __future__ import annotations

import asyncio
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

# Restrict farms before reading any imagery. The raster owner applies pixel QA.
_BULLETIN_SQL = """
SELECT f.field_id, f.gov, f.tenant_id,
       (SELECT MAX(h.revision) FROM field_geometry_history h
        WHERE h.field_id=f.field_id AND h.tenant_id=f.tenant_id) AS revision
FROM fields f
WHERE $1::text[] IS NULL OR f.farm_id IS NULL OR f.farm_id = ANY($1::text[])
"""


async def _approved_records(rows, tenant_id: str):
    """Bound concurrency and reject an incomplete upstream run instead of publishing a biased mean."""
    from api.raster_service_client import approved_field_history

    records = [dict(row) for row in rows]
    pending = iter(records)

    async def consume():
        for row in pending:
            if str(row["tenant_id"]) != tenant_id:
                raise ValueError("wrong bulletin tenant")
            history = await approved_field_history(str(row["field_id"]), tenant_id, row["revision"])
            row.update(
                scene_count=len(history),
                ndvi_current=history[0]["mean"] if history else None,
                ndvi_historical_mean=(
                    sum(point["mean"] for point in history) / len(history) if history else None
                ),
            )

    async with asyncio.timeout(15), asyncio.TaskGroup() as group:
        for _ in range(min(4, len(records))):
            group.create_task(consume())
    return bulletin_rows_to_records(records)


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
            "note_db": "القاعدة غير مفعّلة (DATABASE_URL) — لا بيانات حقول للتجميع",
        }
    try:
        async with tenant_connection(user) as conn:
            await require_server_farm_scope(conn, user)
            rows = await conn.fetch(_BULLETIN_SQL, _farm_scope(user))
        records = await _approved_records(rows, str(user.tenant_id))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — تعذّر القاعدة ⇒ 503 موثَّق (لا اختلاق)
        logger.warning("regional bulletin query failed: %s", exc)
        raise HTTPException(status_code=503, detail="تعذّر بناء النشرة الإقليميّة مؤقّتاً") from exc

    return build_regional_bulletin(records, period=period, min_fields_privacy=min_fields_privacy)
