"""Best-effort persistence adapter for processed raster assets.

Extracted from ``main.py`` to keep FastAPI route wiring separate from database
persistence details. The public functions intentionally mirror the old private
names so ``main.py`` can re-export them for existing tests/routers.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import replace
from typing import Any

logger = logging.getLogger("raster-service")

# معرّف الحقل القانونيّ نصّيّ (fld_<hex>) والعمود raster_assets.field_id هو
# VARCHAR(50) لا UUID — فرضُ UUID عليه أسقط الحفظ لكلّ حقل حقيقيّ بصمت
# (بلاغ 2026-07-04). tenant_id يبقى UUID (عموده UUID فعلاً — قصد تصليب 06-26).
_FIELD_ID_TEXT_RE = re.compile(r"^[A-Za-z0-9_-]{1,50}$")


def _is_valid_uuid_text(value: str | None) -> bool:
    if not value or not str(value).strip():
        return False
    try:
        uuid.UUID(str(value))
        return True
    except Exception:
        return False


def _is_valid_field_id_text(value: str | None) -> bool:
    """معرّف حقل آمن لعمود VARCHAR(50): fld_* أو UUID — لا فارغ/محارف غريبة."""
    return bool(value) and bool(_FIELD_ID_TEXT_RE.fullmatch(str(value).strip()))


def persist_raster_asset(
    req: Any,
    cog_url: str,
    meta: dict,
    bounds: list,
    stats: dict,
    job_id: str | None = None,
) -> bool:
    """يُدرج صفّاً في raster_assets (best-effort). يُرجِع True عند الحفظ الفعليّ.

    _run_processing يعمل في threadpool (مهمّة خلفيّة متزامنة) فلا حلقة
    أحداث في خيطه؛ لذا asyncio.run آمن هنا. غياب القاعدة (لا DATABASE_URL/
    لا جدول/لا شبكة) يُبتلع بصدق ولا يُفشل المعالجة (يُرجِع False).
    """
    if not _is_valid_field_id_text(req.field_id):
        logger.warning("raster_assets persist skipped: missing/invalid field_id=%r", req.field_id)
        return False
    if (
        req.tenant_id is not None
        and str(req.tenant_id).strip()
        and not _is_valid_uuid_text(req.tenant_id)
    ):
        logger.warning("raster_assets persist skipped: invalid tenant_id=%r", req.tenant_id)
        return False
    try:
        import asyncio

        import db_persist
        import quality_metrics

        # v131 (v62.3-B): مقاييس جودة الصور من عدّادات البكسلات في stats.
        # valid_pixels/nodata_pixels يوفّرها _process_pixels/_process_precomputed_pixels؛
        # غيابهما (بنية بلا rasterio) ⇒ إجماليّ = 0 ⇒ نسب None (لا اختراع).
        _vp = stats.get("valid_pixels")
        _np = stats.get("nodata_pixels")
        _total = (int(_vp) + int(_np)) if (_vp is not None and _np is not None) else None
        _quality = quality_metrics.compute_quality_metrics(
            valid_pixels=int(_vp) if _vp is not None else None,
            total_pixels=_total,
            cloud_pct=stats.get("cloud_pct"),
        )

        # footprint كـbbox polygon بـ4326 (الحدود معاد إسقاطها)
        minlon, minlat, maxlon, maxlat = bounds[0], bounds[1], bounds[2], bounds[3]
        footprint = {
            "type": "Polygon",
            "coordinates": [
                [
                    [minlon, minlat],
                    [maxlon, minlat],
                    [maxlon, maxlat],
                    [minlon, maxlat],
                    [minlon, minlat],
                ]
            ],
        }

        # v147: full immutable product identity. This prevents a new algorithm,
        # QA mask, or geometry revision from being collapsed into an older asset.
        import raster_quality
        from indicator_batch_claim import geometry_hash as _geometry_hash
        from indicator_product_identity import ProductIdentity, pixel_inputs_digest

        _field_geometry_hash = _geometry_hash(
            getattr(req, "clip_polygon_geojson", None),
            getattr(req, "geometry_revision", None),
        )
        # A request to apply a mask is not evidence that one was applied (CDSE
        # precomputed inputs explicitly carry an unverified provider expectation).
        _validated = stats.get("validated_raster_product") or {}
        _mask_applied = _validated.get("cloud_mask_applied") is True
        _qa_mask_version = (
            (_validated.get("provenance") or {}).get("qa_mask_version") if _mask_applied else None
        )
        # PR1-b: مزوّد المشهد جزءٌ من الهويّة. المصدر: req.provider الصريح، وإلّا يُشتقّ من
        # source_format (لا يُدمَج منتجان من مزوّدَين مختلفَين تحت هويّة واحدة).
        _source_provider_map = {
            "sentinel2_l2a": "cdse",
            "sentinel2_l1c": "cdse",
            "landsat8": "landsat-element84",
            "drone_orthomosaic": "drone",
            "custom": "custom",
        }
        _provider = getattr(req, "provider", None) or _source_provider_map.get(
            getattr(getattr(req, "source_format", None), "value", ""), "cdse"
        )
        calibration = meta.get("optical_calibration")
        _undeclared = None
        if "thermal" in stats:
            from landsat_st import product_identity

            _product_identity = product_identity(
                req.tenant_id,
                req.field_id,
                req.clip_polygon_geojson,
                req.geometry_revision,
                _provider,
                req.scene_id,
                req._landsat_st,
                req.apply_cloud_mask,
            )
        else:
            _product_identity = ProductIdentity(
                str(req.tenant_id or ""),
                _field_geometry_hash,
                str(req.scene_id or ""),
                req.indicator.value,
                (_validated.get("provenance") or {}).get("algorithm_version")
                or raster_quality.ALGORITHM_VERSION,
                _qa_mask_version,
                provider=_provider,
                field_id=req.field_id,
                input_digest=pixel_inputs_digest(req, calibration),
            )
            # What the products of this scene share whatever each request declared of its pixels:
            # only the one published last is shown.
            _undeclared = replace(_product_identity, input_digest=None)

        # P2-PUB-3 (بوّابة النشر): asset → كتالوج → ready. COG بعيد (غير file://) يُدرَج أصله
        # ``pending`` — غير مرئيّ لكلّ قارئ ``asset_status='ready'`` — ولا يُرقّى إلّا بعد نجاح
        # تسجيله في raster_registry؛ فشل الكتالوج (False/استثناء) يُخفِّضه ``failed`` ويُرجِع
        # False. كان الأصل يُكتَب ``ready`` وتُتجاهَل نتيجة الكتالوج فتنتهي المهمّة completed/
        # مؤهَّلة للنشر رغم كتالوج GIS فارغ. file:// (تطوير محلّيّ) لا يُفهرَس في الكتالوج أصلاً
        # فالأصل نفسه هو النشر (سلوك FINDING-008 كما هو).
        _catalogued = bool(cog_url) and not str(cog_url).startswith("file://")
        # يطابق شرط insert_raster_asset الذي يفرض الحالة ``failed`` (valid_pixel_ratio <= 0).
        _all_masked = (
            _quality["valid_pixel_ratio"] is not None and _quality["valid_pixel_ratio"] <= 0
        )

        async def _do():
            from observation_transaction import published
            from raster_field_coverage import for_published_asset

            meta["field_coverage"] = await for_published_asset(req, stats, meta)
            # W1-11: the observation payload is fixed here, before the asset row is written, and
            # stored in its provenance with its digest. The outbox write after publication is a
            # separate transaction; the reconciliation sweep (observation_sweep.py) re-queues
            # from this exact stored payload when that write never happened. It cannot be
            # rebuilt from the row: acquisition_date is a DATE and median/p10/p90 are not kept.
            _observation["payload"] = _observation_payload()
            meta["published_observation"] = published(_observation["payload"])
            ok = await db_persist.insert_raster_asset(
                field_id=req.field_id,
                tenant_id=req.tenant_id,
                scene_id=req.scene_id,
                acquisition_date=req.capture_datetime,
                satellite=req.source_format.value,
                index_name=req.indicator.value,
                cloud_pct=stats.get("cloud_pct"),
                srid=meta.get("srid"),
                cog_uri=cog_url,
                bands=req.bands.model_dump() if hasattr(req.bands, "model_dump") else None,
                nodata=meta.get("nodata"),
                footprint=footprint,
                valid_pixel_ratio=_quality["valid_pixel_ratio"],
                coverage_ratio=_quality["coverage_ratio"],
                index_quality_flags=_quality["index_quality_flags"],
                processing_job_id=job_id,  # v142: تتبّع + يُغني layer_owner_tenant عن ILIKE
                # v105 (v4-audit): أعمدة الجودة تُكتب الآن فعلاً كي يعمل الترتيب الواعي بالجودة.
                # Native CDSE carries measured pixel QA explicitly; legacy confidence
                # keeps its existing semantics. The method is persisted in provenance.
                quality_score=stats.get("quality_score", stats.get("confidence")),
                aoi_cloud_pct=stats.get("cloud_pct"),
                cloud_mask_sources=stats.get("cloud_mask_sources"),
                # v143 (FINDING-004): مراجعة الهندسة السارية وقت المعالجة (None إن لم تُمرَّر).
                geometry_revision=getattr(req, "geometry_revision", None),
                asset_status="pending" if _catalogued else "ready",
                product_identity_key=_product_identity.key(),
                # dual-read: البصمة القديمة (بلا provider) لترحيل صفٍّ واحد forward-repair.
                previous_product_identity_key=_product_identity.previous_key(),
                legacy_product_identity_key=_product_identity.legacy_key(),
                algorithm_version=(_validated.get("provenance") or {}).get("algorithm_version")
                or raster_quality.ALGORITHM_VERSION,
                qa_mask_version=_qa_mask_version,
                field_geometry_hash=_field_geometry_hash,
                provenance={
                    # Preserve explicit provider evidence. Older rows without it
                    # remain unattributed; source-format aliases are not proof.
                    "provider": getattr(req, "provider", None),
                    "undeclared_product_key": _undeclared and _undeclared.key(),
                    "undeclared_previous_key": _undeclared and _undeclared.previous_key(),
                    "undeclared_legacy_key": _undeclared and _undeclared.legacy_key(),
                    "verified_stac_capture": getattr(req, "_verified_stac_capture", None),
                    "current_cog_uri": cog_url,
                    # Whose numbers these are cannot be told from the request alone.
                    **({"optical_calibration": calibration} if calibration is not None else {}),
                    "spatial_sampling": meta.get("spatial_sampling"),
                    "field_coverage": meta.get("field_coverage"),
                    # This belongs to the current COG and is replaced atomically
                    # with it on conflict. Row created_at can belong to an older COG.
                    "data_available_at": meta.get("data_available_at"),
                    "stats": {
                        k: stats.get(k)
                        for k in (
                            "min",
                            "max",
                            "mean",
                            "std",
                            "cloud_pct",
                            "cloud_mask_applied",
                            "cloud_mask_sources",  # v4-audit: كان يُنتَج ويُسقَط من النَّسَب
                            "quality",
                            "confidence",
                        )
                    }
                    | ({"median": stats["median"]} if "thermal" in stats else {})
                    | {
                        "cloud_mask_applied": _mask_applied,
                        "quality_score_semantics": stats.get("quality_score_semantics"),
                        "cdse_native_qa": stats.get("cdse_native_qa"),
                    },
                    **({"thermal": stats["thermal"]} if "thermal" in stats else {}),
                    # v143: النَّسَب — مراجعة الهندسة في الأصل نفسه (فوق العمود المخصّص).
                    "geometry_revision": getattr(req, "geometry_revision", None),
                }
                | _observation_provenance(),
            )
            # FINDING-008: جسر الكتالوج — عند نجاح الأصل نكتب صفّاً مُقابِلاً في
            # raster_registry (كان يملؤه فقط مسار REST يدويّ) كي لا يبقى الكتالوج فارغاً.
            # منتَج مُقنَّع كلّه: insert_raster_asset يُبقيه صفّ تشخيص ``failed`` لا رصداً، فلا
            # كتالوج ولا نشر (كان يُكتَب له صفّ raster_registry يخدمه كتالوج GIS، ومع file://
            # يعود True فتُسجَّل طبقته في الذاكرة).
            if ok and _all_masked:
                return False
            if not (ok and _catalogued):
                if ok:
                    await _queue_observation()
                return ok
            try:
                registered = await db_persist.insert_raster_registry_entry(
                    tenant_id=req.tenant_id,
                    field_id=req.field_id,
                    scene_id=req.scene_id,
                    product_date=req.capture_datetime,
                    index_type=req.indicator.value,
                    cog_url=cog_url,
                    cloud_pct=stats.get("cloud_pct"),
                    quality_score=stats.get("quality_score", stats.get("confidence")),
                    resolution_m=meta.get("resolution_m"),
                    bbox=list(bounds) if bounds else None,
                    bands=req.bands.model_dump() if hasattr(req.bands, "model_dump") else None,
                    metadata={
                        "quality": stats.get("quality"),
                        "confidence": stats.get("confidence"),
                        "provider": getattr(req, "provider", None),
                        "current_cog_uri": cog_url,
                        "spatial_sampling": meta.get("spatial_sampling"),
                        "field_coverage": meta.get("field_coverage"),
                        "geometry_revision": getattr(req, "geometry_revision", None),
                    },
                )
            except Exception as _rge:  # noqa: BLE001 — فشل الكتالوج = لا نشر (لا يُعاد المسار)
                logger.warning("raster_registry bridge raised: %s", _rge)
                registered = False
            if not registered:
                await db_persist.set_raster_asset_status(
                    tenant_id=req.tenant_id,
                    product_identity_key=_product_identity.key(),
                    cog_uri=cog_url,
                    status="failed",
                )
                logger.warning(
                    "raster_registry not written field_id=%s index=%s — الأصل خُفِّض failed "
                    "(لا نشر بلا كتالوج)",
                    req.field_id,
                    req.indicator.value,
                )
                return False
            published = await db_persist.set_raster_asset_status(
                tenant_id=req.tenant_id,
                product_identity_key=_product_identity.key(),
                cog_uri=cog_url,
                status="ready",
            )
            if published:
                await _queue_observation()
            return published

        _observation: dict = {"payload": None}

        def _observation_payload() -> dict | None:
            try:
                import observation_outbox

                return observation_outbox.build_payload(
                    tenant_id=req.tenant_id,
                    field_id=req.field_id,
                    indicator=req.indicator.value,
                    scene_id=req.scene_id,
                    capture_datetime=req.capture_datetime,
                    stats=stats,
                    quality=_quality,
                    algorithm_version=(_validated.get("provenance") or {}).get("algorithm_version")
                    or raster_quality.ALGORITHM_VERSION,
                    qa_mask_version=_qa_mask_version,
                    product_identity_key=_product_identity.key(),
                    geometry_revision=getattr(req, "geometry_revision", None),
                    data_available_at=meta.get("data_available_at"),
                    processing_job_id=job_id,
                    cog_uri=cog_url,
                    field_coverage=meta.get("field_coverage"),
                    source_format=getattr(getattr(req, "source_format", None), "value", None),
                )
            except Exception as _obe:  # noqa: BLE001 — an observation never fails the asset
                logger.warning("canonical observation payload not built: %s", _obe)
                return None

        def _observation_provenance() -> dict:
            payload = _observation["payload"]
            if payload is None:
                return {}
            import observation_outbox

            return {
                observation_outbox.PROVENANCE_PAYLOAD_KEY: payload,
                observation_outbox.PROVENANCE_DIGEST_KEY: observation_outbox.payload_sha256(
                    payload
                ),
            }

        async def _queue_observation() -> None:
            if db_persist.ATOMIC_OUTBOX:
                return
            # W1-11 (owner decision 2026-11-16, pull form): every published asset is written to
            # raster_observation_outbox; indicators-service drains it over this service's
            # internal feed (routers/observation_feed.py). raster-service calls no other
            # service here. Runs after publication, in its own transaction, and never changes
            # its result; when it never runs (crash, outbox down past the hold), the
            # reconciliation sweep queues the payload stored in the asset's provenance.
            try:
                import observation_outbox

                payload = _observation["payload"]
                if payload is None:
                    logger.warning(
                        "canonical observation not queued field_id=%s index=%s: no tenant, scene, "
                        "acquisition time, finite mean or measured share of the field",
                        req.field_id,
                        req.indicator.value,
                    )
                    return
                await observation_outbox.publish(payload)
            except Exception as _obe:  # noqa: BLE001 — queueing never fails the publication
                logger.warning("canonical observation not queued: %s", _obe)

        # v5-audit F1: نلتقط نتيجة الحفظ ونُصدِر سطراً منظَّماً — «job completed» وحده
        # كان لا يُميّز «حُفِظ في DB» عن «في الذاكرة فقط والإدراج عاد False بصمت»، فبعد
        # إعادة التشغيل قد يفشل الترطيب رغم «completed». الآن persisted صريح في السجلّ والمهمّة.
        _holder = {"ok": False}
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # لا حلقة أحداث في هذا الخيط (المعتاد: threadpool). نفحص الحلقة **قبل** التشغيل
            # لا بالتقاط RuntimeError من asyncio.run: ذاك كان يبتلع RuntimeError صادراً من
            # مسار القاعدة نفسه فيُعيد _do() كاملاً في خيط (إدراج أصل + كتالوج مرّتين).
            _holder["ok"] = bool(asyncio.run(_do()))
        else:
            # حلقة أحداث قائمة بالفعل (نادر هنا) — شغّلها في خيط مستقلّ
            import threading

            def _runner():
                _holder["ok"] = bool(asyncio.run(_do()))

            t = threading.Thread(target=_runner, daemon=True)
            t.start()
            # v9-F2: مهلة أوسع (60s) لإدراج DB البطيء. لو تجاوزها الخيط لا نُعلن
            # persisted=false كذباً بل نُصرّح بأنّ النتيجة «غير حاسمة» (قد يكتمل لاحقاً).
            t.join(timeout=60)
            if t.is_alive():
                logger.warning(
                    "raster_assets persist result indeterminate field_id=%s index=%s "
                    "(خيط الإدراج ما زال يعمل بعد 60s — قد يكتمل الحفظ خلفيّاً)",
                    req.field_id,
                    req.indicator.value,
                )
        if _holder["ok"]:
            logger.info(
                "raster_assets persist ok field_id=%s tenant_id=%s index=%s scene_id=%s "
                "acquisition_date=%s cog_uri=%s",
                req.field_id,
                req.tenant_id,
                req.indicator.value,
                req.scene_id,
                req.capture_datetime,
                cog_url,
            )
        else:
            logger.warning(
                "raster_assets persist failed field_id=%s index=%s scene_id=%s "
                "(best-effort؛ COG في الذاكرة/القرص المحلّيّ فقط — قد يفشل الترطيب بعد إعادة التشغيل)",
                req.field_id,
                req.indicator.value,
                req.scene_id,
            )
        return _holder["ok"]
    except Exception as _dbe:  # noqa: BLE001 — صدق: لا نُفشل المعالجة لغياب القاعدة
        logger.warning("raster_assets persist skipped: %s", _dbe)
        return False


# Backward-compatible private name for old tests/importers.
_persist_raster_asset = persist_raster_asset
