from __future__ import annotations

from uuid import UUID

import main
from anomaly_runtime import store as _store
from anomaly_store import AnomalyNotFound, InvalidTransition
from decision_bridge import DecisionBridge
from diagnosis_engine import build_diagnosis, load_stored_diagnosis
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from shared.contracts.remote_sensing.identifiers import (
    FieldStateRef,
    SoilContextRef,
    WeatherContextRef,
)

router = APIRouter()
_bridge = DecisionBridge()


class DiagnosisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)


class ReferralRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    field_state_ref: FieldStateRef
    soil_context_ref: SoilContextRef | None = None
    weather_context_ref: WeatherContextRef | None = None


@router.post("/v1/anomalies/{anomaly_ref:path}/diagnoses")
async def generate_diagnosis(
    anomaly_ref: str, request: DiagnosisRequest, token: str = Depends(main.security)
):
    tenant = main._tenant_from_claims(main._verify_claims(token))
    try:
        record = await _store.get(anomaly_ref, tenant_id=tenant)
        if record["tenant_id"] != tenant:
            raise AnomalyNotFound(anomaly_ref)
        diagnosis = build_diagnosis(anomaly_record=record, tenant_id=UUID(tenant))
        updated = await _store.transition(
            anomaly_ref,
            "diagnosis_proposed",
            expected_version=request.expected_version,
            patch={"diagnosis": diagnosis.model_dump(mode="json")},
            tenant_id=tenant,
        )
        return {"diagnosis": diagnosis.model_dump(mode="json"), "anomaly": updated}
    except AnomalyNotFound as exc:
        raise HTTPException(404, "anomaly not found") from exc
    except (InvalidTransition, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/v1/anomalies/{anomaly_ref:path}/decision-referrals")
async def refer_to_decision(
    anomaly_ref: str,
    request: ReferralRequest,
    authorization: str = Header(..., alias="Authorization"),
    token: str = Depends(main.security),
):
    tenant = main._tenant_from_claims(main._verify_claims(token))
    try:
        record = await _store.get(anomaly_ref, tenant_id=tenant)
        if record["tenant_id"] != tenant:
            raise AnomalyNotFound(anomaly_ref)
        diagnosis = load_stored_diagnosis(record["payload"].get("diagnosis"))
        result = await _bridge.refer(
            diagnosis=diagnosis,
            authorization=authorization,
            field_state_ref=request.field_state_ref,
            soil_context_ref=request.soil_context_ref,
            weather_context_ref=request.weather_context_ref,
        )
        updated = await _store.transition(
            anomaly_ref,
            "decision_referred",
            expected_version=request.expected_version,
            patch={
                "decision_referral": result["referral"],
                "decision_service": result["decision_service"],
            },
            tenant_id=tenant,
        )
        return {**result, "anomaly": updated}
    except AnomalyNotFound as exc:
        raise HTTPException(404, "anomaly not found") from exc
    except InvalidTransition as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(424, str(exc)) from exc
