"""The draft approval channel binds the owner, operation and original human identity."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
import respx
from fastapi import HTTPException, Request

from shared.contracts.remote_sensing.scouting_draft import (
    DRAFT_APPROVAL_CLAIM_PATH,
    DRAFT_APPROVAL_REQUEST_PATH,
    DRAFT_REVIEWER_CHECK_PATH,
    DraftApprovalClaim,
    DraftApprovalGrant,
    DraftApprovalRequest,
    DraftReviewerCheck,
    DraftScope,
    SignedDraftApproval,
    draft_digest,
    draft_service_headers,
    field_owner_headers,
    seal_draft_grant,
    verified_draft_bearer,
    verify_draft_grant,
    verify_draft_service,
    verify_field_owner,
)

pytestmark = pytest.mark.unit
TENANT = UUID("04bb4742-4334-4669-8be3-4f1983477f66")
APPROVAL_ID = "apr_" + "1" * 32


def test_owner_assertion_cannot_authorize_a_different_command_or_body(monkeypatch):
    monkeypatch.setenv("SCOUTING_DRAFT_SIGNING_KEY", "scouting-draft-unit-fixture-value-000")
    claim = DraftApprovalClaim(tenant_id=TENANT, approval_id=APPROVAL_ID, reviewer_id="reviewer")
    headers = field_owner_headers(DRAFT_APPROVAL_CLAIM_PATH, str(TENANT), claim)

    def verify(path, body):
        verify_field_owner(
            path, str(TENANT), body, headers["X-Scouting-Draft-Assertion"], headers["X-Request-Id"]
        )

    verify(DRAFT_APPROVAL_CLAIM_PATH, claim)
    with pytest.raises(HTTPException, match="scouting_draft_owner_assertion_invalid"):
        verify(DRAFT_APPROVAL_REQUEST_PATH, claim)
    with pytest.raises(HTTPException, match="scouting_draft_request_binding_invalid"):
        verify(DRAFT_APPROVAL_CLAIM_PATH, claim.model_copy(update={"reviewer_id": "another-user"}))


def test_owner_grant_seal_covers_the_exact_anomaly_version(monkeypatch):
    monkeypatch.setenv("SCOUTING_DRAFT_SIGNING_KEY", "scouting-draft-unit-fixture-value-000")
    scope = DraftScope(
        tenant_id=TENANT,
        field_id="field-1",
        season_id="season-1",
        anomaly_ref="urn:sahool:anomaly:observation-1",
        anomaly_version=1,
        snapshot_digest="a" * 64,
    )
    request = DraftApprovalRequest(approval_id=APPROVAL_ID, requested_by="requester", scope=scope)
    now = datetime.now(UTC)
    grant = DraftApprovalGrant(
        request=request,
        input_hash=draft_digest(request),
        reviewed_by="reviewer",
        decided_at=now,
        resumed_at=now,
    )
    signed = SignedDraftApproval(grant=grant, signature=seal_draft_grant(grant))
    assert verify_draft_grant(signed) == grant

    changed = request.model_copy(update={"scope": scope.model_copy(update={"anomaly_version": 2})})
    forged = signed.model_copy(update={"grant": grant.model_copy(update={"request": changed})})
    with pytest.raises(HTTPException, match="scouting_draft_approval_receipt_invalid"):
        verify_draft_grant(forged)


def test_advisor_review_check_cannot_be_replayed_as_an_owner_command(monkeypatch):
    monkeypatch.setenv("SCOUTING_DRAFT_SIGNING_KEY", "scouting-draft-unit-fixture-value-000")
    check = DraftReviewerCheck(
        tenant_id=TENANT, field_id="field-1", reviewer_id="reviewer", role="agronomist"
    )
    headers = draft_service_headers(DRAFT_REVIEWER_CHECK_PATH, str(TENANT), check)
    assertion, request_id = headers["X-Scouting-Draft-Assertion"], headers["X-Request-Id"]
    verify_draft_service(DRAFT_REVIEWER_CHECK_PATH, str(TENANT), check, assertion, request_id)
    with pytest.raises(HTTPException, match="scouting_draft_owner_assertion_invalid"):
        verify_field_owner(DRAFT_APPROVAL_REQUEST_PATH, str(TENANT), check, assertion, request_id)


@pytest.mark.asyncio
async def test_auth_resolves_the_cookie_for_the_original_write_and_matches_its_actor(monkeypatch):
    monkeypatch.setenv("SCOUTING_DRAFT_AUTH_URL", "http://sahool-auth:8000")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [
                (b"authorization", b"Bearer header-fixture"),
                (b"cookie", b"sahool_at=cookie-fixture"),
            ],
        }
    )
    with respx.mock(assert_all_called=True) as routes:
        mocked = routes.get("http://sahool-auth:8000/v1/auth/verify").mock(
            return_value=httpx.Response(
                200,
                json={
                    "valid": True,
                    "tenant_id": str(TENANT),
                    "user_id": "reviewer",
                    "role": "expert",
                },
            )
        )
        assert (
            await verified_draft_bearer(request, str(TENANT), "reviewer", "expert")
            == "Bearer cookie-fixture"
        )
        assert mocked.calls.last.request.headers["authorization"] == "Bearer cookie-fixture"
        assert mocked.calls.last.request.headers["x-original-method"] == "POST"
        with pytest.raises(HTTPException, match="scouting_draft_identity_mismatch"):
            await verified_draft_bearer(request, str(TENANT), "other-user", "expert")
