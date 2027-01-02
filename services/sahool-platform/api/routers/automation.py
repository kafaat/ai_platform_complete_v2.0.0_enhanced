"""api/routers/automation.py — أتمتة الجدولة (Scheduler / Weather / Imagery / Alerts)
=====================================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ السبع حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المفردات السنغلتون/المساعِدات) تبقى
مُعرَّفة في ``api.main`` وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models``
واستيرادات الاختبارات. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه
في نهايته فقط (بعد تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

import logging

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from api.api_models import ImageryFieldRegister

# المفردتان السنغلتون (weather_automation/imagery_automation) تُستورَدان مباشرةً من
# وحدتيهما — وهو نفس الكائن المُخزَّن في ذاكرة الوحدات (لا نسخة جديدة)، مطابقاً
# تماماً لما كان في main. النماذج/التبعيات المُعرَّفة في main تبقى وتُستورَد من api.main.
from api.farm_scope import on_visible_field
from api.imagery_automation import imagery_automation
from api.platform_runtime import (
    _db_unavailable,
    _evaluate_field_alerts_persist,
    alert_run_context,
    get_current_user,
    require_permission,
    tenant_connection,
)
from api.weather_automation import weather_automation

router = APIRouter()


async def _assert_field_owned(conn, user: UserSchema, field_id: str) -> None:
    """404 ما لم يكن الحقل للمستأجِر نفسه — صريحٌ بـ``tenant_id`` لا اعتماداً على RLS وحده."""
    owned = await conn.fetchval(
        "SELECT 1 FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid",
        field_id,
        str(user.tenant_id),
    )
    if not owned:
        raise HTTPException(status_code=404, detail="الحقل غير موجود ضمن هذا المستأجِر")


async def _require_field_in_caller_tenant(user: UserSchema, field_id: str) -> None:
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_owned(conn, user, field_id)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("التحقّق من ملكيّة الحقل", e) from e


def _is_platform_operator(user: UserSchema) -> bool:
    """عرضُ المتعقِّبات المشتركة (العابرة للمستأجرين) مُبوَّبٌ بصلاحية ``PLATFORM_MANAGE``."""
    return has_permission(user, Permission.PLATFORM_MANAGE)


# ─── ٥٨. حالة جدولة الأتمتة (مراقبة) ──
@router.get("/api/v1/automation/scheduler-status")
def scheduler_status_endpoint(
    user: UserSchema = Depends(get_current_user),
):
    """حالة المهامّ الدوريّة المُؤتمتة: آخر تشغيل/نجاح/فشل لكلّ مهمّة.

    للمراقبة التشغيليّة — يكشف إن توقّفت أتمتة (سحب طقس/صور) أو تكرّر فشلها.
    H1 FIX: يتطلّب مصادقة — حالة تشغيليّة داخليّة (شبيهة بـ/metrics) لا فحص
    صحّة عامّ؛ مُتّسق مع شقيقها ``weather/status``.
    """
    from api.scheduler import scheduler

    return scheduler.status()


@router.get("/api/v1/automation/runs")
def automation_runs_endpoint(
    limit: int | None = None,
    user: UserSchema = Depends(get_current_user),
):
    """سجلّ تشغيل الأتمتة الدوريّة (مراقبة): ماذا فعلت كلّ دورة فعليّاً.

    يُكمّل ``scheduler-status`` (الذي يكشف آخر تشغيل/فشل فقط) بسجلّ منظّم لكلّ
    دورة: كم حقلاً قُيّم/تُخطّى/تعثّر، كم تنبيهاً أُنشئ، المدّة، والحالة
    (ok/partial/error). حلقة حلقيّة في الذاكرة (آخر ~50 دورة) — الأحدث أوّلاً.
    """
    from core.automation_ledger import LEDGER

    return {
        "runs": LEDGER.recent(limit=limit),
        "summary": LEDGER.summary(),
    }


@router.post("/api/v1/automation/weather/register")
async def weather_register_endpoint(
    lat: float,
    lon: float,
    field_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """يسجّل إحداثيّة حقلٍ للمستأجِر لسحب طقسها تلقائيّاً (يُحفظ في القاعدة، الجدولة تحدّثه).

    ``field_id`` لازم (422): صفٌّ بلا حقل مرئيٌّ لكلّ مستأجِر تحت سياسة v73 (NULL OR …).

    عزل المستأجرين: الكتابة على اتّصال المستأجِر (``tenant_connection``، RLS v73) لا
    على مسبح المهامّ (``sahool_jobs`` BYPASSRLS) الذي يحمله ``weather_automation`` —
    كان ``field_id`` غير المُتحقَّق منه يُكتَب عبر ذلك المسبح بـ``DO UPDATE`` فيسرق
    مستأجِرٌ ارتباطَ موقع حقل مستأجِرٍ آخر. الحقلُ يُتحقَّق من ملكيّته أوّلاً (404).
    والذاكرةُ تُحدَّث بعد الالتزام فقط (لا حقلٌ مُتراجَعٌ عنه في سجلّ المُجدوِل).

    Lab receipt 1875-v2: the answer depends on the caller's tenant's rows only. Since v309 a
    registration is unique per (cell, field), so another tenant's row in the cell neither
    blocks this one nor shows in ``registered``; ``total_registered`` counts this tenant's
    registrations, read in the same transaction, not the process-wide set of cells.
    """
    if not field_id:
        raise HTTPException(status_code=422, detail="field_id مطلوب لتسجيل موقع طقس")
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_owned(conn, user, field_id)
            inserted = await weather_automation.register_location_on_tenant_connection(
                conn, lat=lat, lon=lon, field_id=field_id
            )
            registered = inserted or bool(
                await conn.fetchval(
                    "SELECT 1 FROM weather_automation_locations l JOIN fields f ON f.field_id = l.field_id "
                    "WHERE l.location_key = $1 AND f.tenant_id::text = $2 AND l.field_id = $3",
                    weather_automation._key_str(lat, lon),
                    str(user.tenant_id),
                    field_id,
                )
            )
            total_registered = await _tenant_registration_count_on(conn, str(user.tenant_id))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("تسجيل موقع الطقس", e) from e
    # A conflict is this field's own earlier row; the cell is already in the scheduler's fetch list.
    if inserted:
        weather_automation.register_location(lat, lon, field_id)
    return {
        "registered": registered,
        "lat": lat,
        "lon": lon,
        "field_id": field_id,
        "total_registered": total_registered,
        "note_ar": (
            "ستُسحب بيانات الطقس تلقائيّاً ضمن الدورة القادمة."
            if registered
            else "لم يُثبَت تسجيل موقع الطقس لهذا الحقل."
        ),
    }


@router.get("/api/v1/automation/weather/cached")
async def weather_cached_endpoint(
    lat: float,
    lon: float,
    user: UserSchema = Depends(get_current_user),
):
    """آخر طقس مسحوب لإحداثيّة سجّلها مستأجِر المُستدعي لحقلٍ له (وإلّا 404 كالغائب).

    The cell's cache is shared by every tenant registered in it (v309). A reading fetched
    before the caller's own registration exists only because another tenant held the cell,
    so it is not served: the caller sees what a free cell would give it (404 until the
    scheduler's next fetch).
    """
    c = weather_automation.get_cached(lat, lon)
    tracked = await _caller_tracks(user, lat, lon, fetched_at=c.fetched_at if c else None)
    c = c if tracked else None
    if c is None:
        return JSONResponse(
            status_code=404,
            content={
                "found": False,
                "note_ar": "لا طقس مُخزّن لهذه الإحداثيّة — سجّلها أوّلاً عبر /register.",
            },
        )
    return {"found": True, **c.to_dict()}


@router.get("/api/v1/automation/weather/status")
def weather_automation_status_endpoint(
    user: UserSchema = Depends(get_current_user),
):
    """حالة أتمتة الطقس: كم إحداثيّة مسجّلة وكم في الـcache.

    R-H1: المتعقِّب مشترك بين المستأجرين؛ إحداثيّاته وطقسها تكشف مواقع حقول
    الآخرين. العرض الكامل لمدير المنصّة (``PLATFORM_MANAGE``) صراحةً؛ وغيره يرى
    عدّادات مجمَّعة فقط.
    """
    if _is_platform_operator(user):
        return weather_automation.status()
    return weather_automation.aggregate_status()


@router.post("/api/v1/automation/imagery/register-field")
async def imagery_register_field_endpoint(
    req: ImageryFieldRegister,
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """Register a durable tracking intent using the field-creation owner path.

    Authorization, insert and readback use one tenant transaction. The existing
    scheduler recovers committed rows; this request does not alter process-local
    registration state or use the jobs pool. A conflicting bbox is not an implicit edit.
    """
    if len(req.bbox) != 4:
        raise HTTPException(status_code=400, detail="bbox must contain four bounds")
    tenant_id = str(user.tenant_id)
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_owned(conn, user, req.field_id)
            await imagery_automation.register_on_connection(
                conn, field_id=req.field_id, tenant_id=tenant_id, bbox=req.bbox
            )
            row = await conn.fetchrow(
                "SELECT bbox_west, bbox_south, bbox_east, bbox_north "
                "FROM imagery_automation_fields WHERE field_id = $1 AND tenant_id = $2::uuid",
                req.field_id,
                tenant_id,
            )
            if row is None:
                raise HTTPException(status_code=503, detail="Tracking intent not verified")
            bbox = [row[key] for key in ("bbox_west", "bbox_south", "bbox_east", "bbox_north")]
            if bbox != req.bbox:
                raise HTTPException(status_code=409, detail="Tracking bounds conflict")
            total_tracked = await conn.fetchval(
                "SELECT COUNT(*) FROM imagery_automation_fields WHERE tenant_id = $1::uuid "
                f"AND {on_visible_field('imagery_automation_fields.field_id')}",
                tenant_id,
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("تسجيل متابعة الصور", e) from e
    return {
        "registered": True,
        "field_id": req.field_id,
        "bbox": bbox,
        "total_tracked": total_tracked,
        "note_ar": "ستُفحَص صور Sentinel الجديدة وتُحسب مؤشّراتها تلقائيّاً.",
    }


@router.get("/api/v1/automation/imagery/status")
def imagery_automation_status_endpoint(
    user: UserSchema = Depends(get_current_user),
):
    """حالة أتمتة الصور: الحقول المتابَعة + آخر صورة/مؤشّر لكلّ حقل.

    H1 FIX: يتطلّب مصادقة — حالة تشغيليّة داخليّة (شبيهة بـ/metrics) لا فحص
    صحّة عامّ؛ مُتّسق مع شقيقها ``weather/status``.

    R-H1: المتعقِّب مشترك بين المستأجرين، وكان يُعاد كاملاً لأيّ مستخدم مُصادَق
    (معرّفات حقول الآخرين + حدودهم الدقيقة). الآن: مدير المنصّة (``PLATFORM_MANAGE``)
    وحده يرى العرض الكامل؛ وغيره يرى حقول مستأجِره وحدها.
    """
    if _is_platform_operator(user):
        return imagery_automation.status()
    return imagery_automation.tenant_status(str(user.tenant_id))


@router.post("/api/v1/automation/alerts/run")
async def automation_run_alerts_endpoint(
    user: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
):
    """يُشغّل تقييم التنبيهات لكلّ حقول المستأجِر دفعةً واحدة (تشغيل عند الطلب).

    هذا هو المسار الذي يضربه جدولٌ خارجيّ (cron) أو الجدولة الداخليّة دوريّاً
    لتوليد تنبيهات الحقول تلقائيّاً بدل الانتظار لطلب يدويّ لكلّ حقل.

    معزول لكلّ حقل: فشل القاعدة/الطقس لحقل (مثلاً بلا إحداثيّات → 422، أو تعذّر
    Open-Meteo → 503) يُسجَّل في error ويُتخطّى — لا يُسقط بقيّة الحقول ولا يرفع
    500. tenant-isolated (RLS عبر tenant_connection + ترشيح tenant_id). يُرجع
    ملخّصاً لكلّ حقل {field_id, created, skipped} + إجماليّات.
    """
    from api.alert_rules import field_run_summary, summarize_run

    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                "SELECT field_id FROM fields WHERE tenant_id = $1::uuid ORDER BY name",
                str(user.tenant_id),
            )
            run_context = await alert_run_context(conn)
    except HTTPException:
        raise  # get_pool() ⇒ 503 (القاعدة معطّلة) — لا حقول لنقرأها أصلاً
    except Exception as e:  # noqa: BLE001 — تعذّر قراءة قائمة الحقول ⇒ 503 موثَّق
        raise _db_unavailable("قراءة حقول المستأجِر", e) from e

    summaries: list[dict] = []
    for r in rows:
        fid = r["field_id"]
        try:
            result = await _evaluate_field_alerts_persist(user, fid, run_context)
            created, skipped, unknown, assessment = result
            summaries.append(
                field_run_summary(
                    fid,
                    created=len(created),
                    skipped=skipped,
                    not_evaluated=unknown,
                    assessment=assessment,
                )
            )
        except HTTPException as he:  # 404/422/503 لحقل ⇒ تخطٍّ رشيق (لا 500)
            summaries.append(field_run_summary(fid, error=f"{he.status_code}: {he.detail}"))
        except Exception as e:  # noqa: BLE001 — أيّ خطأ آخر لحقل ⇒ تخطٍّ معزول
            logging.warning("automation alerts run: skipped field %s: %s", fid, type(e).__name__)
            summaries.append(field_run_summary(fid, error=type(e).__name__))

    return summarize_run(summaries)


# ─── عزل قراءة الطقس المُخزَّن: الذاكرة مشتركة بين المستأجرين ومفتاحها الإحداثيّة وحدها ──
async def _tenant_tracks_location_on(
    conn, tenant_id: str, lat: float, lon: float, fetched_at: float | None = None
) -> bool:
    """هل سجّل المستأجِر هذه الخليّة (lat/lon مُقرَّبَين) لحقلٍ يملكه؟ صريحٌ بالمستأجِر لا RLS وحده.

    صفوف ``field_id IS NULL`` لا تُحسَب: سياسة v73 تُظهرها لكلّ مستأجِر.
    With ``fetched_at`` (epoch seconds), only a registration made no later than that fetch
    counts: an older reading in a shared cell would reveal another tenant's registration."""
    owned = await conn.fetchval(
        "SELECT 1 FROM weather_automation_locations l JOIN fields f ON f.field_id = l.field_id "
        "WHERE l.location_key = $1 AND f.tenant_id::text = $2 "
        "AND ($3::float8 IS NULL OR l.registered_at IS NULL "
        "OR l.registered_at <= to_timestamp($3::float8)) LIMIT 1",
        weather_automation._key_str(lat, lon),
        str(tenant_id),
        fetched_at,
    )
    return bool(owned)


async def _tenant_registration_count_on(conn, tenant_id: str) -> int:
    """This tenant's weather registrations (rows bound to its fields), explicit by tenant."""
    count = await conn.fetchval(
        "SELECT count(*) FROM weather_automation_locations l "
        "JOIN fields f ON f.field_id = l.field_id WHERE f.tenant_id::text = $1",
        str(tenant_id),
    )
    return int(count or 0)


async def _caller_tracks(
    user: UserSchema, lat: float, lon: float, *, fetched_at: float | None = None
) -> bool:
    """كانت النقطة تقرأ ذاكرة العمليّة لأيّ مستخدم: المستأجِر ب يقرأ طقس حقل أ، و200/404
    يكشف أين لمستأجرين آخرين حقول. مدير المنصّة يرى الكلّ كما في ``weather/status``."""
    if _is_platform_operator(user):
        return True
    try:
        async with tenant_connection(user) as conn:
            return await _tenant_tracks_location_on(conn, str(user.tenant_id), lat, lon, fetched_at)
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق، لا قراءةٌ بلا تحقّق
        raise _db_unavailable("التحقّق من تتبّع موقع الطقس", e) from e
