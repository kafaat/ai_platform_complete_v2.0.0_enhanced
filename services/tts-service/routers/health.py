"""routers/health.py — صحّة/جاهزيّة/مقاييس (Health · Readiness · Metrics)
======================================================================
شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المسارات/المخرجات
مطابقة. التبعيّات المشتركة (الحالة/المساعِدات) تبقى في ``main`` وتُشار إليها
عبر ``main.X``. ``register_routers(app)`` يضمّ هذا الراوتر بلا prefix.
"""

from __future__ import annotations

import main
from fastapi import APIRouter, Depends
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from router_registry import require_all_routers_loaded

router = APIRouter()


@router.get("/healthz")
@router.get("/health")
async def health() -> dict:
    return {"status": "alive", "service": "tts-service", "version": main.VERSION}


@router.get("/readyz", dependencies=[Depends(require_all_routers_loaded)])
async def readyz(response: Response) -> dict:
    redis_ok = False
    if main._redis:
        try:
            redis_ok = bool(await main._redis.ping())
        except Exception as e:  # noqa: BLE001
            main.logger.debug("فحص صحّة Redis فشل: %s", type(e).__name__)
    response.status_code = 200 if redis_ok else 503
    return {
        "status": "ready" if redis_ok else "degraded",
        "ready": redis_ok,
        "redis": redis_ok,
        "voices_available": len(main.VOICES),
    }


@router.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
