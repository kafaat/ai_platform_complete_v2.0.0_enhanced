"""Canonical soil observations and SoilProfileSnapshot read model."""

from __future__ import annotations

import main
import seed_placement
import soil_store
from fastapi import APIRouter, Header, HTTPException, Query

from shared.contracts.soil import SoilObservation

router = APIRouter()


def _tenant_required() -> str:
    tenant_id = main._REQ_TENANT.get()
    if not tenant_id:
        raise HTTPException(400, "X-Tenant-Id required")
    return tenant_id


_DEPTH_FIELDS = frozenset({"depth_from_cm", "depth_to_cm"})


def _require_salinity_depth(source_type, names, given: set[str]) -> None:
    """The contract's default depth is 0-30 cm. A laboratory EC taken for the surface's because
    nobody said its depth would answer for a layer it was not taken from."""
    lab_ec = source_type == SoilObservationSource.LABORATORY and any(
        n == "ec" or n.startswith("ec_") for n in names
    )
    if lab_ec and not given >= _DEPTH_FIELDS:
        raise HTTPException(422, "laboratory_ec_depth_required")


@router.post("/v1/soil/observations", status_code=201)
async def create_observation(
    observation: SoilObservation,
    x_agent_token: str = Header(None),
    x_actor_id: str = Header(None),
):
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    if observation.tenant_id != tenant_id:
        raise HTTPException(403, "observation tenant mismatch")
    await main._require_field_tenant(observation.field_id)
    _require_salinity_depth(
        observation.source_type, [observation.property], observation.model_fields_set
    )
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if observation.property == soil_store.SEED_PLACEMENT_PROPERTY:
        if not (x_actor_id or "").strip():
            raise HTTPException(403, "placement_signed_in_person_required")
        try:
            return await seed_placement.record(main._pool, observation, x_actor_id.strip())
        except soil_store.SoilIngestConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    observation.provenance = evidence_adapters.with_depth_claim(
        observation.provenance, named=observation.model_fields_set >= _DEPTH_FIELDS
    )
    try:
        inserted = await soil_store.persist_observation(main._pool, observation)
    except soil_store.SoilIngestConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    observation_id = observation.observation_id
    if not inserted:
        # A duplicate key must answer with the row that exists, not the generated id of
        # a row that was never written; and a different reading under the same key is a
        # conflict, not a silent drop.
        stored = await soil_store.load_observation_by_key(
            main._pool, tenant_id, observation.idempotency_key
        )
        # A server-assigned instant (the platform bridge marks it in provenance) is the
        # arrival time of that attempt, so a keyed retry legitimately differs there.
        server_timed = observation.provenance.get("observed_at_source") == "server_receipt"
        if stored is None or not soil_store.stored_observation_matches(
            stored, observation, check_observed_at=not server_timed
        ):
            raise HTTPException(409, "idempotency_key conflicts with a different soil observation")
        observation_id = stored["observation_id"]
    snapshot = await soil_store.rebuild_snapshot_locked(
        main._pool, tenant_id=tenant_id, field_id=observation.field_id
    )
    return {
        "status": "created" if inserted else "duplicate",
        "observation_id": observation_id,
        "profile_id": snapshot.profile_id,
        "profile_hash": snapshot.profile_hash,
    }


@router.get("/v1/fields/{field_id}/soil/observations")
async def observations(
    field_id: str,
    property: str | None = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    x_agent_token: str = Header(None),
):
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    return await soil_store.list_observations(
        main._pool, tenant_id=tenant_id, field_id=field_id, property_name=property, limit=limit
    )


@router.post("/v1/fields/{field_id}/soil/profile/rebuild")
async def rebuild_profile(field_id: str, x_agent_token: str = Header(None)):
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    try:
        snapshot = await soil_store.rebuild_snapshot_locked(
            main._pool, tenant_id=tenant_id, field_id=field_id
        )
    except ValueError as exc:
        if str(exc) != "soil_profile_no_usable_observations":
            raise
        raise HTTPException(409, "soil_profile_no_usable_observations") from exc
    return snapshot


@router.get("/v1/fields/{field_id}/soil/profile")
async def current_profile(field_id: str, x_agent_token: str = Header(None)):
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    snapshot = await soil_store.get_current_snapshot(
        main._pool, tenant_id=tenant_id, field_id=field_id
    )
    if snapshot is None:
        raise HTTPException(404, "soil profile not found")
    return snapshot


@router.get("/v1/fields/{field_id}/soil/profile/history")
async def profile_history(
    field_id: str,
    limit: int = Query(50, ge=1, le=500),
    x_agent_token: str = Header(None),
):
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    return await soil_store.get_snapshot_history(
        main._pool, tenant_id=tenant_id, field_id=field_id, limit=limit
    )


from datetime import datetime  # noqa: E402

import evidence_adapters  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from shared.contracts.soil import SoilObservationSource  # noqa: E402


class EvidenceBatchIn(BaseModel):
    source_type: SoilObservationSource
    source_id: str = Field(min_length=1, max_length=256)
    properties: dict[str, object]
    observed_at: datetime | None = None
    observed_at_by_property: dict[str, datetime] = Field(default_factory=dict)
    method_by_property: dict[str, str] = Field(default_factory=dict)
    depth_from_cm: float = Field(default=0, ge=0)
    depth_to_cm: float = Field(default=30, gt=0)
    approved: bool = False
    procedure_id: str | None = None
    provenance: dict[str, object] = Field(default_factory=dict)
    supersedes_observation_ids: dict[str, str] = Field(default_factory=dict)
    supersession_reason: str | None = Field(default=None, max_length=160)
    # وحدةٌ يُعلنها المصدرُ لخاصّيّةٍ بعينها (مثل {"soil_moisture": "vwc_pct"}) — بدونها
    # تبقى الرطوبةُ `%` غيرَ مُعلَنة ولا يحوّلها أيُّ مستهلك.
    units: dict[str, str] = Field(default_factory=dict)


@router.post("/v1/fields/{field_id}/soil/evidence", status_code=201)
async def ingest_typed_evidence(
    field_id: str, payload: EvidenceBatchIn, x_agent_token: str = Header(None)
):
    """Canonical adapter boundary for lab, SoilGrids, smartphone, analog and field evidence."""
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    await main._require_field_tenant(field_id)
    _require_salinity_depth(payload.source_type, payload.properties, payload.model_fields_set)
    if soil_store.SEED_PLACEMENT_PROPERTY in payload.properties:
        raise HTTPException(422, "placement_uses_the_observations_route")
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    try:
        observations = evidence_adapters.observations_from_properties(
            tenant_id=tenant_id,
            field_id=field_id,
            source_type=payload.source_type,
            source_id=payload.source_id,
            properties=payload.properties,
            observed_at=payload.observed_at,
            observed_at_by_property=payload.observed_at_by_property,
            method_by_property=payload.method_by_property,
            depth_from_cm=payload.depth_from_cm,
            depth_to_cm=payload.depth_to_cm,
            approved=payload.approved,
            procedure_id=payload.procedure_id,
            provenance=evidence_adapters.with_depth_claim(
                payload.provenance, named=payload.model_fields_set >= _DEPTH_FIELDS
            ),
            supersedes_observation_ids=payload.supersedes_observation_ids,
            supersession_reason=payload.supersession_reason,
            units=payload.units,
        )
    except ValueError as exc:
        # قيمةٌ ليست قياساً (منطقيّة/غيرُ عدديّة/غيرُ محدودة) ⇒ 422 صريح، لا 500 ولا صفّ.
        raise HTTPException(422, str(exc)) from exc
    created = 0
    observation_ids = []
    for observation in observations:
        try:
            inserted = await soil_store.persist_observation(main._pool, observation)
        except ValueError as exc:
            # An invalid or already-replaced supersession target: the row was rolled back.
            raise HTTPException(409, str(exc)) from exc
        if inserted:
            created += 1
            observation_ids.append(observation.observation_id)
        else:
            stored = await soil_store.load_observation_by_key(
                main._pool, tenant_id, observation.idempotency_key
            )
            if stored is None or not soil_store.stored_observation_matches(
                stored,
                observation,
                check_observed_at=(
                    payload.observed_at is not None
                    or observation.property in payload.observed_at_by_property
                )
                and not soil_store.is_legacy_lab_publication(stored),
            ):
                raise HTTPException(409, "conflicting soil evidence under existing key")
            observation_ids.append(stored["observation_id"])
    snapshot = await soil_store.rebuild_snapshot_locked(
        main._pool, tenant_id=tenant_id, field_id=field_id
    )
    return {
        "status": "accepted",
        "created": created,
        "duplicates": len(observations) - created,
        "observation_ids": observation_ids,
        "profile_id": snapshot.profile_id,
        "profile_hash": snapshot.profile_hash,
    }


@router.get("/v1/soil/cutover/readiness")
async def soil_cutover_readiness(x_agent_token: str = Header(None)):
    """Gate strict production cutover using tenant-scoped canonical profile coverage."""
    main._require_service_token(x_agent_token)
    tenant_id = _tenant_required()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    return await soil_store.get_cutover_readiness(main._pool, tenant_id=tenant_id)
