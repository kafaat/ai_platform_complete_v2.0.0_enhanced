"""Owner readback for P4 execution evidence. Never authorizes device dispatch."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException
from p4_governance import POLICIES

from shared.contracts.soil.p4 import SoilExecutionRecord
from shared.security.decision_service_auth import (
    DecisionServiceAuthUnavailable,
    decision_service_auth_headers,
)


def _matches(record: SoilExecutionRecord, proof: dict) -> bool:
    if not isinstance(proof, dict) or proof.get("authoritative") is not True:
        return False
    if any(
        proof.get(key) != getattr(record, key)
        for key in (
            "tenant_id",
            "field_id",
            "decision_id",
            "season_id",
            "action_type",
            "profile_hash",
            "review_id",
            "decision_value_digest",
        )
    ) or record.approved_by != [proof.get("reviewed_by")]:
        return False
    try:
        reviewed = datetime.fromisoformat(proof["reviewed_at"])
        expires = datetime.fromisoformat(proof["valid_until"])
        now = datetime.now(UTC)
        if not reviewed <= now < expires:
            return False
        for stamp in (record.started_at, record.completed_at):
            if stamp is not None and not reviewed <= stamp <= now:
                return False
        if record.started_at and record.completed_at and record.started_at > record.completed_at:
            return False
        return json.dumps(proof["planned"], sort_keys=True, allow_nan=False) == json.dumps(
            record.planned, sort_keys=True, allow_nan=False
        )
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


async def require_approval(record: SoilExecutionRecord) -> dict:
    policy = POLICIES.get(record.action_type)
    if (
        policy is None
        or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,199}", record.decision_id)
        or not (record.review_id or "").strip()
        or not (record.season_id or "").strip()
        or not record.execution_id.strip()
        or not re.fullmatch(r"[a-f0-9]{64}", record.profile_hash)
        or not re.fullmatch(r"[a-f0-9]{64}", record.decision_value_digest or "")
        or len(record.approved_by) != 1
        or not record.approved_by[0].strip()
    ):
        raise HTTPException(422, "complete soil decision approval required")
    # decision_reviews proves one actor but does not attest a specialist role or quorum.
    if policy.approval_requirement != "none":
        raise HTTPException(409, "role or quorum approval proof unavailable")
    url = os.getenv("DECISION_SERVICE_URL", "http://sahool-decision-service:8160").rstrip("/")
    try:
        headers = decision_service_auth_headers(required=True)
        headers["X-Tenant-Id"] = record.tenant_id
        async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
            response = await client.get(
                f"{url}/v1/decisions/{record.decision_id}/lineage",
                params={"soil_execution": "true"},
                headers=headers,
            )
        if response.status_code == 404:
            raise HTTPException(409, "approved soil decision unavailable")
        if response.status_code != 200:
            raise HTTPException(503, "decision owner unavailable")
        proof = response.json()
    except (
        DecisionServiceAuthUnavailable,
        httpx.HTTPError,
        httpx.InvalidURL,
        ValueError,
    ) as exc:
        raise HTTPException(503, "decision owner unavailable") from exc
    if not _matches(record, proof):
        raise HTTPException(409, "soil approval does not match execution")
    return proof
