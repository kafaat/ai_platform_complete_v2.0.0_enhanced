"""routers/observability.py — فحوص الصحّة والمقاييس والمعلومات (Observability)
======================================================================
شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المسارات/المنطق مطابقة.
التبعيّات المشتركة تُستورد من الوحدات المفككة مباشرة؛ يمنع الحارس رجوع الراوترات إلى ``main``.
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx
import object_store
import stac_search as stac_search_helpers
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from layer_lookup import (
    CogReadFailure,
    grid_from_cog,
    resolve_field_layer,
    rvi_from_sar_cog,
)
from raster_field_runtime import checked_answer, run_raster_io, store_must_answer
from raster_runtime_state import FIELD_LAYERS, JOBS, LAYERS
from raster_security_context import REQ_TENANT, require_service_token
from raster_settings import AGENT_TOKEN, EARTH_SEARCH_URL, UPLOAD_DIR
from router_registry import require_all_routers_loaded
from tile_observability import TILE_OBS, TILE_OBS_BY_INDEX

from shared.dependency_readiness import database_ready, writable_directory_ready

logger = logging.getLogger("raster-service")

router = APIRouter()


@router.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "raster-service"}


@router.get("/metrics")
async def metrics():
    """مقاييس خطّ المعالجة الجغرافي (Prometheus format) — سدّ فجوة
    observability. يعرّض حالة المهامّ ليلتقطها Prometheus (لا black-box).

    تنسيق exposition نصّي بسيط — لا تبعيّة ثقيلة. يربطه prometheus.yml.
    """
    from collections import Counter

    by_status = Counter(j.get("status") for j in JOBS.values())

    # حوّل enum/قيمة لنصّ
    def _s(k):
        return getattr(k, "value", str(k))

    lines = [
        "# HELP sahool_raster_jobs_total إجمالي مهامّ المعالجة حسب الحالة",
        "# TYPE sahool_raster_jobs_total gauge",
    ]
    for status, count in by_status.items():
        lines.append(f'sahool_raster_jobs_total{{status="{_s(status)}"}} {count}')
    lines += [
        "# HELP sahool_raster_layers_total الطبقات المُنتَجة المتاحة",
        "# TYPE sahool_raster_layers_total gauge",
        f"sahool_raster_layers_total {len(LAYERS)}",
        "# HELP sahool_raster_jobs_active المهامّ قيد المعالجة الآن",
        "# TYPE sahool_raster_jobs_active gauge",
        f"sahool_raster_jobs_active "
        f"{sum(1 for j in JOBS.values() if _s(j.get('status')) == 'processing')}",
    ]
    # صحّة عميل STAC (مرونة قلب النظام)
    h = stac_search_helpers.stac_health()
    lines += [
        "# HELP sahool_stac_requests_total إجمالي طلبات STAC",
        "# TYPE sahool_stac_requests_total counter",
        f"sahool_stac_requests_total {h['requests']}",
        "# HELP sahool_stac_cache_hit_rate نسبة إصابة cache (0-1)",
        "# TYPE sahool_stac_cache_hit_rate gauge",
        f"sahool_stac_cache_hit_rate {h['cache_hit_rate']}",
        "# HELP sahool_stac_failures_total فشل STAC التامّ (لا cache)",
        "# TYPE sahool_stac_failures_total counter",
        f"sahool_stac_failures_total {h['failures']}",
        "# HELP sahool_stac_stale_served_total نتائج cache منتهية قُدّمت (انقطاع)",
        "# TYPE sahool_stac_stale_served_total counter",
        f"sahool_stac_stale_served_total {h['stale_served']}",
        "# HELP sahool_stac_fallback_served_total نتائج من المصدر الاحتياطي (PC)",
        "# TYPE sahool_stac_fallback_served_total counter",
        f"sahool_stac_fallback_served_total {h.get('fallback_served', 0)}",
    ]
    lines += [
        "# HELP sahool_raster_tilejson_requests_total TileJSON requests reaching raster-service",
        "# TYPE sahool_raster_tilejson_requests_total counter",
        f"sahool_raster_tilejson_requests_total {TILE_OBS['tilejson_requests_total']}",
        "# HELP sahool_raster_tilejson_unavailable_total TileJSON responses with available=false",
        "# TYPE sahool_raster_tilejson_unavailable_total counter",
        f"sahool_raster_tilejson_unavailable_total {TILE_OBS['tilejson_unavailable_total']}",
        "# HELP sahool_raster_tile_requests_total Field tile image requests",
        "# TYPE sahool_raster_tile_requests_total counter",
        f"sahool_raster_tile_requests_total {TILE_OBS['tile_requests_total']}",
        "# HELP sahool_raster_tile_cache_hits_total Persistent tile cache hits",
        "# TYPE sahool_raster_tile_cache_hits_total counter",
        f"sahool_raster_tile_cache_hits_total {TILE_OBS['tile_cache_hits_total']}",
        "# HELP sahool_raster_tile_cache_misses_total Persistent tile cache misses",
        "# TYPE sahool_raster_tile_cache_misses_total counter",
        f"sahool_raster_tile_cache_misses_total {TILE_OBS['tile_cache_misses_total']}",
        "# HELP sahool_raster_tile_transparent_total Transparent tiles returned because no raster data was available",
        "# TYPE sahool_raster_tile_transparent_total counter",
        f"sahool_raster_tile_transparent_total {TILE_OBS['tile_transparent_total']}",
        "# HELP sahool_raster_tile_render_errors_total Tile rendering errors hidden behind transparent fallback",
        "# TYPE sahool_raster_tile_render_errors_total counter",
        f"sahool_raster_tile_render_errors_total {TILE_OBS['tile_render_errors_total']}",
    ]
    try:
        import raster_batch_observability as _batch_obs

        for key, value in sorted(_batch_obs.snapshot().items()):
            lines.append(f"sahool_raster_batch_{key} {int(value)}")
        lines += [
            "# HELP sahool_raster_batch_single_open_certified Whether multi-indicator processing uses one dataset open",
            "# TYPE sahool_raster_batch_single_open_certified gauge",
            "sahool_raster_batch_single_open_certified 1",
        ]
    except Exception:  # noqa: BLE001 — سطور metrics اختياريّة لا تكسر نقطة المراقبة
        pass

    # جودة البيانات الوصفيّة للمشاهد (SILENT-EXCEPTION-HANDLERS-11-01): قبول
    # `missing` قرار **مؤقّت مشروط بقياس نسبته**؛ فبلا تعريضه هنا يستحيل القياس
    # وتتحوّل السياسة المؤقّتة إلى دائمة صامتاً.
    try:
        import cdse_client as _cdse_obs

        for key, value in sorted(_cdse_obs.metadata_obs_snapshot().items()):
            lines += [
                f"# HELP sahool_raster_{key} CDSE scene metadata quality outcome",
                f"# TYPE sahool_raster_{key} counter",
                f"sahool_raster_{key} {int(value)}",
            ]
    except Exception as exc:  # noqa: BLE001 — سطور metrics اختياريّة لا تكسر المراقبة
        logger.debug("تعذّر عرض عدّادات جودة CDSE: %s", type(exc).__name__)

    for idx, counters in sorted(TILE_OBS_BY_INDEX.items()):
        safe_idx = idx.replace('"', "_")
        for key, value in sorted(counters.items()):
            metric = "sahool_raster_" + key
            lines.append(f'{metric}{{index="{safe_idx}"}} {int(value)}')

    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


@router.get("/v1/tiles/observability")
async def tile_observability():
    """تشخيص سريع للبلاطات للواجهة/الدعم: يوضح إن كانت المشكلة عدم بيانات،
    cache، أو أخطاء تصيير، دون كشف مسارات COG الداخلية."""
    return {
        "status": "ok",
        "counters": dict(TILE_OBS),
        "by_index": {k: dict(v) for k, v in TILE_OBS_BY_INDEX.items()},
        "cache_enabled": os.getenv("TILE_CACHE_ENABLED", "true").lower() == "true",
        "message": "راقب tilejson_unavailable_total و tile_transparent_total عند عدم ظهور طبقة المؤشر",
    }


def _terrain_soil_readiness() -> dict:
    """حالة تفصيليّة لطبقات التضاريس/التربة (غير حاجبة لـready) — شفافيّة تشغيليّة.

    DEM/SoilGrids اختياريّان (fail-closed بلا تلفيق)، فلا يجعلان الخدمة degraded؛ لكن
    نكشف قابليّتهما للخدمة كي لا تبدو الخدمة «جاهزة» بينما الطبقات معطّلة صامتاً."""
    dem = os.getenv("FIELD_DEM_PATH") or None
    dem_readable = bool(dem and os.path.isfile(dem))
    try:
        import terrain_source_registry as _tsr

        registry_readable = _tsr.registry_readable()
    except Exception:  # noqa: BLE001
        registry_readable = False
    try:
        import soil_render as _soil

        readable_layers = _soil.readable_layer_count()
        soil_declared = _soil.is_source_configured()
    except Exception:  # noqa: BLE001
        readable_layers, soil_declared = 0, False
    return {
        "terrain": {
            "enabled": dem_readable,
            "dem_path_set": bool(dem),
            "dem_readable": dem_readable,
            # I2: سجلّ المصادر جزءٌ من الصورة؛ غيابه عيبُ بناءٍ يُكشَف لا يُخفى.
            "source_registry_readable": registry_readable,
        },
        "soilgrids": {
            "enabled": readable_layers > 0,
            "source_declared": soil_declared,
            "readable_layers": readable_layers,
        },
    }


@router.get("/readyz", dependencies=[Depends(require_all_routers_loaded)])
async def readyz():
    """Require the catalog, a writable work directory and the durable asset schema.

    This probe does not certify an image-processing run or S3 upload permissions.
    Terrain/soil remain informational because they are optional capabilities.
    """
    import cdse_recovery

    detail = _terrain_soil_readiness()
    database, storage = await asyncio.gather(
        database_ready(
            os.getenv("DATABASE_URL", ""),
            table="raster_assets",
            columns="tenant_id, field_id, cog_uri, asset_status",
            owner_lookup=True,
        ),
        asyncio.to_thread(writable_directory_ready, UPLOAD_DIR),
    )
    catalog = False
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{EARTH_SEARCH_URL}/")
            body = r.json()
            catalog = (
                r.status_code == 200
                and isinstance(body, dict)
                and body.get("type") == "Catalog"
                and bool(body.get("stac_version"))
            )
    except (httpx.HTTPError, ValueError):
        pass
    dependencies = {"database": database, "work_directory": storage, "earth_search": catalog}
    ready = all(dependencies.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "ready": ready,
            "earth_search": "reachable" if catalog else "unavailable",
            "dependencies": dependencies,
            # W1-11: reported, not gated (publication does not depend on it).
            "observation_sweep": _observation_sweep_state(),
            "cdse_recovery": cdse_recovery.readiness(),
            **detail,
        },
    )


def _observation_sweep_state() -> dict:
    try:
        import observation_sweep

        return observation_sweep.state()
    except Exception as exc:  # noqa: BLE001 — a readiness report never fails on this
        return {"error": type(exc).__name__}


@router.get("/v1/tile-cache/stats")
async def tile_cache_stats(x_agent_token: str = Header(None)):
    require_service_token(x_agent_token, AGENT_TOKEN)
    root = os.path.join(UPLOAD_DIR, "tile_cache")
    count = 0
    size = 0
    skipped = 0
    for base, _dirs, files in os.walk(root) if os.path.exists(root) else []:
        for fn in files:
            if fn.endswith(".png"):
                count += 1
                try:
                    size += os.path.getsize(os.path.join(base, fn))
                except OSError as exc:
                    # SILENT-EXCEPTION-HANDLERS-11-01: السباق مشروع (ملفّ حُذِف بين
                    # os.walk وgetsize) ولا يجوز أن يُسقِط نقطة مراقبة بـ500. لكنّ
                    # `count` كان يزيد بينما `size` لا — فيُبلَّغ N بلاطة بحجم **ناقص
                    # بلا أيّ إشارة**. في نقطة *مراقبة* تحديداً، رقم خاطئ صامت أسوأ
                    # عطلٍ ممكن. السلوك يبقى (لا رفع، لا 500)، ويُنشَر العدّاد.
                    skipped += 1
                    logger.debug(
                        "تعذّر قياس حجم بلاطة (سباق حذف متوقَّع): %s — %s",
                        os.path.join(base, fn),
                        type(exc).__name__,
                    )
    return {
        "enabled": os.getenv("TILE_CACHE_ENABLED", "true").lower() == "true",
        "tiles": count,
        "bytes": size,
        # يُميّز «صفر بايت لأنّ المخزن فارغ» عن «صفر بايت لأنّ كلّ قياس فشل».
        "skipped": skipped,
    }


@router.get("/v1/info/{layer_id}")
async def raster_info(layer_id: str, x_agent_token: str = Header(None)):
    """معلومات طبقة راستر معالَجة."""
    require_service_token(x_agent_token, AGENT_TOKEN)
    layer = LAYERS.get(layer_id)
    if not layer:
        raise HTTPException(404, "طبقة غير موجودة")
    return layer


@router.get("/v1/providers/status")
async def providers_status():
    """حالة مزوّدي الصور (سِجِلّ صادق) — يكشف ``PROVIDER_REGISTRY`` كعقد HTTP.

    يمكّن المنصّة/الواجهة من ملء ``provider_status`` في بطاقة ذكاء الحقل من مصدر واحد
    صادق. صدق: ``active`` يعكس الوصل الفعليّ لا الطموح (wapor/worldcereal/nasa_hls/
    planetary_computer مُخطَّطة active=False)؛ المصادر البحثيّة (Gitee) منفصلة تماماً
    (``provides_imagery=False``). بيانات وصفيّة غير حسّاسة (لا معلومات مستأجِر).
    """
    import raster_scene_model as _sm
    import wapor_worldcereal as _ww

    return {
        "default_historical_provider": stac_search_helpers.HISTORICAL_SEARCH_PROVIDER,
        "active": _sm.active_providers(),
        "planned": _sm.planned_providers(),
        "providers": _sm.PROVIDER_REGISTRY,
        "research_sources": _sm.RESEARCH_REGISTRY,
        "external_sources": _sm.EXTERNAL_SOURCE_REGISTRY,
        "ai_models": _sm.AI_MODEL_REGISTRY,
        # تشخيص جاهزيّة OlmoEarth على العتاد (صادق): ما ينقص لتفعيله (أوزان/GPU/تحقّق محلّيّ).
        # يبقى ready=False حتّى بعد الأوزان+GPU (تفعيل بشريّ بعد benchmark يمنيّ).
        "olmoearth_runtime": _sm.olmoearth_runtime_status(),
        # جاهزيّة WaPOR/WorldCereal (docs-based، صادق): active/live_verified=false +
        # activation_blockers صريحة (تحتاج عيّنة عقد حقيقيّة + تحقّق AOI يمنيّ).
        "wapor_readiness": _ww.wapor_readiness(),
        "worldcereal_readiness": _ww.worldcereal_readiness(),
    }


@router.get("/v1/indices")
@checked_answer
async def field_indices(
    field_id: str,
    lat: float | None = Query(None),
    lon: float | None = Query(None),
    date: str = Query("latest"),
    indices: str = Query("ndvi,ndre,ndsi,ndwi,bsi,si,rvi"),
    cloud_cover: float | None = Query(None),
    x_agent_token: str = Header(None),
):
    """متوسّط كلّ مؤشّر للحقل (للدمج الحيّ في field-intelligence) + غطاء السحب.

    يسدّ ثغرة wiring حقيقيّة: sensing_adapter كان ينادي /indices غير الموجودة ⇒
    المسار الطيفي الحيّ بلا تغذية. يعيد استخدام مسار indicator-grid
    (_resolve_field_layer + _grid_from_cog): لكلّ مؤشّر يقرأ COG المقصوص ويُرجِع
    المتوسّط (real_data=True). صدق: لا COG ⇒ قيم null + real_data=False + note (لا
    اختراع). cloud_cover يُمرَّر إن توفّر (من eo:cloud_cover عبر المستدعي) ليُفعّل
    تحويل الوزن للرادار في fuse_health.
    """
    require_service_token(x_agent_token, AGENT_TOKEN)
    import raster_indices_evidence

    from shared.gis.cloud_native_gis import parse_resolution_m

    requested = [i.strip() for i in indices.split(",") if i.strip()]
    radar_names = raster_indices_evidence.RADAR_INDICES
    requested = [i.lower() if i.lower() in radar_names else i for i in requested]
    observed_spacings: set[float | None] = set()
    out: dict = {
        "field_id": field_id,
        "real_data": False,
        "observed_at": None,
        "field_coverage": None,
        "cloud_cover": cloud_cover,
        "resolution_m": None,
    }
    coverage_val = None
    radar_observed_at = None
    for idx in requested:
        # rvi رادارية: تُحسب من COG ثنائي النطاق (VV/VH) لا band واحد
        if idx in radar_names:  # ``sar`` names the image: its first band is power, not an index
            with store_must_answer():
                m, radar = await rvi_from_sar_cog(
                    field_id,
                    date,
                    layers=LAYERS,
                    field_layers=FIELD_LAYERS,
                    tenant_getter=REQ_TENANT.get,
                    logger=logger,
                    object_store_module=object_store,
                    run_raster_io=run_raster_io,
                )
            if radar is not None:
                if radar.get("image_unreadable"):
                    out.setdefault("unavailable", {})[idx] = "raster_image_unreadable"
                out.setdefault("evidence", {})[idx] = radar
                if not radar["sufficient"] and m is not None:
                    out.setdefault("withheld_values", {})[idx] = m
                    m = None
            out[idx] = m
            if m is not None:
                observed_spacings.add(None)  # SAR helper returns a mean without grid metadata.
                out["real_data"] = True
                radar_observed_at = radar_observed_at or radar.get("observed_at")
            continue
        with store_must_answer():
            layer = await resolve_field_layer(
                field_id,
                idx,
                date,
                layers=LAYERS,
                field_layers=FIELD_LAYERS,
                tenant_getter=REQ_TENANT.get,
                logger=logger,
                object_store_module=object_store,
            )
        try:
            asked = layer and {**layer, "_report_cog_io_failure": True}
            with store_must_answer():
                real = (
                    await run_raster_io(grid_from_cog, asked, idx, date, 16, object_store)
                    if asked
                    else None
                )
        except CogReadFailure:
            real = None
            out.setdefault("unavailable", {})[idx] = "raster_image_unreadable"
        if real is None:
            out[idx] = None
            continue
        from layer_lookup import confirm_after_read

        with store_must_answer():
            await confirm_after_read(layer, date)
        # A drone image's inspection as it stood after the pixels were read (ADR-0061).
        evidence = raster_indices_evidence.assess_layer(
            {**layer, "drone_quality": real.get("drone_quality")}
        )
        out.setdefault("evidence", {})[idx] = evidence
        if not evidence["sufficient"]:
            # Withheld, not presented as usable: the measured mean stays visible beside its reasons.
            out[idx] = None
            out.setdefault("withheld_values", {})[idx] = real["stats"]["mean"]
            continue
        sampling = real.get("spatial_sampling")
        axes = sampling.get("output_pixel_size_m") if isinstance(sampling, dict) else None
        observed_spacings.add(
            parse_resolution_m(axes[0])
            if isinstance(axes, (list, tuple)) and len(axes) == 2
            else None
        )
        out[idx] = real["stats"]["mean"]
        out["real_data"] = True
        out["observed_at"] = out["observed_at"] or real.get("date")
        if coverage_val is None:
            cells = [v for row in real["grid"] for v in row]
            coverage_val = (
                round(sum(v is not None for v in cells) / len(cells), 4) if cells else None
            )
    out["observed_at"] = out["observed_at"] or radar_observed_at
    if len(observed_spacings) == 1:
        out["resolution_m"] = observed_spacings.pop()
    out["field_coverage"] = coverage_val
    evidence = out.get("evidence") or {}
    clouds = [
        e["cloud_pct"]
        for i, e in evidence.items()
        if i not in radar_names and e["cloud_pct"] is not None
    ]
    out["cloud_pct"] = max(clouds) if clouds else None
    # Polygon-based coverage of the presented values (conservative minimum); the grid-cell
    # ``field_coverage`` above counts the bounding box and undercounts non-rectangular fields.
    ratios = [
        e["field_valid_pixel_ratio"]
        for i, e in evidence.items()
        if e["sufficient"] and e["field_valid_pixel_ratio"] is not None and out.get(i) is not None
    ]
    out["field_valid_pixel_ratio"] = min(ratios) if ratios else None
    out["evidence_sufficient"] = (
        all(e["sufficient"] for e in evidence.values()) if evidence else None
    )
    out["evidence_insufficient_reasons"] = sorted(
        {r for e in evidence.values() for r in e["reasons"]}
    )
    if out.get("unavailable"):
        out["evidence_sufficient"] = False
        out["evidence_insufficient_reasons"] = sorted(
            set(out["evidence_insufficient_reasons"])
            | {reason for idx, reason in out["unavailable"].items() if idx not in evidence}
        )
    if evidence and not out["real_data"]:
        out["note"] = "evidence_insufficient: no approved value, see the reasons"
    elif out.get("unavailable") and not out["real_data"]:
        out["note"] = "raster_image_unreadable: an image exists and cannot be read"
    else:
        out["note"] = (
            None if out["real_data"] else "لا COG مقصوص للحقل — شغّل /process أوّلاً (لا قيم مخترعة)"
        )
    return out
