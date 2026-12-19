"""api/routers/market.py — فجوة السوق وجاهزيّة التصنيف (Market Gap)
================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد
تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.platform_runtime import _db_unavailable, require_permission, tenant_connection

router = APIRouter()


@router.get("/api/v1/market/crop-gap")
async def market_crop_gap(
    zone_key: str,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """خريطة تركّز المحاصيل وفجوة السوق لمنطقة (إسقاط مبدأ LULC على حقول المنصّة).

    يكشف التشبّع (فائض محتمل) والفرص (محاصيل مناسبة قليلة الزراعة). صدق: حقول
    المنصّة المشتركة فقط (عيّنة لا مسح)، اتجاه نسبي لا رقم مطلق، لا تنبّؤ سعر.

    عمود zone_key مُفعَّل (v49)؛ تُملأ قيمته لكلّ حقل عبر PATCH /fields/{id}
    (zone_key من agro_climate_zones). الحقول بلا zone_key لا تدخل التجميع — صدق
    بلا تخمين.
    """
    import asyncpg as _asyncpg
    from core.engines.crop_market_gap import CropConcentration, regional_crop_map

    from api.agro_climate_zones import suited_for_zone

    concentrations: list = []
    suitability: dict = {}
    schema_ready = True  # يصبح False فقط عند غياب العمود/الجدول (لا عند 0 صفوف)
    try:
        async with tenant_connection(user) as conn:
            try:
                # SAVEPOINT يعزل غياب العمود/الجدول عن معاملة RLS (لا يُجهضها).
                async with conn.transaction():
                    rows = await conn.fetch(
                        """SELECT f.crop AS crop_id, COUNT(*) AS cnt
                           FROM fields f
                           WHERE f.zone_key = $1 AND f.crop IS NOT NULL
                           GROUP BY f.crop""",
                        zone_key,
                    )
                total = sum(r["cnt"] for r in rows) or 0
                suited = suited_for_zone(zone_key)
                # suited_for_zone يُرجِع suited_crops_ar (أسماء عربيّة)؛ مطابقة
                # crop_id بالاسم تقريبيّة — تُحسَّن عند توحيد قاموس المحاصيل.
                suited_names = set(suited.get("suited_crops_ar", []))
                for r in rows:
                    concentrations.append(
                        CropConcentration(
                            crop_id=r["crop_id"],
                            zone_key=zone_key,
                            field_count=r["cnt"],
                            total_fields_in_zone=total,
                        )
                    )
                    suitability[r["crop_id"]] = r["crop_id"] in suited_names
            except (_asyncpg.UndefinedColumnError, _asyncpg.UndefinedTableError):
                # المخطّط غير جاهز (zone_key/الجدول غير مفعَّل) — يميَّز عن «لا بيانات».
                schema_ready = False
                concentrations = []
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("تحليل فجوة سوق المنطقة", e) from e

    # مفاتيح ميتا ثابتة دائماً (استقرار API): نفس التعريف في كلّ المسارات.
    meta = {"zone_key": zone_key, "schema_ready": schema_ready, "live_data_wired": schema_ready}
    if not concentrations:
        meta["total_crops_analysed"] = 0
        meta["note_ar"] = (
            "عمود/جدول مطلوب غير مفعَّل في المخطّط — لا تخمين."
            if not schema_ready
            else "المخطّط جاهز لكن لا حقول كافية بالمنصّة في هذه المنطقة — لا تخمين."
        )
        return meta
    return {**meta, **regional_crop_map(concentrations, suitability)}


@router.get("/api/v1/market/crop-classification-readiness")
async def crop_classification_readiness_endpoint(
    zone_key: str,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """جاهزيّة تصنيف المحاصيل بالأقمار لمنطقة (البوّابة الصادقة نحو فجوة سوق أشمل).

    يقيس عيّنات التدريب المتاحة (حقول المنصّة: محصول معروف + حدود GPS) ويقرّر
    متى يصبح التصنيف ممكناً. قبل الكفاية: التصنيف «غير متاح» بصدق (لا اختراع).
    """
    import asyncpg as _asyncpg
    from core.engines.crop_classification_readiness import measure_coverage
    from core.season_phenology import resolve_crop_id

    from api.boundary_confidence import CONFIDENCE_REVIEW_THRESHOLD
    from api.raster_service_client import get_field_timeseries_or_none

    schema_ready = True
    try:
        async with tenant_connection(user) as conn:
            try:
                async with conn.transaction():
                    # v32, v43, v49, v58. Compare the scored boundary with the current draw geometry.
                    # Match the history revision used by imagery_automation (not fields.geometry_version).
                    rows = await conn.fetch(
                        """
                        WITH latest AS (
                            SELECT DISTINCT ON (f.field_id) f.field_id, s.sowing_date, s.season_end,
                                   s.crops, s.status,
                                   (SELECT max(h.revision) FROM field_geometry_history h
                                    WHERE h.field_id=f.field_id AND h.tenant_id=f.tenant_id) AS revision
                            FROM fields f
                            JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id
                            JOIN field_boundaries b ON b.field_id=f.field_id AND b.tenant_id=f.tenant_id
                            WHERE f.zone_key=$1 AND f.tenant_id=$2::uuid AND s.status IN ('active','closed')
                              AND s.sowing_date <= (now() AT TIME ZONE 'UTC')::date
                              AND b.active AND b.review_status IN ('approved','unreviewed')
                              AND b.confidence_score BETWEEN $3::double precision AND 1
                              AND ST_IsValid(b.geom) AND NOT ST_IsEmpty(b.geom)
                              AND ST_IsValid(f.geom) AND ST_Equals(f.geom, b.geom)
                              AND ST_XMin(b.geom)>=-180 AND ST_XMax(b.geom)<=180
                              AND ST_YMin(b.geom)>=-90 AND ST_YMax(b.geom)<=90
                            ORDER BY f.field_id, s.sowing_date DESC, s.season_id DESC
                        )
                        SELECT field_id, sowing_date, season_end, crops->>0 AS crop, revision
                        FROM latest WHERE revision IS NOT NULL AND (status='active' OR season_end IS NOT NULL)
                        AND CASE WHEN jsonb_typeof(crops)='array'
                                 THEN jsonb_array_length(crops)=1 AND jsonb_typeof(crops->0)='string'
                                 ELSE false END
                        ORDER BY field_id
                        """,
                        zone_key,
                        user.tenant_id,
                        CONFIDENCE_REVIEW_THRESHOLD,
                    )
            except (_asyncpg.UndefinedColumnError, _asyncpg.UndefinedTableError):
                schema_ready = False
                rows = []
    except HTTPException:
        raise
    except Exception as e:
        raise _db_unavailable("جاهزيّة تصنيف المحاصيل", e) from e

    # Release the tenant DB connection before making bounded raster requests.
    result = await measure_coverage(
        zone_key, str(user.tenant_id), rows, get_field_timeseries_or_none, resolve_crop_id
    )
    result["schema_ready"] = schema_ready
    result["live_data_wired"] = schema_ready and result["scan_complete"]
    return result
