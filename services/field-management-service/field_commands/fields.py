"""Farm and field mutations. PATCH and offline sync share one column policy."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from shared.owner_calls import owner_db, required

if TYPE_CHECKING:
    import asyncpg

BASIC_COLUMNS: tuple[str, ...] = (
    "name",
    "crop",
)

ADVANCED_COLUMNS: tuple[str, ...] = (
    "soil_ph",
    "soil_ec",
    "soil_om",
    "soil_n",
    "soil_p",
    "soil_k",
    "elevation_m",
    "slope_pct",
    "aspect",
    "climate_zone",
    "zone_key",  # v49: مفتاح الإقليم القانوني (agro_climate_zones) — يُفعّل تحليل السوق الإقليمي
    "annual_rainfall_mm",
    "owner_name",
    "lease_years",
    "registry_no",
    # نموذج الريّ/المياه التفصيليّ (v41) — ملء تدريجيّ عبر PATCH (Progressive Profiling)
    "irrigation_type",
    "irrigation_efficiency_pct",
    "flow_rate_m3h",
    "pump_type",
    "well_depth_m",
    "water_ec",
    # ربط المدير بمستخدم حقيقيّ (v41) — إضافيّ بجانب manager النصّيّ
    "manager_user_id",
)


def patch_values(data: dict, *, allow_geometry: bool) -> tuple[str, list]:
    """Build the same ordered assignments from a validated PATCH or offline record."""
    assignments = []
    values = []
    if allow_geometry and "geometry" in data:
        assignments.append("geometry = $1::jsonb")
        values.append(None if data["geometry"] is None else json.dumps(data["geometry"]))
    for key in (*BASIC_COLUMNS, *ADVANCED_COLUMNS):
        if key in data:
            values.append(data[key])
            assignments.append(f"{key} = ${len(values)}")
    if not assignments:
        raise ValueError("no field columns to update")
    return ", ".join(assignments), values


def versioned_update(
    set_clause: str, values: list, field_id: str, base_version: int | None
) -> tuple[str, list]:
    """Validate assignments before composing the owner statement. Geometry-derived
    area and centroid may only accompany a non-null geometry in that order.
    """
    items = set_clause.split(", ")
    names = [item.partition(" = ")[0] for item in items]
    derived = ("area_ha", "lat", "lon")
    if (
        not values
        or len(items) != len(values)
        or len(set(names)) != len(items)
        or (
            set(derived).intersection(names)
            and (tuple(names[-3:]) != derived or names[0] != "geometry" or values[0] is None)
        )
    ):
        raise ValueError("invalid field patch")
    for i, (name, item) in enumerate(zip(names, items, strict=True), 1):
        suffix = "::jsonb" if name == "geometry" else ""
        if (
            name not in ("geometry", *BASIC_COLUMNS, *ADVANCED_COLUMNS, *derived)
            or item != f"{name} = ${i}{suffix}"
        ):
            raise ValueError("invalid field assignment")
    field_idx = len(values) + 1
    sql = (
        f"UPDATE fields SET {set_clause}, row_version = row_version + 1 "
        f"WHERE field_id = ${field_idx}"
    )
    exec_values = [*values, field_id]
    if base_version is not None:
        sql += f" AND row_version = ${field_idx + 1}"
        exec_values.append(base_version)
    return sql, exec_values


async def patch(
    conn: asyncpg.Connection, field_id: str, set_clause: str, values: list, base_version: int | None
) -> str:
    stmt, params = versioned_update(set_clause, values, field_id, base_version)
    if required():
        # versioned_update validated the key order, geometry coupling and placeholders.
        # Keeping the two shapes separate prevents firing geometry triggers for a name edit.
        data = dict(
            zip((s.partition(" = ")[0] for s in set_clause.split(", ")), values, strict=True)
        )
        if data.get("geometry") is not None:
            data["geometry"] = json.loads(data["geometry"])
        op = "patch_geometry" if "geometry" in data else "patch_attributes"
        return await owner_db(conn).execute(
            op, json.dumps(data, default=str, allow_nan=False), field_id, base_version
        )
    return await conn.execute(stmt, *params)


async def create_farm(
    conn: asyncpg.Connection,
    *,
    farm_id: str,
    tenant_id: str,
    name: str,
    location: str | None = None,
    area_ha: float | None = None,
    centroid_lat: float | None = None,
    centroid_lon: float | None = None,
    country: str | None = None,
    region: str | None = None,
    timezone: str | None = None,
    units: str = "metric",
    currency: str | None = None,
    description: str | None = None,
    activity_type: str | None = None,
) -> None:
    await owner_db(conn).execute(
        """INSERT INTO farms
            (farm_id, tenant_id, name, location, area_ha, centroid_lat, centroid_lon,
             country, region, timezone, units, currency, description, activity_type)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)""",
        farm_id,
        tenant_id,
        name,
        location,
        area_ha,
        centroid_lat,
        centroid_lon,
        country,
        region,
        timezone,
        units,
        currency,
        description,
        activity_type,
    )


async def set_farm_timezone(
    conn: asyncpg.Connection, *, farm_id: str, tenant_id: str, timezone: str, seen: str | None
) -> bool:
    """Only while the farm still has the zone the caller read: ``False`` when it has another."""
    done = await owner_db(conn).execute(
        """UPDATE farms SET timezone = $3
           WHERE farm_id = $1 AND tenant_id = $2::uuid AND timezone IS NOT DISTINCT FROM $4""",
        farm_id,
        tenant_id,
        timezone,
        seen,
    )
    return done == "UPDATE 1"


async def create_field(
    conn: asyncpg.Connection,
    *,
    field_id: str,
    tenant_id: str,
    name: str,
    geometry: dict,
    area_ha: float,
    lat: float | None,
    lon: float | None,
    farm_id: str | None = None,
    crop: str | None = None,
    soil_type: str | None = None,
    manager: str | None = None,
    gov: str | None = None,
    field_code: str | None = None,
    description: str | None = None,
    water_source: str | None = None,
    irrigation_type: str | None = None,
    ownership_type: str | None = None,
    country: str | None = None,
    region: str | None = None,
) -> None:
    await owner_db(conn).execute(
        """INSERT INTO fields
            (field_id, tenant_id, farm_id, name, crop, soil_type, manager,
             area_ha, lat, lon, gov, geometry,
             field_code, description, water_source, irrigation_type, ownership_type,
             country, region)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb,
             $13, $14, $15, $16, $17, $18, $19)""",
        field_id,
        tenant_id,
        farm_id,
        name,
        crop,
        soil_type,
        manager,
        area_ha,
        lat,
        lon,
        gov or region,  # المحافظة المكتشفة؛ خارج اليمن ⇒ NULL (لا تلفيق «البيضاء»)
        json.dumps(geometry),
        field_code,
        description,
        water_source,
        irrigation_type,
        ownership_type,
        country,
        region,
    )


async def replace_geometry(
    conn: asyncpg.Connection,
    *,
    field_id: str,
    tenant_id: str,
    geometry: dict,
    area_ha: float,
    lat: float,
    lon: float,
) -> None:
    await owner_db(conn).execute(
        """
        UPDATE fields
        SET geometry = $1::jsonb,
            area_ha = $2,
            lat = $3,
            lon = $4,
            row_version = row_version + 1
        WHERE field_id = $5 AND tenant_id = $6::uuid
        """,
        json.dumps(geometry),
        area_ha,
        lat,
        lon,
        field_id,
        tenant_id,
    )


async def delete_field(conn: asyncpg.Connection, field_id: str) -> None:
    await owner_db(conn).execute("DELETE FROM fields WHERE field_id = $1", field_id)
