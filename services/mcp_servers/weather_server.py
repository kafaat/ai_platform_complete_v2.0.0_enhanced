#!/usr/bin/env python3
"""
SAHOOL Weather MCP Server
Open-Meteo + NOAA APIs with caching and idempotency
"""

import email.message
import json
import logging
import os
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from shared.oauth_middleware import (
    idempotency_cache_get,
    idempotency_cache_put,
    idempotency_key,
    require_scope,
)
from shared.streamable_http import StreamableHTTPTransport

from shared.helpers import retry_request

app = FastAPI(title="SAHOOL Weather MCP Server", version="2026.1")
# ✅ OTEL
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app)
except ImportError:
    logging.getLogger(__name__).debug("OTEL غير مثبّت (اختياري)")
IDEMPOTENCY_CACHE: dict[str, Any] = {}
CACHE_TTL = 300

OPEN_METEO_URL = os.getenv("OPEN_METEO_BASE_URL", "https://api.open-meteo.com/v1").rstrip("/")
_DEFAULT_OPEN_METEO_FORECAST_URL = f"{OPEN_METEO_URL}/forecast"


def _open_meteo_forecast_url() -> str:
    return os.getenv("OPEN_METEO_FORECAST_URL", _DEFAULT_OPEN_METEO_FORECAST_URL).rstrip("/")


_FREE_OPEN_METEO_HOSTS = frozenset(
    {"api.open-meteo.com", "archive-api.open-meteo.com", "geocoding-api.open-meteo.com"}
)
_API_KEY_RE = re.compile(r"(apikey=)([^&\s'\"]+)", re.IGNORECASE)


class _HttpxApiKeyRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "apikey=" in record.msg.lower():
            record.msg = _API_KEY_RE.sub(r"\1REDACTED", record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: _API_KEY_RE.sub(r"\1REDACTED", v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    _API_KEY_RE.sub(r"\1REDACTED", str(a)) if "apikey=" in str(a).lower() else a
                    for a in record.args
                )
        return True


for _lg_name in ("httpx", "httpcore"):
    _lg = logging.getLogger(_lg_name)
    if not any(isinstance(f, _HttpxApiKeyRedactionFilter) for f in _lg.filters):
        _lg.addFilter(_HttpxApiKeyRedactionFilter())


def _sanitize_httpx_error(exc: Exception) -> None:
    if exc.args:
        exc.args = tuple(
            _API_KEY_RE.sub(r"\1REDACTED", a) if isinstance(a, str) else a for a in exc.args
        )
    req = getattr(exc, "request", None)
    if req is not None and getattr(req, "url", None) is not None:
        try:
            if "apikey" in req.url.params:
                req.url = req.url.copy_set_param("apikey", "REDACTED")
        except Exception:  # noqa: BLE001
            pass


def _with_open_meteo_api_key(params: dict[str, Any], url: str | None = None) -> dict[str, Any]:
    req_params = dict(params)
    api_key = os.getenv("OPEN_METEO_API_KEY", "").strip()
    if url is not None and os.getenv("OPEN_METEO_COMMERCIAL_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        host = (urlparse(url).hostname or "").lower()
        if host in _FREE_OPEN_METEO_HOSTS:
            raise RuntimeError(
                f"OPEN_METEO_COMMERCIAL_MODE is enabled; free Open-Meteo host '{host}' is prohibited."
            )
        if (host == "open-meteo.com" or host.endswith(".open-meteo.com")) and not api_key:
            raise RuntimeError(
                f"OPEN_METEO_COMMERCIAL_MODE requires OPEN_METEO_API_KEY for host '{host}'."
            )
    if api_key and "apikey" not in req_params:
        req_params["apikey"] = api_key
    return req_params


# التاريخ (ERA5) على مضيفٍ مستقلّ: خادم Open-Meteo يقصر /v1/archive على مضيف
# archive-api، فالنداء نفسه على api.open-meteo.com يعود 404. المتغيّر والافتراضيّ
# هما نفسهما في محرّك الطقس (services/weather-service/open_meteo.py: ARCHIVE_URL).
_DEFAULT_OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"


def _open_meteo_archive_url() -> str:
    return os.getenv("OPEN_METEO_ARCHIVE_URL", _DEFAULT_OPEN_METEO_ARCHIVE_URL).rstrip("/")


# محرّك الطقس الكنسيّ (services/weather-service) — مصدر ET0 المرجعيّ الوحيد.
_DEFAULT_WEATHER_SERVICE_URL = "http://sahool-weather-service:8000"


def _weather_service_url() -> str:
    return os.getenv("WEATHER_SERVICE_URL", _DEFAULT_WEATHER_SERVICE_URL).rstrip("/")


def _weather_service_headers() -> dict[str, str]:
    """هويّة الخدمة للنداء الداخليّ: توكن الخدمة (defense-in-depth؛ نقطة agro/et0
    داخليّة بلا مصادقة اليوم) + وسم مصدر للـcorrelation. غياب التوكن ⇒ لا يُرسَل."""
    headers = {"X-Service-Name": "sahool-weather-mcp"}
    token = os.getenv("SAHOOL_AGENT_TOKEN")
    if token:
        headers["X-Agent-Token"] = token
    return headers


def _mcp_text(payload: dict) -> dict:
    """يغلّف حمولة JSON في شكل نتيجة أداة MCP النصّيّة."""
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


class ForecastRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)
    days: int = Field(default=7, ge=1, le=16)
    hourly_vars: list[str] = Field(
        default=[
            "temperature_2m",
            "relative_humidity_2m",
            "precipitation",
            "et0_fao_evapotranspiration",
        ]
    )


class ET0Request(BaseModel):
    # حدود تمنع math domain error (acos خارج [-1,1] عند خطوط عرض قطبيّة) و500
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    date: str  # YYYY-MM-DD
    t_max: float = Field(ge=-90, le=60)
    t_min: float = Field(ge=-90, le=60)
    solar_radiation: float = Field(ge=0)  # MJ/m²/day
    wind_speed: float = Field(ge=0)  # m/s at 2m
    altitude: float = Field(default=1000, ge=-500, le=9000)  # meters
    latitude: float | None = Field(default=None, ge=-90, le=90)  # degrees


class ToolCallRequest(BaseModel):
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


@app.get("/v1/mcp/tools", dependencies=[Depends(require_scope("weather:read"))])
async def list_tools():
    return {
        "tools": [
            {
                "name": "get_weather_forecast",
                "description": "تنبؤ جوي لـ 1-16 يوماً باستخدام Open-Meteo",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "lat": {"type": "number"},
                        "lon": {"type": "number"},
                        "days": {"type": "integer", "default": 7},
                        "hourly_vars": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["lat", "lon"],
                },
            },
            {
                "name": "calculate_hargreaves_et0",
                "description": "حساب ET0 باستخدام معادلة Hargreaves-Samani (FAO-56)",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "lat": {"type": "number"},
                        "lon": {"type": "number"},
                        "date": {"type": "string"},
                        "t_max": {"type": "number"},
                        "t_min": {"type": "number"},
                        "solar_radiation": {"type": "number"},
                        "wind_speed": {"type": "number"},
                        "altitude": {"type": "number", "default": 1000},
                        "latitude": {"type": "number"},
                    },
                    "required": [
                        "lat",
                        "lon",
                        "date",
                        "t_max",
                        "t_min",
                        "solar_radiation",
                        "wind_speed",
                    ],
                },
            },
            {
                "name": "get_historical_weather",
                "description": "بيانات جوية تاريخية لتحليل المناخ",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "lat": {"type": "number"},
                        "lon": {"type": "number"},
                        "start_date": {"type": "string"},
                        "end_date": {"type": "string"},
                    },
                    "required": ["lat", "lon", "start_date", "end_date"],
                },
            },
        ]
    }


@app.post(
    "/v1/mcp/tools/call",
    responses={422: {"description": "Validation Error"}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ToolCallRequest.model_json_schema()}},
        }
    },
)
async def call_tool(request: Request, user: dict = Depends(require_scope("weather:read"))):
    # A typed FastAPI body is decoded before dependencies. Keep all body reads
    # here, after authentication, while retaining explicit schema validation.
    if content_type := request.headers.get("content-type"):
        media_type = email.message.Message()
        media_type["content-type"] = content_type
        subtype = media_type.get_content_subtype()
        if media_type.get_content_maintype() != "application" or not (
            subtype == "json" or subtype.endswith("+json")
        ):
            raise HTTPException(status_code=422, detail="JSON request body required")
    try:
        call = ToolCallRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_input=False)) from exc
    name = call.name
    args = call.arguments
    req_id = idempotency_key(user, call.request_id, name, args)

    cached = idempotency_cache_get(IDEMPOTENCY_CACHE, req_id)
    if cached is not None:
        return cached

    try:
        result = await _execute(name, args)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_input=False)) from exc

    idempotency_cache_put(IDEMPOTENCY_CACHE, req_id, result, ttl_seconds=CACHE_TTL)

    return result


async def _execute(name: str, args: dict) -> dict:
    if name == "get_weather_forecast":
        req = ForecastRequest(**args)
        params = {
            "latitude": req.lat,
            "longitude": req.lon,
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum,et0_fao_evapotranspiration",
            "hourly": ",".join(req.hourly_vars),
            "forecast_days": req.days,
            "timezone": "auto",
        }
        forecast_url = _open_meteo_forecast_url()
        req_params = _with_open_meteo_api_key(params, url=forecast_url)
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await retry_request(
                    client.get,
                    forecast_url,
                    params=req_params,
                    timeout=30.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            _sanitize_httpx_error(exc)
            raise

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "source": "Open-Meteo",
                            "location": {"lat": req.lat, "lon": req.lon},
                            "forecast_days": req.days,
                            "daily": data.get("daily", {}),
                            "hourly_sample": {
                                k: data.get("hourly", {}).get(k, [])[:24] for k in req.hourly_vars
                            },
                            "generated_at": datetime.now(UTC).isoformat(),
                        },
                        ensure_ascii=False,
                    ),
                }
            ]
        }

    elif name == "calculate_hargreaves_et0":
        req = ET0Request(**args)

        # ── WS-C.1b Zero-Legacy: لا نواة ET0 محلّيّة في هذا الخادم ──────────────
        # كان هنا تنفيذ Hargreaves-Samani سطريّ (نسخة ثانية من الصيغة خارج المحرّك).
        # الآن نستهلك **منتج ET0 المرجعيّ من محرّك الطقس** (services/weather-service:
        # POST /v1/weather/agro/et0) — المحرّك مصدر ET0 الوحيد للمنصّة. حرارة فقط ⇒
        # المحرّك يتدرّج إلى Hargreaves داخليّاً. تعذّر المحرّك ⇒ 503 fail-closed
        # (لا حساب ET0 محلّيّ بديل). t_mean/t_range حسابٌ حسابيّ بسيط (ليس نواة ET0).
        # ────────────────────────────────────────────────────────────────────
        # حارس مدخل: t_min>t_max ⇒ خطأ عميل (400 قبل استدعاء المحرّك) — متمايز عن تعذّر التبعيّة.
        if req.t_min > req.t_max:
            raise HTTPException(status_code=400, detail="t_min يجب ألّا يتجاوز t_max")
        lat = req.latitude if req.latitude is not None else req.lat
        j_day = datetime.strptime(req.date, "%Y-%m-%d").timetuple().tm_yday
        _loc = {"lat": req.lat, "lon": req.lon, "altitude_m": req.altitude}

        def _unavailable(reason: str, note: str) -> dict:
            # fail-closed: لا 0 ولا تقدير محلّيّ — نتيجة أداة صريحة أنّ المنتج الكنسيّ تعذّر.
            return _mcp_text(
                {
                    "status": "unavailable",
                    "reason": reason,
                    "et0_mm": None,
                    "method": None,
                    "quality_status": "insufficient",
                    "limitations": [note],
                    "source": "weather-engine",
                    "date": req.date,
                    "location": _loc,
                }
            )

        body = {
            "t_max_c": req.t_max,
            "t_min_c": req.t_min,
            "lat_deg": lat,
            "elevation_m": req.altitude,
            "day_of_year": j_day,
            "valid_time": req.date,
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"{_weather_service_url()}/v1/weather/agro/et0",
                    json=body,
                    headers=_weather_service_headers(),
                )
        except httpx.HTTPError as exc:
            logging.getLogger(__name__).warning("weather-engine ET0 unreachable: %s", exc)
            return _unavailable(
                "weather_engine_unavailable",
                "Canonical ET0 product could not be retrieved (transport error).",
            )
        if resp.status_code >= 400:
            return _unavailable(
                "weather_engine_error",
                f"Canonical ET0 product returned HTTP {resp.status_code}.",
            )
        product = resp.json()
        et0 = product.get("et0_mm")
        if et0 is None:
            return _unavailable(
                "insufficient_inputs",
                "Canonical ET0 product returned no et0_mm (insufficient inputs).",
            )
        # محوّل: المنتج الكنسيّ ⇒ شكل أداة MCP. t_mean/t_range حسابٌ حسابيّ بسيط (ليس نواة).
        # لا ``ra_mj_m2_day``: كان وسيط النواة المحذوفة ولا مستهلك له (تحقّق grep) — أُسقِط صراحةً.
        t_mean = (req.t_max + req.t_min) / 2
        t_range = req.t_max - req.t_min
        return _mcp_text(
            {
                "status": "ok",
                "method": product.get("method", "weather-engine"),
                "et0_mm_day": round(float(et0), 2),
                "t_mean_c": round(t_mean, 2),
                "t_range_c": round(t_range, 2),
                "quality_status": product.get("quality_status"),
                "formula_version": product.get("formula_version"),
                "source": "weather-engine",
                "date": req.date,
                "location": _loc,
            }
        )

    elif name == "get_historical_weather":
        params = {
            "latitude": args["lat"],
            "longitude": args["lon"],
            "start_date": args["start_date"],
            "end_date": args["end_date"],
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
            "timezone": "auto",
        }
        archive_url = _open_meteo_archive_url()
        req_params = _with_open_meteo_api_key(params, url=archive_url)
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await retry_request(client.get, archive_url, params=req_params, timeout=30.0)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            _sanitize_httpx_error(exc)
            raise

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "source": "Open-Meteo Historical",
                            "period": f"{args['start_date']} to {args['end_date']}",
                            "daily": data.get("daily", {}),
                            "generated_at": datetime.now(UTC).isoformat(),
                        },
                        ensure_ascii=False,
                    ),
                }
            ]
        }

    else:
        raise HTTPException(status_code=400, detail=f"Unknown tool: {name}")


transport = StreamableHTTPTransport(app, path="/mcp/v1/stream", required_scope="weather:read")


@app.get("/healthz")
@app.get("/health")
async def healthz():
    return {"status": "alive"}


@app.get("/readyz")
async def readyz():
    return {"status": "ready"}


import signal as _signal  # noqa: E402


def _handle_sigterm(signum, frame):
    """Graceful shutdown on SIGTERM."""
    import sys

    sys.exit(0)


_signal.signal(_signal.SIGTERM, _handle_sigterm)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
