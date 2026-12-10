"""Actual HTTP/auth/tenant/serialization boundary; only persistence is substituted."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit
HERE = Path(__file__).resolve().parent
TENANT = "aaaaaaaa-0000-4000-8000-00000000000a"
OTHER_TENANT = "bbbbbbbb-0000-4000-8000-00000000000b"
TOKEN = "local-certification-test-token"
URL = "/v1/soil/production-certifications"


@pytest.fixture
def certification_client(monkeypatch):
    # Service-local `main` and `routers` names are also used by other services.
    # Restore this process's module namespace after exercising the real soil app.
    def owned(name):
        return name == "main" or name == "routers" or name.startswith("routers.")

    previous = {name: module for name, module in sys.modules.items() if owned(name)}
    for name in previous:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(HERE))
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("NATS_URL", "")
    saved = []
    try:
        spec = importlib.util.spec_from_file_location("main", HERE / "main.py")
        main = importlib.util.module_from_spec(spec)
        sys.modules["main"] = main
        spec.loader.exec_module(main)
        import p4_store

        async def save(pool, **kwargs):
            saved.append(kwargs)
            return kwargs["payload"]

        monkeypatch.setattr(p4_store, "save", save)
        # No lifespan is started: these tests do not connect to external services.
        client = TestClient(main.app, headers={"X-Agent-Token": TOKEN, "X-Tenant-Id": TENANT})
        yield client, saved
        client.close()
    finally:
        for name in list(sys.modules):
            if owned(name):
                del sys.modules[name]
        sys.modules.update(previous)


def _payload(reviewers):
    return {
        "tenant_id": TENANT,
        "release_ref": "test-release",
        "environment": "test",
        "migrations_applied_through": "v165",
        "rls_passed": True,
        "concurrency_passed": True,
        "e2e_passed": True,
        "lineage_passed": True,
        "performance_passed": True,
        "calibration_passed": True,
        "certified_by": reviewers,
        "certified": True,
    }


@pytest.mark.parametrize("reviewers", [["same", "same"], ["", ""], ["a", " b ", "a"]])
def test_route_persists_failed_evaluation_for_invalid_reviewers(certification_client, reviewers):
    client, saved = certification_client
    response = client.post(URL, json=_payload(reviewers))
    assert response.status_code == 201, response.text
    assert response.json()["certified"] is False
    assert response.json()["blockers"]
    assert len(saved) == 1
    assert saved[0]["tenant_id"] == TENANT
    assert saved[0]["extra"]["certified"] is False
    assert saved[0]["payload"]["certified"] is False


def test_route_preserves_valid_service_attested_certification(certification_client):
    client, saved = certification_client
    response = client.post(URL, json=_payload(["a", "b"]))
    assert response.status_code == 201, response.text
    assert response.json()["certified"] is True
    assert response.json()["blockers"] == []
    assert saved[0]["extra"]["certified"] is True


@pytest.mark.parametrize(
    ("headers", "status"),
    [({"X-Agent-Token": "wrong-token"}, 401), ({"X-Tenant-Id": OTHER_TENANT}, 403)],
)
def test_route_still_requires_service_auth_and_matching_tenant(
    certification_client, headers, status
):
    client, saved = certification_client
    response = client.post(URL, json=_payload(["a", "b"]), headers=headers)
    assert response.status_code == status, response.text
    assert saved == []
