"""Owner-verified scope and purpose-bound authority for an inert scouting draft."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException, Request
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    model_validator,
)

from shared.contracts.remote_sensing.verification_delivery import flag_enabled
from shared.security.service_tenant_assertion import (
    TenantAssertionError,
    create_tenant_assertion,
    verify_tenant_assertion,
)

DRAFT_APPROVAL_REQUEST_PATH = "/internal/scouting-drafts/approval-requests"
DRAFT_APPROVAL_CLAIM_PATH = "/internal/scouting-drafts/approval-claims"
DRAFT_REVIEWER_CHECK_PATH = "/internal/scouting-drafts/reviewer-check"
DRAFT_APPROVAL_ID = r"^apr_[a-f0-9]{32}$"
DRAFT_FIELD_ID = r"^[A-Za-z0-9_.:-]{1,50}$"
DRAFT_ANOMALY_REF = r"^urn:sahool:anomaly:[A-Za-z0-9_.:-]{1,200}$"
_DRAFT_CALLERS = {
    DRAFT_APPROVAL_REQUEST_PATH: "field-management-service",
    DRAFT_APPROVAL_CLAIM_PATH: "field-management-service",
    DRAFT_REVIEWER_CHECK_PATH: "ai-agronomist",
}
_REQUEST_ID = re.compile(r"[a-f0-9]{32}\.[a-f0-9]{64}")
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ActorId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
ApprovalId = Annotated[str, StringConstraints(pattern=DRAFT_APPROVAL_ID)]


class ScoutingDraftModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DraftScope(ScoutingDraftModel):
    tenant_id: UUID
    field_id: str = Field(pattern=DRAFT_FIELD_ID)
    season_id: str = Field(pattern=r"^[^\x00-\x1f\x7f]{1,128}$")
    anomaly_ref: str = Field(pattern=DRAFT_ANOMALY_REF)
    anomaly_version: StrictInt = Field(ge=1)
    snapshot_digest: Digest
    geometry_version: StrictInt | None = Field(default=None, ge=0)


class DraftApprovalRequest(ScoutingDraftModel):
    approval_id: ApprovalId
    requested_by: ActorId
    scope: DraftScope


class DraftApprovalIntake(ScoutingDraftModel):
    """Owner-signed request with the exact legacy id for a read-only replay lookup."""

    request: DraftApprovalRequest
    legacy_approval_id: ApprovalId


class DraftApprovalClaim(ScoutingDraftModel):
    tenant_id: UUID
    approval_id: ApprovalId
    reviewer_id: ActorId


class DraftReviewerCheck(ScoutingDraftModel):
    tenant_id: UUID
    field_id: str = Field(pattern=DRAFT_FIELD_ID)
    reviewer_id: ActorId
    role: str = Field(pattern=r"^[a-z_]{1,32}$")


class DraftApprovalGrant(ScoutingDraftModel):
    request: DraftApprovalRequest
    input_hash: Digest
    reviewed_by: ActorId
    decided_at: AwareDatetime
    resumed_at: AwareDatetime

    @model_validator(mode="after")
    def validate_decision(self) -> DraftApprovalGrant:
        if self.reviewed_by == self.request.requested_by or self.decided_at > self.resumed_at:
            raise ValueError("a separate reviewer must approve the request before resuming it")
        return self


class SignedDraftApproval(ScoutingDraftModel):
    grant: DraftApprovalGrant
    signature: Digest


def drafts_enabled() -> bool:
    return flag_enabled(os.getenv("SCOUTING_DRAFTS_ENABLED", "0"))


def assert_drafts_enabled() -> None:
    if not drafts_enabled():
        raise HTTPException(503, "scouting_drafts_disabled")


def _key() -> str:
    key = os.getenv("SCOUTING_DRAFT_SIGNING_KEY", "")
    other_credentials = (
        "SAHOOL_AGENT_TOKEN",
        "FIELD_TASKS_SERVICE_TOKEN",
        "FIELD_SERVICE_TENANT_ASSERTION_KEY",
        "PLATFORM_TENANT_ASSERTION_KEY",
        "VEGETATION_VERIFICATION_TENANT_ASSERTION_KEY",
        "VEGETATION_VERIFICATION_SERVICE_TOKEN",
    )
    if len(key.encode()) < 32 or any(key == os.getenv(name) for name in other_credentials):
        raise HTTPException(503, "scouting_draft_signing_key_unavailable")
    return key


def draft_digest(model: BaseModel) -> str:
    raw = json.dumps(
        model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def draft_service_headers(path: str, tenant_id: str, body: BaseModel) -> dict[str, str]:
    request_id = f"{uuid4().hex}.{draft_digest(body)}"
    assertion = create_tenant_assertion(
        _key(),
        _DRAFT_CALLERS[path],
        str(tenant_id),
        method="POST",
        path=path,
        request_id=request_id,
    )
    return {"X-Scouting-Draft-Assertion": assertion, "X-Request-Id": request_id}


def verify_draft_service(
    path: str,
    tenant_id: str,
    body: BaseModel,
    assertion: str | None,
    request_id: str | None,
) -> None:
    key = _key()
    if (
        not request_id
        or not _REQUEST_ID.fullmatch(request_id)
        or not hmac.compare_digest(request_id.rsplit(".", 1)[1], draft_digest(body))
    ):
        raise HTTPException(403, "scouting_draft_request_binding_invalid")
    try:
        verify_tenant_assertion(
            assertion or "",
            {"current": key},
            _DRAFT_CALLERS[path],
            str(tenant_id),
            expected_method="POST",
            expected_path=path,
            expected_request_id=request_id,
        )
    except TenantAssertionError as exc:
        raise HTTPException(403, "scouting_draft_owner_assertion_invalid") from exc


def field_owner_headers(path: str, tenant_id: str, body: BaseModel) -> dict[str, str]:
    if path == DRAFT_REVIEWER_CHECK_PATH:
        raise ValueError("the reviewer check requires the advisor caller")
    return draft_service_headers(path, tenant_id, body)


def verify_field_owner(
    path: str,
    tenant_id: str,
    body: BaseModel,
    assertion: str | None,
    request_id: str | None,
) -> None:
    if path == DRAFT_REVIEWER_CHECK_PATH:
        raise ValueError("the reviewer check requires the advisor caller")
    verify_draft_service(path, tenant_id, body, assertion, request_id)


def seal_draft_request(req: DraftApprovalRequest) -> str:
    return hmac.new(
        _key().encode(), f"scouting-draft:request:v1:{draft_digest(req)}".encode(), hashlib.sha256
    ).hexdigest()


def seal_draft_grant(grant: DraftApprovalGrant) -> str:
    return hmac.new(
        _key().encode(), f"scouting-draft:grant:v1:{draft_digest(grant)}".encode(), hashlib.sha256
    ).hexdigest()


def verify_draft_grant(signed: SignedDraftApproval) -> DraftApprovalGrant:
    if not hmac.compare_digest(signed.signature, seal_draft_grant(signed.grant)):
        raise HTTPException(503, "scouting_draft_approval_receipt_invalid")
    return signed.grant


def draft_service_origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        if (
            value == value.strip()
            and not any(char in value for char in ("\\", "\r", "\n", "\t"))
            and parts.scheme in {"http", "https"}
            and parts.hostname
            and (parts.port is None or parts.port > 0)
            and parts.username is None
            and parts.password is None
            and parts.path in {"", "/"}
            and not (parts.query or parts.fragment)
        ):
            return value.rstrip("/")
    except ValueError:
        pass
    raise HTTPException(503, "scouting_draft_service_unconfigured")


async def verified_draft_bearer(
    request: Request, tenant_id: str, user_id: str, role: str | None
) -> str:
    """Verify the same user's access token with Auth, with revocation required for writes."""
    cookie = request.cookies.get("sahool_at")
    authorization = f"Bearer {cookie}" if cookie else request.headers.get("Authorization", "")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(401, "scouting_draft_user_token_required")
    authorization = f"Bearer {parts[1]}"
    auth = draft_service_origin(os.getenv("SCOUTING_DRAFT_AUTH_URL", ""))
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.get(
                f"{auth}/v1/auth/verify",
                headers={"Authorization": authorization, "X-Original-Method": request.method},
                follow_redirects=False,
            )
        if response.status_code in {401, 403}:
            raise HTTPException(response.status_code, "scouting_draft_user_token_refused")
        response.raise_for_status()
        verified = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "scouting_draft_identity_unavailable") from exc
    if (
        not isinstance(verified, dict)
        or verified.get("valid") is not True
        or str(verified.get("tenant_id")) != str(tenant_id)
        or str(verified.get("user_id")) != str(user_id)
        or not role
        or str(verified.get("role") or "").strip().lower() != role.strip().lower()
    ):
        raise HTTPException(403, "scouting_draft_identity_mismatch")
    return authorization
