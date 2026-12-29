"""Private, request-scoped observation summaries. No global graph or vector writes."""

from __future__ import annotations

from collections import Counter

from shared.ai.structured_advisory import (
    AdvisoryRejected,
    digest,
    evidence_fingerprint,
    fact_catalog,
)

# Only completed operation types from the platform event catalogue, never intent or free text.
_COMPLETED = {
    "operation.irrigation.completed": "irrigation",
    "operation.planting.completed": "planting",
    "operation.harvest.completed": "harvest",
    "operation.pesticide.applied": "pesticide",
    "operation.fertilizer.applied": "fertilizer",
    "IRRIGATION_COMPLETED": "irrigation",
    "PLANTING_COMPLETED": "planting",
    "HARVEST_COMPLETED": "harvest",
    "PESTICIDE_APPLIED": "pesticide",
    "FERTILIZER_APPLIED": "fertilizer",
}


def _operations(pack, field_id, tenant_id, evidence_ids):
    ops = pack.get("operations_timeline")
    if not isinstance(ops, dict) or ops.get("available") is not True:
        return None
    total, events = ops.get("total"), ops.get("events")
    if type(total) is not int or not isinstance(events, list) or not 0 < len(events) <= total:
        return None
    receipt = f"field-memory:{field_id}:events:{total}"
    if receipt not in evidence_ids:
        return None
    seen = {}
    for item in events[:300]:
        if not isinstance(item, dict):
            continue
        if (
            item.get("field_id", field_id) != field_id
            or item.get("tenant_id", tenant_id) != tenant_id
        ):
            return None
        key, kind = item.get("event_id"), item.get("event_type")
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(kind, str)
            or kind not in _COMPLETED
        ):
            continue
        if key in seen and seen[key] != _COMPLETED[kind]:
            return None
        seen[key] = _COMPLETED[kind]
    if seen:
        return {
            "relation": "has_recorded_operations",
            "visible_counts": dict(Counter(seen.values())),
            "source": receipt,
            "set_digest": digest(seen),
        }
    return None


def build_field_view(state, *, tenant_id, field_id, evidence_ids, history):
    """Call only for current, authorized, owner-loaded chat. No causal inference."""
    if not field_id or not isinstance(state, dict):
        return None
    pack = state.get("ai_context_pack")
    if (
        not isinstance(pack, dict)
        or pack.get("field_id") != field_id
        or pack.get("tenant_id") != tenant_id
        or state.get("tenant_id", tenant_id) != tenant_id
    ):
        return None
    try:
        catalog = fact_catalog(state, field_id=field_id)
        fingerprint = evidence_fingerprint(state, field_id=field_id)
    except (AdvisoryRejected, ValueError, TypeError):
        return None
    if not catalog:
        return None
    # Keep only path, product and digest. Values stay in the canonical snapshot and
    # require the existing, separately revalidated structured answer path to surface.
    groups = {}
    for path, fact in catalog.items():
        product = path.split("/")[1]
        record = groups.setdefault(product, {"source": fact["product_digest"], "paths": []})
        record["paths"].append(path)
    edges = [{"relation": "has_observation", "product": p, **data} for p, data in groups.items()]
    season = state.get("season_id")
    if isinstance(season, str) and season.strip() and len(season) <= 128:
        edges.append({"relation": "has_current_season", "season_id": season})
    if operations := _operations(pack, field_id, tenant_id, evidence_ids):
        edges.append(operations)
    # The outcome owner aggregates field history, not a particular season or operation.
    if (
        history
        and history.get("field_id") == field_id
        and history.get("evidence_id") in evidence_ids
        and history.get("scope") == "field_history"
    ):
        edges.append({"relation": "has_outcome_history", "source": history["evidence_id"]})
    body = {
        "schema": "sahool.field_evidence.v1",
        "scope": "field",
        "edges": edges,
        "evidence_fingerprint": fingerprint,
        "causal_claim_permitted": False,
    }
    return {
        **body,
        "state_digest": state["state_digest"],
        "evidence_id": "field-view:" + digest([tenant_id, field_id, body]),
    }
