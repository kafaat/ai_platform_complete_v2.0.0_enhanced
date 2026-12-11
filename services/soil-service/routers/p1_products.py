"""P1 governed soil product API."""

from __future__ import annotations

import hashlib
import json

import main
import p1_store
import soil_store
from fastapi import APIRouter, Header, HTTPException
from p1_products import build_hydraulic_profile, build_sampling_plan, build_water_profile
from pydantic import ValidationError

from shared.contracts.soil import (
    IrrigationWaterSample,
    SamplingPlanRequest,
    SoilGridsSpatialProduct,
    SoilObservation,
    SoilObservationQuality,
    SoilObservationSource,
    SoilProfileSnapshot,
)

router = APIRouter()


def tenant():
    t = main._REQ_TENANT.get()
    if not t:
        raise HTTPException(400, "X-Tenant-Id required")
    return t


def auth(token):
    main._require_service_token(token)


@router.post("/v1/fields/{field_id}/soil/soilgrids-spatial", status_code=201)
async def ingest_soilgrids(
    field_id: str, payload: SoilGridsSpatialProduct, x_agent_token: str = Header(None)
):
    auth(x_agent_token)
    t = tenant()
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if await main._require_field_tenant(field_id) != t:
        raise HTTPException(403, "field ownership unverified")
    layer_keys = {
        (layer.property, layer.depth_from_cm, layer.depth_to_cm) for layer in payload.layers
    }
    if len(layer_keys) != len(payload.layers):
        raise HTTPException(422, "duplicate spatial layer")
    try:
        async with soil_store.tenant_transaction(main._pool, t) as conn:
            pid = await p1_store.save_spatial_in_transaction(conn, payload)
            observation_ids = []
            for lyr in payload.layers:
                legacy_key = (
                    f"soilgrids:{payload.dataset_version}:{payload.geometry_hash}:"
                    f"{lyr.property}:{lyr.depth_from_cm}:{lyr.depth_to_cm}"
                )
                key = hashlib.sha256(
                    json.dumps(
                        [field_id, pid, lyr.property, lyr.depth_from_cm, lyr.depth_to_cm],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                o = SoilObservation(
                    tenant_id=t,
                    field_id=field_id,
                    property=lyr.property,
                    value=lyr.mean,
                    unit=lyr.unit,
                    depth_from_cm=lyr.depth_from_cm,
                    depth_to_cm=lyr.depth_to_cm,
                    observed_at=payload.generated_at,
                    source_type=SoilObservationSource.SOILGRIDS,
                    source_id=pid,
                    quality_status=SoilObservationQuality.ACCEPTED,
                    confidence=0.45,
                    idempotency_key=f"soilgrids:v2:{key}",
                    provenance={
                        "dataset_version": payload.dataset_version,
                        "geometry_hash": payload.geometry_hash,
                        "product_id": pid,
                        "uncertainty": {"p05": lyr.p05, "p95": lyr.p95, "native": lyr.uncertainty},
                        "evidence_class": "modelled",
                    },
                )
                observation_ids.append(
                    await p1_store.persist_spatial_observation(conn, o, legacy_key)
                )
            snap = await soil_store.rebuild_snapshot_in_transaction(
                conn, tenant_id=t, field_id=field_id
            )
    except p1_store.SpatialEvidenceConflict as exc:
        raise HTTPException(409, "spatial evidence identity unavailable") from exc
    except ValidationError as exc:
        raise HTTPException(422, "invalid spatial observation") from exc
    return {
        "product_id": pid,
        "observation_ids": observation_ids,
        "profile_hash": snap.profile_hash,
        "evidence_class": "modelled",
    }


@router.post("/v1/fields/{field_id}/soil/sampling-plans", status_code=201)
async def create_plan(
    field_id: str, payload: SamplingPlanRequest, x_agent_token: str = Header(None)
):
    auth(x_agent_token)
    t = tenant()
    await main._require_field_tenant(field_id)
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    p = build_sampling_plan(payload)
    if main._pool:
        await p1_store.save_sampling(main._pool, p)
    else:
        raise HTTPException(503, "database unavailable")
    return p


@router.post("/v1/soil/sampling-plans/{plan_id}/approve")
async def approve_plan(
    plan_id: str, x_actor_id: str = Header(...), x_agent_token: str = Header(None)
):
    auth(x_agent_token)
    t = tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    payload = await p1_store.approve_sampling(main._pool, t, plan_id, x_actor_id)
    if payload is None:
        raise HTTPException(409, "plan not found or not draft")
    return payload


@router.post("/v1/fields/{field_id}/soil/hydraulic-profile/rebuild")
async def rebuild_hydraulic(field_id: str, x_agent_token: str = Header(None)):
    auth(x_agent_token)
    t = tenant()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    snap = await soil_store.get_current_snapshot(main._pool, tenant_id=t, field_id=field_id)
    if not snap:
        raise HTTPException(404, "soil profile not found")
    # The store returns the persisted snapshot as a dict; the builder reads model attributes.
    p = build_hydraulic_profile(SoilProfileSnapshot.model_validate(snap))
    try:
        return await p1_store.save_hydraulic(main._pool, p)
    except p1_store.HydraulicEvidenceConflict as exc:
        raise HTTPException(503, "stored hydraulic evidence invalid") from exc


@router.post("/v1/soil/irrigation-water/samples", status_code=201)
async def water_sample(payload: IrrigationWaterSample, x_agent_token: str = Header(None)):
    auth(x_agent_token)
    t = tenant()
    if payload.tenant_id != t:
        raise HTTPException(403, "tenant mismatch")
    if payload.field_id and await main._require_field_tenant(payload.field_id) != t:
        raise HTTPException(403, "field ownership unverified")
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    try:
        return await p1_store.save_water(main._pool, payload, build_water_profile(payload))
    except p1_store.WaterEvidenceConflict as exc:
        raise HTTPException(409, "water evidence identity unavailable") from exc


@router.get("/v1/fields/{field_id}/soil/soilgrids-spatial")
async def current_soilgrids(field_id: str, x_agent_token: str = Header(None)):
    auth(x_agent_token)
    t = tenant()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    out = await p1_store.get_latest(main._pool, t, "soil_spatial_products", "field_id", field_id)
    if not out:
        raise HTTPException(404, "soilgrids spatial product not found")
    return out


@router.get("/v1/fields/{field_id}/soil/sampling-plans/current")
async def current_sampling(field_id: str, x_agent_token: str = Header(None)):
    auth(x_agent_token)
    t = tenant()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    out = await p1_store.get_latest(main._pool, t, "soil_sampling_plans", "field_id", field_id)
    if not out:
        raise HTTPException(404, "sampling plan not found")
    return out


@router.get("/v1/fields/{field_id}/soil/hydraulic-profile")
async def current_hydraulic(field_id: str, x_agent_token: str = Header(None)):
    auth(x_agent_token)
    t = tenant()
    await main._require_field_tenant(field_id)
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    try:
        out = await p1_store.get_current_hydraulic(main._pool, t, field_id)
    except p1_store.HydraulicEvidenceConflict as exc:
        raise HTTPException(503, "stored hydraulic evidence invalid") from exc
    if not out:
        raise HTTPException(404, "hydraulic profile not found")
    return out


@router.get("/v1/soil/irrigation-water/sources/{source_id}/profile")
async def current_water(source_id: str, x_agent_token: str = Header(None)):
    auth(x_agent_token)
    t = tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    try:
        out = await p1_store.get_latest(
            main._pool, t, "irrigation_water_profiles", "source_id", source_id
        )
    except p1_store.WaterEvidenceConflict as exc:
        raise HTTPException(503, "stored water evidence invalid") from exc
    if not out:
        raise HTTPException(404, "irrigation water profile not found")
    return out
