from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any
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
logger = logging.getLogger(__name__)


async def _wait_for_referral_write(
    write: Coroutine[Any, Any, dict[str, Any]],
    cancellation: asyncio.CancelledError | None = None,
) -> tuple[dict[str, Any], asyncio.CancelledError | None]:
    """Settle a database write and carry any request cancellation back to the route."""
    task = asyncio.create_task(write)
    while True:
        try:
            return await asyncio.shield(task), cancellation
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise (cancellation or exc) from None
            if cancellation is None:
                cancellation = exc
        except Exception as exc:
            if cancellation is None:
                raise
            logger.warning("Referral write failed during cancellation (%s)", type(exc).__name__)
            raise cancellation from exc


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
        reserved, cancellation = await _wait_for_referral_write(
            _store.reserve_referral(
                anomaly_ref,
                expected_version=request.expected_version,
                tenant_id=tenant,
                diagnosis=record["payload"]["diagnosis"],
                context=context,
            )
        )
        result = None
        bridge_error = None
        if cancellation is None:
            try:
                result = await _bridge.refer(
                    diagnosis=diagnosis, authorization=authorization, **context
                )
            except asyncio.CancelledError as exc:
                cancellation = exc
            except (RuntimeError, httpx.HTTPError, ValueError, KeyError) as exc:
                bridge_error = exc
        # An unconfirmed attempt keeps the original context and both idempotency keys.
        # A verified receipt is settled even when the caller disconnects during the write.
        updated, cancellation = await _wait_for_referral_write(
            _store.finish_referral(
                anomaly_ref,
                reserved_version=reserved["aggregate_version"],
                tenant_id=tenant,
                result=result,
            ),
            cancellation,
        )
        if cancellation is not None:
            raise cancellation
        if result is None:
            raise HTTPException(424, "decision_referral_failed") from bridge_error
        return {**result, "anomaly": updated}
    except AnomalyNotFound as exc:
        raise HTTPException(404, "anomaly not found") from exc
    except InvalidTransition as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(424, str(exc)) from exc
