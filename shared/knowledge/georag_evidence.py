"""Spatial scope and retrieval contract for decision-preview annotations.

Retrieval stays owned by ``core.rag.production_qdrant`` / ``services/rag-retrieval`` (tenant
scoped, provenance-checked, annotation-only). This module adds only what retrieval lacks:
a field/geometry scope check on the annotations it returned, and a fail-closed envelope the
unified decision can carry. It never computes a recommendation, never raises an annotation
to evidence, and grants no execution authority. Missing, unscoped, foreign or unprovenanced
annotations are rejected with a reason, never completed by guessing.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any

import httpx

from shared.security.tenant_assertion_headers import (
    TenantAssertionError,
    tenant_assertion_headers,
)

SCHEMA = "sahool.georag_evidence.v1"
GLOBAL_REFERENCE_TENANT = "__global__"
_PROVENANCE = ("source_uri", "source_revision", "content_digest")
_UNAVAILABLE = "georag_retrieval_unavailable"
_SEARCH_PATH = "/v1/search"
# F180-N06 (ADR-0053): rag-retrieval no longer lets the shared service token choose the tenant.
# The platform signs the W0-05 tenant assertion for the tenant it verified, one per request.
_ASSERTION_SERVICE = "sahool-platform"


def _signed_tenant_headers(tenant_id: str) -> dict[str, str] | None:
    """Fresh assertion headers for one search, ``{}`` when no key is configured (the receiver's
    development mode), ``None`` when the configured key or tenant cannot sign."""
    key = os.getenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY", "")
    if not key:
        return {}
    try:
        return tenant_assertion_headers(
            key=key,
            key_id=os.getenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY_ID", "current"),
            service=_ASSERTION_SERVICE,
            tenant_id=tenant_id,
            method="POST",
            path=_SEARCH_PATH,
        )
    except TenantAssertionError:
        return None


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _coords_finite(node: Any) -> bool:
    if isinstance(node, (list, tuple)):
        return all(_coords_finite(n) for n in node)
    return isinstance(node, (int, float)) and not isinstance(node, bool) and math.isfinite(node)


def parse_geometry(geom: Any):
    """GeoJSON Polygon/MultiPolygon → valid non-empty shapely geometry, else None."""
    if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
        return None
    try:
        # Untrusted coordinate trees can exceed Python recursion or float limits.
        if not _coords_finite(geom.get("coordinates")):
            return None
        from shapely.geometry import shape

        g = shape(geom)
    except Exception:  # noqa: BLE001 — any malformed geometry is simply invalid
        return None
    if g.is_empty or not g.is_valid or g.area <= 0:
        return None
    return g


def geometry_digest(geom: Any) -> str | None:
    return _digest(geom) if parse_geometry(geom) is not None else None


def _nonblank_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _reject(ann: dict, reason: str) -> dict:
    chunk_id = ann.get("chunk_id") if isinstance(ann, dict) else None
    return {"chunk_id": chunk_id if _nonblank_string(chunk_id) else None, "reason": reason}


def _classify(
    ann: Any, tenant_id: str, field_id: str, field_geom, zone_id: str | None
) -> tuple[str | None, str]:
    """→ (rejection reason | None, spatial_match)."""
    if not isinstance(ann, dict):
        return "annotation_malformed", ""
    if ann.get("decision_authority") != "none" or ann.get("verified") is not False:
        return "annotation_claims_authority", ""
    ann_tenant = ann.get("tenant_id")
    is_global = ann_tenant == GLOBAL_REFERENCE_TENANT
    if not is_global and ann_tenant != tenant_id:
        return "tenant_scope_mismatch", ""
    if any(not _nonblank_string(ann.get(k)) for k in ("chunk_id", "document_id")):
        return "annotation_identity_invalid", ""
    if any(not _nonblank_string(ann.get(k)) for k in _PROVENANCE):
        return "provenance_incomplete", ""
    # RetrievedAnnotation carries the original full KnowledgeChunk text and its SHA-256.
    # Bind the decision's annotation to that content, not merely to a non-empty digest.
    # This proves consistency, not independent source authenticity or legal authority.
    if not _nonblank_string(ann.get("text")):
        return "annotation_content_invalid", ""
    try:
        content_digest = hashlib.sha256(ann["text"].encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return "annotation_content_invalid", ""
    if ann["content_digest"] != content_digest:
        return "annotation_content_digest_mismatch", ""
    if ann.get("field_id") is not None and ann["field_id"] != field_id:
        return "field_scope_mismatch", ""
    scope = ann.get("spatial_scope")
    if scope is not None and not isinstance(scope, dict):
        return "spatial_scope_invalid", ""
    if not scope:
        if is_global:
            return None, "general_reference"
        return "spatial_scope_missing", ""
    if scope.get("field_id") is not None and scope["field_id"] != field_id:
        return "field_scope_mismatch", ""
    annotation_zone = scope.get("zone_id")
    if annotation_zone is not None and (
        not isinstance(annotation_zone, str)
        or not annotation_zone.strip()
        or annotation_zone != zone_id
    ):
        return "zone_scope_mismatch", ""
    if scope.get("geometry") is not None:
        if field_geom is None:
            return "field_geometry_invalid", ""
        g = parse_geometry(scope["geometry"])
        if g is None:
            return "annotation_geometry_invalid", ""
        if not g.relate_pattern(field_geom, "T********"):
            return "geometry_disjoint", ""
        return None, "geometry_intersects"
    if scope.get("field_id") == field_id:
        return None, "field_id"
    return "spatial_scope_missing", ""


def scope_annotations(
    annotations: list[Any] | None,
    *,
    tenant_id: str,
    field_id: str,
    field_geometry: Any,
    zone_id: str | None = None,
    retrieval_error: str | None = None,
) -> dict[str, Any]:
    field_geom = parse_geometry(field_geometry)
    admitted: list[dict] = []
    rejected: list[dict] = []
    reasons: list[str] = []
    if retrieval_error:
        reasons.append(retrieval_error)
    if field_geom is None:
        reasons.append("field_geometry_invalid")
    for ann in annotations or []:
        why, match = _classify(ann, tenant_id, field_id, field_geom, zone_id)
        if why:
            rejected.append(_reject(ann, why))
        else:
            admitted.append({**ann, "spatial_match": match})
    if not annotations and not retrieval_error:
        reasons.append("no_annotations")
    if annotations and not admitted:
        reasons.append("no_annotation_in_scope")
    spatial = field_geom is not None and any(
        ann["spatial_match"] != "general_reference" for ann in admitted
    )
    if admitted and not spatial and field_geom is not None:
        reasons.append("no_spatial_annotation")
    body = {
        "schema": SCHEMA,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "zone_id": zone_id,
        "field_geometry_digest": geometry_digest(field_geometry),
        "status": "evidence_available" if spatial and not retrieval_error else "evidence_required",
        "annotations": admitted,
        "rejected": rejected,
        "reason_codes": sorted(set(reasons)),
        "decision_authority": "none",
        "direct_execution_permitted": False,
        "annotation_only": True,
    }
    return {**body, "evidence_digest": _digest(body)}


def envelope_valid(envelope: Any) -> bool:
    """Check shape and content consistency, not source authentication."""
    if not isinstance(envelope, dict) or envelope.get("schema") != SCHEMA:
        return False
    body = {k: v for k, v in envelope.items() if k != "evidence_digest"}
    return (
        envelope.get("evidence_digest") == _digest(body)
        and envelope.get("decision_authority") == "none"
        and envelope.get("direct_execution_permitted") is False
        and envelope.get("annotation_only") is True
        and envelope.get("status") in ("evidence_available", "evidence_required")
        and isinstance(envelope.get("annotations"), list)
        and isinstance(envelope.get("rejected"), list)
        and isinstance(envelope.get("reason_codes"), list)
        and all(_nonblank_string(reason) for reason in envelope["reason_codes"])
    )


def envelope_annotations_valid(envelope: dict, field_geometry: Any) -> bool:
    """Recheck admitted annotations against the decision's resolved geometry.

    A recomputed envelope digest is not authority to change membership or status.
    An unavailable retrieval remains unavailable even if it includes valid annotations.
    Call only after envelope shape and the decision's tenant/field/zone binding checks.
    """
    field_geom = parse_geometry(field_geometry)
    if field_geom is None:
        return False
    spatial = False
    for ann in envelope["annotations"]:
        reason, match = _classify(
            ann, envelope["tenant_id"], envelope["field_id"], field_geom, envelope.get("zone_id")
        )
        if reason is not None or ann.get("spatial_match") != match:
            return False
        spatial |= match != "general_reference"
    if envelope["status"] == "evidence_available":
        return spatial and not envelope["reason_codes"]
    return True


def not_supplied_envelope(reason: str) -> dict[str, Any]:
    body = {
        "schema": SCHEMA,
        "status": "evidence_required",
        "annotations": [],
        "rejected": [],
        "reason_codes": [reason],
        "decision_authority": "none",
        "direct_execution_permitted": False,
        "annotation_only": True,
    }
    return {**body, "evidence_digest": _digest(body)}


def fetch_annotations(
    base_url: str | None = None,
    *,
    tenant_id: str,
    field_id: str | None,
    query: str,
    crop: str | None = None,
    region: str | None = None,
    final_k: int = 5,
    headers: dict[str, str] | None = None,
    timeout_s: float = 5.0,
) -> tuple[list[dict], str | None]:
    """POST rag-retrieval ``/v1/search``; any failure → ([], reason) — never raises."""
    if base_url is None:
        base_url = os.getenv("RAG_RETRIEVAL_URL", "http://sahool-rag-retrieval:8000")
    signed = _signed_tenant_headers(tenant_id)
    if signed is None:
        return [], _UNAVAILABLE
    try:
        response = httpx.post(
            base_url.rstrip("/") + _SEARCH_PATH,
            json={
                "tenant_id": tenant_id,
                "field_id": field_id,
                "query": query,
                "crop": crop,
                "region": region,
                "final_k": final_k,
            },
            headers={"X-Tenant-Id": tenant_id, **(headers or {}), **signed},
            timeout=timeout_s,
            follow_redirects=False,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return [], _UNAVAILABLE
    rows = payload.get("annotations") if isinstance(payload, dict) else None
    return (rows, None) if isinstance(rows, list) else ([], _UNAVAILABLE)


def fetch_scoped_annotations(
    *,
    tenant_id: str,
    field_id: str,
    field_geometry: Any,
    query: str,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Try exact field retrieval, then a bounded geometry-only fallback.

    The normal field filter cannot return tenant documents indexed solely by geometry.
    Search the same authenticated tenant without that filter only when the first search
    succeeds but supplies no spatial match. Admit only explicitly field-less geometry
    annotations, checked against the authoritative field polygon. An older retrieval
    service without explicit indexed field identity cannot supply fallback evidence.
    This is bounded retrieval, not an exhaustive spatial corpus search.
    """
    annotations, error = fetch_annotations(
        tenant_id=tenant_id, field_id=field_id, query=query, headers=headers
    )
    context = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "field_geometry": field_geometry,
    }
    evidence = scope_annotations(annotations, retrieval_error=error, **context)
    if (
        error
        or evidence["status"] == "evidence_available"
        or parse_geometry(field_geometry) is None
    ):
        return evidence

    candidates, error = fetch_annotations(
        tenant_id=tenant_id, field_id=None, query=query, headers=headers, final_k=10
    )
    if error:
        return scope_annotations(annotations, retrieval_error=error, **context)
    geometry_only = [
        row
        for row in candidates
        if isinstance(row, dict)
        and "field_id" in row
        and row["field_id"] is None
        and row.get("tenant_id") in (tenant_id, GLOBAL_REFERENCE_TENANT)
        and isinstance(row.get("spatial_scope"), dict)
        and row["spatial_scope"].get("geometry") is not None
    ]
    return scope_annotations(_unique_chunks(annotations + geometry_only), **context)


def _unique_chunks(rows: list[Any]) -> list[Any]:
    """Drop repeats of one (tenant_id, chunk_id), keeping the first occurrence's position.

    A global reference passes the exact field filter (it may lack a field dimension), so the
    unfiltered fallback can return the same chunk again; it is one piece of evidence.
    """
    seen: set[tuple[Any, Any]] = set()
    unique: list[Any] = []
    for row in rows:
        # Leave malformed IDs for _classify to reject; never hash arbitrary response objects.
        if (
            isinstance(row, dict)
            and _nonblank_string(row.get("tenant_id"))
            and _nonblank_string(row.get("chunk_id"))
        ):
            key = (row["tenant_id"], row["chunk_id"])
            if key in seen:
                continue
            seen.add(key)
        unique.append(row)
    return unique
