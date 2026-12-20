"""Tenant-scoped repositories for persisted canonical agricultural truth.

All functions require a connection already scoped by ``tenant_connection`` or an
explicit worker transaction that set ``app.current_tenant``. Callers provide
identifiers only; canonical objects are reconstructed from persisted rows.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.canonical_irrigation_capability_graph import build_canonical_irrigation_capability_graph
from api.canonical_nutrient_ledger import (
    CanonicalNutrientLedger,
    NutrientBalance,
    _hash,
    ledger_inconsistencies,
)
from api.canonical_phenology_state import CanonicalPhenologyState, PhenologyObservation
from api.canonical_salinity_state import CanonicalSalinityState
from api.farm_ledger_amounts import BOOK_ENTRY_FIELD, BOOK_ENTRY_LINK_JOIN


def decode_jsonb(value: Any, default: Any) -> Any:
    """Decode an asyncpg jsonb column, which arrives as ``str`` with no codec registered.

    Public because the canonical execution worker reads the same columns through its own
    pool. It previously called ``dict(...)``/``list(...)`` on the raw value: the first
    raised, and the second turned the string ``"[]"`` into ``['[', ']']`` silently.
    """
    if value is None:
        return default
    if isinstance(value, str):
        return json.loads(value)
    return value


# Legacy private alias — the call sites in this module predate the public name.
_json = decode_jsonb


async def load_active_season_id(conn: Any, *, field_id: str) -> str | None:
    row = await conn.fetchrow(
        "SELECT season_id FROM seasons WHERE field_id=$1 AND status='active' "
        "ORDER BY sowing_date DESC NULLS LAST LIMIT 1",
        field_id,
    )
    return str(row["season_id"]) if row else None


async def load_season_cultivar(conn: Any, *, season_id: str) -> str | None:
    """The season's cultivar as its owner records it (``seasons.cultivar``); None when absent."""
    row = await conn.fetchrow("SELECT cultivar FROM seasons WHERE season_id=$1", season_id)
    cultivar = str(row["cultivar"] or "").strip() if row else ""
    return cultivar or None


async def load_phenology_state(
    conn: Any, *, field_id: str, season_id: str
) -> CanonicalPhenologyState | None:
    row = await conn.fetchrow(
        "SELECT * FROM canonical_phenology_states WHERE field_id=$1 AND season_id=$2 "
        "ORDER BY as_of DESC, created_at DESC LIMIT 1",
        field_id,
        season_id,
    )
    if not row:
        return None
    return CanonicalPhenologyState(
        tenant_id=str(row["tenant_id"]),
        field_id=row["field_id"],
        season_id=row["season_id"],
        crop_id=row["crop_id"],
        cultivar_id=row["cultivar_id"],
        as_of=row["as_of"],
        sowing_date=row["sowing_date"],
        days_since_sowing=row["days_since_sowing"],
        observed_stage=row["observed_stage"],
        predicted_stage=row["predicted_stage"],
        canonical_stage=row["canonical_stage"],
        status=row["status"],
        confidence=row["confidence"],
        accumulated_gdd=row["accumulated_gdd"],
        gdd_fraction=row["gdd_fraction"],
        stage_divergence=row["stage_divergence"],
        observation_ids=tuple(_json(row["observation_ids"], [])),
        evidence_digests=tuple(_json(row["evidence_digests"], [])),
        limitations=tuple(_json(row["limitations"], [])),
        state_digest=row["state_digest"],
    )


async def load_salinity_state(
    conn: Any, *, field_id: str, season_id: str
) -> CanonicalSalinityState | None:
    row = await conn.fetchrow(
        "SELECT * FROM canonical_salinity_states WHERE field_id=$1 AND season_id=$2 "
        "ORDER BY as_of DESC, created_at DESC LIMIT 1",
        field_id,
        season_id,
    )
    if not row:
        return None
    return CanonicalSalinityState(
        tenant_id=str(row["tenant_id"]),
        field_id=row["field_id"],
        season_id=row["season_id"],
        crop_id=row["crop_id"],
        cultivar_id=row["cultivar_id"],
        phenology_stage=row["phenology_stage"],
        as_of=row["as_of"],
        status=row["status"],
        soil_class=row["soil_class"],
        water_risk=row["water_risk"],
        sodium_hazard_class=row["sodium_hazard_class"],
        rsc_hazard_class=row["rsc_hazard_class"],
        effective_crop_threshold_ece_dsm=row["effective_crop_threshold_ece_dsm"],
        estimated_relative_yield=row["estimated_relative_yield"],
        leaching_fraction=row["leaching_fraction"],
        leaching_feasible=row["leaching_feasible"],
        drainage_class=row["drainage_class"],
        operational_recommendation_allowed=row["operational_recommendation_allowed"],
        limitations=tuple(_json(row["limitations"], [])),
        evidence_digests=tuple(_json(row["evidence_digests"], [])),
        state_digest=row["state_digest"],
    )


async def load_nutrient_ledger(
    conn: Any, *, field_id: str, season_id: str
) -> CanonicalNutrientLedger | None:
    row = await conn.fetchrow(
        "SELECT * FROM canonical_nutrient_ledgers WHERE field_id=$1 AND season_id=$2 "
        "ORDER BY as_of DESC, created_at DESC LIMIT 1",
        field_id,
        season_id,
    )
    if not row:
        return None
    return nutrient_ledger_from_row(row)


def nutrient_ledger_from_row(row: Any) -> CanonicalNutrientLedger:
    balances = tuple(NutrientBalance(**item) for item in _json(row["balances"], []))
    return CanonicalNutrientLedger(
        tenant_id=str(row["tenant_id"]),
        field_id=row["field_id"],
        season_id=row["season_id"],
        crop_id=row["crop_id"],
        cultivar_id=row["cultivar_id"],
        phenology_stage=row["phenology_stage"],
        as_of=row["as_of"],
        status=row["status"],
        operational_recommendation_allowed=row["operational_recommendation_allowed"],
        balances=balances,
        total_verified_cost=float(row["total_verified_cost"])
        if row["total_verified_cost"] is not None
        else None,
        currency=row["currency"],
        verified_operation_ids=tuple(_json(row["verified_operation_ids"], [])),
        limitations=tuple(_json(row["limitations"], [])),
        evidence_digests=tuple(_json(row["evidence_digests"], [])),
        ledger_digest=row["ledger_digest"],
    )


async def load_agronomic_context(conn: Any, *, field_id: str) -> dict[str, Any]:
    """Load persisted canonical context for the active season under RLS."""
    season_id = await load_active_season_id(conn, field_id=field_id)
    if not season_id:
        return {"season_id": None, "phenology": None, "salinity": None, "nutrients": None}
    phenology = await load_phenology_state(conn, field_id=field_id, season_id=season_id)
    salinity = await load_salinity_state(conn, field_id=field_id, season_id=season_id)
    nutrients = await load_nutrient_ledger(conn, field_id=field_id, season_id=season_id)
    return {
        "season_id": season_id,
        "phenology": phenology,
        "salinity": salinity,
        "nutrients": nutrients,
    }


def _inserted(status: str) -> bool:
    """Return whether an asyncpg INSERT command inserted a new row."""
    parts = str(status).split()
    return bool(parts and parts[-1] == "1")


async def persist_phenology_state(conn: Any, state: CanonicalPhenologyState) -> bool:
    """Persist one immutable phenology projection idempotently under tenant RLS."""
    status = await conn.execute(
        """
        INSERT INTO canonical_phenology_states (
            tenant_id, state_digest, field_id, season_id, crop_id, cultivar_id,
            as_of, sowing_date, days_since_sowing, observed_stage, predicted_stage,
            canonical_stage, status, confidence, accumulated_gdd, gdd_fraction,
            stage_divergence, observation_ids, evidence_digests, limitations
        ) VALUES (
            $1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,
            $18::jsonb,$19::jsonb,$20::jsonb
        ) ON CONFLICT (tenant_id, state_digest) DO NOTHING
        """,
        state.tenant_id,
        state.state_digest,
        state.field_id,
        state.season_id,
        state.crop_id,
        state.cultivar_id,
        state.as_of,
        state.sowing_date,
        state.days_since_sowing,
        state.observed_stage,
        state.predicted_stage,
        state.canonical_stage,
        state.status,
        state.confidence,
        state.accumulated_gdd,
        state.gdd_fraction,
        state.stage_divergence,
        json.dumps(list(state.observation_ids)),
        json.dumps(list(state.evidence_digests)),
        json.dumps(list(state.limitations)),
    )
    return _inserted(status)


async def persist_salinity_state(conn: Any, state: CanonicalSalinityState) -> bool:
    """Persist one immutable salinity projection idempotently under tenant RLS."""
    status = await conn.execute(
        """
        INSERT INTO canonical_salinity_states (
            tenant_id, state_digest, field_id, season_id, crop_id, cultivar_id,
            phenology_stage, as_of, status, soil_class, water_risk,
            sodium_hazard_class, rsc_hazard_class, effective_crop_threshold_ece_dsm,
            estimated_relative_yield, leaching_fraction, leaching_feasible,
            drainage_class, operational_recommendation_allowed, limitations, evidence_digests
        ) VALUES (
            $1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,
            $20::jsonb,$21::jsonb
        ) ON CONFLICT (tenant_id, state_digest) DO NOTHING
        """,
        state.tenant_id,
        state.state_digest,
        state.field_id,
        state.season_id,
        state.crop_id,
        state.cultivar_id,
        state.phenology_stage,
        state.as_of,
        state.status,
        state.soil_class,
        state.water_risk,
        state.sodium_hazard_class,
        state.rsc_hazard_class,
        state.effective_crop_threshold_ece_dsm,
        state.estimated_relative_yield,
        state.leaching_fraction,
        state.leaching_feasible,
        state.drainage_class,
        state.operational_recommendation_allowed,
        json.dumps(list(state.limitations)),
        json.dumps(list(state.evidence_digests)),
    )
    return _inserted(status)


async def persist_nutrient_ledger(conn: Any, ledger: CanonicalNutrientLedger) -> bool:
    """Persist one immutable nutrient-ledger projection idempotently under tenant RLS."""
    status = await conn.execute(
        """
        INSERT INTO canonical_nutrient_ledgers (
            tenant_id, field_id, season_id, crop_id, cultivar_id, phenology_stage, as_of,
            status, operational_recommendation_allowed, balances, total_verified_cost,
            currency, verified_operation_ids, limitations, evidence_digests, ledger_digest
        ) VALUES (
            $1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11,$12,$13::jsonb,$14::jsonb,
            $15::jsonb,$16
        ) ON CONFLICT (tenant_id, field_id, season_id, ledger_digest) DO NOTHING
        """,
        ledger.tenant_id,
        ledger.field_id,
        ledger.season_id,
        ledger.crop_id,
        ledger.cultivar_id,
        ledger.phenology_stage,
        ledger.as_of,
        ledger.status,
        ledger.operational_recommendation_allowed,
        json.dumps([asdict(item) for item in ledger.balances]),
        ledger.total_verified_cost,
        ledger.currency,
        json.dumps(list(ledger.verified_operation_ids)),
        json.dumps(list(ledger.limitations)),
        json.dumps(list(ledger.evidence_digests)),
        ledger.ledger_digest,
    )
    return _inserted(status)


# ``source`` is a CONSTRAINED enum, not free text. ``migrations/v11_events_bus.sql:47-48``
# declares ``CHECK (source IN ('mobile','web','edge','scheduler','system','ai','sensor'))``
# and ``api/event_bus.py:259`` mirrors it as ``EventSource``. Any other value is rejected:
#   ERROR: new row for relation "events" violates check constraint "events_source_check"
# This path emitted a service/module name and had never met the real constraint — every
# unit test around it runs against a fake connection, which enforces no CHECK at all.
# ``system`` is the enum member for machine-originated events (the same value
# ``irrigation_execution_request_port.py:61`` already uses).
_EMIT_PROJECTION_SQL = """
SELECT emit_event(
    $1::text, 'field'::text, $2::text, $3::uuid, $4::jsonb,
    'system'::text, NULL::text, $5::uuid, $6::timestamptz
)
"""


async def _emit_projection_event(
    conn: Any,
    *,
    event_type: str,
    tenant_id: str,
    field_id: str,
    season_id: str,
    digest: str,
    as_of: Any,
) -> str | None:
    payload = {
        "field_id": field_id,
        "season_id": season_id,
        "state_digest": digest,
        "projection": event_type.removesuffix(".projected"),
    }
    event_id = await conn.fetchval(
        _EMIT_PROJECTION_SQL,
        event_type,
        field_id,
        UUID(str(tenant_id)),
        json.dumps(payload, sort_keys=True),
        None,
        as_of,
    )
    return str(event_id) if event_id is not None else None


def _require_same_scope(
    *, tenant_id: str, field_id: str, season_id: str, row: dict[str, Any]
) -> None:
    for key, expected in (
        ("tenant_id", tenant_id),
        ("field_id", field_id),
        ("season_id", season_id),
    ):
        if str(row.get(key)) != str(expected):
            raise ValueError(f"evidence {key} does not match canonical projection scope")


async def persist_phenology_projection(
    conn: Any,
    state: CanonicalPhenologyState,
    observations: list[PhenologyObservation],
) -> tuple[bool, str | None]:
    """Persist raw observations, canonical state, and outbox event atomically.

    The caller owns the transaction. Replays are idempotent at the evidence,
    state, and event layers.
    """
    expected = set(state.observation_ids)
    supplied = {item.observation_id for item in observations}
    if expected != supplied:
        raise ValueError("phenology observations do not match state observation_ids")
    for item in observations:
        obs = item.normalized()
        if obs.evidence_digest not in set(state.evidence_digests):
            raise ValueError("phenology observation digest is not bound to canonical state")
        await conn.execute(
            """
            INSERT INTO phenology_observations (
                tenant_id, observation_id, field_id, season_id, crop_id, cultivar_id,
                source, stage, observed_at, confidence, evidence_digest
            ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
            ON CONFLICT (tenant_id, observation_id) DO NOTHING
            """,
            state.tenant_id,
            obs.observation_id,
            state.field_id,
            state.season_id,
            state.crop_id,
            state.cultivar_id,
            obs.source,
            obs.stage,
            obs.observed_at,
            obs.confidence,
            obs.evidence_digest,
        )
    inserted = await persist_phenology_state(conn, state)
    event_id = None
    if inserted:
        event_id = await _emit_projection_event(
            conn,
            event_type="agronomy.phenology.projected",
            tenant_id=state.tenant_id,
            field_id=state.field_id,
            season_id=state.season_id,
            digest=state.state_digest,
            as_of=state.as_of,
        )
    return inserted, event_id


async def persist_salinity_projection(
    conn: Any,
    state: CanonicalSalinityState,
    evidence: list[dict[str, Any]],
) -> tuple[bool, str | None]:
    """Persist salinity evidence, state, and one idempotent outbox intent."""
    state_digests = set(state.evidence_digests)
    for row in evidence:
        _require_same_scope(
            tenant_id=state.tenant_id,
            field_id=state.field_id,
            season_id=state.season_id,
            row=row,
        )
        digest = str(row.get("evidence_digest", ""))
        if digest not in state_digests:
            raise ValueError("salinity evidence digest is not bound to canonical state")
        await conn.execute(
            """
            INSERT INTO salinity_evidence_observations (
                tenant_id, evidence_id, field_id, season_id, evidence_type,
                observed_at, evidence_digest, payload
            ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8::jsonb)
            ON CONFLICT (tenant_id, evidence_id) DO NOTHING
            """,
            state.tenant_id,
            str(row["evidence_id"]),
            state.field_id,
            state.season_id,
            str(row["evidence_type"]),
            row["observed_at"],
            digest,
            json.dumps(row.get("payload", {}), sort_keys=True),
        )
    inserted = await persist_salinity_state(conn, state)
    event_id = None
    if inserted:
        event_id = await _emit_projection_event(
            conn,
            event_type="agronomy.salinity.projected",
            tenant_id=state.tenant_id,
            field_id=state.field_id,
            season_id=state.season_id,
            digest=state.state_digest,
            as_of=state.as_of,
        )
    return inserted, event_id


async def persist_nutrient_projection(
    conn: Any,
    ledger: CanonicalNutrientLedger,
    evidence: list[dict[str, Any]],
) -> tuple[bool, str | None]:
    """Persist nutrient evidence, canonical ledger, and one outbox intent."""
    ledger_digests = set(ledger.evidence_digests)
    for row in evidence:
        _require_same_scope(
            tenant_id=ledger.tenant_id,
            field_id=ledger.field_id,
            season_id=ledger.season_id,
            row=row,
        )
        digest = str(row.get("evidence_digest", ""))
        if digest not in ledger_digests:
            raise ValueError("nutrient evidence digest is not bound to canonical ledger")
        await conn.execute(
            """
            INSERT INTO nutrient_evidence_observations (
                tenant_id, field_id, season_id, evidence_type, observed_at,
                evidence_digest, payload
            ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7::jsonb)
            ON CONFLICT (tenant_id, evidence_digest) DO NOTHING
            """,
            ledger.tenant_id,
            ledger.field_id,
            ledger.season_id,
            str(row["evidence_type"]),
            row["observed_at"],
            digest,
            json.dumps(row.get("payload", {}), sort_keys=True),
        )
    inserted = await persist_nutrient_ledger(conn, ledger)
    event_id = None
    if inserted:
        event_id = await _emit_projection_event(
            conn,
            event_type="agronomy.nutrients.projected",
            tenant_id=ledger.tenant_id,
            field_id=ledger.field_id,
            season_id=ledger.season_id,
            digest=ledger.ledger_digest,
            as_of=ledger.as_of,
        )
    return inserted, event_id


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


async def _resolve_irrigation_capability_graph(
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
    """Resolve the current owner-bound graph without publishing or writing it."""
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
    return graph, owner["well_id"]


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
    graph, well_id = await _resolve_irrigation_capability_graph(
        conn,
        tenant_id=tenant_id,
        project_id=project_id,
        machine_id=machine_id,
        pump_id=pump_id,
        controller_id=controller_id,
        package_id=package_id,
        energy_system_id=energy_system_id,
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
        well_id,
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


async def revalidate_persisted_irrigation_graph(
    conn, *, tenant_id: str, field_id: str, season_id: str, capability_digest: str
) -> bool:
    """Rebuild from the exact relational owner and current source versions, without writes.

    A historical graph with missing source identities must be republished. Never
    substitute another package or fall back to an older eligible source version.
    Compare all stable graph facts, not just the six digests; timestamps of the
    fresh evaluation and its newly generated digest are intentionally excluded.
    """
    try:
        row = await conn.fetchrow(
            """
            SELECT tenant_id, project_id, field_id, season_id, well_id, pump_id,
                   machine_id, controller_id, energy_system_id, payload,
                   capability_digest, status, operational_eligible
              FROM canonical_irrigation_capability_graphs
             WHERE tenant_id=$1 AND field_id=$2 AND season_id=$3
             ORDER BY created_at DESC, capability_id DESC LIMIT 1 FOR SHARE
            """,
            UUID(tenant_id),
            field_id,
            season_id,
        )
        # A newer publication supersedes this snapshot, even if its sources
        # are still valid. Never select an older graph by the requested digest.
        if (
            row is None
            or row["capability_digest"] != capability_digest
            or row["status"] != "verified"
            or row["operational_eligible"] is not True
        ):
            return False
        payload = decode_jsonb(row["payload"], {})
        if not isinstance(payload, dict) or payload.get("capability_digest") != capability_digest:
            return False
        identity_keys = (
            "tenant_id",
            "project_id",
            "field_id",
            "season_id",
            "well_id",
            "pump_id",
            "machine_id",
            "controller_id",
            "energy_system_id",
        )
        if any(payload.get(key) != str(row[key]) for key in identity_keys):
            return False
        evidence = payload.get("evidence")
        if not isinstance(evidence, dict):
            return False
        water_source_id = UUID(evidence["well_water_source_id"])
        package_id = UUID(evidence["sprinkler_package_id"])
        current, well_id = await _resolve_irrigation_capability_graph(
            conn,
            tenant_id=tenant_id,
            project_id=row["project_id"],
            machine_id=row["machine_id"],
            pump_id=row["pump_id"],
            controller_id=row["controller_id"],
            package_id=package_id,
            energy_system_id=row["energy_system_id"],
        )
    except (CapabilityInputsUnavailable, KeyError, TypeError, ValueError, AttributeError):
        return False
    if well_id != row["well_id"] or not current.operational_eligible:
        return False
    if current.evidence.get("well_water_source_id") != str(water_source_id):
        return False

    ignored = {"generated_at", "effective_at", "capability_digest"}
    stored = {key: value for key, value in payload.items() if key not in ignored}
    rebuilt = {key: value for key, value in current.to_dict().items() if key not in ignored}
    return json.dumps(stored, sort_keys=True) == json.dumps(rebuilt, sort_keys=True)


# Read-only, same-statement comparison of owner projections for visible seasons.
Identifier = Annotated[str, Field(min_length=1, max_length=128)]


class NutrientScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    field_id: Identifier
    season_ids: list[Identifier] = Field(min_length=2, max_length=24)

    @model_validator(mode="after")
    def unique_seasons(self):
        if len(set(self.season_ids)) != len(self.season_ids):
            raise ValueError("distinct season identifiers required")
        return self


async def stored_nutrient_seasons(conn, tenant_id: str, scope: NutrientScope) -> dict:
    # v226 is tenant-scoped. Resolve visible field and season via the same RLS
    # context as v287. Do not select a winner for conflicting snapshot times.
    records = await conn.fetch(
        """
        WITH ranked AS (
            SELECT l.*, s.status AS season_status,
                   rank() OVER (PARTITION BY l.season_id ORDER BY l.as_of DESC) AS r
              FROM canonical_nutrient_ledgers l
              JOIN fields f ON f.field_id=l.field_id AND f.tenant_id=l.tenant_id
              JOIN seasons s ON s.field_id=l.field_id AND s.season_id=l.season_id
                             AND s.tenant_id=l.tenant_id
                             AND s.status IN ('active', 'closed')
             WHERE l.tenant_id=$1::uuid AND l.field_id=$2 AND l.season_id=ANY($3::text[])
               AND l.as_of <= transaction_timestamp()
        )
        SELECT * FROM ranked WHERE r=1 ORDER BY as_of, season_id LIMIT 25
        """,
        tenant_id,
        scope.field_id,
        scope.season_ids,
    )
    if len(records) != len(scope.season_ids) or {r["season_id"] for r in records} != set(
        scope.season_ids
    ):
        raise ValueError("missing or ambiguous owner projections")
    rows = []
    previous = {}
    seen = set()
    for record in records:
        ledger = nutrient_ledger_from_row(record)
        if (
            ledger.tenant_id != tenant_id
            or ledger.field_id != scope.field_id
            or ledger_inconsistencies(ledger)
        ):
            raise ValueError("invalid owner projection")
        for operation_id in ledger.verified_operation_ids:
            if operation_id in seen:
                raise ValueError("duplicate verified operation")
            seen.add(operation_id)
        changes = {}
        for b in ledger.balances:
            old = previous.get(b.nutrient)
            changes[b.nutrient] = (
                round(b.remaining_requirement_kg_ha - old.remaining_requirement_kg_ha, 6)
                if old and old.actionable and b.actionable
                else None
            )
        rows.append(
            {
                "season_id": ledger.season_id,
                "season_status": record["season_status"],
                "crop_id": ledger.crop_id,
                "as_of": ledger.as_of.isoformat(),
                "ledger_digest": ledger.ledger_digest,
                "status": ledger.status,
                "limitations": list(ledger.limitations),
                "balances": [asdict(b) for b in ledger.balances],
                "remaining_change_kg_ha": changes,
            }
        )
        previous = {b.nutrient: b for b in ledger.balances}
    report = {
        "field_id": scope.field_id,
        "basis": "owner_ledger_snapshots_ordered_by_as_of_without_surplus_carryover",
        "advisory_only": True,
        "seasons": rows,
    }
    return {**report, "comparison_digest": _hash({"tenant_id": tenant_id, **report})}


# Currency-separated actuals. Caller-supplied expense classes are never accepted.
class ExpenseScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    field_id: str = Field(min_length=1, max_length=128)
    season_id: str = Field(min_length=1, max_length=128)


_Label = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S(.*\S)?$")]


class _BookPolicy(BaseModel):
    """Deployment configuration, not an API schema or proof of approval."""

    model_config = ConfigDict(extra="forbid", strict=True)
    reference: _Label
    revision: _Label
    valid_from: date
    valid_through: date
    categories: dict[_Label, Literal["CAPEX", "OPEX"]] = Field(min_length=1)

    @model_validator(mode="after")
    def check_range(self):
        if self.valid_through < self.valid_from:
            raise ValueError("invalid accounting policy dates")
        return self


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in accounting policy")
        result[key] = value
    return result


def _book_policy(tenant_id: str) -> tuple[_BookPolicy | None, str | None]:
    # An explicitly empty deployment variable has the same meaning as absent.
    # A configured policy still requires both values and exact pin validation.
    raw = os.getenv("SAHOOL_BOOK_POLICY_JSON") or None
    pin = os.getenv("SAHOOL_BOOK_POLICY_SHA256") or None
    if raw is None and pin is None:
        return None, None
    if not raw or hashlib.sha256(raw.encode()).hexdigest() != pin:
        raise ValueError("missing or inconsistent accounting policy configuration")
    tenant = str(UUID(tenant_id))
    document = json.loads(raw, object_pairs_hook=_unique_pairs)
    if not isinstance(document, dict) or any(str(UUID(key)) != key for key in document):
        raise ValueError("canonical tenant identifiers required")
    if tenant not in document:
        return None, None
    scoped = json.dumps({tenant: document[tenant]}, sort_keys=True, separators=(",", ":"))
    policy = _BookPolicy.model_validate_json(json.dumps(document[tenant]))
    return policy, hashlib.sha256(scoped.encode()).hexdigest()


async def booked_expenses(conn, tenant_id: str, scope: ExpenseScope) -> dict:
    # Each posted expense contributes exactly once in one statement snapshot.
    # No classification by substring, estimated price, amount or payment method.
    policy, digest = _book_policy(tenant_id)
    rows = await conn.fetch(
        f"""
        WITH posted AS (
            SELECT e.currency, e.amount, e.entry_id, e.request_digest,
                   CASE WHEN e.occurred_on BETWEEN $5::date AND $6::date
                        THEN $4::jsonb ->> e.category END AS bucket
              FROM farm_ledger_entries e {BOOK_ENTRY_LINK_JOIN}
             WHERE e.tenant_id=$1::uuid AND {BOOK_ENTRY_FIELD}=$2 AND e.season_id=$3
               AND e.entry_type='expense' AND e.sync_status='synced'
               AND e.reverses_entry_id IS NULL
               AND EXISTS (SELECT 1 FROM fields f
                           WHERE f.tenant_id=e.tenant_id AND f.field_id={BOOK_ENTRY_FIELD})
               AND NOT EXISTS (SELECT 1 FROM farm_ledger_entries r
                               WHERE r.tenant_id=e.tenant_id AND r.reverses_entry_id=e.entry_id
                                 AND r.sync_status='synced')
        )
        SELECT currency, count(*) AS entries, sum(amount) AS amount,
               (SELECT s.status FROM seasons s WHERE s.tenant_id=$1::uuid
                   AND s.field_id=$2 AND s.season_id=$3) AS season_status,
               encode(sha256(convert_to(jsonb_agg(
                    jsonb_build_array(entry_id, request_digest)
                    ORDER BY entry_id COLLATE "C")::text, 'UTF8')), 'hex') AS entries_digest,
               coalesce(sum(amount) FILTER (WHERE bucket='CAPEX'), 0.00) AS capex,
               coalesce(sum(amount) FILTER (WHERE bucket='OPEX'), 0.00) AS opex,
               coalesce(sum(amount) FILTER (WHERE bucket IS NULL), 0.00) AS unclassified,
               count(*) FILTER (WHERE bucket IS NULL) AS unmapped_entries
          FROM posted GROUP BY currency ORDER BY currency
        """,
        tenant_id,
        scope.field_id,
        scope.season_id,
        json.dumps(policy.categories if policy else {}),
        policy.valid_from if policy else None,
        policy.valid_through if policy else None,
    )
    if any(not row["amount"].is_finite() for row in rows):
        raise ValueError("nonfinite ledger amount")
    status = "empty"
    if rows:
        status = "unclassified"
        if policy:
            unresolved = sum(r["unmapped_entries"] for r in rows)
            if not unresolved:
                status = "classified"
            elif unresolved < sum(r["entries"] for r in rows):
                status = "partial"
    return {
        **scope.model_dump(),
        # Include the lifecycle dependency in the feasibility fingerprint.
        # Legacy entries without a matching season are still booked facts.
        "season_status": rows[0]["season_status"] if rows else None,
        "basis": "visible_synced_unreversed_book_expenses",
        "included_in_feasibility": False,
        "totals": [
            {"currency": row["currency"], "entries": row["entries"], "amount": str(row["amount"])}
            for row in rows
        ],
        "effective_entry_digests": {row["currency"]: row["entries_digest"] for row in rows},
        "classification": {
            "status": status,
            "policy_digest": digest,
            "policy_ref": policy.reference if policy else None,
            "revision": policy.revision if policy else None,
            "rows": [
                {
                    "currency": row["currency"],
                    "capex": str(row["capex"]),
                    "opex": str(row["opex"]),
                    "unclassified": str(row["unclassified"]),
                    "unmapped_entries": row["unmapped_entries"],
                }
                for row in rows
            ],
        },
    }
