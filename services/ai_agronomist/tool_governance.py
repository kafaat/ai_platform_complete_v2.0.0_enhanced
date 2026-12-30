"""Tool-call governance hardening (V58.2b) — arg validation + result sanitization.

Two defenses on the governed tool loop:

1. ``validate_tool_args`` — reject a call whose params are malformed / missing a required
   field / violate a known enum BEFORE execution, returning an explicit
   ``malformed_tool_call`` outcome instead of silently running with ``{}``.
2. ``sanitize_tool_result`` — before a read-tool result leaves the loop, cap its
   size, allowlist fields, strip HTML/markdown/zero-width chars from strings, and tag the
   source. A tool result is untrusted input to the model — this blocks tool-result
   prompt-injection ("tool poisoning"). ``for_model`` then cuts the copy the model reads to
   ``_MAX_RESULT_BYTES``; the screen and the plan's owner keep the whole result.

Pure Python + stdlib. Enum/required knowledge is read from the tool registry/schema.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from shared.ai.tool_registry import TOOLS

# Known enum constraints (mirror shared/ai/tool_schema); unknown params are unconstrained.
_ENUMS: dict[str, set[str]] = {
    "source": {"truecolor", "ndvi", "multi_index", "falsecolor"},
    # What the zoning engine can divide a field by (productivity_zones.SUPPORTED_BASES).
    "basis": {"multi_index", "ndvi"},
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

# The longest text one argument may hold, as long as a question to the advisor. Every argument is
# searched by many patterns (secrets, markup, product names) while the service waits.
MAX_ARGUMENT_CHARS = 4000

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
_MAX_RESULT_BYTES = 8000  # what the model reads
_MAX_KEPT_BYTES = 64_000  # what one result keeps for the screen and for the plan's owner
# What all results of one answer are cut towards. An answer above 256 KiB is not kept for a retry
# (``agent_stores``), so the large results may take half of that; those the model reads whole
# (``_MAX_RESULT_BYTES`` each) are never cut.
_MAX_ANSWER_BYTES = 128_000
_MAX_RESULT_LIST_ITEMS = 200
_ZONE_GEOMETRY_LISTS = {
    "detect_field_boundaries": "proposed_boundaries",
    "generate_productivity_zones": "productivity_zones",
    "generate_vra_prescription": "prescription_zones",
}
# What an item keeps when the result is too large, longest list of fields first. The last is
# enough to name a zone or a point in the next call: the geometry is filled in from the proposal
# itself (``ai_evidence_runtime``), so the model never has to repeat coordinates. A plan keeps
# its positions as long as they fit: a point without one cannot be visited.
_BRIEF_KEYS: dict[str, tuple[str, tuple[tuple[str, ...], ...]]] = {
    "generate_productivity_zones": (
        "productivity_zones",
        (
            ("zone_id", "productivity_class", "area_ha", "ndvi_centroid", "confidence"),
            ("zone_id", "productivity_class", "area_ha"),
        ),
    ),
    "plan_soil_sampling": (
        "sample_points",
        (
            (
                "sample_id",
                "location_id",
                "zone_id",
                "productivity_class",
                "priority",
                "point",
                "depth_cm",
                "sampling_purpose",
                "composite",
                "indicators",
                "indicator_sources",
            ),
            (
                "sample_id",
                "location_id",
                "zone_id",
                "productivity_class",
                "priority",
                "point",
                "depth_cm",
            ),
            ("sample_id", "zone_id", "priority"),
        ),
    ),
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


def _holds_long_text(value: Any) -> bool:
    """A text above the limit at any depth; ``_nested_too_deeply`` has bounded the depth before."""
    if isinstance(value, str):
        return len(value) > MAX_ARGUMENT_CHARS
    if isinstance(value, dict):
        return any(_holds_long_text(item) for pair in value.items() for item in pair)
    return isinstance(value, (list, tuple)) and any(map(_holds_long_text, value))


def validate_tool_args(tool_name: str, params: Any) -> tuple[bool, str | None]:
    """(ok, reason). Malformed/missing-required/bad-enum ⇒ (False, reason)."""
    if not isinstance(params, dict):
        return False, "invalid_arguments_not_object"
    if _holds_long_text(params):
        return False, "argument_too_long"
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
    # After the last ">" no tag can end; a search from every "<" there takes four times as long for twice the text.
    marked, end, rest = s.rpartition(">")
    s = _HTML_TAG.sub("", marked + end) + rest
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
    # These allowlisted GeoJSON paths need one or two more levels than the generic scrubber.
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


def _within_budget(
    out: dict[str, Any], limit: int, geometries: list[dict[str, Any]]
) -> dict[str, Any]:
    """``out`` cut to ``limit`` bytes: outlines first, then list details, then the data."""

    def size() -> int:
        return len(json.dumps(out, ensure_ascii=False).encode("utf-8"))

    try:
        if size() > limit and geometries:
            for zone in geometries:
                zone["geometry"] = None
                zone["geometry_omitted_reason"] = "result_budget"
        data, brief = out.get("data"), _BRIEF_KEYS.get(str(out.get("tool")))
        if brief and isinstance(data, dict) and isinstance(data.get(brief[0]), list):
            key, stages = brief
            for kept in stages:
                if size() <= limit:
                    break
                data[key] = [
                    {name: item[name] for name in kept if name in item}
                    for item in data[key]
                    if isinstance(item, dict)
                ]
                data["details_omitted_reason"] = "result_budget"
        if size() > limit:
            out["data"] = "[omitted:result_too_large]"
            out["result_summary"] = "truncated_oversized_result"
    except Exception:  # noqa: BLE001 — تسلسل فشل ⇒ لا نمرّر حمولة غير موثوقة
        return {"tool": out.get("tool"), "outcome": out.get("outcome"), "data": None}
    return out


def for_model(result: dict[str, Any]) -> dict[str, Any]:
    """The copy of a sanitized result the model reads, at most ``_MAX_RESULT_BYTES``."""
    if not isinstance(result, dict) or not result.get("_sanitized"):
        return result  # pending approvals carry no tool output
    out = copy.deepcopy(result)
    data, zone_key = out.get("data"), _ZONE_GEOMETRY_LISTS.get(str(out.get("tool")))
    zones = data.get(zone_key) if isinstance(data, dict) and zone_key else None
    drawn = [
        zone
        for zone in (zones if isinstance(zones, list) else [])
        if isinstance(zone, dict) and zone.get("geometry") is not None
    ]
    cut = _within_budget(out, _MAX_RESULT_BYTES, drawn)
    return {**cut, "_sanitized": True, "_source": "governed_tool"}


def within_answer_budget(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The results of one answer, the largest cut to the model's copy until they fit together.

    A sampling plan is cut last: its card is where the positions are read.
    """
    sizes = [len(json.dumps(item, ensure_ascii=False).encode("utf-8")) for item in results]
    out, total = list(results), sum(sizes)
    for i in sorted(
        range(len(out)), key=lambda i: (out[i].get("tool") == "plan_soil_sampling", -sizes[i])
    ):
        if total <= _MAX_ANSWER_BYTES:
            break
        out[i] = for_model(out[i])
        total += len(json.dumps(out[i], ensure_ascii=False).encode("utf-8")) - sizes[i]
    return out


def sanitize_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    """Allowlist fields, strip HTML/zero-width, cap size, tag source. Never raises."""
    if not isinstance(result, dict):
        return {"outcome": "sanitized_non_dict_result", "data": None, "_sanitized": True}
    out = {k: _scrub(v) for k, v in result.items() if k in _ALLOWED_RESULT_KEYS}
    restored = _restore_zone_geometries(result.get("tool"), result.get("data"), out.get("data"))
    # size cap on the serialized payload (defence against oversized/poisoned results).
    out = _within_budget(out, _MAX_KEPT_BYTES, restored)
    out["_sanitized"] = True
    out["_source"] = "governed_tool"
    return out
