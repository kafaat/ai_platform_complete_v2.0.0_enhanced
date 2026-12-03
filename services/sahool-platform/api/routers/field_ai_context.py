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
from api.weather_service_client import summarize_weather_history

router = APIRouter(tags=["field-ai-context"])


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
    operations_timeline: dict[str, Any] = Field(default_factory=dict)
    drawing_context: dict[str, Any] = Field(default_factory=dict)
    alerts_context: dict[str, Any] = Field(default_factory=dict)
    recommendations_context: dict[str, Any] = Field(default_factory=dict)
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


# v49.5 hardening: keep the AI context compact, tenant-scoped, and safe to pass to an LLM.
_CONTEXT_MAX_ITEMS = {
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


def _redact_value(key: Any, value: Any) -> Any:
    if _is_sensitive_key(key):
        return "[redacted]"
    if isinstance(value, dict):
        return {str(k): _redact_value(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(key, item) for item in value[:50]]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…[truncated]"
    return value


def _redact_context(value: Any) -> Any:
    return _redact_value("", value)


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except Exception:  # noqa: BLE001
        return 0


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


def _final_context_json_size(payload: dict[str, Any], budget: dict[str, Any]) -> int:
    """Measure the *entire* response, including the byte-count field itself."""
    for _ in range(12):
        size = _json_size(payload)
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
            "crop_type",
            "crop_name",
        ),
        "active_season": (
            "id",
            "season_id",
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
            "note_ar",
            "freshness_score",
            "provenance",
        ),
        "weather_history": (
            "available",
            "range",
            "summary",
            "source",
            "quality_status",
            "coverage",
            "freshness_score",
            "provenance",
        ),
        "approved_soil_lab": (
            "available",
            "status",
            "source",
            "provenance",
            "lab_id",
            "approved_at",
            "approval_status",
        ),
    }
    if not isinstance(block, dict) or section not in keep:
        return block
    result = {key: block[key] for key in keep[section] if key in block}
    if len(result) != len(block):
        result["details_omitted_by_budget"] = True
    return result


def _apply_final_context_budget(
    payload: dict[str, Any],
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
    for section in (
        "field_profile",
        "crop_knowledge",
        "imagery_timeline",
        "weather_history",
        "approved_soil_lab",
    ):
        payload[section] = _redact_context(payload.get(section) or {})
    payload["active_season"] = (
        _redact_context(payload.get("active_season")) if payload.get("active_season") else None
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
        block = _redact_context({key: value for key, value in original.items() if key != list_key})
        raw = original.get(list_key)
        raw = raw if isinstance(raw, list) else []
        max_items = _CONTEXT_MAX_ITEMS[max_key]
        kept: list[dict[str, Any]] = []
        out_of_scope = 0
        for item in raw[:max_items]:
            if not isinstance(item, dict):
                continue
            if _budget_item_is_foreign(item, payload.get("tenant_id"), payload.get("field_id")):
                out_of_scope += 1
                continue
            kept.append(_redact_context(item))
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
    payload["ai_context_summary_ar"] = _summary_ar(payload)
    readiness = payload.get("readiness") or {}
    if not isinstance(readiness, dict):
        readiness = {}
    readiness = _redact_context(readiness)
    existing_warnings = readiness.get("warnings")
    if not isinstance(existing_warnings, list):
        existing_warnings = []
    readiness["warnings"] = existing_warnings
    payload["readiness"] = readiness
    readiness["context_budget"] = budget
    readiness["complete"] = not existing_warnings

    def size() -> int:
        return _final_context_json_size(payload, budget)

    def flag_trim() -> None:
        if not warnings:
            warnings.append("تم تقليص سياق AI ضمن ميزانية الحجم وعدد العناصر الآمنة.")
            readiness["warnings"].extend(warnings)
            readiness["complete"] = False
        budget["trimmed"] = True

    if budget["trimmed"]:
        flag_trim()
    if size() > _CONTEXT_MAX_BYTES:
        flag_trim()
        # Drop low-priority rows first; on ties remove later list positions.
        # Rebuild from immutable originals so survivors keep source order.
        dropped: dict[str, set[int]] = {section: set() for section, _, _ in specs}
        for _, neg_index, _, section in sorted(candidates):
            if size() <= _CONTEXT_MAX_BYTES:
                break
            idx = -neg_index
            dropped[section].add(idx)
            list_key = next(key for name, key, _ in specs if name == section)
            block = payload[section]
            block[list_key] = [
                row for i, row in enumerate(original_rows[section]) if i not in dropped[section]
            ]
            block[f"{list_key}_omitted_by_budget"] = initial_list_omissions[section] + len(
                dropped[section]
            )
            # Include source-side pre-limit omissions without counting them twice.
            block["omitted_by_budget"] = initial_omissions[section] + len(dropped[section])

    # If non-list data dominates, discard bulky details first while
    # favoring source provenance, recorded counts and policy authority.
    details = (
        ("imagery_timeline", "ndvi_grid"),
        ("imagery_timeline", "ndmi_grid"),
        ("imagery_timeline", "reci_grid"),
        ("imagery_timeline", "msavi_grid"),
        ("imagery_timeline", "per_indicator"),
        ("imagery_timeline", "grid_metadata"),
        ("weather_history", "days"),
        ("weather_history", "monthly"),
        ("weather_history", "limitations"),
        ("field_profile", "geometry"),
        ("field_profile", "geom"),
        ("field_profile", "metadata"),
    )
    for section, key in details:
        if size() <= _CONTEXT_MAX_BYTES:
            break
        block = payload.get(section)
        if isinstance(block, dict) and key in block:
            block.pop(key)
            block["details_omitted_by_budget"] = True
            flag_trim()

    for section in (
        "imagery_timeline",
        "weather_history",
        "crop_knowledge",
        "field_profile",
        "active_season",
        "approved_soil_lab",
    ):
        if size() <= _CONTEXT_MAX_BYTES:
            break
        reduced = _context_slim_block(section, payload.get(section))
        if reduced != payload.get(section):
            payload[section] = reduced
            flag_trim()

    # A huge policy envelope or uncompressible provenance must fail closed.
    # Never return an oversized pack with an apparently successful budget claim.
    if size() > _CONTEXT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="سياق الحقل أكبر من الحد الآمن بعد التقليل")
    return payload, budget, warnings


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
            conn, field_id, tenant_id, max(1, min(limit, _CONTEXT_MAX_ITEMS["events"]))
        )
        raw_events = [
            {
                "event_id": str(r["event_id"]),
                "event_type": r["event_type"],
                "occurred_at": r["occurred_at"].isoformat() if r["occurred_at"] else None,
                "actor_id": r["actor_id"],
                "payload": _redact_context(_as_json(r["payload"], {}) or {}),
            }
            for r in rows
        ]
        events, omitted = _budget_list(raw_events, max_items=_CONTEXT_MAX_ITEMS["events"])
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
                "properties": _redact_context(_as_json(r["properties"], {}) or {}),
                "measurements": _redact_context(_as_json(r["measurements"], {}) or {}),
                "validation": _redact_context(_as_json(r["validation"], {}) or {}),
                "version": r["version"],
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
            for r in rows
        ]
        features, omitted = _budget_list(raw_features, max_items=_CONTEXT_MAX_ITEMS["drawings"])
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
        raw_alerts = [_redact_context(_normalise_row_dict(r["payload"])) for r in rows]
        alerts, omitted = _budget_list(raw_alerts, max_items=_CONTEXT_MAX_ITEMS["alerts"])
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
        raw_recommendations = [_redact_context(_normalise_row_dict(r["payload"])) for r in rows]
        recommendations, omitted = _budget_list(
            raw_recommendations, max_items=_CONTEXT_MAX_ITEMS["recommendations"]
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


def _summary_ar(pack: dict[str, Any]) -> str:
    field = pack.get("field_profile") or {}
    imagery = pack.get("imagery_timeline") or {}
    weather = pack.get("weather_history") or {}
    drawings = pack.get("drawing_context") or {}
    events = pack.get("operations_timeline") or {}
    name = field.get("name") or field.get("field_name") or pack.get("field_id")
    parts = [
        f"سياق الحقل {name}:",
        f"نطاق الذاكرة {pack.get('days')} يوم.",
        f"تواريخ التصوير الفريدة: {imagery.get('unique_scene_dates', 0)}؛ "
        f"سجلات المؤشرات: {imagery.get('total_dates', 0)}.",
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
    imagery = {"available": False, "per_indicator": {}, "total_dates": 0}
    if include_imagery:
        imagery, warn = await _optional_imagery_timeline(field_id, str(user.tenant_id), days)
        if warn:
            warnings.append(f"imagery timeline جزئي: {warn}")

    weather = {"available": False, "summary": {}}
    if include_weather:
        weather, warn = await _optional_weather_history(centroid, days, str(user.tenant_id))
        if warn:
            warnings.append(warn)

    evidence_provenance: list[dict[str, Any]] = []
    for block in (imagery, weather, operations, drawings, alerts, recommendations):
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
        "operations_timeline": operations,
        "drawing_context": drawings,
        "alerts_context": alerts,
        "recommendations_context": recommendations,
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
    payload, _, _ = _apply_final_context_budget(payload)
    return FieldAiContextPack(**payload)
