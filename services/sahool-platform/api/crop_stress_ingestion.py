"""Canonical live-ingestion contract for Crop Intelligence stress events.

This adapter accepts only already-derived stress products.  It does not infer
severity from raw weather, raster values, or booleans.  Missing or malformed
signals are rejected so persistence never manufactures agronomic evidence.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from api.crop_stress_store import append_stress_event

_ALLOWED_PRODUCT_SCHEMAS = {
    "canonical_stress_product.v1",
    "weather_stress_product.v1",
    "water_stress_product.v1",
    "vegetation_stress_product.v1",
}
_ALLOWED_TYPES = {"water", "heat", "cold", "nutrient", "disease"}


def _finite_severity(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        return None
    return value


def normalize_stress_product(product: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a canonical upstream stress product into durable events.

    Required product fields: schema, source_service, product_id,
    product_version, observed_at, and stress_signals[].  Each signal must carry
    an explicit type and numeric severity in [0,1].
    """
    schema = str(product.get("schema") or "")
    if schema not in _ALLOWED_PRODUCT_SCHEMAS:
        raise ValueError("unsupported stress product schema")
    source_service = str(product.get("source_service") or "").strip()
    product_id = str(product.get("product_id") or "").strip()
    product_version = str(product.get("product_version") or "").strip()
    observed_at = product.get("observed_at")
    if not source_service or not product_id or not product_version or not observed_at:
        raise ValueError("stress product provenance is incomplete")

    signals = product.get("stress_signals")
    if not isinstance(signals, list) or not signals:
        raise ValueError("stress_signals must be a non-empty list")

    normalized: list[dict[str, Any]] = []
    for index, signal in enumerate(signals):
        if not isinstance(signal, dict):
            raise ValueError(f"stress signal {index} must be an object")
        kind = str(signal.get("type") or "").lower()
        severity = _finite_severity(signal.get("severity"))
        if kind not in _ALLOWED_TYPES or severity is None:
            raise ValueError(f"stress signal {index} is invalid")
        evidence_id = signal.get("evidence_id") or f"{source_service}:{product_id}:{index}"
        normalized.append(
            {
                "type": kind,
                "severity": severity,
                "observed_at": signal.get("observed_at") or observed_at,
                "evidence_id": str(evidence_id),
                "source_service": source_service,
                "source_product_id": product_id,
                "source_version": product_version,
                "payload": {
                    "product_schema": schema,
                    "quality_status": product.get("quality_status"),
                    "signal": signal,
                    "product_provenance": product.get("provenance") or {},
                },
            }
        )
    return normalized


async def ingest_stress_product(
    conn: Any,
    *,
    tenant_id: UUID,
    field_id: str,
    season_id: str,
    product: dict[str, Any],
) -> dict[str, Any]:
    """Persist all explicit stress signals from one canonical product."""
    events = normalize_stress_product(product)
    persisted = 0
    deduplicated = 0
    keys: list[str] = []
    for event in events:
        result = await append_stress_event(
            conn,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            event=event,
        )
        persisted += int(result["persisted"])
        deduplicated += int(result["deduplicated"])
        keys.append(result["dedup_key"])
    return {
        "status": "ingested",
        "accepted_signals": len(events),
        "persisted": persisted,
        "deduplicated": deduplicated,
        "dedup_keys": keys,
        "source_service": product["source_service"],
        "source_product_id": product["product_id"],
    }


def _approved(raw):
    path = os.environ.get("SAHOOL_STRESS_APPROVALS_FILE")
    if not path:
        raise PermissionError("no server approvals")
    digest = hashlib.sha256(raw).hexdigest()
    approval = json.loads(Path(path).read_bytes()).get(digest)
    if not isinstance(approval, dict) or not str(approval.get("approval_id") or "").strip():
        raise PermissionError("unapproved product")
    product = json.loads(raw)
    for key in ("tenant_id", "field_id", "season_id", "source_service", "product_version"):
        if (
            not isinstance(product.get(key), str)
            or not product[key].strip()
            or product[key] != approval.get(key)
        ):
            raise PermissionError("approval scope mismatch")
    if (
        product.get("quality_status") != "final"
        or product.get("partial", False) is not False
        or product.get("unit") != "ratio"
        or product.get("kind") != "observation"
    ):
        raise ValueError("requires a complete final observed ratio")
    return product, digest, approval["approval_id"]


def _observed(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None or at > datetime.now(UTC):
        raise ValueError("requires timestamped historical evidence")
    return at.astimezone(UTC)


async def import_product(conn, raw):
    """Persist an approved historical observation, its rebuilt snapshot and the outbox atomically."""
    product, digest, approval = _approved(raw)
    from api.crop_stress_memory_service import rebuild_stress_memory_snapshot
    from api.idempotency import request_digest
    from api.persisted_canonical_repositories import _EMIT_PROJECTION_SQL

    tenant = UUID(product["tenant_id"])
    field, season = product["field_id"], product["season_id"]
    scope = dict(tenant_id=tenant, field_id=field, season_id=season)
    signals = normalize_stress_product(product)
    at = _observed(product["observed_at"])
    if not isinstance(product["product_id"], str) or not product["product_id"].strip():
        raise ValueError("invalid product identifier")
    evidence = set()
    for item in product["stress_signals"]:
        key = item.get("evidence_id")
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in evidence
            or item.get("unit", "ratio") != "ratio"
            or item.get("quality_status", "final") != "final"
            or _observed(item.get("observed_at", product["observed_at"])) != at
        ):
            raise ValueError("requires distinct, contemporaneous final evidence")
        evidence.add(key)

    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        row = await conn.fetchrow(
            "SELECT sowing_date,season_end,status FROM seasons WHERE tenant_id=$1 AND field_id=$2 "
            "AND season_id=$3 FOR UPDATE",
            tenant,
            field,
            season,
        )
        if (
            not row
            or not row["sowing_date"]
            or row["status"] == "planned"
            or (row["status"] == "closed" and not row["season_end"])
            or at.date() < row["sowing_date"]
            or (row["season_end"] and at.date() > row["season_end"])
        ):
            raise ValueError("observation outside the registered season")

        # Reject mixed legacy history instead of silently interpreting its quality.
        history = await conn.fetchrow(
            "SELECT max(observed_at) AS latest, count(*) FILTER (WHERE "
            "payload#>>'{product_provenance,intake}' IS DISTINCT FROM 'reviewed.v1' OR "
            "payload->>'quality_status' IS DISTINCT FROM 'final') AS unreviewed "
            "FROM crop_stress_events WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3",
            tenant,
            field,
            season,
        )
        if history["unreviewed"]:
            raise ValueError("legacy history requires review")
        prior = await conn.fetch(
            "SELECT payload#>>'{product_provenance,digest}' AS digest FROM crop_stress_events "
            "WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3 AND "
            "((source_service=$4 AND source_product_id=$5) OR evidence_id=ANY($6::text[]))",
            tenant,
            field,
            season,
            product["source_service"],
            product["product_id"],
            list(evidence),
        )
        if prior and (len(prior) != len(signals) or any(r["digest"] != digest for r in prior)):
            raise ValueError("product identity or evidence reused with different content")
        product["provenance"] = {
            "intake": "reviewed.v1",
            "approval_id": approval,
            "digest": digest,
            "unit": "ratio",
            "field_id": field,
            "season_id": season,
            "upstream": product.get("provenance"),
        }
        result = await ingest_stress_product(conn, **scope, product=product)
        if result["persisted"] != (0 if prior else len(signals)):
            raise ValueError("inconsistent stress intake")
        as_of = max(at, history["latest"] or at)
        rebuilt = await rebuild_stress_memory_snapshot(conn, **scope, as_of=as_of)
        request_id = str(uuid5(NAMESPACE_URL, "reviewed-stress:" + digest))
        if result["persisted"]:
            event_id = await conn.fetchval(
                _EMIT_PROJECTION_SQL,
                "agronomy.stress.ingested",
                field,
                tenant,
                json.dumps(
                    dict(
                        request_id=request_id,
                        season_id=season,
                        snapshot_digest=request_digest(rebuilt["snapshot"]),
                    )
                ),
                None,
                at,
            )
            if not event_id:
                raise RuntimeError("missing stress outbox event")
        return dict(request_id=request_id, receipt=result, **rebuilt)
