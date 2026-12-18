"""Publish the irrigation graph from owner-bound database products."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from api.canonical_irrigation_capability_graph import build_canonical_irrigation_capability_graph

# Select the latest product even when it is blocked, so older snapshots cannot clear a blocker.
_PRODUCTS = (
    (
        "well",
        "payload",
        ("tenant_id", "project_id", "well_id", "water_source_id"),
        """
        SELECT payload, capability_digest, status, operational_eligible, effective_at
        FROM canonical_well_capabilities
        WHERE tenant_id = $1 AND project_id = $2 AND well_id = $3 AND water_source_id = $4
        ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
        """,
    ),
    (
        "hydraulic",
        "payload",
        ("tenant_id", "project_id", "well_id", "pump_id", "target_asset_id"),
        """
        SELECT payload, capability_digest, status, operational_eligible
        FROM canonical_hydraulic_capabilities
        WHERE tenant_id = $1 AND project_id = $2 AND well_id = $3 AND pump_id = $4 AND target_asset_id = $5
        ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
        """,
    ),
    (
        "machine",
        "payload",
        ("tenant_id", "project_id", "machine_id"),
        """
        SELECT payload, capability_digest, status, operational_eligible
        FROM canonical_irrigation_machine_capabilities
        WHERE tenant_id = $1 AND project_id = $2 AND machine_id = $3
        ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
        """,
    ),
    (
        "sprinkler",
        "payload",
        ("tenant_id", "project_id", "machine_id", "package_id"),
        """
        SELECT payload, capability_digest, status, operational_eligible
        FROM canonical_sprinkler_runoff_capabilities
        WHERE tenant_id = $1 AND project_id = $2 AND machine_id = $3 AND package_id = $4
        ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
        """,
    ),
    (
        "energy",
        "payload",
        ("tenant_id", "project_id", "energy_system_id"),
        """
        SELECT payload, capability_digest, status, operational_eligible
        FROM canonical_energy_capabilities
        WHERE tenant_id = $1 AND project_id = $2 AND energy_system_id = $3
        ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
        """,
    ),
    (
        "controller",
        "snapshot",
        ("tenant_id", "machine_id", "controller_id"),
        """
        SELECT snapshot, capability_digest, status, operational_eligible
        FROM canonical_controller_capabilities
        WHERE tenant_id = $1 AND machine_id = $2 AND controller_id = $3
        ORDER BY created_at DESC, capability_digest DESC LIMIT 1 FOR SHARE
        """,
    ),
)


class CapabilityInputsUnavailable(ValueError):
    """The requested chain or its canonical inputs cannot be verified."""


async def publish_irrigation_capability_graph(
    conn,
    *,
    tenant_id: str,
    project_id: UUID,
    machine_id: UUID,
    pump_id: UUID,
    controller_id: UUID,
    package_id: UUID,
    energy_system_id: UUID,
):
    """Build and persist within the caller's authenticated tenant transaction."""
    now = datetime.now(UTC)
    owner = await conn.fetchrow(
        """
        SELECT p.field_id, p.season_id, w.id AS well_id, ws.id AS water_source_id
        FROM irrigation_projects p
        JOIN fields f ON f.field_id = p.field_id AND f.tenant_id = p.tenant_id
        JOIN seasons s ON s.season_id = p.season_id AND s.field_id = f.field_id
            AND s.tenant_id = p.tenant_id AND s.status = 'active'
        JOIN irrigation_machines m ON m.id = $3 AND m.tenant_id = p.tenant_id
            AND m.project_id = p.id AND m.field_id = f.field_id
        JOIN irrigation_pumps pump ON pump.id = $4 AND pump.tenant_id = p.tenant_id
            AND pump.project_id = p.id
        JOIN irrigation_wells w ON w.id = pump.well_id AND w.tenant_id = p.tenant_id
        JOIN irrigation_water_sources ws ON ws.id = w.water_source_id AND ws.id = pump.water_source_id
            AND ws.tenant_id = p.tenant_id AND ws.project_id = p.id AND ws.source_type = 'well'
        JOIN field_irrigation_source_assignments a ON a.tenant_id = p.tenant_id
            AND a.field_id = f.field_id AND a.water_source_id = ws.id AND a.status = 'active'
            AND a.valid_from <= $8 AND (a.valid_to IS NULL OR a.valid_to > $8)
        JOIN irrigation_controllers c ON c.id = $5 AND c.tenant_id = p.tenant_id
            AND c.project_id = p.id AND c.machine_id = m.id
        JOIN irrigation_sprinkler_packages sp ON sp.id = $6 AND sp.tenant_id = p.tenant_id
            AND sp.machine_id = m.id
        JOIN irrigation_energy_systems e ON e.id = $7 AND e.tenant_id = p.tenant_id
            AND e.project_id = p.id
        WHERE p.tenant_id = $1 AND p.id = $2
          AND (current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on'
               OR current_setting('app.current_role', true) = 'owner'
               OR f.farm_id IS NOT NULL)
        FOR SHARE OF p, f, s, m, pump, w, ws, a, c, sp, e
        """,
        UUID(tenant_id),
        project_id,
        machine_id,
        pump_id,
        controller_id,
        package_id,
        energy_system_id,
        now,
    )
    if owner is None:
        raise CapabilityInputsUnavailable
    asset_ids = {
        "well_id": owner["well_id"],
        "water_source_id": owner["water_source_id"],
        "machine_id": machine_id,
        "target_asset_id": str(machine_id),
        "pump_id": pump_id,
        "controller_id": controller_id,
        "package_id": package_id,
        "energy_system_id": energy_system_id,
    }
    loads = await conn.fetch(
        """
        SELECT id, asset_id FROM irrigation_energy_loads
         WHERE tenant_id = $1 AND energy_system_id = $2
           AND certification_status = 'certified'
           AND ((asset_id = $3 AND load_type = 'main_pump')
             OR (asset_id = $4 AND load_type = 'pivot_drive'))
         FOR SHARE
        """,
        UUID(tenant_id),
        energy_system_id,
        pump_id,
        machine_id,
    )
    if {row["asset_id"] for row in loads} != {pump_id, machine_id}:
        raise CapabilityInputsUnavailable
    products = {}
    owner_keys = {"tenant_id": UUID(tenant_id), "project_id": project_id, **asset_ids}
    for name, column, keys, query in _PRODUCTS:
        scope = {key: owner_keys[key] for key in keys}
        row = await conn.fetchrow(query, *scope.values())
        if row is None:
            raise CapabilityInputsUnavailable
        if name == "well" and row["effective_at"] > now:
            raise CapabilityInputsUnavailable
        raw = row[column]
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise CapabilityInputsUnavailable from exc
        if (
            not isinstance(payload, dict)
            or any(payload.get(key) != str(value) for key, value in scope.items())
            or payload.get("capability_digest") != row["capability_digest"]
            or payload.get("status") != row["status"]
            or payload.get("operational_eligible") is not row["operational_eligible"]
        ):
            raise CapabilityInputsUnavailable
        products[name] = payload

    controller = products["controller"]
    latest_telemetry = await conn.fetchval(
        """
        SELECT payload_digest FROM irrigation_controller_telemetry
         WHERE tenant_id = $1 AND controller_id = $2 AND machine_id = $3
         ORDER BY sequence_number DESC LIMIT 1 FOR SHARE
        """,
        UUID(tenant_id),
        controller_id,
        machine_id,
    )
    try:
        observed = datetime.fromisoformat(controller["last_observed_at"])
        fresh = timedelta(0) <= now - observed <= timedelta(seconds=300)
    except (KeyError, TypeError, ValueError):
        fresh = False
    if (
        not fresh
        or latest_telemetry is None
        or latest_telemetry != controller.get("telemetry_digest")
    ):
        controller = {**controller, "telemetry_fresh": False}
    graph = build_canonical_irrigation_capability_graph(
        tenant_id=tenant_id,
        project_id=str(project_id),
        field_id=owner["field_id"],
        season_id=owner["season_id"],
        well_capability=products["well"],
        hydraulic_capability=products["hydraulic"],
        machine_capability=products["machine"],
        sprinkler_capability=products["sprinkler"],
        energy_capability=products["energy"],
        controller=controller,
        required_energy_load_ids=[str(row["id"]) for row in loads],
        now=now,
    )
    await conn.execute(
        """
        INSERT INTO canonical_irrigation_capability_graphs (
            capability_id, tenant_id, project_id, field_id, season_id, well_id, pump_id,
            machine_id, controller_id, energy_system_id, status, operational_eligible,
            weakest_link, maximum_flow_lps, maximum_daily_depth_mm, maximum_safe_depth_mm_event,
            terminal_pressure_bar, specific_energy_kwh_m3, capability_digest, payload
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$1::text,$19::jsonb)
        """,
        graph.capability_digest,
        UUID(tenant_id),
        project_id,
        graph.field_id,
        graph.season_id,
        owner["well_id"],
        pump_id,
        machine_id,
        controller_id,
        energy_system_id,
        graph.status,
        graph.operational_eligible,
        graph.weakest_link,
        graph.maximum_flow_lps,
        graph.maximum_daily_depth_mm,
        graph.maximum_safe_depth_mm_event,
        graph.terminal_pressure_bar,
        graph.specific_energy_kwh_m3,
        json.dumps(graph.to_dict()),
    )
    return graph
