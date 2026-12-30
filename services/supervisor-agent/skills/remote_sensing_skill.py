#!/usr/bin/env python3
"""
Remote Sensing Skill Library for SAHOOL Supervisor Agent
Handles: NDVI · SAR · Satellite imagery · Change detection
"""

import json
import os
from datetime import UTC, date, datetime, timedelta
from typing import Any

from mcp_client import MCPClient


def _in_range(value: Any, low: int, high: int) -> bool:
    return type(value) in (float, int) and low <= value <= high


def _observed_day(value: Any) -> bool:
    try:
        day = date.fromisoformat(value)
        return day.isoformat() == value and day <= datetime.now(UTC).date()
    except (ValueError, TypeError):
        return False


def _acquisition_day(value: Any) -> str | None:
    # raster-service may preserve a full acquisition timestamp instead of a day.
    if _observed_day(value):
        return value
    if not isinstance(value, str) or value[10:11] != "T":
        return None
    try:
        acquired = datetime.fromisoformat(value)
        # Match raster_available_dates.utc_instant, including STAC's naive UTC timestamps.
        utc = acquired.astimezone(UTC) if acquired.tzinfo else acquired.replace(tzinfo=UTC)
        return utc.date().isoformat() if utc <= datetime.now(UTC) else None
    except (ValueError, OverflowError):
        return None


def _satellite_receipts(results: list) -> list[dict]:
    providers = {"fetch_sentinel2_l2a": "Sentinel-2 L2A", "fetch_sentinel1_grd": "Sentinel-1 GRD"}
    receipts = []
    for call in results:
        if not isinstance(call, dict) or call.get("status") != "success":
            continue
        try:
            name = providers[call["tool"]]
            result = call["result"]
            if not isinstance(result, dict) or result.get("isError"):
                continue
            data = json.loads(result["content"][0]["text"])
            size = data["data_size_bytes"]
            if (
                data["status"] == "success"
                and data["source"] == name
                and type(size) is int
                and size > 0
            ):
                receipts.append({"source": name, "data_size_bytes": size})
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return receipts


class RemoteSensingSkill:
    """
    Domain skill for satellite remote sensing operations.
    Wraps MCP calls to sentinel-hub server with caching and error handling.
    """

    def __init__(self, mcp_client: MCPClient):
        self.mcp = mcp_client
        self.server = "sentinel-hub"

    async def execute(  # ✅ timeout + fallback added
        self,
        intent: str,
        query: str = "",
        field_id: str | None = None,
        user_id: str = "",
        tenant_id: str = "",
        context: dict[str, Any] = None,
        objectives: list[str] = None,
    ) -> dict[str, Any]:

        # The ordinary field overview can show a governed observation even
        # when direct provider access is disabled. It is not a full scan.
        overview = intent == "full_analysis" and os.getenv(
            "BRAIN_DIRECT_SATELLITE_FETCH_ENABLED", "false"
        ).lower() not in {"1", "true", "yes"}
        if intent == "ndvi" or overview:
            if not field_id:
                return {"type": "error", "response": "يجب تحديد معرف الحقل (field_id) لحساب NDVI."}

            requested = (context or {}).get("date")
            if requested is None or requested == "":  # absent, or an empty choice
                requested = "latest"
            if requested != "latest" and not _observed_day(requested):
                return {"type": "error", "response": "تاريخ المشاهدة غير صالح."}
            result = await self.mcp.call_tool(
                self.server,
                "read_indicator_observation",
                {
                    "field_id": field_id,
                    "tenant_id": tenant_id,
                    "index": "ndvi",
                    "date": requested,
                },
            )

            unavailable = {
                "type": "error",
                "response": "لا توجد مشاهدة NDVI موثقة قابلة للاستخدام.",
            }
            try:
                if not isinstance(result, dict) or result.get("isError"):
                    return unavailable
                ndvi_data = json.loads(result["content"][0]["text"])
            except (KeyError, IndexError, TypeError, ValueError):
                return unavailable
            if not isinstance(ndvi_data, dict):
                return unavailable
            acquired = ndvi_data.get("date")
            day = _acquisition_day(acquired)
            if (acquired is not None and day is None) or (
                requested != "latest" and day != requested
            ):
                return unavailable
            provenance_bound = (
                day is not None
                and bool(tenant_id)
                and ndvi_data.get("field_id") == field_id
                and ndvi_data.get("tenant_id") == tenant_id
                and ndvi_data.get("index") == "ndvi"
            )
            if overview and not (
                provenance_bound
                and ndvi_data.get("real_data") is True
                and ndvi_data.get("quality_gate_passed") is True
                and ndvi_data.get("source") == "raster-service"
            ):
                return unavailable
            mean_ndvi = ndvi_data.get("mean")
            gate = ndvi_data.get("quality_gate_passed")
            quality = ndvi_data.get("quality")
            quality_status = quality.get("gate") if isinstance(quality, dict) else quality
            if (
                not _in_range(mean_ndvi, -1, 1)
                or ndvi_data.get("index", "ndvi") != "ndvi"
                or ndvi_data.get("estimated", False) is not False
                or ndvi_data.get("real_data", True) is not True
                or ndvi_data.get("field_id", field_id) != field_id
                or ndvi_data.get("tenant_id", tenant_id) != tenant_id
                or ndvi_data.get("source", "raster-service") != "raster-service"
                or (gate is not None and gate is not True)
                or quality_status is False
                or str(quality_status).strip().lower() in ("fail", "failed", "rejected", "blocked")
            ):
                return unavailable

            # Legacy observations may lack a gate or provenance. Keep the reading
            # visible without attributing a cover classification to that field.
            mean_ndvi = float(mean_ndvi)
            if (
                not provenance_bound
                or gate is not True
                or ndvi_data.get("real_data") is not True
                or ndvi_data.get("source") != "raster-service"
            ):
                health = "قراءة فقط، لم يكتمل توثيق هوية الحقل أو تاريخ المشاهدة أو جودتها أو مصدر القياس."
            elif mean_ndvi < 0.2:
                health = "غطاء نباتي منخفض جداً أو تربة مكشوفة في المشهد"
            elif mean_ndvi < 0.4:
                health = "غطاء نباتي منخفض إلى متوسط — قد يعكس مرحلة نموّ مبكرة أو إجهاداً؛ لا يُحدَّد السبب من NDVI وحده"
            elif mean_ndvi < 0.6:
                health = "غطاء نباتي متوسط إلى جيد"
            elif mean_ndvi < 0.8:
                health = "غطاء نباتي كثيف"
            else:
                health = "غطاء نباتي كثيف جداً (قد يقترب NDVI من التشبّع)"
            observation_note = (
                "ملاحظة رصديّة من متوسّط NDVI للحقل فقط، وليست توصية ري أو حصاد. "
                if provenance_bound
                else "قراءة NDVI غير مكتملة التوثيق، لا تُنسب إلى الحقل كمشاهدة مؤكدة، وليست توصية ري أو حصاد. "
            ) + (
                "يحتاج تحقّقاً ميدانياً، مع سياق المرحلة والرطوبة (مرحلة النموّ ورطوبة التربة) "
                "وجودة المشهد، قبل أيّ قرار."
            )
            if overview:  # the question may name a field by its crop, which nothing here checks
                observation_note += (
                    " القياس للحقل المختار في التطبيق أو في حسابك، ولم يُتحقّق من محصوله هنا؛"
                    " فتأكّد أنّه الحقل الذي تقصده."
                )

            cloud_raw = ndvi_data.get("cloud_coverage")
            cloud_pct = ndvi_data.get("cloud_coverage_pct")
            cloud_coverage_pct = None
            if cloud_pct is not None:
                if _in_range(cloud_pct, 0, 100):
                    cloud_coverage_pct = round(float(cloud_pct), 1)
            elif _in_range(cloud_raw, 0, 1):
                cloud_coverage_pct = round(float(cloud_raw) * 100, 1)

            return {
                "type": "ndvi_report",
                "ndvi_mean": round(mean_ndvi, 3),
                "structured": {
                    "index": "ndvi",
                    "mean": round(mean_ndvi, 3),
                    "acquisition_date": ndvi_data.get("date"),
                    "scene_id": ndvi_data.get("scene_id"),
                    "source": ndvi_data.get("source"),
                    "quality_gate_passed": gate,
                    "requires_field_verification": True,
                    "cloud_coverage_pct": cloud_coverage_pct,
                },
                "health_status": health,
                "observation_note": observation_note,
                "recommendation": None,
                "requires_field_verification": True,
                "interpretation_context_required": ["crop_stage", "soil_moisture", "scene_quality"],
                "distribution": ndvi_data.get("health_distribution", {}),
                "cloud_coverage_pct": cloud_coverage_pct,
                "index": ndvi_data.get("index", "ndvi"),
                "scene_id": ndvi_data.get("scene_id"),
                "acquisition_date": ndvi_data.get("date"),
                "quality": ndvi_data.get("quality"),
                "observation_source": ndvi_data.get("source"),
                "real_data": ndvi_data.get("real_data"),
                "quality_gate_passed": gate,
                "sources": ["raster-service"] if ndvi_data.get("source") else [],
            }

        elif intent == "full_analysis":
            if not field_id or not tenant_id:
                return {"type": "error", "response": "يتطلب جلب الصور حقلاً وحساباً محددين."}
            # Explicit legacy opt-in only. The window follows the request date in UTC.
            today = datetime.now(UTC).date()
            date_range = f"{today - timedelta(days=30)}/{today}"

            parallel_calls = [
                {
                    "server": self.server,
                    "tool": "fetch_sentinel2_l2a",
                    "args": {
                        "field_id": field_id,
                        "date_range": date_range,
                        "bands": [
                            "B02",
                            "B03",
                            "B04",
                            "B05",
                            "B06",
                            "B07",
                            "B08",
                            "B8A",
                            "B11",
                            "B12",
                        ],
                        "cloud_cover_max": 20,
                    },
                },
                {
                    "server": self.server,
                    "tool": "fetch_sentinel1_grd",
                    "args": {
                        "field_id": field_id,
                        "date_range": date_range,
                        "polarization": ["VV", "VH"],
                    },
                },
            ]

            results = await self.mcp.call_tools_parallel(parallel_calls)

            receipts = _satellite_receipts(results)
            if not receipts:
                return {"type": "error", "response": "لم تصل بيانات فضائية صالحة.", "sources": []}
            return {
                "type": "satellite_fetch",
                "structured": {
                    "receipts": receipts,
                    "period": date_range,
                    "partial": len(receipts) < len(parallel_calls),
                },
                "response": "وردت بيانات فضائية من "
                + " و".join(r["source"] for r in receipts)
                + ". لم يُحسب مؤشر الغطاء النباتي من هذه الصور.",
                "sources": [r["source"] for r in receipts],
            }

        elif intent == "change_detection":
            # كشف التغيير المكاني (per-pixel 2D) — متاح فعليّاً عبر raster-service.
            # المسار الصادق: العامل يحسب شبكتي المؤشّر للتاريخين من COG (rasterio)
            # عبر /v1/process، ثم يستدعي /v1/change/detect لخريطة فرق تُظهر «أين» تدهور
            # الحقل (لا فقط «هل» المتوسّط تغيّر — المتوسّط يُخفي التدهور الموضعي).
            return {
                "type": "change_detection",
                "capability": "available",
                "endpoint": "POST /v1/change/detect (raster-service)",
                "required_inputs": {
                    "field_id": field_id,
                    "index": "ndvi|ndmi|salinity",
                    "date_before": "YYYY-MM-DD",
                    "date_after": "YYYY-MM-DD",
                    "grid_before": "grid من مسار indicator-grid المصادق للحقل والتاريخ الأقدم",
                    "grid_before_identity": "grid_identity من استجابة indicator-grid نفسها؛ لا تُختلق عند غيابها",
                    "grid_after_identity": "هوية مكانية مطابقة للشبكة الأولى؛ اختلافها، أو صورة درون مقابل صورة قمر، يرفض المقارنة",
                    "grid_after": "grid من مسار indicator-grid المصادق للحقل والتاريخ الأحدث",
                },
                "recommendation": (
                    "اجلب شبكتي المؤشر وgrid_identity من indicator-grid للحقل والتاريخين ثم استدعِ "
                    "/v1/change/detect للحصول على خريطة فرق بكسل-بكسل ونسب المساحة "
                    "المتدهورة (تكشف الرقع الموضعيّة التي يُخفيها المتوسّط الزمني)."
                ),
                "sources": ["SAHOOL raster-service /v1/change/detect"],
            }

        else:
            return {
                "type": "error",
                "response": f"نوعية الاستعلام عن الاستشعار عن بعد غير معروفة: {intent}",
            }
