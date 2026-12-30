"""RS-10 bridge: schedule post-execution observations and verify attributable outcomes.

The bridge never owns execution or canonical outcomes. It requests follow-up imagery
from raster-service and delegates outcome verification/learning attribution to the
existing decision-service SoR. All writes fail closed when an upstream is unavailable.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from shared.contracts.imagery_followup import ImageryFollowUpRequest, request_identity

# Only the public response fields defined by the raster and platform routes may
# cross this second HTTP boundary. Never relay an upstream debug/error envelope.
_OPTIONAL_TEXT = (str, type(None))
_NUMBER = (float, int)
_PUBLIC_FIELDS = {
    "raster_follow_up": {
        "request_id": (str,),
        "field_id": (str,),
        "status": (str,),
        "due_at": (str,),
        "expires_at": (str,),
        "attempts": (int,),
        "created_at": _OPTIONAL_TEXT,
        "updated_at": _OPTIONAL_TEXT,
        "next_attempt_at": _OPTIONAL_TEXT,
        "time_basis": (str,),
        "receipt_id": (str,),
        "reason_code": _OPTIONAL_TEXT,
        "result": (dict, type(None)),
        "physical_execution_verified": (bool,),
        "outcome_verified": (bool,),
    },
    "outcome_verification": {
        "accepted": (bool,),
        "outcome_id": (str,),
        "execution_request_id": (str,),
        "decision_id": (str,),
        "state": (str,),
        "success": (bool,),
        "evidence_snapshot_id": (str,),
        "replay": (bool,),
        "verified_at": (str,),
    },
    "learning_attribution": {
        "learning_attribution_id": (str,),
        "outcome_id": (str,),
        "decision_id": (str,),
        "execution_request_id": (str,),
        "model_id": (str,),
        "feature_set_id": _OPTIONAL_TEXT,
        "label": (str,),
        "weight": _NUMBER,
        "learning_state": (str,),
        "replay": (bool,),
        "attributed_at": (str,),
    },
}
# Persisted progress from raster-service/follow_up_runtime.process can be replayed.
_SCENE = {"item_id": (str,), "datetime": (str,), "provider": (str,), "cloud_cover_pct": _NUMBER}
_JOB = {
    "indicator": (str,),
    "status": (str,),
    "run_id": (int, type(None)),
    "item_id": (int,),
    "reused_existing_job": (bool,),
}


def _project(record, fields):
    if not isinstance(record, dict):
        raise ValueError("invalid response record")
    public = {key: value for key, value in record.items() if key in fields}
    if any(type(value) not in fields[key] for key, value in public.items()):
        raise ValueError("invalid response field")
    return public


def _public_reply(data, operation):
    public = _project(data, _PUBLIC_FIELDS[operation])
    if public.get("result") is not None:
        progress = _project(
            public["result"], {"scene": (dict,), "jobs": (list,), "observation_verified": (bool,)}
        )
        if "scene" in progress:
            progress["scene"] = _project(progress["scene"], _SCENE)
        if "jobs" in progress:
            progress["jobs"] = [_project(job, _JOB) for job in progress["jobs"]]
        public["result"] = progress
    return public


class PostExecutionBridge:
    def __init__(self) -> None:
        self.raster_url = os.getenv(
            "RASTER_SERVICE_URL", "http://sahool-raster-service:8001"
        ).rstrip("/")
        # Human outcome/learning writes use the platform's existing RBAC boundary.
        # It derives tenant and actor from the JWT before calling decision-service.
        self.platform_url = os.getenv("PLATFORM_API_URL", "http://sahool-platform:8000").rstrip("/")
        self.timeout = float(os.getenv("RS10_BRIDGE_TIMEOUT_S", "8"))

    @staticmethod
    def _idempotency(*parts: str) -> str:
        raw = "|".join(parts).encode("utf-8")
        return "idmp_rs10_" + hashlib.sha256(raw).hexdigest()

    async def schedule_follow_up(
        self,
        *,
        field_id: str,
        season_id: str,
        execution_request_id: str,
        authorization: str,
        tenant_id: str,
        days_after: int,
        indicators: list[str],
        window_days: int = 7,
    ) -> dict[str, Any]:
        body = ImageryFollowUpRequest(
            season_id=season_id,
            execution_request_id=execution_request_id,
            days_after=days_after,
            window_days=window_days,
            indicators=indicators,
        ).model_dump()
        headers = {
            "Authorization": authorization,
            "X-Tenant-Id": tenant_id,
            "Idempotency-Key": request_identity(tenant_id, field_id, execution_request_id),
        }

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                return await client.post(
                    f"{self.raster_url}/v1/fields/{quote(field_id, safe='')}/imagery-ingestion-requests",
                    json=body,
                    headers=headers,
                )

        data = await self._post(
            send,
            headers,
            "raster_follow_up",
            expected_status=202,
        )
        if (
            data.get("field_id") != field_id
            or data.get("request_id") != headers["Idempotency-Key"]
            or not isinstance(data.get("due_at"), str)
            or data.get("time_basis") != "delivery_receipt_received_at"
        ):
            raise RuntimeError("raster_follow_up_contract_mismatch")
        return {
            "target_date": data["due_at"][:10],
            "time_basis": data["time_basis"],
            "request": data,
            "idempotency_key": headers["Idempotency-Key"],
        }

    async def _post(
        self,
        send: Callable[[], Awaitable[httpx.Response]],
        headers: dict[str, str],
        operation: str,
        *,
        expected_status: int = 200,
    ) -> dict[str, Any]:
        # A transport logger can quote a malformed header before an exception reaches us.
        if any(
            not value or not value.isascii() or not value.isprintable() or value != value.strip()
            for value in headers.values()
        ):
            raise RuntimeError(f"{operation}_unavailable") from None
        try:
            response = await send()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
            response = None
        # Outside the handler, no implicit exception retains a credential or response body.
        if response is None:
            raise RuntimeError(f"{operation}_unavailable") from None
        if response.status_code >= 400:
            raise RuntimeError(f"{operation}_rejected:{response.status_code}")
        if response.status_code == expected_status:
            try:
                data = response.json()
                if isinstance(data, dict):
                    # Reject non-finite numbers and lone surrogates before ASGI serialization.
                    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    return _public_reply(data, operation)
            except (ValueError, RecursionError):
                pass
        raise RuntimeError(f"{operation}_contract_mismatch") from None

    async def verify_outcome(
        self,
        *,
        execution_request_id: str,
        authorization: str,
        tenant_id: str,
        verified_by: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        # verified_by remains a compatibility argument; only the session owner
        # may resolve the actor or grant DECISION_EXECUTE.
        headers = {
            "Authorization": authorization,
            "Idempotency-Key": str(
                payload.get("idempotency_key")
                or self._idempotency(tenant_id, execution_request_id, "verify")
            ),
        }

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                return await client.post(
                    f"{self.platform_url}/api/v1/execution-requests/{execution_request_id}/verify-outcome",
                    json=payload,
                    headers=headers,
                )

        data = await self._post(
            send,
            headers,
            "outcome_verification",
        )
        if (
            not isinstance(data.get("outcome_id"), str)
            or not data["outcome_id"].strip()
            or data.get("execution_request_id") != execution_request_id
        ):
            raise RuntimeError("outcome_verification_contract_mismatch")
        return data

    async def attribute_learning(
        self,
        *,
        outcome_id: str,
        authorization: str,
        tenant_id: str,
        attributed_by: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        # The platform resolves the actor and DECISION_LEARNING_ATTRIBUTE.
        # Never forward the caller-supplied attributed_by as trusted identity.
        headers = {
            "Authorization": authorization,
            "Idempotency-Key": str(
                payload.get("idempotency_key")
                or self._idempotency(tenant_id, outcome_id, "attribute")
            ),
        }

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                return await client.post(
                    f"{self.platform_url}/api/v1/outcomes/{outcome_id}/learning-attribution",
                    json=payload,
                    headers=headers,
                )

        data = await self._post(
            send,
            headers,
            "learning_attribution",
        )
        if (
            not isinstance(data.get("learning_attribution_id"), str)
            or not data["learning_attribution_id"].strip()
            or data.get("outcome_id") != outcome_id
        ):
            raise RuntimeError("learning_attribution_contract_mismatch")
        return data
