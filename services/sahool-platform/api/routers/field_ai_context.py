"""Field AI Context Pack — 2-year field memory for AI chat.

This router assembles a bounded, tenant-scoped context packet for the AI advisor.
It does not invent agronomic facts: every optional source reports whether it was
available, and partial failures are returned in `readiness.warnings` instead of
breaking the chat UI.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from core.ai_policy_envelope import build_ai_policy_envelope, load_tenant_ai_policy_row
from core.authorization import Permission
from core.crop_intelligence.knowledge_layer import compose_advisor_crop_reference
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from api import field_context as context_reads
from api import lab_store
from api.platform_runtime import UserSchema, require_permission, tenant_connection
from api.raster_service_client import (
    get_available_dates,
    get_indicator_grid,
    indicator_grid_from_payload,
    observed_indicator_product,
    zoning_grid_metadata,
)
from api.routers.field_workspace_weather import read_operation_windows
from api.weather_service_client import summarize_weather_history

router = APIRouter(tags=["field-ai-context"])
# Bound this optional forecast independently of the context pack’s historical weather read.
_OPERATION_WINDOWS_TIMEOUT_S = 6.0
# Bound the optional outcomes read on its own. decision_get_json defaults to 20 s and the advisor
# gives the whole field-state fetch 30 s, so a stalled outcome owner must not spend that budget.
_OUTCOMES_READ_TIMEOUT_S = 4.0


class FieldAiContextPack(BaseModel):
    field_id: str
    tenant_id: str
    days: int
    generated_at: str
    field_profile: dict[str, Any] = Field(default_factory=dict)
    active_season: dict[str, Any] | None = None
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


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if hasattr(value, "isoformat"):
        value = value.isoformat()
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _freshness_score(items: list[dict[str, Any]], date_keys: tuple[str, ...]) -> float | None:
    latest: datetime | None = None
    for item in items:
        for key in date_keys:
            dt = _parse_dt(item.get(key))
            if dt and (latest is None or dt > latest):
                latest = dt
    if latest is None:
        return None
    age_days = max(0.0, (datetime.now(UTC) - latest.astimezone(UTC)).total_seconds() / 86400.0)
    if age_days <= 7:
        return 1.0
    if age_days >= 730:
        return 0.0
    return round(max(0.0, 1.0 - (age_days / 730.0)), 3)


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
        return None, f"تعذّر جلب الموسم النشط: {exc}"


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
        return {"available": False, "events": [], "total": 0}, f"تعذّر جلب timeline الأحداث: {exc}"


async def _optional_drawings(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_drawings(conn, field_id, tenant_id)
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
            "total": len(raw_features),
            "omitted_by_budget": omitted,
            "freshness_score": _freshness_score(features, ("updated_at",)),
            "provenance": [
                _source_provenance(
                    "drawing_features",
                    "available",
                    table="drawing_features",
                    total=len(raw_features),
                )
            ],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "features": [],
            "counts_by_kind": {},
            "total": 0,
        }, f"تعذّر جلب هندسات الرسم: {exc}"


async def _optional_alerts(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_alerts(conn, field_id, tenant_id)
        raw_alerts = [context_reads.redact_context(_normalise_row_dict(r["payload"])) for r in rows]
        alerts, omitted = _budget_list(
            raw_alerts, max_items=context_reads.CONTEXT_MAX_ITEMS["alerts"]
        )
        return {
            "available": True,
            "items": alerts,
            "total": len(raw_alerts),
            "omitted_by_budget": omitted,
            "freshness_score": _freshness_score(
                alerts, ("created_at", "updated_at", "occurred_at")
            ),
            "provenance": [
                _source_provenance("alerts", "available", table="alerts", total=len(raw_alerts))
            ],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "items": [], "total": 0}, f"تعذّر جلب التنبيهات: {exc}"


async def _optional_recommendations(
    conn, field_id: str, tenant_id: str
) -> tuple[dict[str, Any], str | None]:
    try:
        rows = await context_reads.read_ai_context_recommendations(conn, field_id, tenant_id)
        raw_recommendations = [
            context_reads.redact_context(_normalise_row_dict(r["payload"])) for r in rows
        ]
        recommendations, omitted = _budget_list(
            raw_recommendations, max_items=context_reads.CONTEXT_MAX_ITEMS["recommendations"]
        )
        return {
            "available": True,
            "items": recommendations,
            "total": len(raw_recommendations),
            "omitted_by_budget": omitted,
            "freshness_score": _freshness_score(
                recommendations, ("created_at", "updated_at", "issued_at")
            ),
            "provenance": [
                _source_provenance(
                    "recommendations",
                    "available",
                    table="recommendations",
                    total=len(raw_recommendations),
                )
            ],
        }, None
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "items": [], "total": 0}, f"تعذّر جلب التوصيات: {exc}"


_OUTCOME_SUMMARY_KEYS = (
    "sample_count",
    "unique_decisions",
    "evaluated_count",
    "success_count",
    "success_rate",
    "by_kind",
)


def _outcome_summary_well_formed(summary: dict[str, Any]) -> bool:
    """The owner's numbers as types the pack can carry; anything else degrades only this block."""
    for key in ("sample_count", "unique_decisions", "evaluated_count", "success_count"):
        value = summary.get(key)
        if value is not None and (type(value) is not int or value < 0):
            return False
    rate = summary.get("success_rate")
    if rate is not None and (
        isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1
    ):
        return False
    by_kind = summary.get("by_kind")
    if by_kind is None:
        return True
    return isinstance(by_kind, dict) and all(type(v) is int and v >= 0 for v in by_kind.values())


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
    if not _outcome_summary_well_formed(summary):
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
        return None, None, f"{index}_grid: {exc}"


async def _optional_ndvi_grid(field_id: str, tenant_id: str):
    return await _optional_index_grid(field_id, tenant_id, "ndvi", "latest")


async def _optional_imagery_timeline(
    field_id: str, tenant_id: str, days: int
) -> tuple[dict[str, Any], str | None]:
    since = date.today() - timedelta(days=days)
    indicators = ["truecolor", "ndvi", "ndmi", "ndre", "msavi", "reci"]
    per_indicator: dict[str, Any] = {}
    warnings: list[str] = []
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
            for item in dates:
                d = item.get("date") if isinstance(item, dict) else str(item)
                if d and d[:10] >= since.isoformat():
                    filtered.append(item)
            per_indicator[indicator] = {
                "available": True,
                "dates": filtered,
                "total": len(filtered),
            }
        except Exception as exc:  # noqa: BLE001
            per_indicator[indicator] = {"available": False, "dates": [], "total": 0}
            warnings.append(f"{indicator}: {exc}")

    await asyncio.gather(*(read_dates(indicator) for indicator in indicators))
    # v62.3-C — also carry the latest *real* NDVI grid + quality so the AI pack can
    # fire the k-means productivity-zoning path and feed the VRA raster-quality gate.
    # P2.2: this is routed through api.raster_service_client, not direct httpx.
    ndvi_grid, ndvi_grid_quality, grid_warn = await _optional_ndvi_grid(field_id, tenant_id)
    if grid_warn:
        warnings.append(grid_warn)
    anchor_date = (ndvi_grid_quality or {}).get("acquisition_date")
    if ndvi_grid is not None and (
        not anchor_date or not since.isoformat() <= anchor_date <= date.today().isoformat()
    ):
        warnings.append("ndvi_grid: acquisition_outside_requested_window_or_unknown")
        ndvi_grid, ndvi_grid_quality = None, None
    total_dates = sum(int(v.get("total", 0)) for v in per_indicator.values())
    result: dict[str, Any] = {
        "available": total_dates > 0,
        "range_days": days,
        "since": since.isoformat(),
        "until": date.today().isoformat(),
        "per_indicator": per_indicator,
        "total_dates": total_dates,
        "unique_scene_dates": context_reads.count_distinct_acquisition_dates(per_indicator),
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
                "available" if total_dates else "empty",
                service="raster-service",
                total=total_dates,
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
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "summary": {},
        }, f"تعذّر جلب طقس سنتين: {exc}"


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

    The response is designed to be injected into `/api/ai-agronomist/chat` under
    `current_field_state.ai_context_pack`, so the model sees the same field,
    imagery dates, historical weather summary, events, alerts, drawings, and
    recommendations that the UI displays.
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

    crop_knowledge = compose_advisor_crop_reference(field_profile, active_season)
    # The outcomes read runs beside the imagery and weather reads, under its own bound, so a slow
    # outcome owner adds no time to the pack beyond the slowest of them.
    outcomes_read = asyncio.create_task(_optional_outcomes(field_id, str(user.tenant_id)))
    try:
        imagery = {"available": False, "per_indicator": {}, "total_dates": 0}
        if include_imagery:
            imagery, warn = await _optional_imagery_timeline(field_id, str(user.tenant_id), days)
            if warn:
                warnings.append(f"imagery timeline جزئي: {warn}")

        weather = {"available": False, "summary": {}}
        operation_windows = {}
        if include_weather:
            (weather, warn), operation_windows = await asyncio.gather(
                _optional_weather_history(centroid, days, str(user.tenant_id)),
                _optional_operation_windows(field_id, field_profile),
            )
            if warn:
                warnings.append(warn)

        outcomes, warn = await outcomes_read
    finally:
        outcomes_read.cancel()  # no-op once awaited; stops the read if the pack failed first
    if warn:
        warnings.append(warn)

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
        "crop_knowledge": crop_knowledge,
        "imagery_timeline": imagery,
        "weather_history": weather,
        "operation_windows": operation_windows,
        "operations_timeline": operations,
        "drawing_context": drawings,
        "alerts_context": alerts,
        "recommendations_context": recommendations,
        "outcomes_context": outcomes,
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
            "imagery_history_absent": (
                int(imagery.get("total_dates", 0) or 0) == 0 if include_imagery else None
            ),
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
