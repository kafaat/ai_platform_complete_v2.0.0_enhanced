"""CDSE processing orchestration for raster-service.

Extracted from ``main.py`` as a conservative decomposition step.  The function
still receives the live application module as ``ctx`` so shared in-memory job
state, model classes, and compatibility wrappers remain the single source of
truth during the transition.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import raster_date_geo
import scene_policy
from cdse_recovery_tasks import stop_requested


def run_cdse_processing(ctx: Any, job_id: str, field_id: str, req: Any) -> None:
    """Compute CDSE indices and register each successful output as a raster layer.

    Each index is isolated: one failed CDSE request records a per-index failure
    instead of failing the whole job.  The persisted counter deliberately tracks
    DB persistence, not only processing completion, so job status remains honest.
    """
    import cdse_client
    import cdse_native_product

    job = ctx._jobs.get(job_id) or {"job_id": job_id}
    job["status"] = ctx.JobStatus.processing
    job["started_at"] = datetime.now(UTC).isoformat()
    ctx._jobs.set(job_id, job)

    durable = bool(job.get("_durable_anchor"))
    if durable and stop_requested():
        job["_cdse_deferred"] = list(req.indicators)
        ctx._jobs.set(job_id, job)
        return
    dt_to = datetime.fromisoformat(job["_durable_anchor"]) if durable else datetime.now(UTC)
    dt_from = dt_to - timedelta(days=max(int(req.lookback_days), 1))

    _day_window = raster_date_geo.day_window

    explicit_from = req.date_from or req.date_to
    explicit_to = req.date_to or req.date_from
    if explicit_from or explicit_to:
        # Bare YYYY-MM-DD must mean the full acquisition day, not a zero-length
        # 00:00→00:00 interval. Zero-length timeRange can cause CDSE 400/empty
        # processing and can make the UI fall back to stale/latest tiles.
        from_day = str(explicit_from or explicit_to)[:10]
        to_day = str(explicit_to or explicit_from)[:10]
        if len(from_day) == 10 and len(to_day) == 10:
            time_from = f"{from_day}T00:00:00Z"
            time_to = f"{to_day}T23:59:59Z"
            capture_datetime = f"{to_day}T12:00:00Z"
        else:
            time_from = cdse_client._to_rfc3339(explicit_from or explicit_to)
            time_to = cdse_client._to_rfc3339(explicit_to or explicit_from)
            capture_datetime = time_to
        scene_id = f"cdse:{str(capture_datetime)[:10]}"
    else:
        # Search Catalog first to bind processing to a real acquisition date.
        # Without this, Process API may return a least-cloud mosaic from the
        # lookback window while we persist acquisition_date=time_to (today),
        # making available-dates and selected tile dates point at the wrong COG.
        time_from = dt_from.strftime("%Y-%m-%dT00:00:00Z")
        time_to = dt_to.strftime("%Y-%m-%dT23:59:59Z")
        capture_datetime = time_to
        scene_id = "cdse:latest"

    client = cdse_client.get_client()
    mosaicking_order = cdse_client.MOSAIC_LEAST_CLOUD
    if durable and job.get("_durable_window"):
        time_from, time_to, capture_datetime, scene_id, mosaicking_order = job["_durable_window"]
    elif not (explicit_from or explicit_to):
        try:
            scenes = client.search_scenes(
                bbox=req.bbox,
                time_from=time_from,
                time_to=time_to,
                max_cloud_pct=req.max_cloud_pct,
                limit=10,
                geometry=req.geometry,
            )
            # المنتقي المركزيّ نفسه الذي يستهلكه المسار الحيّ. كان هنا
            # `rank_scenes(...)[0]` — أي «أفضل جودة» تُسمّى تاريخ الاكتساب الأحدث،
            # وأوزانُها تجعل الأقدم الأنظف يهزم الأحدث. وإصلاح المسار الحيّ وحده كان
            # سيُعيد التناقض من الجهة الأخرى، لأنّ الشريط الزمنيّ يُغذّى من هنا.
            selected = scene_policy.select_scene(
                scenes,
                policy=scene_policy.SceneSelectionPolicy.LATEST_ACCEPTABLE,
                max_cloud_pct=req.max_cloud_pct,
            )
            if selected is not None:
                capture_datetime = selected.acquisition_datetime
                scene_id = selected.scene_id or f"cdse:{selected.acquisition_day}"
                daywin = _day_window(selected.acquisition_day)
                if daywin:
                    time_from, time_to = daywin
                    mosaicking_order = cdse_client.MOSAIC_MOST_RECENT
            elif durable:
                raise ValueError("cdse_no_eligible_scene")
        except Exception as e:  # noqa: BLE001
            if durable:
                from cdse_retry_policy import retry_delay

                delay = retry_delay(e)
                job.update(
                    status=ctx.JobStatus.failed,
                    cdse_failed=dict.fromkeys(req.indicators, type(e).__name__),
                    _cdse_retry=dict.fromkeys(req.indicators, delay) if delay is not None else {},
                )
                ctx._jobs.set(job_id, job)
                return
            ctx.logger.warning("CDSE scene date binding skipped; using lookback window: %s", e)

    if durable:
        job["_durable_window"] = [time_from, time_to, capture_datetime, scene_id, mosaicking_order]
    supported = cdse_client.supported_indices()
    results: dict[str, str] = {}
    failed: dict[str, str] = {}
    # v9-F1: «نجاح» المؤشّر لا يعني بالضرورة الحفظ في DB. نفصل الحفظ الفعليّ عن اكتمال
    # المعالجة كي لا يُعلن اللوج «5 نجح» بينما لم يُحفَظ أيّ صفّ في raster_assets.
    persisted_indices: dict[str, bool] = {}
    total = max(len(req.indicators), 1)
    for i, ind in enumerate(req.indicators):
        if durable and stop_requested():
            job["_cdse_deferred"] = list(req.indicators[i:])
            break
        if ind not in supported:
            failed[ind] = "unsupported_index"
            continue
        try:
            tiff = client.process_index(
                index=ind,
                with_native_qa=ind != "truecolor",
                bbox=req.bbox,
                time_from=time_from,
                time_to=time_to,
                geometry=req.geometry,
                max_cloud_pct=req.max_cloud_pct,
                # يوافق العقد الذي اختار المشهد: `mostRecent` حين رُبِط يومُ اكتساب
                # فعليّاً، و`leastCC` حين بقينا على نافذة الاسترجاع (تاريخ صريح أو
                # تعذّر الاختيار) — فلا تتكلّم آخرُ خطوة دلالةً غير التي اختارت.
                mosaicking_order=mosaicking_order,
                **({"externally_scheduled": True} if durable else {}),
            )
            native_product = tiff if isinstance(tiff, cdse_native_product.NativeProduct) else None
            if native_product is not None:
                tiff = native_product.tiff
            if not tiff:
                failed[ind] = "empty_response"
                continue
            tif_path = os.path.join(ctx.UPLOAD_DIR, f"cdse_{ind}_{uuid.uuid4().hex[:8]}.tif")
            with open(tif_path, "wb") as fh:
                fh.write(tiff)
            preq = ctx.ProcessRequest(
                tenant_id=req.tenant_id or "",
                field_id=field_id,
                raster_url=tif_path,
                indicator=ctx.IndicatorKind(ind),
                source_format=ctx.SourceFormat.sentinel2_l2a,
                bands=ctx.BandMapping(),
                precomputed_index=True,
                provider="cdse",
                # هويّةُ المشهد وحدَها — المؤشّرُ حقلٌ مستقلّ في الهويّة (``ImageryProductIdentity``:
                # ``scene_id`` · ``product``) ومسارُ backfill CDSE يكتب المعرّفَ نفسَه بلا لاحقة.
                # كان هنا ``f"{scene_id}:{ind}"``: مشهدٌ واحد صار خمسةَ مشاهد، فحزمةُ المشاهدة
                # (``field_indicator_observation_bundle``) تحكم ``mixed_scene`` على كلّ حقلٍ
                # عولِج هنا، ويرفضها النباتُ وindicators-service ⇒ ``/v1/analyze`` 424 (مقيسٌ
                # على طبقاتٍ مُعاد ترطيبها من القاعدة، 2026-09-29).
                scene_id=scene_id,
                capture_datetime=capture_datetime,
                clip_polygon_geojson=req.geometry,
                apply_cloud_mask=False,  # CDSE قنّع الغيوم خادميّاً (dataMask + maxCloudCoverage)
                geometry_revision=req.geometry_revision,  # v143: نَسَب الهندسة (المسار الافتراضيّ)
            )
            preq._cdse_native_product = native_product
            if native_product is not None:
                preq._spatial_sampling = cdse_client.spatial_sampling(ind)
            sub_job_id = f"{job_id}_{ind}"
            # P3-AUTH: الفرعيّة تُقرأ بمعرّفها عبر /v1/jobs/{id}[/result] — ترث مالك الأمّ.
            # ``status`` كي لا تُرجِع قراءةٌ قبل بدء run_processing 500 (KeyError).
            ctx._jobs.set(
                sub_job_id,
                {
                    "job_id": sub_job_id,
                    "tenant_id": job.get("tenant_id"),
                    "status": ctx.JobStatus.pending,
                },
            )
            ctx._run_processing(sub_job_id, preq)
            sj = ctx._jobs.get(sub_job_id) or {}
            if sj.get("status") == ctx.JobStatus.completed:
                _sres = sj.get("result") or {}
                results[ind] = _sres.get("layer_id") or sub_job_id
                # v9-F1: نُسجّل هل حُفِظ الأصل في DB فعلاً (لا مجرّد اكتمال المعالجة).
                persisted_indices[ind] = bool(_sres.get("persisted") is True)
            else:
                failed[ind] = sj.get("error_message", "unknown")
        except cdse_client.CdseQuotaExhausted as e:
            # نفاد رصيد الحساب حالة نهائيّة: كلّ مؤشّر لاحق سيُرفَض بـ403 أيضاً. نتوقّف
            # فوراً ونُعلن السبب بوضوح (بدل طحن بقيّة المؤشّرات وإغراق السجلّ بالـ403).
            failed[ind] = "cdse_quota_exhausted"
            job["cdse_quota_exhausted"] = True
            job["cdse_error_reason"] = str(e)
            ctx.logger.warning("cdse %s: توقّف مبكّر — رصيد الحساب نفد (%s)", job_id, e)
            job["progress_pct"] = int((i + 1) / total * 100)
            ctx._jobs.set(job_id, job)
            break
        except Exception as e:  # noqa: BLE001 — عزل لكلّ مؤشّر (فشل CDSE → يُسجَّل)
            failed[ind] = type(e).__name__
            if durable:
                from cdse_retry_policy import retry_delay

                delay = retry_delay(e)
                if delay is not None:
                    # Do not keep hammering further indicators under a provider-wide hold.
                    job["_cdse_retry"] = dict.fromkeys(req.indicators[i:], delay)
                    break
        job["progress_pct"] = int((i + 1) / total * 100)
        ctx._jobs.set(job_id, job)

    job["status"] = ctx.JobStatus.completed if results else ctx.JobStatus.failed
    job["finished_at"] = datetime.now(UTC).isoformat()
    job["provider"] = "cdse"
    job["cdse_results"] = results
    job["cdse_failed"] = failed
    # v9-F1: صدق الحفظ — العدّاد الحقيقيّ هو ما حُفِظ في DB لا ما اكتملت معالجته.
    _persisted_count = sum(1 for v in persisted_indices.values() if v)
    job["cdse_persisted"] = persisted_indices
    job["cdse_persisted_count"] = _persisted_count
    ctx._jobs.set(job_id, job)
    ctx.logger.info(
        "cdse %s: %d اكتمل (%d محفوظ في DB)، %d فشل",
        job_id,
        len(results),
        _persisted_count,
        len(failed),
    )
