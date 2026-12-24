"""تحقّق V58.2a — مخازن الموافقة/التدقيق القابلة للاستبدال + استئناف الموافقة.

- ``InMemory*Store`` سلوك صحيح (create/get/list_pending/append/recent).
- ``build_*_store`` الافتراضيّ = memory؛ ``redis`` بلا اتّصال ⇒ سقوط آمن للذاكرة.
- ``RedisApprovalStore`` يعمل مع عميل مزيّف (يثبت مسار الاستمرار).
- نقطة ``/v1/approvals/resume``: تقرأ الموافقة المخزَّنة، تتطلّب حالة approved، وتُعيد
  مغلّف تنفيذ (لا تنفّذ داخل الـruntime) — مجهول/غير-موافَق ⇒ fail-closed.

منطق صرف عدا نقطة الـHTTP (importorskip) — وظيفة Unit Tests.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import agent_stores as S  # noqa: E402
from tests_v9.advisor_receipt_support import owner_verifies, with_receipt  # noqa: E402

# SEC-3: /v1/approvals/* now require the trusted internal service token
# (X-Agent-Token == SAHOOL_AGENT_TOKEN). The resume-endpoint tests provision the
# secret and send the header — the correct new contract, assertions unchanged.
_AGENT_TOKEN = "test-agent-token-sec3"
_AUTH_HEADERS = {
    "X-Tenant-Id": "tenant-1",
    "X-User-Id": "user-1",
    "X-User-Role": "expert",
}  # SEC-3/3.1: approvals require gateway tenant + user


def test_in_memory_approval_store_roundtrip():
    st = S.InMemoryApprovalStore()
    st.create({"id": "a1", "status": "pending_approval", "tool": "send_recommendation"})
    st.create({"id": "a2", "status": "approved", "tool": "create_prescription_map"})
    assert st.get("a1")["tool"] == "send_recommendation"
    assert st.get("missing") is None
    pending = st.list_pending()
    assert [p["id"] for p in pending] == ["a1"]  # only pending listed


def test_in_memory_audit_store_is_append_only_recent():
    st = S.InMemoryAuditStore()
    for i in range(5):
        st.append({"seq": i})
    assert [r["seq"] for r in st.recent(3)] == [2, 3, 4]


def test_build_defaults_to_memory(monkeypatch):
    monkeypatch.delenv("SAHOOL_AGENT_STORE_BACKEND", raising=False)
    assert isinstance(S.build_approval_store(), S.InMemoryApprovalStore)
    assert isinstance(S.build_audit_store(), S.InMemoryAuditStore)
    assert S.store_backend_name() == "memory"


def test_redis_backend_fails_safe_to_memory(monkeypatch):
    # redis requested but unreachable URL ⇒ never raise, fall back to memory.
    monkeypatch.setenv("SAHOOL_AGENT_STORE_BACKEND", "redis")
    monkeypatch.setenv("SAHOOL_AGENT_REDIS_URL", "redis://127.0.0.1:6390/0")
    assert isinstance(S.build_approval_store(), S.InMemoryApprovalStore)
    assert S.store_backend_name() == "memory"


def test_redis_approval_store_with_fake_client():
    # The decision is a WATCH/MULTI/EXEC transition now; the double implements those semantics.
    from tests_v9.redis_txn_double import RedisTxnDouble

    st = S.RedisApprovalStore(RedisTxnDouble())
    pending = {"id": "a1", "status": "pending_approval", "tool": "x", "tenant_id": "t1"}
    st.create(pending)
    assert st.get("a1")["tool"] == "x"
    assert [p["id"] for p in st.list_pending()] == ["a1"]
    decided = dict(pending, status="approved")
    assert st.transition("a1", "t1", "pending_approval", decided)  # decided ⇒ leaves pending set
    assert st.list_pending() == []


# ── /v1/approvals/resume endpoint (fastapi-guarded) ────────────────────────────
def test_resume_endpoint_reads_stored_approved_and_hands_off(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from services.ai_agronomist import main as M

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", _AGENT_TOKEN)
    client = TestClient(M.app)
    approval_obj = {
        "id": "req-xyz",
        "status": "pending",
        "tool": "create_prescription_map",
        # المستأجِرُ هنا هو المُصادَقُ عليه في `_AUTH_HEADERS`: بعد D01 يُقرَأ السجلُّ
        # بـ(المستأجِر، الهويّة)، فسجلٌّ بمستأجِرٍ آخرَ لا يُرى من هذه الترويسة.
        "tenant_id": _AUTH_HEADERS["X-Tenant-Id"],
        "params": {"field_id": "f1"},
        "input_hash": "h1",
    }
    # D01 (2026-09-22): القرارُ صار يقرأ سجلّاً خادميّاً قائماً بـ(المستأجِر، الهويّة)؛
    # فالجسمُ وحدَه لا يُنشئ سجلّاً. التهيئةُ هي ما تغيّر — لا التأكيدات أدناه.
    # Create-once store: a fresh one per test, so the fixed id cannot collide across tests.
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.InMemoryApprovalStore())
    M._APPROVAL_STORE.create(with_receipt(approval_obj))
    owner_verifies(monkeypatch)
    # approve first (stores the approved record) ...
    ok = client.post(
        "/v1/approvals/approve",
        json={"approval": approval_obj, "approver": "u1"},
        headers=_AUTH_HEADERS,
    )
    assert ok.status_code == 200
    # ... then resume by id.
    r = client.post("/v1/approvals/resume", json={"approval_id": "req-xyz"}, headers=_AUTH_HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "resumed"
    assert body["resume"]["executes_in_chat_runtime"] is False
    assert body["resume"]["requires_domain_service"] is True


def test_resume_endpoint_fails_closed_on_unknown_id(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from services.ai_agronomist import main as M

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", _AGENT_TOKEN)
    r = TestClient(M.app).post(
        "/v1/approvals/resume", json={"approval_id": "nope-404"}, headers=_AUTH_HEADERS
    )
    assert r.status_code == 404
