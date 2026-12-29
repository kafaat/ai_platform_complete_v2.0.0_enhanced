"""Application service for rebuilding durable Crop Intelligence stress memory."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from core.crop_intelligence.stress_memory import build_stress_memory

from api.crop_stress_store import load_stress_events, persist_stress_snapshot


def _as_utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def rebuild_stress_memory_snapshot(
    conn: Any,
    *,
    tenant_id: UUID,
    field_id: str,
    season_id: str,
    as_of: datetime | str,
    half_life_days: float = 7.0,
    max_age_days: float = 45.0,
) -> dict[str, Any]:
    """Load raw events, rebuild the canonical reducer, and persist a snapshot."""
    as_of_dt = _as_utc(as_of)
    since = as_of_dt - timedelta(days=max_age_days)
    events = await load_stress_events(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        since=since,
        until=as_of_dt,
    )
    source_ids = [
        event["evidence_id"] for event in events if isinstance(event.get("evidence_id"), str)
    ]
    snapshot = build_stress_memory(
        events,
        as_of=as_of_dt,
        half_life_days=half_life_days,
        max_age_days=max_age_days,
        source_ids=source_ids,
    )
    persistence = await persist_stress_snapshot(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        snapshot=snapshot,
    )
    return {
        "status": "snapshot_ready",
        "field_id": field_id,
        "season_id": season_id,
        "event_count": len(events),
        "snapshot": snapshot,
        "persistence": persistence,
    }


async def read_snapshot(conn, tenant, field, season):
    """Read the latest historical cut, including a late arrival at the same cutoff."""
    from api.persisted_canonical_repositories import decode_jsonb

    async with conn.transaction(readonly=True):
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        value = await conn.fetchval(
            "SELECT snapshot FROM crop_stress_memory_snapshots "
            "WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3 "
            "ORDER BY as_of DESC, observation_count DESC, created_at DESC LIMIT 1",
            tenant,
            field,
            season,
        )
        return decode_jsonb(value, None)


async def reviewed_memory(conn, tenant, field, season):
    """Read a scoped historical cut only while every observation still has its approval."""
    path = os.getenv("SAHOOL_STRESS_APPROVALS_FILE")
    if not path:
        return None
    from api.idempotency import request_digest
    from api.persisted_canonical_repositories import decode_jsonb

    approvals = json.loads(Path(path).read_bytes())
    latest = await conn.fetchrow(
        "SELECT m.snapshot, m.as_of FROM crop_stress_memory_snapshots m JOIN seasons s "
        "USING(tenant_id,field_id,season_id) WHERE m.tenant_id=$1::uuid AND m.field_id=$2 "
        "AND m.season_id=$3 ORDER BY m.as_of DESC,m.observation_count DESC,m.created_at DESC LIMIT 1",
        tenant,
        field,
        season,
    )
    if not latest:
        return None
    snapshot = decode_jsonb(latest["snapshot"], {})
    refs = snapshot.get("evidence_ids")
    if (
        not isinstance(refs, list)
        or not refs
        or snapshot.get("status") not in ("available", "degraded")
    ):
        return None
    rows = await conn.fetch(
        "SELECT evidence_id,source_service,source_version,payload FROM crop_stress_events "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3 AND evidence_id=ANY($4::text[])",
        tenant,
        field,
        season,
        refs,
    )
    if len(rows) != len(refs) or {r["evidence_id"] for r in rows} != set(refs):
        return None
    sources = set()
    for row in rows:
        payload = decode_jsonb(row["payload"], {})
        proof = payload.get("product_provenance") or {}
        grant = approvals.get(proof.get("digest"))
        if (
            not grant
            or not grant.get("approval_id")
            or grant["approval_id"] != proof.get("approval_id")
            or proof.get("intake") != "reviewed.v1"
            or payload.get("quality_status") != "final"
            or grant.get("tenant_id") != tenant
            or grant.get("field_id") != field
            or grant.get("season_id") != season
            or grant.get("source_service") != row["source_service"]
            or grant.get("product_version") != row["source_version"]
        ):
            return None
        sources.add(row["source_service"])
    # Require the import event for this precise snapshot.
    if not await conn.fetchval(
        "SELECT 1 FROM events WHERE tenant_id=$1::uuid AND entity_type='field' AND entity_id=$2 "
        "AND event_type='agronomy.stress.ingested' AND payload->>'season_id'=$3 "
        "AND payload->>'snapshot_digest'=$4 LIMIT 1",
        tenant,
        field,
        season,
        request_digest(snapshot),
    ):
        return None
    return dict(
        as_of=latest["as_of"].isoformat(),
        status=snapshot["status"],
        burden=snapshot.get("overall_burden"),
        observations=len(rows),
        sources=sorted(sources),
    )
