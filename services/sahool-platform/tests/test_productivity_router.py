import pytest
from api.main import app, get_current_user
from core.canonical_schemas import UserRole, UserSchema
from fastapi.testclient import TestClient


def _user(role=UserRole.MANAGER, tenant_id="00000000-0000-0000-0000-000000000001"):
    return UserSchema(
        user_id="u1",
        tenant_id=tenant_id,
        role=role,
        name_ar="مدير",
    )


def test_productivity_endpoints_are_exposed_and_grounded():
    app.dependency_overrides[get_current_user] = _user
    client = TestClient(app)
    try:
        r = client.post(
            "/api/v1/fields/field-a/productivity-zones",
            json={"field_id": "field-a", "observations": []},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["zones"] == []
        assert body["data_sufficiency"] == "limited"
        assert body["source_policy"] == "caller_supplied_observations_only"

        r = client.post(
            "/api/v1/fields/field-a/zone-sampling-plan",
            json={
                "field_id": "field-a",
                "observations": [
                    {"id": "low", "area_ha": 2, "ndvi_mean": 0.25, "lat": 15.0, "lng": 44.0},
                    {"id": "no-gps", "area_ha": 1, "ndvi_mean": 0.75},
                ],
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 3
        assert body["unplaceable_observation_ids"] == ["no-gps"]
        assert body["source_policy"] == "no_fake_coordinates"

        r = client.post(
            "/api/v1/fields/field-a/daily-ai-brief",
            json={"signals": {"ndvi_drop_pct": 12, "wind_speed_kmh": 28}, "tasks": []},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["field_id"] == "field-a"
        assert body["tenant_id"].endswith("0001")
        assert body["is_grounded"] is True
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("role", [UserRole.MANAGER, UserRole.VIEWER])
def test_daily_brief_http_forwards_supplied_sources_to_current_owner(role):
    # These are caller observations, not evidence that a worker ingested them.
    signals = {
        "ndvi_drop_pct": 14,
        "wind_speed_kmh": 28,
        "lab_recommendation_gate": "needs_review",
    }
    tasks = [{"status": "pending", "overdue": True}]
    user = _user(role=role)
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        response = TestClient(app).post(
            "/api/v1/fields/field-a/daily-ai-brief",
            json={"field_id": "ignored-body-field", "signals": signals, "tasks": tasks},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["input_source"] == "caller_supplied_signals_and_tasks"
        assert body["source_count"] == 3
        assert body["field_id"] == "field-a"
        assert body["tenant_id"] == str(user.tenant_id)
        assert {(item["action_id"], item["source"]) for item in body["actions"]} == {
            ("inspect-ndvi-drop", "satellite"),
            ("spray-window-blocked", "weather"),
            ("lab-review-needed", "lab"),
            ("overdue-tasks", "workflow"),
        }
        assert {item["field_id"] for item in body["actions"]} == {"field-a"}
    finally:
        app.dependency_overrides.clear()


def test_daily_brief_http_empty_input_and_tenant_context_do_not_reuse_prior_result():
    tenant_id = "00000000-0000-0000-0000-000000000001"
    app.dependency_overrides[get_current_user] = lambda: _user(tenant_id=tenant_id)
    client = TestClient(app)
    try:
        previous = client.post(
            "/api/v1/fields/field-a/daily-ai-brief",
            json={"signals": {"ndvi_drop_pct": 15}},
        )
        assert previous.status_code == 200
        assert previous.json()["actions"][0]["action_id"] == "inspect-ndvi-drop"
        tenant_id = "00000000-0000-0000-0000-000000000002"
        response = client.post("/api/v1/fields/field-a/daily-ai-brief", json={})
        assert response.status_code == 200
        body = response.json()
        assert body["tenant_id"] == tenant_id
        assert body["source_count"] == 0
        assert body["is_grounded"] is False
        assert [item["action_id"] for item in body["actions"]] == ["no-critical-action"]
        assert "prescription" not in body and "execution_id" not in body
    finally:
        app.dependency_overrides.clear()


def test_daily_brief_http_requires_authenticated_user():
    # No dependency replacement: exercise the mounted route's auth boundary.
    response = TestClient(app).post("/api/v1/fields/field-a/daily-ai-brief", json={})
    assert response.status_code in {401, 403}
