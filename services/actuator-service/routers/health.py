"""routers/health.py — فحوص الحياة والجاهزيّة (health / readiness)
======================================================================
شريحة من تفكيك ``actuator_runtime.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

``health`` تخدم ``/healthz`` و``/health`` معاً (مُزخرِفان كما في الأصل). الرموز المشتركة
تبقى في ``main`` وتُشار إليها عبر ``main.X``.
"""

from __future__ import annotations

from typing import Literal

import actuator_runtime as main
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from router_registry import require_all_routers_loaded

router = APIRouter()


class SafetyStatus(BaseModel):
    """Only the mode and feature switches are public. No connection or tenant details."""

    actuator_mode: Literal["real", "simulation", "disabled"]
    physical_execution_enabled: bool
    dispatch_bridge_enabled: bool
    automation_rules_enabled: bool
    manual_command_enabled: bool
    warning: str | None = None


@router.get("/safety-status", response_model=SafetyStatus, response_model_exclude_none=True)
async def safety_status(response: Response):
    """Report configured execution paths. This does not authorize a command or probe a device."""
    response.headers["Cache-Control"] = "no-store"
    return main._safety_status(
        main.ACTUATOR_MODE,
        main._dispatch_consumer_enabled(main.FEATURE_DISPATCH_ACTUATOR),
        main._automation_actuation_enabled(main.FEATURE_AUTOMATION_RULES_ACTUATION),
        main._manual_commands_enabled(main.FEATURE_MANUAL_ACTUATOR_COMMANDS),
    )


@router.get("/healthz")
@router.get("/health")
async def health():
    # نكشف الوضع الفعّال للمراقبة (الصدق): simulation يُعلَن صراحةً فلا يُظنّ تنفيذاً حقيقيّاً.
    # صدق أمنيّ: نُعلن أنّ MQTT مُهيّأ فقط — لا نكشف broker URL (تسريب بنية تحتيّة).
    return {
        "status": "alive",
        "service": "actuator",
        "mqtt_configured": bool(main.MQTT_BROKER_URL),
        "mode": main.ACTUATOR_MODE,
        "water_preopen_key_configured": main._water_assertion_key() is not None,
    }


@router.get("/readyz", dependencies=[Depends(require_all_routers_loaded)])
async def readyz():
    # جاهزيّة حقيقيّة: حين تُضبط DATABASE_URL يجب أن يكون pool القاعدة حيّاً
    # (تسجيل أوامر الأجهزة يعتمد عليه). نتحقّق بـSELECT 1؛ تعذُّره ⇒ 503 لا «جاهز» كاذب.
    # حين لا DATABASE_URL مضبوطة (وضع متدرّج معلَن: تسجيل الأوامر معطّل) ⇒ جاهز بصدق.
    if main.DATABASE_URL and main._pool is None:
        raise HTTPException(503, {"status": "not_ready", "reason": "db"})
    if main._pool is not None:
        try:
            async with main._db() as conn:
                await conn.fetchval("SELECT 1")
        except Exception as e:
            main.logger.warning(f"readyz: قاعدة البيانات غير جاهزة — {e}")
            raise HTTPException(503, {"status": "not_ready", "reason": "db"}) from e
    return {"status": "ready", "version": "9.1.0"}
