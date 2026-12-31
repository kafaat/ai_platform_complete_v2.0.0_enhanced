"""Tenant-scoped repositories for persisted canonical agricultural truth.

All functions require a connection already scoped by ``tenant_connection`` or an
explicit worker transaction that set ``app.current_tenant``. Callers provide
identifiers only; canonical objects are reconstructed from persisted rows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, DecimalException
from typing import Annotated, Any
from uuid import UUID

from core.season_phenology import resolve_crop_id
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.canonical_energy_microgrid_capability import energy_matches_loads
from api.canonical_irrigation_capability_graph import (
    build_canonical_irrigation_capability_graph,
)
from api.canonical_nutrient_ledger import (
    CanonicalNutrientLedger,
    NutrientBalance,
    _hash,
    ledger_inconsistencies,
    nutrient_requirement_changes,
)
from api.canonical_phenology_state import (
    PHENOLOGY_MAX_AGE_DAYS,
    PHENOLOGY_MIN_CONFIDENCE,
    PHENOLOGY_PROJECTION_CONTRACT,
    CanonicalPhenologyState,
    PhenologyEvidenceScope,
    PhenologyObservation,
    RemoteSensingStageEvidence,
    build_canonical_phenology_state,
    require_evidence_scope,
)
from api.canonical_salinity_state import (
    CanonicalSalinityState,
    WaterQualityEvidence,
    build_canonical_salinity_state,
)
from api.field_season_projection import first_season_crop
from api.lab_store import _advisor_soil_rows
from shared.agronomy.scheduled_depth import DEPTH_BEHIND_VOLUME_SQL
from shared.owner_calls import owner_db
from shared.owner_calls import required as owner_calls_required

logger = logging.getLogger(__name__)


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
        "ORDER BY created_at DESC, season_id LIMIT 1",
        field_id,
    )
    return str(row["season_id"]) if row else None


# The boundary as a shape, not as it was written: about a centimetre, whichever corner comes first.
# A boundary PostGIS cannot read is compared as it is stored.
_FIELD_MATERIAL_SQL = """
SELECT f.crop, f.irrigation_type,
       COALESCE(ST_AsText(ST_Normalize(ST_Multi(ST_SnapToGrid(ST_Force2D(f.geom), 1e-7))), 7),
                f.geometry::text) AS boundary,
       s.season_id, s.crops, s.cultivar, s.sowing_date, s.irrigation_type AS season_irrigation_type,
       s.status
  FROM fields f
  LEFT JOIN LATERAL (
       SELECT * FROM seasons x
        WHERE x.tenant_id = f.tenant_id AND x.field_id = f.field_id AND x.status = 'active'
        ORDER BY x.created_at DESC, x.season_id LIMIT 1) s ON true
 WHERE f.tenant_id = $1::uuid AND f.field_id = $2
"""


_SOIL_MATERIAL = (
    "result_id",
    "zone_id",
    "analyte",
    "method_code",
    "unit",
    "depth_cm_from",
    "depth_cm_to",
    "sampled_on",
)


async def field_material_digest(conn: Any, *, tenant_id: str, field_id: str) -> str | None:
    """One digest of what advice about a field rests on, or ``None`` for a field that is not there.

    Its boundary, crop and irrigation; of its active season the id, crops (the first one leads),
    cultivar, sowing date, irrigation and status; and the approved soil results the advisor reads.
    Two equal digests mean the same field; notes, targets, yields, a planned season and who approved
    a result when are not in it (ADR-0055). A read that fails raises: it is no field without results.
    """
    row = await conn.fetchrow(_FIELD_MATERIAL_SQL, tenant_id, field_id)
    if row is None:
        return None

    def said(value: Any) -> str | None:
        return str(value).strip() or None if value is not None else None

    state = {key: said(value) for key, value in dict(row).items() if key != "crops"}
    state["crops"] = [said(crop) for crop in decode_jsonb(row["crops"], None) or []]
    soil = [
        {key: said(result[key]) for key in _SOIL_MATERIAL}
        | {"value": decode_jsonb(result["value_json"], None)}
        for result in await _advisor_soil_rows(
            conn, tenant_id=tenant_id, field_id=field_id, limit=None
        )
    ]
    # Sorted here: the order of the query is the collation's of this database.
    state["soil"] = sorted(soil, key=lambda result: json.dumps(result, sort_keys=True))
    blob = json.dumps({"schema": "field_material_state.v1", **state}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


async def load_season_cultivar(conn: Any, *, season_id: str) -> str | None:
    """The season's cultivar as its owner records it (``seasons.cultivar``); None when absent."""
    row = await conn.fetchrow("SELECT cultivar FROM seasons WHERE season_id=$1", season_id)
    cultivar = str(row["cultivar"] or "").strip() if row else ""
    return cultivar or None


def _phenology_owner_matches(
    owner: Any, *, crop_id: str, cultivar_id: str | None, sowing_date: Any, as_of: datetime
) -> bool:
    owner_crop = resolve_crop_id(first_season_crop(owner["owner_crops"]))
    owner_cultivar = (owner["owner_cultivar"] or "").strip() or None
    return (
        owner_crop == crop_id
        and owner_cultivar == cultivar_id
        and owner["owner_sowing_date"] == sowing_date
        and (
            # The end of a running season is only planned: a late harvest still stands in the field.
            owner["owner_status"] == "active"
            or (
                owner["owner_status"] == "closed"
                and (owner["owner_season_end"] is None or as_of.date() <= owner["owner_season_end"])
            )
        )
    )


async def load_phenology_state(
    conn: Any, *, field_id: str, season_id: str, as_of: datetime | None = None
) -> CanonicalPhenologyState | None:
    """Return current owner-bound context, with no fallback to older stored projections."""
    qualified = await _phenology_with_evidence(
        conn, field_id=field_id, season_id=season_id, as_of=as_of
    )
    return qualified[0] if qualified else None


async def _phenology_with_evidence(
    conn: Any, *, field_id: str, season_id: str, as_of: datetime | None = None
) -> tuple[CanonicalPhenologyState, str | None] | None:
    """Read one immutable projection and its matching, current agronomist witness."""
    cutoff = as_of if as_of is not None else datetime.now(UTC)
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("phenology read cutoff must be timezone-aware")
    oldest = cutoff - timedelta(days=PHENOLOGY_MAX_AGE_DAYS)
    row = await conn.fetchrow(
        """
        SELECT p.*, s.crops AS owner_crops, s.cultivar AS owner_cultivar,
               s.sowing_date AS owner_sowing_date, s.season_end AS owner_season_end,
               s.status AS owner_status,
               observations.has_current_observation, observations.has_omitted_observation,
               observations.agronomist_ref,
               EXISTS (
                   SELECT 1 FROM events e
                   WHERE e.tenant_id=p.tenant_id AND e.entity_type='field'
                     AND e.entity_id=p.field_id AND e.event_type='agronomy.phenology.projected'
                     AND e.payload->>'season_id'=p.season_id
                     AND e.payload->>'state_digest'=p.state_digest
                     AND e.payload->>'projection_contract'=$6
               ) AS has_qualified_projection
        FROM canonical_phenology_states p
        JOIN seasons s USING (tenant_id, field_id, season_id)
        JOIN fields f USING (tenant_id, field_id)
        CROSS JOIN LATERAL (
            SELECT bool_or(proof.matches) AS has_current_observation,
                   min(o.observation_id) FILTER (
                       WHERE proof.matches AND o.source='agronomist'
                   ) AS agronomist_ref,
                   bool_or(NOT (p.observation_ids ? o.observation_id)) AS has_omitted_observation
            FROM phenology_observations o
            CROSS JOIN LATERAL (
                SELECT p.observation_ids ? o.observation_id
                       AND p.evidence_digests ? o.evidence_digest
                       AND o.stage=p.observed_stage AND o.confidence >= $5
                       AND o.observed_at >= $4
                       AND (o.observed_at AT TIME ZONE 'UTC')::date >= p.sowing_date AS matches
            ) proof
            WHERE o.tenant_id=p.tenant_id AND o.field_id=p.field_id
              AND o.season_id=p.season_id AND o.crop_id=p.crop_id
              AND o.cultivar_id IS NOT DISTINCT FROM p.cultivar_id
              AND o.observed_at <= p.as_of
              AND ((o.observed_at >= p.as_of - make_interval(hours => $7)
                    AND (o.observed_at AT TIME ZONE 'UTC')::date >= p.sowing_date)
                   OR p.evidence_digests ? o.evidence_digest)
        ) observations
        WHERE p.field_id=$1 AND p.season_id=$2 AND p.as_of BETWEEN $4 AND $3
        ORDER BY p.as_of DESC, p.created_at DESC LIMIT 1
        """,
        field_id,
        season_id,
        cutoff,
        oldest,
        PHENOLOGY_MIN_CONFIDENCE,
        PHENOLOGY_PROJECTION_CONTRACT,
        PHENOLOGY_MAX_AGE_DAYS * 24,
    )
    if (
        not row
        or not row["has_qualified_projection"]
        or row["has_omitted_observation"]
        or not _phenology_owner_matches(
            row,
            crop_id=row["crop_id"],
            cultivar_id=row["cultivar_id"],
            sowing_date=row["sowing_date"],
            as_of=row["as_of"],
        )
    ):
        return None
    if row["status"] == "observed" and not row["has_current_observation"]:
        return None
    state = CanonicalPhenologyState(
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

    ref = row.get("agronomist_ref") if state.status == "observed" else None
    return state, ref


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
    """Decode a stored projection for both single and multi-season reads."""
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
    from api.idempotency import read_optional

    limitations = []
    context = {"season_id": season_id, "limitations": limitations}
    phenology = await read_optional(
        conn,
        "phenology",
        limitations,
        _phenology_with_evidence,
        field_id=field_id,
        season_id=season_id,
    )
    context["phenology"] = phenology[0] if phenology else None
    if phenology and phenology[1]:
        context["agronomist_stage_ref"] = phenology[1]
    for name, reader in (
        ("salinity", load_salinity_state),
        ("nutrients", load_nutrient_ledger),
    ):
        context[name] = await read_optional(
            conn, name, limitations, reader, field_id=field_id, season_id=season_id
        )
    return context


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
    projection_contract: str | None = None,
) -> str | None:
    payload = {
        "field_id": field_id,
        "season_id": season_id,
        "state_digest": digest,
        "projection": event_type.removesuffix(".projected"),
    }
    if projection_contract is not None:
        payload["projection_contract"] = projection_contract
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
    *,
    remote_sensing: RemoteSensingStageEvidence | None = None,
    received_at: datetime | None = None,
) -> tuple[bool, str | None]:
    """Rebuild the claimed projection from owner-bound evidence, then write it atomically."""
    now = datetime.now(UTC)
    if received_at is not None and (received_at.tzinfo is None or received_at.utcoffset() is None):
        raise ValueError("phenology receipt time must be timezone-aware")
    cutoff = min(received_at, now) if received_at is not None else now
    if state.as_of.tzinfo is None or state.as_of.utcoffset() is None or state.as_of > cutoff:
        raise ValueError("phenology projection time invalid")
    # The queue has no owner measurement or sealed cutoff for an asserted GDD total.
    if state.accumulated_gdd is not None:
        raise ValueError("phenology GDD lacks owner evidence")
    scope = PhenologyEvidenceScope(
        state.tenant_id, state.field_id, state.season_id, state.crop_id, state.cultivar_id
    )
    from api.idempotency import take_lock

    # The field first, as its deletion does: the other order lets the two wait for each other.
    # Neither is waited for without a limit: the worker asks again later, and has four connections.
    await take_lock(
        conn,
        "SELECT 1 FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR KEY SHARE",
        scope.tenant_id,
        scope.field_id,
    )
    await take_lock(
        conn,
        "SELECT 1 FROM seasons WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3"
        " FOR NO KEY UPDATE",
        scope.tenant_id,
        scope.field_id,
        scope.season_id,
    )
    owner = await conn.fetchrow(
        """
        SELECT s.crops AS owner_crops, s.cultivar AS owner_cultivar,
               s.sowing_date AS owner_sowing_date, s.season_end AS owner_season_end,
               s.status AS owner_status
        FROM seasons s JOIN fields f USING (tenant_id, field_id)
        WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3
        FOR NO KEY UPDATE OF s
        """,
        scope.tenant_id,
        scope.field_id,
        scope.season_id,
    )
    if not owner or not _phenology_owner_matches(
        owner,
        crop_id=scope.crop_id,
        cultivar_id=scope.cultivar_id,
        sowing_date=state.sowing_date,
        as_of=state.as_of.astimezone(UTC),
    ):
        raise ValueError("phenology projection does not match owner season")
    for observation in observations:
        require_evidence_scope(observation.scope, scope, required=True)
    if remote_sensing is not None:
        require_evidence_scope(remote_sensing.scope, scope, required=True)
    rebuilt = build_canonical_phenology_state(
        tenant_id=scope.tenant_id,
        field_id=scope.field_id,
        season_id=scope.season_id,
        crop=scope.crop_id,
        cultivar_id=scope.cultivar_id,
        sowing_date=owner["owner_sowing_date"],
        as_of=state.as_of,
        observations=observations,
        remote_sensing=remote_sensing,
    )
    if rebuilt != state or any(
        isinstance(value, bool)
        for value in (state.days_since_sowing, state.confidence, state.gdd_fraction)
    ):
        raise ValueError("phenology projection does not match recomputed state")

    normalized = sorted(
        (item.normalized() for item in observations), key=lambda item: item.observation_id
    )
    submitted_digests = {item.evidence_digest for item in normalized}
    if remote_sensing is not None:
        submitted_digests.add(remote_sensing.normalized().evidence_digest)
    # The locked owner season serializes writers before this coverage check. Include
    # older rows only when the submission reuses their digest, so changing an ID
    # cannot give a stale capture a new timestamp and make it eligible again.
    if await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM phenology_observations o
            WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.season_id=$3
              AND o.crop_id=$4 AND o.cultivar_id IS NOT DISTINCT FROM $5::text
              AND o.observed_at <= $6
              AND ((o.observed_at >= $7 AND (o.observed_at AT TIME ZONE 'UTC')::date >= $8)
                   OR o.evidence_digest = ANY($10::text[]))
              AND NOT (o.observation_id = ANY($9::text[]))
        )
        """,
        scope.tenant_id,
        scope.field_id,
        scope.season_id,
        scope.crop_id,
        scope.cultivar_id,
        rebuilt.as_of,
        rebuilt.as_of - timedelta(days=PHENOLOGY_MAX_AGE_DAYS),
        rebuilt.sowing_date,
        [item.observation_id for item in normalized],
        sorted(submitted_digests),
    ):
        raise ValueError("phenology projection omits existing scoped evidence")
    for item in normalized:
        await _persist_phenology_observation(conn, scope, item)
    inserted = await persist_phenology_state(conn, rebuilt)
    if inserted:
        event_id = await _emit_projection_event(
            conn,
            event_type="agronomy.phenology.projected",
            tenant_id=rebuilt.tenant_id,
            field_id=rebuilt.field_id,
            season_id=rebuilt.season_id,
            digest=rebuilt.state_digest,
            as_of=rebuilt.as_of,
            projection_contract=PHENOLOGY_PROJECTION_CONTRACT,
        )
    else:
        event_id = await conn.fetchval(
            """
            SELECT event_id FROM events
            WHERE tenant_id=$1::uuid AND entity_type='field' AND entity_id=$2
              AND event_type='agronomy.phenology.projected'
              AND payload->>'season_id'=$3 AND payload->>'state_digest'=$4
              AND payload->>'projection_contract'=$5
            ORDER BY recorded_at, event_id LIMIT 1
            """,
            rebuilt.tenant_id,
            rebuilt.field_id,
            rebuilt.season_id,
            rebuilt.state_digest,
            PHENOLOGY_PROJECTION_CONTRACT,
        )
    if event_id is None:
        raise ValueError("phenology projection has no qualified outbox receipt")
    return inserted, str(event_id)


async def _persist_phenology_observation(
    conn: Any, scope: PhenologyEvidenceScope, obs: PhenologyObservation
) -> None:
    body = (
        scope.field_id,
        scope.season_id,
        scope.crop_id,
        scope.cultivar_id,
        obs.source,
        obs.stage,
        obs.observed_at,
        obs.confidence,
        obs.evidence_digest,
    )
    inserted = await conn.execute(
        """
        INSERT INTO phenology_observations (
            tenant_id, observation_id, field_id, season_id, crop_id, cultivar_id,
            source, stage, observed_at, confidence, evidence_digest
        ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
        ON CONFLICT (tenant_id, observation_id) DO NOTHING
        """,
        scope.tenant_id,
        obs.observation_id,
        *body,
    )
    if not _inserted(inserted):
        existing = await conn.fetchrow(
            """
            SELECT field_id, season_id, crop_id, cultivar_id, source, stage,
                   observed_at, confidence, evidence_digest
            FROM phenology_observations WHERE tenant_id=$1::uuid AND observation_id=$2
            """,
            scope.tenant_id,
            obs.observation_id,
        )
        if existing is None or tuple(existing.values()) != body:
            raise ValueError("phenology observation ID has different immutable contents")


_WATER_QUALITY_PRODUCER = "water_quality_sample.record.v1"


def _water_quality_claim(source):
    from api.idempotency import evidence_request_id, request_digest

    scope = {key: source[key] for key in ("tenant_id", "field_id", "season_id")}
    water = source["water_quality"]
    digest = request_digest(source)
    state = build_canonical_salinity_state(
        **scope,
        as_of=datetime.fromisoformat(source["recorded_at"]),
        crop_id=source["crop_id"],
        cultivar_id=source["cultivar_id"],
        phenology_stage="unknown",
        soil=None,
        drainage=None,
        tolerance=None,
        water=WaterQualityEvidence(
            ecw_dsm=float(water["ec_ds_m"]),
            sampled_at=datetime.fromisoformat(water["sampled_at"]),
            evidence_digest=digest,
            sar=water.get("sar"),
            chloride_mg_l=water.get("chloride_mg_l"),
            boron_mg_l=water.get("boron_mg_l"),
            rsc_meq_l=water.get("rsc_meq_l"),
        ),
    )
    evidence = dict(
        **scope,
        evidence_id=f"water-quality:{source['sample_id']}:{scope['field_id']}",
        evidence_type="water_quality",
        observed_at=water["sampled_at"],
        evidence_digest=digest,
        payload=source,
    )
    return (
        evidence_request_id(_WATER_QUALITY_PRODUCER, digest),
        asdict(state),
        [evidence],
    )


def validate_water_claim(request_id, claim, evidence):
    """Recompute the producer's immutable snapshot, even if a later sample has arrived."""
    if any(e.get("payload", {}).get("producer") == _WATER_QUALITY_PRODUCER for e in evidence):
        expected, state, rows = _water_quality_claim(evidence[0]["payload"])
        if (
            str(request_id) != expected
            or rows != evidence
            or json.loads(json.dumps(state)) != claim
        ):
            raise ValueError("WATER_CLAIM_MISMATCH")


async def enqueue_water_projection(conn, tenant_id, field_id, sample):
    """Called inside the original farm-scoped command and its idempotency boundary."""
    if (
        os.getenv("SAHOOL_WATER_QUALITY_PROJECTIONS") != "1"
        or not field_id
        or sample.get("already_approved")
        or not sample["decision_grade"]
        or sample["pending_second_approval"]
    ):
        return sample

    def skip(reason):
        return {**sample, "projection": {"status": "not_applicable", "reason": reason}}

    from api.irrigation_source_binding import resolve_active_bindings
    from shared.agronomy.agronomic_settings import enabled_links

    if not (await enabled_links(conn, tenant_id, field_id, ["salinity"]))["salinity"]:
        return skip("farm_link_disabled")
    at = datetime.fromisoformat(sample["created_at"]).astimezone(UTC)
    seasons = await conn.fetch(
        "SELECT season_id,crops,cultivar,sowing_date,season_end FROM seasons "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active' LIMIT 2 FOR SHARE",
        tenant_id,
        field_id,
    )
    if len(seasons) != 1:
        return skip("single_active_season_required")
    season = seasons[0]
    crops = decode_jsonb(season["crops"], [])
    if (
        not isinstance(crops, list)
        or len(crops) != 1
        or not isinstance(crops[0], str)
        or not crops[0].strip()
    ):
        return skip("single_crop_required")
    sampled = datetime.fromisoformat(sample["sampled_at"]).astimezone(UTC)
    if (
        not season["sowing_date"]
        or sampled.date() < season["sowing_date"]
        or sampled > at
        or (season["season_end"] and at.date() > season["season_end"])
    ):
        return skip("sample_outside_season")
    bindings = await resolve_active_bindings(conn, field_id, now=at)
    if len(bindings) != 1:
        return skip("single_source_required")
    binding = bindings[0]
    water = binding["water_quality"]
    if (
        binding["water_quality_sample_id"] != sample["sample_id"]
        or binding["water_source_id"] != sample["water_source_id"]
        or not water
        or water.get("ec_ds_m") is None
        or any(binding.get(k + "_hazard_present") for k in ("late", "unvalidated", "pending"))
    ):
        return skip("current_approved_conductivity_required")

    season_id = season["season_id"]
    request_id, state, evidence = _water_quality_claim(
        dict(
            producer=_WATER_QUALITY_PRODUCER,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            crop_id=crops[0].strip(),
            cultivar_id=season["cultivar"],
            recorded_at=at.isoformat(),
            water_source_id=sample["water_source_id"],
            sample_id=sample["sample_id"],
            water_quality=water,
        )
    )
    await conn.execute(
        "INSERT INTO canonical_projection_requests "
        "(request_id, tenant_id, projection_type, field_id, season_id, canonical_payload, evidence_payload) "
        "VALUES ($1::uuid,$2::uuid,'salinity',$3,$4,$5::jsonb,$6::jsonb)",
        request_id,
        tenant_id,
        field_id,
        season_id,
        json.dumps(state),
        json.dumps(evidence),
    )
    event_id = await conn.fetchval(
        _EMIT_PROJECTION_SQL,
        "agronomy.projection.requested",
        field_id,
        UUID(tenant_id),
        json.dumps({"request_id": request_id}),
        None,
        at,
    )
    if not event_id:
        raise RuntimeError("projection request has no outbox event")
    return {**sample, "projection": {"request_id": request_id, "event_id": str(event_id)}}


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


# The existing, platform-owned v174 battery row remains the source of truth.
# Nothing in this contract contacts a device or treats a client-supplied digest
# as live telemetry. The owning writer must certify the complete observation.
BMS_OBSERVATION_SCHEMA = "owner_bms_observation.v1"


def _bms_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _bms_is_digest(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _bms_time(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise CapabilityInputsUnavailable("BMS timestamp requires explicit timezone")
    return value.astimezone(UTC)


def _bms_number(value: Any) -> Decimal:
    # SQL numeric values are Decimal; evidence JSON must carry an actual number.
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise CapabilityInputsUnavailable("invalid BMS numeric input")
    number = Decimal(str(value))
    if not number.is_finite():
        raise CapabilityInputsUnavailable("nonfinite BMS numeric input")
    return number


def _validated_certified_battery_observation(
    row: Any, *, tenant_id: UUID, project_id: UUID, energy_system_id: UUID, now: datetime
) -> dict[str, Any]:
    """Decode and bind the owner's certified, current BMS observation to v174 truth.

    The evidence envelope is stored on the owner row, not provided by a requester.
    The hash ties the full envelope to its certification; a source reference and
    source digest identify provenance. They do not prove an external device has
    actually been connected, and no energy is inferred from nameplate capacity.
    """
    try:
        scope = {
            "tenant_id": str(tenant_id),
            "project_id": str(project_id),
            "energy_system_id": str(energy_system_id),
            "battery_id": str(row["battery_id"]),
        }
        if row["certification_status"] != "certified" or any(
            str(row[key]) != value for key, value in scope.items()
        ):
            raise CapabilityInputsUnavailable("BMS owner scope or certification mismatch")
        evidence = decode_jsonb(row["evidence"], {})
        if not isinstance(evidence, dict):
            raise CapabilityInputsUnavailable("owner BMS evidence required")
        observation = evidence.get("bms_observation")
        if not isinstance(observation, dict):
            raise CapabilityInputsUnavailable("owner BMS observation required")
        digest = row["evidence_digest"]
        if (
            observation.get("schema_version") != BMS_OBSERVATION_SCHEMA
            or not _bms_is_digest(digest)
            or _bms_digest(observation) != digest
            or any(observation.get(key) != value for key, value in scope.items())
            or observation.get("exclusive_project_id") != str(project_id)
            or not _bms_is_digest(observation.get("physical_identity_digest"))
            or not _bms_is_digest(observation.get("source_digest"))
            or not isinstance(observation.get("source_ref"), str)
            or not observation["source_ref"].strip()
            or len(observation["source_ref"]) > 1024
        ):
            raise CapabilityInputsUnavailable("BMS evidence digest, provenance or scope mismatch")

        now = _bms_time(now)
        observed = _bms_time(observation["observed_at"])
        until = _bms_time(observation["valid_until"])
        age = _bms_number(observation["maximum_age_seconds"])
        if (
            observed != _bms_time(row["measured_at"])
            or not observed <= now < until
            or not 0 < _bms_number((until - observed).total_seconds()) <= age
        ):
            raise CapabilityInputsUnavailable(
                "BMS observation stale, future or outside owner age limit"
            )

        # Every datum used for the canonical proof is bound to the owner row
        # and complete observation. Dynamic power limits may only lower the
        # engineering bounds. The BMS must state effective DC capacity and AC
        # deliverable energy independently; neither is estimated here.
        column_map = {
            "soc_percent": "live_soc_percent",
            "state_of_health_percent": "state_of_health_percent",
            "temperature_c": "temperature_c",
            "usable_energy_kwh": "usable_energy_kwh",
            "minimum_soc_percent": "minimum_soc_percent",
            "emergency_reserve_percent": "emergency_reserve_percent",
        }
        values = {key: _bms_number(observation[key]) for key in column_map}
        if any(values[key] != _bms_number(row[column]) for key, column in column_map.items()):
            raise CapabilityInputsUnavailable("BMS observation disagrees with certified row")
        if (
            row["chemistry"] != observation["chemistry"]
            or row["bms_status"] != observation["bms_status"]
            or observation["bms_status"] not in {"normal", "ready"}
        ):
            raise CapabilityInputsUnavailable("BMS chemistry or readiness mismatch")
        nominal = _bms_number(row["nominal_energy_kwh"])
        capacity = _bms_number(observation["effective_dc_capacity_kwh"])
        efficiency = _bms_number(observation["dc_to_ac_discharge_efficiency"])
        budget = _bms_number(observation["available_discharge_energy_kwh"])
        charge = _bms_number(observation["maximum_charge_kw"])
        discharge = _bms_number(observation["maximum_discharge_kw"])
        reserve = max(values["minimum_soc_percent"], values["emergency_reserve_percent"])
        available_above_reserve = (
            capacity * efficiency * max(Decimal(0), values["soc_percent"] - reserve) / 100
        )
        if (
            not 0 <= values["soc_percent"] <= 100
            or not 70 <= values["state_of_health_percent"] <= 100
            or not 0 <= values["temperature_c"] <= 45
            or not 0 <= values["minimum_soc_percent"] <= 100
            or not 0 <= values["emergency_reserve_percent"] <= 100
            or not 0 < values["usable_energy_kwh"] <= nominal
            or not 0 < capacity <= nominal
            or not 0 < efficiency <= 1
            or not 0 <= budget <= min(values["usable_energy_kwh"], available_above_reserve)
            or not 0
            <= charge
            <= min(_bms_number(row["maximum_charge_kw"]), _bms_number(row["continuous_power_kw"]))
            or not 0
            <= discharge
            <= min(
                _bms_number(row["maximum_discharge_kw"]), _bms_number(row["continuous_power_kw"])
            )
            or (budget > 0 and discharge <= 0)
        ):
            raise CapabilityInputsUnavailable("BMS observation exceeds certified physical bounds")

        # Match the canonical product's six-decimal AC budget and reserve
        # semantics exactly. Round energy and dynamic power down, never up.
        precision = Decimal("0.000001")
        budget = budget.quantize(precision, rounding=ROUND_DOWN)
        charge = charge.quantize(precision, rounding=ROUND_DOWN)
        discharge = discharge.quantize(precision, rounding=ROUND_DOWN)
        if budget > 0 and discharge <= 0:
            raise CapabilityInputsUnavailable("positive BMS budget requires deliverable power")
        battery = {
            **scope,
            **{key: float(value) for key, value in values.items()},
            "certification_status": "certified",
            "chemistry": observation["chemistry"],
            "bms_status": observation["bms_status"],
            "evidence_digest": digest,
            "observed_at": observed.isoformat(),
            "valid_until": until.isoformat(),
            "available_discharge_energy_kwh": float(budget),
            "effective_dc_capacity_kwh": float(capacity),
            "dc_to_ac_discharge_efficiency": float(efficiency),
            "maximum_charge_kw": float(charge),
            "maximum_discharge_kw": float(discharge),
        }
        system_binding = {
            "energy_system_id": str(energy_system_id),
            "battery_id": scope["battery_id"],
            "maximum_battery_reading_age_seconds": float(age),
        }
        canonical = {
            **scope,
            "observed_at": battery["observed_at"],
            "valid_until": battery["valid_until"],
            "maximum_age_seconds": float(age),
            "evidence_digest": digest,
            "effective_dc_capacity_kwh": battery["effective_dc_capacity_kwh"],
            "usable_energy_kwh": battery["usable_energy_kwh"],
            "dc_to_ac_discharge_efficiency": battery["dc_to_ac_discharge_efficiency"],
            "soc_percent": battery["soc_percent"],
            "reserve_soc_percent": float(reserve),
            "state_of_health_percent": battery["state_of_health_percent"],
            "available_discharge_energy_kwh": battery["available_discharge_energy_kwh"],
            "maximum_discharge_kw": battery["maximum_discharge_kw"],
        }
        # Avoid serializing infinite values after converting a PostgreSQL NUMERIC.
        canonical_digest = _bms_digest(canonical)
        _bms_digest(battery)
        return {
            "battery": battery,
            "system_binding": system_binding,
            "canonical_observation": canonical,
            "battery_observation_digest": canonical_digest,
            "physical_identity_digest": observation["physical_identity_digest"],
            "source_observation_digest": digest,
            "exclusive_project_id": observation["exclusive_project_id"],
        }
    except (KeyError, TypeError, ValueError, OverflowError, DecimalException) as exc:
        if isinstance(exc, CapabilityInputsUnavailable):
            raise
        raise CapabilityInputsUnavailable("malformed owner BMS observation") from exc


async def load_certified_battery_observation(
    conn,
    *,
    tenant_id: UUID,
    project_id: UUID,
    energy_system_id: UUID,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read one existing owner-bound BMS row; no fallback to older certified data.

    Use the caller's tenant transaction and hold the battery and energy-system
    rows until the caller finishes. A reservation writer can hold FOR UPDATE on
    that same owner row in its transaction before invoking this read.
    """
    if owner_calls_required():
        raise CapabilityInputsUnavailable("BMS requires a reviewed fixed owner routine")
    if not conn.is_in_transaction():
        raise CapabilityInputsUnavailable("BMS read requires existing tenant transaction")
    rows = await conn.fetch(
        """
        SELECT b.id AS battery_id, b.tenant_id, e.project_id, b.energy_system_id,
               b.chemistry, b.nominal_energy_kwh, b.usable_energy_kwh,
               b.continuous_power_kw, b.maximum_charge_kw, b.maximum_discharge_kw,
               b.minimum_soc_percent, b.emergency_reserve_percent, b.live_soc_percent,
               b.state_of_health_percent, b.temperature_c, b.bms_status, b.measured_at,
               b.certification_status, b.evidence_digest, b.evidence
          FROM irrigation_battery_systems b
          JOIN irrigation_energy_systems e ON e.tenant_id=b.tenant_id AND e.id=b.energy_system_id
         WHERE b.tenant_id=$1 AND e.project_id=$2 AND b.energy_system_id=$3
           AND NULLIF(current_setting('app.current_tenant', true), '')=$1::text
         ORDER BY b.id LIMIT 2 FOR SHARE OF b, e
        """,
        tenant_id,
        project_id,
        energy_system_id,
    )
    # Do NOT filter certification/status in SQL: a rejected or superseding row
    # must not cause an older eligible reading to be substituted. Multi-battery
    # topology is not established by this single-battery physical contract.
    if len(rows) != 1:
        raise CapabilityInputsUnavailable("exactly one owner battery row required")
    # Do not let a caller timestamp captured before a lock wait revive an
    # expired observation. A supplied evaluation clock may only move forward.
    evaluation_clock = datetime.now(UTC)
    if now is not None:
        evaluation_clock = max(evaluation_clock, _bms_time(now))
    return _validated_certified_battery_observation(
        rows[0],
        tenant_id=tenant_id,
        project_id=project_id,
        energy_system_id=energy_system_id,
        now=evaluation_clock,
    )


async def _revalidate_energy_bms_source(
    conn,
    payload: dict[str, Any],
    *,
    tenant_id: UUID,
    project_id: UUID,
    energy_system_id: UUID,
    now: datetime,
) -> None:
    evidence = payload.get("evidence")
    if not isinstance(evidence, dict):
        raise CapabilityInputsUnavailable("energy evidence required")
    budget = _bms_number(evidence.get("battery_horizon_ac_budget_kwh"))
    if budget < 0:
        raise CapabilityInputsUnavailable("invalid battery budget")
    if budget == 0:
        # Independently qualified grid/PV capability needs no positive battery
        # energy proof, but cannot obtain battery power from this branch.
        return
    source = await load_certified_battery_observation(
        conn,
        tenant_id=tenant_id,
        project_id=project_id,
        energy_system_id=energy_system_id,
        now=now,
    )
    if (
        evidence.get("battery_observation") != source["canonical_observation"]
        or evidence.get("battery_observation_digest") != source["battery_observation_digest"]
        or evidence.get("battery_digest") != source["source_observation_digest"]
    ):
        raise CapabilityInputsUnavailable(
            "current owner BMS observation differs from energy product"
        )


async def load_certified_energy_loads(
    conn, *, tenant_id: UUID, project_id: UUID, energy_system_id: UUID
) -> list[dict[str, Any]]:
    """One owner-scoped input shape for energy production and graph revalidation."""
    rows = await conn.fetch(
        """
        SELECT l.id::text AS load_id, l.asset_id::text AS asset_id, l.load_type,
               l.rated_kw::double precision AS rated_kw,
               l.measured_kw::double precision AS measured_kw,
               l.starting_kva::double precision AS starting_kva,
               l.power_factor::double precision AS power_factor, l.start_method,
               l.starting_multiplier::double precision AS starting_multiplier,
               l.priority, l.interruptible, l.minimum_runtime_minutes, l.minimum_off_minutes,
               l.certification_status, l.evidence_digest
          FROM irrigation_energy_loads l
          JOIN irrigation_energy_systems e ON e.tenant_id=l.tenant_id AND e.id=l.energy_system_id
         WHERE l.tenant_id=$1 AND e.project_id=$2 AND l.energy_system_id=$3
           AND l.certification_status='certified'
         ORDER BY l.id FOR SHARE OF l, e
        """,
        tenant_id,
        project_id,
        energy_system_id,
    )
    if not rows or any(not row["evidence_digest"] for row in rows):
        raise CapabilityInputsUnavailable
    return [dict(row) for row in rows]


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
    owner = await owner_db(conn).fetchrow(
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
    loads = await load_certified_energy_loads(
        conn, tenant_id=UUID(tenant_id), project_id=project_id, energy_system_id=energy_system_id
    )
    required = {(str(pump_id), "main_pump"), (str(machine_id), "pivot_drive")}
    by_asset = {(load["asset_id"], load["load_type"]) for load in loads}
    if not required.issubset(by_asset):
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
        if name == "energy":
            current_time = datetime.now(UTC)
            if not energy_matches_loads(payload, loads, now=current_time):
                raise CapabilityInputsUnavailable
            await _revalidate_energy_bms_source(
                conn,
                payload,
                tenant_id=UUID(tenant_id),
                project_id=project_id,
                energy_system_id=energy_system_id,
                now=current_time,
            )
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
        required_energy_load_ids=[
            load["load_id"] for load in loads if (load["asset_id"], load["load_type"]) in required
        ],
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


def _graph_revalidation_eligible(
    *,
    status: Any,
    operational_eligible: Any,
    blocking_reasons: Any,
    recommendation_only_shared_battery: bool,
) -> bool:
    if recommendation_only_shared_battery is True:
        # Internal recommendation path only. This flag cannot qualify execution
        # and never bypasses a second blocker or a changed canonical source.
        return (
            status == "blocked"
            and operational_eligible is False
            and blocking_reasons == ["GRAPH_ENERGY::battery_shared_allocation_required"]
        )
    return status == "verified" and operational_eligible is True


async def revalidate_persisted_irrigation_graph(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    capability_digest: str,
    recommendation_only_shared_battery: bool = False,
) -> bool:
    """Rebuild from the exact relational owner and current source versions, without writes.

    A historical graph with missing source identities must be republished. Never
    substitute another package or fall back to an older eligible source version.
    Compare all stable graph facts, not just the six digests; timestamps of the
    fresh evaluation and its newly generated digest are intentionally excluded.
    The internal recommendation-only variant accepts only the single shared-battery
    allocation blocker; it never certifies execution or changes the default path.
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
        if row is None or row["capability_digest"] != capability_digest:
            return False
        payload = decode_jsonb(row["payload"], {})
        if (
            not isinstance(payload, dict)
            or payload.get("capability_digest") != capability_digest
            or payload.get("status") != row["status"]
            or payload.get("operational_eligible") is not row["operational_eligible"]
            or not _graph_revalidation_eligible(
                status=row["status"],
                operational_eligible=row["operational_eligible"],
                blocking_reasons=payload.get("blocking_reasons"),
                recommendation_only_shared_battery=recommendation_only_shared_battery,
            )
        ):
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
    if well_id != row["well_id"] or not _graph_revalidation_eligible(
        status=current.status,
        operational_eligible=current.operational_eligible,
        blocking_reasons=current.blocking_reasons,
        recommendation_only_shared_battery=recommendation_only_shared_battery,
    ):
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
            SELECT l.*, s.status AS season_status, s.sowing_date AS season_sowing_date,
                   s.season_end AS season_calendar_end,
                   rank() OVER (PARTITION BY l.season_id ORDER BY l.as_of DESC) AS r
              FROM canonical_nutrient_ledgers l
              JOIN fields f ON f.field_id=l.field_id AND f.tenant_id=l.tenant_id
              JOIN seasons s ON s.field_id=l.field_id AND s.season_id=l.season_id
                             AND s.tenant_id=l.tenant_id
                             AND s.status IN ('active', 'closed')
             WHERE l.tenant_id=$1::uuid AND l.field_id=$2 AND l.season_id=ANY($3::text[])
               AND l.as_of <= transaction_timestamp()
        )
        SELECT * FROM ranked WHERE r=1 ORDER BY season_sowing_date NULLS LAST, season_id LIMIT 25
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
    previous_start = None
    for record in records:
        ledger = nutrient_ledger_from_row(record)
        season_start = record["season_sowing_date"]
        season_end = record["season_calendar_end"]
        if (
            season_start is None
            or season_start == previous_start
            or (season_end is not None and season_end < season_start)
            or ledger.as_of.date() < season_start
        ):
            raise ValueError("missing or inconsistent owner season calendar")
        previous_start = season_start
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
        rows.append(
            {
                "season_id": ledger.season_id,
                "season_status": record["season_status"],
                "sowing_date": season_start.isoformat(),
                "season_end": season_end.isoformat() if season_end is not None else None,
                "crop_id": ledger.crop_id,
                "as_of": ledger.as_of.isoformat(),
                "ledger_digest": ledger.ledger_digest,
                "status": ledger.status,
                "limitations": list(ledger.limitations),
                "balances": [asdict(b) for b in ledger.balances],
                "remaining_change_kg_ha": nutrient_requirement_changes(ledger.balances, previous),
            }
        )
        previous = {b.nutrient: b for b in ledger.balances}
    report = {
        "field_id": scope.field_id,
        "basis": "owner_ledger_snapshots_ordered_by_season_start_without_surplus_carryover",
        "advisory_only": True,
        "seasons": rows,
    }
    return {**report, "comparison_digest": _hash({"tenant_id": tenant_id, **report})}


# Currency-separated actuals. Caller-supplied expense classes are never accepted.
class ExpenseScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    field_id: str = Field(min_length=1, max_length=128)
    season_id: str = Field(min_length=1, max_length=128)


async def booked_expenses(conn, tenant_id: str, scope: ExpenseScope) -> dict:
    from api.farm_ledger_amounts import booked_expenses as read_booked_expenses

    return await read_booked_expenses(
        conn, tenant_id, field_id=scope.field_id, season_id=scope.season_id
    )


# The stored hourly schedules ``DEPTH_BEHIND_VOLUME_SQL`` hides, among the digests
# asked for or the field's current ones.
_CONTRADICTING_SCHEDULES_SQL = (
    """
SELECT s.schedule_digest
  FROM hourly_irrigation_mpc_schedules s
 WHERE s.tenant_id = $1::uuid
   AND ($2::text[] IS NULL OR s.schedule_digest = ANY($2::text[]))
   AND ($3::text IS NULL OR (
        s.field_id = $3::text
        AND s.horizon_start + make_interval(hours => s.horizon_hours) > now()))
   AND s.scheduled_irrigation_mm IS NOT NULL
   AND """
    + DEPTH_BEHIND_VOLUME_SQL
    + """ IS NULL
 ORDER BY s.created_at DESC
 LIMIT 10
"""
)


async def log_contradicting_schedules(
    conn, *, tenant_id: str, digests: list[str] | None = None, field_id: str | None = None
) -> None:
    """Name in the log each stored schedule a reader withholds because it contradicts itself.

    The caller's answer does not change: to it the schedule stays unknown. A lookup that fails
    costs only the log line: the savepoint keeps the caller's transaction usable.
    """
    try:
        async with conn.transaction():
            rows = await conn.fetch(_CONTRADICTING_SCHEDULES_SQL, tenant_id, digests, field_id)
    except Exception:  # noqa: BLE001 - a diagnostic must never fail the read it describes
        logger.warning(
            "withheld hourly schedules could not be looked up (tenant_id=%s)",
            tenant_id,
            exc_info=True,
        )
        return
    for row in rows:
        logger.warning(
            "stored hourly schedule withheld: its application record contradicts its depth "
            "(schedule_digest=%s tenant_id=%s)",
            str(row["schedule_digest"]).strip(),
            tenant_id,
        )
