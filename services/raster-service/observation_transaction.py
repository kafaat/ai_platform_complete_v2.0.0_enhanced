"""Shared database transaction primitives for raster observation publication."""

import hashlib
import json
from typing import Any

PROVENANCE_PAYLOAD_KEY = "observation_payload"
PROVENANCE_DIGEST_KEY = "observation_payload_sha256"

# What of the queued observation a stored layer carries, as SQL text over ``raster_assets``.
PUBLISHED_SQL = f"""jsonb_build_object(
        'product_identity_key', provenance #> '{{{PROVENANCE_PAYLOAD_KEY},product_identity_key}}',
        'mean', provenance #> '{{{PROVENANCE_PAYLOAD_KEY},stats,mean}}')::text"""


def published(payload: Any) -> dict[str, Any] | None:
    """Which product the queued observation is of, and its mean: ``None`` when nothing was queued.

    Processing a scene again writes a new file for the same product, and the store keeps the first
    delivery of a fact it already has. A reader of that store recognises the fact by these two; the
    name of the file changes with every run."""
    if not isinstance(payload, dict):
        return None
    if "stats" in payload:
        payload = {**payload, "mean": (payload.get("stats") or {}).get("mean")}
    found = {k: payload.get(k) for k in ("product_identity_key", "mean")}
    return found if None not in found.values() else None


def payload_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


_ENQUEUE = """
    INSERT INTO raster_observation_outbox (
        tenant_id, field_id, indicator_code, product_identity_key, payload, payload_sha256
    ) VALUES ($1::uuid, $2, $3, $4, $5::jsonb, $6)
    ON CONFLICT ON CONSTRAINT raster_observation_outbox_once DO NOTHING
    RETURNING id, status
"""
_EXISTING = """
    SELECT id, status FROM raster_observation_outbox
    WHERE tenant_id = $1::uuid AND product_identity_key = $2 AND payload_sha256 = $3
"""


async def enqueue_in_transaction(conn, payload: dict[str, Any]):
    """Use the caller's tenant transaction and propagate errors."""
    tenant = str(payload["tenant_id"])
    digest = payload_sha256(payload)
    identity = payload.get("product_identity_key") or digest
    row = await conn.fetchrow(
        _ENQUEUE,
        tenant,
        payload["field_id"],
        payload["indicator"],
        identity,
        json.dumps(payload, sort_keys=True, allow_nan=False),
        digest,
    )
    if row is None:
        row = await conn.fetchrow(_EXISTING, tenant, identity, digest)
    return row
