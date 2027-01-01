from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Coroutine
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import main
from anomaly_runtime import store as _store
from anomaly_store import AnomalyNotFound, InvalidTransition
from decision_bridge import DecisionBridge, ReferralAgronomicContext, referral_context_required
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


async def _claim_referral(
    anomaly_ref, *, tenant_id, expected_version, diagnosis, context, attempt_id
):
    """Recover an acknowledged-by-storage claim without a second claim or competing dispatch."""
    try:
        return await _store.reserve_referral(
            anomaly_ref,
            tenant_id=tenant_id,
            expected_version=expected_version,
            diagnosis=diagnosis,
            context=context,
            attempt_id=attempt_id,
        )
    except (
        ConnectionError,
        TimeoutError,
        sqlite3.OperationalError,
        asyncpg.PostgresConnectionError,
    ):
        # A matching version and body alone could belong to a concurrent request.
        current = await _store.get(anomaly_ref, tenant_id=tenant_id)
        version = expected_version + 1
        if (
            current["tenant_id"] == tenant_id
            and current["status"] == "diagnosis_proposed"
            and current["aggregate_version"] == version
            and current["payload"].get("diagnosis") == diagnosis
            and current["payload"].get("referral_pending")
            == {"version": version, "context": context, "attempt_id": attempt_id}
        ):
            return current
        raise


async def _settle_referral(
    anomaly_ref, *, tenant_id, reserved_version, context, result, attempt_id
):
    """Recover a lost store acknowledgement without repeating a provider call."""

    async def finish():
        return await _store.finish_referral(
            anomaly_ref, tenant_id=tenant_id, reserved_version=reserved_version, result=result
        )

    try:
        return await finish()
    except (
        ConnectionError,
        TimeoutError,
        sqlite3.OperationalError,
        asyncpg.PostgresConnectionError,
    ):
        current = await _store.get(anomaly_ref, tenant_id=tenant_id)
        payload = current["payload"]
        if current["tenant_id"] != tenant_id:
            raise
        if current["aggregate_version"] == reserved_version:
            if payload.get("referral_pending") != {
                "version": reserved_version,
                "context": context,
                "attempt_id": attempt_id,
            }:
                raise
            # The same reservation is still pending. The backend checks its
            # version under lock again, including on this single local retry.
            return await finish()
        if current["aggregate_version"] != reserved_version + 1 or "referral_pending" in payload:
            raise
        if result is None:
            if (
                current["status"] == "diagnosis_proposed"
                and payload.get("referral_retry_context") == context
            ):
                return current
        elif (
            current["status"] == "decision_referred"
            and payload.get("decision_referral") == result["referral"]
            and payload.get("decision_service") == result["decision_service"]
        ):
            return current
        raise


class DiagnosisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)


class ReferralRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    field_state_ref: FieldStateRef
    soil_context_ref: SoilContextRef | None = None
    weather_context_ref: WeatherContextRef | None = None
    agronomic_context: ReferralAgronomicContext | None = None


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
        if request.agronomic_context is None and referral_context_required():
            raise HTTPException(422, "agronomic_context_required")
        context = request.model_dump(exclude={"expected_version", "agronomic_context"})
        # Preserve the exact retry context of legacy unbound referrals.
        if request.agronomic_context is not None:
            context["agronomic_context"] = request.agronomic_context.model_dump()
        attempt_id = uuid4().hex
        reserved, cancellation = await _wait_for_referral_write(
            _claim_referral(
                anomaly_ref,
                attempt_id=attempt_id,
                expected_version=request.expected_version,
                tenant_id=tenant,
                diagnosis=record["payload"]["diagnosis"],
                context=context,
            )
        )
        result = None
        bridge_error = None
        try:
            if cancellation is None:
                try:
                    result = await _bridge.refer(
                        diagnosis=diagnosis, authorization=authorization, **context
                    )
                except asyncio.CancelledError as exc:
                    cancellation = exc
                except (
                    RuntimeError,
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    ValueError,
                    KeyError,
                ) as exc:
                    bridge_error = exc
        finally:
            # An unconfirmed attempt keeps the original context and both idempotency keys.
            # A verified receipt is settled even when the caller disconnects during the write.
            updated, cancellation = await _wait_for_referral_write(
                _settle_referral(
                    anomaly_ref,
                    reserved_version=reserved["aggregate_version"],
                    attempt_id=attempt_id,
                    tenant_id=tenant,
                    context=context,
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
