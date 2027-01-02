"""api/weather_alerts.py — اشتقاق تنبيهات الطقس الزراعيّة (Pure Logic).
====================================================================
دوالّ نقيّة بلا FastAPI ولا قاعدة بيانات: تأخذ عيّنة Open-Meteo (``sample``)
وخطّة العمليّات الاختياريّة (``plan``) وتشتقّ قائمة تنبيهات زراعيّة قابلة للعرض.

كلّ تنبيه قاموس بالشكل::

    {
        "type": "strong_wind",            # رمز ثابت للتصنيف
        "severity": "warning",            # info | watch | warning | critical
        "title_ar": "رياح قويّة",
        "detail_ar": "...",               # شرح موجز بالعربيّة
        "window": "now",                  # اختياريّ: وسم النافذة/الوقت
    }

تُبقي هذه الوحدة المنطق خارج ``routers/weather.py`` الكثيف التعديل، وتعتمد على
نفس مفاتيح العيّنة المستخدَمة في محرّك الطقس (``temperature_2m_c`` …).

اسم حدث الإشعار المقترَح (للتكامل المستقبليّ مع NATS/AlertManager):
``WEATHER_ALERT_DERIVED`` — انظر TODO في ``routers/weather.py``.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta

from core.alert_severity import SEVERITY_RANK
from core.weather_signals import SPRAY_UNSAFE, spray_signals_from_operation_plan

from api.weather_automation import WEATHER_TTL_SECONDS, observed_at_utc
from shared.spray_window import SPRAY_MAX_C, SPRAY_MIN_C, missing_spray_inputs, weather_frame_stale

# عتبات الاشتقاق (محافِظة، متوافقة مع منطق طبقة ذكاء الطقس في SAHOOL).
STRONG_WIND_SPEED_KMH = 25.0  # سرعة رياح مستدامة تُعدّ قويّة
STRONG_WIND_GUST_KMH = 35.0  # هبّة رياح تُعدّ قويّة
SPRAY_WIND_MAX_KMH = 18.0  # حدّ الرياح لنافذة رشّ آمنة
SPRAY_GUST_MAX_KMH = 29.0  # حدّ هبّات الرياح لنافذة رشّ آمنة
RAIN_TRIGGER_MM = 0.1  # هطول يستوجب تأجيل الرشّ
HEAT_WAVE_C = 40.0  # موجة حرّ
HEAT_WARNING_C = 36.0  # حرارة مرتفعة (تحذير)
FROST_C = 0.0  # صقيع
FROST_WARNING_C = 2.0  # قرب الصقيع (تحذير)
SPRAY_HUMIDITY_MAX_PCT = 85.0  # رطوبة مرتفعة تُضعف فرصة الرشّ
DISEASE_HUMIDITY_PCT = 90.0  # رطوبة مرتفعة + اعتدال حراريّ → خطر مرضيّ محتمل
DISEASE_TEMP_LOW_C = 12.0
DISEASE_TEMP_HIGH_C = 30.0


def _num(sample: dict, key: str, default: float | None = None) -> float | None:
    """يستخرج قيمة عدديّة من العيّنة أو يعيد الافتراضيّ بأمان."""
    value = (sample or {}).get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return value if math.isfinite(value) else default
    except OverflowError:
        return default


def spray_observations_complete(sample: dict) -> bool:
    """Require actual readings for every factor before giving positive spray guidance."""
    return not missing_spray_inputs(
        wind=sample.get("wind_speed_10m_kmh"),
        gust=sample.get("wind_gusts_10m_kmh"),
        precip=sample.get("precipitation_mm"),
        temp=sample.get("temperature_2m_c"),
        humidity=sample.get("relative_humidity_2m_pct"),
    )


# The types table ``alerts`` accepts for these (v36). It refuses a type of any other name, and the
# rest are ``other`` there, told apart by their titles.
STORED_TYPE = {"frost": "frost_risk", "heat_wave": "heat_stress"}


def _window_label(sample: dict) -> str:
    """وسم وقت/نافذة العيّنة إن وُجد (وإلّا ``now``)."""
    t = (sample or {}).get("time")
    return str(t) if t else "now"


def derive_weather_alerts(
    sample: dict, plan: dict | None = None, stale: bool = False
) -> list[dict]:
    """يشتقّ تنبيهات الطقس الزراعيّة من عيّنة Open-Meteo (وخطّة اختياريّة).

    منطق نقيّ تماماً: لا I/O، لا قاعدة بيانات. يصلح للاستدعاء من نقطة عامّة
    أو من اختبارات الوحدة. ``plan`` اختياريّة وتُستخدم لإثراء سياق الرشّ فقط.
    """
    sample = sample or {}
    alerts: list[dict] = []
    window = _window_label(sample)

    temp = _num(sample, "temperature_2m_c")
    wind = _num(sample, "wind_speed_10m_kmh", 0.0) or 0.0
    gust = _num(sample, "wind_gusts_10m_kmh", wind) or wind
    rain = _num(sample, "precipitation_mm", 0.0) or 0.0
    rh = _num(sample, "relative_humidity_2m_pct")

    strong_wind = wind >= STRONG_WIND_SPEED_KMH or gust >= STRONG_WIND_GUST_KMH

    # 1) رياح قويّة
    if strong_wind:
        critical = wind >= STRONG_WIND_SPEED_KMH * 1.4 or gust >= STRONG_WIND_GUST_KMH * 1.4
        alerts.append(
            {
                "type": "strong_wind",
                "severity": "critical" if critical else "warning",
                "title_ar": "رياح قويّة",
                "detail_ar": (
                    f"رياح {round(wind)} كم/س وهبّات {round(gust)} كم/س — "
                    "انجراف عالٍ؛ تجنّب الرشّ والعمليّات الحسّاسة."
                ),
                "window": window,
            }
        )

    # 2) موجة حرّ / حرارة مرتفعة
    if temp is not None and temp >= HEAT_WARNING_C:
        is_wave = temp >= HEAT_WAVE_C
        alerts.append(
            {
                "type": "heat_wave",
                "severity": "critical" if is_wave else "warning",
                "title_ar": "موجة حرّ",
                "detail_ar": (
                    f"حرارة {round(temp)}°م — "
                    + (
                        "أوقِف العمليّات المجهِدة وأعِد جدولة الريّ لتجنّب الإجهاد الحراريّ."
                        if is_wave
                        else "تجنّب العمليّات المجهِدة وقت الذروة وراقب الإجهاد المائيّ."
                    )
                ),
                "window": window,
            }
        )

    # 3) صقيع
    if temp is not None and temp <= FROST_WARNING_C:
        is_frost = temp <= FROST_C
        alerts.append(
            {
                "type": "frost",
                "severity": "critical" if is_frost else "warning",
                "title_ar": "صقيع",
                "detail_ar": (
                    f"حرارة {round(temp)}°م — "
                    + (
                        "خطر صقيع؛ فعّل إجراءات الحماية (ريّ وقائيّ/تغطية) للمحاصيل الحسّاسة."
                        if is_frost
                        else "حرارة قرب الصفر؛ راقب احتمال الصقيع ليلاً."
                    )
                ),
                "window": window,
            }
        )

    # 4) نافذة رشّ: ممتازة أو مؤجَّلة (متعارضة؛ نختار واحدة)
    spray_blocked = (
        rain > RAIN_TRIGGER_MM
        or wind > SPRAY_WIND_MAX_KMH
        or gust > SPRAY_GUST_MAX_KMH
        or (rh is not None and rh > SPRAY_HUMIDITY_MAX_PCT)
        or (temp is not None and (temp > SPRAY_MAX_C or temp < SPRAY_MIN_C))
    )
    if spray_blocked:
        reasons: list[str] = []
        if rain > RAIN_TRIGGER_MM:
            reasons.append("هطول")
        if wind > SPRAY_WIND_MAX_KMH or gust > SPRAY_GUST_MAX_KMH:
            reasons.append("رياح/هبّات مرتفعة")
        if rh is not None and rh > SPRAY_HUMIDITY_MAX_PCT:
            reasons.append("رطوبة مرتفعة")
        if temp is not None and temp > SPRAY_MAX_C:
            reasons.append("حرارة مرتفعة")
        if temp is not None and temp < SPRAY_MIN_C:
            reasons.append("حرارة منخفضة")
        alerts.append(
            {
                "type": "postpone_spray",
                "severity": "warning",
                "title_ar": "تأجيل الرشّ",
                "detail_ar": "تأجيل الرشّ مُوصى به بسبب: " + "، ".join(reasons) + ".",
                "window": window,
            }
        )
    elif (
        not stale
        and spray_observations_complete(sample)
        # A supplied plan must confirm both this hour and the next one.
        and (
            plan is None
            or not any(
                signal.signal_type == SPRAY_UNSAFE
                for signal in spray_signals_from_operation_plan(plan)
            )
        )
    ):
        alerts.append(
            {
                "type": "excellent_spray_window",
                "severity": "info",
                "title_ar": "فرصة رشّ ممتازة",
                "detail_ar": (
                    "رياح هادئة وجوّ جافّ — نافذة رشّ ممتازة؛ التزِم بالملصق وإجراءات السلامة."
                ),
                "window": window,
            }
        )

    # 5) مرض محتمل (عامّ/اختياريّ): رطوبة عالية مع اعتدال حراريّ
    if (
        rh is not None
        and rh >= DISEASE_HUMIDITY_PCT
        and temp is not None
        and DISEASE_TEMP_LOW_C <= temp <= DISEASE_TEMP_HIGH_C
    ):
        alerts.append(
            {
                "type": "possible_disease",
                "severity": "info",
                "title_ar": "مرض محتمل",
                "detail_ar": (
                    f"رطوبة {round(rh)}% مع حرارة {round(temp)}°م — "
                    "ظروف قد تشجّع الأمراض الفطريّة؛ راقب الحقل وفكّر في برنامج وقائيّ."
                ),
                "window": window,
            }
        )

    return alerts


def weather_alert_rows_to_persist(derived: list[dict], min_severity: str = "warning") -> list[dict]:
    """منطق نقيّ (لا DB): يُرشّح التنبيهات المشتقّة حسب أدنى شدّة ويُحوّلها إلى صفوف
    جدول ``alerts`` (alert_type/severity/title_ar/message_ar). النوع من الأنواع التي يقبلها
    الجدول، وما لا نوع له هناك ``other`` ويميّزه عنوانه. قابل للاختبار offline.
    """
    min_rank = SEVERITY_RANK.get(min_severity, SEVERITY_RANK["warning"])
    rows: list[dict] = []
    for a in derived:
        if SEVERITY_RANK.get(a.get("severity"), 0) < min_rank:
            continue
        rows.append(
            {
                "alert_type": STORED_TYPE.get(a.get("type"), "other"),
                "severity": a.get("severity", "warning"),
                "title_ar": a.get("title_ar", "تنبيه طقس"),
                "message_ar": a.get("detail_ar") or a.get("title_ar", "تنبيه طقس"),
            }
        )
    return rows


# Bump on changes to rule meanings or the canonical input contract. A provider may
# select its model dynamically and need not disclose a model build identifier.
WEATHER_ALERT_RULES_VERSION = "weather-alerts.v2"


def point_freshness(
    sample: dict, state: str | None, age_s: float | None, error: str | None, *, now=None
) -> dict:
    """Distinguish a recent cache refresh from a recent reading. Never guess a timezone."""
    now = now or datetime.now(UTC)
    source = sample.get("service_sample") or {}
    observed = observed_at_utc(
        sample.get("valid_time"),
        source.get("valid_time"),
        sample.get("observed_at"),
        sample.get("timestamp"),
        sample.get("time"),
    )
    age = (now - datetime.fromisoformat(observed)).total_seconds() if observed else None
    if type(age_s) not in (int, float) or not 0 <= age_s <= now.timestamp():
        age_s = None
    known = [n for n in (age_s, age) if n is not None and n >= 0]
    effective = max(known, default=None)
    fallback = weather_frame_stale(state, error)
    expired = effective is not None and effective > WEATHER_TTL_SECONDS
    return {
        "observed_at": observed,
        "observation_age_seconds": age,
        "fetch_age_seconds": age_s,
        "estimated_fetched_at": (now - timedelta(seconds=age_s)).isoformat()
        if age_s is not None
        else None,
        "age_seconds": effective,
        "age_basis": "observation"
        if age is not None and age == effective
        else "fetch"
        if age_s is not None
        else "unknown",
        "is_stale": fallback or expired,
        "cache_state": state,
        "fallback_reason": (
            "upstream_error"
            if error
            else "stale_cache"
            if fallback
            else "observation_time_unknown"
            if observed is None
            else None
        ),
    }


def _digest(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _decision_inputs(value):
    """Keep the plan and all its measurements. Ignore only transport churn between requests."""
    if isinstance(value, list):
        return [_decision_inputs(item) for item in value]
    if isinstance(value, dict):
        return {
            key: weather_frame_stale(item, None) if key == "cache_state" else _decision_inputs(item)
            for key, item in value.items()
            if key != "cache_age_s"
        }
    return value


def weather_review_evidence(sample: dict, plan: dict, model: str, freshness: dict) -> dict:
    """Only hashes and public source identifiers travel in alert.created, never the raw plan."""
    source = sample.get("service_sample") or {}
    return {
        "rules_version": WEATHER_ALERT_RULES_VERSION,
        "model": source.get("model") or sample.get("model") or model,
        "model_version": source.get("model_version") or sample.get("model_version"),
        "observed_at": freshness["observed_at"],
        "is_stale": freshness["is_stale"],
        "fallback_reason": freshness["fallback_reason"],
        "sample_digest": _digest(sample),
        "plan_digest": _digest(_decision_inputs(plan)),
    }


def weather_review_digest(
    tenant_id, user_id, request: dict, rows: list[dict], *, evidence: dict
) -> str:
    """Bind the reviewer, full decision inputs, policy and proposed writes. Check access separately."""
    return _digest(
        {
            "tenant": str(tenant_id),
            "actor": str(user_id),
            "request": request,
            "rows": rows,
            "evidence": evidence,
        }
    )
