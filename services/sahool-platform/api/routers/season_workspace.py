"""Season workspace API — unified full-season user journey for one field.

This router composes the field, active season, readiness, recommendations, tasks,
activities, soil tests, and timeline into one read model for web/mobile clients.
It does not fabricate values: every unavailable source is returned in `gaps`.
"""

from __future__ import annotations

from datetime import date, datetime
from math import isfinite
from typing import Any

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.salinity_policy import is_current_salinity_date
from fastapi import APIRouter, Depends, HTTPException

from api.farm_recommendation_checks import farm_checks
from api.field_context import (
    _field_season_context,
    _historical_rain_3d_mm,
    _load_recommendation_policy,
)
from api.field_models import _FIELD_DETAIL_SELECT, _row_to_field_detail, field_quality_grade
from api.lab_store import (
    SOIL_LAB_CANONICAL_SOURCE,
    SOIL_LAB_LEGACY_SOURCE,
    latest_approved_soil_analysis,
    latest_approved_soil_analyte,
    legacy_soil_lab_test_rows,
    soil_ece_evidence,
)
from api.platform_runtime import (
    _TASK_COLS,
    _assert_field_in_tenant,
    _db_unavailable,
    _row_to_activity,
    _row_to_soil_test,
    _row_to_task,
    require_permission,
    tenant_connection,
)
from api.season_models import _SEASON_SELECT_COLS, _row_to_season
from api.weather_advice import complete_rain_total, irrigation_rain_window

router = APIRouter()


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "model_dump"):
        return _jsonable(value.model_dump())
    return value


def _truthy(v: Any) -> bool:
    return (
        v is not None
        and v is not False
        and str(v).strip() not in {"", "[]", "{}", "null", "None", "—"}
    )


def _number(value: Any, *, minimum: float = 0, maximum: float | None = None) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (ValueError, TypeError):
        return False
    return isfinite(number) and number >= minimum and (maximum is None or number <= maximum)


def _first_present(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _current_season(season: dict | None, today: date | None = None) -> bool:
    if not season or season.get("status") != "active":
        return False
    today = today or date.today()
    try:
        sowing = date.fromisoformat(str(season.get("sowing_date")))
        end = date.fromisoformat(str(season["season_end"])) if season.get("season_end") else None
    except (TypeError, ValueError):
        return False
    return sowing <= today and (end is None or today <= end)


def _latest_published_test(soil_tests: list[dict]) -> dict:
    for t in soil_tests:
        if t.get("status") == "published" and isinstance(t.get("result"), dict):
            return t
    return {}


def _latest_published_soil(soil_tests: list[dict]) -> dict | None:
    return _latest_published_test(soil_tests).get("result")


def _legacy_salinity_day(test: dict) -> date | None:
    """Use the archive's creation date only when the sampling date is absent."""
    sampled_on = test.get("sampled_on")
    try:
        if sampled_on is not None:
            return date.fromisoformat(str(sampled_on))
        created_at = test.get("created_at")
        if created_at is not None:
            return datetime.fromisoformat(str(created_at)).date()
    except ValueError:
        pass
    return None


_LEGACY_EC_KEYS = ("ec_ds_m", "ec", "soil_ec")


def _accepted_reading(reading: dict | None) -> bool:
    """A store reading readiness accepts: an approved v156 value, or a legacy value whose row
    is ``published`` (the legacy rule); an approved-not-published legacy row never counts."""
    if not reading:
        return False
    if reading.get("source") == SOIL_LAB_CANONICAL_SOURCE:
        return True
    return (
        reading.get("source") == SOIL_LAB_LEGACY_SOURCE
        and reading.get("legacy_status") == "published"
    )


def _accepted_soil(
    soil_tests: list[dict],
    ph: dict | None = None,
    ec: dict | None = None,
    ec_other_extract: dict | None = None,
) -> dict:
    """W1-03 readiness soil. Legacy rule unchanged: the newest *published* listed row. The
    canonical store adds the newest approved v156 pH and ECe per analyte, read with
    ``include_legacy=False`` (an approved-not-published legacy row was never accepted, so it
    must not hide an older approved v156 value), so a newer texture-only sample does not
    hide an older EC; a non-ECe EC never reaches ``ec``. The ECe evidence is read with
    ``legacy_published_only=True``: published legacy rows stay candidates, so a published
    legacy ECe newer than a v156 extract is the ECe here as it is in ``field_state``
    (#1507 review LOW). A legacy-sourced reading counts only when its row is published.
    An accepted reading overrides the legacy row per analyte, so a newest v156 EC that is
    not an ECe (``ec_other_extract``, ECe unknown) also removes the legacy row's EC when
    there is no accepted ECe. Listed EC needs a verifiable date within the salinity age limit.
    Nothing accepted ⇒ {}."""
    test = _latest_published_test(soil_tests)
    accepted = dict(test.get("result") or {})
    superseded = (ec_other_extract or {}).get("source") == SOIL_LAB_CANONICAL_SOURCE
    has_ece = _accepted_reading(ec)
    if not is_current_salinity_date(_legacy_salinity_day(test), date.today()) or (
        superseded and not has_ece
    ):
        for key in _LEGACY_EC_KEYS:
            accepted.pop(key, None)
    if _accepted_reading(ph):
        accepted["ph"] = ph["value"]
    if has_ece:
        accepted["ec_ds_m"] = ec["value"]
    return accepted


def _readiness(
    field: dict,
    season: dict | None,
    soil_tests: list[dict],
    state: dict | None,
    soil: dict | None = None,
) -> dict:
    """Score accepted data; operational readiness also requires canonical permission.

    ``soil`` is the accepted analysis (``_accepted_soil``); without it the legacy list is read."""
    checks: list[dict] = []

    def add(key: str, label_ar: str, ok: bool, required: bool = True, action_ar: str = "") -> None:
        checks.append(
            {
                "key": key,
                "label_ar": label_ar,
                "ok": bool(ok),
                "required": bool(required),
                "action_ar": action_ar,
            }
        )

    if soil is None:
        soil = _accepted_soil(soil_tests)
    add(
        "boundary",
        "حدود الحقل مرسومة",
        isinstance(field.get("geometry"), dict)
        and field["geometry"].get("type") in {"Polygon", "MultiPolygon"}
        and bool(field["geometry"].get("coordinates")),
        True,
        "ارسم حدود الحقل أو استورد GeoJSON/KML.",
    )
    add(
        "location",
        "مركز الحقل متوفر",
        _number(field.get("lat"), minimum=-90, maximum=90)
        and _number(field.get("lon"), minimum=-180, maximum=180),
        True,
        "أضف موقع الحقل لتفعيل الطقس والاستشعار.",
    )
    add(
        "crop",
        "المحصول محدد",
        _truthy(field.get("crop")) or bool((season or {}).get("crops")),
        True,
        "حدد المحصول الرئيسي.",
    )
    add(
        "season",
        "موسم نشط موجود",
        _current_season(season),
        True,
        "أنشئ الموسم الحالي مع تواريخ الزراعة والحصاد.",
    )
    add(
        "sowing_date",
        "تاريخ الزراعة",
        _current_season(season),
        True,
        "أدخل تاريخ الزراعة لحساب مرحلة النمو و Kc.",
    )
    add(
        "target_yield",
        "هدف الإنتاج",
        _number((season or {}).get("target_yield_kg_ha"))
        and float((season or {})["target_yield_kg_ha"]) > 0,
        False,
        "أدخل هدف الإنتاج للمقارنة أثناء الإغلاق.",
    )
    add(
        "soil_ph",
        "pH التربة",
        _number(_first_present(soil.get("ph"), soil.get("soil_ph")), maximum=14),
        False,
        "أضف نتيجة pH من المختبر.",
    )
    add(
        "soil_ec",
        "EC/ملوحة التربة",
        _number(_first_present(soil.get("ec_ds_m"), soil.get("ec"), soil.get("soil_ec"))),
        True,
        "أضف EC لأنها تحكم ملوحة القرار.",
    )
    add(
        "water_ec",
        "EC ماء الري",
        _number(_first_present(soil.get("water_ec_ds_m"), soil.get("water_ec"))),
        False,
        "أضف ملوحة ماء الري لتحسين الري والغسيل.",
    )
    add(
        "nutrients",
        "N/P/K",
        all(_number(_first_present(soil.get(f"{k}_ppm"), soil.get(k))) for k in ("n", "p", "k")),
        False,
        "أضف N/P/K لتحسين التسميد.",
    )
    add(
        "field_state",
        "الحالة الموحدة صالحة وتسمح بالتوصيات",
        field_quality_grade(state) == "READY",
        True,
        "أعد حساب حالة الحقل.",
    )

    total_weight = sum(2 if c["required"] else 1 for c in checks)
    ok_weight = sum((2 if c["required"] else 1) for c in checks if c["ok"])
    score = round((ok_weight / total_weight) * 100) if total_weight else 0
    missing = [c for c in checks if not c["ok"]]
    data_complete = all(c["ok"] for c in checks if c["required"] and c["key"] != "field_state")
    operational_ready = data_complete and field_quality_grade(state) == "READY"
    if score >= 85 and operational_ready:
        label = "البيانات المقبولة مكتملة — الحالة تسمح بالتوصيات"
        level = "ready"
    elif score >= 60:
        label = "بيانات متوفرة جزئياً — يلزم استكمال أو مراجعة"
        level = "partial"
    else:
        label = "بيانات ناقصة — يلزم استكمال ملف الحقل"
        level = "insufficient"
    return {
        "score": score,
        "level": level,
        "label_ar": label,
        "checks": checks,
        "missing": missing,
        "data_complete": data_complete,
        "operational_ready": operational_ready,
        "quality_grade": field_quality_grade(state),
    }


def _next_actions(readiness: dict, recommendations: dict | None, tasks: list[dict]) -> list[dict]:
    def priority(value: Any) -> int:
        # recommendations_hub publishes high/medium/low; tasks use integer ranks.
        if isinstance(value, str) and value in {"high", "medium", "low"}:
            return {"high": 1, "medium": 2, "low": 3}[value]
        if isinstance(value, bool):
            return 3
        try:
            return max(1, int(value))
        except (TypeError, ValueError, OverflowError):
            return 3

    actions: list[dict] = []
    for gap in readiness.get("missing", [])[:4]:
        actions.append(
            {
                "type": "data_gap",
                "priority": 1 if gap.get("required") else 3,
                "title_ar": gap.get("label_ar"),
                "action_ar": gap.get("action_ar"),
                "executable": False,
            }
        )
    for rec in (recommendations or {}).get("recommendations", [])[:5]:
        actions.append(
            {
                "type": "recommendation",
                "priority": priority(rec.get("priority", 3)),
                "title_ar": rec.get("title_ar") or rec.get("title") or rec.get("kind", "توصية"),
                "action_ar": rec.get("action_ar")
                or rec.get("rationale_ar")
                or rec.get("message_ar"),
                "requires_review": (recommendations or {}).get("requires_review", True),
                "executable": not (recommendations or {}).get("requires_review", True),
            }
        )
    for task in tasks[:5]:
        actions.append(
            {
                "type": "task",
                "priority": priority(task.get("priority", 3)),
                "title_ar": task.get("notes") or task.get("task_type") or "مهمة ميدانية",
                "action_ar": task.get("status"),
                "task_id": task.get("task_id"),
                "executable": True,
            }
        )
    return sorted(actions, key=lambda a: a["priority"])[:8]


@router.get("/api/v1/fields/{field_id}/season-workspace")
async def season_workspace(
    field_id: str,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """Unified read model for a complete season user journey.

    Returns one honest payload for the mobile/web "My Fields → Field Workspace" flow:
    field profile, active season, readiness score, canonical state, recommendations,
    tasks, activities, soil tests, timeline and next actions. External/weather-derived
    recommendations are best-effort and reported in `gaps` when unavailable.
    """
    from api.field_state_projection import recompute_field_state
    from api.recommendations_hub import RecommendationContext, build_recommendations
    from api.weather_service_client import current_reading, forecast_readings

    gaps: list[dict] = []
    recommendations: dict | None = None

    try:
        async with tenant_connection(user) as conn:
            await _assert_field_in_tenant(conn, field_id)
            field_row = await conn.fetchrow(
                f"SELECT {_FIELD_DETAIL_SELECT} FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid",
                field_id,
                str(user.tenant_id),
            )
            if field_row is None:
                raise HTTPException(status_code=404, detail="الحقل غير موجود ضمن هذا المستأجِر")
            field = _jsonable(_row_to_field_detail(field_row))

            season_row = await conn.fetchrow(
                f"SELECT {_SEASON_SELECT_COLS} FROM seasons WHERE field_id = $1 "
                "AND status = 'active' AND sowing_date <= CURRENT_DATE "
                "AND (season_end IS NULL OR season_end >= CURRENT_DATE) "
                "ORDER BY created_at DESC LIMIT 1",
                field_id,
            )
            season = _jsonable(_row_to_season(season_row)) if season_row else None

            activity_rows = await conn.fetch(
                "SELECT activity_id, field_id, season_id, activity_type, title_ar, details, "
                "scheduled_for, performed_on, status, created_at FROM activities "
                "WHERE field_id = $1 ORDER BY COALESCE(performed_on, scheduled_for, created_at) DESC LIMIT 50",
                field_id,
            )
            activities = [_jsonable(_row_to_activity(r)) for r in activity_rows]

            # W1-03: the accepted analysis comes from the canonical lab store (soil_lab_results,
            # legacy soil_lab_tests only as a labelled fallback); the legacy list stays a
            # read-only history.
            soil_analysis = await latest_approved_soil_analysis(conn, field_id=field_id)
            soil_ph = await latest_approved_soil_analyte(
                conn, field_id=field_id, analyte="ph", include_legacy=False
            )
            soil_ec = await soil_ece_evidence(conn, field_id=field_id, legacy_published_only=True)
            soil_rows = await legacy_soil_lab_test_rows(conn, field_id=field_id, limit=20)
            soil_tests = [_jsonable(_row_to_soil_test(r)) for r in soil_rows]

            task_rows = await conn.fetch(
                f"SELECT {_TASK_COLS} FROM field_tasks WHERE field_id = $1 "
                "AND status NOT IN ('done','completed','cancelled') "
                "ORDER BY priority ASC, recommended_date ASC NULLS LAST, created_at DESC LIMIT 20",
                field_id,
            )
            tasks = [_jsonable(_row_to_task(r, user)) for r in task_rows]

            try:
                async with conn.transaction():
                    state = _jsonable((await recompute_field_state(conn, field_id))["state"])
            except Exception as e:  # noqa: BLE001
                state = None
                gaps.append(
                    {
                        "source": "field_state",
                        "message_ar": f"تعذّر حساب الحالة الموحدة: {type(e).__name__}",
                    }
                )
            field["quality_grade"] = field_quality_grade(state)

            try:
                async with conn.transaction():
                    lat, lon, crop, stage, sowing_date = await _field_season_context(conn, field_id)
                    enabled_ids = await _load_recommendation_policy(conn)
            except Exception as e:  # noqa: BLE001
                lat = lon = None
                crop = field.get("crop") or ((season or {}).get("crops") or [None])[0]
                stage = None
                sowing_date = None
                enabled_ids = None
                gaps.append(
                    {
                        "source": "recommendation_context",
                        "message_ar": f"سياق التوصيات غير مكتمل: {type(e).__name__}",
                    }
                )

        readiness = _readiness(
            field,
            season,
            soil_tests,
            state,
            _accepted_soil(
                soil_tests,
                soil_ph,
                soil_ec["ece"] or soil_ec["unplaced_ece"],
                soil_ec["newer_other_extract"],
            ),
        )
        # Recommendations use live weather best-effort after releasing DB connection.
        try:
            ctx = RecommendationContext(
                field_id=field_id,
                crop=crop,
                stage=stage,
                today=date.today(),
                sowing_date=sowing_date,
            )
            ctx.apply_operational_truths(state or {})
            weather_available = False
            if lat is not None and lon is not None:
                forecast = await forecast_readings(lat, lon, days=3)
                current = await current_reading(lat, lon)
                today_fc = forecast[0] if forecast else None
                ctx.et0_mm = today_fc.et0_mm if today_fc and today_fc.et0_mm is not None else None
                # الغيابُ يمرّ `None` — والقواعدُ تصمت عليه بدل أن تُوصي على صفرٍ مُختلَق.
                # G8 + #1329: التعريفُ المشترك للريّ — مجموعُ اليوم توقّعٌ لا يُخصَم «أخيراً».
                ctx.rain_recent_mm, ctx.forecast_rain_mm, _ = irrigation_rain_window(
                    [f.precipitation_mm for f in forecast[:3]]
                )
                ctx.temp_c = current.temperature_c
                ctx.humidity_pct = current.humidity_pct
                _fc3, _ = complete_rain_total(
                    [f.precipitation_mm for f in forecast[:3]], expected_count=3
                )
                ctx.rain_mm_3d = await _historical_rain_3d_mm(lat, lon, _fc3)
                weather_available = True
            recs = [r.to_dict() for r in build_recommendations(ctx, enabled_ids=enabled_ids)]
            checks = await farm_checks(user, field_id, expected_farm=field.get("farm_id") or "")
            recommendations = {
                "field_id": field_id,
                "crop": crop,
                "stage": stage,
                "weather_available": weather_available,
                "field_state": {
                    "validity": (state or {}).get("validity"),
                    "execution_mode": (state or {}).get("execution_mode"),
                    "confidence_level": (state or {}).get("confidence_level"),
                    "reasons_ar": (state or {}).get("reasons_ar", []),
                },
                "farm_checks": checks,
                "requires_review": not readiness["operational_ready"],
                "recommendations": recs,
            }
            if checks["requires_review"]:
                recommendations["requires_review"] = True
        except Exception as e:  # noqa: BLE001
            gaps.append(
                {
                    "source": "recommendations",
                    "message_ar": f"تعذّر توليد التوصيات: {type(e).__name__}",
                }
            )

        timeline = {
            "events": [
                {
                    "timestamp": a.get("performed_on")
                    or a.get("scheduled_for")
                    or a.get("created_at"),
                    "category": "operation",
                    "event_type": a.get("activity_type"),
                    "summary_ar": a.get("title_ar") or a.get("activity_type"),
                    "payload": a,
                }
                for a in activities[:30]
            ],
            "source": "activities_snapshot",
        }
        return {
            "field_id": field_id,
            "field": field,
            "active_season": season,
            "readiness": readiness,
            "canonical_state": state,
            "recommendations": recommendations,
            "tasks": tasks,
            "activities": activities,
            "soil_tests": soil_tests,
            "soil_analysis": _jsonable(soil_analysis)
            if soil_analysis
            else {"available": False, "reason": "no_approved_soil_lab_result"},
            "timeline": timeline,
            "next_actions": _next_actions(readiness, recommendations, tasks),
            "gaps": gaps,
        }
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة مساحة عمل الموسم", e) from e
