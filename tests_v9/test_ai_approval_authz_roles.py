"""Advisor approvals: who may decide, no self-approval, one resume per approval.

Before: approve / deny / resume only required *some* authenticated user of the tenant, so a
viewer or farmer could approve a mutating tool call, the user who asked for the action could
approve it, and one approval could be resumed any number of times.
"""

from __future__ import annotations

import sys
from pathlib import Path
from threading import get_ident

import httpx
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from services.ai_agronomist import agent_stores as S  # noqa: E402
from services.ai_agronomist import approval_authz as A  # noqa: E402
from services.ai_agronomist import main as M  # noqa: E402

_TENANT = "tenant-1"


def _hdr(user: str = "approver-1", role: str | None = "expert") -> dict[str, str]:
    h = {"X-Tenant-Id": _TENANT, "X-User-Id": user}
    if role is not None:
        h["X-User-Role"] = role
    return h


def _record(rid: str = "apr_1", requested_by: str | None = "farmer-9") -> dict:
    return {
        "id": rid,
        "status": "pending",
        "tool": "create_prescription_map",
        "tenant_id": _TENANT,
        "params": {"field_id": "f1"},
        "input_hash": "h1",
        "requested_by": requested_by,
    }


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.InMemoryApprovalStore())
    return TestClient(M.app)


@pytest.mark.parametrize("path", ["/v1/approvals/approve", "/v1/approvals/deny"])
@pytest.mark.parametrize("role", [None, "", "viewer", "farmer", "worker", "platform_admin", "x"])
def test_a_role_without_decision_approve_cannot_decide(client, path, role):
    M._APPROVAL_STORE.create(_record())
    r = client.post(path, json={"approval": {"id": "apr_1"}}, headers=_hdr(role=role))
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "approver_role_required"
    assert M._APPROVAL_STORE.get("apr_1")["status"] == "pending"  # nothing decided


@pytest.mark.parametrize("role", ["owner", "admin", "manager", "agronomist", "expert", "EXPERT"])
def test_roles_holding_decision_approve_can_approve(client, role):
    M._APPROVAL_STORE.create(_record())
    r = client.post(
        "/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr(role=role)
    )
    assert r.status_code == 200, r.text


def test_approver_roles_match_the_platform_decision_approve_matrix():
    """The advisor cannot import the platform, so the set is pinned against its role map."""
    platform_src = (ROOT / "services/sahool-platform/api/platform_runtime.py").read_text(
        encoding="utf-8"
    )
    authz_src = (ROOT / "services/sahool-platform/core/authorization.py").read_text(
        encoding="utf-8"
    )
    for name, platform_role in {
        "admin": "OWNER",
        "manager": "MANAGER",
        "agronomist": "AGRONOMIST",
        "expert": "AGRONOMIST",
    }.items():
        assert f'"{name}": UserRole.{platform_role},' in platform_src, name
    for refused in ("farmer", "worker", "viewer", "platform_admin"):
        assert refused not in A.APPROVER_ROLES, refused
    assert "Permission.DECISION_APPROVE" in authz_src


def test_the_requester_cannot_approve_their_own_request(client):
    M._APPROVAL_STORE.create(_record(requested_by="agro-7"))
    r = client.post(
        "/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr("agro-7")
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "self_approval_forbidden"
    assert M._APPROVAL_STORE.get("apr_1")["status"] == "pending"
    # The requester may still withdraw it (deny), and someone else may approve.
    other = client.post(
        "/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr("agro-8")
    )
    assert other.status_code == 200


def test_the_body_cannot_clear_requested_by(client):
    M._APPROVAL_STORE.create(_record(requested_by="agro-7"))
    r = client.post(
        "/v1/approvals/approve",
        json={"approval": {"id": "apr_1", "requested_by": "someone-else"}},
        headers=_hdr("agro-7"),
    )
    assert r.status_code == 403


def test_resume_is_single_use(client):
    M._APPROVAL_STORE.create(_record())
    assert (
        client.post(
            "/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr()
        ).status_code
        == 200
    )
    first = client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr())
    assert first.status_code == 200
    stored = M._APPROVAL_STORE.get("apr_1")
    assert stored["status"] == A.STATUS_RESUMED and stored["resumed_by"] == "approver-1"
    # Another approver cannot take a second handoff.
    second = client.post(
        "/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr("approver-2")
    )
    assert second.status_code == 409
    # The same approver gets the same handoff back (a replay, not a new authorization).
    replay = client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr())
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert M._APPROVAL_STORE.get("apr_1")["resumed_at"] == stored["resumed_at"]


def test_resume_needs_an_approver_role(client):
    M._APPROVAL_STORE.create(_record())
    client.post("/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr())
    r = client.post(
        "/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr(role="viewer")
    )
    assert r.status_code == 403
    assert M._APPROVAL_STORE.get("apr_1")["status"] == "approved"


def test_chat_stamps_the_gateway_user_on_records_it_creates():
    saved: list[dict] = []
    save = A.stamp_requester(saved.append, " farmer-9 ")
    save({"id": "apr_x", "requested_by": "spoofed"})
    assert saved == [{"id": "apr_x", "requested_by": "farmer-9"}]
    A.stamp_requester(saved.append, None)({"id": "apr_y"})
    assert saved[-1]["requested_by"] is None  # service-token call: no human requester


def test_every_evidence_endpoint_passes_the_gateway_user():
    src = (ROOT / "services/ai_agronomist/main.py").read_text(encoding="utf-8")
    assert "save_pending_approval=stamp_requester(_save_pending_approval, x_user_id)" in src
    assert src.count('x_user_id: str | None = Header(default=None, alias="X-User-Id")') == 4
    assert src.count("x_user_id=x_user_id,") == 4


def test_resume_store_failure_is_503_and_writes_no_audit(client, monkeypatch):
    M._APPROVAL_STORE.create(_record())
    client.post("/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr())
    audits: list[dict] = []
    monkeypatch.setattr(M, "_save_agent_tool_audit", audits.append)

    def _boom(*_a, **_k):
        raise RuntimeError("redis down")

    monkeypatch.setattr(M._APPROVAL_STORE, "transition", _boom)
    r = client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr())
    assert r.status_code == 503 and r.json()["detail"] == "approval_store_unavailable"
    assert audits == []  # no handoff recorded when uniqueness is unknown


def test_a_resume_that_loses_the_transition_race_is_409(client, monkeypatch):
    M._APPROVAL_STORE.create(_record())
    client.post("/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr())
    monkeypatch.setattr(M._APPROVAL_STORE, "transition", lambda *_a, **_k: False)
    r = client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr())
    assert r.status_code == 409 and r.json()["detail"] == "approval_already_resumed"


@pytest.mark.parametrize("path", ["/v1/query", "/v1/chat", "/v1/explain", "/v1/recommend"])
def test_each_evidence_endpoint_stamps_the_gateway_user_on_a_created_record(
    client, monkeypatch, path
):
    async def _fake_runtime(req, **kw):
        kw["save_pending_approval"]({"id": "apr_chat", "tenant_id": _TENANT, "status": "pending"})
        return {"ok": True}

    monkeypatch.setattr(M, "_build_evidence_response_runtime", _fake_runtime)
    r = client.post(
        path,
        json={"question": "اسقِ الحقل؟"},
        headers={"X-Tenant-Id": _TENANT, "X-User-Id": "farmer-9"},
    )
    assert r.status_code == 200, r.text
    assert M._APPROVAL_STORE.get("apr_chat")["requested_by"] == "farmer-9"


def test_audit_failure_after_resume_is_recoverable_by_the_same_approver_only(client, monkeypatch):
    """Review of #1497: the approval was consumed before the audit write; if that write failed,
    a retry got 409 and the handoff was lost. The same approver now gets the same envelope back
    (no second authorization); anyone else still gets 409."""
    M._APPROVAL_STORE.create(_record())
    client.post("/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr())

    def _audit_down(_rec):
        raise RuntimeError("redis down")

    monkeypatch.setattr(M, "_save_agent_tool_audit", _audit_down)
    failed = TestClient(M.app, raise_server_exceptions=False).post(
        "/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr()
    )
    assert failed.status_code == 500
    assert M._APPROVAL_STORE.get("apr_1")["status"] == A.STATUS_RESUMED
    monkeypatch.setattr(M, "_save_agent_tool_audit", lambda _rec: None)
    again = client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr())
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["resume"]["approval_id"] == "apr_1"
    other = client.post(
        "/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr("approver-2")
    )
    assert other.status_code == 409


def _audit_down(_rec):
    raise RuntimeError("redis down: secret payload")


@pytest.mark.parametrize(("action", "status"), [("approve", "approved"), ("deny", "denied")])
def test_a_failed_decision_audit_is_reported_and_completed_by_the_same_approver(
    client, monkeypatch, caplog, action, status
):
    """The decision commits before its audit. A failed audit write used to answer 500, and the
    retry 409, so the decision stood with no audit record at all."""
    M._APPROVAL_STORE.create(_record())
    path = f"/v1/approvals/{action}"
    audits: list[dict] = []
    monkeypatch.setattr(M, "_save_agent_tool_audit", _audit_down)
    failed = client.post(
        path, json={"approval": {"id": "apr_1"}, "reason": "first reason"}, headers=_hdr()
    )
    assert failed.status_code == 503
    assert failed.json()["detail"] == "approval_decided_audit_unavailable"
    decided = M._APPROVAL_STORE.get("apr_1")
    assert decided["status"] == status
    assert any("apr_1" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)
    assert "secret payload" not in caplog.text

    monkeypatch.setattr(M, "_save_agent_tool_audit", audits.append)
    other = client.post(path, json={"approval": {"id": "apr_1"}}, headers=_hdr("approver-2"))
    assert other.status_code == 409 and audits == []
    again = client.post(
        path,
        json={"approval": {"id": "apr_1", "comment": "not stored"}, "reason": "another reason"},
        headers=_hdr(),
    )
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert "comment" not in again.json()["approval"]
    assert M._APPROVAL_STORE.get("apr_1") == decided  # no second decision
    (audit,) = audits
    assert (audit["outcome"], audit["user_id"]) == (status, "approver-1")
    assert audit["timestamp"] == decided["decided_at"]
    if action == "deny":
        assert audit["result_summary"] == "first reason"


def test_a_decision_is_not_marked_replayed_the_first_time(client):
    M._APPROVAL_STORE.create(_record())
    first = client.post("/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr())
    assert first.status_code == 200 and "replayed" not in first.json()
    # The opposite decision is not a retry, even from the same approver.
    deny = client.post("/v1/approvals/deny", json={"approval": {"id": "apr_1"}}, headers=_hdr())
    assert deny.status_code == 409


# --- Pending read (owner decision, 9 Dec 2026: hybrid) --------------------------------------
# Before: GET /v1/approvals/pending required only an authenticated user of the tenant, so a
# farmer or viewer read every pending request of the tenant, including other users' and the
# service's. Approver roles still see the whole tenant queue; others see only their own.


def _seed_pending_queue() -> None:
    M._APPROVAL_STORE.create(_record("apr_farmer", requested_by="farmer-9"))
    M._APPROVAL_STORE.create(_record("apr_other", requested_by="worker-4"))
    M._APPROVAL_STORE.create(_record("apr_service", requested_by=None))
    M._APPROVAL_STORE.create({**_record("apr_foreign", requested_by="farmer-9"), "tenant_id": "t2"})


def _pending_ids(client, user: str, role: str | None) -> list[str]:
    r = client.get("/v1/approvals/pending", headers=_hdr(user=user, role=role))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == len(body["pending"])
    return sorted(rec["id"] for rec in body["pending"])


@pytest.mark.parametrize(
    "role", ["owner", "admin", "manager", "agronomist", "expert", "EXPERT", "  Owner "]
)
def test_an_approver_reads_the_whole_tenant_queue(client, role):
    _seed_pending_queue()
    assert _pending_ids(client, "approver-1", role) == ["apr_farmer", "apr_other", "apr_service"]


@pytest.mark.parametrize("role", [None, "", "viewer", "farmer", "worker", "platform_admin", "x"])
def test_a_non_approver_reads_only_its_own_requests(client, role):
    _seed_pending_queue()
    assert _pending_ids(client, "farmer-9", role) == ["apr_farmer"]
    assert _pending_ids(client, "nobody-1", role) == []
    # The requester match is exact: a prefix or substring of another user's id sees nothing.
    for partial in ("farmer", "armer-9", "farmer-"):
        assert _pending_ids(client, partial, role) == []


def test_no_role_reads_another_tenants_pending_request(client):
    _seed_pending_queue()
    for user, role in [("approver-1", "owner"), ("farmer-9", "farmer")]:
        assert "apr_foreign" not in _pending_ids(client, user, role)


@pytest.mark.asyncio
async def test_pending_approvals_reports_an_unavailable_redis_store(monkeypatch):
    loop_thread = get_ident()
    read_threads = []

    class DisconnectedRedis:
        def smembers(self, _key):
            read_threads.append(get_ident())
            raise ConnectionError("test approval store disconnected")

    monkeypatch.setattr(M, "_APPROVAL_STORE", S.RedisApprovalStore(DisconnectedRedis()))
    transport = httpx.ASGITransport(app=M.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/v1/approvals/pending", headers=_hdr())

    assert response.status_code == 503
    assert response.json() == {"detail": "approval_store_unavailable"}
    assert len(read_threads) == 1 and read_threads[0] != loop_thread


def test_visible_pending_never_matches_an_empty_requester():
    """A blank gateway user id must not match the service's requested_by=None records."""
    records = [_record("apr_service", requested_by=None), _record("apr_blank", requested_by="")]
    assert A.visible_pending(records, "", "farmer") == []
    assert A.visible_pending(records, "  ", None) == []


def test_a_user_literally_named_none_does_not_read_service_records(client):
    """requested_by=None must not stringify to 'None' and match a user of that id (lab V10)."""
    _seed_pending_queue()
    for user in ("None", "none"):
        assert _pending_ids(client, user, "farmer") == []
    assert A.visible_pending([_record("apr_service", requested_by=None)], "None", None) == []


def test_visible_pending_matches_a_padded_user_id_to_its_stamped_requester():
    """stamp_requester strips the id; the read side must compare the stripped id too (lab V9)."""
    records = [_record("apr_farmer", requested_by="farmer-9")]
    assert [r["id"] for r in A.visible_pending(records, "  farmer-9 ", "farmer")] == ["apr_farmer"]
