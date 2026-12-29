"""Cloud-native GIS runtime API.

DB-backed endpoints for STAC, MosaicJSON, TileJSON, COG registry, GeoParquet export,
editing sessions and geometry locks.  This turns the Phase 4 facade into an executable
adapter over the durable tables from migrations v114.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path

from core.authorization import Permission
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from api import field_integrations as gis
from api.api_models import (
    BoundaryPlanRequest,
    CogRegistryRequest,
    DigitalTwinSnapshotRequest,
    EditingSessionRequest,
    LockRequest,
    ManagementZoneRequest,
    Phase6BoundaryExtractRequest,
    PrescriptionGenerateRequest,
    ProfitabilityMapRequest,
    SowingDepthZonesRequest,
    StacSearchRequest,
    UndoRedoRequest,
    YieldStabilityRequest,
    ZonesRouteRequest,
)
from api.farm_scope import person_uuid
from api.field_integrations import require_gis_link
from api.platform_runtime import UserSchema, _db_unavailable, require_permission, tenant_connection
from api.raster_service_client import register_cog_asset
from api.seed_and_practices import sowing_depth_spatial_advisory
from shared.gis.cloud_native_gis import score_scene_quality
from shared.gis.cloud_native_runtime import (
    export_records_to_geoparquet,
    mosaicjson_from_records,
    record_from_db_row,
    stac_collection,
    stac_item_from_record,
    tilejson_for_cog,
)
from shared.gis.cog_display_policy import display_for_cog
from shared.gis.cog_tile_proxy import fetch_registered_cog_tile, validate_cog_source
from shared.gis.phase5_runtime import (
    OGC_CONFORMANCE,
    STAC_CONFORMANCE,
    ai_boundary_extraction_plan,
    apply_undo_redo,
    build_scene_processing_plan,
    filter_records_for_stac,
    management_zone_summary,
    ogc_collections,
    ogc_feature_collection,
    ogc_landing_page,
    rank_scenes,
    stac_collections_response,
    stac_landing_page,
    stac_queryables,
    tile_cache_plan,
)
from shared.precision_agriculture.phase6_intelligence import (
    compose_digital_twin_snapshot,
    compute_profitability_map,
    compute_yield_stability,
    extract_boundary,
    generate_management_zones,
    generate_prescription_map,
)

router = APIRouter(prefix="/api/v1/gis/cloud-native", tags=["gis-cloud-native"])


def _workspace(link):
    """The scoped web view opts in separately from existing STAC/OGC protocol clients."""
    async def authorize(
        workspace_field: str | None = None,
        user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
    ):
        if workspace_field is not None:
            gis.match_workspace_field(workspace_field, workspace_field)
            try:
                async with tenant_connection(user) as conn:
                    await require_gis_link(conn, user, workspace_field, link)
            except HTTPException:
                raise
            except Exception as exc:
                raise _db_unavailable("إعدادات الخريطة", exc) from exc
        return workspace_field

    return authorize


_catalog = _workspace("gis_catalog")
_analysis = _workspace("gis_analysis")


@router.get("/stac")
async def stac_root(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return stac_landing_page()


@router.get("/stac/conformance")
async def stac_conformance(
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return {"conformsTo": STAC_CONFORMANCE}


@router.get("/stac/queryables")
async def get_stac_queryables(
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return stac_queryables()


@router.get("/stac/collections")
async def list_stac_collections(
    limit: int = Query(default=500, ge=1, le=2000),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=None, index_type=None, limit=limit)
        return stac_collections_response(records)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة مجموعات STAC", exc) from exc


@router.post("/stac/search")
async def stac_search_post(
    req: StacSearchRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(
                conn, field_id=req.field_id, index_type=req.index_type, limit=req.limit
            )
        records = filter_records_for_stac(
            records,
            field_id=req.field_id,
            index_type=req.index_type,
            min_quality=req.min_quality,
            max_cloud=req.max_cloud,
            bbox=req.bbox,
        )
        return {
            "type": "FeatureCollection",
            "features": [stac_item_from_record(r) for r in records],
            "numberMatched": len(records),
            "numberReturned": len(records),
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("البحث في مشاهد STAC", exc) from exc


@router.get("/scene-ranking")
async def scene_ranking(
    field_id: str | None = None,
    index_type: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    gis.match_workspace_field(workspace_field, field_id)
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=field_id, index_type=index_type, limit=limit)
        result = {"ranked": rank_scenes(records), "count": len(records)}
        return gis.scene_preview(result) if workspace_field is not None else result
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("ترتيب المشاهد", exc) from exc


@router.get("/scene-processing-plan")
async def scene_processing_plan(
    field_id: str | None = None,
    index_type: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    gis.match_workspace_field(workspace_field, field_id)
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=field_id, index_type=index_type, limit=limit)
        result = build_scene_processing_plan(records, field_id=field_id, index_type=index_type)
        return gis.scene_preview(result) if workspace_field is not None else result
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة خطة معالجة المشاهد", exc) from exc


@router.get("/tile-cache-plan")
async def get_tile_cache_plan(
    field_id: str | None = None,
    index_type: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=field_id, index_type=index_type, limit=1000)
        return tile_cache_plan(records)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة خطة تخزين البلاطات", exc) from exc


@router.get("/ogc")
async def ogc_root(
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return ogc_landing_page()


@router.get("/ogc/conformance")
async def ogc_conformance(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return {"conformsTo": OGC_CONFORMANCE}


@router.get("/ogc/collections")
async def get_ogc_collections(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return ogc_collections()


@router.get("/ogc/collections/fields/items")
async def ogc_field_items(
    limit: int = Query(default=100, ge=1, le=1000),
    field_id: str | None = None,
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    gis.match_workspace_field(workspace_field, field_id)
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                """
                SELECT field_id, name, crop, area_ha, ST_AsGeoJSON(geom)::json AS geometry
                  FROM fields
                 WHERE ($1::text IS NULL OR field_id = $1)
                 ORDER BY field_id
                 LIMIT $2
                """,
                field_id,
                limit,
            )
        return ogc_feature_collection([gis.decode_gis_row(r) for r in rows])
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة معالم الحقول", exc) from exc


@router.post("/ai-boundary/plan")
async def plan_ai_boundary_extraction(
    req: BoundaryPlanRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    gis.match_workspace_field(workspace_field, req.field_id)
    return ai_boundary_extraction_plan(
        field_id=req.field_id, input_type=req.input_type, bbox=req.bbox, model=req.model
    )


@router.post("/management-zones/summary")
async def summarize_management_zones(
    req: ManagementZoneRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return management_zone_summary(req.values, n_zones=req.n_zones)


@router.post("/editing-sessions/undo-redo")
async def editing_session_undo_redo(
    req: UndoRedoRequest,
    workspace_field: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            await gis.require_gis_editor(conn, user, req.field_id, workspace_field)
            row = await conn.fetchrow(
                """
                SELECT undo_stack, redo_stack, viewport, enabled_layers, active_tool
                  FROM geometry_editing_sessions
                 WHERE tenant_id=$1::uuid AND field_id=$2 AND user_id=$3::uuid
                """,
                str(user.tenant_id),
                req.field_id,
                person_uuid(user.tenant_id, user.user_id),
            )
            current = (
                gis.decode_gis_row(row)
                if row
                else {
                    "undo_stack": [],
                    "redo_stack": [],
                    "viewport": {},
                    "enabled_layers": [],
                    "active_tool": None,
                }
            )
            if req.action == "push" and not req.event:
                raise HTTPException(422, "event required")
            updated = apply_undo_redo(current, action=req.action, event=req.event)
            saved = await conn.fetchrow(
                """
                INSERT INTO geometry_editing_sessions
                    (tenant_id, field_id, user_id, viewport, enabled_layers, active_tool, undo_stack, redo_stack, updated_at)
                VALUES ($1::uuid, $2, $3::uuid, $4::jsonb, $5::jsonb, $6, $7::jsonb, $8::jsonb, now())
                ON CONFLICT (tenant_id, field_id, user_id)
                DO UPDATE SET undo_stack = EXCLUDED.undo_stack,
                              redo_stack = EXCLUDED.redo_stack,
                              updated_at = now()
                RETURNING field_id, undo_stack, redo_stack, updated_at
                """,
                str(user.tenant_id),
                req.field_id,
                person_uuid(user.tenant_id, user.user_id),
                json.dumps(updated.get("viewport") or {}),
                json.dumps(updated.get("enabled_layers") or []),
                updated.get("active_tool"),
                json.dumps(updated["undo_stack"]),
                json.dumps(updated["redo_stack"]),
            )
        return {
            **gis.decode_gis_row(saved),
            "can_undo": bool(updated["undo_stack"]),
            "can_redo": bool(updated["redo_stack"]),
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("تحديث سجل تحرير الهندسة", exc) from exc


@router.post("/cog-registry")
async def register_cog(
    req: CogRegistryRequest,
    workspace_field: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """Register a COG through raster-service, the owner of ``raster_registry`` (D1).

    The platform scores the scene (orchestrator/producer) and sends a write command; it
    no longer INSERTs into the raster-owned catalogue. The response shape is unchanged:
    the STAC item is built from the row raster-service actually persisted.
    """
    quality = score_scene_quality(
        cloud_pct=req.cloud_pct,
        shadow_pct=req.shadow_pct,
        nodata_pct=req.nodata_pct,
        haze_pct=req.haze_pct,
        resolution_m=req.resolution_m,
    )
    if not req.field_id:
        raise HTTPException(
            status_code=422,
            detail="field_id مطلوب: كتالوج الراستر يملكه raster-service ويُفهرس بالحقل",
        )
    gis.match_workspace_field(workspace_field, req.field_id)
    try:
        async with tenant_connection(user) as conn:
            await require_gis_link(conn, user, req.field_id, "gis_cog")
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("تفويض تسجيل الراستر", exc) from exc
    validate_cog_source(req.cog_url, registration=True)
    try:
        date.fromisoformat(req.product_date)
    except ValueError as exc:
        raise HTTPException(422, "invalid product date") from exc
    payload = req.model_dump(exclude={"shadow_pct", "nodata_pct", "haze_pct"})
    payload["quality_score"] = quality.score
    payload["metadata"] = {**req.metadata, "quality": quality.__dict__}
    try:
        data = await register_cog_asset(tenant_id=str(user.tenant_id), payload=payload)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — لا تسريب لعنوان الخدمة/الاستثناء الخامّ
        raise HTTPException(
            status_code=502, detail="تعذّر تسجيل الراستر عبر raster-service"
        ) from exc
    entry = data.get("entry") if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        raise HTTPException(status_code=502, detail="raster-service لم يُعِد صفَّ الكتالوج")
    if str(entry.get("tenant_id")) != str(user.tenant_id) or entry.get("field_id") != req.field_id:
        raise HTTPException(502, "Raster acknowledgement scope mismatch")
    rec = record_from_db_row(entry)
    return {
        "registered": True,
        "quality": quality.__dict__,
        "stac_item": stac_item_from_record(rec),
    }


@router.get("/stac/search")
async def stac_search(
    field_id: str | None = None,
    index_type: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=field_id, index_type=index_type, limit=limit)
        return {
            "type": "FeatureCollection",
            "features": [stac_item_from_record(r) for r in records],
            "numberMatched": len(records),
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("البحث في مشاهد STAC", exc) from exc


@router.get("/stac/collections/{collection_id}")
async def get_collection(
    collection_id: str,
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    index_type = collection_id.removeprefix("sahool-")
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=workspace_field, index_type=index_type, limit=500)
        return stac_collection(records, index_type=index_type)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة مجموعة STAC", exc) from exc


@router.get("/mosaicjson")
async def mosaicjson(
    field_id: str | None = None,
    index_type: str | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    gis.match_workspace_field(workspace_field, field_id)
    try:
        async with tenant_connection(user) as conn:
            records = await gis.raster_records(conn, field_id=field_id, index_type=index_type, limit=limit)
        mosaic = mosaicjson_from_records(
            records, name=f"sahool-{field_id or 'tenant'}-{index_type or 'all'}"
        )
        if workspace_field is not None:
            # Scoped clients receive authenticated tile references instead of provider URLs.
            mosaic["tiles"] = {}
            for record in records:
                urls = tilejson_for_cog(record)["tiles"]
                mosaic["tiles"].setdefault(record.scene_id or record.id, []).extend(urls)
        return mosaic
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة فسيفساء الراستر", exc) from exc


@router.get("/rasters/{raster_id}/tilejson.json")
async def raster_tilejson(
    raster_id: str,
    rescale: str | None = None,
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            row = await conn.fetchrow(f"{gis.VISIBLE_RASTERS} AND id::text = $1", raster_id)
        if row is None or (workspace_field is not None and row["field_id"] != workspace_field):
            raise HTTPException(status_code=404, detail="Raster not found")
        return tilejson_for_cog(record_from_db_row(row), rescale)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة بلاطات الراستر", exc) from exc


@router.get(
    "/rasters/{raster_id}/tiles/{z}/{x}/{y}.png",
    response_class=Response,
    responses={200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def raster_cog_tile(
    raster_id: str,
    z: int,
    x: int,
    y: int,
    rescale: str | None = None,
    workspace_field: str | None = Depends(_catalog),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """Resolve the COG under tenant RLS before contacting the internal tile service."""
    try:
        async with tenant_connection(user) as conn:
            row = await conn.fetchrow(f"{gis.VISIBLE_RASTERS} AND id::text = $1", raster_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("قراءة مصدر بلاطة الراستر", exc) from exc
    if row is None or (workspace_field is not None and row["field_id"] != workspace_field):
        raise HTTPException(404, "Raster not found")
    display = display_for_cog(row["index_type"], rescale)
    content = await fetch_registered_cog_tile(
        row["cog_url"],
        z,
        x,
        y,
        base_url=os.getenv("TITILER_URL", ""),
        colormap=None if display["mode"] == "rgba" else "viridis",
        rescale=display["rescale"],
    )
    return Response(content, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.post("/editing-sessions")
async def upsert_editing_session(
    req: EditingSessionRequest,
    workspace_field: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            await gis.require_gis_editor(conn, user, req.field_id, workspace_field)
            row = await conn.fetchrow(
                """
                INSERT INTO geometry_editing_sessions
                    (tenant_id, field_id, user_id, viewport, enabled_layers, active_tool, undo_stack, redo_stack, updated_at)
                VALUES ($1::uuid, $2, $3::uuid, $4::jsonb, $5::jsonb, $6, $7::jsonb, $8::jsonb, now())
                ON CONFLICT (tenant_id, field_id, user_id)
                DO UPDATE SET viewport = EXCLUDED.viewport,
                              enabled_layers = EXCLUDED.enabled_layers,
                              active_tool = EXCLUDED.active_tool,
                              undo_stack = CASE WHEN $9 THEN EXCLUDED.undo_stack ELSE geometry_editing_sessions.undo_stack END,
                              redo_stack = CASE WHEN $10 THEN EXCLUDED.redo_stack ELSE geometry_editing_sessions.redo_stack END,
                              updated_at = now()
                RETURNING id, field_id, viewport, enabled_layers, active_tool, undo_stack, redo_stack, updated_at
                """,
                str(user.tenant_id),
                req.field_id,
                person_uuid(user.tenant_id, user.user_id),
                json.dumps(req.viewport),
                json.dumps(req.enabled_layers),
                req.active_tool,
                json.dumps(req.undo_stack),
                json.dumps(req.redo_stack),
                "undo_stack" in req.model_fields_set,
                "redo_stack" in req.model_fields_set,
            )
        return gis.decode_gis_row(row)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("حفظ جلسة تحرير الهندسة", exc) from exc


@router.post("/locks")
async def acquire_geometry_lock(
    req: LockRequest,
    workspace_field: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            await gis.require_gis_editor(conn, user, req.field_id, workspace_field, acquiring=True)
            row = await conn.fetchrow(
                """
                INSERT INTO geometry_locks (tenant_id, field_id, locked_by, locked_at, expires_at, reason)
                VALUES ($1::uuid, $2, $3::uuid, now(), now() + ($4::int || ' seconds')::interval, $5)
                ON CONFLICT (tenant_id, field_id) DO UPDATE
                    SET locked_by = EXCLUDED.locked_by,
                        locked_at = now(),
                        expires_at = EXCLUDED.expires_at,
                        reason = EXCLUDED.reason
                  WHERE geometry_locks.expires_at < now() OR geometry_locks.locked_by = EXCLUDED.locked_by
                RETURNING field_id, locked_by, locked_at, expires_at, reason
                """,
                str(user.tenant_id),
                req.field_id,
                person_uuid(user.tenant_id, user.user_id),
                req.ttl_seconds,
                req.reason,
            )
        if row is None:
            raise HTTPException(
                status_code=409, detail="Geometry is locked by another active editor"
            )
        return {"locked": True, **dict(row)}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قفل تحرير الهندسة", exc) from exc


@router.delete("/locks/{field_id}")
async def release_geometry_lock(
    field_id: str,
    workspace_field: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        async with tenant_connection(user) as conn:
            # Release only one's own lock, including after a feature is switched off.
            gis.match_workspace_field(workspace_field, field_id)
            deleted = await conn.fetchval(
                "DELETE FROM geometry_locks WHERE tenant_id=$1::uuid AND field_id=$2 AND locked_by=$3::uuid RETURNING 1",
                str(user.tenant_id),
                field_id,
                person_uuid(user.tenant_id, user.user_id),
            )
        return {"released": bool(deleted)}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("تحرير قفل الهندسة", exc) from exc


@router.post(
    "/geoparquet/export",
    responses={200: {"content": {
        media_type: {"schema": {"type": "string", "format": "binary"}}
        for media_type in ("application/vnd.apache.parquet", "application/x-ndjson")
    }}},
)
async def export_geoparquet(
    field_id: str,
    download: bool = False,
    workspace_field: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    out_dir = Path(os.getenv("GEOEXPORT_DIR", "/tmp/sahool-geoparquet")) / str(user.tenant_id)
    try:
        async with tenant_connection(user) as conn:
            gis.match_workspace_field(workspace_field, field_id)
            if not field_id:
                raise HTTPException(422, "field_id required for export")
            await require_gis_link(conn, user, field_id, "gis_export")
            rows = await conn.fetch(
                """
                SELECT field_id, name, crop, area_ha, ST_AsGeoJSON(geom)::json AS geometry
                  FROM fields
                 WHERE ($1::text IS NULL OR field_id = $1)
                 ORDER BY field_id
                """,
                field_id,
            )
        payload = [gis.decode_gis_row(r) for r in rows]
        if not payload:
            raise HTTPException(404, "field unavailable")
        if download:
            return await asyncio.to_thread(gis.download_geometry, payload)
        return await asyncio.to_thread(export_records_to_geoparquet, payload, out_dir / "fields.geoparquet")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("تصدير هندسات الحقول", exc) from exc


# ---------------- Phase 6: Precision Agriculture Intelligence ----------------


@router.post("/phase6/boundaries/extract")
async def phase6_extract_boundary(
    req: Phase6BoundaryExtractRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    gis.match_workspace_field(workspace_field, req.field_id)
    try:
        return extract_boundary(
            field_id=req.field_id,
            seed_geometry=req.seed_geometry,
            imagery_id=req.imagery_id,
            imagery_bbox=req.imagery_bbox,
            model=req.model,
            simplify_tolerance_m=req.simplify_tolerance_m,
            human_review_required=req.human_review_required,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/phase6/management-zones/generate")
async def phase6_generate_management_zones(
    req: ZonesRouteRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """``mode: sowing-depth-advisory`` (``SowingDepthZonesRequest``) reads, and draws nothing."""
    if isinstance(req, SowingDepthZonesRequest):
        return await sowing_depth_spatial_advisory(req, user)
    try:
        return generate_management_zones(
            req.samples,
            n_zones=req.n_zones,
            feature_keys=req.feature_keys,
            weights=req.weights,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/phase6/prescriptions/generate")
async def phase6_generate_prescription_map(
    req: PrescriptionGenerateRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        return generate_prescription_map(
            req.zone_features,
            crop=req.crop,
            prescription_type=req.prescription_type,
            target_yield_t_ha=req.target_yield_t_ha,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/phase6/yield-stability")
async def phase6_yield_stability(
    req: YieldStabilityRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return compute_yield_stability(req.history)


@router.post("/phase6/profitability-map")
async def phase6_profitability_map(
    req: ProfitabilityMapRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    try:
        return compute_profitability_map(
            req.zones,
            market_price_per_t=req.market_price_per_t,
            variable_costs_per_ha=req.variable_costs_per_ha,
        )
    except ValueError as exc:
        # وحدة إنتاجيّة مجهولة/متعارضة أو قيمة سالبة ⇒ 422 مُسمّى لا 500.
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/phase6/digital-twin/snapshot")
async def phase6_digital_twin_snapshot(
    req: DigitalTwinSnapshotRequest,
    workspace_field: str | None = Depends(_analysis),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    return compose_digital_twin_snapshot(
        farm=req.farm,
        fields=req.fields,
        weather=req.weather,
        soil=req.soil,
        irrigation=req.irrigation,
        equipment=req.equipment,
        economics=req.economics,
        ai=req.ai,
    )
