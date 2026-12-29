"""Farm choices narrow server capabilities. These views never confer write permission."""
import json
import os
from pathlib import Path

from core.authorization import Permission
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.persisted_canonical_repositories import decode_jsonb
from shared.agronomy.agronomic_settings import FARM_LINKS, read_settings


async def enabled_links(conn, tenant, field, names=FARM_LINKS):
    bad = set()
    settings = await read_settings(conn, tenant, field, ["links." + n for n in names], broken=bad)
    return {n: "links." + n not in bad and settings.get("links." + n, FARM_LINKS[n][1]) == 1
            for n in names}


GIS_PERMISSIONS = {
    "gis_catalog": Permission.RECOMMENDATION_VIEW,
    "gis_analysis": Permission.RECOMMENDATION_VIEW,
    "gis_export": Permission.FIELD_EDIT,
    "gis_edit": Permission.FIELD_EDIT,
    "gis_cog": Permission.FIELD_EDIT,
}


def gis_allowed(user, farm, link):
    return all(allowed_on_server_farm(user, permission, farm) for permission in {
        Permission.FIELD_VIEW, Permission.RECOMMENDATION_VIEW, GIS_PERMISSIONS[link],
    })


async def require_gis_link(conn, user, field, link):
    tenant = str(user.tenant_id)
    await require_server_farm_scope(conn, user)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2", tenant, field,
    )
    if not farm or not allowed_on_server_farm(user, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field unavailable")
    if not gis_allowed(user, farm, link) or not (await enabled_links(conn, tenant, field, [link]))[link]:
        raise HTTPException(403, "GIS operation unavailable")


async def reviewed_memory(conn, tenant, field, season):
    """Read a scoped historical cut only while every observation still has its approval."""
    path = os.getenv("SAHOOL_STRESS_APPROVALS_FILE")
    if not path:
        return None
    approvals = json.loads(Path(path).read_bytes())
    latest = await conn.fetchrow(
        "SELECT m.snapshot, m.as_of FROM crop_stress_memory_snapshots m JOIN seasons s "
        "USING(tenant_id,field_id,season_id) WHERE m.tenant_id=$1::uuid AND m.field_id=$2 "
        "AND m.season_id=$3 ORDER BY m.as_of DESC,m.observation_count DESC,m.created_at DESC LIMIT 1",
        tenant, field, season,
    )
    if not latest:
        return None
    snapshot = decode_jsonb(latest["snapshot"], {})
    refs = snapshot.get("evidence_ids")
    if not isinstance(refs, list) or not refs or snapshot.get("status") not in ("available", "degraded"):
        return None
    rows = await conn.fetch(
        "SELECT evidence_id,source_service,source_version,payload FROM crop_stress_events "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3 AND evidence_id=ANY($4::text[])",
        tenant, field, season, refs,
    )
    if len(rows) != len(refs) or {r["evidence_id"] for r in rows} != set(refs):
        return None
    sources = set()
    for row in rows:
        payload = decode_jsonb(row["payload"], {})
        proof = payload.get("product_provenance") or {}
        grant = approvals.get(proof.get("digest"))
        if (not grant or not grant.get("approval_id") or grant["approval_id"] != proof.get("approval_id")
                or proof.get("intake") != "reviewed.v1" or payload.get("quality_status") != "final"
                or grant.get("tenant_id") != tenant or grant.get("field_id") != field
                or grant.get("season_id") != season or grant.get("source_service") != row["source_service"]
                or grant.get("product_version") != row["source_version"]):
            return None
        sources.add(row["source_service"])
    # The import's atomic event binds this snapshot, not just a reused set of observation ids.
    from api.idempotency import request_digest

    if not await conn.fetchval(
        "SELECT 1 FROM events WHERE tenant_id=$1::uuid AND entity_type='field' AND entity_id=$2 "
        "AND event_type='agronomy.stress.ingested' AND payload->>'season_id'=$3 "
        "AND payload->>'snapshot_digest'=$4 LIMIT 1", tenant, field, season, request_digest(snapshot),
    ):
        return None
    return dict(as_of=latest["as_of"].isoformat(), status=snapshot["status"],
                burden=snapshot.get("overall_burden"), observations=len(rows), sources=sorted(sources))


async def field_integrations(conn, user, field, season=None, device=None):
    tenant = str(user.tenant_id)
    await require_server_farm_scope(conn, user)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2", tenant, field,
    )
    if not farm or not allowed_on_server_farm(user, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field unavailable")
    links = await enabled_links(conn, tenant, field)
    links["salinity"] &= os.getenv("SAHOOL_WATER_QUALITY_PROJECTIONS") == "1"
    links["leases"] = bool(
        links["leases"] and device and allowed_on_server_farm(user, Permission.DEVICE_MANAGE, farm)
        and await conn.fetchval(
            "SELECT 1 FROM iot_devices WHERE tenant_id=$1::uuid AND field_id=$2 AND device_id=$3 "
            "AND status NOT IN ('retired','disabled','revoked')", tenant, field, device,
        )
    )
    for link in GIS_PERMISSIONS:
        links[link] &= gis_allowed(user, farm, link)
    links["graph"] &= allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, farm)
    can_confirm = links["manual"] and allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, farm)
    memory = None
    if links["stress"] and season:
        try:
            async with conn.transaction():
                memory = await reviewed_memory(conn, tenant, field, season)
        except (OSError, ValueError, AttributeError, TypeError):
            memory = None
    return JSONResponse({"tenant_id": tenant, "field_id": field, "farm_id": farm,
                         "season_id": season, "device_id": device, "links": links, "memory": memory,
                         "can_confirm_manual": can_confirm},
                        headers={"Cache-Control": "private, no-store"})
