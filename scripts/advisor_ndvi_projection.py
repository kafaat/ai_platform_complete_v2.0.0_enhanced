"""Project one independently re-read, observed CDSE mean via the v307 owner.

Called only by advisor_field_sync --apply --project-ndvi after authorized
registration. No user-provided measurements, role changes or direct writes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import UTC, date, datetime
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

# Pinned by migrations/v307_r27_owner_write_functions.sql (R31).
ACCESS = """
SELECT CASE
 WHEN actor.rolname = 'sahool_platform'
  AND caller.oid IS NOT NULL AND NOT caller.rolsuper AND NOT caller.rolbypassrls
  AND pg_catalog.has_function_privilege(caller.oid, p.oid, 'EXECUTE')
  AND CASE WHEN current_setting('server_version_num')::int >= 160000
           THEN pg_catalog.pg_has_role(actor.oid, caller.oid, 'SET')
           ELSE pg_catalog.pg_has_role(actor.oid, caller.oid, 'MEMBER')
      END
 THEN 'scoped'
 WHEN pg_catalog.has_function_privilege(actor.oid, p.oid, 'EXECUTE') THEN 'direct'
END
 FROM pg_catalog.pg_proc p
 JOIN pg_catalog.pg_roles owner ON owner.oid = p.proowner
 JOIN pg_catalog.pg_roles actor ON actor.rolname = current_user
 LEFT JOIN pg_catalog.pg_roles caller ON caller.rolname = 'sahool_r27_call_platform'
 WHERE p.oid = pg_catalog.to_regprocedure(
   'public.write_imagery_automation_fields_vegetation(text,float8,date)')
 AND actor.rolname IN ('sahool_app', 'sahool_platform')
 AND NOT actor.rolsuper AND NOT actor.rolbypassrls AND session_user = current_user
 AND owner.rolname = 'sahool_r27_owner_imagery' AND NOT owner.rolsuper AND NOT owner.rolbypassrls
 AND p.prosecdef AND p.prokind = 'f'
 AND p.proconfig = ARRAY['search_path=pg_catalog, public, pg_temp']
 AND pg_catalog.md5(p.prosrc) = '55e5a15147585b46888795dbc3b49fe7'
 AND pg_catalog.row_security_active('public.imagery_automation_fields'::regclass)
"""
WRITE = "SELECT public.write_imagery_automation_fields_vegetation($1::text,$2::float8,$3::date)"


def require(ok, code):
    if not ok:
        raise RuntimeError(code)


def selectors(tenant, field, scene, acquired):
    require(
        str(UUID(tenant)) == tenant and re.fullmatch(r"[A-Za-z0-9_-]{1,50}", field), "bad_scope"
    )
    require(re.fullmatch(r"cdse:sh:[0-9]+", scene), "bad_scene")
    require(
        type(acquired) is date and 0 <= (datetime.now(UTC).date() - acquired).days <= 5,
        "stale_scene",
    )


def finite(value, low, high):
    return type(value) in (int, float) and low <= value <= high


async def observe(client, tenant, field, scene, acquired):
    selectors(tenant, field, scene, acquired)
    require(
        client.raster_service_url() == "http://sahool-raster-service:8001"
        and client.raster_service_headers(tenant_id=tenant).get("X-Agent-Token"),
        "local_authenticated_raster_required",
    )
    data = await client.get_indicator_grid(
        field, tenant_id=tenant, index="ndvi", date="latest", grid=16, timeout_s=15
    )
    require(
        client.observed_indicator_product(data, field_id=field, index="ndvi")
        and data.get("tenant_id", tenant) == tenant,
        "unobserved_product",
    )
    grid, quality = client.indicator_grid_from_payload(data)
    product = data["indicator_product"]
    require(
        grid
        and quality
        and product.get("source") == "raster-service"
        and product.get("real_data") is True
        and product.get("estimated") is False
        and quality.get("signed_ndvi_verified") is True
        and quality.get("scene_id") == scene
        and quality.get("acquisition_date") == acquired.isoformat()
        and quality.get("qa_mask_version")
        in {"cdse-native-scl-datamask/2", "cdse-native-scl-datamask/3"}
        and re.fullmatch(
            r"cdse-evalscript-sha256:[0-9a-f]{64}", quality.get("algorithm_version", "")
        )
        and finite(quality.get("cloud_pct"), 0, 100)
        and all(
            finite(quality.get(k), 0, 1) and quality[k] > 0
            for k in ("coverage_ratio", "valid_pixel_ratio")
        ),
        "unverified_cdse_scene",
    )
    revision = (data.get("grid_identity") or {}).get("geometry_revision")
    mean = (data.get("stats") or {}).get("mean")
    require(
        type(revision) is int
        and revision >= 0
        and data.get("stats_basis") == "source_pixels"
        and finite(mean, -1, 1)
        and mean == quality.get("source_pixel_mean"),
        "source_pixels_or_revision_missing",
    )
    return revision, mean


def _projection_is_current(row, scene, acquired, revision, mean):
    require(row and row["revision"] == revision, "field_or_geometry_mismatch")
    last = row["last_image_date"]
    require(
        last is None
        or last < acquired
        or (last == acquired and row["last_image_id"] in {None, scene}),
        "newer_or_conflicting_scene",
    )
    previous, value = row["last_ndvi_date"], row["last_ndvi_mean"]
    require((previous is None) == (value is None), "partial_existing_measurement")
    if previous is None:
        return False
    require(previous <= acquired, "newer_measurement")
    if previous < acquired:
        return False
    require(value == mean, "conflicting_measurement")
    return True


def _verify_projection_readback(before, after, acquired, revision, mean):
    require(
        after
        and after["revision"] == revision
        and after["last_ndvi_date"] == acquired
        and after["last_ndvi_mean"] == mean
        and all(after[key] == before[key] for key in ("last_image_id", "last_image_date")),
        "projection_readback_failed",
    )


async def project(conn, tenant, field, scene, acquired, revision, mean):
    from api.imagery_automation import imagery_automation, read_ndvi_projection_state

    selectors(tenant, field, scene, acquired)
    require(type(revision) is int and revision >= 0 and finite(mean, -1, 1), "invalid_observation")
    async with conn.transaction(isolation="serializable"):
        await conn.execute("SET LOCAL search_path = pg_catalog")
        await conn.execute("SET LOCAL lock_timeout = '3s'")
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
        access = await conn.fetchval(ACCESS)
        require(access in {"direct", "scoped"}, "owner_function_or_role_unavailable")
        row = await read_ndvi_projection_state(conn, tenant, field)
        if _projection_is_current(row, scene, acquired, revision, mean):
            return "already_current"
        if access == "scoped":
            await imagery_automation._execute_as_imagery_caller(conn, WRITE, field, mean, acquired)
        else:
            await conn.fetchval(WRITE, field, mean, acquired)
        after = await read_ndvi_projection_state(conn, tenant, field)
        _verify_projection_readback(row, after, acquired, revision, mean)
    return "projected"


def local_dsn(dsn):
    target = urlsplit(dsn)
    opts = dict(parse_qsl(target.query, strict_parsing=True))
    require(
        target.scheme in {"postgres", "postgresql"}
        and target.hostname == "sahool-postgres"
        and target.port in (None, 5432)
        and target.path == "/sahool"
        and target.username in {"sahool_app", "sahool_platform"}
        and not target.fragment
        and opts.keys() <= {"sslmode", "sslrootcert"}
        and opts.get("sslmode") == "verify-full",
        "local_app_database_required",
    )
    return dsn


async def main():
    import asyncpg
    from api import raster_service_client

    data = json.load(sys.stdin)
    require(
        set(data) == {"tenant_id", "field_id", "scene_id", "acquisition_date"}, "selectors_only"
    )
    keys = (
        data["tenant_id"],
        data["field_id"],
        data["scene_id"],
        date.fromisoformat(data["acquisition_date"]),
    )
    dsn = local_dsn(os.environ["DATABASE_URL"])
    # The service credential stays inside this process and its fixed Compose network.
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "sahool-raster-service"
    revision, mean = await observe(raster_service_client, *keys)
    conn = await asyncpg.connect(dsn, command_timeout=10, statement_cache_size=0, timeout=8)
    try:
        outcome = await project(conn, *keys, revision, mean)
    finally:
        await conn.close()
    print(json.dumps({"result": outcome}))


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(main(), timeout=60))
    except RuntimeError as exc:
        if str(exc) != "owner_function_or_role_unavailable":
            raise
        print(json.dumps({"result": "owner_function_or_role_unavailable"}))
