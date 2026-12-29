"""Farm choices narrow server capabilities. These views never confer write permission."""

import os

from core.authorization import Permission
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from api.crop_stress_memory_service import reviewed_memory
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from shared.agronomy.agronomic_settings import enabled_links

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
