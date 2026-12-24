"""Tool-call governance hardening (V58.2b) — arg validation + result sanitization.

Two defenses on the governed tool loop:

1. ``validate_tool_args`` — reject a call whose params are malformed / missing a required
   field / violate a known enum BEFORE execution, returning an explicit
   ``malformed_tool_call`` outcome instead of silently running with ``{}``.
2. ``sanitize_tool_result`` — before a read-tool result is fed back to the LLM, cap its
   size, allowlist fields, strip HTML/markdown/zero-width chars from strings, and tag the
   source. A tool result is untrusted input to the model — this blocks tool-result
   prompt-injection ("tool poisoning").

Pure Python + stdlib. Enum/required knowledge is read from the tool registry/schema.
"""

from __future__ import annotations

import json
import re
from typing import Any

from shared.ai.tool_registry import TOOLS

# Known enum constraints (mirror shared/ai/tool_schema); unknown params are unconstrained.
_ENUMS: dict[str, set[str]] = {
    "source": {"truecolor", "ndvi", "multi_index", "falsecolor"},
    "basis": {"multi_index", "ndvi_stability", "soil", "yield", "weather", "hybrid"},
    "lab_panel": {
        "fertility",
        "salinity",
        "micronutrients",
        "irrigation_suitability",
        "comprehensive",
        "standard",
        "full",
        "complete",
        "advanced",
    },
    "product_type": {"fertilizer", "lime", "seed", "irrigation"},
    "sampling_strategy": {"zone", "grid", "hybrid"},
}

_REQUIRED_BY_TOOL: dict[str, list[str]] = {
    t.name: [p for p, spec in t.params.items() if not str(spec).endswith("?")] for t in TOOLS
}

# result sanitization
_HTML_TAG = re.compile(r"<[^>]+>")
# Zero-width + bidirectional control chars (ZWSP/ZWNJ/ZWJ, LRM/RLM, embeddings/overrides,
# isolates, word-joiner, BOM). Built from code points so the SOURCE carries no raw control
# characters (avoids bandit B613 trojan-source); the compiled pattern still strips them.
_ZERO_WIDTH_CODEPOINTS = (
    list(range(0x200B, 0x2010))  # ZWSP..RLM
    + list(range(0x202A, 0x202F))  # bidi embeddings/overrides + PDF
    + list(range(0x2060, 0x2065))  # word-joiner + invisible math ops
    + list(range(0x2066, 0x206A))  # bidi isolates
    + [0xFEFF]  # BOM / ZWNBSP
)
_ZERO_WIDTH = re.compile("[" + "".join(chr(c) for c in _ZERO_WIDTH_CODEPOINTS) + "]")
_ALLOWED_RESULT_KEYS = {
    "tool_call_id",
    "tool",
    "outcome",
    "reason",
    "risk",
    "capability",
    "requires_approval",
    "data",
    "approval_id",
    "params",
    "input_hash",
    "field_id",
    "result_summary",
    "index",
    "layer",
    "ui_action",
    "imagery_timeline",
    "weather_history",
    "alerts_context",
    "drawing_context",
    "operation_windows",
    "readiness",
    "provider_native",
}
_MAX_RESULT_BYTES = 8000
_MAX_RESULT_LIST_ITEMS = 200
_ZONE_GEOMETRY_LISTS = {
    "generate_productivity_zones": "productivity_zones",
    "generate_vra_prescription": "prescription_zones",
}


# SAFE-01 — a call whose arguments are not one JSON object is refused, never run with ``{}``.
TOOL_ARGUMENTS_MALFORMED = "tool_arguments_malformed"
# Set by the provider-native extractor when the provider's arguments could not be read.
ARGUMENTS_MALFORMED_MARKER = "arguments_malformed"
# A call from an answer the provider did not finish is refused whatever its arguments look like:
# a cut-off ``{}`` or ``{"zone_count": 4}`` parses, and is still not what the model meant to send.
TOOL_RESPONSE_INCOMPLETE = "tool_call_response_incomplete"
RESPONSE_INCOMPLETE_MARKER = "response_incomplete"
# No tool takes values nested deeper than a GeoJSON MultiPolygon in a list of zones. Far deeper
# ones exhaust the recursion of the code that hashes, redacts and audits them.
MAX_ARGUMENT_DEPTH = 32


def _nested_too_deeply(value: Any) -> bool:
    level = [value]
    for _ in range(MAX_ARGUMENT_DEPTH):
        level = [
            child
            for item in level
            if isinstance(item, (dict, list))
            for child in (item.values() if isinstance(item, dict) else item)
            if isinstance(child, (dict, list))
        ]
        if not level:
            return False
    return True


def _not_json_values(params: Any) -> bool:
    """A number that is not finite. JSON has none: the approver would be shown ``null`` for it."""
    try:
        json.dumps(params, allow_nan=False, default=str)
    except (TypeError, ValueError):
        return True
    return False


def accepts_no_arguments(tool_name: str) -> bool:
    """The tool is known and requires no parameter, so a call without arguments is complete."""
    return _REQUIRED_BY_TOOL.get(tool_name) == []


def malformed_arguments_reason(call: dict[str, Any]) -> str | None:
    """Why a call is refused before its arguments are validated, or ``None``.

    ``tool_call_response_incomplete``: the provider's answer was not complete.
    ``tool_arguments_malformed``: the arguments are not a JSON object, are nested too deeply, or
    hold ``NaN`` or an infinity (``1e999`` parses to one).

    Two sources: the provider-native extractor marks a call whose arguments failed to parse or
    parsed to a non-object (array, string, number), or are missing where the tool requires some
    or the answer was cut off; and an explicit call whose
    ``params`` key is present but is not an object (``null`` included). Only an absent ``params``
    key means "no arguments". Both are checked before ``validate_tool_args`` so a tool with no
    required parameters cannot run on a substituted ``{}``.
    """
    if call.get(RESPONSE_INCOMPLETE_MARKER):
        return TOOL_RESPONSE_INCOMPLETE
    if call.get(ARGUMENTS_MALFORMED_MARKER):
        return TOOL_ARGUMENTS_MALFORMED
    if "params" in call and not isinstance(call.get("params"), dict):
        return TOOL_ARGUMENTS_MALFORMED
    if _nested_too_deeply(call.get("params")) or _not_json_values(call.get("params")):
        return TOOL_ARGUMENTS_MALFORMED
    return None


def validate_tool_args(tool_name: str, params: Any) -> tuple[bool, str | None]:
    """(ok, reason). Malformed/missing-required/bad-enum ⇒ (False, reason)."""
    if not isinstance(params, dict):
        return False, "invalid_arguments_not_object"
    for req in _REQUIRED_BY_TOOL.get(tool_name, []):
        if params.get(req) in (None, ""):
            return False, f"missing_required:{req}"
    for key, allowed in _ENUMS.items():
        val = params.get(key)
        if val is not None and str(val).strip().lower() not in allowed:
            return False, f"invalid_enum:{key}"
    return True, None


def malformed_result(tool_name: str, call_id: str, reason: str) -> dict[str, Any]:
    """Explicit non-executed result for a malformed tool call (fail-closed)."""
    return {
        "tool_call_id": call_id,
        "tool": tool_name,
        "outcome": "malformed_tool_call",
        "reason": reason,
        "data": None,
        "requires_approval": False,
        "result_summary": f"rejected:{reason}",
    }


def _clean_str(s: str) -> str:
    s = _HTML_TAG.sub("", s)
    s = _ZERO_WIDTH.sub("", s)
    return s


def _scrub(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "[truncated-depth]"
    if isinstance(value, str):
        return _clean_str(value)
    if isinstance(value, dict):
        return {k: _scrub(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, depth + 1) for v in value[:_MAX_RESULT_LIST_ITEMS]]
    return value


def _valid_zone_position(position: Any) -> bool:
    return (
        isinstance(position, list)
        and len(position) in (2, 3)
        and all(type(value) in (int, float) and -1e308 <= value <= 1e308 for value in position)
        and -180 <= position[0] <= 180
        and -90 <= position[1] <= 90
    )


def _bounded_zone_geometry(geometry: Any) -> dict[str, Any] | None:
    if not isinstance(geometry, dict):
        return None
    kind, coordinates = geometry.get("type"), geometry.get("coordinates")
    if kind not in ("Polygon", "MultiPolygon") or not isinstance(coordinates, list):
        return None
    polygons = [coordinates] if kind == "Polygon" else coordinates
    remaining = _MAX_RESULT_LIST_ITEMS
    if not 1 <= len(polygons) <= remaining:
        return None
    for polygon in polygons:
        if not isinstance(polygon, list) or not 1 <= len(polygon) <= remaining:
            return None
        for ring in polygon:
            if (
                not isinstance(ring, list)
                or not 4 <= len(ring) <= remaining
                or not all(_valid_zone_position(position) for position in ring)
                or ring[0] != ring[-1]
                or len({tuple(position[:2]) for position in ring}) < 3
            ):
                return None
            remaining -= len(ring)
    return {"type": kind, "coordinates": coordinates}


def _restore_zone_geometries(tool: Any, source: Any, sanitized: Any) -> list[dict[str, Any]]:
    if not isinstance(tool, str) or not isinstance(source, dict) or not isinstance(sanitized, dict):
        return []
    zone_key = _ZONE_GEOMETRY_LISTS.get(tool)
    if zone_key is None or not isinstance(source.get(zone_key), list):
        return []
    restored = []
    # These two existing GeoJSON paths need one or two more levels than the generic scrubber.
    # Only bounded numeric polygons are copied. Any other values keep the ordinary scrub.
    for original, safe_zone in zip(source[zone_key], sanitized[zone_key], strict=False):
        if not isinstance(original, dict) or original.get("geometry") is None:
            continue
        geometry = _bounded_zone_geometry(original["geometry"])
        safe_zone["geometry"] = geometry
        if geometry is None:
            safe_zone["geometry_omitted_reason"] = "invalid_or_oversized_polygon"
        else:
            restored.append(safe_zone)
    return restored


def sanitize_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    """Allowlist fields, strip HTML/zero-width, cap size, tag source. Never raises."""
    if not isinstance(result, dict):
        return {"outcome": "sanitized_non_dict_result", "data": None, "_sanitized": True}
    out = {k: _scrub(v) for k, v in result.items() if k in _ALLOWED_RESULT_KEYS}
    restored = _restore_zone_geometries(result.get("tool"), result.get("data"), out.get("data"))
    # size cap on the serialized payload (defence against oversized/poisoned results).
    try:
        blob = json.dumps(out, ensure_ascii=False).encode("utf-8")
        if len(blob) > _MAX_RESULT_BYTES and restored:
            for zone in restored:
                zone["geometry"] = None
                zone["geometry_omitted_reason"] = "result_budget"
            blob = json.dumps(out, ensure_ascii=False).encode("utf-8")
        if len(blob) > _MAX_RESULT_BYTES:
            out["data"] = "[omitted:result_too_large]"
            out["result_summary"] = "truncated_oversized_result"
    except Exception:  # noqa: BLE001 — تسلسل فشل ⇒ لا نمرّر حمولة غير موثوقة
        out = {"tool": out.get("tool"), "outcome": out.get("outcome"), "data": None}
    out["_sanitized"] = True
    out["_source"] = "governed_tool"
    return out
