from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)
HEADERS = {"X-Tenant-Id": "tenant-1"}


@pytest.fixture(autouse=True)
def mirror_runtime(monkeypatch):
    """This module certifies the storeless mirror contract, even during a database test run."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DECISION_SERVICE_SOR_ENABLED", raising=False)


def test_contract_declares_interim_non_authoritative_mirror():
    """INTERIM: decision-service is an honest, non-authoritative mirror (not yet SoR)."""
    data = client.get("/contract").json()
    assert data["service"] == "decision-service"
    assert "decision_record" in data["mirrors_tables"]
    assert "online_learning_updates" in data["mirrors_tables"]
    # It must NOT claim to be the system-of-record while the platform is the temporary SoR.
    assert data["authoritative"] is False
    assert "sahool-platform" in data["system_of_record"]
    assert data["migration_path"]  # documented path to a future real SoR


def test_write_endpoints_never_claim_real_persistence():
    """Requirement (d): the stub mirror sink must never return persisted=true."""
    cases = [
        ("/v1/decisions/record", {"decision_type": "irrigation", "decision_value": {}}),
        (
            "/v1/dispatch/decisions",
            {"recommendation_id": "r", "action_type": "irrigate", "state": "queued"},
        ),
        ("/v1/outcomes/record", {"decision_id": "d"}),
        ("/v1/recommendation-outcomes", {"recommendation_id": "r"}),
        (
            "/v1/learning/updates",
            {"model_id": "m", "source_type": "outcome_record", "source_id": "x"},
        ),
    ]
    for path, payload in cases:
        body = client.post(path, headers=HEADERS, json=payload).json()
        assert body["persisted"] is False, path
        assert body["authoritative"] is False, path
        assert body["accepted"] is True, path
        assert "mirror-only" in body["note"], path


def test_decision_outcome_and_learning_endpoints_exist():
    dec = client.post(
        "/v1/decisions/record",
        headers=HEADERS,
        json={"decision_type": "irrigation", "decision_value": {"action": "irrigate"}},
    )
    assert dec.status_code == 200
    did = dec.json()["decision_id"]
    out = client.post(
        "/v1/outcomes/record",
        headers=HEADERS,
        json={"decision_id": did, "planned": {}, "actual": {}, "metrics": {}, "success": True},
    )
    assert out.status_code == 200
    learn = client.post("/v1/learning/updates", headers=HEADERS, json={"model_id": "m1"})
    assert learn.status_code == 200
    # Traceability is still validated/echoed as a mirror check, but nothing is persisted.
    assert learn.json()["traceability_status"] == "rejected_untraceable"
    assert learn.json()["persisted"] is False


def test_learning_update_traceable_when_source_present():
    res = client.post(
        "/v1/learning/updates",
        headers=HEADERS,
        json={"model_id": "m1", "source_type": "outcome_record", "source_id": "out_1"},
    )
    assert res.status_code == 200
    assert res.json()["traceability_status"] == "traceable"


def test_dispatch_decision_mirror_endpoint():
    """INTERIM: the platform dispatch/execute route best-effort mirrors here (non-authoritative)."""
    res = client.post(
        "/v1/dispatch/decisions",
        headers=HEADERS,
        json={"recommendation_id": "rec-1", "action_type": "irrigate", "state": "queued"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["persisted"] is False  # mirror sink — the platform is the SoR
    assert body["accepted"] is True
    assert body["tenant_id"] == "tenant-1"
    assert body["recommendation_id"] == "rec-1"
    assert body["state"] == "queued"
    assert body["decision_id"].startswith("disp_")


def test_recommendation_outcome_mirror_endpoint():
    """INTERIM: the platform recommendations/outcomes route best-effort mirrors here."""
    res = client.post(
        "/v1/recommendation-outcomes",
        headers=HEADERS,
        json={"recommendation_id": "rec-9", "outcome": "actual_recorded"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["persisted"] is False
    assert body["accepted"] is True
    assert body["recommendation_id"] == "rec-9"
    assert body["outcome"] == "actual_recorded"


def test_write_endpoints_require_tenant_header():
    """Tenant scoping moved with persistence: writes without X-Tenant-Id are rejected."""
    for path, payload in [
        ("/v1/decisions/record", {"decision_type": "irrigation"}),
        ("/v1/dispatch/decisions", {"recommendation_id": "r", "action_type": "irrigate"}),
        ("/v1/outcomes/record", {"decision_id": "d"}),
        ("/v1/recommendation-outcomes", {"recommendation_id": "r"}),
        ("/v1/learning/updates", {"model_id": "m"}),
    ]:
        res = client.post(path, json=payload)
        assert res.status_code == 401, path


def test_p4_6_read_side_decision_list_endpoint():
    """P4.6: the platform decision-records read route now delegates here."""
    res = client.get("/v1/decisions", headers=HEADERS, params={"field_id": "fld-1", "limit": 25})
    assert res.status_code == 200
    body = res.json()
    assert body["tenant_id"] == "tenant-1"
    assert body["field_id"] == "fld-1"
    assert body["limit"] == 25
    assert body["decisions"] == []
    assert body["count"] == 0


def test_p4_6_read_side_field_lineage_endpoint():
    """P4.6: the platform field-lineage read route now delegates here."""
    res = client.get("/v1/fields/fld-9/lineage", headers=HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["field_id"] == "fld-9"
    assert body["decisions"] == []
    assert body["orphan_outcomes"] == []
    assert body["count"] == 0


def test_p4_6_read_side_reconciled_outcomes_endpoint():
    """P4.6: reconciled-outcome semantics (learning dashboard) belong to the owner service."""
    res = client.get(
        "/v1/outcomes/reconciled", headers=HEADERS, params={"field_id": "fld-1", "season_id": "s1"}
    )
    assert res.status_code == 200
    body = res.json()
    assert body["tenant_id"] == "tenant-1"
    recon = body["outcome_reconciliation"]
    assert recon["enabled"] is True
    assert recon["success_rate"] is None
    assert recon["by_source"] == {}


def test_read_endpoints_require_tenant_header():
    """Read scoping is tenant-bound too: reads without X-Tenant-Id are rejected."""
    for path in (
        "/v1/decisions",
        "/v1/fields/fld-1/lineage",
        "/v1/outcomes/reconciled",
        "/v1/dispatch/decisions",
    ):
        res = client.get(path)
        assert res.status_code == 401, path


def test_dispatch_read_in_mirror_mode_is_unavailable_not_an_empty_history():
    response = client.get("/v1/dispatch/decisions", headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "dispatch_read_not_authoritative"
    assert "decisions" not in response.json()


def test_dispatch_read_returns_the_owner_result_in_sor_mode(monkeypatch):
    import main

    calls = []

    async def read(**kwargs):
        calls.append(kwargs)
        return {"decisions": [{"decision_id": "disp-saved", "state": "queued"}], "count": 1}

    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setattr(main, "list_dispatch_decisions", read)
    response = client.get(
        "/v1/dispatch/decisions", headers=HEADERS, params={"field_id": "fld-1", "limit": 17}
    )
    assert response.status_code == 200
    assert response.json()["decisions"][0]["decision_id"] == "disp-saved"
    assert response.json()["authoritative"] is True
    assert response.json()["read_only"] is True
    assert calls == [{"tenant_id": "tenant-1", "field_id": "fld-1", "limit": 17}]


@pytest.mark.parametrize("limit", [0, 201])
def test_dispatch_read_rejects_out_of_contract_limits(limit):
    response = client.get("/v1/dispatch/decisions", headers=HEADERS, params={"limit": limit})
    assert response.status_code == 422


def test_dispatch_store_binds_tenant_and_reads_the_persisted_table(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    import persistence

    calls = []

    class Connection:
        @asynccontextmanager
        async def transaction(self, **kwargs):
            assert kwargs == {"readonly": True}
            calls.append("begin")
            yield
            calls.append("end")

        async def execute(self, query, tenant):
            assert "set_config('app.current_tenant', $1, true)" in query
            assert tenant == "tenant-1"
            calls.append("tenant")

        async def fetch(self, query, *args):
            assert calls == ["begin", "tenant"]
            assert "FROM dispatch_decisions" in query
            assert "tenant_id = $1::uuid" in query
            assert "field_id = $2" in query
            assert "ORDER BY created_at DESC, decision_id DESC" in query
            assert args == ("tenant-1", "fld-1", 200)
            return [{"decision_id": "disp-saved", "command": '{"operation":"scout"}'}]

        async def close(self):
            calls.append("closed")

    async def connect():
        return Connection()

    monkeypatch.setattr(persistence, "_connect", connect)
    result = asyncio.run(
        persistence.list_dispatch_decisions(tenant_id="tenant-1", field_id="fld-1", limit=999)
    )
    assert result == {
        "decisions": [{"decision_id": "disp-saved", "command": {"operation": "scout"}}],
        "count": 1,
    }
    assert calls == ["begin", "tenant", "end", "closed"]


def test_dispatch_store_failure_is_not_reported_as_empty(monkeypatch):
    import asyncio

    import persistence

    async def unavailable():
        raise ConnectionError("synthetic unavailable store")

    monkeypatch.setattr(persistence, "_connect", unavailable)
    with pytest.raises(ConnectionError):
        asyncio.run(
            persistence.list_dispatch_decisions(tenant_id="tenant-1", field_id=None, limit=50)
        )
