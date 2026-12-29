"""Farm choices narrow server capabilities. These views never confer write permission."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from core.authorization import Permission
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response

from api.farm_scope import (
    ON_VISIBLE_RASTER,
    allowed_on_server_farm,
    person_uuid,
    refuse_ungranted_field,
    require_server_farm_scope,
)
from api.persisted_canonical_repositories import decode_jsonb
from shared.agronomy.agronomic_settings import FARM_LINKS, read_settings
from shared.gis.cloud_native_runtime import export_records_to_geoparquet, record_from_db_row


async def enabled_links(conn, tenant, field, names=FARM_LINKS):
    bad = set()
    settings = await read_settings(conn, tenant, field, ["links." + n for n in names], broken=bad)
    return {
        n: "links." + n not in bad and settings.get("links." + n, FARM_LINKS[n][1]) == 1
        for n in names
    }


GIS_PERMISSIONS = {
    "gis_catalog": Permission.RECOMMENDATION_VIEW,
    "gis_analysis": Permission.RECOMMENDATION_VIEW,
    "gis_export": Permission.FIELD_EDIT,
    "gis_edit": Permission.FIELD_EDIT,
    "gis_cog": Permission.FIELD_EDIT,
}


def gis_allowed(user, farm, link):
    return all(
        allowed_on_server_farm(user, permission, farm)
        for permission in {
            Permission.FIELD_VIEW,
            Permission.RECOMMENDATION_VIEW,
            GIS_PERMISSIONS[link],
        }
    )


async def require_gis_link(conn, user, field, link):
    tenant = str(user.tenant_id)
    await require_server_farm_scope(conn, user)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        tenant,
        field,
    )
    if not farm or not allowed_on_server_farm(user, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field unavailable")
    if (
        not gis_allowed(user, farm, link)
        or not (await enabled_links(conn, tenant, field, [link]))[link]
    ):
        raise HTTPException(403, "GIS operation unavailable")


async def export_field(conn, user, field, workspace_field):
    """Preserve legacy single-field exports without allowing a farm opt-out bypass."""
    match_workspace_field(workspace_field, field)
    if not field.strip():
        raise HTTPException(422, "field_id required for export")
    await require_server_farm_scope(conn, user)
    row = await conn.fetchrow(
        """SELECT field_id, farm_id, name, crop, area_ha, ST_AsGeoJSON(geom)::json AS geometry
             FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE""",
        str(user.tenant_id),
        field,
    )
    if row is None:
        raise HTTPException(404, "field unavailable")
    if row["farm_id"] is None:
        # A legacy field has no farm whose grant or opt-in could authorize the
        # workspace. Only a tenant-wide owner may use the original direct API.
        if (
            workspace_field is not None
            or not user.farm_access_all
            or not gis_allowed(user, None, "gis_export")
        ):
            raise HTTPException(404, "field unavailable")
    else:
        await require_gis_link(conn, user, field, "gis_export")
    data = decode_gis_row(row)
    data.pop("farm_id")
    return data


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
    # The import's atomic event binds this snapshot, not just a reused set of observation ids.
    from api.idempotency import request_digest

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


async def field_integrations(conn, user, field, season=None, device=None):
    tenant = str(user.tenant_id)
    await require_server_farm_scope(conn, user)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        tenant,
        field,
    )
    if not farm or not allowed_on_server_farm(user, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field unavailable")
    links = await enabled_links(conn, tenant, field)
    links["salinity"] &= os.getenv("SAHOOL_WATER_QUALITY_PROJECTIONS") == "1"
    links["leases"] = bool(
        links["leases"]
        and device
        and allowed_on_server_farm(user, Permission.DEVICE_MANAGE, farm)
        and await conn.fetchval(
            "SELECT 1 FROM iot_devices WHERE tenant_id=$1::uuid AND field_id=$2 AND device_id=$3 "
            "AND status NOT IN ('retired','disabled','revoked')",
            tenant,
            field,
            device,
        )
    )
    for link in GIS_PERMISSIONS:
        links[link] &= gis_allowed(user, farm, link)
    links["graph"] &= allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, farm)
    can_confirm = links["manual"] and allowed_on_server_farm(
        user, Permission.IRRIGATION_MANAGE, farm
    )
    memory = None
    if links["stress"] and season:
        try:
            async with conn.transaction():
                memory = await reviewed_memory(conn, tenant, field, season)
        except (OSError, ValueError, AttributeError, TypeError):
            memory = None
    return JSONResponse(
        {
            "tenant_id": tenant,
            "field_id": field,
            "farm_id": farm,
            "season_id": season,
            "device_id": device,
            "links": links,
            "memory": memory,
            "can_confirm_manual": can_confirm,
        },
        headers={"Cache-Control": "private, no-store"},
    )


def match_workspace_field(workspace_field, field):
    if workspace_field is not None and (not workspace_field.strip() or workspace_field != field):
        raise HTTPException(422, "GIS field mismatch")


def decode_gis_row(row):
    data = dict(row)
    for key in ("geometry", "undo_stack", "redo_stack", "viewport", "enabled_layers"):
        if key in data and isinstance(data[key], str):
            data[key] = json.loads(data[key])
    return data


async def require_gis_editor(conn, user, field, workspace_field, *, acquiring=False):
    match_workspace_field(workspace_field, field)
    await refuse_ungranted_field(conn, user, field)
    # Retain personal drafts on farms with no workspace decision (ADR-0064).
    # Once configured, omitting the web parameter must never bypass a decision or lock.
    if workspace_field is None:
        bad = set()
        configured = await read_settings(
            conn,
            user.tenant_id,
            field,
            ["links.gis_edit"],
            broken=bad,
        )
        if not configured and not bad:
            return
    await require_gis_link(conn, user, field, "gis_edit")
    if not acquiring and not await conn.fetchval(
        "SELECT 1 FROM geometry_locks WHERE tenant_id=$1::uuid AND field_id=$2 "
        "AND locked_by=$3::uuid AND expires_at>clock_timestamp() FOR UPDATE",
        str(user.tenant_id),
        field,
        person_uuid(user.tenant_id, user.user_id),
    ):
        raise HTTPException(409, "An active lock is required")


def download_geometry(payload):
    with TemporaryDirectory(prefix="sahool-field-") as directory:
        result = export_records_to_geoparquet(payload, Path(directory) / "field.geoparquet")
        fallback = result["fallback"]
        suffix = "jsonl" if fallback else "geoparquet"
        return Response(
            Path(result["path"]).read_bytes(),
            media_type="application/x-ndjson" if fallback else "application/vnd.apache.parquet",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": f'attachment; filename="field.{suffix}"',
            },
        )


VISIBLE_RASTERS = f"""SELECT id, tenant_id, field_id, scene_id, product_date, index_type, cog_url,
               cloud_pct, quality_score, resolution_m, bbox, bands, metadata
          FROM raster_registry
         WHERE {ON_VISIBLE_RASTER}"""


def scene_preview(result):
    # A ranking needs identifiers and scores, never the asset URL or private provider metadata.
    for scene in result["ranked"]:
        scene["record"] = {
            key: scene["record"][key]
            for key in ("id", "tenant_id", "field_id", "index_type", "product_date")
        }
    return result


async def raster_records(conn, *, field_id: str | None, index_type: str | None, limit: int):
    rows = await conn.fetch(
        f"""
        {VISIBLE_RASTERS}
           AND ($1::text IS NULL OR field_id = $1)
           AND ($2::text IS NULL OR index_type = $2)
         ORDER BY product_date DESC, quality_score DESC NULLS LAST
         LIMIT $3
        """,
        field_id,
        index_type,
        limit,
    )
    return [record_from_db_row(r) for r in rows]
