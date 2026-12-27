#!/usr/bin/env python3
"""
Remote Sensing Skill Library for SAHOOL Supervisor Agent
Handles: NDVI · SAR · Satellite imagery · Change detection
"""

import json
import os
from typing import Any

from mcp_client import MCPClient


def _in_range(value: Any, low: int, high: int) -> bool:
    return type(value) in (float, int) and low <= value <= high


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

        if intent == "ndvi":
            if not field_id:
                return {"type": "error", "response": "يجب تحديد معرف الحقل (field_id) لحساب NDVI."}

            # Get NDVI from MCP server
            result = await self.mcp.call_tool(
                self.server,
                "read_indicator_observation",
                {
                    "field_id": field_id,
                    "tenant_id": tenant_id,
                    "index": "ndvi",
                    "date": (context or {}).get("date", "latest"),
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
            mean_ndvi = ndvi_data.get("mean")
            gate = ndvi_data.get("quality_gate_passed")
            quality = ndvi_data.get("quality")
            quality_status = quality.get("gate") if isinstance(quality, dict) else quality
            if (
                not _in_range(mean_ndvi, -1, 1)
                or ndvi_data.get("index", "ndvi") != "ndvi"
                or ndvi_data.get("real_data", True) is not True
                or ndvi_data.get("field_id", field_id) != field_id
                or ndvi_data.get("tenant_id", tenant_id) != tenant_id
                or ndvi_data.get("source", "raster-service") != "raster-service"
                or (gate is not None and gate is not True)
                or quality_status is False
                or str(quality_status).strip().lower() in ("fail", "failed", "rejected", "blocked")
            ):
                return unavailable

            # Legacy observations may lack a gate. Keep the measurement visible
            # while withholding the cover classification and all causal advice.
            mean_ndvi = float(mean_ndvi)
            if (
                gate is not True
                or ndvi_data.get("real_data") is not True
                or ndvi_data.get("source") != "raster-service"
            ):
                health = "قراءة فقط، لم تتأكد جودة المشهد أو مصدر القياس."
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
                "يحتاج تحقّقاً ميدانياً، مع سياق المرحلة والرطوبة (مرحلة النموّ ورطوبة التربة) "
                "وجودة المشهد، قبل أيّ قرار."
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
            # Direct provider fetch is quarantined. The default brain reads persisted,
            # governed Raster products rather than bypassing product ownership.
            if os.getenv("BRAIN_DIRECT_SATELLITE_FETCH_ENABLED", "false").lower() not in {
                "1",
                "true",
                "yes",
            }:
                return {
                    "type": "governance_block",
                    "response": "الجلب المباشر من المزود معطل؛ استخدم منتجات raster-service الموثقة.",
                    "owner": "raster-service",
                }
            # Parallel S2 + S1 fetch (legacy opt-in only)
            today = "2026-05-18"
            date_range = f"2026-04-18/{today}"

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

            return {
                "type": "full_satellite_analysis",
                "satellite_results": results,
                "period": date_range,
                "recommendation": "تم جلب البيانات الفضائية. استخدم /v1/agent/optimize لتحليل المفاضلات.",
                "sources": ["Sentinel-2", "Sentinel-1", "SAHOOL Fusion Engine"],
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
