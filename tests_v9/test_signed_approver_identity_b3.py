"""F180 B3 (owner decision 2026-12-23): the approver's identity is signed, never a header.

The advisor's approval routes took the approver's id and role from ``X-User-Id`` and
``X-User-Role``: live, a viewer's token with a forged ``X-User-Role: owner`` approved, and
``refuse_self_approval`` compared the requester with a header the caller writes. The approver now
comes from the access token auth signed (``shared.security.gateway_deps.verified_approver``:
``sub``, ``role``, ``tenant_id``), bound to the route's tenant; a header that contradicts it is
403, and production without a signed identity is 401. The requester stamped on a new approval
is the signed ``sub`` as well. Over the real handlers with real HS256 tokens.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

pytest.importorskip("fastapi")
pytest.importorskip("jwt")
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import agent_stores as S  # noqa: E402
from services.ai_agronomist import main as M  # noqa: E402
from shared.security import gateway_deps as G  # noqa: E402
from shared.security.tenant_assertion_headers import tenant_assertion_headers  # noqa: E402
from tests_v9.advisor_receipt_support import owner_verifies, with_receipt  # noqa: E402
from tests_v9.conftest import make_token  # noqa: E402

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
KEY = "a" * 43


def _bearer(user: str, role: str, tenant: str = TENANT_A) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(user_id=user, role=role, tenant_id=tenant)}"}


def _record(rid: str = "apr_1", requested_by: str = "farmer-9", tenant: str = TENANT_A) -> dict:
    return {
        "id": rid,
        "status": "pending",
        "tool": "create_prescription_map",
        "tenant_id": tenant,
        "params": {"field_id": "f1"},
        "input_hash": "h1",
        "requested_by": requested_by,
    }


@pytest.fixture(params=["development", "production"])
def client(request, monkeypatch):
    monkeypatch.setenv("SAHOOL_ENV", request.param)
    monkeypatch.setenv("SAHOOL_ALLOW_HS256_IN_PROD", "1")  # the test tokens are HS256
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("AI_AGRONOMIST_TENANT_ASSERTION_KEY", raising=False)
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.InMemoryApprovalStore())
    monkeypatch.setattr(M, "_save_agent_tool_audit", lambda _r: None)
    return TestClient(M.app)


def _approve(client, headers, rid="apr_1"):
    return client.post("/v1/approvals/approve", json={"approval": {"id": rid}}, headers=headers)


def test_a_viewer_token_with_a_forged_owner_role_cannot_approve(client):
    M._APPROVAL_STORE.create(_record())
    forged = {**_bearer("viewer-1", "viewer"), "X-User-Role": "owner", "X-User-Id": "viewer-1"}
    r = _approve(client, forged)
    assert (r.status_code, r.json()["detail"]) == (403, "approver_identity_mismatch"), r.text
    r = _approve(client, _bearer("viewer-1", "viewer"))  # no header at all: the token's role
    assert (r.status_code, r.json()["detail"]) == (403, "approver_role_required"), r.text
    assert M._APPROVAL_STORE.get("apr_1")["status"] == "pending"


def test_a_forged_user_header_does_not_get_around_self_approval(client):
    M._APPROVAL_STORE.create(_record(requested_by="farmer-9"))
    own = _bearer("farmer-9", "expert")
    r = _approve(client, {**own, "X-User-Id": "someone-else"})
    assert (r.status_code, r.json()["detail"]) == (403, "approver_identity_mismatch"), r.text
    r = _approve(client, own)
    assert (r.status_code, r.json()["detail"]) == (403, "self_approval_forbidden"), r.text
    assert M._APPROVAL_STORE.get("apr_1")["status"] == "pending"


def test_the_signed_approver_is_the_approver_of_record(client, monkeypatch):
    owner_verifies(monkeypatch)
    M._APPROVAL_STORE.create(with_receipt(_record(requested_by="farmer-9")))
    r = _approve(client, _bearer("expert-1", "expert"))
    assert r.status_code == 200, r.text
    stored = M._APPROVAL_STORE.get("apr_1")
    assert stored["status"] == "approved" and stored["decided_by"] == "expert-1"


def test_a_token_of_another_tenant_decides_nothing_here(client):
    M._APPROVAL_STORE.create(_record())
    foreign = _bearer("expert-b", "expert", tenant=TENANT_B)
    r = _approve(client, {**foreign, "X-Tenant-Id": TENANT_A})
    assert (r.status_code, r.json()["detail"]) == (403, "tenant_mismatch"), r.text
    # Without the header the token's own tenant is the route's: A's approval is not found there.
    assert _approve(client, foreign).status_code in (403, 404)
    r = client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=foreign)
    assert r.status_code == 404, r.text
    assert M._APPROVAL_STORE.get("apr_1")["status"] == "pending"


def test_an_assertion_for_one_tenant_and_a_user_of_another_are_refused(client, monkeypatch):
    """A service asserting tenant A cannot carry a user of tenant B as the approver."""
    monkeypatch.setenv("AI_AGRONOMIST_TENANT_ASSERTION_KEY", KEY)
    monkeypatch.setenv("AI_AGRONOMIST_ALLOWED_CALLERS", "supervisor-agent")
    monkeypatch.setattr(G, "claim_assertion_once", lambda *_a: None)  # nonce store not measured
    M._APPROVAL_STORE.create(_record())
    signed = tenant_assertion_headers(
        key=KEY,
        key_id="current",
        service="supervisor-agent",
        tenant_id=TENANT_A,
        method="POST",
        path="/v1/approvals/approve",
    )
    r = _approve(client, {**signed, **_bearer("expert-b", "expert", tenant=TENANT_B)})
    assert (r.status_code, r.json()["detail"]) == (403, "approver_tenant_mismatch"), r.text


def test_production_without_a_signed_identity_is_401(monkeypatch):
    monkeypatch.setenv("SAHOOL_ENV", "production")
    headers = [(b"x-user-id", b"expert-1"), (b"x-user-role", b"owner")]
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": headers})
    with pytest.raises(HTTPException) as refused:
        G.verified_approver(request, tenant=TENANT_A)
    assert (refused.value.status_code, refused.value.detail) == (401, "verified_approver_required")
    assert G.verified_user_id(request) is None  # never stamps a header as the requester
    monkeypatch.setenv("SAHOOL_ENV", "development")
    dev = G.verified_approver(request, tenant=TENANT_A)
    assert (dev.user_id, dev.role, dev.signed) == ("expert-1", "owner", False)


def test_the_requester_stamped_on_a_new_approval_is_the_signed_user(client, monkeypatch):
    saved: list[dict] = []
    monkeypatch.setattr(M, "_save_pending_approval", saved.append)

    async def runtime(req, *, save_pending_approval, **_):
        save_pending_approval({"id": "apr_new", "tenant_id": TENANT_A})
        return {"ok": True}

    monkeypatch.setattr(M, "_build_evidence_response_runtime", runtime)
    r = client.post(
        "/v1/query",
        json={"question": "q"},
        headers={**_bearer("farmer-9", "farmer"), "X-User-Id": "someone-else"},
    )
    assert r.status_code == 200, r.text
    assert saved == [{"id": "apr_new", "tenant_id": TENANT_A, "requested_by": "farmer-9"}]
