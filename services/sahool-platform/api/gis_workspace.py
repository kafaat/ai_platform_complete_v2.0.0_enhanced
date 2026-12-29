"""Tenant-scoped editing, catalog reads and export for the GIS workspace."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from core.authorization import Permission
from fastapi import Depends, HTTPException
from fastapi.responses import Response

from api.farm_capabilities import require_gis_link
from api.farm_scope import ON_VISIBLE_RASTER, person_uuid, refuse_ungranted_field
from api.platform_runtime import UserSchema, _db_unavailable, require_permission, tenant_connection
from shared.agronomy.agronomic_settings import read_settings
from shared.gis.cloud_native_runtime import (
    export_records_to_geoparquet,
    record_from_db_row,
)


def _match(workspace_field, field):
    if workspace_field is not None and (not workspace_field.strip() or workspace_field != field):
        raise HTTPException(422, "GIS field mismatch")


async def require_workspace_link(user, field, link):
    """Authorize a single field for a command whose owner is outside this transaction."""
    async with tenant_connection(user) as conn:
        await require_gis_link(conn, user, field, link)


def _workspace(link):
    """The scoped web view opts in separately from existing STAC/OGC protocol clients."""

    async def authorize(
        workspace_field: str | None = None,
        user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
    ):
        if workspace_field is not None:
            _match(workspace_field, workspace_field)
            try:
                await require_workspace_link(user, workspace_field, link)
            except HTTPException:
                raise
            except Exception as exc:
                raise _db_unavailable("إعدادات الخريطة", exc) from exc
        return workspace_field

    return authorize


_catalog = _workspace("gis_catalog")
_analysis = _workspace("gis_analysis")


def _decoded(row):
    data = dict(row)
    for key in ("geometry", "undo_stack", "redo_stack", "viewport", "enabled_layers"):
        if key in data and isinstance(data[key], str):
            data[key] = json.loads(data[key])
    return data


async def _editor(conn, user, field, workspace_field, *, acquiring=False):
    _match(workspace_field, field)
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


def _download(payload):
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


_RASTERS = f"""SELECT id, tenant_id, field_id, scene_id, product_date, index_type, cog_url,
               cloud_pct, quality_score, resolution_m, bbox, bands, metadata
          FROM raster_registry
         WHERE {ON_VISIBLE_RASTER}"""


def _scene_preview(result):
    # A ranking needs identifiers and scores, never the asset URL or private provider metadata.
    for scene in result["ranked"]:
        scene["record"] = {
            key: scene["record"][key]
            for key in ("id", "tenant_id", "field_id", "index_type", "product_date")
        }
    return result


async def _records(conn, *, field_id: str | None, index_type: str | None, limit: int):
    rows = await conn.fetch(
        f"""
        {_RASTERS}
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
