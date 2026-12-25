"""The read-only reclamation API reports drift in its stored drainage owner evidence."""

from copy import deepcopy
from unittest.mock import AsyncMock, call

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("matched", "matched_at_read"),
        ("timestamp", "matched_at_read"),
        ("different_id", "changed"),
        ("changed_contents", "changed"),
        ("missing", "missing"),
        ("foreign_tenant", "unproven"),
        ("foreign_field", "unproven"),
        ("bad_digest", "unproven"),
        ("wrong_geometry", "unproven"),
        ("asserted_none_stored", "missing"),
        ("asserted_since_stored", "changed"),
        ("asserted_foreign_tenant", "unproven"),
        ("asserted_foreign_field", "unproven"),
        ("other_source", None),
        ("unauthorized_field", None),
    ],
)
def test_reclamation_http_drainage_readback(monkeypatch, kind, expected):
    from routers import p3_products as routes

    source = {
        "tenant_id": "tenant-a",
        "field_id": "pivot-a",
        "product_id": "drainage-a",
        "geometry_hash": "geometry-a",
        "drainage_need": "surface",
        "generated_at": "2026-12-01T00:00:00Z",
    }
    stored = {
        "tenant_id": "tenant-a",
        "field_id": "pivot-a",
        "product_id": "reclamation-a",
        "geometry_hash": "geometry-a",
        "blocked_actions": ["reclamation_execution"],
        "provenance": {
            "drainage_need_source": "stored_drainage_assessment",
            "drainage_assessment_product_id": source["product_id"],
            "drainage_assessment_snapshot_digest": routes._drainage_snapshot_digest(source),
        },
    }
    if kind == "timestamp":
        source["generated_at"] = "2026-12-02T00:00:00Z"
    elif kind == "different_id":
        source["product_id"] = "drainage-b"
    elif kind == "changed_contents":
        source["drainage_need"] = "combined"
    elif kind == "missing":
        source = None
    elif kind.endswith("foreign_tenant"):
        source["tenant_id"] = "tenant-b"
    elif kind.endswith("foreign_field"):
        source["field_id"] = "pivot-b"
    elif kind == "bad_digest":
        stored["provenance"]["drainage_assessment_snapshot_digest"] = "not-a-digest"
    elif kind == "wrong_geometry":
        stored["geometry_hash"] = "geometry-b"
    elif kind == "other_source":
        stored["provenance"] = {"drainage_need_source": "another"}
    if kind.startswith("asserted"):
        stored["provenance"] = {"drainage_need_source": "caller_asserted"}
    if kind == "asserted_none_stored":
        source = None
    original = deepcopy(stored)
    pool = object()
    latest = AsyncMock(side_effect=[stored, source])
    monkeypatch.setattr(routes, "_tenant", lambda: "tenant-a")
    monkeypatch.setattr(routes.main, "_pool", pool)
    monkeypatch.setattr(
        routes.main,
        "_require_field_tenant",
        AsyncMock(return_value="tenant-b" if kind == "unauthorized_field" else "tenant-a"),
    )

    def auth(token):
        if token != "synthetic-token":
            raise HTTPException(403, "bad token")

    monkeypatch.setattr(routes.main, "_require_service_token", auth)
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        response = client.get(
            "/v1/fields/pivot-a/soil/reclamation-assessment",
            headers={"X-Agent-Token": "synthetic-token"},
        )
    if kind == "unauthorized_field":
        assert response.status_code == 403
        latest.assert_not_awaited()
        return
    assert response.status_code == 200
    result = response.json()
    expected_calls = [
        call(pool, table="soil_reclamation_assessments", tenant_id="tenant-a", field_id="pivot-a")
    ]
    if kind not in {"bad_digest", "other_source"}:
        expected_calls.append(
            call(pool, table="soil_drainage_assessments", tenant_id="tenant-a", field_id="pivot-a")
        )
    if expected is not None:
        assert result["provenance"].pop("owner_source_readback") == {
            "drainage_assessment_source": expected
        }
    assert result == original
    assert stored == original
    assert latest.await_args_list == expected_calls
