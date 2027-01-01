from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from shared import open_meteo_policy

FORECAST_URL = open_meteo_policy.env_url(
    "OPEN_METEO_FORECAST_URL", "https://api.open-meteo.com/v1/forecast"
)
ARCHIVE_URL = open_meteo_policy.env_url(
    "OPEN_METEO_ARCHIVE_URL", "https://archive-api.open-meteo.com/v1/archive"
)
# One policy for every Open-Meteo caller (key scope, commercial refusal, log redaction):
# shared/open_meteo_policy.py. This module reads the environment and keeps its API.
open_meteo_policy.install_log_redaction()


def _open_meteo_api_key() -> str:
    return os.getenv("OPEN_METEO_API_KEY", "").strip()


def _is_commercial_mode() -> bool:
    return open_meteo_policy.commercial_mode_enabled(os.getenv("OPEN_METEO_COMMERCIAL_MODE"))


def redact_api_key(text: str | None) -> str | None:
    """Strip Open-Meteo apikey query/secret values before logging or storing diagnostics."""
    if text is None:
        return None
    redacted = open_meteo_policy.redact(text)
    api_key = _open_meteo_api_key()
    if api_key:
        redacted = redacted.replace(api_key, "REDACTED")
    return redacted


def prepare_open_meteo_request(url: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Enforce the commercial-mode fail-closed policy; attach the key only to a commercial host."""
    req_params = open_meteo_policy.prepare_params(
        url,
        params,
        api_key=_open_meteo_api_key(),
        commercial_mode=_is_commercial_mode(),
    )
    return url, req_params


TIMEOUT_S = float(os.getenv("WEATHER_OPEN_METEO_TIMEOUT_S", "10"))
BREAKER_FAILURE_THRESHOLD = int(os.getenv("WEATHER_OPEN_METEO_BREAKER_FAILURES", "3"))
BREAKER_RESET_S = float(os.getenv("WEATHER_OPEN_METEO_BREAKER_RESET_S", "30"))
_BREAKER_FAILURES = 0
_BREAKER_OPEN_UNTIL = 0.0
_LAST_ERROR: str | None = None
# ختمُ آخرِ نجاحٍ منبعيٍّ **حقيقيّ** (من حركة مرورٍ فعليّة، لا من مِسبار).
# تُبنى عليه جهوزيّةٌ لا تُنادي المزوّدَ لتسأله عمّا قاسته حركةُ المرور توّاً.
_LAST_SUCCESS_S: float | None = None
# WEATHER-MODEL-IDENTITY-v1 — حالتان **منفصلتان** عن قاطع توافر المزوّد:
# خطأُ عقدِ الطلب (4xx من طلبنا نحن: معرّفُ نموذجٍ مرفوض، معامِلٌ مجهول) لا يقول
# شيئاً عن صحّة المزوّد، وخطأُ الوصول (401/403/429) يقول شيئاً عن **إعدادنا**
# أو حصّتنا لا عن توافره. كلاهما يُسجَّل ليُرى، ولا يُحسَب على القاطع.
_LAST_REQUEST_ERROR: dict[str, Any] | None = None
_LAST_ACCESS_ERROR: dict[str, Any] | None = None
_ACCESS_STATUS_CODES = frozenset({401, 403, 429})


def circuit_breaker_state() -> dict[str, Any]:
    remaining = max(0.0, _BREAKER_OPEN_UNTIL - time.monotonic())
    return {
        "provider": "open-meteo",
        "state": "open" if remaining > 0 else "closed",
        "failure_count": _BREAKER_FAILURES,
        "opens_after_failures": BREAKER_FAILURE_THRESHOLD,
        "reset_after_s": int(BREAKER_RESET_S),
        "open_remaining_s": round(remaining, 3),
        "last_error": _LAST_ERROR,
        "last_success_age_s": (
            None if _LAST_SUCCESS_S is None else round(time.monotonic() - _LAST_SUCCESS_S, 3)
        ),
        "last_request_error": _LAST_REQUEST_ERROR,
        "last_access_error": _LAST_ACCESS_ERROR,
    }


def _record_success() -> None:
    global _BREAKER_FAILURES, _BREAKER_OPEN_UNTIL, _LAST_ERROR, _LAST_SUCCESS_S
    _BREAKER_FAILURES = 0
    _BREAKER_OPEN_UNTIL = 0.0
    _LAST_ERROR = None
    _LAST_SUCCESS_S = time.monotonic()


def _record_failure(exc: Exception) -> None:
    global _BREAKER_FAILURES, _BREAKER_OPEN_UNTIL, _LAST_ERROR
    _BREAKER_FAILURES += 1
    _LAST_ERROR = redact_api_key(str(exc))
    if _BREAKER_FAILURES >= BREAKER_FAILURE_THRESHOLD:
        _BREAKER_OPEN_UNTIL = time.monotonic() + BREAKER_RESET_S


def classify_upstream_error(exc: Exception) -> str:
    """يصنّف عطلَ نداءٍ منبعيّ إلى ما **يقيسه** فعلاً.

    - ``provider``: شبكة/مهلة/5xx — المزوّدُ نفسُه متعثّر ⇒ يُحسَب على القاطع.
    - ``access``: 401/403/429 — إعدادُنا أو حصّتُنا ⇒ حالةٌ مستقلّة، لا قاطع.
    - ``request``: بقيّة 4xx — طلبُنا نحن مرفوض (معرّفُ نموذجٍ متقاعد، معامِلٌ
      مجهول) ⇒ يُسجَّل ليُرى، ولا يُحسَب على القاطع.

    **العطلُ الذي وُجِد لأجله:** كان كلُّ ``Exception`` يزيد عدّادَ القاطع، فمستخدمٌ
    يختار من الواجهة نموذجاً رفضه المزوّد ثلاثَ مرّات كان يُطفئ الطقسَ **لكلّ**
    المستخدمين — حتّى ``best_match`` — ثلاثين ثانية. رفضُ معرّفٍ ليس عطلَ مزوّد.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in _ACCESS_STATUS_CODES:
            return "access"
        if 400 <= code < 500:
            return "request"
        return "provider"
    return "provider"


def _record_request_error(exc: httpx.HTTPStatusError) -> None:
    global _LAST_REQUEST_ERROR
    _LAST_REQUEST_ERROR = {
        "status_code": exc.response.status_code,
        "reason": _upstream_reason(exc.response),
        "at_monotonic_s": round(time.monotonic(), 3),
    }


def _record_access_error(exc: httpx.HTTPStatusError) -> None:
    global _LAST_ACCESS_ERROR
    _LAST_ACCESS_ERROR = {
        "status_code": exc.response.status_code,
        "reason": _upstream_reason(exc.response),
        "at_monotonic_s": round(time.monotonic(), 3),
    }


def _upstream_reason(response: httpx.Response) -> str | None:
    """سببُ Open-Meteo كما أعلنه (``{"error": true, "reason": "..."}``) إن وُجِد."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — جسمٌ غيرُ JSON: لا سبب، لا انهيار
        return None
    reason = body.get("reason") if isinstance(body, dict) else None
    return redact_api_key(str(reason)[:200]) if reason else None


def _as_list(payload: dict[str, Any], section: str, key: str) -> list[Any]:
    value = (payload.get(section) or {}).get(key)
    return value if isinstance(value, list) else []


# حقولُ **هذه الطبقة** (تطبيعُ المزوّد) التي يُقبَل تصفيرُها عند الغياب.
#
# **وتصحيحٌ يُسجَّل:** أُعلِن هذا الثابتُ أوّلاً باسم `_DAILY_ZERO_COERCED_FIELDS`
# بدعوى أنّ التعليقَ أدناه يُحيل إلى اسمٍ «بلا تعريفٍ في الشجرة». والدعوى خطأ:
# الاسمُ مُعرَّفٌ في `canonical_weather_state.py:273` بقيمةٍ أخرى
# (`wind_max_ms` — أسماءُ الطبقة القانونيّة) وله اختبارُه. وسببُ الخطأ أنّ بحثي
# جرى ودليلُ عملِ الصَّدَفة في خدمةٍ أخرى، فلم يبلغ هذا الملفَّ أصلاً —
# **صفرُ نتائجَ ليس دليلَ غياب، بل دليلَ أنّ بحثي لم يبلغ**.
#
# فأُعيدت التسميةُ إلى اسمٍ يخصّ الطبقة: اسمان متطابقان بقيمتين مختلفتين في
# خدمةٍ واحدة هما بعينهما الالتباسُ الذي وُجِد الاسمُ ليمنعه. والقائمتان
# تصفان طبقتين لا تناقضاً: هنا أسماءُ حقول المزوّد المُطبَّعة
# (`wind_max_kmh`)، وهناك أسماءُ الحالة القانونيّة (`wind_max_ms`).
#
# وأساسُ الاستثناء مكتوبٌ لا مُفترَض: «لا مطر» و«لا رياح» قراءتان معقولتان للصفر
# في مجموعٍ يوميّ. وما عداهما — الحرارةُ والرطوبةُ والغيومُ والقراءاتُ الساعيّةُ
# والآنيّة — يبقى `None` عند الغياب.
#
# **وعلاقةُ الطبقتين صارت بياناً بعد أن كانت نثراً.** الشرحُ أعلاه يصف التقابل
# (`wind_max_kmh` هنا ⇄ `wind_max_ms` هناك) وصفاً صحيحاً، لكنّ الوصفَ لا يربط:
# القائمتان كانتا **شرطين يتّفقان اليوم** لا تعريفاً واحداً، ولا ملفَّ في الشجرة
# يذكرهما معاً. وقيس العطلُ بالزرع لا بالقراءة: أُضيف حقلٌ ثالثٌ مُصفَّرٌ هنا
# ومُعلَنٌ باسمه، فمرّت **١٦٨ حالةً خضراء** بينما القيدُ المنشورُ للمستهلك ما زال
# يسمّي اثنين من ثلاثة — أي قاعدةٌ ضيّقةٌ تحت اسمٍ عريض، وهو أسوأ من لا قاعدة
# لأنّ المستهلكَ يقرأ في `limitations` أنّ التصفيرَ مَحصورٌ فيما سُمّي.
#
# فصار **التقابلُ نفسُه** هو التعريفَ الواحد: مفتاحُه اسمُ هذه الطبقة، وقيمتُه
# اسمُ الطبقة القانونيّة الذي **يجب** أن يبلغ المستهلك. والتسلسلُ (الأسماءُ
# المُعلَنة) يُشتقّ منه فلا يُحرَّر مرّتين.
#
# **وخرج منه `precipitation_mm` (2026-09-04).** كان مُعلَناً هنا بحجّة أنّ «لا مطر»
# قراءةٌ معقولةٌ للصفر — وهي معقولةٌ للعرض، **وكاذبةٌ للريّ**: المطرُ الأخير يُطرَح من
# احتياج الريّ، فالصفرُ المُقنَّع يرفع الكمّيّةَ الموصى بها. أي أنّ انحيازَ الغياب في
# اتّجاه **الإذن بالريّ**، وهو الاتّجاه الذي يُغرِق حقلاً. والإعلانُ كان يجعله مرئيّاً
# لا مقبولاً؛ ومستهلكُ الريّ الآن يفشل مغلقاً عند الغياب، فالتصفيرُ هنا كان يمنعه من
# أن يرى الغيابَ أصلاً — حاجزٌ عند الحافّة يُبطِل فشلاً مُغلَقاً في النواة.
# **وخرجت منه الرياحُ (2026-09-22)، والحجّةُ التي أبقتها سقطت بالقياس لا بالرأي.**
# كان المكتوبُ هنا وفي حارسِه: «والرياحُ تبقى: لا مستهلكَ يطرحها من كمّيّةٍ يُصدِرها
# لمزارع». والمستهلكُ موجود:
# `services/sahool-platform/api/phase_runtime_workers.py:608` يمرّر `wind_max_ms`
# إلى `wind_2m_ms` في `get_et0_product`، و`et0_mm` يقود `compute_daily_ledger_entry`
# — دفترَ الماء الذي يُصدِر كمّيّةَ الريّ.
#
# والاتّجاهُ معكوسُ اتّجاه المطر وكلاهما ضرر: في Penman-Monteith يدخل `u2` بسطاً
# ومقاماً، فريحٌ صفرٌ **تُنقِص** ET0 ⇒ احتياجاً أقلّ ⇒ ريّاً دون الحاجة وإجهادَ عطش.
# وانحيازُ المطر كان إلى الإغراق؛ فالغيابُ المُقنَّع يكذب في الاتّجاهين.
#
# **والعطبُ الأدقّ أنّ التصفيرَ كان يُعمي مستهلكاً صادقاً:** في الدالّة نفسِها يُعلِن
# العاملُ غيابَ المطر صراحةً (`rain_assumed_zero = _precip is None`) — ولا يستطيع مثلَها
# للرياح لأنّ الحافّةَ صفّرتها قبل أن يراها. حاجزٌ عند الحافّة يُبطِل صدقاً في النواة،
# وهو الصنفُ نفسُه الذي أُغلق للمطر. و`penman_monteith_et0_mm` يقبل `None` سلفاً
# فيهبط إلى `hargreaves` أو يُعلن `insufficient` — الصدقُ يبلغ آليّةً قائمة.
#
# فصارت القائمةُ فارغة: لا حقلَ يُصفَّر عند هذه الحافّة، ولا قيدَ يُنشَر عنه. وقيدٌ
# يُعلَن ولا وجودَ له أسوأُ من غيابه — يُدرِّب قارئَه على تجاهل القيود.
_DAILY_ZERO_COERCED_FIELD_MAP: dict[str, str] = {}
_DAILY_ZERO_COERCED_SOURCE_FIELDS = tuple(_DAILY_ZERO_COERCED_FIELD_MAP)
#: أسماءُ الطبقة القانونيّة المقابلة — ما **يجب** أن يسمّيه قيدُ المستهلك.
_DAILY_ZERO_COERCED_PUBLISHED_FIELDS = tuple(_DAILY_ZERO_COERCED_FIELD_MAP.values())


def _at(values: list[Any], idx: int, default: Any = None) -> Any:
    if idx < 0 or idx >= len(values):
        return default
    value = values[idx]
    return default if value is None else value


#: Open-Meteo values are a model grid cell's, not a station at the requested point.
SOURCE_KIND_MODEL_GRID_CELL = "model_grid_cell"
_MAX_UTC_OFFSET_SECONDS = 18 * 3600


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _utc_offset_seconds(payload: dict[str, Any]) -> int | None:
    offset = _finite_number(payload.get("utc_offset_seconds"))
    if offset is None or abs(offset) > _MAX_UTC_OFFSET_SECONDS or offset != int(offset):
        return None
    return int(offset)


def provider_location_provenance(
    source_payload: dict[str, Any] | None, *, lat: float, lon: float
) -> dict[str, Any]:
    """R-SX01: the requested point and the provider's grid cell/elevation, kept apart.

    Open-Meteo answers with the grid cell it used (``latitude``/``longitude``) and the
    elevation it processed at (``elevation``); ``location`` holds the requested point. Absent
    or malformed provider metadata is ``None`` — never back-filled with the request.
    """
    payload = source_payload if isinstance(source_payload, dict) else {}
    cell_lat = _finite_number(payload.get("latitude"))
    cell_lon = _finite_number(payload.get("longitude"))
    return {
        "requested_location": {"lat": lat, "lon": lon},
        "source_grid_location": (
            {"lat": cell_lat, "lon": cell_lon}
            if cell_lat is not None and cell_lon is not None
            else None
        ),
        "source_elevation_m": _finite_number(payload.get("elevation")),
        "utc_offset_seconds": _utc_offset_seconds(payload),
        "source_kind": SOURCE_KIND_MODEL_GRID_CELL,
    }


def provider_valid_time(local_time: Any, utc_offset_seconds: int | None) -> str | None:
    """Provider wall-clock ``time`` + declared ``utc_offset_seconds`` ⇒ offset-aware ISO.

    Under ``timezone=auto`` Open-Meteo's ``time`` is local wall time without an offset;
    alone it names no instant. No declared offset ⇒ ``None`` (never assumed UTC).
    """
    parsed = _parse_provider_time(local_time)
    if parsed is None:
        return None
    if parsed.tzinfo is not None:
        return parsed.isoformat()
    if utc_offset_seconds is None:
        return None
    return parsed.replace(tzinfo=timezone(timedelta(seconds=utc_offset_seconds))).isoformat()


async def fetch_thermal_series(
    lat: float, lon: float, *, days: int = 3, model: str = "best_match"
) -> dict[str, Any]:
    """سلسلة خام لمنتج الإجهاد الحراريّ: Tmax/Tmin يوميّة + حرارة/رطوبة/نهار ساعيّة.

    تُعيد المصفوفات الخام (لا تطبيع) كي يحسب ``thermal_stress`` بصدق كامل التحكّم.
    """
    days = max(1, min(int(days or 3), 16))
    params: dict[str, Any] = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max,temperature_2m_min,sunrise,sunset",
        "hourly": "temperature_2m,relative_humidity_2m,is_day",
        "forecast_days": days,
        "timezone": "auto",
    }
    if model and model not in {"best_match", "auto"}:
        params["models"] = model
    data = await _fetch_json(FORECAST_URL, params)
    daily = data.get("daily") or {}
    hourly = data.get("hourly") or {}
    return {
        "daily_max_c": daily.get("temperature_2m_max") or [],
        "daily_min_c": daily.get("temperature_2m_min") or [],
        "daily_time": daily.get("time") or [],
        "hourly_temp_c": hourly.get("temperature_2m") or [],
        "hourly_rh_pct": hourly.get("relative_humidity_2m") or [],
        "hourly_is_daytime": hourly.get("is_day") or [],
    }


async def fetch_daily_wind_temp_rain(
    lat: float, lon: float, *, days: int = 3, model: str = "best_match"
) -> dict[str, Any]:
    """سلسلة يوميّة خام (رياح/هبّات/حرارة/مطر) لمنتجَي الرقود والتلقيح."""
    days = max(1, min(int(days or 3), 16))
    params: dict[str, Any] = {
        "latitude": lat,
        "longitude": lon,
        "daily": (
            "temperature_2m_max,temperature_2m_min,wind_speed_10m_max,"
            "wind_gusts_10m_max,precipitation_sum"
        ),
        "forecast_days": days,
        "timezone": "auto",
        "wind_speed_unit": "ms",
    }
    if model and model not in {"best_match", "auto"}:
        params["models"] = model
    data = await _fetch_json(FORECAST_URL, params)
    d = data.get("daily") or {}
    return {
        "daily_max_c": d.get("temperature_2m_max") or [],
        "daily_min_c": d.get("temperature_2m_min") or [],
        "wind_speed_max_mps": d.get("wind_speed_10m_max") or [],
        "wind_gust_max_mps": d.get("wind_gusts_10m_max") or [],
        "precip_sum_mm": d.get("precipitation_sum") or [],
    }


async def fetch_archive_hourly_temps(
    lat: float, lon: float, *, start_date: str, end_date: str
) -> dict[str, Any]:
    """سلسلة حرارة ساعيّة من الأرشيف التاريخي لحساب تراكم البرودة الموسميّ."""
    params: dict[str, Any] = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_date,
        "end_date": end_date,
        "hourly": "temperature_2m",
        "timezone": "GMT",
    }
    data = await _fetch_json(ARCHIVE_URL, params)
    h = data.get("hourly") or {}
    return {"hourly_temp_c": h.get("temperature_2m") or [], "hourly_time": h.get("time") or []}


def _sanitize_httpx_exception(exc: Exception) -> None:
    """Redact any Open-Meteo apikey from an httpx exception's args and request URL in place."""
    if exc.args:
        exc.args = tuple(redact_api_key(a) if isinstance(a, str) else a for a in exc.args)
    open_meteo_policy.sanitize_httpx_error(exc)


async def _fetch_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    if _BREAKER_OPEN_UNTIL > time.monotonic():
        raise RuntimeError("Open-Meteo circuit breaker is open")
    target_url, req_params = prepare_open_meteo_request(url, params)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            response = await client.get(target_url, params=req_params)
            response.raise_for_status()
            data = response.json()
            _record_success()
            return data
    except Exception as exc:  # noqa: BLE001
        _sanitize_httpx_exception(exc)
        kind = classify_upstream_error(exc)
        if kind == "request":
            _record_request_error(exc)  # type: ignore[arg-type]
        elif kind == "access":
            _record_access_error(exc)  # type: ignore[arg-type]
        else:
            _record_failure(exc)
        raise


async def fetch_hourly_fao_et0_precipitation(
    lat: float, lon: float, *, horizon_hours: int = 48, model: str = "best_match"
) -> dict[str, Any]:
    """Fetch provider-native hourly FAO ET0 and precipitation in canonical UTC hours."""
    horizon_hours = max(1, min(int(horizon_hours), 384))
    forecast_days = max(1, min(16, (horizon_hours + 23) // 24 + 1))
    params: dict[str, Any] = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "et0_fao_evapotranspiration,precipitation",
        "forecast_days": forecast_days,
        "timezone": "UTC",
    }
    if model and model not in {"best_match", "auto"}:
        params["models"] = model
    return await _fetch_json(FORECAST_URL, params)


async def fetch_current(lat: float, lon: float, *, model: str = "best_match") -> dict[str, Any]:
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": ",".join(
            [
                "temperature_2m",
                "relative_humidity_2m",
                "precipitation",
                "weather_code",
                "cloud_cover",
                "wind_speed_10m",
                "wind_direction_10m",
                "wind_gusts_10m",
                "is_day",
                "surface_pressure",
            ]
        ),
        "hourly": ",".join(
            [
                "temperature_2m",
                "relative_humidity_2m",
                "precipitation",
                "wind_speed_10m",
                "wind_direction_10m",
                "wind_gusts_10m",
                "et0_fao_evapotranspiration",
                "vapour_pressure_deficit",
                "soil_temperature_6cm",
                "soil_moisture_1_to_3cm",
                "cloud_cover",
                "surface_pressure",
            ]
        ),
        "forecast_days": 1,
        "timezone": "auto",
        "wind_speed_unit": "kmh",
    }
    if model and model not in {"best_match", "auto"}:
        params["models"] = model
    data = await _fetch_json(FORECAST_URL, params)
    current = data.get("current") or {}
    return normalize_current(current, lat=lat, lon=lon, source_payload=data, model=model)


def _observed_speed(value: Any) -> float | None:
    # Provider observations must be JSON numbers. Never coerce text or booleans.
    return _finite_number(value) if isinstance(value, (int, float)) else None


def normalize_current(
    current: dict[str, Any],
    *,
    lat: float,
    lon: float,
    source_payload: dict[str, Any] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    source_payload = source_payload or {}
    provenance = provider_location_provenance(source_payload, lat=lat, lon=lon)

    # قراءةٌ غائبة ليست صفراً: رياحٌ مفقودةٌ تصير «هدوءاً» وهي أكثرُ الحالات
    # إذناً بالرشّ، ومطرٌ مفقودٌ يصير «جفافاً». والقَسرُ إلى صفرٍ لا يُنتِج قيمةً
    # محافظة بل قيمةً **متساهلة** — يُقرَأ غيابُ القياس إذناً. و`operation_suitability`
    # مبنيٌّ على `None = مفقود` سلفاً، فالصدقُ هنا يبلغ آليّةَ الفشل المغلق القائمة.
    wind_kmh = _observed_speed(current.get("wind_speed_10m"))
    gust_kmh = _observed_speed(current.get("wind_gusts_10m"))
    return {
        "location": {"lat": lat, "lon": lon},
        "temperature_c": current.get("temperature_2m"),
        "humidity_pct": current.get("relative_humidity_2m"),
        "wind_speed_ms": round(wind_kmh / 3.6, 3) if wind_kmh is not None else None,
        "wind_speed_10m_kmh": wind_kmh,
        "wind_direction_deg": current.get("wind_direction_10m"),
        "wind_direction_10m_deg": current.get("wind_direction_10m"),
        "wind_direction_source": "open-meteo",
        "wind_gusts_ms": round(float(gust_kmh) / 3.6, 3) if gust_kmh is not None else None,
        "wind_gusts_10m_kmh": gust_kmh,
        "precipitation_mm": current.get("precipitation"),
        "cloud_cover_pct": current.get("cloud_cover"),
        "surface_pressure_hpa": current.get("surface_pressure"),
        "weather_code": current.get("weather_code"),
        "is_day": bool(current.get("is_day")) if current.get("is_day") is not None else None,
        "time": current.get("time"),
        "timestamp": current.get("time"),
        # R-SX01: the instant ``time`` names, from the declared offset (additive).
        "valid_time": provider_valid_time(current.get("time"), provenance["utc_offset_seconds"]),
        "source": "open-meteo",
        "model": model,
        "timezone": source_payload.get("timezone"),
        **provenance,
    }


async def fetch_forecast(
    lat: float, lon: float, *, days: int = 7, model: str = "best_match"
) -> dict[str, Any]:
    days = max(1, min(int(days or 7), 16))
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": ",".join(
            [
                "weather_code",
                "temperature_2m_max",
                "temperature_2m_min",
                "precipitation_sum",
                "et0_fao_evapotranspiration",
                "sunshine_duration",
                "wind_speed_10m_max",
                "sunrise",
                "sunset",
                "daylight_duration",
                "shortwave_radiation_sum",
                # مدخلا Penman-Monteith اليوميّان: الرطوبة **المتوسّطة** والريح **المتوسّطة**
                # (لا القصوى) — دونهما يسقط ET0 إلى Hargreaves المتدهور.
                "relative_humidity_2m_mean",
                "wind_speed_10m_mean",
            ]
        ),
        "forecast_days": days,
        "timezone": "auto",
        "wind_speed_unit": "kmh",
    }
    if model and model not in {"best_match", "auto"}:
        params["models"] = model
    data = await _fetch_json(FORECAST_URL, params)
    return normalize_daily(data, lat=lat, lon=lon, source="open-meteo", model=model)


async def fetch_historical(
    lat: float, lon: float, *, start_date: str, end_date: str
) -> dict[str, Any]:
    # Keep the existing archive selection, which can blend IFS, ERA5 and ERA5-Land.
    # Calling it ERA5 would claim a homogeneous reanalysis we did not request.
    model = "best_match"
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_date,
        "end_date": end_date,
        "models": model,
        "daily": ",".join(
            [
                "weather_code",
                "temperature_2m_max",
                "temperature_2m_min",
                "precipitation_sum",
                "et0_fao_evapotranspiration",
                "shortwave_radiation_sum",
                "wind_speed_10m_max",
            ]
        ),
        "timezone": "auto",
        "wind_speed_unit": "kmh",
    }
    data = await _fetch_json(ARCHIVE_URL, params)
    return normalize_daily(data, lat=lat, lon=lon, source="open-meteo-archive", model=model)


def normalize_daily(
    data: dict[str, Any], *, lat: float, lon: float, source: str, model: str
) -> dict[str, Any]:
    daily = data.get("daily") or {}
    times = daily.get("time") if isinstance(daily.get("time"), list) else []
    days: list[dict[str, Any]] = []
    for idx, day in enumerate(times):
        sunshine_s = _at(_as_list(data, "daily", "sunshine_duration"), idx)
        daylight_s = _at(_as_list(data, "daily", "daylight_duration"), idx)
        wind_max_kmh = _at(_as_list(data, "daily", "wind_speed_10m_max"), idx)
        wind_mean_kmh = _at(_as_list(data, "daily", "wind_speed_10m_mean"), idx)
        days.append(
            {
                "date": day,
                # قراءةٌ حراريّة غائبة تبقى ``None`` — لا تُصفَّر. صفرٌ مُقنَّع يمرّ
                # ``_finite`` في نواة GDD فيُحتسَب يوماً صالحاً بمساهمة صفر: يبخس
                # التراكم **ويُضخّم** عدد الأيّام المرصودة ونسبة التغطية معاً. و``0.0°C``
                # قراءةٌ فيزيائيّة مشروعة، فلا سبيل لتمييزها من الغياب بعد التصفير.
                # (ولم يبقَ حقلٌ مُصفَّرٌ هنا: خرج المطرُ 2026-09-04، وخرجت الرياحُ
                # 2026-09-22 حين سقطت حجّةُ بقائها بالقياس — انظر
                # ``_DAILY_ZERO_COERCED_FIELD_MAP`` أعلاه.)
                "temp_max_c": _at(_as_list(data, "daily", "temperature_2m_max"), idx),
                "temp_min_c": _at(_as_list(data, "daily", "temperature_2m_min"), idx),
                "precipitation_mm": _at(_as_list(data, "daily", "precipitation_sum"), idx),
                "et0_mm": _at(_as_list(data, "daily", "et0_fao_evapotranspiration"), idx),
                "sunshine_hours": round(float(sunshine_s) / 3600, 2)
                if sunshine_s is not None
                else None,
                "wind_max_ms": round(float(wind_max_kmh) / 3.6, 3)
                if wind_max_kmh is not None
                else None,
                "wind_max_kmh": wind_max_kmh,
                # متوسّط اليوم **على ارتفاع 10م** — الاسم يحمل الارتفاع كي لا يُمرَّر كأنّه
                # ريحُ 2م (التحويل بمعادلة FAO-56 47 عند المستهلك). غائبٌ ⇒ None لا صفر.
                "wind_mean_10m_ms": round(float(wind_mean_kmh) / 3.6, 3)
                if wind_mean_kmh is not None
                else None,
                "rh_mean_pct": _at(_as_list(data, "daily", "relative_humidity_2m_mean"), idx),
                "weather_code": _at(_as_list(data, "daily", "weather_code"), idx),
                "sunrise": _at(_as_list(data, "daily", "sunrise"), idx),
                "sunset": _at(_as_list(data, "daily", "sunset"), idx),
                "daylight_hours": round(float(daylight_s) / 3600, 2)
                if daylight_s is not None
                else None,
                "solar_radiation_mj_m2": _at(
                    _as_list(data, "daily", "shortwave_radiation_sum"), idx
                ),
            }
        )
    return {
        "location": {"lat": lat, "lon": lon},
        "range": {"start": times[0] if times else None, "end": times[-1] if times else None},
        "days": days,
        "source": source,
        "model": model,
        "timezone": data.get("timezone"),
        # R-SX01: the provider's grid cell and elevation beside the requested point.
        **provider_location_provenance(data, lat=lat, lon=lon),
    }


#: متغيّراتُ ``current`` لعيّنة البلاطة/النقطة. ``weather_code`` و``is_day`` و``pressure_msl``
#: يقرؤها ``normalize_current``/التطبيعُ أدناه؛ لم تكن تُطلَب فكانت ``None`` دائماً (W1-22: صارت
#: المنصّةُ تقرأ عيّنةَ النقطة من هنا بدل موصّلها الذي كان يطلبها).
_TILE_CURRENT_KEYS: tuple[str, ...] = (
    "temperature_2m",
    "relative_humidity_2m",
    "precipitation",
    "cloud_cover",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "surface_pressure",
    "pressure_msl",
    "weather_code",
    "is_day",
)

#: متغيّراتُ ``hourly``. الحقولُ الساعيّةُ وحدها (ET0/VPD/التربة/احتمالُ المطر) لا يُعيدها
#: ``current``، فتُقرأ لـ``now`` من صفّ ساعة ``current.time`` — انظر ``_HOURLY_ONLY_SAMPLE_FIELDS``.
_TILE_HOURLY_KEYS: tuple[str, ...] = (
    "temperature_2m",
    "relative_humidity_2m",
    "precipitation",
    "precipitation_probability",
    "cloud_cover",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "weather_code",
    "et0_fao_evapotranspiration",
    "vapour_pressure_deficit",
    "soil_temperature_0cm",
    "soil_temperature_6cm",
    "soil_temperature_18cm",
    "soil_temperature_54cm",
    "soil_moisture_0_to_1cm",
    "soil_moisture_1_to_3cm",
    "soil_moisture_3_to_9cm",
    "surface_pressure",
    "pressure_msl",
)

#: حقلُ العيّنة ⇐ متغيّرُ ``hourly`` الذي لا مقابلَ له في ``current``. لـ``now`` كانت هذه تُصفَّر
#: إلى ``None`` مع أنّ صفّ الساعة الحاليّة في الحمولة نفسِها، فخسرت المنصّةُ VPD وET0 ورطوبةَ
#: التربة حين انتقلت إلى هذه الخدمة (W1-22). القيمةُ من المزوّد لا مشتقّة، وصفُّها مُعلَن.
_HOURLY_ONLY_SAMPLE_FIELDS: dict[str, str] = {
    "et0_mm": "et0_fao_evapotranspiration",
    "vpd_kpa": "vapour_pressure_deficit",
    "precipitation_probability_pct": "precipitation_probability",
    "soil_temperature_0cm_c": "soil_temperature_0cm",
    "soil_temperature_6cm_c": "soil_temperature_6cm",
    "soil_temperature_18cm_c": "soil_temperature_18cm",
    "soil_temperature_54cm_c": "soil_temperature_54cm",
    "soil_moisture_0_to_1cm_m3m3": "soil_moisture_0_to_1cm",
    "soil_moisture_1_to_3cm_m3m3": "soil_moisture_1_to_3cm",
    "soil_moisture_3_to_9cm_m3m3": "soil_moisture_3_to_9cm",
}

#: حقلُ ``current`` ⇐ متغيّرُ ``hourly`` المقابل. لـ``now`` حين يُعيد المزوّدُ ``current`` بقيمةٍ
#: ``null`` يُقرأ صفُّ ساعة ``current.time`` بدلها (تكافؤُ الموصّل المُزال)، ويُسمّى الحقلُ في
#: ``current_fields_from_hourly:`` — **الغيابُ في الاثنين يبقى ``None``**، والصفرُ المرصودُ لا يُستبدَل.
_CURRENT_FIELDS_WITH_HOURLY_FALLBACK: dict[str, str] = {
    "temperature_c": "temperature_2m",
    "humidity_pct": "relative_humidity_2m",
    "precipitation_mm": "precipitation",
    "cloud_cover_pct": "cloud_cover",
    "wind_speed_10m_kmh": "wind_speed_10m",
    "wind_direction_10m_deg": "wind_direction_10m",
    "wind_gusts_10m_kmh": "wind_gusts_10m",
    "surface_pressure_hpa": "surface_pressure",
    "pressure_msl_hpa": "pressure_msl",
    "weather_code": "weather_code",
}


def _fill_null_current_from_hourly(
    sample: dict[str, Any], current: dict[str, Any], hourly: dict[str, Any], row_idx: int
) -> list[str]:
    """يملأ حقولَ ``current`` الفارغة من صفّ الساعة ويُعيد أسماءَها. لا صفّ ⇒ لا ملء."""
    filled: list[str] = []
    for field_name, hourly_key in _CURRENT_FIELDS_WITH_HOURLY_FALLBACK.items():
        # A present but rejected current observation is not a null to backfill.
        if current.get(hourly_key) is not None or sample.get(field_name) is not None:
            continue
        value = _at(hourly.get(hourly_key) or [], row_idx)
        if hourly_key in {"wind_speed_10m", "wind_gusts_10m"}:
            value = _observed_speed(value)
        if value is None:
            continue
        sample[field_name] = value
        filled.append(field_name)
    # المشتقّاتُ تتبع أصلَها: السرعةُ بالمتر/ث والاتّجاهُ المكرَّر.
    if "wind_speed_10m_kmh" in filled:
        sample["wind_speed_ms"] = round(float(sample["wind_speed_10m_kmh"]) / 3.6, 3)
    if "wind_gusts_10m_kmh" in filled:
        sample["wind_gusts_ms"] = round(float(sample["wind_gusts_10m_kmh"]) / 3.6, 3)
    if "wind_direction_10m_deg" in filled:
        sample["wind_direction_deg"] = sample["wind_direction_10m_deg"]
    return filled


async def fetch_tile_sample(
    lat: float, lon: float, *, time_key: str = "now", model: str = "best_match"
) -> dict[str, Any]:
    # Include the current local day plus the complete requested offset. The
    # operation-window contract permits up to 168h; three days cannot cover it.
    forecast_days = max(3, (_hour_offset(time_key) + 23) // 24 + 1)
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": ",".join(_TILE_CURRENT_KEYS),
        "hourly": ",".join(_TILE_HOURLY_KEYS),
        "forecast_days": forecast_days,
        "timezone": "auto",
        "wind_speed_unit": "kmh",
    }
    if model and model not in {"best_match", "auto"}:
        params["models"] = model
    data = await _fetch_json(FORECAST_URL, params)
    return normalize_tile_sample(data, lat=lat, lon=lon, time_key=time_key, model=model)


def _hour_offset(time_key: str) -> int:
    if time_key in {"now", "0", "+0h"}:
        return 0
    if time_key.startswith("+") and time_key.endswith("h"):
        try:
            return max(0, int(time_key[1:-1]))
        except ValueError:
            return 0
    return 0


def _parse_provider_time(value: Any) -> datetime | None:
    """يقرأ طابعَ Open-Meteo (``2026-09-05T13:00`` أو ``…T13:15``)؛ ``None`` لِما لا يُقرأ."""
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def resolve_hourly_index(
    times: list[Any] | None, anchor_time: Any, offset_hours: int
) -> dict[str, Any]:
    """يحلّ ``+Nh`` إلى **فهرسٍ بطابعه الزمنيّ**، لا بموضعه في المصفوفة.

    **العطلان المقيسان اللذان يُغلَقان هنا** (كانا ``idx = offset``):

    1. مصفوفاتُ Open-Meteo الساعيّة تبدأ من **منتصف ليل** أوّل يومٍ لا من الساعة
       الحاليّة؛ فـ``+1h`` في الثالثة عصراً كان يُرجِع **01:00 فجراً** — أربعَ
       عشرةَ ساعةً في الماضي — بلا رسالةٍ ولا علامة.
    2. نموذجٌ خطوتُه ٦ ساعات (AIFS) يُرجِع سلسلةً أخفّ؛ فـ``+6h`` بالموضع كان
       يُرجِع **+36h**، و``+1h`` يُرجِع **+6h**. إضافةُ نموذجٍ بخطوةٍ مختلفة كانت
       ستفتح خطأً زمنيّاً صامتاً.

    **السياسة، مُعلَنةً لا مخفيّة:** المرساةُ ساعةُ ``current.time`` مُدوَّرةً
    للأسفل؛ الهدفُ المرساة + N. طابعٌ مطابقٌ ⇒ ``exact``. لا مطابق ⇒ الأقربُ
    زمنيّاً (والأسبقُ عند التعادل) مع ``policy = "nearest"`` و``delta_hours`` وقيدٌ
    مسمّى في ``limitations`` — فلا يُقرأ ``+6h`` على أنّه ``+1h`` أبداً. لا مرساة ⇒
    ``unanchored`` بلا فهرس: **لا قيمة أصدقُ من قيمةٍ من زمنٍ مجهول.**
    """
    out: dict[str, Any] = {
        "requested_offset_hours": int(offset_hours),
        "anchor": None,
        "target": None,
        "resolved": None,
        "index": None,
        "policy": "unanchored",
        "delta_hours": None,
        "limitations": [],
    }
    anchor = _parse_provider_time(anchor_time)
    if anchor is None:
        out["limitations"].append("sampling_anchor_unavailable")
        return out
    anchor = anchor.replace(minute=0, second=0, microsecond=0)
    target = anchor + timedelta(hours=int(offset_hours))
    out["anchor"] = anchor.isoformat(timespec="minutes")
    out["target"] = target.isoformat(timespec="minutes")
    parsed = [(i, _parse_provider_time(t)) for i, t in enumerate(times or [])]
    parsed = [(i, t) for i, t in parsed if t is not None]
    if not parsed:
        out["policy"] = "empty_series"
        out["limitations"].append("hourly_series_empty")
        return out
    for i, t in parsed:
        if t == target:
            out.update(index=i, resolved=str((times or [])[i]), policy="exact", delta_hours=0.0)
            return out
    i, t = min(parsed, key=lambda p: (abs((p[1] - target).total_seconds()), p[1] > target))
    delta = round((t - target).total_seconds() / 3600.0, 2)
    out.update(index=i, resolved=str((times or [])[i]), policy="nearest", delta_hours=delta)
    out["limitations"].append(f"requested_time_not_in_series:nearest_used:delta_hours={delta:+.2f}")
    return out


def normalize_tile_sample(
    data: dict[str, Any], *, lat: float, lon: float, time_key: str, model: str
) -> dict[str, Any]:
    offset = _hour_offset(time_key)
    hourly = data.get("hourly") or {}
    current = data.get("current") or {}
    times = hourly.get("time") if isinstance(hourly.get("time"), list) else []
    if time_key == "now" and current:
        sample = normalize_current(current, lat=lat, lon=lon, source_payload=data)
        sample["pressure_msl_hpa"] = current.get("pressure_msl")
        # الحقولُ الساعيّةُ وحدها من صفّ ساعة ``current.time`` (بالطابع لا بالموضع). حقولُ
        # ``current`` عند طابعها، وصفُّ الساعة يُسمّى ``hourly_row_time`` مع قيدٍ حين يختلفان —
        # إعلانان لا يُخفي أحدُهما الآخر. لا صفّ (لا مرساة/سلسلة فارغة) ⇒ ``None`` بصدق.
        row = resolve_hourly_index(times, current.get("time"), 0)
        row_idx = row["index"] if row["index"] is not None else -1
        for field_name, hourly_key in _HOURLY_ONLY_SAMPLE_FIELDS.items():
            sample[field_name] = _at(hourly.get(hourly_key) or [], row_idx)
        filled_from_hourly = (
            _fill_null_current_from_hourly(sample, current, hourly, row_idx)
            if row["policy"] == "exact"
            else []
        )
        limitations = list(row["limitations"])
        hourly_row_time = row["resolved"]
        if hourly_row_time is not None and hourly_row_time != current.get("time"):
            limitations.append(f"hourly_only_fields_from:{hourly_row_time}")
        if filled_from_hourly:
            limitations.append(
                f"current_fields_from_hourly:{','.join(filled_from_hourly)}@{hourly_row_time}"
            )
        resolution: dict[str, Any] = {
            "requested_offset_hours": 0,
            "anchor": current.get("time"),
            "target": current.get("time"),
            "resolved": current.get("time"),
            "hourly_row_time": hourly_row_time,
            "index": row["index"],
            "policy": "current",
            "delta_hours": 0.0,
            "limitations": limitations,
        }
    else:
        # الفهرسُ يُحَلّ بالطابع الزمنيّ لا بالموضع — انظر `resolve_hourly_index`.
        # بلا فهرس (لا مرساة/سلسلة فارغة) تبقى القيمُ `None` بصدق: `_at(-1)`.
        resolution = resolve_hourly_index(times, current.get("time"), offset)
        idx = resolution["index"] if resolution["index"] is not None else -1
        # الافتراضيُّ `None` لا `0` — انظر التعليقَ في `normalize_current`. والفرعُ
        # المقابلُ أعلاه يستعمل `None` للحقول المشتقّة، فهذا يُطابِقه لا يُخالفه.
        wind = _observed_speed(_at(hourly.get("wind_speed_10m") or [], idx))
        gust = _observed_speed(_at(hourly.get("wind_gusts_10m") or [], idx))
        sample = {
            "location": {"lat": lat, "lon": lon},
            "temperature_c": _at(hourly.get("temperature_2m") or [], idx),
            "humidity_pct": _at(hourly.get("relative_humidity_2m") or [], idx),
            "precipitation_mm": _at(hourly.get("precipitation") or [], idx),
            "cloud_cover_pct": _at(hourly.get("cloud_cover") or [], idx),
            "wind_speed_10m_kmh": wind,
            "wind_speed_ms": round(float(wind) / 3.6, 3) if wind is not None else None,
            "wind_direction_10m_deg": _at(hourly.get("wind_direction_10m") or [], idx),
            "wind_direction_deg": _at(hourly.get("wind_direction_10m") or [], idx),
            "wind_direction_source": "open-meteo",
            "wind_gusts_10m_kmh": gust,
            "wind_gusts_ms": round(gust / 3.6, 3) if gust is not None else None,
            **{
                field_name: _at(hourly.get(hourly_key) or [], idx)
                for field_name, hourly_key in _HOURLY_ONLY_SAMPLE_FIELDS.items()
            },
            "surface_pressure_hpa": _at(hourly.get("surface_pressure") or [], idx),
            "pressure_msl_hpa": _at(hourly.get("pressure_msl") or [], idx),
            "weather_code": _at(hourly.get("weather_code") or [], idx),
            "time": _at(times, idx),
            "timestamp": _at(times, idx),
            "source": "open-meteo",
        }
    if time_key != "now" or not current:
        # R-SX01: the offset branch builds its sample by hand; same provenance as ``current``.
        provenance = provider_location_provenance(data, lat=lat, lon=lon)
        sample.update(provenance)
        sample["valid_time"] = provider_valid_time(
            sample.get("time"), provenance["utc_offset_seconds"]
        )
    if sample.get("wind_direction_10m_deg") is None:
        # الموصّلُ المُزال كان يسأل MET.no عن الاتّجاه الغائب؛ هذه الخدمةُ لا تملك ذلك المزوّد بعد.
        # يُعلَن الغيابُ ولا يُنسَب إلى Open-Meteo، والرشُّ يبقى «غيرَ معروف» (فشلٌ مغلق).
        sample["wind_direction_source"] = None
        resolution["limitations"] = [
            *resolution.get("limitations", []),
            "wind_direction_unavailable:no_secondary_provider",
        ]
    sample["model"] = model
    sample["time_key"] = time_key
    sample["time_resolution"] = resolution
    return sample


async def readiness_probe(lat: float = 15.3694, lon: float = 44.1910) -> dict[str, Any]:
    """Small upstream probe used by /readyz.

    It intentionally reuses the real provider adapter so readiness reflects the same
    path used by current/forecast/tile calls. Operators can keep the platform alive
    with degraded status while the circuit breaker protects Open-Meteo from storms.
    """
    try:
        data = await fetch_current(lat, lon, model="best_match")
        return {
            "ok": True,
            "provider": "open-meteo",
            "time": data.get("time"),
            "circuit_breaker": circuit_breaker_state(),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "provider": "open-meteo",
            "error": str(exc),
            "circuit_breaker": circuit_breaker_state(),
        }
