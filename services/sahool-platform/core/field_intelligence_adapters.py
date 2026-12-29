"""
field_intelligence_adapters.py — محوّلات المصادر الحيّة (HTTP).

تستبدل نقاط الحقن (mock) في field_intelligence_coordinator بنداءات HTTP
فعليّة للخدمات (weather/soil/raster). تُستدعى من endpoint التشغيل.

التصميم: كلّ محوّل دالّة تأخذ FieldRequest وتُرجِع dict خام أو None (متعذّر).
صدق: عند فشل/تعذّر الخدمة، تُرجِع None (يُعلَن كمصدر متعذّر) — لا تخترع بيانات.
المهلات وإعادة المحاولة محكومة؛ الأخطاء تُلتقَط ولا تُسقط الطلب كلّه.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from core.field_completeness import current_ndvi
from core.salinity_policy import (
    MIN_CONFIDENCE,
    critical_beside,
    ece_label,
    salinity_by_depth,
)

# عناوين الخدمات الداخليّة (قابلة للضبط من البيئة — افتراضات compose)
WEATHER_URL = os.getenv("WEATHER_SERVICE_URL", "http://sahool-weather-service:8000")
SOIL_URL = os.getenv("SOIL_SERVICE_URL", "http://sahool-soil-service:8000")
PLATFORM_URL = os.getenv("PLATFORM_SERVICE_URL", "http://sahool-platform:8000")
# بوّابة القرار المركزيّة (guardrails-engine /validate) — نفس افتراض supervisor-agent
# (main.py:72). كلّ قرار قابل للتنفيذ يجب أن يمرّ بها فعليّاً قبل أن يصير executable.
GUARDRAILS_URL = os.getenv("GUARDRAILS_URL", "http://sahool-guardrails-engine:8000")
HTTP_TIMEOUT = float(os.getenv("ADAPTER_TIMEOUT", "20.0"))

# راية تفعيل المحوّل الحيّ للحَوكمة (DEFAULT ON — هذه دعوة تفعيل صريحة). عند ضبطها
# "false" يُحذَف guardrails_fn من build_live_adapters ⇒ تبقى الحَوكمة not_evaluated
# ⇒ كلّ قرار استشاريّ فقط (executable=False) — رجوع آمن لسلوك ما قبل التفعيل بلا كود.
LIVE_GUARDRAILS_ENABLED = os.getenv("ENABLE_LIVE_GUARDRAILS", "true").strip().lower() != "false"


def _is_truthy(val: str | None) -> bool:
    """هل قيمة بيئة تعني التفعيل؟ (1/true/yes/on — بلا حساسيّة لحالة الأحرف)."""
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


def _auth_headers(authorization: str | None) -> dict | None:
    """رأس التفويض (Bearer) لتمريره للنقاط المحميّة بـJWT. None ⇒ بلا رأس."""
    return {"Authorization": authorization} if authorization else None


# توكن خدمة-لخدمة (X-Agent-Token == SAHOOL_AGENT_TOKEN) — تطلبه نقاط raster المحميّة
# بـ_require_service_token (مثل /indices الذي يغذّي sensing_adapter). بدونه تُرفَض
# النداءات (503/401) وتُبتلَع ⇒ تغذية الاستشعار ميتة صامتاً (نفس صنف خطأ imagery).
AGENT_TOKEN = os.getenv("SAHOOL_AGENT_TOKEN", "")


def _get_json(
    url: str,
    params: dict | None = None,
    *,
    authorization: str | None = None,
    agent_token: str | None = None,
    tenant_id: str | None = None,
) -> dict | None:
    """نداء GET آمن — يُرجِع JSON أو None عند أيّ فشل (صدق: لا اختراع).

    يمرّر رأس التفويض (Bearer) و/أو توكن الخدمة (X-Agent-Token) و/أو المستأجِر الموثوق
    (X-Tenant-Id، نمط SEC-3: الهُويّة من البوّابة/المنصّة الموثوقة) إن وُجدت — النقاط
    المحميّة tenant-scoped تُرجِع لا صفوف بدونها ⇒ None/فارغ.
    """
    try:
        import httpx
    except ImportError:
        return None  # بيئة بلا httpx — يُعلَن كمتعذّر
    headers = _auth_headers(authorization) or {}
    if agent_token:
        headers["X-Agent-Token"] = agent_token
    if tenant_id:
        headers["X-Tenant-Id"] = str(tenant_id)
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            resp = client.get(url, params=params or {}, headers=headers or None)
            resp.raise_for_status()
            return resp.json()
    except Exception:  # noqa: BLE001 — أيّ فشل → متعذّر (لا نُسقط الطلب)
        return None


# Compatibility for standalone callers. The platform injects clients at composition.
def get_indices_sync(*args, **kwargs):
    from api.raster_service_client import get_indices_sync as read

    return read(*args, **kwargs)


def get_provider_status_sync(**kwargs):
    from api.raster_service_client import get_provider_status_sync as read

    return read(**kwargs)


def get_field_terrain_sync(*args, **kwargs):
    from api.raster_service_client import get_field_terrain_sync as read

    return read(*args, **kwargs)


def fetch_provider_status(
    *, agent_token: str | None = None, reader: Callable | None = None
) -> dict | None:
    """يجلب حالة مزوّدي الصور عبر raster facade — آمن الفشل.

    P2.3: لا يفتح هذا المحوّل عنوان raster-service أو توكنه مباشرة.
    raster متعذّر/بلا httpx ⇒ ``None`` (⇒ ``provider_status`` في البطاقة يبقى missing
    بسبب صريح، لا اختلاق). بيانات وصفيّة غير حسّاسة.
    """
    return (reader or get_provider_status_sync)(timeout_s=HTTP_TIMEOUT)


def fetch_soil_baseline(req, *, agent_token: str | None = None) -> dict | None:
    """يجلب خطّ أساس التربة (SoilGrids) من soil-service ``/v1/soil/soilgrids`` — آمن الفشل.

    يتطلّب lat/lon (خصائص نقطيّة). ``/v1/soil/soilgrids`` محميّ بـ``_require_service_token``
    ⇒ يُمرَّر ``agent_token`` (X-Agent-Token). أيّ تعذّر (بلا إحداثيّات/توكن/تغطية/شبكة)
    ⇒ ``None`` (⇒ ``soil_baseline`` في البطاقة يبقى missing بصدق، لا اختلاق).
    """
    if req.lat is None or req.lon is None:
        return None
    return _get_json(
        f"{SOIL_URL}/v1/soil/soilgrids",
        {"lon": req.lon, "lat": req.lat},
        agent_token=agent_token or AGENT_TOKEN,
    )


def fetch_terrain_summary(
    req, *, tenant_id: str | None = None, reader: Callable | None = None
) -> dict | None:
    """يجلب مُلخّص تضاريس الحقل عبر raster facade — آمن الفشل.

    النقطة tenant-scoped عبر ``X-Tenant-Id`` (المستأجِر الموثوق من المنصّة، نمط SEC-3)؛
    raster يشتقّ مضلّع الحقل ذاتيّاً ويقصّ داخله. أيّ تعذّر (raster/DEM/هندسة) ⇒ ``None``
    (⇒ قسم ``terrain`` في البطاقة يبقى missing بصدق، لا اختلاق). لا يُمرَّر tenant من الجسم.
    """
    return (reader or get_field_terrain_sync)(
        req.field_id, tenant_id=tenant_id, timeout_s=HTTP_TIMEOUT
    )


def _post_json(
    url: str,
    payload: dict | None = None,
    *,
    authorization: str | None = None,
    agent_token: str | None = None,
) -> dict | None:
    """نداء POST آمن — يُرجِع JSON أو None عند أيّ فشل (صدق: لا اختراع).

    يمرّر رأس التفويض (Bearer) و/أو توكن الخدمة (X-Agent-Token) إن وُجدا — نقطة
    guardrails /validate محميّة بـ_require_service_token ⇒ بدونه 401/503 (⇒ None).
    """
    try:
        import httpx
    except ImportError:
        return None
    headers = _auth_headers(authorization) or {}
    if agent_token:
        headers["X-Agent-Token"] = agent_token
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            resp = client.post(url, json=payload or {}, headers=headers or None)
            resp.raise_for_status()
            return resp.json()
    except Exception:  # noqa: BLE001 — أيّ فشل → متعذّر
        return None


def weather_adapter(req) -> dict | None:
    """يجلب الطقس الحيّ من weather-service → {heat_risk, forecast_at}.

    weather-service هو مالك اتصال Open-Meteo والتطبيع. هذه الطبقة لا تضرب
    Open-Meteo مباشرة ولا تُعيد حساب ET0؛ هي adapter orchestration فقط.
    """
    if req.lat is None or req.lon is None:
        return None
    data = _get_json(
        f"{WEATHER_URL}/v1/weather/current",
        {"lat": req.lat, "lon": req.lon, "model": "best_match"},
        agent_token=AGENT_TOKEN,
        tenant_id=getattr(req, "tenant_id", None),
    )
    if not data:
        return None
    temp = data.get("temperature_c")
    heat_risk = None
    if isinstance(temp, (int, float)):
        heat_risk = max(0.0, min(1.0, (float(temp) - 30.0) / 15.0))
    return {
        "source": data.get("source", "weather-service"),
        "heat_risk": data.get("heat_stress_index", data.get("heat_risk", heat_risk)),
        "forecast_at": data.get("timestamp") or data.get("time"),
        "temperature_c": temp,
        "humidity_pct": data.get("humidity_pct"),
        "wind_speed_ms": data.get("wind_speed_ms"),
        "precipitation_mm": data.get("precipitation_mm"),
    }


def weather_forecast_adapter(req, *, authorization: str | None = None) -> dict | None:
    """يجلب توقع 7 أيام من weather-service. None عند التعذّر.

    يمنع نمط Platform fallback القديم: لا يوجد اتصال مباشر بـOpen-Meteo هنا؛
    الخدمة المختصة هي التي تملك provider/cache/ET0.
    """
    if _is_truthy(os.getenv("WEATHER_LIVE_DISABLED")):
        return None
    if req.lat is None or req.lon is None:
        return None
    data = _get_json(
        f"{WEATHER_URL}/v1/weather/forecast",
        {"lat": req.lat, "lon": req.lon, "days": 7, "model": "best_match"},
        authorization=authorization,
        agent_token=AGENT_TOKEN,
        tenant_id=getattr(req, "tenant_id", None),
    )
    if not data:
        return None
    daily = data.get("daily")
    if not isinstance(daily, list) or not daily:
        return None
    return {
        "source": data.get("source", "weather-service"),
        "forecast_at": daily[0].get("date") or data.get("time"),
        "elevation_m": data.get("elevation_m"),
        "daily": daily,
    }


def _run_coroutine_sync(coro):
    """يشغّل coroutine من محوّل متزامن (المحوّلات تعمل في thread عبر ``asyncio.to_thread``).

    بلا حلقة جارية في هذا الـthread ⇒ ``asyncio.run``. وإن وُجدت حلقة جارية (نداء مباشر من
    سياق async) ⇒ يُشغَّل في thread عامل كي لا يُعاد دخول الحلقة نفسها.
    """
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _is_ds_per_m(unit) -> bool:
    return unit is None or str(unit).replace(" ", "").lower() in {"ds/m", "dsm-1", "ds·m-1"}


def _lab_ec_readings(layers: list, now: datetime) -> list[dict]:
    """Every laboratory EC a profile carries, as ``core.salinity_policy`` reads them.

    ``ec`` is ECe; ``ec_1_5``, ``ec_unspecified`` … are of another extract, or of one nobody
    named, and are not compared with ECe thresholds. A sensor's bulk EC (9 dS/m read as
    "critical" salinity) or a field meter is not ECe either."""
    found: list[tuple[str, dict]] = []
    for layer in layers:
        props = layer.get("properties") if isinstance(layer, dict) else None
        for name, ec in props.items() if isinstance(props, dict) else ():
            if (name != "ec" and not str(name).startswith("ec_")) or not isinstance(ec, dict):
                continue
            chosen = ec | {
                "source_type": ec.get("selected_source"),
                "accepted": ec.get("verification_required") is False,
            }
            others = ec.get("alternatives")
            # A profile that tells the day and place of each reading tells them of the selected
            # one too; one composed before that has the selected value alone.
            told = [
                x
                for x in (others if isinstance(others, list) else [])
                if isinstance(x, dict) and "observed_at" in x
            ]
            for x in told or [chosen]:
                sampled = _instant(x.get("observed_at"))
                if (
                    x.get("source_type") != "laboratory"
                    or not _is_number(x.get("value"), 0, math.inf)
                    or not _is_ds_per_m(x.get("unit"))
                    or (sampled is not None and sampled > now)
                ):
                    continue
                accepted = x.get("accepted") is True
                sure = _is_number(x.get("confidence"), MIN_CONFIDENCE, 1)
                reading = {
                    "value": x["value"],
                    "ece": name == "ec",
                    # A reading its own laboratory record is unsure of is not used; a critical
                    # one still asks for a person.
                    "accepted": accepted and sure,
                    "doubted": accepted and not sure,
                    "sampled_on": sampled.date() if sampled else None,
                    "sampled_at": x.get("observed_at"),
                    "depth_from_cm": layer.get("depth_from_cm"),
                    "depth_to_cm": layer.get("depth_to_cm"),
                    "zone_id": x.get("zone_id"),
                    "source": "laboratory",
                    "evidence_ref": x.get("source_id"),
                }
                found.append((str(x.get("analysed_at") or ""), reading))
    # The newest analysis of one sample is its value. One laboratory report may hold several
    # samples under its one ``source_id``: each depth, place and day is a sample of its own.
    readings, seen = [], set()
    for _, reading in sorted(found, key=lambda x: x[0], reverse=True):
        of = ("evidence_ref", "ece", "accepted", "doubted", "depth_from_cm", "depth_to_cm")
        sample = (*(reading[k] for k in of), reading["zone_id"], reading["sampled_on"])
        if reading["evidence_ref"] is None or sample not in seen:
            seen.add(sample)
            readings.append(reading)
    return readings


def soil_signal_from_profile(profile) -> dict | None:
    """يستخرج إشارة ملوحة التربة من لقطة soil-service المحكومة (``soil-profile.v1``) — دالّة نقيّة.

    W1-01: كان ``soil_adapter`` يطلب ``/api/v1/soil/{field_id}`` الذي لا تُعلنه soil-service
    (٤٠٤ حتميّ ⇒ إشارة EC غائبة دائماً). المصدر القانونيّ الآن هو اللقطة نفسها التي يقرؤها
    ``canonical_field_state`` عبر ``resolve_canonical_soil_state``.

    القاعدة قاعدةُ الحالة المحفوظة نفسُها (``core.salinity_policy.salinity_by_depth``):
    ``ec_dsm`` ملوحةُ السطح الحاليّة وحدَها، وإلّا ``current=False`` فتُعلَن ناقصةً و``evidence_status``
    يقول لماذا؛ لا تعوّضها طبقةٌ أعمق ولا عيّنةٌ بلا عمق. و``critical_ece`` القراءةُ الحرجة
    المعتمَدة من أيّ عمقٍ إن لم يُظهرها صنفُ السطح: تطلب مراجعةً بشريّة (قرار المالك 2026-12-26).

    صدق (لا اختلاق): ECe مختبريّ بوحدة dS/m فقط، وبوّابة جودة اللقطة ``passed=True`` (أي فيها دليلٌ
    مقبول). قيمة نموذجيّة (SoilGrids/نموذج) أو لقطة بلا دليل مقبول ⇒ ``None``.
    """
    if not isinstance(profile, dict):
        return None
    gate = profile.get("quality_gate")
    if not isinstance(gate, dict) or gate.get("passed") is not True:
        return None
    layers = profile.get("layers")
    if not isinstance(layers, list):
        return None
    now = datetime.now(UTC)
    readings = _lab_ec_readings(layers, now)
    if not readings:
        return None
    found = salinity_by_depth(readings, now.date())
    surface = found["surface"]
    shown = surface or found["last_surface"] or {}
    return {
        "ec_dsm": float(shown["value"]) if shown else None,
        "current": surface is not None,
        "sampled_at": shown.get("sampled_at"),
        "depth_from_cm": shown.get("depth_from_cm"),
        "depth_to_cm": shown.get("depth_to_cm"),
        "evidence_status": found["status"],
        "critical_ece": ece_label(
            critical_beside(surface["value"] if surface else None, found["critical"])
        ),
        "ece_layers": [ece_label(x) for x in found["layers"]],
        "source": "soil-service:/v1/fields/{field_id}/soil/profile",
        "selected_source": "laboratory",
        "profile_id": profile.get("profile_id"),
        "profile_hash": profile.get("profile_hash"),
    }


def soil_adapter(req, *, resolve_canonical_soil_state: Callable | None = None) -> dict | None:
    """يجلب EC من لقطة التربة المحكومة → {ec_dsm, sampled_at, ...}. None عند التعذّر.

    يقرأ عبر ``resolve_canonical_soil_state`` (``GET /v1/fields/{id}/soil/profile`` مع
    ``X-Agent-Token`` و``X-Tenant-Id``). المستأجِر من الطلب الموثوق (``req.tenant_id`` من
    هويّة المستخدم في المنصّة)؛ غيابه ⇒ ``None`` (fail-closed: لا قراءة بلا مستأجِر).
    """
    tenant_id = getattr(req, "tenant_id", None)
    field_id = getattr(req, "field_id", None)
    if not tenant_id or not field_id:
        return None
    # استيراد كسول: الوحدة تستورد httpx عند التحميل، وطبقة الوحدات الخفيفة بلا httpx.
    if resolve_canonical_soil_state is None:
        try:
            from api.canonical_soil_state import resolve_canonical_soil_state
        except ImportError:
            return None
    profile = _run_coroutine_sync(
        resolve_canonical_soil_state(tenant_id=str(tenant_id), field_id=str(field_id))
    )
    return soil_signal_from_profile(profile)


_INDICES = ("ndvi", "ndre", "ndsi", "ndwi", "bsi", "si", "rvi")
_RADAR = ("rvi", "sar")  # radar sees through cloud
_LOWEST = dict.fromkeys(("ndvi", "ndre", "ndsi", "ndwi", "bsi"), -1.0) | {"rvi": 0.0}


def _is_number(value: object, low: float, high: float) -> bool:
    """A finite number within the limits; NaN is within none, nor is one too large to compute with."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value) and low <= value <= high
    except OverflowError:
        return False


def _own(evidence: object, index: str) -> dict:
    """What raster says of this index's own image; anything but an object says nothing."""
    item = evidence.get(index) if isinstance(evidence, dict) else None
    return item if isinstance(item, dict) else {}


def _approved(index: str, value: object, evidence: dict) -> bool:
    """raster approved this very image, measured its share of the field, and the mean can be one.

    How large the share must be is judged by the state, which names it in its refusal.
    """
    return (
        evidence.get("sufficient") is True
        and _is_number(evidence.get("field_valid_pixel_ratio"), 0, 1)
        and _is_number(value, _LOWEST.get(index, -math.inf), 1 if index in _LOWEST else math.inf)
    )


def _index_observation(evidence: dict) -> dict:
    """When this index's own image was taken and how much of the field it shows.

    The answer's own ``observed_at`` is that of its first index: the others may be weeks older.
    An index whose day is unknown, ahead or older than the platform's limit is not current, nor one
    whose day and instant are not of one image: they may lie a time zone apart, not more.
    """
    day = evidence.get("observed_at")
    instant = evidence.get("acquisition_datetime")
    taken = _instant(day)
    # A day alone has no hour to be ahead of; ``current_ndvi`` says how far ahead it may be.
    at = _instant(instant)
    exact = at or (taken if len(str(day)) > 10 else None)
    ahead = exact is not None and exact > datetime.now(UTC)
    apart = taken and at and abs((at.date() - taken.date()).days) > 1
    return {
        "observed_at": (instant if at else day) if taken else None,
        "field_coverage": evidence.get("field_valid_pixel_ratio"),
        "current": not (ahead or apart)
        and all(current_ndvi(0.0, t and t.date()) is not None for t in (taken, at or taken)),
    }


def _instant(value: object) -> datetime | None:
    """A day or a timestamp in UTC; one without a zone is raster's own, already in UTC."""
    try:
        read = datetime.fromisoformat(value)
        return read.astimezone(UTC) if read.tzinfo else read.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _measured_cloud(evidence: dict, seen: dict) -> tuple | None:
    """The cloud over the images that are used, and what is known of the cloudiest of them.

    ``cloud_pct`` of the answer is the highest of every optical image, also of one that is weeks
    old, was withheld or is never fused. Such an image must not move today's weight to the radar.
    Nor must one that the state refuses for showing too little of the field.
    Only where no optical image is fused does a recent one say how cloudy it is.
    """
    from core.agronomic_state_engine import MIN_FIELD_COVERAGE, VIGOR_INDICES

    fused = [
        k
        for k in VIGOR_INDICES  # what ``fuse_health`` weighs against the radar
        if seen.get(k, {}).get("current") is True
        and seen[k]["field_coverage"] >= MIN_FIELD_COVERAGE
    ]
    clouds = []
    for index in fused or [k for k in evidence if k not in _RADAR]:
        item = _own(evidence, index)
        if not _is_number(item.get("cloud_pct"), 0, 100):
            continue  # not measured, or not a share: today's cloud stays unknown
        if (own := _index_observation(item))["current"]:
            clouds.append((item["cloud_pct"], own))
    return max(clouds, key=lambda row: row[0]) if clouds else None


def sensing_adapter(req, *, reader: Callable | None = None) -> dict | None:
    """يجلب مؤشّرات الاستشعار → {ndvi, ndre, ...}. None عند التعذّر.

    W1-01: raster يحلّ طبقات الحقل بـ``X-Tenant-Id``؛ بلا مستأجِر ⇒ ``None`` بلا نداء.
    """
    tenant_id = getattr(req, "tenant_id", None)
    if req.lat is None or req.lon is None or not tenant_id:
        return None
    data = (reader or get_indices_sync)(
        req.field_id, tenant_id=str(tenant_id), lat=req.lat, lon=req.lon, timeout_s=HTTP_TIMEOUT
    )
    if not data:
        return None
    # تمرير المؤشّرات المتاحة فقط (الغائب يُعلَن في المايسترو)
    out = {}
    for k in _INDICES:
        if data.get(k) is not None:
            out[k] = data[k]
    out["resolution_m"] = data.get("resolution_m", 10.0)
    # Coverage of the field polygon by the presented values (raster ``field_valid_pixel_ratio``);
    # None when not measured. The grid-cell ``field_coverage`` counts the bounding box, so it
    # is not a field coverage for non-rectangular fields and is not used to gate signals.
    out["field_coverage"] = data.get("field_valid_pixel_ratio")
    out["observed_at"] = data.get("observed_at")
    evidence = data.get("evidence") or {}
    evidence = evidence if isinstance(evidence, dict) else {"": evidence}  # says nothing of any
    out["index_observations"] = {
        k: (seen := _index_observation(_own(evidence, k)))
        | {"current": seen["current"] and _approved(k, out[k], _own(evidence, k))}
        for k in _INDICES
        if k in out
    }
    # غطاء السحب — يُمرَّر ليُفعّل تحويل الوزن للرادار في fuse_health. Caller-supplied
    # ``cloud_cover`` first, else the cloud percentage measured on the images that are used.
    if _is_number(data.get("cloud_cover"), 0, 100):
        out["cloud_cover"] = data["cloud_cover"]
        # The caller's figure is of no image and has no day: whoever sends one answers for its age.
        out["index_observations"]["cloud_cover"] = {"current": True}
    elif not evidence:
        if _is_number(data.get("cloud_pct"), 0, 100):
            out["cloud_cover"] = data["cloud_pct"]
    elif measured := _measured_cloud(evidence, out["index_observations"]):
        out["cloud_cover"], out["index_observations"]["cloud_cover"] = measured
    if data.get("evidence_sufficient") is False:
        # raster withheld low-quality / low-coverage values; keep why, never the values.
        out["evidence_insufficient_reasons"] = list(data.get("evidence_insufficient_reasons") or [])
    return out or None


def memory_adapter(req, *, authorization: str | None = None) -> dict | None:
    """يجلب السياق التاريخي للحقل (farm_memory) → {recurring_issues, ...}.

    Runtime Cohesion: يصل ذاكرة الحقل بحلقة القرار. يقرأ تاريخ الأحداث من
    خدمة المنصّة (events عبر event_replay)، يكشف القضايا المتكرّرة (ملوحة/
    إجهاد يتكرّر) لإغناء القرار. None عند التعذّر (صدق: لا تاريخ مخترَع).

    النقطة محميّة بـJWT ⇒ يجب تمرير authorization وإلّا تُرجِع 401 (⇒ None دائماً).
    """
    data = _get_json(
        f"{PLATFORM_URL}/api/v1/fields/{req.field_id}/history",
        {"tenant_id": req.tenant_id},
        authorization=authorization,
    )
    if not data:
        return None
    events = data.get("events", [])
    if not events:
        return {
            "recurring_issues": [],
            "total_events": 0,
            "note_ar": "لا تاريخ مسجّل بعد لهذا الحقل",
        }
    # كشف التكرار: قضايا ظهرت ≥ مرّتين في التاريخ (سياق للقرار)
    issue_counts: dict = {}
    for e in events:
        for tag in e.get("issue_tags") or []:
            issue_counts[tag] = issue_counts.get(tag, 0) + 1
    recurring = [k for k, v in issue_counts.items() if v >= 2]
    return {
        "recurring_issues": recurring,
        "total_events": len(events),
        "issue_counts": issue_counts,
    }


def _selected_action_amount(structured: dict) -> dict | None:
    """مقدار الإجراء بوحدته كما خرج من القرار، أو ``None`` إن لم يكن صالحاً بنفسه.

    لا إصلاح ولا افتراض: مقدار غير رقميّ/غير منتهٍ/غير موجب أو وحدة غائبة ⇒ ``None``،
    فيقول المحاكي «المقدار غائب» بدل أن يُحاكى رقمٌ لم يختره القرار.
    """
    value = structured.get("quantity")
    unit = structured.get("unit")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    if not isinstance(unit, str) or not unit.strip():
        return None
    return {"value": float(value), "unit": unit.strip()}


def _selected_action_time(structured: dict) -> str | None:
    """وقت التطبيق (ISO-8601) كما خرج من القرار، أو ``None`` إن غاب أو لم يُقرأ تاريخاً."""
    apply_at = structured.get("apply_at")
    if not isinstance(apply_at, str) or not apply_at.strip():
        return None
    try:
        datetime.fromisoformat(apply_at.strip())
    except ValueError:
        return None
    return apply_at.strip()


def selected_action_from_decision(decision: dict | None) -> dict | None:
    """الإجراء الذي اختارته السياسة بصيغة طلب المحاكاة، أو ``None`` إن لم يُسمِّ القرار نوعاً.

    يقرأ ``action_type`` و``structured.{quantity, unit, apply_at}`` فقط — نقيّة، ولا تشتقّ
    مقداراً ولا وقتاً من أيّ مصدر آخر (لا عتبات ولا جرعات هنا).
    """
    action_type = (decision or {}).get("action_type")
    if not isinstance(action_type, str) or not action_type.strip():
        return None
    structured = (decision or {}).get("structured")
    if not isinstance(structured, dict):
        structured = {}
    return {
        "action_type": action_type.strip(),
        "amount": _selected_action_amount(structured),
        "apply_at": _selected_action_time(structured),
    }


_SIMULATION_NOT_RUN_NOTES_AR: dict[str, str] = {
    "decision_has_no_action_type": "القرار لم يُسمِّ نوع إجراء — لا شيء يُحاكى",
    "simulator_unreachable": "تعذّر الوصول إلى خدمة المحاكاة — لم يُحاكَ الإجراء المختار",
    "simulator_did_not_confirm_selected_action": (
        "خدمة المحاكاة لم تؤكّد أنّها حاكت الإجراء المختار — أرقامها لا تُنسَب إليه"
    ),
}


def _simulation_not_run(selected_action: dict | None, reason: str, note_ar: str | None) -> dict:
    """ناتج «لم يُحاكَ الإجراء المختار»: السبب مُسمّى وكلّ الأرقام ``None`` (لا اختراع)."""
    return {
        "selected_action": selected_action,
        "selected_action_simulated": False,
        "not_simulated_reason": reason,
        "note_ar": note_ar or _SIMULATION_NOT_RUN_NOTES_AR.get(reason),
        "baseline_yield_t_ha": None,
        "action_yield_t_ha": None,
        "water_saved_mm": None,
        "recommended_action_helps": None,
        "weather_provenance": None,
    }


def simulate_adapter(req, decision, state, *, authorization: str | None = None) -> dict | None:
    """يطلب محاكاة what-if **للإجراء الذي اختاره القرار** ويقول صراحةً إن لم يُحاكَ.

    Runtime Cohesion: يصل المحاكاة بحلقة القرار. الطلب يحمل ``selected_action`` (النوع ·
    المقدار بوحدته · وقت التطبيق) مبنيّاً من ``decision`` — لا اسم سيناريو ثابت (F-E11).
    الأرقام لا تُنسَب إلى الإجراء إلّا إن أكّدت الخدمة أنّها حاكته هو نفسه
    (``selected_action_simulated`` + صدى الإجراء)؛ غير ذلك ⇒ سببٌ مُسمّى وأرقام ``None``.
    """
    selected_action = selected_action_from_decision(decision)
    if selected_action is None:
        return _simulation_not_run(None, "decision_has_no_action_type", None)
    payload = {
        "field_id": req.field_id,
        "crop": req.crop or "قمح صلب",
        "lat": req.lat,
        "lon": req.lon,
        "selected_action": selected_action,
    }
    data = _post_json(
        f"{PLATFORM_URL}/api/v1/simulate/what-if", payload, authorization=authorization
    )
    if not data:
        return _simulation_not_run(selected_action, "simulator_unreachable", None)
    # نسخة أقدم من الخدمة تتجاهل selected_action وتُعيد مقارنة الريّ العامّة: الصدى هو
    # الدليل الوحيد أنّ ما حوكي هو ما اختاره القرار.
    echoed = data.get("selected_action") == selected_action
    if not (echoed and data.get("selected_action_simulated") is True):
        reason = data.get("not_simulated_reason")
        if not (echoed and isinstance(reason, str) and reason):
            return _simulation_not_run(
                selected_action, "simulator_did_not_confirm_selected_action", None
            )
        return _simulation_not_run(selected_action, reason, data.get("note_ar"))
    # هل الإجراء المختار يُحسّن النتيجة فعلاً؟ (شرحٌ للقرار — لا يُعيد اختياره)
    baseline = data.get("baseline_yield_t_ha")
    with_action = data.get("action_yield_t_ha")
    helps = None
    if baseline is not None and with_action is not None:
        helps = with_action > baseline * 1.02
    return {
        "selected_action": selected_action,
        "selected_action_simulated": True,
        "not_simulated_reason": None,
        "note_ar": data.get("note_ar"),
        "baseline_yield_t_ha": baseline,
        "action_yield_t_ha": with_action,
        "water_saved_mm": data.get("water_saved_mm"),
        "recommended_action_helps": helps,
        # G5: القرار يرى إن كان الطقس تحت المحاكاة مرصوداً كلّه أم مُستكمَلاً جزئيّاً.
        "weather_provenance": data.get("weather_provenance"),
    }


# ── محوّل الحَوكمة الحيّ (guardrails-engine /validate) — الأكثر حساسيّة للسلامة ──
#
# مبدأ حاكم: fail-closed. القرار لا يصير executable إلّا إذا أقرّت guardrails فعليّاً
# (allowed==True). أيّ غموض/خطأ/تعذّر ⇒ حالة ليست في GOVERNANCE_APPROVED_STATES ⇒
# يبقى استشاريّاً. لا نختلق موافقة أبداً.
#
# خريطة صريحة: نوع إجراء field-intelligence (decision["action_type"] أو قضيّة
# decision["structured"]["issue"]) → نوع إجراء guardrails. نُدرِج فقط التناظر السلاميّ
# **القاطع** الذي لا لبس فيه. أيّ نوع غير مُدرَج (تقييم/متابعة/استشارة) ⇒ لا إجراء سلامة
# حرج ⇒ not_applicable (يبقى executable=False — لا موافقة تلقائيّة).
#
# الحالة الراهنة لـ_derive_policy تُنتج action_type واحداً من اثنين فقط:
#   • "soil_remediation" (ملوحة حرجة، غسيل/صرف) → ماء ريّ → "irrigation"  [قاطع]
#   • "investigate_stress" (حيويّة منخفضة — افحص ميدانيّاً) → تقييم لا إجراء → not_applicable
# المداخل الأخرى (fertilization/pesticide/harvest) مُدرَجة استباقيّاً للتوافق إن أنتجها
# المنطق مستقبلاً؛ لا يُولّدها الكود اليوم.
_DECISION_TO_GUARDRAILS_ACTION: dict[str, str] = {
    # القاطع اليقينيّ اليوم: معالجة الملوحة بالغسيل = ماء ريّ ⇒ irrigation.
    "soil_remediation": "irrigation",
    "salinity": "irrigation",  # عبر structured["issue"]
    # توافق استباقيّ (لا يُنتجها _derive_policy حاليّاً، لكن التناظر قاطع إن وُجدت):
    "fertilization": "fertilization",
    "nutrient": "fertilization",
    "pesticide": "pesticide",
    "pest": "pesticide",
    "harvest": "harvest",
    "harvest_timing": "harvest",
    # صريح: قرار تقييميّ/استشاريّ بحت — لا إجراء سلامة حرج (يبقى استشاريّاً).
    "investigate_stress": "not_applicable",
    "monitor": "not_applicable",
    "investigate": "not_applicable",
}


def _map_decision_to_guardrails_action(decision: dict) -> str | None:
    """يُرجِع نوع إجراء guardrails القاطع لقرار field-intelligence، أو None.

    صدق + fail-closed: نطابق فقط حين يوجد تناظر سلاميّ **قاطع**. الأولويّة للـ
    action_type الصريح، ثمّ لقضيّة structured["issue"]. غياب أيّ تطابق ⇒ None
    (يُعامَل كـnot_applicable من المُنادي — لا موافقة). نتجاهل مداخل not_applicable
    المُدرَجة (نُرجِع None لها صراحةً) فلا تُرسَل أصلاً لـguardrails.
    """
    candidates: list[str] = []
    at = decision.get("action_type")
    if isinstance(at, str) and at:
        candidates.append(at.strip().lower())
    structured = decision.get("structured")
    if isinstance(structured, dict):
        issue = structured.get("issue")
        if isinstance(issue, str) and issue:
            candidates.append(issue.strip().lower())
    for key in candidates:
        mapped = _DECISION_TO_GUARDRAILS_ACTION.get(key)
        if mapped and mapped != "not_applicable":
            return mapped
    return None


def guardrails_adapter(decision: dict, state, *, authorization: str | None = None) -> dict:
    """محوّل الحَوكمة الحيّ — يُرجِع dict حَوكمة لـrun_field_intelligence (SYNC).

    عقد القيمة المُرجَعة (يُستهلَك في governance_permits_dispatch):
      • allowed==True   → {"status": "approved", ...}     → executable يصير True
      • allowed==False  → {"status": "halted", ...}       → NOT approved (False)
      • لا تناظر سلاميّ  → {"status": "not_applicable", ...} → NOT approved (False)
      • أيّ خطأ/تعذّر    → {"status": "error", ...}         → NOT approved (False)

    fail-closed مطلق: لا نُرجِع approved إلّا إذا أقرّت guardrails فعليّاً. لا نرفع
    استثناءً أبداً (المُنادي يلفّه أيضاً، لكنّنا دفاعيّون). غياب توكن الخدمة ⇒ خطأ.
    """
    try:
        action_type = _map_decision_to_guardrails_action(decision)
        if action_type is None:
            # قرار استشاريّ/تقييميّ بحت — لا إجراء سلامة حرج ⇒ يبقى استشاريّاً.
            # ملاحظة: not_applicable ليست في GOVERNANCE_APPROVED_STATES ⇒ executable=False.
            return {
                "status": "not_applicable",
                "note": "قرار استشاريّ/تقييميّ — لا إجراء سلامة حرج",
            }
        if not AGENT_TOKEN:
            # بلا توكن خدمة /validate يردّ 401/503 ويُبتلَع ⇒ نُعلنه صراحةً (fail-closed).
            return {
                "status": "error",
                "note": "SAHOOL_AGENT_TOKEN غير مضبوط — تعذّر التحقّق من الحَوكمة",
            }

        truths = getattr(state, "operational_truths", {}) or {}
        tenant_id = getattr(state, "tenant_id", None) or ""
        field_id = getattr(state, "field_id", None)

        # action_data: حمولة القرار المنظَّمة + توصياته (ما يُحكَم عليه).
        action_data: dict = {}
        structured = decision.get("structured")
        if isinstance(structured, dict):
            action_data.update(structured)
        recs = decision.get("recommendations_ar")
        if recs:
            action_data["recommendations_ar"] = recs

        # farm_context: حدّ أدنى من الحالة الموحّدة (مؤشّرات السلامة ذات الصلة).
        farm_context: dict = {
            "field_id": field_id,
            "tenant_id": tenant_id,
            "crop": getattr(state, "crop", None),
            "effective_status": truths.get("effective_status"),
            "salinity_class": truths.get("salinity_class"),
            "salinity_risk": truths.get("salinity_risk"),
            "critical_ece": truths.get("critical_ece"),
            "crop_vigor": truths.get("crop_vigor"),
            "ndvi_trend": truths.get("ndvi_trend"),
            "growth_stage": truths.get("growth_stage") or truths.get("fao56_stage"),
        }
        # تنظيف None لتقليل ضوضاء السياق (لا يؤثّر على عقد الاكتمال — حقوله مختلفة).
        farm_context = {k: v for k, v in farm_context.items() if v is not None}

        payload = {
            "action_type": action_type,
            "action_data": action_data or {"advisory": True},
            "farm_context": farm_context,
            "user_id": "field-intelligence",
            "tenant_id": str(tenant_id),
            "request_source": "system",
            "auto_approve_low_risk": True,
        }

        result = _post_json(
            f"{GUARDRAILS_URL}/v1/validate",
            payload,
            authorization=authorization,
            agent_token=AGENT_TOKEN,
        )
        if not result:
            return {
                "status": "error",
                "note": "تعذّر الوصول لمحرّك الحَوكمة (/v1/validate) — استشاريّ فقط",
            }
        allowed = result.get("allowed")
        if allowed is True:
            return {
                "status": "approved",
                "overall_risk": result.get("overall_risk"),
                "tier_checks": result.get("tier_checks"),
                "requires_human_approval": result.get("requires_human_approval"),
                "action_type": action_type,
            }
        # allowed==False أو None/مجهول ⇒ NOT approved (fail-closed — لا نختلق موافقة).
        return {
            "status": "halted",
            "reason": result.get("arabic_explanation") or "لم تُقَرّ الحَوكمة",
            "overall_risk": result.get("overall_risk"),
            "tier_checks": result.get("tier_checks"),
            "requires_human_approval": result.get("requires_human_approval"),
            "action_type": action_type,
        }
    except Exception as e:  # noqa: BLE001 — دفاعيّ: لا نرفع أبداً من guardrails_fn
        return {"status": "error", "note": f"تعذّر التحقّق من الحَوكمة: {e}"}


def build_live_adapters(
    authorization: str | None = None,
    *,
    soil_reader: Callable | None = None,
    indices_reader: Callable | None = None,
) -> dict:
    """يُرجِع قاموس المحوّلات الحيّة لتمريرها لـrun_field_intelligence.

    authorization: رأس التفويض القادم من الطلب. يُمرَّر للمحوّلات المحميّة بـJWT
    (memory/simulate تنادي نقاط المنصّة المحميّة ⇒ بدونه تُرجِع 401 ثمّ None).
    الطقس/التربة/الاستشعار خدمات داخليّة لا تتطلّبه (تبقى كما هي).

    الحَوكمة الحيّة (الأكثر حساسيّة للسلامة): يُضاف guardrails_fn فقط حين
    LIVE_GUARDRAILS_ENABLED (افتراضيّاً مفعّل). عند تعطيله (ENABLE_LIVE_GUARDRAILS=
    false) يُحذَف guardrails_fn ⇒ تبقى الحَوكمة not_evaluated ⇒ كلّ قرار استشاريّ فقط
    (executable=False) — رجوع آمن لسلوك ما قبل التفعيل بلا تغيير كود.

    الاستخدام في endpoint:
        adapters = build_live_adapters(authorization=authorization)
        run_field_intelligence(req, **adapters, ...)
    """

    def memory_fn(req):
        return memory_adapter(req, authorization=authorization)

    def simulate_fn(req, decision, state):
        return simulate_adapter(req, decision, state, authorization=authorization)

    def forecast_fn(req):
        # التوقّع الحيّ (Open-Meteo، keyless) — يُجلَب فعليّاً في run_field_intelligence.
        return weather_forecast_adapter(req, authorization=authorization)

    adapters: dict = {
        "weather_fn": weather_adapter,
        "soil_fn": partial(soil_adapter, resolve_canonical_soil_state=soil_reader),
        "sensing_fn": partial(sensing_adapter, reader=indices_reader),
        "memory_fn": memory_fn,
        "simulate_fn": simulate_fn,
        "forecast_fn": forecast_fn,
    }

    # تفعيل الحَوكمة الحيّة (DEFAULT ON). غيابها ⇒ not_evaluated ⇒ استشاريّ فقط.
    if LIVE_GUARDRAILS_ENABLED:

        def guardrails_fn(decision, state):
            return guardrails_adapter(decision, state, authorization=authorization)

        adapters["guardrails_fn"] = guardrails_fn

    return adapters
