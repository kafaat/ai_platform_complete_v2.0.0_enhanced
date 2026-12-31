from __future__ import annotations

from uuid import UUID

import httpx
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
        context = request.model_dump(exclude={"expected_version"})
        reserved = await _store.reserve_referral(
            anomaly_ref,
            expected_version=request.expected_version,
            tenant_id=tenant,
            diagnosis=record["payload"]["diagnosis"],
            context=context,
        )
        version = reserved["aggregate_version"]
        try:
            result = await _bridge.refer(
                diagnosis=diagnosis, authorization=authorization, **context
            )
        except (RuntimeError, httpx.HTTPError, ValueError, KeyError) as exc:
            # Same diagnosis and context on retry: the bridge retains both idempotency keys.
            await _store.finish_referral(
                anomaly_ref,
                reserved_version=version,
                tenant_id=tenant,
                result=None,
            )
            raise HTTPException(424, "decision_referral_failed") from exc
        updated = await _store.finish_referral(
            anomaly_ref,
            reserved_version=version,
            tenant_id=tenant,
            result=result,
        )
        return {**result, "anomaly": updated}
    except AnomalyNotFound as exc:
        raise HTTPException(404, "anomaly not found") from exc
    except InvalidTransition as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(424, str(exc)) from exc
