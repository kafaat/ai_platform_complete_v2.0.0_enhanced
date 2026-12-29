"""routers/health.py — نقاط التشغيل (Liveness / Readiness / Metrics)
======================================================================
شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المسارات/الطرائق/المخرجات
مطابقة تماماً (بما فيها ازدواج ``/healthz`` + ``/health`` على نفس المُعالِج). التبعيّات
المشتركة تبقى في ``main`` وتُشار إليها عبر ``main.X``. ``register_routers(app)`` يضمّ
هذا الراوتر بلا prefix.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException
from router_registry import require_all_routers_loaded

router = APIRouter()


@router.get("/healthz")
@router.get("/health")
async def healthz():
    return {"status": "alive", "service": "guardrails-engine", "tiers": 4}


@router.get("/readyz", dependencies=[Depends(require_all_routers_loaded)])
async def readyz():
    # جاهزيّة حقيقيّة: بلا توكن خدمة ⇒ 503 (انظر _require_service_token_ready). وguardrails
    # يُديم قرارات HIL في القاعدة عبر تجمّع human_in_loop: حين تُضبط DATABASE_URL نتحقّق
    # بـSELECT 1؛ تعذُّره ⇒ 503 لا «جاهز» كاذب. حين لا DATABASE_URL (وضع متدرّج معلَن) ⇒ جاهز.
    _require_service_token_ready()
    if os.getenv("DATABASE_URL", ""):
        from human_in_loop import _get_pool

        try:
            pool = await _get_pool()
            # Durable only after SELECT 1 answers: no pool is not a pass.
            if pool is None:
                raise RuntimeError("approval pool unavailable")
            async with pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
        except Exception as e:
            raise HTTPException(503, {"status": "not_ready", "reason": "db"}) from e
        return {"status": "ready", "human_review": "durable"}
    # ADV-09: the declared staged mode is ready, but it must not read as durable human review:
    # creating a HIL workflow needs PostgreSQL and is refused (WorkflowUnavailable) without it.
    return {"status": "ready", "human_review": "not_durable", "reason": "database_not_configured"}


@router.get("/metrics")
async def metrics_endpoint():
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
    from starlette.responses import Response

    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.get("/runtime-identity")
async def runtime_identity():
    """Immutable build identity emitted from image metadata."""
    from shared.runtime_identity import http_build_identity as load_build_identity

    return load_build_identity("guardrails-engine")


def _require_service_token_ready() -> None:
    """بلا توكن خدمة صالح تردّ /v1/validate و/v1/evaluate بـ503 دائماً، فلا «جاهز» كاذب.

    الشرطُ نفسُه الذي يفرضه ``main._require_service_token`` (فارغ أو غير ASCII ⇒ معطّل).
    """
    import main

    token = main._GR_AGENT_TOKEN
    if not token or not token.isascii():
        raise HTTPException(503, {"status": "not_ready", "reason": "service_token"})
