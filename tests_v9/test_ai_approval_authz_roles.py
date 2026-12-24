"""Advisor approvals: who may decide, no self-approval, one resume per approval.

Before: approve / deny / resume only required *some* authenticated user of the tenant, so a
viewer or farmer could approve a mutating tool call, the user who asked for the action could
approve it, and one approval could be resumed any number of times.
"""

from __future__ import annotations

import re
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
from services.ai_agronomist import approval_receipts  # noqa: E402
from services.ai_agronomist import main as M  # noqa: E402
from tests_v9.advisor_receipt_support import owner_verifies, with_receipt  # noqa: E402

_TENANT = "tenant-1"


def _hdr(user: str = "approver-1", role: str | None = "expert") -> dict[str, str]:
    h = {"X-Tenant-Id": _TENANT, "X-User-Id": user}
    if role is not None:
        h["X-User-Role"] = role
    return h


def _record(rid: str = "apr_1", requested_by: str | None = "farmer-9") -> dict:
    return with_receipt(
        {
            "id": rid,
            "status": "pending",
            "tool": "create_prescription_map",
            "tenant_id": _TENANT,
            "params": {"field_id": "f1"},
            "input_hash": "h1",
            "requested_by": requested_by,
        }
    )


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.InMemoryApprovalStore())
    owner_verifies(monkeypatch)
    return TestClient(M.app)


class _FlakyAudit:
    """The in-memory audit store behind the API, refusing the outcome named in ``refuse``."""

    def __init__(self, monkeypatch) -> None:
        self.store = S.InMemoryAuditStore()
        self.refuse: str | None = None
        monkeypatch.setattr(M, "_AUDIT_STORE", self)

    def append(self, record) -> None:
        if self.refuse in ("*", record.get("outcome")):
            raise RuntimeError("redis down")
        self.store.append(record)

    def records(self) -> list[dict]:
        return self.store.recent(100, tenant_id=_TENANT)

    def outcomes(self) -> list[str]:
        return [r["outcome"] for r in self.records()]


def _approve(client, user: str = "approver-1"):
    return client.post(
        "/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr(user)
    )


def _resume(client, user: str = "approver-1"):
    return client.post("/v1/approvals/resume", json={"approval_id": "apr_1"}, headers=_hdr(user))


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


def _stamp_of(reply) -> dict:
    assert reply.status_code == 200, reply.text
    return reply.json()["resume"]["advice_audit_receipt"]


def test_every_approve_and_resume_reply_carries_the_owners_stamp(client):
    """The first reply and its replay alike: a retry must not hand over advice without its proof."""
    record = _record()
    M._APPROVAL_STORE.create(record)
    replies = [_approve(client), _approve(client), _resume(client), _resume(client)]
    assert [r.json().get("replayed", False) for r in replies] == [False, True, False, True]
    for reply in replies:
        stamp = _stamp_of(reply)
        assert stamp["event_id"] == record["advice_receipt"]["receipt_id"]
        assert (stamp["tenant_id"], stamp["field_id"]) == (_TENANT, "f1")


@pytest.mark.parametrize("done", ["nothing", "approved", "resumed"])
def test_no_approve_or_resume_passes_while_the_platform_is_down(client, monkeypatch, done):
    """The replays ask the owner again too, and a refused call leaves the record as it was."""
    M._APPROVAL_STORE.create(_record())
    if done != "nothing":
        assert _approve(client).status_code == 200
    if done == "resumed":
        assert _resume(client).status_code == 200
    before = M._APPROVAL_STORE.get("apr_1")

    async def down(**_):
        raise approval_receipts._unavailable()

    monkeypatch.setattr(approval_receipts, "read_owner_receipt", down)
    calls = {"nothing": [_approve], "approved": [_approve, _resume], "resumed": [_resume]}[done]
    for call in calls:
        reply = call(client)
        assert reply.status_code == 503 and reply.json()["detail"]["retryable"] is True
    assert M._APPROVAL_STORE.get("apr_1") == before


def test_a_body_cannot_supply_the_owners_stamp(client):
    M._APPROVAL_STORE.create(_record())
    forged = {"id": "apr_1", "advice_audit_receipt": {"event_id": "forged"}}
    reply = client.post("/v1/approvals/approve", json={"approval": forged}, headers=_hdr())
    assert _stamp_of(reply)["event_id"] != "forged"
    assert "advice_audit_receipt" not in M._APPROVAL_STORE.get("apr_1")
    assert "forged" not in reply.text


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
    # F180 B3: the requester is the signed user (verified token), not the X-User-Id header.
    assert src.count("x_user_id: str | None = Depends(require_requester)") == 4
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
    # The approve audit is ensured first; no handoff is recorded when uniqueness is unknown.
    assert [a["outcome"] for a in audits] == ["approved"]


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
    (no second authorization); anyone else still gets 409. The retry also writes the missing
    resume audit, and is refused as long as it cannot."""
    audit = _FlakyAudit(monkeypatch)
    M._APPROVAL_STORE.create(_record())
    client.post("/v1/approvals/approve", json={"approval": {"id": "apr_1"}}, headers=_hdr())

    audit.refuse = "resumed_for_domain_execution"
    for _ in range(2):  # the first call and a retry while the store is still down
        failed = _resume(client)
        assert failed.status_code == 503
        assert failed.json() == {"detail": "approval_resumed_audit_unavailable"}
        assert M._APPROVAL_STORE.get("apr_1")["status"] == A.STATUS_RESUMED
        assert audit.outcomes() == ["approved"]
    audit.refuse = None
    for _ in range(2):
        again = _resume(client)
        assert again.status_code == 200 and again.json()["replayed"] is True
        assert again.json()["resume"]["approval_id"] == "apr_1"
    assert audit.outcomes() == ["approved", "resumed_for_domain_execution"]
    resumed = M._APPROVAL_STORE.get("apr_1")
    assert audit.records()[-1]["timestamp"] == resumed["resumed_at"]
    assert audit.records()[-1]["user_id"] == "approver-1"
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


# --- No handoff without the persisted approve audit (review B2) ------------------------------


def test_resume_is_refused_until_the_approve_audit_is_persisted(client, monkeypatch):
    """Resume handed the decision off although its approve audit was never written, and the
    approver's retry then got 409, so that audit was missing for good."""
    audit = _FlakyAudit(monkeypatch)
    M._APPROVAL_STORE.create(_record())
    audit.refuse = "*"
    assert _approve(client).status_code == 503
    for user in ("approver-2", "approver-1"):
        refused = _resume(client, user)
        assert refused.status_code == 503
        assert refused.json() == {"detail": "approval_decided_audit_unavailable"}
        # Not consumed: resuming stays possible, and so does the approver's own retry.
        assert M._APPROVAL_STORE.get("apr_1")["status"] == "approved"
    audit.refuse = None
    again = _approve(client)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert audit.outcomes() == ["approved"]
    assert _resume(client, "approver-2").status_code == 200
    assert audit.outcomes() == ["approved", "resumed_for_domain_execution"]


def test_resume_writes_a_missing_approve_audit_as_the_approver_would_have(client, monkeypatch):
    audit = _FlakyAudit(monkeypatch)
    M._APPROVAL_STORE.create(_record())
    audit.refuse = "*"
    assert _approve(client).status_code == 503
    decided = M._APPROVAL_STORE.get("apr_1")
    audit.refuse = None

    assert _resume(client, "approver-2").status_code == 200
    approved, resumed = audit.records()
    assert (approved["outcome"], approved["user_id"]) == ("approved", "approver-1")
    assert approved["timestamp"] == decided["decided_at"]
    # The owner's stamp too: a repaired audit names the advice receipt the approval rests on.
    stamp = resumed["result"]["advice_audit_receipt"]
    assert stamp["event_id"] == decided["advice_receipt"]["receipt_id"]
    assert approved["result"] == A.approved_resume_envelope(decided, None, stamp)
    assert (resumed["outcome"], resumed["user_id"]) == (
        "resumed_for_domain_execution",
        "approver-2",
    )
    # A replayed resume needs the approve audit too: here the trail was lost in between.
    kept, audit.store = audit.store, S.InMemoryAuditStore()
    assert _resume(client, "approver-2").json()["replayed"] is True
    assert audit.outcomes() == ["approved", "resumed_for_domain_execution"]
    audit.store = kept
    # The approver's own late retry gets its answer, not 409, and adds no record.
    late = _approve(client)
    assert late.status_code == 200 and late.json()["replayed"] is True
    assert late.json()["approval"]["status"] == "approved"
    assert _approve(client, "approver-2").status_code == 409
    assert len(audit.records()) == 2
    assert M._APPROVAL_STORE.get("apr_1")["status"] == A.STATUS_RESUMED


@pytest.mark.parametrize("action", ["approve", "deny"])
def test_repeating_a_decision_writes_its_audit_once(client, monkeypatch, action):
    audit = _FlakyAudit(monkeypatch)
    M._APPROVAL_STORE.create(_record())
    path = f"/v1/approvals/{action}"
    for _ in range(5):
        answer = client.post(path, json={"approval": {"id": "apr_1"}}, headers=_hdr())
        assert answer.status_code == 200
    assert len(audit.records()) == 1


def test_every_decision_audit_carries_the_input_hash_of_its_approval(client, monkeypatch):
    audit = _FlakyAudit(monkeypatch)
    M._APPROVAL_STORE.create(_record())
    assert _approve(client).status_code == 200 and _resume(client).status_code == 200
    M._APPROVAL_STORE.create({**_record("apr_2"), "input_hash": "h2"})
    denied = client.post("/v1/approvals/deny", json={"approval": {"id": "apr_2"}}, headers=_hdr())
    assert denied.status_code == 200
    assert [(r["outcome"], r["input_hash"]) for r in audit.records()] == [
        ("approved", "h1"),
        ("resumed_for_domain_execution", "h1"),
        ("denied", "h2"),
    ]


def test_an_approval_from_before_the_audit_ids_gets_its_audit_at_resume(client, monkeypatch):
    """Its approve audit, if any, has no id: it is written once more, with the original time."""
    audit = _FlakyAudit(monkeypatch)
    decided = {
        **_record(),
        "status": "approved",
        "decided_by": "approver-1",
        "decided_at": "2026-12-01T08:00:00Z",
    }
    M._APPROVAL_STORE.create(decided)
    assert _resume(client).status_code == 200
    approved, _resumed = audit.records()
    assert approved["timestamp"] == "2026-12-01T08:00:00Z"
    # The step, the approval, and a digest of who decided what and when.
    assert re.fullmatch(r"approved:apr_1:[0-9a-f]{16}", approved["audit_id"])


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
