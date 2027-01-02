"""api/field_readiness.py — مؤشّر جاهزيّة بيانات الحقل (Field Data Readiness Index).

الغرض:
   درجة **واحدة مُفسَّرة** لكلّ حقل تجيب: «كم نثق بذكاء هذا الحقل الآن؟» — تُجمَّع من
   إشارات **موجودة أصلاً** في الحالة القانونيّة (لا حساب جديد، لا اختلاق): النضارة
   (أعمار NDVI/تربة/طقس) · الثقة الزمنيّة (`confidence_level`) · حالة المعايرة
   (`remote_sensing.calibration_status`، C5) · تغطية الإشارات (أيّ الكتل الكنسيّة حاضرة).

لماذا (مُلاءمة اليمن + صدق):
   مزارع الجوف بهاتف وإنترنت ضعيف يحتاج أن يعرف **صراحةً** ما يحدّ ثقة توصيته وما يرفعها
   («صورة أحدث»/«تحليل تربة»). فهذا المؤشّر يجعل صدق المنصّة (النقص المُعلَن) **مرئيّاً
   وقابلاً للفعل** بدل أن يبقى مبثوثاً. offline-first + explainable-first حرفيّاً.

صدق صريح — ما هذا وما ليس هو:
   - **تجميع لا قرار:** معلوماتيّ بحت، **لا يغيّر** `validity`/`execution_mode`.
   - **الأوزان مُعلَنة لا معايَرة:** اختِيرت بالحكم الهندسيّ — موسوم `calibrated=False`.
   - **بُعد غير قابل للتقييم (إشارته غائبة) ⇒ يُستبعَد وتُعاد تسوية الأوزان** (لا نُعاقِب
     على ما لا نقيس). كلّ الأبعاد غائبة ⇒ `level="insufficient"`.
   - دالّة **نقيّة** تقرأ `state` فقط (لا I/O)، fail-safe: مدخل غير صالح ⇒ None.

وتلي المؤشّرَ في الملفّ نفسه قراءاتُ الحقل التي تُبنى عليها التوصية: مصادرُها وسجلُّها اليدويّ
واختيارُها وحساباتُها (ADR-0065). هذه الأقسام تقرأ القاعدة؛ والنقاءُ أعلاه وصفُ المؤشّر وحده.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import validate_observations
from core.authorization import Permission, has_permission
from core.canonical_field_state import DecisionScope, DecisionScopeMismatch, _digest
from core.data_quality import CONTEXT_ONLY, FieldObservations, field_observations
from core.engines import fao56
from core.engines.pesticide import evaluate_harvest_phi
from core.irrigation_water_analysis import classify_ec
from core.season_phenology import resolve_crop_id
from core.sensor_intake import (
    DERIVED_CODES,
    MEASUREMENT_CODES,
    WORKSPACE_CODES,
    derive_c7,
    derive_m3,
    load_matrix,
    measurement_catalog,
    normalize_values,
    validate_reading,
)
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from api.agronomic_state_consumers import (
    consume_nutrient_ledger,
    consume_phenology_state,
    consume_salinity_state,
)
from api.field_aggregate_ports import measurements
from api.field_context import recorded_sprays
from api.idempotency import read_optional, short_lock_waits
from api.irrigation_runtime_orchestrator import _current_salinity_proof
from api.lab_store import approved_soil_percentages, latest_approved_soil_analyte
from api.persisted_canonical_repositories import decode_jsonb
from api.platform_runtime import _db_unavailable, tenant_connection
from api.recommendations_hub import read_field_inputs
from api.soil_telemetry import UNIT_VWC_PCT, pick_latest_soil_moisture
from api.water_ledger_compute import irrigation_mm_from_volume
from api.weather_advice import _refuse_point_outside_field
from api.weather_automation import _CELL_LOCATION_BASIS, WEATHER_TTL_SECONDS, WeatherAutomation
from shared.owner_calls import owner_db
from shared.soil_texture import usda_texture_class

# أوزان الأبعاد (مُعلَنة، غير معايَرة ميدانيّاً) — تُعاد تسويتها على الأبعاد المتاحة فقط.
_WEIGHTS = {"freshness": 0.35, "confidence": 0.30, "coverage": 0.20, "calibration": 0.15}

# عتبات النضارة (يوم/ساعة) — مُعلَنة (دورة Sentinel-2 ~5 أيّام؛ تربة موسميّة؛ طقس يوميّ).
_NDVI_FRESH_D, _NDVI_STALE_D = 5.0, 21.0
_SOIL_FRESH_D, _SOIL_STALE_D = 90.0, 365.0
_WX_FRESH_H, _WX_STALE_H = 24.0, 120.0

_CONFIDENCE_SCORE = {"high": 1.0, "medium": 0.7, "low": 0.45, "very_low": 0.2}
# المعايرة: calibrated=كامل؛ insufficient=نقص مُعلَن (ليس فشلاً) ⇒ 0.5 (صدق C5).
_CALIBRATION_SCORE = {"calibrated": 1.0, "insufficient_field_calibration": 0.5}

_LEVELS = (
    (80.0, "excellent"),
    (60.0, "good"),
    (40.0, "fair"),
    (20.0, "poor"),
)


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ramp(age, fresh, stale):
    """1.0 إن ≤ fresh، 0.0 إن ≥ stale، خطّيّ بينهما. None ⇒ None (غير مُقيَّم)."""
    a = _num(age)
    if a is None:
        return None
    if a <= fresh:
        return 1.0
    if a >= stale:
        return 0.0
    return round(1.0 - (a - fresh) / (stale - fresh), 3)


def _mean(vals):
    xs = [v for v in vals if v is not None]
    return sum(xs) / len(xs) if xs else None


def compute_field_readiness(state: dict | None) -> dict | None:
    """يحسب كتلة جاهزيّة بيانات الحقل من إشارات الحالة القائمة. None عند مدخل غير صالح.

    يقرأ من ``state``: ``confidence_level`` · ``inputs`` (أعمار) · ``remote_sensing``
    (available/calibration_status) · حضور الكتل (agronomic/water/boundary). لا I/O.
    """
    if not isinstance(state, dict):
        return None

    inputs = state.get("inputs") if isinstance(state.get("inputs"), dict) else {}
    rs = state.get("remote_sensing") if isinstance(state.get("remote_sensing"), dict) else {}

    # ── 1. النضارة (متوسّط الأبعاد المتاحة) ──
    ndvi_age = _num(inputs.get("ndvi_age_days"))
    soil_age = _num(inputs.get("soil_age_days"))
    wx_age = _num(inputs.get("weather_age_hours"))
    fresh_ndvi = _ramp(ndvi_age, _NDVI_FRESH_D, _NDVI_STALE_D)
    fresh_soil = _ramp(soil_age, _SOIL_FRESH_D, _SOIL_STALE_D)
    fresh_wx = _ramp(wx_age, _WX_FRESH_H, _WX_STALE_H)
    freshness = _mean([fresh_ndvi, fresh_soil, fresh_wx])

    # ── 2. الثقة الزمنيّة (من confidence_level القائم) ──
    conf_level = state.get("confidence_level") or inputs.get("confidence_level")
    confidence = _CONFIDENCE_SCORE.get(conf_level) if isinstance(conf_level, str) else None

    # ── 3. المعايرة (C5: calibration_status) ──
    calib_status = rs.get("calibration_status") if isinstance(rs, dict) else None
    calibration = _CALIBRATION_SCORE.get(calib_status) if isinstance(calib_status, str) else None

    # ── 4. تغطية الإشارات الكنسيّة (حاضرة/متوقَّعة) ──
    signals = [
        bool(rs.get("available")),  # NDVI/استشعار
        isinstance(state.get("agronomic"), dict),  # النواة الزراعيّة
        isinstance(state.get("water"), dict),  # المياه الكنسيّة
        isinstance(state.get("boundary"), dict),  # ثقة الحدّ
    ]
    present = sum(1 for s in signals if s)
    coverage = round(present / len(signals), 3)

    dims = {
        "freshness": freshness,
        "confidence": confidence,
        "coverage": coverage,
        "calibration": calibration,
    }

    # ── الدرجة الكلّيّة: متوسّط موزون على الأبعاد المتاحة (إعادة تسوية الأوزان) ──
    avail = {k: v for k, v in dims.items() if v is not None}
    if avail:
        wsum = sum(_WEIGHTS[k] for k in avail)
        overall = round(100.0 * sum(_WEIGHTS[k] * v for k, v in avail.items()) / wsum, 1)
    else:
        overall = 0.0
    level = "insufficient"
    for threshold, name in _LEVELS:
        if overall >= threshold:
            level = name
            break

    return {
        "overall_score": overall,
        "level": level,
        "dimensions": {
            "freshness": {
                "score": freshness,
                "ndvi_age_days": ndvi_age,
                "soil_age_days": soil_age,
                "weather_age_hours": wx_age,
            },
            "confidence": {
                "score": confidence,
                "level": conf_level if isinstance(conf_level, str) else None,
            },
            "calibration": {"score": calibration, "status": calib_status},
            "coverage": {
                "score": coverage,
                "signals_present": present,
                "signals_expected": len(signals),
            },
        },
        "actionable_ar": _actionable(dims, ndvi_age, soil_age, wx_age, present, len(signals)),
        "calibrated": False,  # الأوزان/العتبات غير معايَرة ميدانيّاً (صدق)
        "source": "field_state.canonical",
    }


def _actionable(dims: dict, ndvi_age, soil_age, wx_age, present: int, expected: int) -> list[str]:
    """أهمّ ما يرفع الجاهزيّة (مُرتَّب بأدنى الأبعاد) — إرشاد عمليّ صادق للمزارع."""
    out: list[tuple[float, str]] = []
    f = dims.get("freshness")
    if f is not None and f < 0.6:
        if ndvi_age is None:
            out.append((f, "فعّل صور الأقمار للحقل (لا NDVI متاح)"))
        elif ndvi_age > _NDVI_STALE_D * 0.7:
            out.append((f, f"احصل على صورة قمر أحدث (NDVI عمره {ndvi_age:.0f} يوماً)"))
        if soil_age is None:
            out.append((f - 0.01, "أضِف تحليل تربة (غير متوفّر)"))
        elif soil_age > _SOIL_STALE_D * 0.7:
            out.append((f - 0.01, "حدِّث تحليل التربة (قديم)"))
        if wx_age is not None and wx_age > _WX_STALE_H * 0.7:
            out.append((f - 0.02, "حدِّث بيانات الطقس"))
    c = dims.get("confidence")
    if c is not None and c < 0.6:
        out.append((c, "بيانات رصد أوثق (غيوم/تغطية أعلى)"))
    cov = dims.get("coverage")
    if cov is not None and cov < 0.75:
        out.append((cov, "استكمل بيانات الحقل (محصول/تاريخ زراعة/حدّ)"))
    cal = dims.get("calibration")
    if cal is not None and cal < 0.6:
        out.append((cal + 0.5, "معايرة ميدانيّة لعتبات المحصول ترفع الدقّة"))
    if not out and present < expected:
        out.append((1.0, "استكمل مصادر بيانات الحقل لرفع الجاهزيّة"))
    out.sort(key=lambda t: t[0])
    return [msg for _, msg in out[:3]]


# ────────────────────────────────────────────────────────────────────────────
# Optional, local owner projections. Never treat a telemetry heartbeat as a measurement.
# ────────────────────────────────────────────────────────────────────────────

_STATION = {"C1", "C4", "C5"}
_WEATHER = {"C2": "humidity_pct", "C3": "wind_speed_ms", "C6": "cloud_cover_pct"}
_SOIL = {"soil_moisture": "S1", "soil_temperature": "S2"}
AUTOMATIC_CODES = frozenset(_STATION | set(_WEATHER) | set(_SOIL.values()))


def effective_mode(code, mode):
    # A manual-only channel never advertises an adapter, even on an older auto setting.
    if mode is None or mode == "auto":
        return "auto" if code in AUTOMATIC_CODES or code in DERIVED_CODES else "manual"
    return mode


async def optional_source(conn, name, limitations, reader, *args):
    """A rolling schema deployment can lack an extension. Do not swallow permission errors."""
    try:
        return await read_optional(conn, name, limitations, reader, *args)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) not in {"42P01", "42703"}:
            raise
        limitations.append(name + "_unavailable")
        return None


def checked(code, values, observed_at, now, ref, source):
    try:
        values = validate_reading(
            code, values, observed_at, now, ref, allow_derived=source == "derived"
        )
    except (ValueError, TypeError, ArithmeticError) as exc:
        return {"status": "stale" if str(exc) == "stale_reading" else "invalid"}
    return {
        "status": "available",
        "source": source,
        "values": values,
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "source_ref": ref,
    }


async def _daily_station(conn, inputs, now):
    # The daily row must be complete (closed UTC day), not a single instantaneous sample.
    # station_daily_v1 reports signed UTC daily MJ/m². Legacy station rows have no unit proof.
    # Stations can report disjoint subsets. Select per channel, keeping both
    # temperatures from one report and one station. Do not sum co-located gauges.
    rows = await conn.fetch(
        """SELECT DISTINCT ON (ch.code) ch.code, w.id, w.obs_date, w.tmin_c, w.tmax_c,
                  w.rainfall_mm, w.solar_rad_mj
             FROM weather_observations w
             JOIN iot_devices d ON d.tenant_id=w.tenant_id AND d.field_id=w.field_id
                   AND d.type='weather_station' AND d.device_id=w.station_id
             CROSS JOIN LATERAL (VALUES
                 ('C1', w.tmin_c IS NOT NULL AND w.tmax_c IS NOT NULL),
                 ('C4', w.solar_rad_mj IS NOT NULL),
                 ('C5', w.rainfall_mm IS NOT NULL)) ch(code, present)
            WHERE w.tenant_id=$1::uuid AND w.field_id=$2 AND w.source IN ('station_daily_v1','station_daily_pm_v1')
              AND ch.present AND w.obs_date < $3::date AND w.created_at <= $4
              AND d.created_at <= (w.obs_date::timestamp AT TIME ZONE 'UTC')
              AND w.created_at >= ((w.obs_date+1)::timestamp AT TIME ZONE 'UTC')
            ORDER BY ch.code, w.obs_date DESC, w.created_at DESC, w.id DESC""",
        inputs.scope.tenant_id,
        inputs.scope.field_id,
        now.astimezone(UTC).date(),
        now,
    )
    out = {}
    for row in rows:
        code = row["code"]
        at = datetime.combine(row["obs_date"] + timedelta(days=1), time.min, UTC)
        ref = f"weather_observations:{row['id']}"
        if code == "C1":
            values = {"min": float(row["tmin_c"]), "max": float(row["tmax_c"])}
        else:
            values = {"value": float(row["rainfall_mm" if code == "C5" else "solar_rad_mj"])}
        out[code] = checked(code, values, at, now, ref, "auto")
    return out


async def _weather(conn, inputs, now):
    if inputs.lat is None or inputs.lon is None:
        return {}
    row = await conn.fetchrow(
        """SELECT c.data_json, c.fetched_at
             FROM weather_automation_locations l
             JOIN weather_automation_cache c USING (location_key)
            WHERE l.field_id=$1 AND l.location_key=$2
              AND (l.registered_at IS NULL OR c.fetched_at>=l.registered_at)
              AND c.fetched_at <= $3 LIMIT 1""",
        inputs.scope.field_id,
        WeatherAutomation._key_str(inputs.lat, inputs.lon),
        now,
    )
    if not row:
        return {}
    invalid = {code: {"status": "invalid"} for code in _WEATHER}
    try:
        data = decode_jsonb(row["data_json"], {})
        if (
            not isinstance(data, dict)
            or data.get("source") != "weather-service"
            or data.get("location_basis") != _CELL_LOCATION_BASIS
            or data.get("quality_status") != "validated"
            or not isinstance(data.get("canonical_state_id"), str)
            or not data["canonical_state_id"].strip()
            or data.get("limitations")
            or not isinstance(data.get("missing_fields", []), list)
        ):
            return invalid
        at = datetime.fromisoformat(data["observed_at"])
        if at.utcoffset() is None or at > now:
            return invalid
        if (now - min(at, row["fetched_at"])).total_seconds() > WEATHER_TTL_SECONDS:
            return {code: {"status": "stale"} for code in _WEATHER}
    except (ValueError, TypeError, KeyError, OverflowError):
        return invalid
    ref = "weather:" + _digest(data["canonical_state_id"])
    return {
        code: checked(code, {"value": data[key]}, at, now, ref, "auto")
        for code, key in _WEATHER.items()
        if data.get(key) is not None and key not in data.get("missing_fields", [])
    }


async def _moisture_profile(conn, scope, now, bands):
    """Relate declared S1 depth bands to this season's latest verified root profile.

    Overlap is descriptive. No aggregation of overlapping bands, implied rooting
    depth, conversion to available water or operational eligibility is inferred.
    """
    profile = await conn.fetchrow(
        """SELECT root_zone_profile_id, root_depth_m, quality_status, generated_at
             FROM canonical_root_zone_profiles
            WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
              AND generated_at <= $4 AND effective_at <= $4
            ORDER BY generated_at DESC, root_zone_profile_id DESC LIMIT 1""",
        scope.tenant_id,
        scope.field_id,
        scope.season_id,
        now,
    )
    root = (
        _num(profile["root_depth_m"])
        if profile and profile["quality_status"] == "verified"
        else None
    )
    depth = round(root * 100, 6) if root and root > 0 and math.isfinite(root * 100) else None
    for band in bands:
        top, bottom = band["depth_from_cm"], band["depth_to_cm"]
        band["root_overlap_cm"] = (
            round(max(0, min(depth, bottom) - top), 6) if depth is not None else None
        )
    return {
        "root_zone_profile_id": profile["root_zone_profile_id"] if depth else None,
        "profile_generated_at": profile["generated_at"].isoformat() if depth else None,
        "root_depth_cm": depth,
        "unit": "%VWC",
        "bands": sorted(bands, key=lambda band: (band["depth_from_cm"], band["depth_to_cm"])),
    }


async def _soil(conn, inputs, now):
    rows = await conn.fetch(
        """WITH latest AS (
             SELECT DISTINCT ON (o.property,o.depth_from_cm,o.depth_to_cm)
                  o.property, o.observation_id, o.observed_at,
                  o.value_json, o.unit, o.source_id, o.calibration_id, o.quality_status,
                  o.depth_from_cm,o.depth_to_cm,
                  o.provenance->'depth_declared'='true'::jsonb AS depth_declared,
                  o.quality_flags='[]'::jsonb AS clean,
                  o.provenance->>'observed_at_source' AS timing,
                  o.provenance->>'ingest_path' AS ingest_path
             FROM soil_observations o
            WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.source_type='sensor' AND o.zone_id IS NULL
              AND o.property IN ('soil_temperature','soil_moisture') AND o.received_at<=$3
              AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions s
                 WHERE s.tenant_id=o.tenant_id AND s.superseded_observation_id=o.observation_id)
            ORDER BY o.property,o.depth_from_cm,o.depth_to_cm,o.observed_at DESC,o.observation_id DESC
        ), ranked AS (
            SELECT *,row_number() OVER (PARTITION BY property ORDER BY observed_at DESC,observation_id DESC) AS place
              FROM latest
        ) SELECT * FROM ranked
           WHERE place=1 OR (property='soil_moisture' AND place<=64)
           ORDER BY property,place""",
        inputs.scope.tenant_id,
        inputs.scope.field_id,
        now,
    )
    out, bands = {}, []
    for row in rows:
        code = _SOIL[row["property"]]
        out.setdefault(code, {"status": "invalid"})
        if (
            row["quality_status"] != "accepted"
            or not row["clean"]
            or not all(
                str(row[k] or "").strip() for k in ("source_id", "calibration_id", "observation_id")
            )
            or row["ingest_path"] == "platform.devices.telemetry"
            or row["timing"] == "server_receipt"
        ):
            continue
        try:
            value = decode_jsonb(row["value_json"], None)
            if type(value) not in (float, int):
                continue
            if code == "S1":
                reading = pick_latest_soil_moisture(
                    [
                        {
                            "value": value,
                            "recorded_at": row["observed_at"],
                            "unit": row["unit"],
                            "device_id": row["source_id"],
                        }
                    ]
                )
                if not reading or reading.unit_kind != UNIT_VWC_PCT:
                    continue
                value = reading.value_pct
            elif row["unit"] not in ("degC", "°C"):
                continue
            item = checked(
                code,
                {"value": value},
                row["observed_at"],
                now,
                "soil:" + _digest(str(row["observation_id"])),
                "auto",
            )
            # Preserve the latest scalar and its quality gate for existing consumers.
            if row["place"] == 1:
                out[code] = item
            if code == "S1" and row["depth_declared"] and item["status"] == "available":
                bands.append(
                    {
                        "depth_from_cm": float(row["depth_from_cm"]),
                        "depth_to_cm": float(row["depth_to_cm"]),
                        "value": item["values"]["value"],
                        "observed_at": item["observed_at"],
                        "source_ref": item["source_ref"],
                    }
                )
        except (ValueError, TypeError, ArithmeticError):
            continue
    if bands:
        out["S1"]["depth_profile"] = await _moisture_profile(conn, inputs.scope, now, bands)
    return out


async def automatic_readings(conn, inputs, now, requested, limitations):
    result = {}
    for codes, reader, source in (
        (_STATION, _daily_station, "station"),
        (set(_WEATHER), _weather, "weather_cell"),
        (set(_SOIL.values()), _soil, "soil_probes"),
    ):
        wanted = codes.intersection(requested)
        if not wanted:
            continue
        rows = await optional_source(conn, source, limitations, reader, inputs, now)
        if rows is None:
            result.update({code: {"status": "unavailable"} for code in wanted})
        else:
            result.update({k: v for k, v in rows.items() if k in wanted})
    return result


# ────────────────────────────────────────────────────────────────────────────
# Field measurement settings and independent manual review under the platform tenant lease.
#
# Only raw manual readings enter this journal. Automatic adapters and derived values are
# selected by field_facts below. A review is never a decision approval or a lab certificate.
# ────────────────────────────────────────────────────────────────────────────


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    field_id: str = Field(min_length=1, max_length=128)
    season_id: str = Field(min_length=1, max_length=128)
    scope_digest: str = Field(pattern="^[a-f0-9]{64}$")
    code: str = Field(min_length=2, max_length=5)

    @field_validator("code")
    @classmethod
    def supported(cls, code):
        if code not in WORKSPACE_CODES:
            raise ValueError("unknown_measurement")
        return code


class ConfigureMeasurement(_Command):
    action: Literal["configure"]
    mode: Literal["auto", "manual", "disabled"]


class SubmitMeasurement(_Command):
    action: Literal["submit"]
    values: dict[str, Any] = Field(min_length=1, max_length=16)
    observed_at: AwareDatetime
    evidence_ref: str = Field(min_length=1, max_length=160)


class ReviewMeasurement(_Command):
    action: Literal["review"]
    reading_id: UUID
    decision: Literal["approved", "rejected"]
    review_note: str = Field(min_length=3, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")


class MeasurementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    measurement: Annotated[
        ConfigureMeasurement | SubmitMeasurement | ReviewMeasurement,
        Field(discriminator="action"),
    ]


async def _journal(conn, scope):
    if not scope.season_id:
        return {}
    rows = await measurements.journal(
        conn,
        scope.tenant_id,
        scope.field_id,
        scope.season_id,
        scope.farm_id,
        scope.material_digest,
    )
    stored = {}
    for row in rows:
        code = row["code"]
        entry = stored.setdefault(
            code,
            {
                "mode": effective_mode(code, row["mode"]),
                "revision": row["revision"],
                "approved": None,
                "pending": None,
                "latest": None,
            },
        )
        if not row["request_id"]:
            continue
        values = row["components"]
        reading = {
            "tenant_id": scope.tenant_id,
            "field_id": scope.field_id,
            "farm_id": scope.farm_id,
            "season_id": scope.season_id,
            "id": str(row["request_id"]),
            "status": row["decision"] or "pending",
            "values": json.loads(values) if isinstance(values, str) else values,
            "observed_at": row["observed_at"],
            "evidence_ref": row["evidence_ref"],
            "submitted_by": row["actor_id"],
            "reviewed_by": row["reviewed_by"],
            "review_note": row["review_note"],
        }
        if row["latest"] == 1:
            entry["latest"] = reading
        if row["best"] == 1 and reading["status"] in ("approved", "pending"):
            entry[reading["status"]] = reading
        if row["price"]:
            entry.setdefault("approved_history", []).append(reading)
    return stored


async def load_measurements(conn, scope: DecisionScope, limitations=None):
    """Require complete settings on writes. Give each advisory source its own timeout."""
    if limitations is None:
        return await _journal(conn, scope)
    return await optional_source(conn, "measurement_settings", limitations, _journal, scope)


def _scope_digest(user, scope, stored):
    return _digest(
        {
            "actor": str(user.user_id),
            "scope": asdict(scope),
            "revisions": {k: v["revision"] for k, v in stored.items()},
        }
    )


def _specialty(code):
    if code == "I9":
        return "water_quality"
    if code in {"I6", "I8", "P2"}:
        return {"I6": "energy", "I8": "water_quality", "P2": "pesticides"}[code]
    return {"S": "soil", "I": "irrigation", "E": "energy", "R": "geospatial_lab_review"}.get(
        code[0]
    )


async def _reviewable_codes(conn, user):
    from api.routers.rbac import load_specialties, specialty_enforcement_requested

    codes = WORKSPACE_CODES - DERIVED_CODES
    if not specialty_enforcement_requested():
        return sorted(codes)
    held = await load_specialties(conn, user) or set()
    return sorted(code for code in codes if not _specialty(code) or _specialty(code) in held)


async def read_measurement_workspace(field_id: str, user):

    if not has_permission(user, Permission.OBSERVATION_VIEW):
        raise HTTPException(403, "measurement_access_denied")
    try:
        async with tenant_connection(user) as conn:
            inputs = await read_field_inputs(conn, user, field_id)
            scope = inputs.scope
            stored = await load_measurements(conn, scope)
            facts = await measurement_status(conn, inputs, stored)
            can_submit = bool(
                scope.season_id and has_permission(user, Permission.OBSERVATION_RECORD)
            )
            can_review = can_submit and has_permission(user, Permission.INSPECTION_REVIEW)
            setup = can_submit and has_permission(user, Permission.SETTINGS_MANAGE)
            return {
                "field_id": field_id,
                "tenant_id": scope.tenant_id,
                "actor_id": str(user.user_id),
                "season_id": scope.season_id,
                "scope_digest": _scope_digest(user, scope, stored),
                "can_submit": can_submit,
                "can_review": can_review,
                "can_configure": setup,
                "reviewable_codes": await _reviewable_codes(conn, user) if can_review else [],
                "catalog": measurement_catalog(workspace=True),
                "facts": facts,
                "stored": {
                    code: {
                        k: v for k, v in item.items() if k not in ("approved_history", "revision")
                    }
                    for code, item in stored.items()
                },
            }
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("قراءة القياسات الزراعية", exc) from exc


def _validated(code, values, observed_at, now, evidence_ref):
    try:
        return validate_reading(code, values, observed_at, now, evidence_ref)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "invalid_or_stale_measurement") from exc


def _prepare(req, entry, actor, now):
    if isinstance(req, ConfigureMeasurement):
        if req.code in DERIVED_CODES and req.mode == "manual":
            raise HTTPException(422, "measurement_is_derived")
        if req.mode != effective_mode(req.code, req.mode):
            raise HTTPException(422, "measurement_automatic_unsupported")
        return {"mode": req.mode}
    if req.code in DERIVED_CODES:
        raise HTTPException(422, "measurement_is_derived")
    pending = entry.get("pending")
    if isinstance(req, SubmitMeasurement):
        if entry.get("mode") == "disabled":
            raise HTTPException(409, "measurement_disabled")
        if pending:
            raise HTTPException(409, "measurement_review_pending")
        values = _validated(req.code, req.values, req.observed_at, now, req.evidence_ref)
        return {
            "components": json.dumps(values, allow_nan=False),
            "observed_at": req.observed_at.astimezone(UTC),
            "evidence_ref": req.evidence_ref,
        }
    if not pending or pending["id"] != str(req.reading_id):
        raise HTTPException(409, "measurement_not_pending")
    if pending["submitted_by"].strip().casefold() == actor.strip().casefold():
        raise HTTPException(403, "measurement_independent_reviewer_required")
    if req.decision == "approved":
        _validated(
            req.code, pending["values"], pending["observed_at"], now, pending["evidence_ref"]
        )
    return {"reading_id": req.reading_id, "decision": req.decision, "review_note": req.review_note}


async def _authorize(conn, user, req):
    from api.routers.rbac import require_current_specialty

    permission = {
        "submit": Permission.OBSERVATION_RECORD,
        "configure": Permission.SETTINGS_MANAGE,
        "review": Permission.INSPECTION_REVIEW,
    }[req.action]
    if not has_permission(user, permission) or not has_permission(
        user, Permission.OBSERVATION_RECORD
    ):
        raise HTTPException(403, "measurement_access_denied")
    inputs = await read_field_inputs(conn, user, req.field_id, permission=permission)
    if inputs.scope.season_id != req.season_id:
        raise HTTPException(409, "measurement_season_changed")
    if req.action == "review" and (specialty := _specialty(req.code)):
        await require_current_specialty(conn, user, specialty)
    return inputs.scope


async def record_measurement(conn, user, req):
    """Serialize writers per field, recheck authority even on a retry, and append exactly once."""
    tenant, actor = str(user.tenant_id), str(user.user_id)
    receipt = {"action": req.action, "code": req.code, "request_id": str(req.request_id)}
    try:
        digest = _digest({"actor": actor, "command": req.model_dump(mode="json")})
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "invalid_measurement_payload") from exc
    async with short_lock_waits(conn):
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
            f"measurements:{tenant}:{req.field_id}",
        )
        await owner_db(conn).execute(
            "SELECT 1 FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
            tenant,
            req.field_id,
        )
        await conn.execute(
            "SELECT 1 FROM seasons WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active' FOR SHARE",
            tenant,
            req.field_id,
        )
        scope = await _authorize(conn, user, req)
        previous = await measurements.earlier_request(conn, tenant, req.request_id)
        if previous:
            if (
                previous["request_digest"] != digest
                or previous["material_digest"] != scope.material_digest
            ):
                raise HTTPException(409, "measurement_request_conflict")
            return receipt
        stored = await load_measurements(conn, scope)
        if req.scope_digest != _scope_digest(user, scope, stored):
            raise HTTPException(409, "measurement_scope_changed")
        data = _prepare(
            req, stored.get(req.code, {}), actor, await conn.fetchval("SELECT clock_timestamp()")
        )
        if req.code == "FK1" and (req.action == "submit" or data.get("decision") == "approved"):
            point = req.values if req.action == "submit" else stored[req.code]["pending"]["values"]
            await _refuse_point_outside_field(conn, user, req.field_id, point["lat"], point["lon"])
        saved = await measurements.append(
            conn,
            tenant,
            req.request_id,
            digest,
            actor,
            scope.farm_id,
            scope.field_id,
            scope.season_id,
            scope.material_digest,
            req.code,
            req.action,
            data.get("mode"),
            data.get("components"),
            data.get("observed_at"),
            data.get("evidence_ref"),
            data.get("reading_id"),
            data.get("decision"),
            data.get("review_note"),
        )
        if saved is None:
            raise HTTPException(409, "measurement_request_conflict")
        if await _authorize(conn, user, req) != scope:
            raise HTTPException(409, "measurement_scope_changed")
    return receipt


# ────────────────────────────────────────────────────────────────────────────
# Select a scoped measurement once for the workspace and every evidence consumer.
# ────────────────────────────────────────────────────────────────────────────


def _approved(scope, code, row, now):
    if not row:
        return {"status": "missing"}
    scope.check(row)
    if any(
        row.get(key) != getattr(scope, key)
        for key in ("tenant_id", "field_id", "season_id", "farm_id")
    ):
        raise DecisionScopeMismatch("decision_scope_mismatch")
    if (
        not scope.season_id
        or row.get("status") != "approved"
        or not row.get("id")
        or not row.get("submitted_by")
        or not row.get("reviewed_by")
        or str(row["submitted_by"]).strip().casefold() == str(row["reviewed_by"]).strip().casefold()
    ):
        return {"status": "invalid"}
    fact = checked(
        code, row.get("values"), row.get("observed_at"), now, row.get("evidence_ref"), "manual"
    )
    if fact["status"] == "available":
        # The evidence reference is entered by a person. Only the event ID leaves the reader.
        fact["source_ref"] = "measurement:" + str(row["id"])
    return fact


def _derived(scope, code, facts, stored, now):
    parent = facts["C1" if code == "C7" else "M1"]
    if parent["status"] != "available":
        return {"status": "missing" if parent["status"] == "disabled" else parent["status"]}
    at = datetime.fromisoformat(parent["observed_at"])
    refs = [parent["source_ref"]]
    if code == "C7":
        values = derive_c7(parent["values"])
    else:
        # Project only prices comparable with the latest approved offer. Do not
        # combine currencies, mass bases, multiple quotes from a day or seasons.
        prices = {at.date(): parent}
        for row in stored.get("M1", {}).get("approved_history", ()):
            price = _approved(scope, "M1", row, now)
            if price["status"] != "available" or any(
                price["values"][key] != parent["values"][key] for key in ("currency", "basis")
            ):
                continue
            day = datetime.fromisoformat(price["observed_at"]).date()
            if day not in prices or prices[day]["observed_at"] < price["observed_at"]:
                prices[day] = price
        if len(prices) < 2:
            return {"status": "missing"}
        ordered = [prices[d] for d in sorted(prices)]
        refs = [p["source_ref"] for p in ordered]
        try:
            values = derive_m3([p["values"] for p in ordered])
        except (ValueError, ArithmeticError):
            return {"status": "invalid"}
    return checked(code, values, at, now, code + ":" + _digest(refs), "derived")


def _status(mode, supported, automatic, selected):
    return {
        "source": None,
        "values": None,
        "source_ref": None,
        "observed_at": None,
        "mode": mode,
        "automatic_supported": supported,
        "automatic_status": ("disabled" if mode != "auto" else automatic["status"])
        if supported
        else "unsupported",
        **selected,
    }


def select_measurements(scope, stored, automatic, now):
    facts = {}
    for code in sorted(WORKSPACE_CODES - DERIVED_CODES):
        entry = stored.get(code, {})
        mode = effective_mode(code, entry.get("mode"))
        instrument = automatic.get(code, {"status": "missing"})
        if mode == "disabled":
            selected = {"status": "disabled"}
        elif mode == "auto" and instrument["status"] == "available":
            selected = instrument
        elif mode in ("auto", "manual"):
            selected = _approved(scope, code, entry.get("approved"), now)
            if mode == "auto" and selected["status"] == "missing":
                selected = instrument
        else:
            selected = {"status": "invalid"}
        facts[code] = _status(mode, code in AUTOMATIC_CODES, instrument, selected)
    for code in sorted(DERIVED_CODES):
        mode = stored.get(code, {}).get("mode", "auto")
        computed = (
            _derived(scope, code, facts, stored, now) if mode == "auto" else {"status": "disabled"}
        )
        facts[code] = _status(mode, True, computed, computed)
    return facts


async def measurement_status(conn, inputs, stored, *, now=None, limitations=None):
    now = now or datetime.now(UTC)
    wanted = {
        code for code in AUTOMATIC_CODES if stored.get(code, {}).get("mode", "auto") == "auto"
    }
    readings = await automatic_readings(
        conn, inputs, now, wanted, limitations if limitations is not None else []
    )
    return select_measurements(inputs.scope, stored, readings, now)


async def read_measurements(conn, inputs, now, limitations):

    stored = await load_measurements(conn, inputs.scope, limitations)
    if stored is None:
        # A timeout reading operator settings must never bypass a disabled channel.
        return {code: {"status": "unavailable"} for code in MEASUREMENT_CODES}
    workspace = await measurement_status(conn, inputs, stored, now=now, limitations=limitations)
    return {code: row for code, row in workspace.items() if code in MEASUREMENT_CODES}


def field_facts(inputs, observed, readings, *, soil, water, sprays, stage):
    """Bounded projection. Only owner-validated facts contribute to the common fingerprint."""
    scope = inputs.scope
    metadata = {row["id"]: row for row in load_matrix()}
    facts = {}
    for code, _ref in observed.evidence:
        values = {}
        at = None
        source = "owner"
        if code in MEASUREMENT_CODES:
            item = readings[code]
            values, at, source = item["values"], item["observed_at"], item["source"]
        elif code in ("O1", "O2", "O5"):
            values = {
                "value": {
                    "O1": inputs.cultivar,
                    "O2": str(inputs.sowing_date),
                    "O5": inputs.area_ha,
                }[code]
            }
        elif code == "P1":
            values, at = {"stage": stage.observed_stage}, stage.as_of.isoformat()
        elif code in ("S3", "S4", "S7", "S8"):
            keys = {
                "S3": ["ec_dsm"],
                "S4": ["ph"],
                "S7": ["organic_matter_pct"],
                "S8": ["sand_pct", "silt_pct", "clay_pct"],
            }[code]
            values = {k: soil[k]["value"] for k in keys}
            at = str(soil[keys[0]]["sampled_on"])
        elif code in ("I3", "I4"):
            key = "water_ec_ds_m" if code == "I3" else "certified_lab_ph"
            values = {
                "sources": [
                    {"value": s[key], "sampled_at": s.get("sampled_at")}
                    for s in water["source_verdicts"]
                ]
            }
        elif code == "L3":
            values = {"phi_days": [s.phi_days for s in sprays]}
        facts[code] = {
            "source": source,
            "values": values,
            "observed_at": at,
            "unit": "stage" if code == "P1" else metadata[code]["unit"],
        }
        if code == "S1" and readings[code].get("depth_profile"):
            facts[code]["depth_profile"] = readings[code]["depth_profile"]
    statuses = {code: r["status"] for code, r in readings.items() if r["status"] != "available"}
    digest = _digest(
        {
            "schema": "field_facts.v1",
            "tenant": scope.tenant_id,
            "field": scope.field_id,
            "season": scope.season_id,
            "material": scope.material_digest,
            "evidence": observed.evidence,
            "facts": facts,
            "statuses": statuses,
            "modes": {k: v.get("mode") for k, v in readings.items()},
        }
    )
    return {
        "schema": "field_facts.v1",
        "facts_id": digest,
        "field_id": scope.field_id,
        "season_id": scope.season_id,
        "observed": facts,
        "context_only": list(observed.context_only),
        "withheld": {k: v for k, v in statuses.items() if v != "missing"},
    }


# Only unambiguous names with the same unit and time basis are interchangeable.
# For example, "soil_moisture" could mean plant-available water or volumetric content.
_INDICATOR_FIELDS = {
    "humidity_pct": ("C2", "value"),
    "wind_speed_ms": ("C3", "value"),
    "cloud_cover_pct": ("C6", "value"),
    "leaf_wetness_pct": ("C8", "value"),
    "soil_moisture_vwc_pct": ("S1", "value"),
    "soil_temperature_c": ("S2", "value"),
    "soil_ec_dsm": ("S3", "ec_dsm"),
    "soil_ph": ("S4", "ph"),
    "organic_matter_pct": ("S7", "organic_matter_pct"),
    "area_ha": ("O5", "value"),
}


def comparison_indicators(indicators, facts):
    """Keep comparison features numeric. Client values never replace registered facts."""
    observed = facts["observed"]
    known = {key.casefold(): key for key in (*observed, *facts["missing"], *facts["context_only"])}
    result = {}
    for name, supplied in indicators.items():
        folded = name.strip().casefold()
        code, key = _INDICATOR_FIELDS.get(folded, (known.get(folded), "value"))
        if code is None:
            result[name] = supplied
            continue
        value = observed.get(code, {}).get("values", {}).get(key)
        if type(value) in (int, float):
            result[name] = value
    return result


# ────────────────────────────────────────────────────────────────────────────
# Read-only calculations from the same selected facts as the recommendations.
#
# No output enriches the decision inputs, dispatches an action or books water.
# A missing prerequisite belongs only to the calculation that consumes it.
# ────────────────────────────────────────────────────────────────────────────

_LABELS = {
    "water_ec": "ملوحة مياه الري وفق FAO-29",
    "water_ph": "نطاق حموضة مياه الري وفق FAO-29",
    "pressure_head": "ارتفاع عمود الماء المكافئ للضغط",
    "sample_balance": "ميزان كتلة عيّنة الحصاد",
    "soil_water_capacity": "السعة المائية التقديرية حسب قوام التربة",
    "irrigation_depth": "عمق الري المكافئ لعملية واحدة",
}


def _analysis(engine, status, inputs, note, outputs=(), *, missing=()):
    return {
        "engine": engine,
        "label_ar": _LABELS[engine],
        "status": status,
        "inputs": list(inputs),
        "missing": list(missing),
        "note_ar": note,
        "outputs": list(outputs),
    }


def _output(key, label_ar, value, unit):
    return {"key": key, "label_ar": label_ar, "value": value, "unit": unit}


def _measurement(observed, code, unit):
    fact = observed.get(code)
    if not fact or fact.get("unit") != unit or fact.get("source") not in {"manual", "auto"}:
        return None
    try:
        return normalize_values(code, fact["values"])["value"]
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None


def _owner(observed, code, unit):
    fact = observed.get(code, {})
    if fact.get("source") == "owner" and fact.get("unit") == unit:
        return fact.get("values") or {}
    return {}


def _soil_capacity(observed):
    soil = _owner(observed, "S8", "%")
    codes = ["S8"]
    fractions = [soil.get(k) for k in ("clay_pct", "sand_pct", "silt_pct")]
    if (
        not all(type(v) in (int, float) and 0 <= v <= 100 for v in fractions)
        or abs(sum(fractions) - 100) > 1
    ):
        return _analysis(
            "soil_water_capacity",
            "invalid" if "S8" in observed else "missing",
            codes,
            "يلزم تحليل معتمد لنسب الطين والرمل والغرين في العينة نفسها.",
            missing=codes,
        )
    texture = usda_texture_class(*fractions)
    outputs = [_output("texture", "قوام التربة", texture["label_ar"], "USDA")]
    key = fao56.canonical_texture(texture["key"])
    if not key:
        return _analysis(
            "soil_water_capacity",
            "unavailable",
            codes,
            "لا تتوافر قيم جدولية لهذا القوام. يلزم قياس السعة الحقلية ونقطة الذبول.",
            outputs,
        )
    fc, wp = fao56.theta_fc_wp_for_texture(key)
    per_m, _ = fao56.taw_mm_per_m_for_texture(key)
    outputs.extend(
        [
            _output("fc_pct", "السعة الحقلية", round(fc * 100, 2), "%VWC"),
            _output("wp_pct", "نقطة الذبول", round(wp * 100, 2), "%VWC"),
            _output("capacity_per_m", "الماء المتاح لكل متر", round(per_m, 2), "mm/m"),
        ]
    )
    note = "تقديرات من جدول FAO-56 رقم 19 تحتاج معايرة محلية."
    depth_cm = _measurement(observed, "S9", "cm")
    if depth_cm is not None:
        codes.append("S9")
        capacity = fao56.taw_from_root_depth(depth_cm / 100, key)
        outputs.append(
            _output("profile_capacity_mm", "سعة عمق التربة الفعّال", round(capacity, 2), "mm")
        )
        note += " تفترض سعة المقطع تجانس القوام، وقد لا تصل الجذور لكامل العمق."
    vwc = _measurement(observed, "S1", "%VWC")
    if vwc is not None:
        codes.append("S1")
        outputs.append(
            _output(
                "vwc_minus_fc",
                "فرق رطوبة النقطة عن السعة الجدولية",
                round(vwc - fc * 100, 2),
                "نقطة مئوية",
            )
        )
        note += " مقارنة نقطة الرصد لا تقيس عجز منطقة الجذور."
    return _analysis("soil_water_capacity", "available", codes, note, outputs)


def _irrigation(observed):
    volume = _measurement(observed, "I1", "m3")
    area = _owner(observed, "O5", "ha").get("value")
    depth = irrigation_mm_from_volume(volume, area) if type(area) in (int, float) else None
    codes = ["I1", "O5"]
    if depth is None:
        return _analysis(
            "irrigation_depth",
            "missing",
            codes,
            "يلزم حجم عملية ري واحدة ومساحة الحقل.",
            missing=[c for c in codes if c not in observed],
        )
    return _analysis(
        "irrigation_depth",
        "available",
        codes,
        "حجم العملية موزّع على كامل الحقل قبل خصم الفواقد. لا يُضاف إلى دفتر المياه.",
        [_output("gross_depth_mm", "العمق المكافئ", round(depth, 3), "mm")],
    )


def _water_sources(observed, code):
    """FAO Irrigation and Drainage Paper 29 Rev.1 table 1, never a blend."""
    ec = code == "I3"
    unit = "dS/m" if ec else "-"
    sources = _owner(observed, code, unit).get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("no_water_samples")
    values = [s["value"] for s in sources]
    if not all(
        type(v) in (float, int) and math.isfinite(v) and v >= 0 and (ec or v <= 14) for v in values
    ):
        raise ValueError("invalid_water_sample")
    low, high = min(values), max(values)
    if ec:
        label = {"low": "منخفضة", "moderate": "طفيفة إلى متوسطة", "severe": "شديدة"}
        verdict = label[classify_ec(high)["class"]]
        note = "أشد قيود الملوحة بين المصادر المفحوصة حسب ECw فقط. لا يمثل ملوحة خليط أو نفاذية التربة أو صلاحية الري."
    else:
        verdict = "ضمن المجال المعتاد" if 6.5 <= low <= high <= 8.4 else "مراجعة مصدر خارج المجال"
        note = "المجال المعتاد 6.5 إلى 8.4. لا يُحسب متوسط pH للمصادر ولا يُقترح تعديل كيميائي."
    return _analysis(
        "water_ec" if ec else "water_ph",
        "available",
        [code],
        note,
        [
            _output("sources", "عدد المصادر", len(values), ""),
            _output("minimum", "أدنى قيمة", low, unit if ec else "pH"),
            _output("maximum", "أعلى قيمة", high, unit if ec else "pH"),
            _output("screening", "أشد القيود" if ec else "مراجعة المجال", verdict, ""),
        ],
    )


def _pressure(observed):
    pressure = _measurement(observed, "I2", "bar")
    if pressure is None:
        raise ValueError("pressure_missing")
    # h=p/(rho*g); one bar is 100000 Pa. Head at one location is not total dynamic head.
    head = pressure * 100 / 9.80665
    return _analysis(
        "pressure_head",
        "available",
        ["I2"],
        "ارتفاع مكافئ عند نقطة القياس بكثافة مرجعية 1000 كغ/م³ وتسارع 9.80665 م/ث². لا يحدد رفع المضخة الكلي أو كفاءتها.",
        [_output("pressure_head_m", "ارتفاع عمود الماء", round(head, 3), "m")],
    )


def _harvest(observed):
    fact = observed["G2"]
    if fact["unit"] != "kg" or fact["source"] != "manual":
        raise ValueError("sample_identity")
    sample = normalize_values("G2", fact["values"])
    moisture = sample["moisture_pct"]
    return _analysis(
        "sample_balance",
        "available",
        ["G2"],
        "يفترض ثبات الوزن بعد التجفيف وأن الفاقد ماء. لا تُدمج مساحة عيّنة أخرى أو تُعمّم النتيجة على الحقل.",
        [
            _output("lost_kg", "فاقد التجفيف", round(sample["wet_kg"] - sample["dry_kg"], 6), "kg"),
            _output("water_pct", "الرطوبة على أساس رطب", round(moisture, 3), "%"),
            _output("dry_pct", "نسبة المادة الجافة", round(100 - moisture, 3), "%"),
        ],
    )


def _evaluate(engine, codes, calculate):
    # Only data errors in a pure calculation are local. Never mask a scope
    # mismatch or catch an authorization / transaction failure from an owner.
    try:
        result = calculate()
        if any(
            type(o["value"]) is float and not math.isfinite(o["value"]) for o in result["outputs"]
        ):
            raise ValueError("nonfinite_output")
        return result
    except DecisionScopeMismatch:
        raise
    except (ArithmeticError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        return _analysis(
            engine, "invalid", codes, "تعذّر التحقق من وحدة المدخلات أو قيمها. راجع سجل القياس."
        )


def scientific_assessment(inputs, facts):
    if facts["field_id"] != inputs.scope.field_id or facts["season_id"] != inputs.scope.season_id:
        raise DecisionScopeMismatch("decision_scope_mismatch")
    observed = facts["observed"]
    enabled = inputs.enabled_ids

    def permits(name):
        return enabled is None or name in enabled

    branches = [
        ("irrigation", "soil_water_capacity", ["S8"], lambda: _soil_capacity(observed)),
        ("irrigation", "irrigation_depth", ["I1", "O5"], lambda: _irrigation(observed)),
    ]
    # Supplemental results use only the named fact. No cross-sample joins.
    for policy, engine, code, calculate in (
        ("irrigation", "pressure_head", "I2", lambda: _pressure(observed)),
        ("salinity_caution", "water_ec", "I3", lambda: _water_sources(observed, "I3")),
        ("irrigation", "water_ph", "I4", lambda: _water_sources(observed, "I4")),
        ("yield", "sample_balance", "G2", lambda: _harvest(observed)),
    ):
        if code in observed:
            branches.append((policy, engine, [code], calculate))
    analyses = [
        _evaluate(engine, codes, calculate)
        if permits(policy)
        else _analysis(engine, "disabled", [], "المحرك المختص معطّل في الإعدادات.")
        for policy, engine, codes, calculate in branches
    ]
    return {
        "schema": "measurement_science.v1",
        "facts_id": facts["facts_id"],
        "decision_authority": "none",
        "calibrated": False,
        "analyses": analyses,
    }


# ────────────────────────────────────────────────────────────────────────────
# One evidence reader for both recommendation POSTs, always on the caller's RLS lease.
# ────────────────────────────────────────────────────────────────────────────


def crop_key(value):
    return resolve_crop_id(value) or value.strip().casefold()


async def read_evidence(conn, inputs, stored, crop, now: datetime, *, indicators, district_id):
    try:
        return await _read_evidence(
            conn, inputs, stored, crop, now, indicators=indicators, district_id=district_id
        )
    except DecisionScopeMismatch as exc:
        raise HTTPException(409, "field_context_changed") from exc


def evidence_status(context, validation):
    """Common public projection. Keep owner record identifiers in provenance."""
    return {
        "unavailable": context["limitations"],
        "missing": validation.get("missing_supported", []),
        "unsupported": context["unsupported_observables"],
        "blocking": validation.get("blocking_observables", []),
        "stage_source": context["stage_source"],
        "field_facts": context["field_facts"],
        "scientific_assessment": context["scientific_assessment"],
    }


async def _read_evidence(conn, inputs, stored, crop, now, *, indicators, district_id):
    scope = inputs.scope
    if stored["season_id"] != scope.season_id:
        raise HTTPException(409, "field_context_changed")
    if scope.season_id and inputs.crop and crop_key(crop) != crop_key(inputs.crop):
        raise HTTPException(422, "crop_mismatch")
    limitations = list(stored.get("limitations", ()))
    candidates = []
    for key, consume in (
        ("phenology", consume_phenology_state),
        ("salinity", consume_salinity_state),
        ("nutrients", consume_nutrient_ledger),
    ):
        state = stored.get(key)
        if state is None:
            continue
        scope.check(
            {name: getattr(state, name, None) for name in ("field_id", "season_id", "tenant_id")}
        )
        options = {"now": now, "crop_id": crop} if key == "nutrients" else {}
        candidates.append(asdict(consume(state, **options)))

    soil = {}
    for analyte in ("ec_dsm", "ph"):
        soil[analyte] = await read_optional(
            conn,
            analyte,
            limitations,
            latest_approved_soil_analyte,
            field_id=scope.field_id,
            tenant_id=scope.tenant_id,
            analyte=analyte,
            include_legacy=False,
        )
    percentages = await read_optional(
        conn,
        "soil_percentages",
        limitations,
        approved_soil_percentages,
        field_id=scope.field_id,
        tenant_id=scope.tenant_id,
        now=now,
    )
    soil.update(percentages or {})
    water = await read_optional(
        conn,
        "water_quality",
        limitations,
        _current_salinity_proof,
        field_id=scope.field_id,
        now=now,
        raise_on_read_error=True,
        include_lab_ph=True,
    )
    today = now.astimezone(UTC).date()
    sprays = (
        await read_optional(conn, "sprays", limitations, recorded_sprays, scope.field_id, today)
        or []
    )
    phi = evaluate_harvest_phi(today, sprays)
    phi_refs = ()
    if (
        phi.allowed
        and not phi.limitations
        and all(s.phi_days is not None and s.activity_id for s in sprays)
    ):
        phi_refs = tuple(str(s.activity_id) for s in sprays)
    stage = stored.get("phenology")
    stage_ref = stored.get("agronomist_stage_ref")
    if not (
        stage
        and stage.status == "observed"
        and stage.canonical_stage
        and stage.canonical_stage == stage.observed_stage
        and stage.sowing_date == inputs.sowing_date
        and stage_ref in stage.observation_ids
        and stage.as_of <= now
    ):
        stage_ref = None
    observed = field_observations(
        scope,
        as_of=today,
        cultivar=inputs.cultivar,
        sowing_date=inputs.sowing_date,
        area_ha=inputs.area_ha,
        soil=soil,
        water=water,
        phi_refs=phi_refs,
        agronomist_stage_ref=stage_ref,
    )
    readings = await read_measurements(conn, inputs, now, limitations)
    refs = dict(observed.evidence)
    refs.update({k: v["source_ref"] for k, v in readings.items() if v["status"] == "available"})
    contextual = tuple(sorted(CONTEXT_ONLY.intersection(refs)))
    for code in contextual:
        del refs[code]
    observed = FieldObservations(scope, tuple(sorted(refs.items())), contextual)
    validation = validate_observations.validate(observed)
    facts = field_facts(
        inputs, observed, readings, soil=soil, water=water, sprays=sprays, stage=stage
    )
    facts.update(
        missing=validation["missing_supported"], blocking=validation["blocking_observables"]
    )
    # No manual observation grants execution authority or replaces a lab or PHI gate.
    validation["facts_id"] = facts["facts_id"]
    validation["field_id"] = scope.field_id
    # Only the dedicated approved lab readers can supply laboratory evidence.
    if {"S3", "S4"} <= refs.keys():
        validation["lab_state"] = {"soil_ec": soil["ec_dsm"]["value"], "ph": soil["ph"]["value"]}
    compared = comparison_indicators(indicators, facts)
    context = {
        "limitations": limitations,
        "unsupported_observables": validation.get("unsupported_observables", []),
        "season_id": scope.season_id,
        "stage_source": stage.status if stage else None,
        "candidates": candidates,
        "source_state_digests": sorted(item["source_state_digest"] for item in candidates),
        "observations": dict(observed.evidence),
        "field_facts": facts,
        "scientific_assessment": scientific_assessment(inputs, facts),
        "field_material": scope.material_digest,
        "engine_policy": scope.policy_digest,
        "humidity_mode": readings["C2"].get("mode"),
        "comparison_indicators": {
            key: float(value) if value is not None else None for key, value in compared.items()
        },
    }
    # Equivalent POSTs can compare their eligibility evidence without dispatching
    # another recommendation. Keep the exact reading time on the distinct receipt.
    # This identifier is neither an idempotency key nor authority to act.
    context["eligibility_id"] = _digest(
        {
            "schema": "recommendation_eligibility.v1",
            "scope": asdict(scope),
            "day": today,
            "crop": crop,
            "district_id": district_id,
            "context": context,
            "validation": validation,
        }
    )
    context["snapshot_id"] = scope.snapshot_id(
        as_of_time=now.isoformat(),
        evidence_digests={"context": _digest(context)},
    )
    return validation, context


async def prepare_guarded_assessment(conn, user, req, api_req, state, *, now):
    """After owner I/O re-authorize field and bind its current season to the preview."""
    from core.authorization import Permission
    from core.irrigation_water_analysis import verified_water

    from api.irrigation_state_guard import water_ledger_row_freshness
    from api.persisted_canonical_repositories import load_agronomic_context
    from api.recommendations_hub import read_field_inputs

    assessment = verified_water(
        state, tenant_id=user.tenant_id, field_id=req.field_id, crop=req.crop, now=now
    )
    if (
        assessment is None
        or not water_ledger_row_freshness(state["water"].get("ledger_date"), now)["current"]
    ):
        return None
    inputs = await read_field_inputs(
        conn, user, req.field_id, permission=Permission.RECOMMENDATION_REQUEST
    )
    if (
        inputs.scope.season_id != assessment.season
        or (inputs.scope.farm_id and inputs.scope.farm_id != req.farm_id)
        or not inputs.crop
        or inputs.enabled_ids is not None
        and "irrigation" not in inputs.enabled_ids
    ):
        return None
    stored = await load_agronomic_context(conn, field_id=req.field_id)
    validation, context = await read_evidence(
        conn,
        inputs,
        stored,
        req.crop,
        now,
        indicators=api_req.payload["current_indicators"],
        district_id=req.district_id,
    )
    api_req.payload["validation"] = validation
    api_req.payload["growth_stage"] = confirmed_stage(context)
    api_req.payload["current_indicators"] = context["comparison_indicators"]
    return assessment


def confirmed_stage(context):
    return next(
        (
            c["payload"]["canonical_stage"]
            for c in context["candidates"]
            if c["source_domain"] == "phenology" and c["status"] == "ready"
        ),
        None,
    )


async def context_for_field(conn, inputs, *, now):
    """Read the exact same owner evidence for advisory and recommendation views."""
    from api.persisted_canonical_repositories import load_agronomic_context

    stored = await load_agronomic_context(conn, field_id=inputs.scope.field_id)
    _, context = await read_evidence(
        conn, inputs, stored, inputs.crop or "", now, indicators={}, district_id=None
    )
    return context


def apply_field_facts(ctx, context):
    """Only like-for-like units can replace an engine input. Do not treat VWC as PAW,
    a daily minimum as instantaneous temperature or one day's rain as three days.
    """
    facts = context["field_facts"]
    humidity = facts["observed"].get("C2")
    if humidity:
        ctx.humidity_pct = humidity["values"]["value"]
    elif context["humidity_mode"] != "auto":
        ctx.humidity_pct = None
    stage = confirmed_stage(context)
    if stage in {"initial", "development", "mid", "late"}:
        ctx.stage = stage
    return facts


async def advisor_field_facts(conn, user, field_id, active_season, warnings, weather, imagery):
    from api.recommendations_hub import read_field_inputs

    inputs = await read_field_inputs(conn, user, field_id)
    if inputs.scope.season_id != (active_season or {}).get("season_id"):
        warnings.append("تعذّر مطابقة موسم القياسات مع موسم المستشار.")
        return {}
    context = await context_for_field(conn, inputs, now=datetime.now(UTC))
    facts = context["field_facts"]
    if context["limitations"]:
        warnings.append("بعض مصادر القياسات غير متاحة، استُخدمت القراءات المؤهلة فقط.")
    # No raw field notes, user identifiers, coordinates, prices or receipts in model input.
    shown = {
        k: v
        for k, v in facts["observed"].items()
        if k not in {"O1", "FK1", "R8b", "M1", "M2", "M3"}
        and (weather or not k.startswith("C"))
        and (imagery or not k.startswith("R"))
    }
    return {**facts, "observed": shown}
