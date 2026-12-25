"""routers/fields.py — مسارات الحقل (Field-scoped)
======================================================================
شريحة من تفكيك ``py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المسارات/المنطق مطابقة.
التبعيّات المشتركة (الحالة/المساعِدات/النماذج) تبقى في ``main`` وتُشار إليها عبر
``X``. ``register_routers(app)`` يضمّ هذا الراوتر بلا prefix في نهاية ``py``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Annotated

import backfill_admission_policy as scan_policy
import layer_lookup
import ndvi_batch
import raster_http_policy as rhp
import raster_security_context
from anyio import to_thread
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Query
from fastapi.responses import Response
from radiometry_containment import single_scene_detail as _radiometry_single_scene_detail
from raster_available_dates import (
    create_date_accumulator,
    select_available_dates,
    timeline_cutoff,
    utc_day,
)
from raster_backfill_admission import (
    OPTICAL_BACKFILL_INDICES,
    admit_historical_backfill,
    durable_cdse_admission,
    layer_serves_timeseries,
    refuse_inline_cdse_scenes,
)
from raster_field_runtime import (
    _REQ_TENANT,
    _TRANSPARENT_PNG,
    LANDSAT_DERIVED_INDICES,
    LANDSAT_DIRECT_RASTER_INDICES,
    LANDSAT_DUPLICATE_SENTINEL_INDICES,
    LANDSAT_UNIQUE_INDICES,
    NDVI_HIGH_QUALITY_CLEAR_PCT,
    NDVI_PULL_MIN_CLEAR_PCT,
    NDVI_PULL_MIN_SPACING_DAYS,
    NDVI_PULL_TARGET_SPACING_DAYS,
    TITILER_URL,
    BandMapping,
    FieldChangeRequest,
    GeoParquetExportRequest,
    HistoricalBackfillRequest,
    IndicatorKind,
    InvalidPixelSource,
    JobStatus,
    PrescriptionRequest,
    ProcessCdseRequest,
    ProcessDateRequest,
    ProcessFromStacRequest,
    ProcessRequest,
    SourceFormat,
    _backfill_date_range,
    _bbox_from_geojson,
    _cdse_job_record,
    _cdse_request_on_stored_field,
    _clip_on_stored_field,
    _clip_resolvable,
    _common_mask_analysis,
    _display_index,
    _field_layers,
    _grid_from_cog,
    _jobs,
    _layers,
    _month_windows,
    _normalize_index,
    _obs_inc,
    _pixel_quality,
    _process_backfill_scene_cdse,
    _public_cog_url,
    _read_index_pixel,
    _read_tile_cache,
    _real_field_grid,
    _require_field_tenant,
    _require_service_token,
    _resolve_field_layer,
    _run_cdse_processing,
    _run_processing,
    _select_backfill_scenes_by_policy,
    _stac_search,
    _stac_search_landsat_unique,
    _tile_cache_key,
    _timeseries_point,
    _upload_dir,
    _write_tile_cache,
    logger,
    object_store,
    read_resolved_grid,
    run_raster_io,
    tile_asset_revision,
    tile_response_version,
    tilejson_asset_version,
)
from raster_http_policy import TENANT_PRIVATE_IMAGE_HEADERS, requested_dates, validate_xyz
from raster_indicator_product import eligible_observation_product
from stac_search import stac_search_element84 as _stac_search_element84

router = APIRouter()


# يبقى الاسم هنا: الاستدعاءات تحلّه من هذه الوحدة (واختبارات monkeypatch تستبدله فيها).
_authenticated_tenant = raster_security_context.authenticated_tenant


@router.get("/v1/gis/admin-boundaries")
async def gis_admin_boundaries(
    level: int = Query(1, ge=1, le=2),
    bbox: str | None = Query(None, description="minx,miny,maxx,maxy (4326) — مقصوص، محدود المساحة"),
    x_agent_token: str = Header(None),
):
    """A6/A7: قراءة طبقة الحدود المشتركة (GeoJSON + ST_AsSVG) + مرجعيّتها — لخريطة الطباعة المتجهة.

    **استهلاك shared-reference معلَن** (لا تسلّل جدول غير مملوك — راجع gis_boundaries_read). توكن خدمة
    إلزاميّ؛ bbox مُطهَّر (أرقام + سقف مساحة — حارس ضدّ الوحشيّ يجرّ الطبقة). fail-closed: بلا قاعدة ⇒ 503.
    """
    _require_service_token(x_agent_token)  # نمط الشقيقات — منع كشف غير مصرّح
    import gis_boundaries_read as gbr

    try:
        clean_bbox = gbr.sanitize_bbox(bbox)
    except ValueError as e:
        raise HTTPException(400, f"bbox غير صالح: {e}") from None

    import db_persist as _dbp

    conn = await _dbp._connect()
    try:
        sql, params = gbr.admin_boundaries_query(level, clean_bbox)
        rows = await conn.fetch(sql, *params)
        prov = await conn.fetchrow(gbr.source_provenance_query(level), int(level))
    except Exception as e:  # noqa: BLE001 — قاعدة ⇒ 503 لا 500
        raise HTTPException(503, "تعذّرت قراءة الحدود الإداريّة") from e
    finally:
        await conn.close()
    return {
        "level": level,
        "features": [dict(r) for r in rows],
        "source": dict(prov) if prov else None,
        "count": len(rows),
    }


def _async_backfill_enabled() -> bool:
    """راية backfill اللاتزامنيّ (v5-F1/F2 · v6-F1/F2): يُنشئ تشغيلة ويعيد run_id فوراً
    ويُخرج مسح STAC الشهريّ من مسار الطلب إلى عامل الفحص. خامل حتّى التحقّق التكامليّ."""
    return str(os.getenv("RASTER_ASYNC_BACKFILL_ENABLED", "false")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


@router.post("/v1/fields/{field_id}/process-from-stac")
async def process_from_stac(
    field_id: str,
    req: ProcessFromStacRequest,
    background_tasks: BackgroundTasks,
    x_agent_token: str = Header(None),
):
    """يجسر الاستيراد→المعالجة: يكدّس COGs المنفصلة لنطاقات STAC في VRT
    (عبر /vsicurl/ للبعيد) ثم يشغّل نفس مسار /process (قصّ→مؤشّر→COG→persist).

    مناسب للمزوّد بلا مفتاح (Element84): استدعِ /v1/imagery/best لجلب band hrefs،
    ثمّ مرّرها هنا. خلفيّة — يُرجِع job_id.

    C1 فقط بعد جلب هويّة المشهد والأصول من الكتالوج والتحقّق من المستأجر؛
    الموروث أو المتناقض يُرفض بـ422 radiometry_unresolved بلا مهمّة.
    """
    _require_service_token(x_agent_token)
    import radiometry_containment
    from stac_c1_processing import C1_COLLECTION, process_c1_scene, validate_c1_scene
    from stac_search import band_urls_from_assets, radiometry_context_from_item, stac_query

    # Caller-provided coefficients/URLs are never calibration authority. Resolve
    # exactly one C1 item from our configured catalogue before accepting any job.
    try:
        if not req.scene_id or not _clip_resolvable(req) or not req.apply_cloud_mask:
            radiometry_containment.reject_element84_vrt(
                req.band_hrefs, entry_point="process_from_stac"
            )
        await _require_field_tenant(field_id)
        tenant = _authenticated_tenant(req.tenant_id)
        if not tenant:
            raise HTTPException(403, "tenant context required")
        clip, revision = await _clip_on_stored_field(field_id, req)
        data = await stac_query({"collections": [C1_COLLECTION], "ids": [req.scene_id], "limit": 2})
        features = data.get("features", [])
        if len(features) != 1:
            radiometry_containment.reject_element84_vrt(
                req.band_hrefs, entry_point="process_from_stac"
            )
        item = features[0]
        scene = {
            "item_id": item.get("id"),
            "datetime": item.get("properties", {}).get("datetime"),
            "bands_urls": band_urls_from_assets(item.get("assets", {})),
            "radiometry_context": radiometry_context_from_item(item),
        }
        validate_c1_scene(scene, entry_point="process_from_stac")
        if req.scene_id != scene["item_id"] or req.band_hrefs != scene["bands_urls"]:
            radiometry_containment.reject_element84_vrt(
                req.band_hrefs, entry_point="process_from_stac"
            )
        if req.capture_datetime is not None and req.capture_datetime != scene["datetime"]:
            radiometry_containment.reject_element84_vrt(
                req.band_hrefs, entry_point="process_from_stac"
            )
    except radiometry_containment.RadiometryUnresolved as e:
        raise HTTPException(422, e.detail) from e
    job_id = f"stac_{uuid.uuid4().hex[:12]}"
    _jobs.set(
        job_id,
        {
            "job_id": job_id,
            "field_id": field_id,
            "tenant_id": tenant,
            "status": JobStatus.pending,
            "created_at": datetime.now(UTC).isoformat(),
        },
    )

    def _run_c1_job():
        try:
            process_c1_scene(
                scene,
                req.indicator.value,
                field_id,
                tenant,
                revision,
                clip,
                True,
                job_id,
                run_processing=_run_processing,
                out_dir=_upload_dir(),
                entry_point="process_from_stac",
            )
        except Exception as exc:
            job = _jobs.get(job_id) or {"job_id": job_id}
            job.update(status=JobStatus.failed, error_message="stac_processing_failed")
            _jobs.set(job_id, job)
            logger.warning("C1 job %s failed: %s", job_id, type(exc).__name__)

    background_tasks.add_task(_run_c1_job)
    return {"job_id": job_id, "status": "pending"}


async def _persist_selected_stac_scenes(tenant_id: str, scenes: list[dict]) -> None:
    """FINDING-009: يستمرّ المشاهد المُختارة في stac_item_registry (كان بلا كاتب).

    best-effort في مهمّة خلفيّة — لا يؤخّر ردّ backfill ولا يُفشله عند غياب القاعدة."""
    import db_persist

    for scene in scenes:
        sid = scene.get("item_id")
        if not sid:
            continue
        await db_persist.insert_stac_item(
            tenant_id=tenant_id,
            scene_id=sid,
            collection=(
                scene.get("collection")
                or (scene.get("radiometry_context") or {}).get("collection")
                or "sentinel-2-l2a"  # preserve legacy records without collection context
            ),
            captured_at=scene.get("datetime"),
            bbox=scene.get("bbox"),
            cloud_pct=scene.get("cloud_cover_pct"),
            quality_score=scene.get("quality_score"),
            assets={
                "bands": scene.get("bands_urls"),
                "thumbnail": scene.get("thumbnail_url"),
                "preview": scene.get("preview_url"),
            },
            raw_item=scene,
        )


@router.post("/v1/fields/{field_id}/imagery/backfill")
async def field_historical_backfill(
    field_id: str,
    req: HistoricalBackfillRequest,
    background_tasks: BackgroundTasks,
    x_agent_token: str = Header(None),
):
    """Create a switchable historical imagery backfill plan/job for a field.

    Presets:
      • auto_12_months: run automatically after creating a field.
      • extended_3_years: user/admin toggle for season comparison.
      • research_5_years: enterprise/research toggle.
      • custom: explicit from/to or months.

    The endpoint searches Sentinel-2 scenes month-by-month, selects the least-cloudy
    scenes per month, and schedules one processing job per (scene × index). When
    dry_run=true it returns the plan only, which is useful for UI cost previews.
    """
    _require_service_token(x_agent_token)
    await _require_field_tenant(field_id)

    tenant_id = _authenticated_tenant(req.tenant_id)
    if not req.indices:
        raise HTTPException(400, "indices مطلوبة")
    source = (req.source or "sentinel-2").strip().lower().replace("_", "-")
    is_landsat_thermal = source in {
        "landsat",
        "landsat-thermal",
        "landsat-unique",
        "landsat-thermal-unique",
    }
    if is_landsat_thermal:
        unsupported = [i.value for i in req.indices if i.value not in LANDSAT_UNIQUE_INDICES]
        if unsupported:
            raise HTTPException(
                400,
                "Landsat في Sahool مخصّص للمؤشرات الحرارية الفريدة فقط؛ "
                f"المؤشرات المكررة مع Sentinel-2 مرفوضة: {unsupported}",
            )
        non_direct = [i.value for i in req.indices if i.value not in LANDSAT_DIRECT_RASTER_INDICES]
        if non_direct and not req.dry_run:
            raise HTTPException(
                422,
                "هذه مؤشرات مشتقة لا تُسحب كراستر مباشر من Landsat. اسحب lst أولاً، "
                f"ثم اشتقها محلياً مع الطقس/NDVI: {non_direct}",
            )
    else:
        unsupported = [i.value for i in req.indices if i not in OPTICAL_BACKFILL_INDICES]
        if unsupported:
            raise HTTPException(400, f"مؤشّرات غير مناسبة للـbackfill البصري: {unsupported}")

    # قاعدة T10: الهندسة المخزّنة عند غياب الجسم؛ مضلّع الجسم فقط إن احتوته (وإلّا 400).
    clip, revision = await _clip_on_stored_field(field_id, req)
    bbox = _bbox_from_geojson(clip)
    if bbox is None:
        raise HTTPException(400, "clip_polygon_geojson مطلوب لاشتقاق bbox وقصّ الصور على حدود الحقل")

    start, end, months = _backfill_date_range(req)

    # v5-F1/F2 · v6-F1/F2: المسار اللاتزامنيّ (خلف راية). أنشئ تشغيلة backfill وأعِد
    # run_id فوراً بلا مسح STAC في مسار الطلب (يتفادى مهلة proxy 60s على النوافذ
    # الطويلة). عامل الفحص يمسح ويجدول لاتزامنيّاً بمفتاح idempotency. dry_run يبقى
    # متزامناً (معاينة). فشل الإنشاء (لا جدول) ⇒ تدهور لطيف للمسار المتزامن أدناه.
    inline_scan = not req.dry_run and not is_landsat_thermal
    provider, stamp = await admit_historical_backfill(tenant_id, inline_scan=inline_scan)
    if _async_backfill_enabled() and not req.dry_run:
        import db_persist as _dbp

        _async_tenant = tenant_id
        run_id = await _dbp.insert_backfill_run(
            tenant_id=str(_async_tenant) if _async_tenant else None,
            field_id=field_id,
            preset=req.preset.value,
            from_date=start.strftime("%Y-%m-%d"),
            to_date=end.strftime("%Y-%m-%d"),
            months=months,
            indices=[i.value for i in req.indices],
            max_cloud_pct=req.max_cloud_pct,
            geometry_revision=revision,
            clip_polygon_geojson=clip,
            apply_cloud_mask=req.apply_cloud_mask,
            limit_per_month=req.limit_per_month,
            source="landsat-thermal" if is_landsat_thermal else "sentinel-2",
            admission_plan=scan_policy.pending_catalog(provider, stamp) if provider else None,
        )
        if run_id is not None:
            logger.info(
                "historical_backfill_run created field_id=%s run_id=%s months=%s (async)",
                field_id,
                run_id,
                months,
            )
            return {
                "field_id": field_id,
                "preset": req.preset.value,
                "mode": "async",
                "run_id": run_id,
                "status": "planned",
                "period": {
                    "from": start.strftime("%Y-%m-%d"),
                    "to": end.strftime("%Y-%m-%d"),
                    "months": months,
                },
                "indices": [i.value for i in req.indices],
                "source": "landsat-thermal" if is_landsat_thermal else "sentinel-2",
                "message": "تمّ إنشاء تشغيلة backfill؛ يُنفّذها عامل الفحص لاتزامنيّاً.",
            }
        # v7-#3: تحصين الاحتياطيّ — حين تكون الراية مُفعَّلة لكنّ إنشاء التشغيلة فشل (جدول
        # v144 مفقود/قاعدة متعذّرة) لا نرتدّ صامتاً للمسار المتزامن الحاجب للطلب (يُعيد
        # مشكلة v5-F1/F2). نفشل مُغلَقاً بـ503 صريح — التشخيص أوضح من مسح STAC بطيء.
        raise HTTPException(
            503,
            "تعذّر إنشاء تشغيلة backfill اللاتزامنيّة (تحقّق من ترحيل v144/القاعدة)؛ "
            "المسار المتزامن مُعطَّل تحت RASTER_ASYNC_BACKFILL_ENABLED.",
        )

    windows = _month_windows(start, end)
    selected_scenes: list[dict] = []
    monthly: list[dict] = []
    for w_start, w_end in windows:
        w_from, w_to = w_start.strftime("%Y-%m-%dT00:00:00Z"), w_end.strftime("%Y-%m-%dT23:59:59Z")
        limit = max(24, req.limit_per_month * 6)
        if is_landsat_thermal:
            search = await _stac_search_landsat_unique(
                bbox, w_from, w_to, req.max_cloud_pct, limit=limit
            )
        elif provider == "element84":
            # The live gate selected Earth Search. Pin this inline call to that channel;
            # a later gate flip must not launch CDSE from a synchronous request.
            search = await _stac_search_element84(bbox, w_from, w_to, req.max_cloud_pct, limit)
        else:
            try:
                search = await _stac_search(
                    bbox,
                    w_from,
                    w_to,
                    req.max_cloud_pct,
                    limit=limit,
                    geometry=clip,  # CDSE catalog يستعمل intersects للقصّ الدقيق على الحقل
                )
            except TypeError as e:
                if "unexpected keyword argument 'geometry'" not in str(e):
                    raise
                # توافق اختبارات/بدائل قديمة monkeypatch لا تقبل geometry. الإنتاج يستخدم
                # التوقيع الجديد، وهذا fallback لا يغيّر المسار الحقيقي.
                search = await _stac_search(bbox, w_from, w_to, req.max_cloud_pct, limit=limit)
        refuse_inline_cdse_scenes(search, inline_scan=inline_scan)
        items = _select_backfill_scenes_by_policy(
            search.get("items", []),
            indices=[i.value for i in req.indices],
            max_cloud_pct=req.max_cloud_pct,
            limit=req.limit_per_month,
        )
        selected_scenes.extend(items)
        monthly.append(
            {
                "month": w_start.strftime("%Y-%m"),
                "scenes_found": search.get("count", len(search.get("items", []))),
                "scenes_selected": len(items),
                "selected_scene_ids": [it.get("item_id") for it in items],
            }
        )

    job_ids: list[str] = []
    scheduled: list[dict] = []
    # FINDING-009: استمرار المشاهد المُختارة في stac_item_registry (خلفيّة، best-effort).
    if not req.dry_run and tenant_id and selected_scenes:
        background_tasks.add_task(
            _persist_selected_stac_scenes, str(tenant_id), list(selected_scenes)
        )
    for scene in selected_scenes:
        # Element84 scenes are contained: job failed radiometry_unresolved (radiometry_containment).
        for indicator in req.indices:
            job_id = f"backfill_{uuid.uuid4().hex[:12]}"
            scheduled_item = {
                "job_id": job_id,
                "field_id": field_id,
                "tenant_id": tenant_id,
                "index": indicator.value,
                "scene_id": scene.get("item_id"),
                "capture_datetime": scene.get("datetime"),
                "cloud_cover_pct_scene": scene.get("cloud_cover_pct"),
                "dry_run": req.dry_run,
            }
            scheduled.append(scheduled_item)
            if req.dry_run:
                continue
            _jobs.set(
                job_id,
                {
                    **scheduled_item,
                    "status": JobStatus.pending,
                    "progress_pct": 0,
                    "created_at": datetime.now(UTC).isoformat(),
                    "job_type": "historical_backfill",
                    "preset": req.preset.value,
                },
            )

            # Same processing core without issuing an HTTP subrequest.
            # v6-audit F3: دالّة **متزامنة** عمداً — جسمها كلّه I/O ثقيل متزامن
            # (_run_processing، لا await). FastAPI يُشغّل مهامّ الخلفيّة
            # المتزامنة في threadpool، بينما `async def` كان يُنفَّذها على حلقة الأحداث
            # فيحجب باقي طلبات raster (tilejson/health) أثناء معالجة COG.
            def _run_scene_job(jid=job_id, sc=scene, ind=indicator):
                import radiometry_containment

                try:
                    ind_value = ind.value if hasattr(ind, "value") else str(ind)
                    if (sc.get("provider") or "").startswith("landsat") or sc.get("thermal_urls"):
                        if ind_value != "lst":
                            raise RuntimeError("landsat_derived_index_requires_lst_weather_ndvi")
                        thermal_url = (sc.get("thermal_urls") or {}).get("lst")
                        if not thermal_url:
                            raise RuntimeError("landsat_lst_asset_missing")
                        preq = ProcessRequest(
                            tenant_id=tenant_id,
                            field_id=field_id,
                            raster_url=thermal_url,
                            indicator=IndicatorKind.lst,
                            source_format=SourceFormat.landsat8,
                            bands=BandMapping(),
                            precomputed_index=True,
                            clip_polygon_geojson=clip,
                            apply_cloud_mask=req.apply_cloud_mask,
                            scene_id=sc.get("item_id"),
                            capture_datetime=sc.get("datetime"),
                            provider=sc.get("provider") or "landsat-element84",
                            geometry_revision=revision,
                        )
                        preq._landsat_st = sc.get("thermal_contract")
                        _run_processing(jid, preq)
                        return

                    # التحويل إلى CDSE: مشهد كتالوج Copernicus (بلا bands_urls) يُعالَج
                    # خادميّاً عبر Process API (لا VRT من نطاقات Element84).
                    if not (sc.get("bands_urls") or {}):
                        _process_backfill_scene_cdse(
                            sc,
                            ind_value,
                            field_id,
                            tenant_id,
                            clip,
                            revision,
                            jid,
                        )
                        return

                    # C1 exact-asset contract gates the VRT; legacy or ambiguous
                    # scenes remain contained, with no fallback to another scene.
                    from stac_c1_processing import process_c1_scene

                    process_c1_scene(
                        sc,
                        ind_value,
                        field_id,
                        tenant_id,
                        revision,
                        clip,
                        req.apply_cloud_mask,
                        jid,
                        run_processing=_run_processing,
                        out_dir=_upload_dir(),
                        entry_point="historical_backfill",
                    )
                except radiometry_containment.RadiometryUnresolved as e:
                    # فشلٌ دائم لهذه النسخة — لا «مشهد فارغ» ولا «جودة منخفضة» ولا إعادة.
                    logger.warning(
                        "scene job %s محجوب: %s scene=%s", jid, e.detail["code"], sc.get("item_id")
                    )
                    j = _jobs.get(jid) or {"job_id": jid}
                    j.update(
                        {
                            "status": JobStatus.failed,
                            "error_message": radiometry_containment.RADIOMETRY_UNRESOLVED,
                            "error_detail": e.detail,
                            "retryable": False,
                            "finished_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    _jobs.set(jid, j)
                except Exception as e:  # noqa: BLE001
                    # توحيد main↔cert (#542): لا نُسرّب نصّ الاستثناء للعميل — رمز عامّ،
                    # والسجلّ الداخلي يحمل النوع (+ status/detail لـHTTPException —
                    # نصّنا المتحكَّم به؛ النوع وحده أخفى سبب فشل backfill 2026-07-04).
                    _http = f" [{e.status_code}] {e.detail}" if isinstance(e, HTTPException) else ""
                    logger.warning(
                        "scene job %s فشل أثناء معالجة المشهد: %s%s",
                        jid,
                        type(e).__name__,
                        _http,
                    )
                    j = _jobs.get(jid) or {"job_id": jid}
                    j.update(
                        {
                            "status": JobStatus.failed,
                            "error_message": "scene_processing_failed",
                            "finished_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    _jobs.set(jid, j)

            background_tasks.add_task(_run_scene_job)
            job_ids.append(job_id)

    # v5-audit F8: ملخّص فحص backfill منظَّم — «job completed» الفرديّة لا تكشف نطاق
    # الفحص (كم شهراً مُسِح · كم مشهداً اختير · كم مهمّة جُدولت) للتشخيص/التدقيق.
    logger.info(
        "historical_backfill_scan completed field_id=%s months_requested=%s months_scanned=%s "
        "scenes_selected=%s jobs_scheduled=%s dry_run=%s",
        field_id,
        months,
        len(windows),
        len(selected_scenes),
        len(job_ids),
        req.dry_run,
    )

    return {
        "field_id": field_id,
        "preset": req.preset.value,
        "period": {
            "from": start.strftime("%Y-%m-%d"),
            "to": end.strftime("%Y-%m-%d"),
            "months": months,
        },
        "indices": [i.value for i in req.indices],
        "source": "landsat-thermal" if is_landsat_thermal else "sentinel-2",
        "landsat_policy": (
            {
                "direct_raster_indices": sorted(LANDSAT_DIRECT_RASTER_INDICES),
                "derived_indices": sorted(LANDSAT_DERIVED_INDICES),
                "excluded_duplicate_sentinel_indices": sorted(LANDSAT_DUPLICATE_SENTINEL_INDICES),
            }
            if is_landsat_thermal
            else None
        ),
        "max_cloud_pct": req.max_cloud_pct,
        "min_clear_scene_pct": 100 - req.max_cloud_pct,
        "high_quality_clear_pct": NDVI_HIGH_QUALITY_CLEAR_PCT,
        "min_scene_spacing_days": NDVI_PULL_MIN_SPACING_DAYS,
        "target_scene_spacing_days": NDVI_PULL_TARGET_SPACING_DAYS,
        "limit_per_month": req.limit_per_month,
        "dry_run": req.dry_run,
        "months_scanned": len(windows),
        "scenes_selected": len(selected_scenes),
        "jobs_scheduled": len(job_ids),
        "monthly": monthly,
        "jobs": scheduled,
        "policy": {
            "auto": "auto_12_months",
            "extended": "extended_3_years",
            "research": "research_5_years",
            "custom": "from_date/to_date or months",
        },
    }


@router.get("/v1/fields/{field_id}/imagery/backfill/{run_id}")
async def field_backfill_run_status(field_id: str, run_id: int):
    """حالة تشغيلة backfill اللاتزامنيّة + عدّاداتها (v10-F10).

    يُتيح للواجهة استطلاع التقدّم الحقيقيّ بدل «نجاح» أعمى: الحالة
    (planned/searching/processing/completed/completed_with_errors/failed) + عدّادات
    persisted/failed/skipped + تجميع حالات العناصر + آخر خطأ. مُصفّى بالمستأجِر."""
    await _require_field_tenant(field_id)
    import db_persist as _dbp

    status = await _dbp.get_backfill_run_status(run_id, tenant_id=_REQ_TENANT.get())
    if status is None:
        raise HTTPException(404, "تشغيلة backfill غير موجودة ضمن هذا المستأجِر/الحقل")
    if status.get("field_id") and status["field_id"] != field_id:
        raise HTTPException(404, "تشغيلة backfill لا تخصّ هذا الحقل")
    return status


@router.post("/v1/fields/{field_id}/imagery/process-date")
async def field_process_date(
    field_id: str,
    req: ProcessDateRequest,
    x_agent_token: str = Header(None),
):
    """يعالج مشهداً مفرداً لتاريخٍ اختاره المستخدم — إجراء صريح منفصل عن اختيار التاريخ (V8-05 PR1-a).

    **الثابت (invariant):** مجرّد اختيار/تصفّح تاريخ لا يستدعي هذه النقطة ولا يُنشئ أيّ
    معالجة — التصيير يأتي من COG جاهز. هذه النقطة وحدها (زرّ «عالِج هذا التاريخ») تُجدوِل
    عملاً، بإعادة استعمال نموذج backfill الدائم (run_kind='single_scene') بلا آلة حالة ثانية.

    idempotent: أصلٌ جاهز موجود ⇒ ``reused_existing_job=true`` بلا تشغيلة؛ عنصر حيّ بنفس
    المفتاح ⇒ يُعاد استعماله. غياب القاعدة/الجدول ⇒ 503 صريح (لا اختلاق نجاح).
    """
    _require_service_token(x_agent_token)
    await _require_field_tenant(field_id)
    tenant = _authenticated_tenant(req.tenant_id)  # P0-1: سياق مُصادَق فقط، لا تجاوز من الجسم

    # قاعدة T10: الهندسة المخزّنة عند غياب الجسم؛ مضلّع الجسم فقط إن احتوته (وإلّا 400).
    clip, revision = await _clip_on_stored_field(field_id, req)
    if clip is None:  # بلا قاعدة: المسار القديم كما هو
        try:
            import db_persist as _dbp_geo

            clip = await _dbp_geo.fetch_field_geometry(field_id, _REQ_TENANT.get())
        except Exception as e:  # noqa: BLE001 — تعذّر جلب الهندسة ⇒ 503 صادق
            raise HTTPException(503, "تعذّر جلب هندسة الحقل لقصّ المشهد") from e
    if clip is None or _bbox_from_geojson(clip) is None:
        raise HTTPException(400, "هندسة الحقل غير متاحة لاشتقاق bbox وقصّ المشهد")

    import db_persist as _dbp

    result = await _dbp.enqueue_single_scene_process(
        tenant_id=str(tenant) if tenant else None,
        field_id=field_id,
        acquisition_date=req.date,
        index_name=req.index.value,
        scene_id=req.scene_id,
        geometry_revision=revision,
        clip_polygon_geojson=clip,
        max_cloud_pct=req.max_cloud_pct,
        apply_cloud_mask=req.apply_cloud_mask,
    )
    if result is None:
        raise HTTPException(
            503,
            "تعذّرت جدولة معالجة التاريخ (تحقّق من ترحيل v144/v213 أو القاعدة)؛ لم تُجدوَل معالجة.",
        )
    if result.get("status") == "scan_unavailable":
        raise HTTPException(503, scan_policy.refusal(result["reason"]))
    if result.get("status") == "radiometry_unresolved":  # محجوبٌ دائماً — لا «مجدول»
        raise HTTPException(422, _radiometry_single_scene_detail(result))
    logger.info(
        "process_date field_id=%s date=%s index=%s status=%s run_id=%s reused=%s",
        field_id,
        req.date,
        req.index.value,
        result.get("status"),
        result.get("run_id"),
        result.get("reused_existing_job"),
    )
    return {
        "field_id": field_id,
        "date": req.date[:10],
        "index": req.index.value,
        "scene_id": req.scene_id,
        "run_id": result.get("run_id"),
        "item_id": result.get("item_id"),
        "status": result.get("status"),
        "reused_existing_job": result.get("reused_existing_job", False),
    }


@router.post("/v1/fields/{field_id}/geometry/versions")
async def create_field_geometry_version(
    field_id: str,
    geometry: dict,
    valid_from: str | None = Query(None),
    reason: str | None = Query("manual_snapshot"),
    x_agent_token: str = Header(None),
):
    """Persist a field geometry snapshot for reproducible historical analytics."""
    _require_service_token(x_agent_token)
    await _require_field_tenant(field_id)
    tenant_id = _REQ_TENANT.get()
    import db_persist

    version_id = await db_persist.insert_field_geometry_version(
        field_id=field_id,
        tenant_id=tenant_id,
        geometry=geometry,
        valid_from=valid_from,
        reason=reason,
    )
    return {
        "field_id": field_id,
        "tenant_id": tenant_id,
        "version_id": version_id,
        "persisted": bool(version_id),
    }


@router.post("/v1/fields/analytics/geoparquet/export")
async def export_field_analytics_geoparquet(
    req: GeoParquetExportRequest, x_agent_token: str = Header(None)
):
    """GeoParquet if pyarrow/shapely/geopandas are installed, else an honestly labelled NDJSON."""
    _require_service_token(x_agent_token)
    tenant_id = _authenticated_tenant(req.tenant_id)  # P0-1: سياق مُصادَق فقط
    import json as _json

    import db_persist

    try:
        rows = await db_persist.fetch_field_analytics_for_export(
            tenant_id=tenant_id,
            field_ids=req.field_ids,
            include_raster_assets=req.include_raster_assets,
        )
    except db_persist.AnalyticsExportUnavailable as e:
        raise HTTPException(503, "تعذّر قراءة الحقول للتصدير — أعد المحاولة لاحقاً") from e
    safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in req.output_name)
    out_dir = os.path.join(_upload_dir(), "exports", str(tenant_id or "unknown"))
    os.makedirs(out_dir, exist_ok=True)
    try:
        import geopandas as gpd  # type: ignore
        from shapely.geometry import shape  # type: ignore

        gdf = gpd.GeoDataFrame(
            [
                {k: v for k, v in row.items() if k != "geometry"}
                | {"geometry": shape(row["geometry"])}
                for row in rows
                if row.get("geometry")
            ],
            crs="EPSG:4326",
        )
        path = os.path.join(out_dir, f"{safe_name}.parquet")
        gdf.to_parquet(path, index=False)
        return {"format": "GeoParquet", "path": path, "rows": len(gdf), "crs": "EPSG:4326"}
    except Exception as e:  # noqa: BLE001
        path = os.path.join(out_dir, f"{safe_name}.ndjson")
        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(_json.dumps(row, ensure_ascii=False, default=str) + "\n")
        return {
            "format": "NDJSON",
            "path": path,
            "rows": len(rows),
            "geo_parquet_ready": False,
            "reason": type(e).__name__,
        }


@router.post("/v1/fields/{field_id}/process-cdse")
async def process_cdse(
    field_id: str,
    req: ProcessCdseRequest,
    background_tasks: BackgroundTasks,
    x_agent_token: str = Header(None),
):
    """يحسب مؤشّرات الحقل عبر CDSE (المزوّد الافتراضيّ الأقوى). خلفيّة، يُرجِع job_id.

    صدق: بلا اعتمادات CDSE (``CDSE_CLIENT_ID``/``SECRET`` أو ``CDSE_ENABLED=false``) ⇒
    ``available=false`` (200، لا خطأ) كي يسقط المنسّق إلى Element84 بصمت — لا توقّف ولا تلفيق.
    """
    _require_service_token(x_agent_token)
    await _require_field_tenant(field_id)  # T10: ملكيّة الحقل قبل أيّ معالجة باسمه
    import cdse_client
    import imagery_source_gate

    if not cdse_client.is_configured():
        return {
            "provider": "cdse",
            "available": False,
            "queued": False,
            "note_ar": "CDSE غير مُهيّأ (لا CDSE_CLIENT_ID/SECRET) — يسقط المنسّق إلى Element84.",
        }
    # satellite_cdse activation gate — the SINGLE authorization for running CDSE processing. When
    # enforced and the gate is not effectively enabled (disabled/degraded/revoked/evaluating, or
    # unreachable), refuse to queue CDSE work and report available=false so the orchestrator drops
    # to Element84 — identical contract to the unconfigured branch above. No side path to CDSE.
    gate_decision = None
    if imagery_source_gate.enforce_enabled():
        gate_decision = await imagery_source_gate.resolve_active_source()
        if not gate_decision.use_cdse:
            return {
                "provider": "cdse",
                "available": False,
                "queued": False,
                "gate": gate_decision.evidence(),
                "note_ar": "بوّابة satellite_cdse غير مُفعّلة لهذه البيئة — يسقط المنسّق إلى Element84.",
            }
    if not req.bbox or len(req.bbox) != 4:
        raise HTTPException(400, "bbox مطلوب [west,south,east,north] (EPSG:4326).")
    if not req.indicators:
        raise HTTPException(400, "indicators مطلوبة (مؤشّر واحد على الأقلّ).")
    # P3-AUTH: ربط المهمّة بمستأجِرها (تُفرَض على /v1/jobs/{id}[/result])؛ رأس≠جسم ⇒ 403.
    owner = raster_security_context.job_owner_tenant(req.tenant_id)
    # T10: الهندسة/المستأجر من سجلّ الحقل المخزّن لا من الجسم — تُقصّ الطبقات وتُنسَب لمالكها.
    req = await _cdse_request_on_stored_field(field_id, req, owner)
    if (admitted := await durable_cdse_admission(owner, field_id, req, gate_decision)) is not None:
        return admitted
    # DB-less development only. No durable receipt or recovery guarantee.
    job_id = f"cdse_{uuid.uuid4().hex[:12]}"
    _jobs.set(job_id, _cdse_job_record(job_id, owner, req, gate_decision))
    background_tasks.add_task(_run_cdse_processing, job_id, field_id, req)
    return {
        "provider": "cdse",
        "available": True,
        "queued": True,
        "job_id": job_id,
        "durable": False,
        "status": JobStatus.pending,
        "indicators": list(req.indicators),
        "note": "معالجة CDSE خلفيّة — استعلم /v1/jobs/{job_id} (cdse_results + cdse_failed).",
    }


@router.get("/v1/fields/{field_id}/indicator-grid")
async def field_indicator_grid(
    field_id: str,
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    grid: int = Query(32, ge=2, le=256),
):
    """شبكة المؤشّر لكلّ بكسل (per-pixel) لخريطة الموبايل.

    يجب وجود COG حقيقي مقصوص للحقل. عند غياب المنتج المرصود أو تعذّر قراءته
    يفشل المسار مغلقاً بـ424؛ لا تُنشأ شبكة تركيبية في أي مسار serving إنتاجي.
    """
    await _require_field_tenant(field_id)  # تفويض: ملكيّة الحقل (ذاكرة + جدول fields)

    # تطبيع اسم المؤشّر المعروض (salinity/NDVU aliases مقبولة للواجهة)
    out_index = _display_index(index)
    index = _normalize_index(index)

    layer = await _resolve_field_layer(field_id, index, date)
    if layer is not None:
        _, real = await read_resolved_grid(layer, field_id, out_index, date, grid, _grid_from_cog)
        if real is not None:
            return real

    raise HTTPException(
        424,
        detail={
            "code": "RASTER_INDICATOR_PRODUCT_UNAVAILABLE",
            "message": "لا توجد شبكة مؤشر حقيقية موثقة لهذا الحقل/التاريخ",
            "field_id": field_id,
            "index": out_index,
            "date": date,
            "real_data": False,
            "source": "raster-service",
        },
    )


@router.get("/v1/fields/{field_id}/indicator-observation-bundle")
async def field_indicator_observation_bundle(
    field_id: str,
    indices: str = Query("ndvi,evi,msavi,moisture,msi,ndwi,gndvi"),
    date: str = Query("latest"),
    grid: int = Query(16, ge=2, le=64),
    x_agent_token: str | None = Header(None),
):
    """Return multiple validated indicator observations in one tenant-scoped call.

    The bundle never fabricates products.  Every observation is read from a real COG.
    A mixed-scene bundle is reported explicitly so interpretation consumers can fail
    closed instead of combining observations from different acquisitions.
    """
    _require_service_token(x_agent_token)
    await _require_field_tenant(field_id)
    requested: list[str] = []
    for raw in indices.split(","):
        name = raw.strip().lower()
        if name and name not in requested:
            requested.append(name)
    if not requested:
        raise HTTPException(422, "at least one indicator is required")

    observations: dict[str, dict] = {}
    unavailable: dict[str, str] = {}
    scene_ids: set[str] = set()
    acquisition_dates: set[str] = set()
    # نَسَب الطبقة لمقارنة الحداثة الكاملة في الواجهة (sceneFreshness.ts): نجمع القيم
    # المتمايزة ونكشف المفرد **فقط عند عدم الالتباس** (قيمة واحدة) — لا نخترع حقلاً.
    field_revisions: set[int] = set()
    processing_versions: set[str] = set()
    for public_name in requested:
        internal = _normalize_index(public_name)
        layer = await _resolve_field_layer(field_id, internal, date)
        if layer is None:
            unavailable[public_name] = "product_unavailable"
            continue
        layer, result = await read_resolved_grid(
            layer, field_id, _display_index(public_name), date, grid, _grid_from_cog
        )
        if (product := eligible_observation_product(result)) is None:
            unavailable[public_name] = "product_quality_unavailable"
            continue
        observations[public_name] = result
        provenance = product.get("provenance") or {}
        scene_id = provenance.get("scene_id") or layer.get("scene_id")
        acquisition = (
            provenance.get("acquisition_datetime")
            or provenance.get("capture_datetime")
            or result.get("date")
        )
        if scene_id:
            scene_ids.add(str(scene_id))
        if acquisition:
            acquisition_dates.add(str(acquisition))
        field_revision = provenance.get("geometry_revision")
        if field_revision is None:
            field_revision = layer.get("geometry_revision")
        if field_revision is not None:
            field_revisions.add(int(field_revision))
        processing_version = provenance.get("processing_version")
        if processing_version:
            processing_versions.add(str(processing_version))

    mixed_scene = len(scene_ids) > 1 or len(acquisition_dates) > 1

    def _single(values: set) -> object | None:
        return next(iter(values)) if len(values) == 1 else None

    return {
        "field_id": field_id,
        "requested": requested,
        "observations": observations,
        "unavailable": unavailable,
        "complete": not unavailable,
        "bundle_consistency": not mixed_scene,
        "mixed_scene": mixed_scene,
        "scene_ids": sorted(scene_ids),
        "acquisition_dates": sorted(acquisition_dates),
        # نَسَب مفرد للواجهة عند اتّساق الحزمة (قيمة واحدة) — وإلّا null بصدق.
        "scene_id": _single(scene_ids),
        "field_revision": _single(field_revisions),
        "processing_version": _single(processing_versions),
        "source": "raster-service",
        "real_data": bool(observations),
        "estimated": False,
    }


@router.get("/v1/fields/{field_id}/pixel")
async def field_pixel_value(
    field_id: str,
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    v: str | None = Query(None),
):
    """قيمة المؤشّر عند نقطة واحدة داخل طبقة الحقل.

    لا يخترع قيماً: يجب وجود COG حقيقي للحقل/المؤشّر/التاريخ. يتحقق من ملكية
    الحقل، يرفض النقاط خارج حدود COG المقصوص، ويرجع value + metadata.
    """
    await _require_field_tenant(field_id, hide_existence=True)
    out_index = _display_index(index)
    index = _normalize_index(index)
    if index == "truecolor":
        raise HTTPException(422, "طبقة الألوان الطبيعية لا تعطي قيمة مؤشر عددية")
    layer = await _resolve_field_layer(field_id, index, date)
    if layer is None:
        raise HTTPException(404, "لا توجد طبقة مؤشر حقيقية لهذا الحقل/التاريخ")
    bounds = layer.get("bounds_4326")
    if bounds:
        minx, miny, maxx, maxy = [float(v) for v in bounds]
        if not (minx <= lon <= maxx and miny <= lat <= maxy):
            raise HTTPException(400, "النقطة خارج حدود الحقل/الطبقة")
    try:
        import rasterio  # noqa: F401 — توفّره شرط القراءة (503 صادق)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, "rasterio غير متوفر لقراءة قيمة البكسل") from e
    path = object_store.to_gdal_path(layer.get("cog_url") or layer.get("raster_url") or "")
    if not path:
        raise HTTPException(404, "مصدر COG غير موجود")
    try:
        value = await run_raster_io(_read_index_pixel, path, lon, lat)  # R9؛ None = nodata/مقنَّع
    except InvalidPixelSource as exc:
        raise HTTPException(422, str(exc)) from exc
    except IndexError as exc:
        raise HTTPException(400, "النقطة خارج حدود الحقل/الطبقة") from exc
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, "تعذّرت قراءة قيمة البكسل") from e
    acquired = layer.get("acquisition_date") or date
    base = {"field_id": field_id, "index": out_index, "date": acquired, "lat": lat, "lon": lon}
    if value is None:
        nodata = {"value": None, "valid": False, "reason": "nodata_or_masked"}
        return {**base, **nodata, "confidence": 0.0, "quality": "nodata"}
    quality = _pixel_quality(layer, float(value))
    return {
        **base,
        "value": float(value),
        "valid": True,
        "source": layer.get("source_format") or "raster",
        "confidence": quality["confidence"],
        "quality": quality["quality"],
        "quality_reason": quality["reason"],
        "cloud_pct": quality.get("cloud_pct"),
    }


@router.post("/v1/fields/{field_id}/prescription")
async def field_prescription(
    field_id: str, req: PrescriptionRequest, x_agent_token: str = Header(None)
):
    """وصفة مناطق الإدارة (VRT) من شبكة المؤشّر — سدّ Sprint 5b.

    يبني شبكة المؤشّر من COG حقيقي موثّق فقط، ثم يقسّمها بالكوانتايل إلى
    n_zones مناطق أداء، ويشتقّ معدّلاً
    موصى به لكلّ منطقة إن مُرّر base_rate. يُرجِع المناطق + إحصاء كلّ منطقة
    (pixel_count, pct, value_range) + متوسّط/تباين الحقل.

    يفشل مغلقاً عند غياب المنتج الحقيقي أو فشل بوابة الجودة. المعدّلات إرشاديّة
    وتمر لاحقاً عبر Decision-Service قبل أي أثر تشغيلي.
    """
    _require_service_token(x_agent_token)  # توكن خدمة إلزاميّ (مطابقة الشقيقات — منع كشف الحقول)
    await _require_field_tenant(field_id)  # T10: التوكن يُثبت الخدمة لا المستأجر
    import management_zones as mz

    layer = await _resolve_field_layer(field_id, req.index, req.date)
    if layer is None:
        raise HTTPException(
            424,
            detail={
                "code": "RASTER_INDICATOR_PRODUCT_UNAVAILABLE",
                "message": "لا يمكن إنشاء وصفة دون منتج مؤشر حقيقي",
                "field_id": field_id,
                "index": req.index,
                "date": req.date,
            },
        )
    layer, grid_resp = await read_resolved_grid(
        layer, field_id, req.index, req.date, req.grid, _grid_from_cog
    )
    if grid_resp is None:
        raise HTTPException(
            424,
            detail={
                "code": "RASTER_GRID_READ_FAILED",
                "message": "تعذرت قراءة شبكة المؤشر الحقيقية",
                "field_id": field_id,
                "index": req.index,
                "date": req.date,
            },
        )
    product = grid_resp.get("indicator_product") or {}
    if not (
        grid_resp.get("real_data") is True
        and product.get("source") == "raster-service"
        and product.get("estimated") is False
        and product.get("quality_gate_passed") is True
        and product.get("provenance")
    ):
        raise HTTPException(
            424,
            detail={
                "code": "RASTER_PRODUCT_NOT_DECISION_ELIGIBLE",
                "message": "منتج المؤشر لا يستوفي الحقيقة والجودة والنسب المطلوبة",
                "field_id": field_id,
                "index": req.index,
                "date": req.date,
            },
        )

    pres = mz.prescription_from_grid(
        grid_resp["grid"],
        n_zones=req.n_zones,
        base_rate=req.base_rate,
        strategy=req.strategy,
    )
    return {
        "field_id": field_id,
        "index": req.index,
        "date": grid_resp.get("date", req.date),
        "bbox": grid_resp.get("bbox"),
        "rows": grid_resp.get("rows"),
        "cols": grid_resp.get("cols"),
        "real_data": grid_resp.get("real_data", False),
        "source": grid_resp.get("source", "raster"),
        **pres,
    }


@router.post("/v1/fields/{field_id}/change")
async def field_change(field_id: str, req: FieldChangeRequest, x_agent_token: str = Header(None)):
    """كشف التغيّر المكاني (per-pixel 2D) للحقل بين تاريخين — أين تدهور/تحسّن.

    يبني شبكتي المؤشّر الحقيقيّتين (من COG المقصوص لكلّ تاريخ، نفس مسار
    indicator-grid) ويُمرّرهما لـdetect_change. صدق: إن لم تتوفّر شبكة حقيقيّة
    لأحد التاريخين (لا COG / لا rasterio) يُرجِع real_data=False بلا تغيّر مُفبرَك.
    وشبكتان غير متحاذيتين أو مرفوضتا الجودة ⇒ status=not_assessable (field_change_refusal).
    """
    _require_service_token(x_agent_token)  # توكن خدمة إلزاميّ (مطابقة الشقيقات — منع كشف الحقول)
    await _require_field_tenant(field_id)  # T10: التوكن يُثبت الخدمة لا المستأجر
    grid_a = await _real_field_grid(field_id, req.index, req.date_a, req.grid)
    grid_b = await _real_field_grid(field_id, req.index, req.date_b, req.grid)

    if grid_a is None or grid_b is None:
        missing = [d for d, g in ((req.date_a, grid_a), (req.date_b, grid_b)) if g is None]
        return {
            "field_id": field_id,
            "index": req.index,
            "date_a": req.date_a,
            "date_b": req.date_b,
            "real_data": False,
            "available": False,
            "missing_dates": missing,
            "note": "لا COG مقصوص للحقل لأحد التاريخين — شغّل /process أوّلاً "
            "(لا تغيّر مُفبرَك من بيانات غير متوفّرة)",
        }

    from layer_lookup import field_change_refusal  # S2-a/S2-b: عقد /v1/change/detect + الجودة

    refusal, identity = field_change_refusal(grid_a, grid_b, date_a=req.date_a, date_b=req.date_b)
    if refusal is not None:
        return {"field_id": field_id, "index": req.index, **refusal}

    import change_detection as cd

    result = cd.detect_change(
        grid_a["grid"],
        grid_b["grid"],
        index=req.index,
        slight_threshold=req.slight_threshold,
        severe_threshold=req.severe_threshold,
    )
    result.update(
        {
            "field_id": field_id,
            "date_a": grid_a.get("date", req.date_a),
            "date_b": grid_b.get("date", req.date_b),
            "bbox": grid_b.get("bbox") or grid_a.get("bbox"),
            "real_data": True,
            "available": result.get("status") == "assessed",
            # Preserve the change kernel's not_assessable status and reason_codes.
            "grid_identity": identity,
        }
    )
    return result


def _validated_ndvi_point(real: dict, field_id: str, day: str) -> dict | None:
    """Reject before selecting the newest N points or aggregating a trend."""
    product = eligible_observation_product(real)
    if (
        not product
        or product.get("source") != "raster-service"
        or product.get("estimated") is not False
        or real.get("synthetic", False) is not False
        or real.get("degraded", False) is not False
        or real.get("quality_gate_passed", True) is not True
        or not isinstance(product.get("provenance"), dict)
        or day > datetime.now(UTC).date().isoformat()
    ):
        return None
    for row in (real, product):
        if row.get("field_id") != field_id or row.get("index") != "ndvi":
            return None
        try:
            if utc_day(row.get("date")) != day:
                return None
        except (OverflowError, ValueError):
            return None
    scene = product["provenance"].get("scene_id")
    if not isinstance(scene, str) or not scene.strip():
        return None
    stats = real.get("stats")
    mean = stats.get("mean") if isinstance(stats, dict) else None
    if type(mean) not in (int, float) or not -1 <= mean <= 1:
        return None
    ratio = real.get("valid_pixel_ratio")
    if type(ratio) not in (int, float) or not 0 < ratio <= 1:
        return None
    if product.get("valid_pixel_ratio") != ratio:
        return None
    coverage, clouds = real.get("coverage_ratio"), real.get("cloud_pct")
    if coverage is not None and (type(coverage) not in (int, float) or not 0 < coverage <= 1):
        return None
    if clouds is not None and (type(clouds) not in (int, float) or not 0 <= clouds <= 100):
        return None
    return {**_timeseries_point(real, day), "datetime": day, "quality_gate_passed": True}


@router.post("/internal/v1/ndvi/current-batch")
async def current_ndvi_batch(
    request: ndvi_batch.CurrentFields, x_agent_token: str | None = Header(None)
):
    """Service-only, bounded current observations. Never return storage locations."""
    if os.getenv("RASTER_NDVI_BATCH_READ") != "1":
        raise HTTPException(404, "batch_read_disabled")
    raster_security_context.require_service_token(x_agent_token)
    tenant = _REQ_TENANT.get()
    try:
        tenant = str(uuid.UUID(tenant)) if tenant else None
    except (ValueError, TypeError, AttributeError):
        tenant = None
    if not tenant:
        raise HTTPException(403, "tenant_required")
    return await ndvi_batch.observe(
        request.field_ids, tenant, read_resolved_grid, _validated_ndvi_point
    )


@router.get("/v1/fields/{field_id}/timeseries")
async def field_timeseries(
    field_id: str,
    index: str = Query("ndvi"),
    dates: str = Query(
        "",
        description="تواريخ مفصولة بفواصل (YYYY-MM-DD). فارغ ⇒ أحدث تواريخ COG المتاحة حتى السقف؛ `window` يصف المقتطَع.",
    ),
    grid: int = Query(16, ge=2, le=64),
    common_mask: Annotated[bool, Query()] = False,
    min_common_coverage: Annotated[float, Query(ge=0, le=1)] = 0.5,
    since: Annotated[str, Query(description="discovered dates from YYYY-MM-DD on")] = "",
    latest: Annotated[int | None, Query(ge=1, le=rhp.TIMESERIES_MAX_DATES)] = None,
    before: Annotated[str, Query(description="discovered dates before YYYY-MM-DD")] = "",
    validated_ndvi: Annotated[bool, Query(description="Only traced NDVI passing pixel QA")] = False,
):
    """السلسلة الزمنيّة الحقيقيّة لمتوسّط المؤشّر للحقل عبر التواريخ المتاحة.

    لكلّ تاريخ يبني شبكة المؤشّر من COG الحقل المقصوص ويأخذ متوسّطها الحقيقي
    (real_data). يجمّعها شهريّاً ويحسب الاتّجاه/الشذوذ عبر time_series. صدق:
    لا COG ⇒ نقطة محذوفة (لا تُخترع قيمة)؛ لا نقاط حقيقيّة ⇒ available=False.

    أُزيل x_agent_token (كان مُعلَناً بلا فرض — مسار متصفّح). التفويض عبر ملكيّة الحقل.
    """
    import db_persist

    durable = validated_ndvi and bool(db_persist.DATABASE_URL)
    if durable:
        await raster_security_context.require_field_tenant(
            field_id,
            layers=_layers,
            field_layers=_field_layers,
            logger=logger,
            owner_lookup=db_persist.field_owner_tenant,
        )
    else:
        await _require_field_tenant(field_id)
    out_index = _display_index(index)
    index = _normalize_index(index)
    if validated_ndvi and index != "ndvi":
        raise HTTPException(422, detail="validated_ndvi requires index=ndvi")
    # فريدة ومحدودة العدد (كلّ تاريخ قراءة شبكة COG) — تجاوز السقف 422 قبل أيّ قراءة.
    dates_list, window = requested_dates(dates), None
    if not dates_list:
        # كلّ تواريخ الطبقات الحقيقيّة المتاحة للحقل+المؤشّر. نبدأ بالذاكرة، ثم
        # نقرأ raster_assets عند إعادة التشغيل/worker آخر؛ وإلّا يصبح الـtimeline
        # فارغاً رغم وجود COGs مخزّنة. لا نُنشئ نقاطاً، فقط نكتشف التواريخ.
        seen: set[str] = set()
        for lid in () if durable else _field_layers.get(field_id, []):
            lyr = _layers.get(lid)
            if not layer_serves_timeseries(lyr, index, _REQ_TENANT.get()):
                continue
            d = utc_day(lyr.get("acquisition_date"))
            if d:
                seen.add(d)
        # A cached historical day does not exhaust the durable date index: a
        # different worker can publish a later acquisition between two requests.
        if not seen or index == "ndvi":
            try:
                seen.update(
                    await db_persist.list_asset_dates(
                        field_id, index, tenant_id=_REQ_TENANT.get(), required=durable
                    )
                )
            except Exception as e:  # noqa: BLE001 — لا نكسر السلسلة الزمنية عند غياب DB
                if durable:
                    # "No imagery" would advise a backfill for a store that did not answer.
                    raise HTTPException(503, "raster_lookup_failed") from e
                logger.warning("raster_assets dates rehydrate skipped (%s): %s", field_id, e)
        dates_list, window = rhp.discovered_window(seen, since, before)

    rejected = 0

    async def _point(date: str):  # S4-a asset identity + RS-4 quality
        nonlocal rejected
        demand = {"required": True} if validated_ndvi else {}
        try:
            real = await _real_field_grid(field_id, index, date, grid, **demand)
        except (ConnectionError, layer_lookup.CogReadFailure) as e:
            if not validated_ndvi:
                raise
            # Skipping this day would present an older one as the current observation.
            unread = isinstance(e, layer_lookup.CogReadFailure)
            raise HTTPException(
                503, ndvi_batch.UNREADABLE if unread else "raster_lookup_failed"
            ) from e
        if real is None:
            if validated_ndvi and not dates:
                rejected += 1  # The archive holds this day; its image holds no measurement.
            return None
        if not validated_ndvi:
            return _timeseries_point(real, date)
        point = _validated_ndvi_point(real, field_id, date)
        if point is None:
            rejected += 1
        return point

    points = await rhp.latest_points(dates_list, _point, latest)
    if not points:
        archived = window["archived_dates"] if window else 0
        response = rhp.no_series(field_id, out_index, dates_list, archived)
        if rejected:
            response.update(
                reason="NO_VALIDATED_NDVI_ASSET",
                note="لم يجتز أي رصد متاح شروط الجودة ونسب المشهد",
            )
        return response

    import time_series as ts

    analysis = ts.build_time_series(points, value_key="mean")
    if common_mask:  # trend over pixels valid in every scene (time_series.COMMON_MASK_RULE)
        analysis = await _common_mask_analysis(field_id, points, analysis, min_common_coverage)
    return {
        "field_id": field_id,
        "index": out_index,
        "available": True,
        "real_data": True,
        "points": points,
        **analysis,
        # Discovered dates only: which slice of the archive the points and the trend cover.
        **({"window": window} if window is not None else {}),
    }


@router.get("/v1/fields/{field_id}/tiles/{z}/{x}/{y}.png")
async def field_tile(
    field_id: str,
    z: int,
    x: int,
    y: int,
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    v: str | None = Query(None),
):
    """بلاطة slippy-map (XYZ) مصيَّرة فعليّاً من COG المؤشّر المقصوص للحقل.

    يجد أحدث COG للحقل+المؤشّر (نفس بحث الشبكة؛ salinity→ndsi)، يحسب حدود
    البلاطة في EPSG:3857، يعيد إسقاط COG (UTM غالباً) إلى 256×256 لتلك البقعة،
    يلوّنها بتدرّج المؤشّر، ويُرجِع PNG. البكسلات خارج الحقل/NaN → شفّافة.

    صدق + لا 500: عند غياب COG/rasterio/تقاطع البيانات → بلاطة شفّافة (الخريطة
    لا تُظهر شيئاً فوق الحقل) بدل خطأ خادم.
    """
    validate_xyz(z, x, y)  # 422 قبل التفويض/الذاكرة المؤقّتة/التصيير
    await _require_field_tenant(field_id)  # تفويض: ملكيّة الحقل (DB مصدر الحقيقة + ذاكرة)
    index = _normalize_index(index)
    _obs_inc("tile_requests_total", index)
    tenant = _REQ_TENANT.get()
    layer = await _resolve_field_layer(field_id, index, date)
    if layer is not None and layer.get("cog_url"):
        try:
            import tile_render

            cog_path = object_store.to_gdal_path(layer["cog_url"])
            # A few ``stat`` calls, off the loop but not in the raster I/O queue: a cached
            # tile must not wait for slow COG reads.
            resolved_date, version, cacheable = await to_thread.run_sync(
                tile_asset_revision, layer, cog_path, date, v
            )
            key = _tile_cache_key(field_id, index, resolved_date, z, x, y, tenant, v=version)
            cache_path = key if cacheable else None  # remote, unrevisioned ⇒ no cache
            headers = {**TENANT_PRIVATE_IMAGE_HEADERS, "X-Sahool-Tile-Date": resolved_date}
            headers["X-Sahool-Tile-Version"], no_cache = tile_response_version(
                layer, index, date, v, version, cache_path
            )
            if no_cache:
                headers["Cache-Control"] = "private, no-cache"
            cached_png = _read_tile_cache(cache_path) if cache_path else None
            if cached_png:
                _obs_inc("tile_cache_hits_total", index)
                return Response(
                    content=cached_png,
                    media_type="image/png",
                    headers={**headers, "X-Sahool-Tile-Cache": "hit"},
                )
            internal = _normalize_index(index)
            # R9: تصيير COG (ربما بعيد) خارج حلقة الأحداث — بلاطة بطيئة لا تُجمّد الخدمة.
            png = await run_raster_io(tile_render.render_tile_png, cog_path, z, x, y, internal)
            if png:
                _obs_inc("tile_cache_misses_total", index)
                if cache_path:
                    _write_tile_cache(cache_path, png)
                return Response(
                    content=png,
                    media_type="image/png",
                    headers={**headers, "X-Sahool-Tile-Cache": "miss"},
                )
        except Exception as e:  # noqa: BLE001 — لا نُفشل الخريطة، نخدم شفّافاً
            _obs_inc("tile_render_errors_total", index)
            logger.warning("field_tile render skipped (%s): %s", field_id, e)
    # لا COG/بيانات/rasterio → بلاطة شفّافة (لا 500)
    _obs_inc("tile_transparent_total", index)
    return Response(
        content=_TRANSPARENT_PNG,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store, max-age=0",
            "X-Sahool-Tile-Cache": "transparent",
            "X-Sahool-Tile-Date": date,
        },
    )


@router.get("/v1/fields/{field_id}/available-dates")
async def field_available_dates(
    field_id: str,
    index: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    include_provider: bool = Query(
        False,
        description="ادمج تواريخ التقاط المزوّد (STAC) للنافذة — غير المعالَج يظهر has_cog=false",
    ),
    months: int = Query(24, ge=1, le=24),
):
    """Return tenant-scoped acquisition dates with persisted COG status for MapHub."""
    await _require_field_tenant(field_id, hide_existence=True)
    wanted = [_normalize_index(index)] if index else []
    by_date, _add = create_date_accumulator(
        display_index=_display_index,
        high_quality_clear_pct=NDVI_HIGH_QUALITY_CLEAR_PCT,
        min_clear_pct=NDVI_PULL_MIN_CLEAR_PCT,
    )

    for lid in _field_layers.get(field_id, []):
        lyr = _layers.get(lid)
        if not lyr or lyr.get("field_id", field_id) != field_id:
            continue
        idx = lyr.get("index")
        if not layer_serves_timeseries(lyr, idx, _REQ_TENANT.get()):
            continue
        if wanted and _normalize_index(idx) not in wanted:
            continue
        _add(
            lyr.get("acquisition_date"),
            idx=idx,
            has_cog=True,
            cloud_pct=lyr.get("cloud_pct"),
            scene_id=lyr.get("scene_id")
            or (
                lyr["provenance"].get("scene_id")
                if isinstance(lyr.get("provenance"), dict)
                else None
            ),
        )

    try:
        import db_persist

        rows = await db_persist.list_available_asset_dates(
            field_id,
            tenant_id=_REQ_TENANT.get(),
            indices=wanted or None,
            limit=limit,
        )
        for row in rows:
            _add(
                row.get("date"),
                idx=row.get("index_name"),
                has_cog=row.get("has_cog", True),
                cloud_pct=row.get("cloud_pct"),
                aoi_cloud_pct=row.get("aoi_cloud_pct"),
                scene_id=row.get("scene_id"),
                acquisition_datetime=row.get("acquisition_datetime"),
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("available dates DB lookup skipped (%s): %s", field_id, e)

    # TIMELINE-PROVIDER-DATES: محور الزمن الحقيقيّ هو تواريخ التقاط المزوّد لا ما
    # عولج فقط — الشريط التاريخيّ يعرض كلّ مشاهد الكتالوج للنافذة، والجاهز منها
    # (COG موجود أعلاه) يحمل صورته بينما الباقي «ينتظر COG». فشل الكتالوج لا يُفشل
    # الردّ: تبقى التواريخ المعالَجة وتُعلَن العلّة في provider_dates_error (لا اختلاق).
    provider_error: str | None = None
    if include_provider:
        try:
            import datetime as _dt

            import db_persist

            geometry = await db_persist.fetch_field_geometry(field_id, _REQ_TENANT.get())
            bbox = _bbox_from_geojson(geometry) if geometry else None
            if bbox is None:
                provider_error = "field_geometry_unavailable"
            else:
                # _month_windows يقارن cursor (datetime بـUTC) بـend، فيجب أن يكونا
                # datetime بمنطقة زمنيّة — تمرير date خام يرفع
                # "can't compare datetime.datetime to datetime.date" ويُسقِط دمج المزوّد.
                end = _dt.datetime.now(_dt.UTC)
                start = end - _dt.timedelta(days=months * 31)
                for w_start, w_end in _month_windows(start, end):
                    search = await _stac_search(
                        bbox,
                        w_start.strftime("%Y-%m-%dT00:00:00Z"),
                        w_end.strftime("%Y-%m-%dT23:59:59Z"),
                        100,
                        limit=100,
                    )
                    for item in search.get("items", []):
                        _add(
                            item.get("datetime"),  # يومه بـUTC في المُجمِّع، لا أوّل 10 محارف
                            has_cog=False,
                            cloud_pct=item.get("cloud_cover_pct"),
                            scene_id=item.get("item_id"),
                            acquisition_datetime=item.get("datetime"),
                        )
        except Exception as e:  # noqa: BLE001 — الكتالوج best-effort للشريط، المعالَج يبقى
            provider_error = str(e)[:200]
            logger.warning("provider dates merge skipped (%s): %s", field_id, e)

    cutoff = timeline_cutoff(months, datetime.now(UTC)) if include_provider else None
    dates = select_available_dates(by_date, cutoff=cutoff, limit=limit)
    out = {"field_id": field_id, "dates": dates, "provider_included": include_provider}
    if provider_error:
        out["provider_dates_error"] = provider_error
    return out


@router.get("/v1/fields/{field_id}/terrain")
async def field_terrain(
    field_id: str,
    bbox: str | None = Query(None, description="minLon,minLat,maxLon,maxLat (EPSG:4326)"),
):
    """إحصاءات تضاريس الحقل (ارتفاع + انحدار/اتّجاه + حصاد المياه) من DEM حقيقيّ.

    الأساس الصادق لعرض التضاريس (سدّ فجوة TERRAIN): يقصّ نموذج الارتفاع المُهيّأ عبر
    ``FIELD_DEM_PATH`` على مربّع إحاطة الحقل ويحسب الإحصاءات عبر Horn. لا تلفيق:
    غياب DEM أو bbox ⇒ مظروف ``computed=false`` صريح بمصدره. تصيير 3D terrain-RGB
    يبقى TODO موثّقاً حتّى تُنتَج بلاطات DEM.
    """
    await _require_field_tenant(field_id, hide_existence=True)
    parsed_bbox: list[float] | None = None
    if bbox:
        try:
            parts = [float(x) for x in bbox.split(",")]
            if len(parts) == 4:
                parsed_bbox = parts
        except (TypeError, ValueError):
            parsed_bbox = None

    import terrain_analysis as ta

    # يعمل من ``field_id`` وحده: عند غياب bbox صريح نشتقّ المضلّع الفعليّ من قاعدة الحقول
    # (RLS-safe) ونقصّ **داخل حدّ الحقل** لا مستطيل bbox. تعذّر الجلب ⇒ يبقى المسار الصادق
    # ``computed=false`` (field-bbox-unavailable) — لا تلفيق.
    poly: list | None = None
    if parsed_bbox is None:
        try:
            import db_persist

            geom = await db_persist.fetch_field_geometry(field_id, _REQ_TENANT.get())
            parsed_bbox, poly = ta.field_terrain_extent(geom)
        except Exception as e:  # noqa: BLE001 — اشتقاق اختياريّ؛ فشله ⇒ computed=false صريح.
            logger.warning("terrain geometry derive skipped (%s): %s", field_id, e)

    # سجل مصادر متعدّد الدقّة (TERRAIN، قرار المالك): resolver يختار أعلى مصدر صالح يغطّي
    # الحقل (5م→10م→30م). لا مصدر مُزوَّد ⇒ dem_path=None ⇒ يبقى المسار fail-closed صادق،
    # لكن نُلحِق سياسة الدقّة + سبب الحجب كي يرى المستهلِك القدرة والحالة (OPERATOR_BLOCKED).
    import terrain_source_registry as tsr

    sources = tsr.load_terrain_sources()
    resolved = tsr.resolve_terrain_source(
        sources, field_bbox=parsed_bbox, tenant_id=_REQ_TENANT.get()
    )
    dem_path = resolved.get("dem_path")
    pixel_size = float(resolved.get("native_resolution_m") or 30.0)
    result = await run_raster_io(
        ta.compute_field_terrain, dem_path, parsed_bbox, pixel_size_m=pixel_size, poly=poly
    )  # R9: قراءة DEM خارج حلقة الأحداث
    if result.get("computed") and (result.get("slope_deg") or {}).get("mean") is not None:
        result["water_harvesting"] = ta.classify_water_harvesting(result["slope_deg"]["mean"])
        # ربط الانحدار بقرارات زراعيّة (خطر تعرية/سيولة/إجراءات) — إرشاديّ، بلا تلفيق.
        agronomy = ta.interpret_terrain_for_agronomy(result)
        if agronomy:
            result["agronomy"] = agronomy
    # نَسَب المصدر (lineage) — لا يظنّ المستهلِك أنّ 30م هي 5م: الدقّة الأصلية/الفعّالة صريحة.
    if resolved.get("lineage"):
        result["terrain_source"] = resolved["lineage"]
    else:
        result["terrain_source"] = None
        result.setdefault("reason", resolved.get("reason"))
    result["resolution_policy"] = tsr.resolution_policy(sources)
    result["field_id"] = field_id
    return result


@router.get("/v1/fields/{field_id}/tilejson")
async def field_tilejson(
    field_id: str,
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    v: str | None = Query(None),
):
    """TileJSON 2.2.0 للحقل — يستهلكه Leaflet/MapLibre مباشرة.

    tiles[] يشير إلى مسار التصيير الذاتي (يعمل بلا TiTiler). bounds من حدود
    COG بـ4326. إن ضُبط TITILER_URL ووُجد cog_url نعرض رابط TiTiler إضافيّاً
    (اختياري)، لكنّ البلاطات الذاتيّة تعمل دائماً.
    """
    await _require_field_tenant(
        field_id, hide_existence=True
    )  # لا نكشف وجود حقل tenant آخر عبر tilejson
    out_index = _display_index(index)
    index = _normalize_index(index)
    _obs_inc("tilejson_requests_total", index)
    layer = await _resolve_field_layer(field_id, index, date)
    resolved_date, resolved_version = await to_thread.run_sync(
        tilejson_asset_version, layer, date, v
    )
    bounds = None
    # A missing local asset can still have bounds in the in-memory layer registry.
    if resolved_version and layer is not None and layer.get("bounds_4326"):
        b = layer["bounds_4326"]
        if b and len(b) == 4 and any(v != 0.0 for v in b):
            bounds = [round(float(v), 6) for v in b]
    # صدق: غياب COG ⇒ لا حدود حقيقيّة. لا نختلق حدوداً ضيّقة (الجوف) كأنّها بيانات
    # الحقل — نعلن available=False ونعطي حدوداً عالميّة محايدة (لا تُقفِز الخريطة لمكان
    # خاطئ)، فيستطيع المستهلِك (FieldIndicatorMap) أن يميّز "لا طبقة" من بيانات فعليّة.
    has_data = bounds is not None
    _obs_inc("tilejson_available_total" if has_data else "tilejson_unavailable_total", index)
    if bounds is None:
        bounds = [-180.0, -85.0, 180.0, 85.0]

    center = [
        round((bounds[0] + bounds[2]) / 2.0, 6),
        round((bounds[1] + bounds[3]) / 2.0, 6),
        14,
    ]
    # TileJSON is fetched by JS, but the returned tiles are loaded later as <img>
    # requests and cannot rely on axios headers. Propagate the tenant hint from the
    # already-validated request into the tile URL so restart/DB rehydration keeps
    # working for MapLibre/Leaflet consumers.
    from urllib.parse import urlencode

    qs_params: dict[str, str] = {
        "index": out_index,
        "date": resolved_date,
        "resolved_date": resolved_date,
    }
    req_tenant = _REQ_TENANT.get()
    if req_tenant:
        qs_params["tid"] = req_tenant
    if resolved_version:
        qs_params["v"] = resolved_version
    qs = urlencode(qs_params)
    self_tiles = f"/v1/fields/{field_id}/tiles/{{z}}/{{x}}/{{y}}.png?{qs}"

    tj = {
        "tilejson": "2.2.0",
        "name": f"field-{field_id}-{out_index}",
        "description": "بلاطات مؤشّر مصيَّرة ذاتيّاً من COG الحقل المقصوص",
        "scheme": "xyz",
        "tiles": [self_tiles],
        "minzoom": 8,
        "maxzoom": 20,
        "bounds": bounds,
        "center": center,
        "source": "self-rendered",
        "available": has_data,
        "resolved_date": resolved_date,
        "cache_version": resolved_version,
        "legend": __import__("tile_render").index_legend(index),
        "reason": None if has_data else "no_field_cog_or_scene_available",
        "user_message": None
        if has_data
        else "لا توجد صورة مؤشر حقيقية متاحة لهذا الحقل والتاريخ. شغّل السحب التاريخي أو اختر تاريخاً آخر.",
        "recommended_action": None
        if has_data
        else "POST /v1/fields/{field_id}/imagery/backfill ثم أعد طلب TileJSON",
        "note": (
            None
            if has_data
            else "لا COG مقصوص للحقل — شغّل /process أو backfill أوّلاً (الحدود عالميّة محايدة لا بيانات حقل)"
        ),
    }
    # `titiler_tiles` **اسمُ توافقٍ لا رابطٌ مباشرٌ إلى TiTiler**: يحمل نفسَ مسار بلاطات
    # الحقل المُصادَق عليه أعلاه. ولا يُعاد `cog_url` إلى العميل — لا مضيفُ TiTiler الخاصّ
    # ولا مصدرُ COG يصير رابطاً في المتصفّح. و`_public_cog_url` هنا **شرطُ توفّرٍ** فقط:
    # لا يُعلَن القالبُ إلّا لمصدرٍ يستطيع النقلُ جلبَه فعلاً.
    cog_url = _public_cog_url(layer.get("cog_url") if layer else None)
    if TITILER_URL and cog_url:
        tj["titiler_tiles"] = list(tj["tiles"])
    return tj
