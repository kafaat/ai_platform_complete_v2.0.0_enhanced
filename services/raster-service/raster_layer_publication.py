"""Revalidate issued layer URLs against their own durable publication row."""

from __future__ import annotations

import logging
from datetime import date

import db_persist
import ndvi_revision
from fastapi import HTTPException
from raster_available_dates import utc_day
from raster_read_pool import connect as connect_read
from raster_security_context import _ownership_source_expected

logger = logging.getLogger("raster-service.publication")
PRIVATE_NO_STORE = {"Cache-Control": "private, no-store"}


async def require_native_layer_publication(layer: dict, *, tenant_id: str | None) -> None:
    """Called after tenant authorization, before reading pixels or issuing a template.

    A ready memory record cannot prove that another worker has not withdrawn its
    durable row. Match this URL's raw COG and observation identity, never the
    field/day ranking winner. An explicitly addressed ready predecessor remains
    readable. Unavailable authority is distinct from confirmed withdrawal.

    Any other producer's or index's layer is registered only once its row is stored: it must be
    ready there under its own file. One without a tenant has no row to ask for, and is left alone.
    """
    algorithm = layer.get("algorithm_version")
    native = algorithm in (ndvi_revision.LEGACY_NATIVE, ndvi_revision.SIGNED_NATIVE)
    if not native and layer.get("signed_ndvi_verified") is not True:
        cog_uri = layer.get("cog_url") or layer.get("raster_url")
        if db_persist.DATABASE_URL and layer.get("tenant_id") and layer.get("field_id") and cog_uri:
            day = utc_day(layer.get("acquisition_date"))
            if not layer.get("index") or str(layer["tenant_id"]) != tenant_id:
                raise HTTPException(404, "طبقة غير موجودة", headers=PRIVATE_NO_STORE)
            await _require_row(
                layer,
                _OWN_PRODUCT,
                tenant_id,
                layer["field_id"],
                cog_uri,
                layer["index"],
                date.fromisoformat(day) if day else None,
                layer.get("scene_id"),
                layer.get("geometry_revision"),
                layer.get("field_geometry_hash"),
                algorithm,
            )
        elif layer.get("tenant_id") and _ownership_source_expected(db_persist):
            raise HTTPException(503, "raster_lookup_failed", headers=PRIVATE_NO_STORE)
        return

    # Historical development layers can exist without a database. A signed
    # publication was persisted by its producer and must still prove that row.
    if not db_persist.DATABASE_URL:
        if (
            algorithm == ndvi_revision.LEGACY_NATIVE
            and layer.get("index") == "ndvi"
            and not _ownership_source_expected(db_persist)
        ):
            return
        raise HTTPException(
            503, "تعذّر إثبات إتاحة الطبقة — أعد المحاولة لاحقاً", headers=PRIVATE_NO_STORE
        )

    day = utc_day(layer.get("acquisition_date"))
    revision = layer.get("geometry_revision")
    geometry = layer.get("field_geometry_hash")
    cog_uri = layer.get("cog_url") or layer.get("raster_url")
    identity_valid = (
        native
        and layer.get("index") == "ndvi"
        and db_persist._valid_uuid_text(tenant_id)
        and str(layer.get("tenant_id") or "") == tenant_id
        and db_persist._valid_field_id_text(layer.get("field_id"))
        and isinstance(layer.get("scene_id"), str)
        and bool(layer["scene_id"])
        and isinstance(cog_uri, str)
        and bool(cog_uri)
        and day is not None
        and (revision is None or (type(revision) is int and revision >= 0))
        and (geometry is None or (isinstance(geometry, str) and bool(geometry)))
    )
    if not identity_valid:
        layer["asset_status"] = "stale"
        raise HTTPException(404, "طبقة غير موجودة", headers=PRIVATE_NO_STORE)

    # Build before leasing a connection: a builder failure cannot strand a pool
    # slot. The signed receipt is the same canonical gate used by field reads.
    sql = f"""SELECT EXISTS (
        SELECT 1 FROM raster_assets a
        WHERE a.tenant_id = $1::uuid AND a.field_id = $2
          AND a.index_name = 'ndvi' AND a.acquisition_date = $3::date
          AND a.scene_id = $4
          AND a.geometry_revision IS NOT DISTINCT FROM $5::integer
          AND a.field_geometry_hash IS NOT DISTINCT FROM $6::text
          AND a.algorithm_version = $7 AND a.cog_uri = $8
          AND a.asset_status = 'ready'
          AND (a.valid_pixel_ratio IS NULL OR a.valid_pixel_ratio > 0)
          AND COALESCE(a.provenance #>> '{{observation_payload,field_id}}', a.field_id) = a.field_id
          AND (a.algorithm_version <> '{ndvi_revision.SIGNED_NATIVE}'
               OR {ndvi_revision.signed_receipt_sql("a")})
    )"""
    await _require_row(
        layer,
        sql,
        tenant_id,
        layer["field_id"],
        date.fromisoformat(day),
        layer["scene_id"],
        revision,
        geometry,
        algorithm,
        cog_uri,
    )


_READY_FILE = """
    SELECT 1 FROM raster_assets a
    WHERE a.tenant_id = $1::uuid AND a.field_id = $2 AND a.cog_uri = $3
      AND a.asset_status = 'ready'
      AND (a.valid_pixel_ratio IS NULL OR a.valid_pixel_ratio > 0)
"""
_OWN_PRODUCT = f"""SELECT EXISTS ({_READY_FILE}
      AND a.index_name = $4 AND a.acquisition_date IS NOT DISTINCT FROM $5::date
      AND ($6::text IS NULL OR a.scene_id = $6)
      AND ($7::integer IS NULL OR a.geometry_revision = $7)
      AND ($8::text IS NULL OR a.field_geometry_hash = $8)
      AND ($9::text IS NULL OR a.algorithm_version = $9)
)"""


async def _require_row(layer: dict, sql: str, tenant_id: str | None, *identity) -> None:
    conn = await connect_read(db_persist.DATABASE_URL, db_persist._connect)
    if conn is None:
        raise HTTPException(
            503, "تعذّر إثبات إتاحة الطبقة — أعد المحاولة لاحقاً", headers=PRIVATE_NO_STORE
        )
    try:
        # A direct connection closes below; an ASGI pool lease resets its GUCs
        # before reuse. Session scope must survive this autocommit statement.
        await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant_id)
        published = await conn.fetchval(sql, tenant_id, *identity)
    except Exception as exc:
        logger.warning("layer publication unavailable: %s", type(exc).__name__)
        raise HTTPException(
            503, "تعذّر إثبات إتاحة الطبقة — أعد المحاولة لاحقاً", headers=PRIVATE_NO_STORE
        ) from exc
    finally:
        await conn.close()
    if not published:
        layer["asset_status"] = "stale"
        raise HTTPException(404, "طبقة غير موجودة", headers=PRIVATE_NO_STORE)
