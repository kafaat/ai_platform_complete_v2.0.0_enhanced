"""Field AI Context Pack — 2-year field memory for AI chat.

This router assembles a bounded, tenant-scoped context packet for the AI advisor.
It does not invent agronomic facts: every optional source reports whether it was
available, and partial failures are returned in `readiness.warnings` instead of
breaking the chat UI.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from core.ai_policy_envelope import build_ai_policy_envelope, load_tenant_ai_policy_row
from core.authorization import Permission
from core.crop_intelligence.knowledge_layer import compose_advisor_crop_reference
from core.field_completeness import _freshness_score
from core.field_completeness import _parse_dt as _parse_dt
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from api import field_context as context_reads
from api import freshness_store, lab_store
from api.field_context import _optional_outcomes, _source_provenance
from api.field_readiness import advisor_field_facts
from api.platform_runtime import UserSchema, require_permission, tenant_connection
from api.raster_service_client import (
    get_available_dates,
    get_indicator_grid,
    indicator_grid_from_payload,
    observed_indicator_product,
    zoning_grid_metadata,
)
from api.routers.field_workspace_weather import read_operation_windows
from api.soil_hydraulic_client import read_reclamation_context
from api.weather_service_client import summarize_weather_history

router = APIRouter(tags=["field-ai-context"])
# Bound this optional forecast independently of the context pack’s historical weather read.
_OPERATION_WINDOWS_TIMEOUT_S = 6.0


class FieldAiContextPack(BaseModel):
    field_id: str
    tenant_id: str
    days: int
    generated_at: str
    field_profile: dict[str, Any] = Field(default_factory=dict)
    active_season: dict[str, Any] | None = None
    last_verified_harvest: dict[str, Any] | None = None
    field_facts: dict[str, Any] = Field(default_factory=dict)
    crop_knowledge: dict[str, Any] = Field(default_factory=dict)
    imagery_timeline: dict[str, Any] = Field(default_factory=dict)
    weather_history: dict[str, Any] = Field(default_factory=dict)
    operation_windows: dict[str, Any] = Field(default_factory=dict)
    operations_timeline: dict[str, Any] = Field(default_factory=dict)
    drawing_context: dict[str, Any] = Field(default_factory=dict)
    alerts_context: dict[str, Any] = Field(default_factory=dict)
    recommendations_context: dict[str, Any] = Field(default_factory=dict)
    # CLOSED-LOOP: reconciled outcomes of this field's past decisions, read from decision-service
    # (the outcome authority). Historical evidence only: no causal claim, no automatic adjustment.
    outcomes_context: dict[str, Any] = Field(default_factory=dict)
    reclamation_evidence: dict[str, Any] | None = None
    ai_context_summary_ar: str
    readiness: dict[str, Any] = Field(default_factory=dict)
    # V52 — trusted, tenant-scoped AI policy envelope (platform is the policy authority).
    # The ai_agronomist consumer enforces this and refuses any request that lacks it.
    ai_policy_envelope: dict[str, Any] = Field(default_factory=dict)
    approved_soil_lab: dict[str, Any] = Field(default_factory=dict)  # G9: lab owner's approval


def _as_json(value: Any, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return fallback
    return value


def _normalise_row_dict(value: Any) -> dict[str, Any]:
    value = _as_json(value, value)
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in value.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _collect_positions(coords: Any, out: list[tuple[float, float]]) -> None:
    if not isinstance(coords, list):
        return
    if len(coords) >= 2 and all(isinstance(v, (int, float)) for v in coords[:2]):
        lon, lat = float(coords[0]), float(coords[1])
        if -180 <= lon <= 180 and -90 <= lat <= 90:
            out.append((lon, lat))
        return
    for child in coords:
        _collect_positions(child, out)


def _centroid_from_geojson(geometry: Any) -> dict[str, float] | None:
    geometry = _as_json(geometry, geometry)
    if not isinstance(geometry, dict):
        return None
    pts: list[tuple[float, float]] = []
    _collect_positions(geometry.get("coordinates"), pts)
    if not pts:
        return None
    lon = sum(p[0] for p in pts) / len(pts)
    lat = sum(p[1] for p in pts) / len(pts)
    return {"lat": round(lat, 6), "lon": round(lon, 6)}


def _budget_list(
    items: list[dict[str, Any]], *, max_items: int
) -> tuple[list[dict[str, Any]], int]:
    trimmed = items[: max(0, max_items)]
    return trimmed, max(0, len(items) - len(trimmed))


def _stored_total(rows: list) -> int:
    """How many the field has; the read itself stops at its limit."""
    return int(rows[0]["total"]) if rows else 0


async def _fetch_field_profile(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], dict[str, float] | None]:
    row = await conn.fetchrow(
        "SELECT to_jsonb(f.*) AS payload FROM fields f WHERE f.field_id = $1 AND f.tenant_id = $2::uuid LIMIT 1",
        field_id,
        tenant_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="الحقل غير موجود ضمن هذا المستأجِر")
    profile = _normalise_row_dict(row["payload"])
    centroid = _centroid_from_geojson(profile.get("geometry") or profile.get("geom"))
    return profile, centroid


async def _optional_active_season(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        row = await context_reads.read_ai_context_active_season(conn, field_id, tenant_id)
        return (_normalise_row_dict(row["payload"]) if row else None), None
    except Exception as exc:  # noqa: BLE001
        return None, context_reads.unread("الموسم النشط", field_id, exc)


async def _optional_events(
    conn, field_id: str, tenant_id: str, limit: int
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_events(
            conn, field_id, tenant_id, max(1, min(limit, context_reads.CONTEXT_MAX_ITEMS["events"]))
        )
        raw_events = [
            {
                "event_id": str(r["event_id"]),
                "event_type": r["event_type"],
                "occurred_at": r["occurred_at"].isoformat() if r["occurred_at"] else None,
                "actor_id": r["actor_id"],
                "payload": context_reads.redact_context(_as_json(r["payload"], {}) or {}),
            }
            for r in rows
        ]
        events, omitted = _budget_list(
            raw_events, max_items=context_reads.CONTEXT_MAX_ITEMS["events"]
        )
        return {
            "available": True,
            "events": events,
            "total": len(raw_events),
            "omitted_by_budget": omitted,
            "freshness_score": _freshness_score(events, ("occurred_at",)),
            "provenance": [
                _source_provenance("events", "available", table="events", total=len(raw_events))
            ],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "events": [],
            "total": 0,
        }, context_reads.unread("timeline الأحداث", field_id, exc)


async def _optional_drawings(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_drawings(conn, field_id, tenant_id)
        total = _stored_total(rows)
        raw_features = [
            {
                "id": r["feature_id"],
                "kind": r["kind"],
                "workflow": r["workflow"],
                "properties": context_reads.redact_context(_as_json(r["properties"], {}) or {}),
                "measurements": context_reads.redact_context(_as_json(r["measurements"], {}) or {}),
                "validation": context_reads.redact_context(_as_json(r["validation"], {}) or {}),
                "version": r["version"],
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
            for r in rows
        ]
        features, omitted = _budget_list(
            raw_features, max_items=context_reads.CONTEXT_MAX_ITEMS["drawings"]
        )
        by_kind: dict[str, int] = {}
        for item in features:
            by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
        return {
            "available": True,
            "features": features,
            "counts_by_kind": by_kind,
            "total": total,
            "omitted_by_budget": omitted + total - len(rows),
            "freshness_score": _freshness_score(features, ("updated_at",)),
            "provenance": [
                _source_provenance(
                    "drawing_features",
                    "available",
                    table="drawing_features",
                    total=total,
                )
            ],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "features": [],
            "counts_by_kind": {},
            "total": 0,
        }, context_reads.unread("هندسات الرسم", field_id, exc)


async def _optional_alerts(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_alerts(conn, field_id, tenant_id)
        total = _stored_total(rows)
        raw_alerts = [context_reads.redact_context(_normalise_row_dict(r["payload"])) for r in rows]
        alerts, omitted = _budget_list(
            raw_alerts, max_items=context_reads.CONTEXT_MAX_ITEMS["alerts"]
        )
        return {
            "available": True,
            "items": alerts,
            "total": total,
            "omitted_by_budget": omitted + total - len(rows),
            # The rows read are the most severe, not the newest: the query names the newest.
            "freshness_score": _freshness_score([dict(r) for r in rows[:1]], ("newest_at",)),
            "provenance": [_source_provenance("alerts", "available", table="alerts", total=total)],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "items": [],
            "total": 0,
        }, context_reads.unread("التنبيهات", field_id, exc)


async def _optional_recommendations(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_recommendations(conn, field_id, tenant_id)
        total = _stored_total(rows)
        raw_recommendations = [
            context_reads.redact_context(_normalise_row_dict(r["payload"])) for r in rows
        ]
        recommendations, omitted = _budget_list(
            raw_recommendations, max_items=context_reads.CONTEXT_MAX_ITEMS["recommendations"]
        )
        return {
            "available": True,
            "items": recommendations,
            "total": total,
            "omitted_by_budget": omitted + total - len(rows),
            "freshness_score": _freshness_score(
                recommendations, ("created_at", "updated_at", "issued_at")
            ),
            "provenance": [
                _source_provenance(
                    "recommendations",
                    "available",
                    table="recommendations",
                    total=total,
                )
            ],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "items": [],
            "total": 0,
        }, context_reads.unread("التوصيات", field_id, exc)


async def _optional_index_grid(field_id: str, tenant_id: str, index: str, acquisition: str):
    """Read one bounded field grid with the raster service's own quality verdict."""
    try:
        payload = await get_indicator_grid(
            field_id, tenant_id=tenant_id, index=index, date=acquisition, grid=16, timeout_s=6.0
        )
        if not observed_indicator_product(payload, field_id=field_id, index=index):
            return None, None, f"{index}_grid: ineligible_raster_product"
        grid, quality = indicator_grid_from_payload(payload)
        if grid is None or not quality:
            return None, None, f"{index}_grid: missing_observed_grid"
        if acquisition != "latest" and quality.get("acquisition_date") != acquisition:
            return None, None, f"{index}_grid: acquisition_mismatch"
        return grid, quality, None
    except Exception as exc:  # noqa: BLE001 — a raster outage never breaks the pack
        # raster's 424 is one code for a field without an image and for an image it cannot read.
        if getattr(exc, "status_code", None) == 424:
            return None, None, f"{index}_grid: no_image_or_unread"
        return None, None, f"{index}_grid: unread ({type(exc).__name__})"


async def _optional_ndvi_grid(field_id: str, tenant_id: str):
    return await _optional_index_grid(field_id, tenant_id, "ndvi", "latest")


def _acquired_on(item: Any) -> date | None:
    """The day an image row names, or nothing where it names no day."""
    value = item.get("date") if isinstance(item, dict) else item
    if not isinstance(value, str):
        return None
    if len(value) != 10 and value[10:11] != "T":  # fromisoformat takes any character there
        return None
    try:
        day = datetime.fromisoformat(value).date()
    except ValueError:
        return None
    return day if day.isoformat() == value[:10] else None


def _no_scene_in_window(imagery: dict[str, Any]) -> bool | None:
    """``None``: no day was found, but not every index was read."""
    if imagery.get("total_dates"):
        return False
    return None if imagery.get("unread_indicators") else True


async def _optional_imagery_timeline(
    field_id: str, tenant_id: str, days: int
) -> tuple[dict[str, Any], str | None]:
    until = date.today()
    since = until - timedelta(days=days)
    indicators = ["truecolor", "ndvi", "ndmi", "ndre", "msavi", "reci"]
    per_indicator: dict[str, Any] = {}
    warnings: list[str] = []
    unread: list[str] = []
    ndvi_grid: list[list[float]] | None = None
    ndvi_grid_quality: dict[str, Any] | None = None

    async def read_dates(indicator: str):
        try:
            payload = await get_available_dates(
                field_id, tenant_id=tenant_id, index=indicator, limit=240
            )
            dates = payload.get("dates") if isinstance(payload, dict) else payload
            if not isinstance(dates, list):
                dates = []
            filtered = []
            refused = 0
            for item in dates:
                acquired = _acquired_on(item)
                if acquired is None or acquired > until:
                    refused += 1
                elif acquired >= since:
                    if isinstance(item, dict):
                        # For the map's button, and as large as the rest of the row: in a pack of
                        # limited size they would push out other days and the weather.
                        item = {
                            k: v
                            for k, v in item.items()
                            if k not in ("scene_by_index", "provider_scene")
                        }
                    filtered.append(item)
            if refused:
                warnings.append(f"{indicator}: rows_without_a_past_acquisition_day:{refused}")
            per_indicator[indicator] = {
                "available": True,
                "dates": filtered,
                "total": len(filtered),
            }
        except Exception as exc:  # noqa: BLE001
            per_indicator[indicator] = {"available": False, "dates": [], "total": 0}
            unread.append(indicator)
            warnings.append(f"{indicator}: unread ({type(exc).__name__})")

    await asyncio.gather(*(read_dates(indicator) for indicator in indicators))
    # v62.3-C — also carry the latest *real* NDVI grid + quality so the AI pack can
    # fire the k-means productivity-zoning path and feed the VRA raster-quality gate.
    # P2.2: this is routed through api.raster_service_client, not direct httpx.
    ndvi_grid, ndvi_grid_quality, grid_warn = await _optional_ndvi_grid(field_id, tenant_id)
    if grid_warn:
        warnings.append(grid_warn)
    anchor_date = (ndvi_grid_quality or {}).get("acquisition_date")
    if ndvi_grid is not None and (
        not anchor_date or not since.isoformat() <= anchor_date <= until.isoformat()
    ):
        warnings.append("ndvi_grid: acquisition_outside_requested_window_or_unknown")
        ndvi_grid, ndvi_grid_quality = None, None
    # Images nobody could read are not counted as none: with no index read there is no count.
    nothing_read = len(unread) == len(indicators)
    total_dates = sum(int(v.get("total", 0)) for v in per_indicator.values())
    result: dict[str, Any] = {
        "available": total_dates > 0,
        "unread_indicators": sorted(unread),
        "range_days": days,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "per_indicator": per_indicator,
        "total_dates": None if nothing_read else total_dates,
        "unique_scene_dates": None
        if nothing_read
        else context_reads.count_distinct_acquisition_dates(per_indicator),
        "note_ar": "total_dates=سجلات المؤشرات؛ unique_scene_dates=تواريخ الالتقاط الفريدة.",
        "freshness_score": _freshness_score(
            [
                item
                for block in per_indicator.values()
                for item in (block.get("dates") or [])
                if isinstance(item, dict)
            ],
            ("date", "acquisition_date", "acquisition_datetime"),
        ),
        "provenance": [
            _source_provenance(
                "imagery_timeline",
                "available" if total_dates else "unavailable" if unread else "empty",
                service="raster-service",
                total=None if nothing_read else total_dates,
            )
        ],
    }
    # Additive: only attach when a real grid/quality is present (never fabricate).
    if ndvi_grid is not None:
        result["ndvi_grid"] = ndvi_grid
    if ndvi_grid_quality:
        result["ndvi_grid_quality"] = ndvi_grid_quality
    master = zoning_grid_metadata(ndvi_grid_quality) if ndvi_grid_quality else None
    if master:
        metadata = {"ndvi": master}
        anchor = master["acquisition_date"]
        requested = [
            index
            for index in ("ndmi", "reci", "msavi")
            if any(
                isinstance(item, dict)
                and item.get("date") == anchor
                and item.get("has_cog") is True
                for item in per_indicator[index]["dates"]
            )
        ]
        grids = await asyncio.gather(
            *(_optional_index_grid(field_id, tenant_id, index, anchor) for index in requested)
        )
        for index, (grid, quality, warning) in zip(requested, grids, strict=True):
            if warning:
                warnings.append(warning)
                continue
            meta = zoning_grid_metadata(quality) if quality else None
            if not meta or meta != master:
                warnings.append(f"{index}_grid: scene_or_geometry_mismatch")
                continue
            result[f"{index}_grid"] = grid
            metadata[index] = meta
        result["grid_metadata"] = metadata
    return result, ("؛ ".join(warnings) if warnings else None)


async def _optional_weather_history(
    centroid: dict[str, float] | None, days: int, tenant_id: str | None = None
) -> tuple[dict[str, Any], str | None]:
    """الطقسُ التاريخيّ للحزمة من weather-service (W1-22) — لا من موصّل المزوّد.

    يُقرأ ``historical_view`` الكنسيّ عبر ``weather_service_client`` بهويّة المستأجِر،
    وتُنقَل التغطيةُ والجودةُ والحدودُ كما أعلنها المالك فيرى المستشارُ ما غاب.
    """
    if not centroid:
        return {
            "available": False,
            "days": [],
            "summary": {},
        }, "لا توجد إحداثيات صالحة للحقل لجلب الطقس التاريخي."
    end = date.today()
    start = end - timedelta(days=days)
    try:
        from api.weather_service_client import daily_from_view, get_weather_historical

        view = await get_weather_historical(
            centroid["lat"],
            centroid["lon"],
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            tenant_id=tenant_id,
        )
        records = daily_from_view(view)
        if not records:
            return {
                "available": False,
                "range": {"start": start.isoformat(), "end": end.isoformat()},
                "days": [],
                "summary": {},
            }, None
        coverage = view.get("coverage") if isinstance(view.get("coverage"), dict) else {}
        try:
            source_missing = int(coverage.get("missing_days") or 0)
        except (TypeError, ValueError):
            source_missing = 0
        summary, monthly_items = summarize_weather_history(
            records,
            requested_start=start,
            requested_end=end,
            source_missing_days=source_missing,
        )
        return {
            "available": True,
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "location": centroid,
            "summary": summary,
            "monthly": monthly_items,
            "source": "weather-service",
            "derived_from": view.get("derived_from"),
            "canonical_state_id": view.get("canonical_state_id"),
            "quality_status": view.get("quality_status"),
            "coverage": view.get("coverage"),
            "limitations": list(view.get("limitations") or []),
            "freshness_score": _freshness_score([{"date": summary.get("last_date")}], ("date",)),
            "provenance": [
                _source_provenance(
                    "weather_history", "available", service="weather-service", total=len(records)
                )
            ],
        }, None
    except Exception:  # noqa: BLE001
        return {
            "available": False,
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "summary": {},
        }, "تعذّر جلب سجل الطقس التاريخي."


def _unavailable_operation_windows(reason: str, warning: str) -> dict[str, Any]:
    return {"available": False, "reason": reason, "warning_ar": warning}


async def _optional_operation_windows(
    field_id: str, field_profile: dict[str, Any]
) -> dict[str, Any]:
    # Match the field workspace’s recorded coordinates. Its independent historical
    # weather product uses the geometry centroid, which can differ from the recorded point.
    try:
        lat, lon = float(field_profile.get("lat")), float(field_profile.get("lon"))
    except (TypeError, ValueError):
        return _unavailable_operation_windows(
            "field_coordinates_unavailable", "لا توجد إحداثيات مسجلة لنوافذ العمليات."
        )
    try:
        windows = await asyncio.wait_for(
            read_operation_windows(field_id, lat=lat, lon=lon), timeout=_OPERATION_WINDOWS_TIMEOUT_S
        )
    except TimeoutError:
        return _unavailable_operation_windows(
            "weather_owner_timeout", "انتهت مهلة قراءة نوافذ العمليات من مالك الطقس."
        )
    except HTTPException:
        return _unavailable_operation_windows(
            "weather_owner_unavailable", "تعذّرت قراءة نوافذ العمليات من مالك الطقس."
        )
    if not windows["windows"]:
        return _unavailable_operation_windows(
            "no_owner_operation_windows", "لم يعرض مالك الطقس نوافذ عمليات لهذا الحقل."
        )
    return windows


async def _owner_reads(
    field_id: str,
    tenant_id: str,
    days: int,
    centroid,
    field_profile,
    warnings: list[str],
    *,
    include_imagery: bool,
    include_weather: bool,
    actor=None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """The pack's reads from other services: imagery, weather, operation windows, outcomes."""
    # Read outcomes concurrently under their own deadline.
    outcomes_read = asyncio.create_task(_optional_outcomes(field_id, tenant_id))
    try:
        imagery = {"available": False, "per_indicator": {}, "total_dates": 0}
        if include_imagery:
            imagery, warn = await _optional_imagery_timeline(field_id, tenant_id, days)
            if warn:
                warnings.append(f"imagery timeline جزئي: {warn}")

        weather = {"available": False, "summary": {}}
        operation_windows = {}
        if include_weather:
            (weather, warn), operation_windows = await asyncio.gather(
                _pack_weather(centroid, days, tenant_id, actor, field_id, field_profile),
                _optional_operation_windows(field_id, field_profile),
            )
            if warn:
                warnings.append(warn)

        outcomes, warn = await outcomes_read
    finally:
        outcomes_read.cancel()  # no-op once awaited; stops the read if the pack failed first
    if warn:
        warnings.append(warn)
    return imagery, weather, operation_windows, outcomes


@router.get("/api/v1/fields/{field_id}/ai-context-pack", response_model=FieldAiContextPack)
async def field_ai_context_pack(
    field_id: str,
    days: int = Query(730, ge=30, le=1825),
    include_weather: bool = True,
    include_imagery: bool = True,
    include_events: bool = True,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """Return a compact 2-year context packet for the AI advisor.

    The advisor and the UI read the same evidence and measurement fingerprint.
    """
    warnings: list[str] = []
    async with tenant_connection(user) as conn:
        field_profile, centroid = await _fetch_field_profile(conn, field_id, str(user.tenant_id))
        active_season, warn = await _optional_active_season(conn, field_id, str(user.tenant_id))
        if warn:
            warnings.append(warn)

        operations = {"available": False, "events": [], "total": 0}
        if include_events:
            operations, warn = await _optional_events(conn, field_id, str(user.tenant_id), 300)
            if warn:
                warnings.append(warn)

        drawings, warn = await _optional_drawings(conn, field_id, str(user.tenant_id))
        if warn:
            warnings.append(warn)

        alerts, warn = await _optional_alerts(conn, field_id, str(user.tenant_id))
        if warn:
            warnings.append(warn)

        recommendations, warn = await _optional_recommendations(conn, field_id, str(user.tenant_id))
        if warn:
            warnings.append(warn)

        # V52 — read the durable tenant AI policy on the same RLS-scoped connection so the
        # envelope is tenant-scoped. A missing row (or read failure) ⇒ most-restrictive envelope.
        ai_policy_row = await load_tenant_ai_policy_row(conn, str(user.tenant_id))

        approved_soil_lab = await lab_store.read_approved_soil_lab(conn, user, field_id, warnings)
        from api.harvest_models import read_harvest_context

        harvest, _ = await read_harvest_context(conn, user, field_id)
        facts = await advisor_field_facts(
            conn, user, field_id, active_season, warnings, include_weather, include_imagery
        )

    crop_knowledge = compose_advisor_crop_reference(field_profile, active_season)
    reclamation_read = asyncio.create_task(read_reclamation_context(user, field_id))
    try:
        imagery, weather, operation_windows, outcomes = await _owner_reads(
            field_id,
            str(user.tenant_id),
            days,
            centroid,
            field_profile,
            warnings,
            include_imagery=include_imagery,
            include_weather=include_weather,
            actor=user,
        )
        reclamation = await reclamation_read
    finally:
        reclamation_read.cancel()  # no-op once awaited; stops the read if the pack failed first

    evidence_provenance: list[dict[str, Any]] = []
    for block in (imagery, weather, operations, drawings, alerts, recommendations, outcomes):
        if isinstance(block, dict):
            evidence_provenance.extend(block.get("provenance") or [])

    payload: dict[str, Any] = {
        "field_id": field_id,
        "tenant_id": str(user.tenant_id),
        "days": days,
        "generated_at": datetime.now(UTC).isoformat(),
        "field_profile": field_profile,
        "active_season": active_season,
        "last_verified_harvest": harvest,
        "field_facts": facts,
        "crop_knowledge": crop_knowledge,
        "imagery_timeline": imagery,
        "weather_history": weather,
        "operation_windows": operation_windows,
        "operations_timeline": operations,
        "drawing_context": drawings,
        "alerts_context": alerts,
        "recommendations_context": recommendations,
        "outcomes_context": outcomes,
        "reclamation_evidence": reclamation[1] if reclamation else None,
        "approved_soil_lab": approved_soil_lab,
        "readiness": {
            "complete": not warnings,
            "warnings": warnings,
            # صدق التسمية: المقيس هنا «لا مشهد واحد داخل النافذة المطلوبة»، لا تغطيةُ
            # أربعةٍ وعشرين شهراً. الاسمُ السابق `requires_imagery_backfill_24_months`
            # كان يَعِد بما لا يقيس: حقلٌ بمشهد واحد يُبلِّغ «لا حاجة للتعبئة» بينما
            # تاريخُه فارغٌ عمليّاً. والنافذةُ نفسها تُعلَن كي لا يُقرأ الغياب مطلقاً.
            # و`include_imagery=False` **لم يُقَس** لا «غياب مُتحقَّق»: الافتراضيّ
            # الصفريّ كان سيُقرأ تحقّقاً فيُشغّل المستهلكُ تعبئةً بلا سبب ⇒ None صريحة.
            "imagery_history_absent": (_no_scene_in_window(imagery) if include_imagery else None),
            "imagery_observed_window_days": days if include_imagery else None,
            "weather_history_available": bool(weather.get("available")),
            "evidence_freshness_score": round(
                sum(
                    v
                    for v in (
                        imagery.get("freshness_score"),
                        weather.get("freshness_score"),
                        operations.get("freshness_score"),
                        drawings.get("freshness_score"),
                        alerts.get("freshness_score"),
                        recommendations.get("freshness_score"),
                    )
                    if isinstance(v, (int, float))
                )
                / max(
                    1,
                    len(
                        [
                            v
                            for v in (
                                imagery.get("freshness_score"),
                                weather.get("freshness_score"),
                                operations.get("freshness_score"),
                                drawings.get("freshness_score"),
                                alerts.get("freshness_score"),
                                recommendations.get("freshness_score"),
                            )
                            if isinstance(v, (int, float))
                        ]
                    ),
                ),
                3,
            ),
            "evidence_provenance": evidence_provenance,
        },
    }
    # Include the mandatory policy authority *before* the 36 KB final measurement.
    # The budgeter will preserve the envelope and build the redacted summary.
    payload["ai_policy_envelope"] = build_ai_policy_envelope(str(user.tenant_id), ai_policy_row)

    def wire_size(pack: dict[str, Any]) -> int:
        return len(FieldAiContextPack(**pack).model_dump_json().encode("utf-8"))

    payload, _, _ = context_reads.apply_final_context_budget(payload, measure=wire_size)
    return FieldAiContextPack(**payload)


async def _pack_weather(centroid, days, tenant_id, actor, field_id, field_profile):
    if not freshness_store.history_enabled(tenant_id):
        return await _optional_weather_history(centroid, days, tenant_id)
    if actor is None or str(actor.tenant_id) != tenant_id:
        return {"available": False, "summary": {}}, "تعذّر التحقق من نطاق سجل الطقس."
    try:
        return await freshness_store.for_pack(actor, field_id, field_profile.get("geometry"), days)
    except Exception:  # The archive is optional. Do not retry paid owner I/O on a chat read.
        return {"available": False, "summary": {}}, "تعذّرت قراءة سجل الطقس المحفوظ."
