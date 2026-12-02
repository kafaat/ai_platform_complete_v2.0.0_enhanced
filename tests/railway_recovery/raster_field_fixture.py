"""Bounded synthetic Raster field fixture; no connection creation or module output.

Source contract: kafaat/ai_platform_complete_v2.0.0_enhanced at
d22481a9de0a3d2c5a0f39ec1cc3128c2f05be41.  This is an operational helper,
not an application change or evidence of the Platform field-create HTTP path.

Read-only inventory mode::

    report = await collect_trigger_inventory(conn, summary.require)

The operator must separately review the actual catalog definitions and supply
the resulting digest.  Collecting an inventory never authorizes a write::

    await inventory_and_guard(conn, summary.require, expected_trigger_digest)
    await create_field_fixture(conn, summary.require, tenant_id, user_id,
                               farm_id, field_id, geometry, run_id)
    await verify_no_field_effects(conn, summary.require, tenant_id, field_id)

The caller supplies an already-open asyncpg-compatible connection.  Every
public async function owns a transaction or a savepoint in the caller's outer
transaction.  A surrounding caller transaction is recommended when the field
and a separately implemented synthetic Raster asset must commit together.
Only fields and field_geometry_history are inserted here.  No upsert, update,
delete, provider request, application import, or connection creation occurs.

Keep lat/lon NULL: platform_runtime._evaluate_field_alerts_persist calls
field_context._field_weather_context, which rejects absent coordinates before
any weather request.  Raster reads the Polygon from fields.geometry instead.
No imagery/weather tracking, processing job, field event, or observation outbox
entry may exist for this fixture.  The history row is append-only; do not make
cleanup delete it.  Keep providers/workers out of this synthetic acceptance.

The catalog digest is SHA-256 of UTF-8 JSON with sorted object keys, no optional
whitespace, ensure_ascii=False, and no NaN.  The document contains version=1,
the fixed four table names, and all their triggers (including internal FK
triggers), sorted by table schema/name, trigger name, function schema/name/
arguments.  Each record includes pg_get_triggerdef and pg_get_functiondef.
Neither definitions nor identifiers are returned; reports contain only the
digest and counts.  Database errors are replaced with fixed labels.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from contextlib import asynccontextmanager
from typing import Any, Callable
from uuid import UUID


Require = Callable[[bool, str], Any]
_SOURCE_SHA = "d22481a9de0a3d2c5a0f39ec1cc3128c2f05be41"
_TRIGGER_TABLES = ("field_geometry_history", "fields", "raster_assets", "raster_registry")
_RLS_TABLES = ("farms", *_TRIGGER_TABLES)
_EXPECTED_FIELD_TRIGGERS = {
    ("fields", "trg_fields_sync_geom"): ("public", "_sahool_fields_sync_geom", 23),
    ("fields", "trg_fields_geometry_integrity"): (
        "public", "sahool_enforce_fields_geometry", 23
    ),
    ("field_geometry_history", "trg_field_geometry_history_revision"): (
        "public", "sahool_next_field_geometry_revision", 7
    ),
    ("field_geometry_history", "trg_append_only_field_geometry_history"): (
        "public", "sahool_block_mutation", 27
    ),
}
# Strong references prevent connection-id reuse from inheriting another
# connection's approval.  This bounded operational process uses at most eight
# connections; forget_connection can release one explicitly.
_APPROVED: dict[int, tuple[Any, str]] = {}

_ROLE_SQL = """
SELECT current_database() AS database_name, current_user AS role_name,
       r.rolsuper, r.rolbypassrls,
       current_setting('session_replication_role') AS replication_role,
       current_setting('row_security') AS row_security
FROM pg_catalog.pg_roles r WHERE r.rolname = current_user
"""

_TABLES_SQL = """
SELECT n.nspname AS table_schema, c.relname AS table_name, c.relkind::text AS relkind,
       c.relrowsecurity, c.relforcerowsecurity
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
ORDER BY c.relname
"""

_TRIGGERS_SQL = """
SELECT n.nspname AS table_schema, c.relname AS table_name,
       t.tgname AS trigger_name, t.tgenabled::text AS enabled,
       t.tgisinternal AS is_internal, t.tgtype::integer AS trigger_type,
       pg_catalog.pg_get_triggerdef(t.oid, false) AS trigger_definition,
       pn.nspname AS function_schema, p.proname AS function_name,
       pg_catalog.pg_get_function_identity_arguments(p.oid) AS function_arguments,
       p.prosecdef AS function_security_definer,
       pg_catalog.pg_get_functiondef(p.oid) AS function_definition
FROM pg_catalog.pg_trigger t
JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace
WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
ORDER BY n.nspname, c.relname, t.tgname, pn.nspname, p.proname,
         pg_catalog.pg_get_function_identity_arguments(p.oid)
"""

_CONTEXT_SQL = """
SELECT set_config('app.current_tenant', $1, true) AS tenant_context,
       set_config('app.current_user_id', $2, true) AS user_context,
       set_config('app.current_role', 'owner', true) AS owner_context,
       set_config('app.enforce_farm_scope', 'on', true) AS farm_context
"""

# weather_automation_locations has no tenant_id (v9 persistence + v73).
# Its RLS policy follows field_id -> fields; the surrounding tenant/owner
# context makes the selected fixture's row visible after it exists.
# events.entity_id is TEXT after v18; the cast also makes the predicate clear.
_EFFECTS_SQL = """
SELECT
  NOT EXISTS (SELECT 1 FROM public.imagery_automation_fields
              WHERE tenant_id = $1::uuid AND field_id = $2) AS no_imagery,
  NOT EXISTS (SELECT 1 FROM public.weather_automation_locations
              WHERE field_id = $2) AS no_weather,
  NOT EXISTS (SELECT 1 FROM public.processing_jobs
              WHERE tenant_id = $1::uuid AND field_id = $2) AS no_jobs,
  NOT EXISTS (SELECT 1 FROM public.raster_cache_invalidations
              WHERE tenant_id = $1::uuid AND field_id = $2) AS no_invalidations,
  NOT EXISTS (SELECT 1 FROM public.events
              WHERE tenant_id = $1::uuid AND entity_type = 'field'
                AND entity_id::text = $2) AS no_events,
  NOT EXISTS (SELECT 1 FROM public.alerts
              WHERE tenant_id = $1::uuid AND field_id = $2) AS no_alerts,
  NOT EXISTS (SELECT 1 FROM public.raster_observation_outbox
              WHERE tenant_id = $1::uuid AND field_id = $2) AS no_observations
"""

_EFFECT_LABELS = (
    ("no_imagery", "raster_fixture_no_imagery_tracking"),
    ("no_weather", "raster_fixture_no_weather_tracking"),
    ("no_jobs", "raster_fixture_no_processing_jobs"),
    ("no_invalidations", "raster_fixture_no_cache_invalidations"),
    ("no_events", "raster_fixture_no_field_events"),
    ("no_alerts", "raster_fixture_no_alerts"),
    ("no_observations", "raster_fixture_no_observation_outbox"),
)


class FixtureGuardError(RuntimeError):
    """Contains only one fixed, non-sensitive failure label."""


def _check(require: Require, condition: Any, label: str) -> None:
    passed = condition is True
    require(passed, label)
    if not passed:
        # A callback that merely counts failures must not permit execution.
        raise FixtureGuardError(label)


async def _db(require: Require, label: str, operation: Any, *args: Any) -> Any:
    try:
        return await operation(*args)
    except Exception:
        _check(require, False, label)


@asynccontextmanager
async def _transaction(conn: Any, require: Require):
    try:
        tx = conn.transaction()
    except Exception:
        _check(require, False, "raster_fixture_transaction_start")
    await _db(require, "raster_fixture_transaction_start", tx.start)
    try:
        yield
    except BaseException:
        await _db(require, "raster_fixture_transaction_rollback", tx.rollback)
        raise
    else:
        await _db(require, "raster_fixture_transaction_commit", tx.commit)


def _tenant(require: Require, tenant_id: Any) -> str:
    valid = False
    try:
        valid = isinstance(tenant_id, str) and str(UUID(tenant_id)) == tenant_id
    except (ValueError, AttributeError, TypeError):
        pass
    _check(require, valid, "raster_fixture_tenant_format")
    return tenant_id


def _field(require: Require, field_id: Any) -> str:
    _check(
        require,
        isinstance(field_id, str)
        and re.fullmatch(r"fld_[a-z0-9_]{8,46}", field_id) is not None,
        "raster_fixture_field_format",
    )
    return field_id


async def _role_guard(conn: Any, require: Require) -> None:
    row = await _db(require, "raster_fixture_role_query", conn.fetchrow, _ROLE_SQL)
    _check(require, row is not None, "raster_fixture_role_present")
    _check(require, row["database_name"] == "sahool_recovery", "raster_fixture_database")
    _check(require, row["role_name"] == "sahool_app", "raster_fixture_role")
    _check(require, row["rolsuper"] is False, "raster_fixture_not_superuser")
    _check(require, row["rolbypassrls"] is False, "raster_fixture_no_bypassrls")
    _check(require, row["replication_role"] == "origin", "raster_fixture_origin_triggers")
    _check(require, row["row_security"] == "on", "raster_fixture_row_security")


async def _collect(conn: Any, require: Require) -> dict[str, int | str]:
    await _role_guard(conn, require)
    tables = await _db(
        require, "raster_fixture_table_inventory", conn.fetch, _TABLES_SQL, list(_RLS_TABLES)
    )
    _check(
        require,
        len(tables) == len(_RLS_TABLES)
        and {r["table_name"] for r in tables} == set(_RLS_TABLES)
        and all(r["table_schema"] == "public" and r["relkind"] == "r" for r in tables),
        "raster_fixture_expected_tables",
    )
    _check(
        require,
        all(r["relrowsecurity"] is True and r["relforcerowsecurity"] is True for r in tables),
        "raster_fixture_rls_force",
    )
    raw = await _db(
        require, "raster_fixture_trigger_inventory", conn.fetch, _TRIGGERS_SQL,
        list(_TRIGGER_TABLES),
    )
    _check(require, len(raw) <= 1000, "raster_fixture_trigger_count_bound")
    text_keys = (
        "table_schema", "table_name", "trigger_name", "enabled", "trigger_definition",
        "function_schema", "function_name", "function_arguments", "function_definition",
    )
    normalized = []
    shape_ok = True
    known_seen = set()
    known_ok = True
    for row in raw:
        record = {key: row[key] for key in text_keys}
        record["is_internal"] = row["is_internal"]
        record["trigger_type"] = row["trigger_type"]
        record["function_security_definer"] = row["function_security_definer"]
        shape_ok = shape_ok and (
            all(isinstance(record[k], str) for k in text_keys)
            and record["table_schema"] == "public"
            and record["table_name"] in _TRIGGER_TABLES
            and type(record["is_internal"]) is bool
            and type(record["function_security_definer"]) is bool
            and type(record["trigger_type"]) is int
        )
        if record["table_name"] in ("fields", "field_geometry_history") and not row["is_internal"]:
            key = (record["table_name"], record["trigger_name"])
            expected = _EXPECTED_FIELD_TRIGGERS.get(key)
            known_ok = known_ok and (
                expected is not None
                and (record["function_schema"], record["function_name"], record["trigger_type"])
                == expected
                and record["function_arguments"] == ""
                and record["enabled"] in ("O", "A")
                and key not in known_seen
            )
            known_seen.add(key)
        normalized.append(record)
    _check(require, shape_ok, "raster_fixture_trigger_shape")
    _check(
        require, known_ok and known_seen == set(_EXPECTED_FIELD_TRIGGERS),
        "raster_fixture_known_field_triggers",
    )
    sort_keys = (
        "table_schema", "table_name", "trigger_name", "function_schema",
        "function_name", "function_arguments",
    )
    normalized.sort(key=lambda r: tuple(r[k] for k in sort_keys))
    identities = [tuple(r[k] for k in sort_keys) for r in normalized]
    _check(require, len(set(identities)) == len(identities), "raster_fixture_unique_triggers")
    canonical = json.dumps(
        {"version": 1, "tables": list(_TRIGGER_TABLES), "triggers": normalized},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    _check(require, len(canonical) <= 4_000_000, "raster_fixture_inventory_size_bound")
    return {
        "trigger_digest": hashlib.sha256(canonical).hexdigest(),
        "trigger_table_count": len(_TRIGGER_TABLES),
        "rls_table_count": len(tables),
        "trigger_count": len(normalized),
        "noninternal_trigger_count": sum(not r["is_internal"] for r in normalized),
        "field_trigger_count": len(known_seen),
    }


async def collect_trigger_inventory(conn: Any, require: Require) -> dict[str, int | str]:
    """Read-only inventory mode. Returns digest/counts; authorizes no mutation."""
    async with _transaction(conn, require):
        return await _collect(conn, require)


async def inventory_and_guard(
    conn: Any, require: Require, expected_trigger_digest: str
) -> dict[str, int | str]:
    """Pin a separately reviewed catalog digest to this exact connection."""
    _APPROVED.pop(id(conn), None)
    _check(
        require,
        isinstance(expected_trigger_digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", expected_trigger_digest) is not None,
        "raster_fixture_expected_digest_format",
    )
    report = await collect_trigger_inventory(conn, require)
    _check(
        require, hmac.compare_digest(str(report["trigger_digest"]), expected_trigger_digest),
        "raster_fixture_expected_trigger_digest",
    )
    _check(require, len(_APPROVED) < 8, "raster_fixture_connection_count_bound")
    _APPROVED[id(conn)] = (conn, expected_trigger_digest)
    return report


def forget_connection(conn: Any) -> None:
    """Drop this connection's in-process approval without any database I/O."""
    _APPROVED.pop(id(conn), None)


async def _scope(conn: Any, require: Require, tenant_id: str, user_id: str) -> None:
    row = await _db(
        require, "raster_fixture_scope_query", conn.fetchrow, _CONTEXT_SQL, tenant_id, user_id
    )
    _check(
        require,
        row is not None
        and row["tenant_context"] == tenant_id
        and row["user_context"] == user_id
        and row["owner_context"] == "owner"
        and row["farm_context"] == "on",
        "raster_fixture_scoped_owner_context",
    )


async def _effects(conn: Any, require: Require, tenant_id: str, field_id: str) -> dict[str, int]:
    row = await _db(
        require, "raster_fixture_effects_query", conn.fetchrow, _EFFECTS_SQL, tenant_id, field_id
    )
    _check(require, row is not None, "raster_fixture_effects_present")
    for key, label in _EFFECT_LABELS:
        _check(require, row[key] is True, label)
    return {"effect_checks": len(_EFFECT_LABELS), "effect_rows": 0}


async def verify_no_field_effects(
    conn: Any, require: Require, tenant_id: str, field_id: str
) -> dict[str, int]:
    """Read-only tenant-scoped absence checks; not a claim about all tenants.

    The numeric current_user_id '0' labels the operator's read-only audit context;
    it is not an authenticated user or an inserted audit event.  Creation
    separately verifies the actual active owner user and the exact farm.
    A numeric sentinel remains safe for policies that cast the GUC to INTEGER;
    SQL expression short-circuit order is not assumed.
    This public verifier requires the fixture to exist under the selected
    tenant and retain its marker and NULL coordinates. Creation performs its
    own pre-insert absence scan as well: before the field exists, weather RLS
    can hide an orphan registration, but the mandatory post-insert scan sees
    it and rolls the fixture back.
    """
    tenant_id = _tenant(require, tenant_id)
    field_id = _field(require, field_id)
    async with _transaction(conn, require):
        await _role_guard(conn, require)
        await _scope(conn, require, tenant_id, "0")
        present = await _db(
            require, "raster_fixture_verify_field_query", conn.fetchval,
            "SELECT count(*) FROM public.fields WHERE tenant_id=$1::uuid AND field_id=$2 "
            "AND lat IS NULL AND lon IS NULL "
            "AND name LIKE 'SYNTHETIC raster acceptance %' "
            "AND description LIKE 'SYNTHETIC recovery storage/tile fixture;%'",
            tenant_id, field_id,
        )
        _check(require, present == 1, "raster_fixture_verify_existing_contained_field")
        return await _effects(conn, require, tenant_id, field_id)


def _geometry_json(require: Require, geometry: Any) -> str:
    ok = (
        type(geometry) is dict
        and set(geometry) == {"type", "coordinates"}
        and geometry.get("type") == "Polygon"
        and type(geometry.get("coordinates")) is list
        and len(geometry["coordinates"]) == 1
    )
    if ok:
        ring = geometry["coordinates"][0]
        ok = type(ring) is list and 4 <= len(ring) <= 65
        if ok:
            for point in ring:
                if not (
                    type(point) is list and len(point) == 2
                    and all(type(v) in (int, float) for v in point)
                    and -180 <= point[0] <= 180 and -85 <= point[1] <= 85
                    and all(math.isfinite(v) for v in point)
                ):
                    ok = False
                    break
            if ok:
                ok = ring[0] == ring[-1] and len({tuple(p) for p in ring[:-1]}) >= 3
    _check(require, ok, "raster_fixture_geometry_format")
    return json.dumps(geometry, sort_keys=True, separators=(",", ":"), allow_nan=False)


async def create_field_fixture(
    conn: Any, require: Require, tenant_id: str, user_id: str | int,
    farm_id: str, field_id: str, geometry: dict[str, Any], run_id: str,
) -> dict[str, int | str]:
    """Insert exactly one new field and one matching append-only history row.

    Requires a previously approved trigger digest on the same connection.
    Rechecks it under table locks before writing.  The locks and writes remain
    in the caller's outer transaction if one exists.  No existing row is
    modified; duplicate IDs fail.  Null lat/lon are intentional containment.
    """
    tenant_id = _tenant(require, tenant_id)
    field_id = _field(require, field_id)
    _check(
        require,
        type(user_id) in (str, int)
        and re.fullmatch(r"[1-9][0-9]{0,9}", str(user_id)) is not None
        and int(user_id) <= 2_147_483_647,
        "raster_fixture_user_format",
    )
    user_id = str(user_id)
    _check(
        require,
        isinstance(farm_id, str) and re.fullmatch(r"frm_[a-z0-9_]{8,46}", farm_id) is not None,
        "raster_fixture_farm_format",
    )
    _check(
        require,
        isinstance(run_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}", run_id) is not None,
        "raster_fixture_run_format",
    )
    geometry_json = _geometry_json(require, geometry)
    approval = _APPROVED.get(id(conn))
    _check(
        require, approval is not None and approval[0] is conn,
        "raster_fixture_prior_inventory_approval",
    )
    expected_digest = approval[1]
    short_run = hashlib.sha256(run_id.encode("ascii")).hexdigest()[:16]
    name = "SYNTHETIC raster acceptance " + short_run
    description = (
        "SYNTHETIC recovery storage/tile fixture; not a measured farm or an agronomic observation; "
        "no provider tracking; run=" + run_id
    )
    metadata = json.dumps(
        {"synthetic": True, "run_id": run_id, "source_commit": _SOURCE_SHA},
        sort_keys=True, separators=(",", ":"),
    )
    async with _transaction(conn, require):
        await _role_guard(conn, require)
        # Row-exclusive permits ordinary readers/writers, but conflicts with
        # trigger DDL.  Do not disable triggers or use replica mode.
        await _db(
            require, "raster_fixture_catalog_lock", conn.execute,
            "LOCK TABLE public.fields, public.field_geometry_history, "
            "public.raster_assets, public.raster_registry IN ROW EXCLUSIVE MODE",
        )
        inventory = await _collect(conn, require)
        _check(
            require,
            hmac.compare_digest(str(inventory["trigger_digest"]), expected_digest),
            "raster_fixture_trigger_digest_before_write",
        )
        await _scope(conn, require, tenant_id, user_id)
        owner_ok = await _db(
            require, "raster_fixture_owner_query", conn.fetchval,
            "SELECT EXISTS (SELECT 1 FROM public.users WHERE id = $1::integer "
            "AND tenant_id = $2::uuid AND role = 'owner' AND active IS TRUE)",
            int(user_id), tenant_id,
        )
        _check(require, owner_ok is True, "raster_fixture_actual_owner")
        farm_ok = await _db(
            require, "raster_fixture_farm_query", conn.fetchval,
            "SELECT EXISTS (SELECT 1 FROM public.farms WHERE farm_id = $1 "
            "AND tenant_id = $2::uuid)", farm_id, tenant_id,
        )
        _check(require, farm_ok is True, "raster_fixture_exact_farm_tenant")
        absent = await _db(
            require, "raster_fixture_absence_query", conn.fetchrow,
            "SELECT NOT EXISTS (SELECT 1 FROM public.fields WHERE field_id = $1) AS no_field, "
            "NOT EXISTS (SELECT 1 FROM public.field_geometry_history "
            "WHERE tenant_id = $2::uuid AND field_id = $1) AS no_history, "
            "NOT EXISTS (SELECT 1 FROM public.raster_assets "
            "WHERE tenant_id = $2::uuid AND field_id = $1) AS no_assets, "
            "NOT EXISTS (SELECT 1 FROM public.raster_registry "
            "WHERE tenant_id = $2::uuid AND field_id = $1) AS no_registry",
            field_id, tenant_id,
        )
        _check(
            require,
            absent is not None and all(absent[k] is True for k in (
                "no_field", "no_history", "no_assets", "no_registry"
            )),
            "raster_fixture_new_field_only",
        )
        await _effects(conn, require, tenant_id, field_id)
        shape = await _db(
            require, "raster_fixture_geometry_query", conn.fetchrow,
            "WITH g AS (SELECT ST_SetSRID(ST_GeomFromGeoJSON($1::text),4326) AS geom) "
            "SELECT ST_IsValid(geom) AND NOT ST_IsEmpty(geom) "
            "AND GeometryType(geom) = 'POLYGON' AS valid, "
            "ST_Area(geom::geography) / 10000.0 AS area_ha FROM g", geometry_json,
        )
        _check(
            require,
            shape is not None and shape["valid"] is True
            and math.isfinite(float(shape["area_ha"])) and 0.01 <= float(shape["area_ha"]) <= 100_000,
            "raster_fixture_geometry_valid_area",
        )
        row = await _db(
            require, "raster_fixture_insert_field", conn.fetchrow,
            "INSERT INTO public.fields "
            "(field_id,tenant_id,farm_id,name,geometry,area_ha,lat,lon,gov,crop,description) "
            "SELECT $1,$2::uuid,f.farm_id,$4,$5::jsonb,$6::double precision,NULL,NULL,NULL,NULL,$7 "
            "FROM public.farms f WHERE f.farm_id=$3 AND f.tenant_id=$2::uuid "
            "RETURNING field_id,tenant_id::text AS tenant_id,farm_id,geometry_version,row_version, "
            "lat IS NULL AND lon IS NULL AS no_coordinates, "
            "geometry = $5::jsonb AS matching_geometry, "
            "description = $7 AND name = $4 AS synthetic_label",
            field_id, tenant_id, farm_id, name, geometry_json, float(shape["area_ha"]), description,
        )
        _check(
            require,
            row is not None and row["field_id"] == field_id and row["tenant_id"] == tenant_id
            and row["farm_id"] == farm_id and row["geometry_version"] == 1 and row["row_version"] == 1
            and row["no_coordinates"] is True and row["matching_geometry"] is True
            and row["synthetic_label"] is True,
            "raster_fixture_field_insert_verified",
        )
        revision = await _db(
            require, "raster_fixture_insert_history", conn.fetchval,
            "INSERT INTO public.field_geometry_history "
            "(tenant_id,field_id,geometry,changed_by,reason,source,metadata) "
            "SELECT tenant_id,field_id,geometry,$3,'synthetic raster acceptance fixture', "
            "'recovery_synthetic_fixture',$4::jsonb FROM public.fields "
            "WHERE field_id=$1 AND tenant_id=$2::uuid RETURNING revision",
            field_id, tenant_id, user_id, metadata,
        )
        _check(require, type(revision) is int and revision == 1, "raster_fixture_history_revision_one")
        consistent = await _db(
            require, "raster_fixture_history_query", conn.fetchval,
            "SELECT count(*) FROM public.fields f JOIN public.field_geometry_history h "
            "ON h.tenant_id=f.tenant_id AND h.field_id=f.field_id "
            "WHERE f.field_id=$1 AND f.tenant_id=$2::uuid AND h.revision=1 "
            "AND h.revision=f.geometry_version AND h.geometry=f.geometry::jsonb "
            "AND h.changed_by=$3 AND h.source='recovery_synthetic_fixture' "
            "AND h.metadata=$4::jsonb AND f.lat IS NULL AND f.lon IS NULL",
            field_id, tenant_id, user_id, metadata,
        )
        _check(require, consistent == 1, "raster_fixture_history_matches_field")
        await _effects(conn, require, tenant_id, field_id)
    return {
        "fields_created": 1, "history_rows_created": 1, "geometry_revision": 1,
        "effect_checks": 2 * len(_EFFECT_LABELS), "effect_rows": 0,
        "trigger_digest": expected_digest,
    }
