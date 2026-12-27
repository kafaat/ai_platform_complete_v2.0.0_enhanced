"""api/routers/field_workspace_imagery.py — Field Workspace imagery façade (UI-27).

واجهة خادمية مستقرة لتبويبة Imagery في Field Workspace. لا تصنع تواريخ أو صوراً
بديلة؛ تقرأ فقط ما يملكه raster-service/COG فعلياً بعد تمرير سياق المستأجر.

المسارات:
* GET /api/v1/fields/{field_id}/available-dates
* GET /api/v1/fields/{field_id}/imagery/timeline

تُسجّل هذه الوحدة أبجدياً قبل ``routers/fields.py``، لذلك تصبح هذه الواجهة هي
المسار الفعلي لهذه القراءات مع إبقاء النسخ القديمة في ``fields.py`` كـ fallback
تاريخي إلى أن يتم تنظيفها في مرحلة لاحقة.
"""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime
from typing import Any

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Query

from api.platform_runtime import _db_unavailable, require_permission, tenant_connection
from api.raster_service_client import get_available_dates

router = APIRouter()


def _subtract_calendar_months(value: date, months: int) -> date:
    """Return the same calendar day N months earlier, clamped to month end."""
    absolute = value.year * 12 + (value.month - 1) - months
    year, month0 = divmod(absolute, 12)
    month = month0 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _as_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("dates"), list):
        return [x for x in payload["dates"] if isinstance(x, dict)]
    return []


@router.get("/api/v1/fields/{field_id}/available-dates")
async def field_imagery_available_dates_facade(
    field_id: str,
    index: str | None = Query(None),
    limit: int = Query(240, ge=1, le=500),
    include_provider: bool = Query(False),
    months: int = Query(24, ge=1, le=24),
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """تواريخ صور الأقمار المتاحة للحقل من raster-service فقط.

    لا نختلق تواريخ عند غياب صف الحقل في المنصة؛ raster-service يبقى مصدر ملكية
    أصول COG ويستقبل ``tenant_id`` الخادمي. فشل DB المحلي لا يتحول إلى بيانات بديلة.
    """
    try:
        async with tenant_connection(user) as conn:
            # قراءة دفاعية للتأكد من أن سياق المستأجر مفعّل؛ لا نستخدم النتيجة لتوليد بدائل.
            await conn.fetchval(
                "SELECT 1 FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid",
                field_id,
                str(user.tenant_id),
            )
        return await get_available_dates(
            field_id,
            tenant_id=str(user.tenant_id),
            index=index,
            limit=limit,
            include_provider=include_provider,
            months=months,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("تواريخ صور الأقمار للحقل", exc) from exc


def _products(row: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The products stored for a day, and those of them whose image is ready.

    A day can hold one product ready and another waiting. Only an older raster answer says nothing
    of it, and there every product of a ready day counts; an empty list means none is."""
    products = [str(value) for value in (row.get("indices") or []) if value]
    ready = row.get("ready_indices", products)
    if row.get("has_cog") is not True or not isinstance(ready, list):
        return products, []
    return products, [product for product in products if product in ready]


@router.get("/api/v1/fields/{field_id}/imagery/timeline")
async def field_imagery_timeline_facade(
    field_id: str,
    months: int = Query(24, ge=1, le=60),
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """Timeline صور حقيقي من available-dates + thumbnail_url خادمي.

    كل عنصر في ``items`` يجب أن يكون مبنياً على تاريخ COG موجود. لا يوجد fallback
    إلى مشاهد تجريبية أو صور مصغّرة وهمية.
    """
    try:
        async with tenant_connection(user) as conn:
            await conn.fetchval(
                "SELECT 1 FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid",
                field_id,
                str(user.tenant_id),
            )

        tenant = str(user.tenant_id)
        payload = await get_available_dates(
            field_id,
            tenant_id=tenant,
            limit=min(500, max(30, months * 6)),
        )
        cutoff = _subtract_calendar_months(datetime.now(UTC).date(), months).isoformat()
        items: list[dict[str, Any]] = []
        for row in _as_list(payload):
            date_str = str(row.get("date") or "")[:10]
            if len(date_str) != 10 or date_str < cutoff:
                continue
            has_cog = row.get("has_cog") is True
            products, indices = _products(row)
            # سياسة المصغّرة: truecolor فقط إن كان محفوظاً لهذا التاريخ، وإلّا أوّل مؤشّر
            # محفوظ — فلا مصغّرة truecolor فارغة لتاريخ له مؤشّر تحليليّ فقط. وتاريخ
            # المزوّد المعلّق (has_cog=false / بلا مؤشّرات) لا يعرض مصغّرة إطلاقاً.
            thumbnail_index = (
                "truecolor" if "truecolor" in indices else (indices[0] if indices else None)
            )
            items.append(
                {
                    "date": date_str,
                    "has_cog": has_cog,
                    "cloud_pct": row.get("cloud_pct"),
                    "clear_pct": row.get("clear_pct"),
                    "quality_label": row.get("quality_label"),
                    "indices": products,
                    "ready_indices": indices,
                    "thumbnail_index": thumbnail_index,
                    "scene_id": row.get("scene_id"),
                    "acquisition_datetime": row.get("acquisition_datetime"),
                    # IMAGERY-BLANK-THUMBNAIL-01: البطاقة أعلنت has_cog=true، فتُقرأ من
                    # الأصل المُدَام حصراً (source=persisted ⇒ صفر نداء CDSE). بدونه كانت
                    # النقطة تُعيد اكتشافاً حيّاً، فقد يظهر مشهد تاريخ آخر تحت هذا التاريخ.
                    "thumbnail_url": (
                        f"/api/raster/v1/fields/{field_id}/cdse-thumbnail.png"
                        f"?index={thumbnail_index}&date={date_str}&size=160&tid={tenant}"
                        f"&source=persisted"
                        if has_cog and thumbnail_index
                        else None
                    ),
                }
            )
        items.sort(
            key=lambda item: item.get("acquisition_datetime") or f"{item['date']}T00:00:00Z",
            reverse=True,
        )
        return {"field_id": field_id, "months": months, "count": len(items), "items": items}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("الخطّ الزمنيّ لصور الأقمار", exc) from exc
