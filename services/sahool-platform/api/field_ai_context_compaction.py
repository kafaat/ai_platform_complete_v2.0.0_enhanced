"""Redaction and size limits for field evidence sent to the advisor."""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException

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


def redact_context(value: Any) -> Any:
    return _redact_value("", value)


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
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


def apply_final_context_budget(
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
        payload[section] = redact_context(payload.get(section) or {})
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
    payload["ai_context_summary_ar"] = _summary_ar(payload)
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
