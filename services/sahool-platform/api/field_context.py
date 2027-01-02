"""api/field_context.py — اشتقاق السياق الزراعيّ للحقل (Field agronomic context) — تفكيك B1.

عنقود مساعِدات مشترَك مُستخرَج من الوحدة الضخمة ``api/main.py``: اشتقاق سياق الحقل
الذي تحتاجه عدّة موجِّهات (ريّ/أمراض/توصيات موحَّدة/اكتمال البيانات) قبل تشغيل المنطق
النقيّ:

  • ``_growth_stage`` — مرحلة النموّ التقديريّة من العمر (FAO-56) — دالّة نقيّة.
  • ``_field_weather_context`` — (lat, lon, crop, stage, days_since_sowing) للحقل + موسمه.
  • ``_field_season_context`` — يوسّعها بإرجاع sowing_date (لنافذة الحصاد).
  • ``_latest_soil_moisture`` — أحدث قراءة رطوبة تربة صالحة (أو None).
  • ``_historical_rain_3d_mm`` — مطر تراكميّ تاريخيّ ٣ أيّام (لمخاطر الأمراض).
  • ``_resolve_recommendation_policy`` / ``_load_recommendation_policy`` — سياسة محرّكات
    التوصيات لكلّ مستأجِر (best-effort؛ غياب ⇒ None ⇒ السلوك الافتراضيّ).

**بلا تبعيّة على ``api.main``:** كلّ الدوالّ المعتمدة على القاعدة تستقبل ``conn`` كمعامل
(لا تدير اتّصالاً)، وكلّ الاستيرادات الثقيلة (``api.soil_telemetry`` ·
``api.recommendations_hub`` · ``core.season_phenology`` · ``api.weather_service_client``)
كسولة داخل الدوالّ — فلا دورة استيراد. تُعاد هذه الأسماء إلى فضاء ``api.main`` (إعادة
تصدير) كي تبقى نقاط الاستدعاء القائمة (``from api.main import …`` في الموجِّهات) صحيحة
دون تغيير سلوكيّ.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import HTTPException

from api.field_aggregate_ports import fields as field_commands
from shared.owner_calls import owner_db

logger = logging.getLogger(__name__)


def unread(what_ar: str, field_id: str, exc: Exception) -> str:
    """Tell the reader what could not be read; the database's own words stay in the log."""
    logger.warning("%s could not be read for field %s", what_ar, field_id, exc_info=exc)
    return f"تعذّر جلب {what_ar} ({type(exc).__name__})"


# مراحل النموّ التقريبيّة بالأيّام منذ البذار (FAO-56 — initial/dev/mid/late).
# ⚠ تقدير عامّ يحتاج معايرة لكلّ محصول؛ يُستخدم فقط لاختيار Kc حين توفّر sowing_date.
_STAGE_DAY_BOUNDS = ((30, "initial"), (60, "development"), (120, "mid"))


def _growth_stage(days_since_sowing: int | None) -> str | None:
    """يُرجع مرحلة النموّ من عدد الأيّام منذ البذار. None/غير معروف ⇒ None."""
    if days_since_sowing is None or days_since_sowing < 0:
        return None
    for bound, stage in _STAGE_DAY_BOUNDS:
        if days_since_sowing <= bound:
            return stage
    return "late"


def _season_stage(crop: str | None, age: int, accumulated_gdd: float | None = None) -> str | None:
    """مرحلة الموسم من المحلِّل الواحد ``core.gdd_phenology.phenology_progress`` (W1-10).

    حراريّة حين يُمرَّر GDD متراكم وتنطبق البطاقة، وإلّا تقويميّة من أيّام البطاقة (الاحتياط
    المُعلَن نفسه الذي تقرؤه حالة الموسم و/phenology). محصول غير مُعرَّف ⇒ None: حدود الأيّام
    العامّة لا تخصّه، والمرحلة المُختلَقة تقود Kc/التسميد المرحليّ. البطاقة المعروفة بلا مرحلة
    جارية ⇒ تقدير عامّ (السلوك السابق).
    """
    from core.gdd_phenology import phenology_progress
    from core.season_phenology import resolve_crop_id

    crop_id = resolve_crop_id(crop)
    resolved = phenology_progress(crop_id, age, accumulated_gdd) if age >= 0 else {}
    if resolved.get("stage"):
        return resolved["stage"]
    return _growth_stage(age) if crop_id else None


async def _field_weather_context(
    conn, field_id: str
) -> tuple[float, float, str | None, str | None, int | None]:
    """Weather and recommendations use the same active season and crop card."""
    lat, lon, crop, stage, sowing_date = await _field_season_context(conn, field_id)
    if lat is None or lon is None:
        raise HTTPException(
            status_code=422,
            detail="الحقل بلا إحداثيّات (lat/lon) — لا يمكن جلب الطقس. حدّد موقع الحقل أوّلاً.",
        )
    age = (date.today() - sowing_date).days if sowing_date is not None else None
    return lat, lon, crop, stage, age


_RAINFED_ALIASES = frozenset(
    {"rainfed", "rain-fed", "rain_fed", "rain fed", "dryland", "مطري", "بعلي"}
)


def normalize_irrigation_type(raw) -> str | None:
    """seasons/fields.irrigation_type normalised (case, whitespace, rainfed aliases); blank ⇒ None.

    None means unknown. The recommendation then keeps the irrigated path and reports
    ``irrigation_type = None`` so the caller can see the method was not established.
    """
    value = str(raw).strip().lower() if raw is not None else ""
    if value in _RAINFED_ALIASES:
        return "rainfed"
    return value or None


async def field_irrigation_type(conn, field_id: str, season) -> str | None:
    """The active season's irrigation method, else the field's registered one; None = unknown.

    Unknown is reported as None. It is not inferred to be rainfed, so the irrigated path
    still applies and the response says the method is unknown.
    """
    method = normalize_irrigation_type(season.get("irrigation_type") if season else None)
    if method is None:
        row = await conn.fetchrow(
            "SELECT irrigation_type FROM fields WHERE field_id = $1", field_id
        )
        method = normalize_irrigation_type(row.get("irrigation_type") if row else None)
    return method


async def _latest_soil_moisture(conn, field_id: str, *, root_zone: bool = False):
    """أحدث قراءة رطوبة تربة (٪) لأجهزة الحقل، أو None إن لا قراءة صالحة.

    يجلب قراءات soil_moisture من مخزن soil_observations القانوني ضمن سياق
    المستأجِر (RLS) إلّا ما صُحّح بغيره، ثمّ يلتقط أحدثها الصالحة عبر
    المنطق النقيّ pick_latest_soil_moisture (يتجاهل القيم خارج النطاق المعقول).
    يُعيد كائن SoilMoistureReading أو None — لا يرفع استثناء عند غياب البيانات
    (القرار يتدبّر None برشاقة: يعتمد احتياج الريّ بدلاً منها).

    ``root_zone=True`` (decision consumers): the most limiting current reading across depth
    bands (``pick_root_zone_soil_moisture``) instead of the newest at any depth.

    """
    from api.soil_telemetry import pick_latest_soil_moisture, pick_root_zone_soil_moisture

    rows = await conn.fetch(
        """SELECT value_json AS value, unit, observed_at AS recorded_at,
                  source_id AS device_id,
                  observation_id, quality_status, calibration_id, confidence,
                  depth_from_cm, depth_to_cm, provenance->>'depth_declared' AS depth_declared
             FROM soil_observations
            WHERE field_id = $1
              AND property = 'soil_moisture'
              AND source_type = 'sensor'
              AND quality_status <> 'rejected'
              AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions s
                               WHERE s.tenant_id = soil_observations.tenant_id
                                 AND s.superseded_observation_id = soil_observations.observation_id)
            ORDER BY observed_at DESC
            LIMIT 50""",
        field_id,
    )
    if root_zone:
        # A decision reads the driest current depth band, not the newest reading at any depth
        # (a wet surface reading hid a dry 40–60 cm layer).
        from api.device_registry import get_device_type

        max_age_s = (get_device_type("soil_moisture_sensor") or {}).get("max_reading_age_s")
        newest = pick_latest_soil_moisture([dict(r) for r in rows])
        if len(rows) == 50 and max_age_s is not None:
            # One busy depth fills the newest 50 by itself: ask for every depth still current.
            # When none of the 50 can be read, the others are current beside the oldest of them.
            since = newest.recorded_at if newest else rows[-1]["recorded_at"]
            rows = await conn.fetch(
                """SELECT value_json AS value, unit, observed_at AS recorded_at,
                          source_id AS device_id,
                          observation_id, quality_status, calibration_id, confidence,
                          depth_from_cm, depth_to_cm,
                          provenance->>'depth_declared' AS depth_declared
                     FROM (SELECT o.*, row_number() OVER (
                                      PARTITION BY depth_from_cm, depth_to_cm
                                      ORDER BY observed_at DESC) AS place
                             FROM soil_observations o
                            WHERE field_id = $1
                              AND property = 'soil_moisture'
                              AND source_type = 'sensor'
                              AND quality_status <> 'rejected'
                              AND NOT EXISTS (
                                  SELECT 1 FROM soil_observation_supersessions s
                                   WHERE s.tenant_id = o.tenant_id
                                     AND s.superseded_observation_id = o.observation_id)
                              AND observed_at >= $2) current
                    WHERE place <= 50""",
                field_id,
                since - timedelta(seconds=float(max_age_s)),
            )
        return pick_root_zone_soil_moisture([dict(r) for r in rows], max_age_s=max_age_s)
    return pick_latest_soil_moisture([dict(r) for r in rows])


async def _field_season_context(conn, field_id: str):
    """يجلب (lat, lon, crop, stage, sowing_date) للحقل + موسمه النشط (404 إن غاب).

    يوسّع _field_weather_context بإرجاع sowing_date (لنافذة الحصاد). يرفع 404 إن
    غاب الحقل. lat/lon قد يكونان None هنا (الطقس اختياريّ في التوصيات الموحَّدة).
    """
    row = await conn.fetchrow("SELECT lat, lon, crop FROM fields WHERE field_id = $1", field_id)
    if row is None:
        raise HTTPException(status_code=404, detail="الحقل غير موجود ضمن هذا المستأجِر")
    season = await conn.fetchrow(
        "SELECT crops, sowing_date FROM seasons "
        "WHERE field_id = $1 AND status = 'active' ORDER BY created_at DESC LIMIT 1",
        field_id,
    )
    return _field_season_details(row, season)


def _field_season_details(row, season):
    """Use the same crop card and stage in field weather, recommendations and hazards."""
    crop: str | None = row["crop"]
    stage = None
    sowing_date = None
    if season is not None:
        import json as _json

        crops = season["crops"]
        if isinstance(crops, str):
            try:
                crops = _json.loads(crops)
            except (ValueError, TypeError):
                crops = []
        if isinstance(crops, list) and crops:
            crop = str(crops[0])
        sowing_date = season["sowing_date"]
        if sowing_date is not None:
            # No GDD here (declared, W1-10 review): this runs inside the tenant connection, and
            # the thermal sum is a weather-service read that the season-state route makes only
            # after releasing its connection. The stage is therefore the resolver's calendar
            # fallback; the season state (/seasons/{sid}/state) carries the thermal stage.
            stage = _season_stage(crop, (date.today() - sowing_date).days)
    lat = float(row["lat"]) if row["lat"] is not None else None
    lon = float(row["lon"]) if row["lon"] is not None else None
    return lat, lon, crop, stage, sowing_date


def alert_rain_context(forecast) -> tuple[float | None, float | None, float | None]:
    """مطرُ التنبيهات: (الأخيرُ المرصود، نافذةُ التوقّع، مجموعُ ٣ أيّام) — و`None` **مجهولٌ** لا «لا مطر».

    استُخرِجت من `main.py` لا تجميلاً: الملفُّ تحت راتشِت تفكيكٍ يهبط ولا يصعد،
    والمنطقُ الذي لا يخصّ التوجيه موضعُه هنا مع `_historical_rain_3d_mm`. فالحدُّ
    يُخدَم بإخراج المنطق لا بضغط تعليقاته.

    والحكمُ نفسُه ليس هنا — يُفوَّض إلى `weather_advice.complete_rain_total`،
    السياسةُ الواحدة التي يسألها كلُّ سطح. و«الأخير» (G8) نفسُ ``irrigation_rain_window`` التي
    تسألها مساراتُ الريّ: مجموعُ اليوم توقّعٌ لا رصد فلا يُخصَم (مراجعة #1329).
    """
    from api.weather_advice import complete_rain_total, irrigation_rain_window

    recent, total_48h, _ = irrigation_rain_window([f.precipitation_mm for f in forecast[:3]])
    total_3d, _ = complete_rain_total([f.precipitation_mm for f in forecast[:3]], expected_count=3)
    return recent, total_48h, total_3d


#: نافذةُ المطر التاريخيّ بالأيّام — يقرؤها الاستعلامُ وشرطُ الاكتمال معاً،
#: فلا ينحرف أحدُهما عن الآخر.
_HISTORICAL_RAIN_DAYS = 3


async def _historical_rain_3d_mm(
    lat: float, lon: float, forecast_fallback: float | None
) -> float | None:
    """مطر تراكمي آخر ٣ أيام (أرشيف المزوّد، best_match) — لمخاطر الأمراض تُعدّ رطوبة الأيام
    السابقة لا المطر المستقبليّ. fallback لمجموع التوقّع إن تعذّر التاريخيّ.

    **ويُعيد `None` حين لا يكتمل المرصود** بدل مجموعٍ جزئيٍّ يُقدَّم كاملاً:
    `sum(... or 0.0)` كان يُنقِص المطرَ المُبلَّغ فيُنقِص خطرَ المرض المحسوب — أي
    ينحاز إلى **عدم** التحذير. والصفرُ الصريح يبقى رصداً.
    """
    from datetime import timedelta as _td

    from api.weather_service_client import historical_readings

    try:
        today = datetime.now(UTC).date()
        hist = await historical_readings(
            lat,
            lon,
            (today - _td(days=_HISTORICAL_RAIN_DAYS)).isoformat(),
            (today - _td(days=1)).isoformat(),
        )
        from api.weather_advice import complete_rain_total

        # **`expected_count` ثابتٌ لا مُشتقٌّ من الرَّدّ.** كتبتُ أوّلاً
        # `expected_count=len(hist)`، وأمسكها مراجعٌ آليّ: الأيّامُ الناقصةُ من
        # الأرشيف (best_match، وقد يغيب عنه يومٌ حديث) **تُحذَف من القائمة** ولا تصل `None` — فيصير
        # المتوقَّعُ مساوياً للمرصود دائماً، ويمرّ مجموعٌ جزئيٌّ بوصفه ثلاثةَ أيّام.
        # وذلك يُبطِل الخاصّيّةَ التي بُنيت السياسةُ لأجلها، ويُناقض اختبارَها
        # `complete_rain_total([1.0], expected_count=3) == (None, [1, 2])`.
        # والاستعلامُ يطلب ثلاثةَ أيّامٍ بعينها (`today-3` .. `today-1`)، فالعددُ ٣.
        total, _missing = complete_rain_total(
            [d.precipitation_mm for d in hist], expected_count=_HISTORICAL_RAIN_DAYS
        )
        # Three entries for two days, an undated sample or a previous window
        # cannot establish three consecutive closed days of rain or drought.
        expected = {(today - _td(days=n)).isoformat() for n in range(1, _HISTORICAL_RAIN_DAYS + 1)}
        if len(hist) != len(expected) or {d.date for d in hist} != expected or total is None:
            return None if forecast_fallback is None else round(forecast_fallback, 1)
        return round(total, 1)
    except Exception as exc:  # noqa: BLE001 — تعذّر التاريخيّ ⇒ fallback للتوقّع
        if (
            isinstance(exc, (PermissionError, MemoryError))
            or getattr(exc, "status_code", None) in (401, 403)
            or getattr(getattr(exc, "response", None), "status_code", None) in (401, 403)
        ):
            raise
        logging.exception("historical 3-day rain fetch failed; using forecast fallback")
        return None if forecast_fallback is None else round(forecast_fallback, 1)


async def _resolve_recommendation_policy(raw_value) -> set[str] | None:
    """يحوّل قيمة السياسة الخام (JSONB) إلى مجموعة مُعرّفات مُفعَّلة، أو None.

    دالّة نقيّة (لا قاعدة): تُفصَل عن القراءة كي يُعاد استخدامها في نقطة الاستبطان.
    تدعم شكلين متبادلين حصريّاً:
      • {"disabled": [...]} ⇒ المُفعَّل = كلّ المحرّكات المعروفة ناقص المُعطَّلة.
      • {"enabled":  [...]} ⇒ المُفعَّل = هذه المُعرّفات فقط (مقاطَعة مع المعروفة).
    أيّ شكل آخر (الاثنان معاً/لا شيء/فارغ/مُشوَّه) ⇒ None ⇒ «كلّ الافتراضيّ» (دون تغيير).
    """
    from api.recommendations_hub import list_engines

    if not isinstance(raw_value, dict):
        return None
    known = {e["id"] for e in list_engines()}
    has_disabled = "disabled" in raw_value
    has_enabled = "enabled" in raw_value
    # الشكلان حصريّان: وجود الاثنين أو غيابهما معاً ⇒ سياسة غير محدَّدة ⇒ None.
    if has_disabled == has_enabled:
        return None
    if has_disabled:
        disabled = raw_value.get("disabled")
        if not isinstance(disabled, list) or not disabled:
            return None
        return known - {str(x) for x in disabled}
    enabled = raw_value.get("enabled")
    if not isinstance(enabled, list) or not enabled:
        return None
    return known & {str(x) for x in enabled}


async def _load_recommendation_policy(conn) -> set[str] | None:
    """يقرأ سياسة محرّكات التوصيات للمستأجِر من جدول settings (best-effort).

    يستعلم الاتّصال المنطاقيّ (RLS يحصره بالمستأجِر): scope='platform',
    key='recommendation_engines'. القيمة JSONB قد تعود dict أو نصّاً (نُحلّله).
    أيّ خطأ (لا قاعدة، لا جدول، JSON مُشوَّه) ⇒ None — لا نرفع أبداً في مسار الطلب،
    فيبقى السلوك مطابقاً لليوم عند غياب السياسة.
    """
    import json as _json

    try:
        # savepoint: a failed optional read must not leave the request transaction aborted
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT value FROM settings WHERE scope = 'platform' AND key = 'recommendation_engines'"
            )
        if row is None:
            return None
        value = row["value"]
        if isinstance(value, str):
            value = _json.loads(value)
        return await _resolve_recommendation_policy(value)
    except Exception:  # noqa: BLE001 — best-effort: أيّ خطأ ⇒ None (سلوك افتراضيّ)
        logging.exception("recommendation policy load failed; defaulting to all engines")
        return None


async def read_ai_context_active_season(conn, field_id, tenant_id):
    async with conn.transaction():  # savepoint: an optional read must not abort the pack
        row = await conn.fetchrow(
            """
            SELECT to_jsonb(s.*) AS payload
            FROM seasons s
            WHERE s.field_id = $1 AND s.tenant_id = $2::uuid
              AND COALESCE(s.status, 'active') IN ('active', 'current', 'in_progress')
            ORDER BY s.created_at DESC NULLS LAST, s.season_id
            LIMIT 1
            """,
            field_id,
            tenant_id,
        )
    return row


async def read_ai_context_events(conn, field_id, tenant_id, limit):
    async with conn.transaction():  # savepoint: an optional read must not abort the pack
        rows = await conn.fetch(
            """
            SELECT event_id, event_type, payload, actor_id, occurred_at
            FROM events
            WHERE tenant_id = $2::uuid
              AND (entity_id = $1 OR payload->>'field_id' = $1)
              AND event_type <> 'ai.suggestion.generated'
            ORDER BY occurred_at DESC
            LIMIT $3
            """,
            field_id,
            tenant_id,
            limit,
        )
    return rows


async def read_field_history(conn, field_id: str, limit: int) -> list[dict]:
    """The field's own events, newest first, each with the recurring issues it shows
    (``GET /api/v1/fields/{field_id}/history``); none for a field the caller may not see."""
    from api.farm_scope import on_visible_field
    from api.platform_runtime import _issue_tags_from_event

    rows = await conn.fetch(
        f"""
        SELECT event_id, event_type, payload, occurred_at
        FROM events
        WHERE entity_type = 'field' AND entity_id = $1
          AND {on_visible_field("events.entity_id")}
        ORDER BY occurred_at DESC
        LIMIT $2
        """,
        field_id,
        max(1, min(limit, 1000)),  # قصّ [1..1000]: limit≤0 يرمي/يُفرغ بلا داعٍ
    )
    out_events: list[dict] = []
    for r in rows:
        payload = r["payload"] if isinstance(r["payload"], dict) else {}
        out_events.append(
            {
                "event_id": str(r["event_id"]),
                "event_type": r["event_type"],
                "occurred_at": r["occurred_at"].isoformat() if r["occurred_at"] else "",
                "issue_tags": _issue_tags_from_event(r["event_type"], payload),
            }
        )
    return out_events


async def read_ai_context_drawings(conn, field_id, tenant_id):
    async with conn.transaction():  # savepoint: an optional read must not abort the pack
        rows = await conn.fetch(
            """
            SELECT feature_id, kind, workflow, properties, measurements, validation, version,
                   updated_at, count(*) OVER () AS total
            FROM drawing_features
            WHERE tenant_id = $1::uuid AND field_id = $2 AND deleted_at IS NULL
            ORDER BY updated_at DESC
            LIMIT 200
            """,
            tenant_id,
            field_id,
        )
    return rows


def most_severe_first(alerts: str) -> str:
    """The ORDER BY of a list of alerts that stops at a limit: the newest first would drop an
    older critical alert behind newer notices."""
    return (
        f"CASE {alerts}.severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 WHEN 'watch' THEN 2 ELSE 3 END,"
        f" {alerts}.created_at DESC NULLS LAST, {alerts}.alert_id"
    )


async def read_ai_context_alerts(conn, field_id, tenant_id):
    async with conn.transaction():  # savepoint: an optional read must not abort the pack
        rows = await conn.fetch(
            f"""
            SELECT to_jsonb(a.*) AS payload, count(*) OVER () AS total,
                   max(greatest(a.created_at, a.updated_at)) OVER () AS newest_at
            FROM alerts a
            WHERE a.tenant_id = $1::uuid AND a.field_id = $2
            ORDER BY a.status = 'active' DESC, {most_severe_first("a")}
            LIMIT 50
            """,
            tenant_id,
            field_id,
        )
    return rows


async def read_ai_context_recommendations(conn, field_id, tenant_id):
    async with conn.transaction():  # savepoint: an optional read must not abort the pack
        rows = await conn.fetch(
            """
            SELECT to_jsonb(r.*) AS payload, count(*) OVER () AS total
            FROM recommendations r
            WHERE r.tenant_id = $1::uuid AND r.field_id = $2
            ORDER BY COALESCE(r.issued_at, r.created_at) DESC NULLS LAST
            LIMIT 50
            """,
            tenant_id,
            field_id,
        )
    return rows


# ─── بوّابة PHI على تسجيل الحصاد (create_activity[harvest] + create_harvest_lot) ───
# كلّ رشّات الحقل المنفَّذة حتى تاريخ الحصاد (RLS عبر conn المستأجِر)، بلا سقف: رشّةٌ أقدم
# بفترةٍ أطول قد تكون هي الحاجبة، وحقلٌ يُرَشّ منطقةً منطقة يتجاوز أيّ سقفٍ للعدد.
# و``input_journal`` (v319) عبر to_jsonb فيُقرأ NULL على مخطَّطٍ بلا v319 بدل خطأ عمود: رشّةٌ
# نُقِل تاريخها للأمام تبقى تحجب الأيّام التي كانت تحجبها (``_restriction_start``).
_DONE_SPRAYS_SQL = """
    SELECT activity_id, performed_on, details, j.journal AS input_journal
    FROM activities, LATERAL (
        SELECT COALESCE(to_jsonb(activities) -> 'input_journal', '[]'::jsonb) AS journal
    ) j
    WHERE field_id = $1 AND activity_type = 'spraying' AND status = 'done'
      AND performed_on IS NOT NULL AND (performed_on <= $2 OR EXISTS (
          SELECT 1 FROM jsonb_array_elements(j.journal) e
          WHERE (e ->> 'performed_on_from')::date <= $2))
    ORDER BY performed_on DESC, created_at DESC
"""


def _details_dict(raw) -> dict:
    if isinstance(raw, str):
        import json as _json

        try:
            raw = _json.loads(raw)
        except (TypeError, ValueError):
            return {}
    return raw if isinstance(raw, dict) else {}


def spray_restriction_end(row, performed_on, details) -> date | None:
    """اليوم الذي ينتهي فيه حجبُ هذا الصفّ للحصاد كما تقرؤه البوّابة، أو None إن كان لا يحجب:
    ليست رشّةً منفَّذة، أو بلا تاريخ، أو بلا PHI معروف، أو PHI صفر."""
    from core.engines.pesticide import phi_days_from_details

    if row["activity_type"] != "spraying" or row["status"] != "done" or performed_on is None:
        return None
    phi_days = phi_days_from_details(_details_dict(details))
    return performed_on + timedelta(days=phi_days) if phi_days else None


def phi_correction_override(user, row, performed_on, details, command_details) -> dict | None:
    """تصحيحٌ يُنهي حجبَ رشّةٍ أبكر يحتاج سلطةَ التجاوز نفسها (المالك، صراحةً وبسبب) وإلّا
    409/422/403 قبل أيّ كتابة؛ ما لا يُقصِّره ⇒ None. يُحسَب ممّا تقرؤه البوّابة قبلُ وبعدُ."""
    before = spray_restriction_end(row, row["performed_on"], row["details"])
    after = spray_restriction_end(row, performed_on, details)
    if before is None or (after is not None and after >= before):
        return None
    detail = {
        "message_ar": (
            f"التصحيح يُنهي فترة الأمان قبل الحصاد (PHI) أبكر من {before.isoformat()} — "
            "يلزمه تجاوزٌ صريح من المالك بسبب"
        ),
        "code": "phi_correction_shortens_restriction",
        "earliest_safe_date": before.isoformat(),
        "corrected_safe_date": after.isoformat() if after else None,
    }
    override = command_details or {}
    return _phi_override_grant(
        user, detail, override.get("phi_override"), override.get("phi_override_reason")
    )


def _restriction_start(performed_on: date, journal, harvest_date: date) -> date | None:
    """أحدثُ يومٍ ≤ الحصاد يبدأ منه حجبُ الرشّة: تاريخها، أو تاريخٌ نُقِلت عنه بلا تجاوز.

    بلا هذا يُحرِّر نقلُ الرشّة **للأمام** (المفتوح لكلّ مُصحِّح) الأيّامَ التي قبلها. تصحيحٌ
    بتجاوز المالك يُسقِط ما قبله. None ⇒ الرشّة بعد الحصاد فلا تخصّه."""
    starts: list[date] = []
    for entry in journal:
        if entry.get("phi_override"):
            starts.clear()
        elif entry.get("performed_on_from"):
            starts.append(date.fromisoformat(entry["performed_on_from"]))
    return max((d for d in (*starts, performed_on) if d <= harvest_date), default=None)


def phi_override_record(user, check, override, reason) -> dict:
    """حصاد داخل فترة الأمان: 409 ما لم يُطلَب تجاوز صريح بسبب ومن صاحب صلاحيّة
    ``HARVEST_AUTHORIZE`` (المالك حصراً). يُرجع سجلّ التجاوز ليُحفَظ مع الحصاد."""
    blocking = check.blocking_spray
    detail = {
        "message_ar": check.message_ar,
        "code": "phi_not_elapsed",
        "product": blocking.product if blocking else None,
        "spray_date": blocking.performed_on.isoformat() if blocking else None,
        "phi_days": blocking.phi_days if blocking else None,
        "days_since_spray": check.days_since_spray,
        "earliest_safe_date": (
            check.earliest_safe_date.isoformat() if check.earliest_safe_date else None
        ),
    }
    return _phi_override_grant(user, detail, override, reason)


def _phi_override_grant(user, detail: dict, override, reason) -> dict:
    """سلطة تجاوز PHI الواحدة: بلا طلبٍ صريح 409 بـ``detail``، وبلا سبب 422، ولغير المالك 403."""
    from core.authorization import Permission, has_permission

    if override is not True:
        raise HTTPException(status_code=409, detail=detail)
    reason_text = reason.strip() if isinstance(reason, str) else ""
    if len(reason_text) < 3:
        raise HTTPException(
            status_code=422,
            detail={
                "message_ar": "تجاوز بوّابة PHI يتطلّب سبباً صريحاً (phi_override_reason)",
                "code": "phi_override_reason_required",
            },
        )
    if not has_permission(user, Permission.HARVEST_AUTHORIZE):
        raise HTTPException(
            status_code=403,
            detail={
                "message_ar": "تجاوز بوّابة PHI صلاحيّة المالك حصراً (harvest:authorize)",
                "code": "phi_override_forbidden",
            },
        )
    return {
        "reason": reason_text[:500],
        "by": str(getattr(user, "user_id", "") or ""),
        "at": datetime.now(UTC).isoformat(),
    }


async def recorded_sprays(conn, field_id, harvest_date):
    """Use the same dated spray journal for PHI checks and field evidence."""
    from core.engines.pesticide import (
        SprayRecord,
        phi_days_from_details,
        spray_product_from_details,
    )

    rows = await conn.fetch(_DONE_SPRAYS_SQL, field_id, harvest_date)
    sprays = []
    for r in rows:
        d = _details_dict(r["details"])
        journal = r["input_journal"]
        journal = json.loads(journal) if isinstance(journal, str) else journal
        start = _restriction_start(r["performed_on"], journal or [], harvest_date)
        if start is None:
            continue
        sprays.append(
            SprayRecord(
                performed_on=start,
                phi_days=phi_days_from_details(d),
                product=spray_product_from_details(d),
                activity_id=r["activity_id"],
            )
        )
    return sprays


async def harvest_phi_check(conn, user, field_id, harvest_date, override=False, reason=None):
    """يقيّم PHI لحصاد الحقل في ``harvest_date`` (None ⇒ لا تاريخ ⇒ لا فحص ⇒ None).

    يرفع 409/422/403 (انظر ``phi_override_record``)؛ وإلّا يُرجع نتيجة الفحص كقاموس
    (``limitations`` تحمل ``phi_unknown`` عند وجود أي رشّة بلا PHI، و``override`` حين تُجووِز).
    خطأ القاعدة يتسرّب إلى معالِج المسار ⇒ 503 (لا حصاد بلا فحص — فشل مغلق)."""
    from core.engines.pesticide import evaluate_harvest_phi

    if harvest_date is None:
        return None
    sprays = await recorded_sprays(conn, field_id, harvest_date)
    check = evaluate_harvest_phi(harvest_date, sprays)
    out = check.to_dict()
    if not check.allowed:
        out["override"] = phi_override_record(user, check, override, reason)
    return out


async def activity_details_with_phi_gate(conn, user, field_id, req) -> dict:
    """تفاصيل نشاط ``create_activity`` بعد بوّابة PHI: غير الحصاد يمرّ كما هو؛ الحصاد
    (تاريخ التنفيذ أو المُجدوَل) يُفحَص، والتجاوز يُطلَب في التفاصيل نفسها
    (``phi_override: true`` + ``phi_override_reason``) ويُسجَّل فيها تحت ``phi_check``."""
    details = dict(req.details or {})
    if req.activity_type != "harvest":
        return details
    raw_date = req.performed_on or req.scheduled_for
    harvest_date = date.fromisoformat(raw_date.strip()) if raw_date else None
    override, reason = details.get("phi_override"), details.get("phi_override_reason")
    phi = await harvest_phi_check(conn, user, field_id, harvest_date, override, reason)
    if phi is None:
        return details
    details["phi_check"] = phi  # يكتب فوق أيّ phi_check من العميل: الخادم مصدره الوحيد
    if phi["limitations"]:
        prior = details.get("limitations")
        prior = [x for x in prior if isinstance(x, str)] if isinstance(prior, list) else []
        details["limitations"] = sorted(set(prior) | set(phi["limitations"]))
    return details


async def harvest_lot_phi_check(conn, user, req, harvest_date):
    """بوّابة PHI لـ``create_harvest_lot`` (التجاوز من حقلَي الطلب phi_override/_reason)."""
    return await harvest_phi_check(
        conn, user, req.field_id, harvest_date, req.phi_override, req.phi_override_reason
    )


async def field_elevation_or_none(conn, field_id: str) -> float | None:
    """ارتفاع الحقل المسجَّل (``fields.elevation_m``) أو ``None`` — لا افتراض (fields-16)."""
    from api.water_ledger_inputs import field_elevation_m

    row = await conn.fetchrow("SELECT elevation_m FROM fields WHERE field_id = $1", field_id)
    return field_elevation_m(row.get("elevation_m")) if row else None


# ─── v278: a field with harvest lots is not deleted, merged away or split away ───
async def refuse_if_fields_have_harvest_lots(conn, field_ids: list[str], action_ar: str) -> None:
    """A field with harvest lots is not deleted, merged away or split away.

    v278 made ``harvest_lots.field_id`` ON DELETE RESTRICT: before it, deleting a field (directly,
    or as the source of a merge or split) cascaded to its harvest lots and from them to their custody
    chain, erasing the traceability record of everything harvested there. With RESTRICT the DELETE
    fails inside the transaction; this check answers 409 with the reason first, instead of letting the
    foreign-key error surface as the generic 503 of the field routes.

    Lots keep naming the field they were harvested from: re-pointing them to a merged or split field
    would change where the produce came from, so the operator resolves it explicitly.
    """
    ids = sorted({str(f) for f in field_ids if f})
    if not ids:
        return
    # Lock the fields first (sorted, so concurrent callers take locks in one order): creating a
    # lot takes a KEY SHARE lock on its field through the FK, so no lot can be committed between
    # this count and the DELETE that follows in the caller's transaction.
    await owner_db(conn).execute(
        "SELECT 1 FROM fields WHERE field_id = ANY($1::text[]) ORDER BY field_id FOR UPDATE", ids
    )
    held = await conn.fetchval(
        "SELECT count(*) FROM harvest_lots WHERE field_id = ANY($1::text[])",
        ids,
    )
    if held and int(held) > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"لا يمكن {action_ar}: للحقل دفعات حصاد مسجَّلة ({int(held)}) وسلسلة حيازتها "
                "سجلّ تتبّع لا يُمحى. يبقى الحقل ما دامت دفعاته قائمة."
            ),
        )


# ─── v289 and every ON DELETE RESTRICT: a protected record answers 409, not 503 ───
def protected_reference_conflict(exc: Exception, action_ar: str) -> HTTPException | None:
    """A foreign-key refusal of a ``fields`` row DELETE, as a 409 that names the record.

    Owner decision (2026-11-24, review of #1598): a field with a scouting verification record (v289
    links reference ``field_tasks`` ON DELETE RESTRICT) is refused explicitly, like harvest lots
    (v278): the record is not erased. Before, the foreign-key error fell into the field routes'
    generic "database unavailable" 503 from a healthy database. Called only by ``delete_field_row``:
    SQLSTATE 23503 is also raised by an INSERT whose foreign key is missing (merge and split insert
    the new field first), and that is not a protected record, so it keeps the 503 path (hospital
    review of #1608). PostgreSQL 18 reports ON DELETE RESTRICT as 23001.
    """
    if getattr(exc, "sqlstate", None) not in {"23503", "23001"}:
        return None
    table = str(getattr(exc, "table_name", "") or "")
    if table.startswith("scouting_verification_"):
        return HTTPException(
            status_code=409,
            detail=f"للحقل سجلّ تحقّق ميدانيّ (scouting_verification) لا يُمحى — يتعذّر {action_ar}.",
        )
    return HTTPException(
        status_code=409,
        detail=f"للحقل سجلّات مرتبطة لا تُحذف ({table or 'restricted reference'}) — يتعذّر {action_ar}.",
    )


#: v281 ledger tables whose ``season_id`` is guarded by an INSERT/UPDATE trigger, not a foreign key.
LEDGER_SEASON_TABLES: tuple[str, ...] = (
    "farm_operation_ledger",
    "farm_season_budget_lines",
    "farm_revenue_records",
    "farm_indirect_cost_pools",
    "farm_ledger_inventory_projections",
    "farm_ledger_erp_projection_outbox",
    "farm_ledger_economic_snapshots",
)


async def assert_no_ledger_season_history(conn, field_id: str, action_ar: str) -> None:
    """DATA-02: refuse (409) deleting a field whose seasons are named by ledger records.

    ``seasons`` rows cascade with their field, and v281 replaced the ledger's season foreign
    keys with a trigger that runs on INSERT/UPDATE only. Deleting the field therefore left
    cost, budget and revenue rows naming a season that no longer exists. Cost history is not
    erased to make a field deletable: the field stays while ledger records name its seasons.

    This check gives the caller a 409 that names every ledger table. It does not by itself
    exclude a ledger write that commits between it and the DELETE: the v294 triggers do, with
    an advisory lock per season shared by ledger writes and exclusive for the deletion, and
    their refusal reaches the caller as the 409 of ``protected_reference_conflict``.
    """
    await owner_db(conn).execute("SELECT 1 FROM fields WHERE field_id = $1 FOR UPDATE", field_id)
    season_ids = [
        r["season_id"]
        for r in await conn.fetch(
            "SELECT season_id FROM seasons WHERE field_id = $1 ORDER BY season_id FOR UPDATE",
            field_id,
        )
    ]
    if not season_ids:
        return
    held: list[str] = []
    for table in LEDGER_SEASON_TABLES:
        # Resolved through search_path, exactly like the unqualified query below.
        if await conn.fetchval("SELECT to_regclass($1) IS NULL", table):
            continue
        # ``table`` comes from the constant above, never from a request.
        if await conn.fetchval(
            f"SELECT 1 FROM {table} WHERE season_id = ANY($1::text[]) LIMIT 1",  # noqa: S608
            season_ids,
        ):
            held.append(table)
    if held:
        raise HTTPException(
            status_code=409,
            detail=(
                f"لا يمكن {action_ar}: لمواسم الحقل سجلّات في دفتر العمليات والتكلفة "
                f"({', '.join(held)}) — سجلّ الكلفة لا يُمحى. يبقى الحقل ما دامت سجلّاته قائمة."
            ),
        )


async def delete_field_row(conn, field_id: str, action_ar: str) -> None:
    """The only way the field routes delete a ``fields`` row (delete, merge and split).

    A foreign-key refusal of this DELETE becomes the 409 above; the caller's ``except HTTPException``
    passes it through and the transaction rolls back whole, so no event is emitted and nothing is
    deleted. Every other error is re-raised unchanged and keeps the route's 503 path.
    """
    await assert_no_ledger_season_history(conn, field_id, action_ar)
    try:
        await field_commands.delete_field(conn, field_id)
    except Exception as exc:  # noqa: BLE001 — re-raised unless this DELETE hit a protected reference
        conflict = protected_reference_conflict(exc, action_ar)
        if conflict is None:
            raise
        raise conflict from exc


def count_distinct_acquisition_dates(per_indicator: dict) -> int:
    """One satellite acquisition may contribute several processed indicators."""
    dates: set[str] = set()
    for block in per_indicator.values():
        if not isinstance(block, dict):
            continue
        for item in block.get("dates") or []:
            observed = item.get("date") if isinstance(item, dict) else item
            if isinstance(observed, str) and len(observed) >= 10:
                dates.add(observed[:10])
    return len(dates)


async def active_season_row(conn, field_id: str):
    """The field's active season as the irrigation recommendation reads it, or None."""
    return await conn.fetchrow(
        "SELECT season_id, cultivar, irrigation_type FROM seasons WHERE field_id = $1 "
        "AND status = 'active' ORDER BY created_at DESC LIMIT 1",
        field_id,
    )


# v49.5 hardening: keep the AI context compact, tenant-scoped, and safe to pass to an LLM.
CONTEXT_MAX_ITEMS = {
    "events": 120,
    "drawings": 80,
    "alerts": 40,
    "recommendations": 40,
}
_CONTEXT_MAX_BYTES = 36_000
_REDACT_KEYS = {
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "email",
    "phone",
    "mobile",
    "sms_number",
    "whatsapp_number",
    "owner_name",
    "registry_no",
    "national_id",
    "file_url",
    "signed_url",
    "url",
}


def _is_sensitive_key(key: Any) -> bool:
    k = str(key).lower()
    return any(marker in k for marker in _REDACT_KEYS)


def _redact_value(key: Any, value: Any, *, limit_lists: bool = True) -> Any:
    if _is_sensitive_key(key):
        return "[redacted]"
    if isinstance(value, dict):
        return {str(k): _redact_value(k, v, limit_lists=limit_lists) for k, v in value.items()}
    if isinstance(value, list):
        items = value[:50] if limit_lists else value
        return [_redact_value(key, item, limit_lists=limit_lists) for item in items]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…[truncated]"
    return value


def redact_context(value: Any) -> Any:
    return _redact_value("", value)


_OUTLINE_MAX_BYTES = 6_000


def _round_coordinates(value: Any) -> Any:
    if isinstance(value, list):
        return [_round_coordinates(item) for item in value]
    return round(value, 6) if isinstance(value, float) else value


def _redact_field_profile(profile: Any) -> Any:
    """The field row, redacted, with its outline whole or not there.

    An outline cut to its first 50 corners is the outline of another field, and what is measured
    against it is wrong. Six decimals are about 0.1 m on the ground.
    """
    if not isinstance(profile, dict):
        return redact_context(profile)
    outline = profile.get("geometry") or profile.get("geom")
    if isinstance(outline, str):
        try:
            outline = json.loads(outline)
        except ValueError:
            outline = None
    # ``geom`` is the same outline a second time (the PostGIS column): one copy is kept.
    kept = redact_context({k: v for k, v in profile.items() if k not in ("geometry", "geom")})
    if isinstance(outline, dict):
        outline = _redact_value(
            "", {k: _round_coordinates(v) for k, v in outline.items()}, limit_lists=False
        )
        if 0 < _json_size(outline) <= _OUTLINE_MAX_BYTES:
            kept["geometry"] = outline
        else:
            kept["geometry_omitted_by_budget"] = True
    return kept


def _json_size(value: Any) -> int:
    try:
        return len(
            json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":")).encode(
                "utf-8"
            )
        )
    except Exception:  # noqa: BLE001
        return 0


def _budget_item_priority(section: str, item: dict[str, Any]) -> int:
    """Use recorded, typed evidence markers, never free-text model instructions."""
    if section == "operations_timeline":
        kind = str(item.get("event_type") or "")
        if kind in {
            "FIELD_CREATED",
            "FIELD_GEOMETRY_CHANGED",
            "ai.anomaly.detected",
            "ai.suggestion.reviewed",
        }:
            return 100
        if kind.startswith(("irrigation.", "soil.", "inspection.", "field.")):
            return 75
        return 30
    if section == "alerts_context":
        severity = str(item.get("severity") or "").lower()
        return 100 if severity in {"critical", "high", "emergency"} else 45
    if section == "recommendations_context":
        status = str(item.get("status") or "").lower()
        return 95 if status in {"approved", "accepted", "verified"} else 35
    if section == "drawing_context":
        kind = str(item.get("kind") or "").lower()
        return 95 if kind in {"field_boundary", "boundary", "landmark"} else 25
    return 0


def _budget_item_is_foreign(item: dict[str, Any], tenant_id: Any, field_id: Any) -> bool:
    """Defense in depth for explicit identifiers; owner-scoped reads remain mandatory."""
    for record in (item, item.get("payload")):
        if not isinstance(record, dict):
            continue
        for key, expected in (("tenant_id", tenant_id), ("field_id", field_id)):
            if expected is not None and record.get(key) is not None:
                if str(record[key]) != str(expected):
                    return True
    return False


def _final_context_json_size(
    payload: dict[str, Any], budget: dict[str, Any], measure: Callable[[dict[str, Any]], int]
) -> int:
    """Measure the *entire* response, including the byte-count field itself."""
    for _ in range(12):
        size = measure(payload)
        if size == 0:  # `_json_size` returns zero for unserialisable data.
            raise HTTPException(status_code=413, detail="تعذّر قياس حجم سياق الحقل بأمان")
        if budget.get("actual_bytes_after_final_trim") == size:
            return size
        budget["actual_bytes_after_final_trim"] = size
    raise HTTPException(status_code=413, detail="تعذّر تثبيت قياس حجم سياق الحقل")


def _context_slim_block(section: str, block: Any) -> Any:
    """Retain source identity and small agronomic facts if details cannot fit."""
    keep = {
        "field_profile": (
            "field_id",
            "name",
            "field_name",
            "region",
            "area_ha",
            "area_hectares",
            "lat",
            "lon",
            "elevation_m",
            "crop_type",
            "crop_name",
        ),
        "active_season": (
            "id",
            "season_id",
            "field_id",
            "tenant_id",
            "crops",
            "cultivar",
            "sowing_date",
            "season_end",
            "seed_rate_kg_ha",
            "crop",
            "crop_id",
            "crop_name",
            "variety",
            "status",
            "start_date",
            "end_date",
            "source",
            "provenance",
        ),
        "crop_knowledge": (
            "available",
            "status",
            "source",
            "sources",
            "provenance",
            "knowledge_digest",
            "crop_id",
            "variety_id",
            "source_ids",
            "confidence",
            "decision_authority",
            "reason",
            "crop",
            "variety",
        ),
        "imagery_timeline": (
            "available",
            "since",
            "until",
            "range_days",
            "total_dates",
            "unique_scene_dates",
            "unread_indicators",
            "note_ar",
            "freshness_score",
            "provenance",
        ),
        "weather_history": (
            "available",
            "range",
            "location",
            "derived_from",
            "canonical_state_id",
            "summary",
            "source",
            "quality_status",
            "coverage",
            "freshness_score",
            "provenance",
            "days_omitted_by_budget",
            "monthly_omitted_by_budget",
            "limitations_omitted_by_budget",
        ),
        "approved_soil_lab": (
            "owner",
            "tenant_id",
            "field_id",
            "available",
            "status",
            "reason",
            "source",
            "provenance",
            "results",
            "lab_id",
            "approved_at",
            "approval_status",
        ),
    }
    if not isinstance(block, dict) or section not in keep:
        return block
    result = {key: block[key] for key in keep[section] if key in block}
    if section == "imagery_timeline" and block.get("per_indicator"):
        result["index_details_omitted_by_budget"] = True
    if len(result) != len(block):
        result["details_omitted_by_budget"] = True
    return result


def _imagery_date(item: Any) -> str | None:
    if isinstance(item, dict):
        item = item.get("date") or item.get("acquisition_date") or item.get("acquisition_datetime")
    if isinstance(item, str):
        try:
            return date.fromisoformat(item[:10]).isoformat()
        except ValueError:
            pass
    return None


def _imagery_histories(imagery: dict[str, Any]) -> list[tuple[dict[str, Any], list[Any]]]:
    return [
        (block, block["dates"])
        for block in (imagery.get("per_indicator") or {}).values()
        if isinstance(block, dict) and isinstance(block.get("dates"), list) and block["dates"]
    ]


def _compact_imagery_dates(
    imagery: dict[str, Any],
    histories: list[tuple[dict[str, Any], list[Any]]],
    size: Callable[[], int],
) -> None:
    """Refit the owner's newest-first histories after other evidence releases space."""
    if imagery.get("index_details_omitted_by_budget"):
        return
    if not histories:
        return

    def keep_dates(limit: int) -> None:
        if imagery.get("grid_details_omitted_by_budget") or any(
            len(dates) > limit for _, dates in histories
        ):
            imagery["details_omitted_by_budget"] = True
        else:
            imagery.pop("details_omitted_by_budget", None)
        for block, dates in histories:
            block["dates"] = dates[:limit]
            count = len(dates) - len(block["dates"])
            if count:
                block["dates_omitted_by_budget"] = count
                block["latest_omitted_date"] = _imagery_date(dates[limit])
                block["earliest_omitted_date"] = _imagery_date(dates[-1])
            else:
                for key in (
                    "dates_omitted_by_budget",
                    "latest_omitted_date",
                    "earliest_omitted_date",
                ):
                    block.pop(key, None)

    full = max(len(dates) for _, dates in histories)
    keep_dates(full)
    if size() <= _CONTEXT_MAX_BYTES:
        return
    best, high = 0, full - 1
    while best < high:
        middle = (best + high + 1) // 2
        keep_dates(middle)
        if size() <= _CONTEXT_MAX_BYTES:
            best = middle
        else:
            high = middle - 1
    keep_dates(best)


def _drop_imagery_grids(imagery: dict[str, Any], size: Callable[[], int]) -> None:
    """Release optional grids before sacrificing the master NDVI grid or scene dates."""
    for index in ("msavi", "reci", "ndmi", "ndvi"):
        if size() <= _CONTEXT_MAX_BYTES:
            break
        if f"{index}_grid" not in imagery:
            continue
        del imagery[f"{index}_grid"]
        imagery.pop(f"{index}_grid_quality", None)
        metadata = imagery.get("grid_metadata")
        if isinstance(metadata, dict):
            metadata.pop(index, None)
        imagery["grid_details_omitted_by_budget"] = True
        imagery["details_omitted_by_budget"] = True


def _compact_soil_lab_results(block: dict[str, Any], size: Callable[[], int]) -> None:
    """Preserve the authority and as many complete approved records as can fit."""
    results = block.get("results")
    if not isinstance(results, list) or not results:
        return
    block["details_omitted_by_budget"] = True

    def keep_results(limit: int) -> None:
        block["results"] = results[:limit]
        block["results_omitted_by_budget"] = len(results) - limit

    best, high = 0, len(results) - 1
    while best < high:
        middle = (best + high + 1) // 2
        keep_results(middle)
        if size() <= _CONTEXT_MAX_BYTES:
            best = middle
        else:
            high = middle - 1
    keep_results(best)
    if not best:
        block["status"] = "omitted_by_budget"
        block["reason"] = "approved_soil_lab_results_omitted_by_budget"


def apply_final_context_budget(
    payload: dict[str, Any],
    *,
    measure: Callable[[dict[str, Any]], int] = _json_size,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Redact, retain priority evidence, then enforce 36 KB on the final packet.

    This is the last mutation of the pack before response-model serialization. The
    tenant's trusted AI policy is installed by the caller *before* this function
    and is never weakened or removed to make room for evidence.
    """
    warnings: list[str] = []
    budget: dict[str, Any] = {
        "max_bytes": _CONTEXT_MAX_BYTES,
        "actual_bytes_before_final_trim": _json_size(payload),
        "actual_bytes_after_final_trim": 0,
        "trimmed": False,
    }
    payload["field_profile"] = _redact_field_profile(payload.get("field_profile") or {})
    payload["crop_knowledge"] = redact_context(payload.get("crop_knowledge") or {})
    # Source records stay intact until the byte budget can report omissions.
    for section in ("imagery_timeline", "weather_history", "approved_soil_lab", "outcomes_context"):
        payload[section] = _redact_value("", payload.get(section) or {}, limit_lists=False)
    reclamation = payload.pop("reclamation_evidence", None)
    operation_windows = payload.pop("operation_windows", None)
    payload["active_season"] = (
        redact_context(payload.get("active_season")) if payload.get("active_season") else None
    )

    # Redact each *row* instead of the containing list: the generic redactor
    # limits nested arrays to 50, which used to silently erase real events 51–120.
    specs = (
        ("operations_timeline", "events", "events"),
        ("drawing_context", "features", "drawings"),
        ("alerts_context", "items", "alerts"),
        ("recommendations_context", "items", "recommendations"),
    )
    original_rows: dict[str, list[dict[str, Any]]] = {}
    initial_omissions: dict[str, int] = {}
    initial_list_omissions: dict[str, int] = {}
    candidates: list[tuple[int, int, int, str]] = []
    for order, (section, list_key, max_key) in enumerate(specs):
        original = payload.get(section) or {}
        if not isinstance(original, dict):
            original = {}
        block = redact_context({key: value for key, value in original.items() if key != list_key})
        raw = original.get(list_key)
        raw = raw if isinstance(raw, list) else []
        max_items = CONTEXT_MAX_ITEMS[max_key]
        kept: list[dict[str, Any]] = []
        out_of_scope = 0
        for item in raw[:max_items]:
            if not isinstance(item, dict):
                continue
            if _budget_item_is_foreign(item, payload.get("tenant_id"), payload.get("field_id")):
                out_of_scope += 1
                continue
            kept.append(redact_context(item))
        if out_of_scope:
            block["omitted_out_of_scope"] = out_of_scope
        extra = max(0, len(raw) - max_items)
        if extra:
            block[f"{list_key}_omitted_by_budget"] = extra
            block["omitted_by_budget"] = int(block.get("omitted_by_budget") or 0) + extra
            budget["trimmed"] = True
        initial_omissions[section] = int(block.get("omitted_by_budget") or 0)
        initial_list_omissions[section] = extra
        block[list_key] = kept
        payload[section] = block
        original_rows[section] = kept
        for index, item in enumerate(kept):
            candidates.append((_budget_item_priority(section, item), -index, order, section))

    # This summary reads the *redacted* field name; never echo raw owner data.
    payload["ai_context_summary_ar"] = summarize_field_context_ar(payload)
    readiness = payload.get("readiness") or {}
    if not isinstance(readiness, dict):
        readiness = {}
    readiness = redact_context(readiness)
    existing_warnings = readiness.get("warnings")
    if not isinstance(existing_warnings, list):
        existing_warnings = []
    readiness["warnings"] = existing_warnings
    payload["readiness"] = readiness
    readiness["context_budget"] = budget
    readiness["complete"] = not existing_warnings

    def size() -> int:
        return _final_context_json_size(payload, budget, measure)

    def flag_trim() -> None:
        if not warnings:
            warnings.append("تم تقليص سياق AI ضمن ميزانية الحجم وعدد العناصر الآمنة.")
            readiness["warnings"].extend(warnings)
            readiness["complete"] = False
        budget["trimmed"] = True

    if budget["trimmed"]:
        flag_trim()
    # Trim bulky history before evicting any evidence rows.
    details = (
        ("weather_history", "days"),
        ("weather_history", "monthly"),
        ("weather_history", "limitations"),
        ("field_profile", "metadata"),
    )
    for section, key in details:
        if size() <= _CONTEXT_MAX_BYTES:
            break
        block = payload.get(section)
        if isinstance(block, dict) and key in block:
            removed = block.pop(key)
            if isinstance(removed, list):
                block[f"{key}_omitted_by_budget"] = len(removed)
            block["details_omitted_by_budget"] = True
            flag_trim()

    # The outline goes later, with its section: the zoning grid is judged against it, and old
    # image dates are worth less than that.
    imagery = payload["imagery_timeline"]
    histories = _imagery_histories(imagery)
    if size() > _CONTEXT_MAX_BYTES:
        flag_trim()
        _compact_imagery_dates(imagery, histories, size)

    # Discard routine rows before slimming current grids or approved soil results.
    # Retain row order within each section and keep source-side omission counts.
    dropped: dict[str, set[int]] = {section: set() for section, _, _ in specs}

    def discard_rows(rows: list[tuple[int, int, int, str]]) -> None:
        for _, neg_index, order, section in rows:
            if size() <= _CONTEXT_MAX_BYTES:
                break
            dropped[section].add(-neg_index)
            _, list_key, _ = specs[order]
            block = payload[section]
            block[list_key] = [
                row for i, row in enumerate(original_rows[section]) if i not in dropped[section]
            ]
            count = len(dropped[section])
            block[f"{list_key}_omitted_by_budget"] = initial_list_omissions[section] + count
            block["omitted_by_budget"] = initial_omissions[section] + count

    ordered = sorted(candidates)
    discard_rows([row for row in ordered if row[0] < 75])
    # Keep the observed zoning grid while there are lower-priority source details to slim.
    for section in ("weather_history", "crop_knowledge", "field_profile", "active_season"):
        if size() <= _CONTEXT_MAX_BYTES:
            break
        reduced = _context_slim_block(section, payload.get(section))
        if reduced != payload.get(section):
            payload[section] = reduced
            flag_trim()

    _drop_imagery_grids(imagery, size)
    if budget["trimmed"]:
        _compact_imagery_dates(imagery, histories, size)
    if size() > _CONTEXT_MAX_BYTES:
        payload["imagery_timeline"] = _context_slim_block("imagery_timeline", imagery)

    discard_rows([row for row in ordered if row[0] >= 75])

    if size() > _CONTEXT_MAX_BYTES and isinstance(payload["approved_soil_lab"], dict):
        lab = _context_slim_block("approved_soil_lab", payload["approved_soil_lab"])
        payload["approved_soil_lab"] = lab
        if size() > _CONTEXT_MAX_BYTES:
            _compact_soil_lab_results(lab, size)

    if budget["trimmed"] and payload["imagery_timeline"] is imagery:
        _compact_imagery_dates(imagery, histories, size)

    # New optional owner evidence can use only space left by the existing pack.
    if operation_windows:
        payload["operation_windows"] = redact_context(operation_windows)
        if size() > _CONTEXT_MAX_BYTES:
            payload["operation_windows"] = {
                "available": False,
                "reason": "operation_windows_omitted_by_budget",
                "warning_ar": "قُلّصت نوافذ العمليات لتلائم ميزانية سياق الحقل.",
            }
            if size() > _CONTEXT_MAX_BYTES:
                payload.pop("operation_windows")

    # Keep the projection intact or omit it. Trimming a set of factors
    # would invalidate its digest and could hide the limiting factor.
    if reclamation:
        payload["reclamation_evidence"] = reclamation
        if size() > _CONTEXT_MAX_BYTES:
            payload.pop("reclamation_evidence")

    # A noisy optional source must not evict the policy or make the whole pack unusable.
    if size() > _CONTEXT_MAX_BYTES and payload.get("field_facts"):
        payload["field_facts"] = {}
        flag_trim()

    # A huge policy envelope or uncompressible provenance must fail closed.
    # Never return an oversized pack with an apparently successful budget claim.
    if size() > _CONTEXT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="سياق الحقل أكبر من الحد الآمن بعد التقليل")
    return payload, budget, warnings


def _imagery_summary_ar(imagery: dict[str, Any]) -> str:
    unread = imagery.get("unread_indicators")
    if unread and imagery.get("total_dates") is None:
        return "الصور: تعذّرت قراءتها الآن، ولا يعني ذلك أن الحقل بلا صور."
    return (
        f"تواريخ التصوير الفريدة: {imagery.get('unique_scene_dates', 0)}؛ "
        f"سجلات المؤشرات: {imagery.get('total_dates', 0)}."
        + (f" وتعذّرت قراءة: {'، '.join(unread)}." if unread else "")
    )


def summarize_field_context_ar(pack: dict[str, Any]) -> str:
    field = pack.get("field_profile") or {}
    imagery = pack.get("imagery_timeline") or {}
    weather = pack.get("weather_history") or {}
    drawings = pack.get("drawing_context") or {}
    events = pack.get("operations_timeline") or {}
    name = field.get("name") or field.get("field_name") or pack.get("field_id")
    parts = [
        f"سياق الحقل {name}:",
        f"نطاق الذاكرة {pack.get('days')} يوم.",
        _imagery_summary_ar(imagery),
        f"أحداث timeline: {events.get('total', 0)}.",
        f"هندسات ومناطق محفوظة: {drawings.get('total', 0)}.",
    ]
    if weather.get("available"):
        s = weather.get("summary") or {}
        rain = s.get("total_precipitation_mm")
        et0 = s.get("total_et0_mm")
        rain_txt = f"{rain} مم" if rain is not None else "غير مكتمل"
        et0_txt = f"{et0} مم" if et0 is not None else "غير مكتمل"
        parts.append(f"طقس تاريخي: {s.get('days')} يوم، مطر تراكمي {rain_txt}، ET0 {et0_txt}.")
    else:
        parts.append("الطقس التاريخي غير متاح لهذا الحقل حالياً.")
    return " ".join(parts)


# ─── the outcomes block of the AI context pack (CL-01, CL-04), read from decision-service ───
# Bound the optional outcomes read on its own. decision_get_json defaults to 20 s and the advisor
# gives the whole field-state fetch 30 s, so a stalled outcome owner must not spend that budget.
_OUTCOMES_READ_TIMEOUT_S = 4.0


def _source_provenance(
    source: str,
    status: str,
    *,
    table: str | None = None,
    service: str | None = None,
    total: int | None = None,
    confidence: float | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    return {
        "source": source,
        "table": table,
        "service": service,
        "status": status,
        "total": total,
        "confidence": confidence,
        "generated_at": generated_at or datetime.now(UTC).isoformat(),
    }


_OUTCOME_SUMMARY_KEYS = (
    "sample_count",
    "unique_decisions",
    "evaluated_count",
    "success_count",
    "success_rate",
    "by_kind",
)


def _outcome_summary_well_formed(summary: dict[str, Any]) -> bool:
    """Validate the owner's count/rate contract; never repair or recompute the published summary."""
    for key in ("sample_count", "unique_decisions", "evaluated_count", "success_count"):
        value = summary.get(key)
        if type(value) is not int or value < 0:
            return False
    rate = summary.get("success_rate")
    if rate is not None and (
        isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1
    ):
        return False
    by_kind = summary.get("by_kind")
    if not (
        isinstance(by_kind, dict)
        and all(key in by_kind for key in ("success", "failure", "unknown"))
        and all(type(v) is int and v >= 0 for v in by_kind.values())
    ):
        return False
    success = by_kind["success"]
    evaluated = success + by_kind["failure"]
    resolved = evaluated + by_kind["unknown"]
    total = summary["sample_count"]
    # Raw rows may be duplicated across the owner's stores; the deduplicated
    # totals cannot exceed raw rows, nor can a nonempty store have no results.
    return (
        0 <= summary["unique_decisions"] <= resolved <= total
        and (resolved == 0) == (total == 0)
        and summary["success_count"] == success
        and summary["evaluated_count"] == evaluated
        and rate == (round(success / evaluated, 3) if evaluated else None)
    )


async def _optional_outcomes(field_id: str, tenant_id: str) -> tuple[dict[str, Any], str | None]:
    """Close the loop: what happened after this field's past recommendations (CL-01).

    Read through decision-service's /v1/outcomes/reconciled, the same owner path the season
    projection uses (routers/seasons.py); the platform reads no outcome table and recomputes no
    rate. The payload must be bound to this tenant and field, or it is not used. Absence is said
    as absence: an unreachable owner or an owner without a store is ``available: False`` with the
    reason, never an empty success.
    """
    from api.decision_service_client import decision_get_json

    unavailable = {
        "available": False,
        "total": 0,
        "source_authority": "decision-service",
        "causal_claim_permitted": False,
        "learning_auto_adjust_permitted": False,
    }
    try:
        payload = await asyncio.wait_for(
            decision_get_json(
                "/v1/outcomes/reconciled",
                tenant_id=tenant_id,
                params={"field_id": field_id},
                timeout_s=_OUTCOMES_READ_TIMEOUT_S,
            ),
            timeout=_OUTCOMES_READ_TIMEOUT_S,
        )
    except TimeoutError:
        return {**unavailable, "unavailable_reason": "outcome_owner_timeout"}, (
            "انتهت مهلة جلب نتائج التوصيات السابقة من سجلّ القرار"
        )
    except Exception as exc:  # noqa: BLE001 — the owner is optional for the pack
        reason = getattr(exc, "detail", None) or type(exc).__name__
        return {**unavailable, "unavailable_reason": "outcome_owner_unreachable"}, (
            f"تعذّر جلب نتائج التوصيات السابقة: {reason}"
        )
    if not (
        isinstance(payload, dict)
        and str(payload.get("tenant_id")) == tenant_id
        and str(payload.get("field_id")) == field_id
        and isinstance(payload.get("outcome_reconciliation"), dict)
    ):
        return {**unavailable, "unavailable_reason": "outcome_payload_not_bound"}, (
            "نتائج التوصيات السابقة غير مرتبطة بهذا الحقل والمستأجر؛ لم تُستخدم"
        )
    recon = payload["outcome_reconciliation"]
    if recon.get("source") != "store":
        return {**unavailable, "unavailable_reason": "outcome_store_unavailable"}, None
    summary = {k: recon.get(k) for k in _OUTCOME_SUMMARY_KEYS}
    if (
        recon.get("enabled") is not True
        or any(key not in recon for key in _OUTCOME_SUMMARY_KEYS)
        or not _outcome_summary_well_formed(summary)
    ):
        return {**unavailable, "unavailable_reason": "outcome_payload_malformed"}, (
            "نتائج التوصيات السابقة وصلت بصيغة غير صالحة؛ لم تُستخدم"
        )
    total = int(summary["sample_count"] or 0)
    # CL-04: a fingerprint of the outcome set the answer rests on: field_id, the six summary keys
    # and by_source (tenant_id is bound above, not hashed). Two sets that share a count differ.
    canonical = json.dumps(
        {"field_id": field_id, "summary": summary, "by_source": recon.get("by_source")},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return {
        **unavailable,
        "available": True,
        "summary": summary,
        "total": total,
        "evidence_fingerprint": hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16],
        "provenance": [
            _source_provenance(
                "reconciled_outcomes", "available", service="decision-service", total=total
            )
        ],
    }, None


async def read_workspace_overview(conn, field_id: str, timeline_limit: int):
    """Read only the workspace overview, separately from optional measurement details."""
    field = await conn.fetchrow(
        "SELECT field_id, name, crop, area_ha, soil_type, elevation_m, slope_pct, "
        "aspect, water_ec, irrigation_type FROM fields WHERE field_id = $1",
        field_id,
    )
    if field is None:
        raise HTTPException(status_code=404, detail="الحقل غير موجود ضمن هذا المستأجِر")
    rows = await conn.fetch(
        """SELECT event_type, occurred_at FROM events
           WHERE entity_type = 'field' AND entity_id = $1
           ORDER BY occurred_at DESC LIMIT $2""",
        field_id,
        max(1, min(timeline_limit, 500)),
    )
    events = [
        {
            "event_type": r["event_type"],
            "occurred_at": r["occurred_at"].isoformat() if r["occurred_at"] else "",
        }
        for r in rows
    ]
    return field, events


async def field_integrations(conn, user, field, season=None, device=None):
    """Describe the links available for this field without granting any new permissions."""
    from core.authorization import Permission
    from fastapi.responses import JSONResponse

    from api.farm_scope import (
        GIS_PERMISSIONS,
        allowed_on_server_farm,
        gis_allowed,
        visible_workspace_farm,
    )
    from shared.agronomy.agronomic_settings import enabled_links

    tenant = str(user.tenant_id)
    farm = await visible_workspace_farm(conn, user, field)
    links = await enabled_links(conn, tenant, field)
    links["salinity"] &= os.getenv("SAHOOL_WATER_QUALITY_PROJECTIONS") == "1"
    links["leases"] = bool(
        links["leases"]
        and device
        and allowed_on_server_farm(user, Permission.DEVICE_MANAGE, farm)
        and await conn.fetchval(
            "SELECT 1 FROM iot_devices WHERE tenant_id=$1::uuid AND field_id=$2 AND device_id=$3 "
            "AND status NOT IN ('retired','disabled','revoked')",
            tenant,
            field,
            device,
        )
    )
    for link in GIS_PERMISSIONS:
        links[link] &= gis_allowed(user, farm, link)
    links["graph"] &= allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, farm)
    can_confirm = links["manual"] and allowed_on_server_farm(
        user, Permission.IRRIGATION_MANAGE, farm
    )
    memory = None
    if links["stress"] and season:
        from api.crop_stress_memory_service import reviewed_memory

        try:
            async with conn.transaction():
                memory = await reviewed_memory(conn, tenant, field, season)
        except (OSError, ValueError, AttributeError, TypeError):
            memory = None
    return JSONResponse(
        {
            "tenant_id": tenant,
            "field_id": field,
            "farm_id": farm,
            "season_id": season,
            "device_id": device,
            "links": links,
            "memory": memory,
            "can_confirm_manual": can_confirm,
        },
        headers={"Cache-Control": "private, no-store"},
    )
