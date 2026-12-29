"""
SAHOOL v9.1 — vegetation-analysis-service/main.py (FULLY FIXED)
══════════════════════════════════════════════════════════════
إصلاحات:
  ✅ أكمل الملف المقطوع (lifespan + app + endpoints)
  ✅ أزل field_id من Prometheus labels (cardinality explosion)
  ✅ استبدل datetime.now(timezone.utc) بـ datetime.now(timezone.utc)
  ✅ أضف auth dependency على endpoints الحساسة

NOTE ON DATA PROVENANCE (honesty) — current behaviour (R3 RS-DOC-01):
  This service decodes no raster pixels, generates no synthetic bands, calls no imagery
  provider and has no estimate fallback (vegetation_runtime.run_analysis).
  /v1/analyze consumes a validated observation bundle — the canonical indicator product,
  or raster-service per-pixel means — and returns 424 when there is no bundle or no
  observed NDVI. Only observed indices are reported; LAI ("vegetation-model") is derived
  from NDVI and water_stress ("vegetation-interpretation") from observed NDMI/MSI, each
  with explicit provenance; water_stress is explicitly unavailable when neither input
  was observed. When no eligible observation is available, /v1/ndvi/current and
  /v1/timeseries return 424 in real-only mode, else available=false. With eligible
  observations they return available=true and the observed values, never generated
  replacements. provider_reachable is always False here.
  The removed synthetic-band path is recorded in
  docs/audits/RIV_REMAINING_PHASES_COMPLETION_REPORT_20260712.md.
"""

from __future__ import annotations

import asyncio  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import hashlib  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import json  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import logging
import math  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import os  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import re  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
from contextlib import asynccontextmanager
from datetime import (  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    UTC,
    date,
    datetime,
    timedelta,
)

import httpx  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import jwt as _jwt  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
from fastapi import FastAPI, HTTPException  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
from prometheus_client import (
    CollectorRegistry,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    Counter,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    Histogram,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
)

from shared.refused_request import refused_request

try:
    from shared.logging_config import setup_logging

    logger = setup_logging("vegetation-analysis-service")
except ImportError:
    logging.basicConfig(
        level=logging.INFO, format='{"time":"%(asctime)s","svc":"vegetation","msg":"%(message)s"}'
    )
    logger = logging.getLogger("vegetation-analysis-service")

# ── Vegetation runtime (P1 decomposition) ───────────────────────
import vegetation_runtime as _vegetation_runtime  # noqa: E402

# كتالوج المؤشّرات القانونيّ — يُعاد تصديره هنا لأنّ راوترات التفكيك تصل عبر main.X
# (routers/analysis.py: /v1/indicators/registry*). النمط نفسه المتّبع أعلاه.
from indicator_registry import INDICATORS, REGISTRY_VERSION  # noqa: E402,F401
from indicator_registry import definition as indicator_definition  # noqa: E402,F401
from vegetation_runtime import (  # noqa: E402,F401
    _RASTER_REAL_INDEX,
    ALLOW_LEGACY_FIELD_REGISTRY,
    ANALYSIS_COUNT,
    ANALYSIS_LATENCY,
    CONTENT_TYPE_LATEST,
    CORS_ORIGINS,
    FEATURE_SENTINEL_DB_FIELDS,
    FIELD_REGISTRY,
    NATS_URL,
    PLATFORM_API_URL,
    RASTER_SERVICE_TOKEN,
    RASTER_SERVICE_URL,
    VEGETATION_PREFER_RASTER,
    VEGETATION_REAL_ONLY,
    _current_ndvi_from_raster,
    _current_ndvi_payload,
    _flag_enabled,
    _geometry_to_bbox,
    _health_classification,
    _load_field_from_db,
    _ndvi_unavailable_detail,
    _real_timeseries_from_raster,
    _recommendations_ar,
    _tenant_from_claims,
    _valid_date,
    _verify_claims,
    generate_latest,
    list_fields_from_platform,
    load_field,
    run_analysis,
    security,
    select_field_source,
)


# ── Lifespan ───────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    raster_configured = bool(RASTER_SERVICE_URL and RASTER_SERVICE_TOKEN)
    logger.info(
        "vegetation-service v9.2 starting — raster_contract=%s direct_provider_access=disabled",
        "ready" if raster_configured else "fail-closed",
    )
    try:
        yield
    finally:
        from anomaly_runtime import store as _anomaly_store

        await _anomaly_store.close()  # the postgres anomaly pool, when that backend is active
        if _vegetation_runtime._nc:
            await _vegetation_runtime._nc.close()
            _vegetation_runtime._nc = None
            logger.info("NATS connection closed")


app = FastAPI(title="SAHOOL Vegetation Analysis", version="9.2.0", lifespan=lifespan)
app.add_exception_handler(RequestValidationError, refused_request)
# ✅ OTEL
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app)
except ImportError:
    logger.debug("OTEL غير مثبّت — التتبّع معطّل (اختياري)")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    allow_credentials=True,
)


# Ensure the repository-level ``shared`` package is importable before router
# auto-registration, mirroring the production image layout (/app/shared).
# Walk up parents to find the dir that holds ``shared`` (no fragile fixed index:
# the container flattens this to /app/main.py, the repo nests it three levels).
import sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_here = _Path(__file__).resolve()
for _base in (_here.parent, *_here.parents):
    if (_base / "shared").is_dir():
        if str(_base) not in sys.path:
            sys.path.insert(0, str(_base))
        break

from router_registry import register_routers  # noqa: E402

register_routers(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
