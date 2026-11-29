import pytest
from api.feasibility_models import FeasibilityRequest
from test_farmland_water_cost_feasibility import pumping_http  # noqa: F401


def comparison():
    options = []
    for kind, capital, price in [("grid", 100, 2), ("diesel", 200, 3), ("solar", 400, 0)]:
        options.append(
            dict(
                source=kind,
                annual_delivered_m3=1000,
                annual_energy_kwh=100,
                boq=[
                    dict(
                        item="equipment",
                        unit="set",
                        quantity=1,
                        unit_price=capital,
                        service_life_years=10,
                    )
                ],
                annual_maintenance=10,
                energy_price_per_kwh=price,
                source_ref="synthetic quote",
            )
        )
    return dict(currency="YER", horizon_years=2, discount_rate=0, baseline="grid", options=options)


def model(data):
    return FeasibilityRequest(
        area_ha=1, yield_t_per_ha=1, price_per_t=1, lifecycle_scenario=data
    ).lifecycle_scenario


def test_common_service_boq_cashflows_and_incremental_roi():
    report = model(comparison()).evaluate()
    grid, diesel, solar = report["options"]
    assert grid["discounted_cost"] == 520
    assert diesel["discounted_cost"] == 820
    assert solar["discounted_cost"] == 420
    assert solar["incremental_roi_pct"] == pytest.approx(100 / 300 * 100)
    assert grid["incremental_roi_pct"] is None
    assert report["currency"] == "YER"


def test_different_delivery_withholds_comparison():
    data = comparison()
    data["options"][2]["annual_delivered_m3"] = 500
    assert model(data).evaluate()["options"][2]["incremental_roi_pct"] is None


def test_replacements_and_discounting():
    data = comparison()
    data.update(discount_rate=0.1)
    data["options"][0]["boq"][0]["service_life_years"] = 1
    report = model(data).evaluate()["options"][0]
    assert report["replacement_total"] == 100
    assert report["discounted_cost"] == pytest.approx(100 + (210 + 100) / 1.1 + 210 / (1.1**2))


def test_all_three_sources_required():
    data = comparison()
    data["options"][2]["source"] = "grid"
    with pytest.raises(ValueError, match="three"):
        model(data)


def test_authenticated_lifecycle_scenario_uses_existing_route(pumping_http):
    client, headers = pumping_http
    payload = {
        "area_ha": 50,
        "yield_t_per_ha": 1,
        "price_per_t": 10,
        "lifecycle_scenario": comparison(),
    }
    endpoint = "/api/v1/economics/feasibility"
    assert client.post(endpoint, json=payload).status_code == 401
    response = client.post(endpoint, json=payload, headers=headers)
    assert response.status_code == 200
    assert response.json()["lifecycle_scenario"]["options"][2]["discounted_cost"] == 420


def _solved_schedule(tenant_id="tenant-a"):
    """A schedule from the real hourly MPC solver (inputs as in its own unit tests)."""
    from datetime import UTC, datetime, timedelta

    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    start = datetime(2026, 7, 13, 6, tzinfo=UTC)
    schedule = solve_hourly_energy_aware_mpc(
        tenant_id=tenant_id,
        field_id="field-1",
        season_id="season-1",
        canonical_water_state={
            "operational_eligible": True,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "depletion_mm": 70.0,
            **{
                f"{name}_digest": char * 64
                for name, char in zip(
                    ("water_state", "weather_snapshot", "soil_profile", "season_state"),
                    "abcd",
                    strict=True,
                )
            },
        },
        irrigation_capability={
            "status": "verified",
            "maximum_flow_lps": 50.0,
            "maximum_daily_depth_mm": 15.0,
            "maximum_safe_depth_mm_event": 10.0,
            "specific_energy_kwh_m3": 0.3,
            "irrigation_capability_digest": "e" * 64,
        },
        commissioning_gate={
            "status": "executable",
            "execution_allowed": True,
            "executability_digest": "f" * 64,
        },
        hourly_forecast=[
            {
                "hour": (start + timedelta(hours=i)).isoformat(),
                "etc_mm": 0.2,
                "effective_rain_mm": 0.0,
                "maximum_available_power_kw": 100.0,
                "maximum_starting_kva": 100.0,
                "energy_cost_per_kwh": 0.2,
                "renewable_fraction": 0.5,
            }
            for i in range(24)
        ],
        area_ha=50.0,
    ).to_dict()
    assert schedule["scheduled_volume_m3"] > 0
    return schedule


def test_route_costs_a_schedule_derived_option_and_reports_its_provenance(pumping_http):
    schedule = _solved_schedule()
    scenario = comparison()
    grid = scenario["options"][0]
    del grid["annual_delivered_m3"], grid["annual_energy_kwh"]
    grid["derived_from"] = {
        "method": "representative_period_scaling.v1",
        "periods": [
            {
                "source_kind": "hourly_energy_aware_mpc",
                "source_digest": schedule["schedule_digest"],
                "source_ref": "summer week",
                "represented_hours_per_year": 2160,
                "result": schedule,
            }
        ],
    }
    client, headers = pumping_http
    payload = {
        "area_ha": 50,
        "yield_t_per_ha": 1,
        "price_per_t": 10,
        "lifecycle_scenario": scenario,
    }
    response = client.post("/api/v1/economics/feasibility", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    row = response.json()["lifecycle_scenario"]["options"][0]
    # Storage-corrected net demand: 24 h × 0.2 mm/h = 4.8 mm over 50 ha at 0.3 kWh/m³.
    expected_energy = 4.8 * 500 * 0.3 * 2160 / 24
    assert row["assumptions"]["annual_energy_kwh"] == pytest.approx(expected_energy)
    assert row["quantity_provenance"]["annual_energy_kwh"]["basis"] == "derived"
    assert row["quantity_provenance"]["annual_energy_kwh"]["source_digests"] == [
        schedule["schedule_digest"]
    ]
    assert len(row["traceability_digest"]) == 64
    categories = client.get("/api/v1/economics/cost-categories").json()
    assert categories["supports_simulation_derived_quantities"] is True
    assert categories["supports_quantity_item_boq"] is True

    grid["annual_energy_kwh"] = 100
    conflict = client.post("/api/v1/economics/feasibility", json=payload, headers=headers)
    assert conflict.status_code == 422
    assert "conflicts with derived_from" in conflict.text


def test_route_refuses_an_inline_schedule_of_another_tenant(pumping_http):
    """The caller is tenant-a; a schedule naming another tenant cannot size its cost."""
    schedule = _solved_schedule(tenant_id="someone-else")
    scenario = comparison()
    grid = scenario["options"][0]
    del grid["annual_delivered_m3"], grid["annual_energy_kwh"]
    grid["derived_from"] = {
        "method": "representative_period_scaling.v1",
        "periods": [
            {
                "source_kind": "hourly_energy_aware_mpc",
                "source_digest": schedule["schedule_digest"],
                "source_ref": "summer week",
                "represented_hours_per_year": 2160,
                "result": schedule,
            }
        ],
    }
    client, headers = pumping_http
    payload = {"area_ha": 50, "yield_t_per_ha": 1, "price_per_t": 10}
    payload["lifecycle_scenario"] = scenario
    response = client.post("/api/v1/economics/feasibility", json=payload, headers=headers)
    assert response.status_code == 422, response.text
    assert "belongs to another tenant" in response.text


def test_route_answers_an_unhashable_inline_subject_with_422(pumping_http):
    """field_id as an object used to escape the validator as TypeError (HTTP 500)."""
    schedule = _solved_schedule()
    schedule["field_id"] = {"x": 1}
    scenario = comparison()
    grid = scenario["options"][0]
    del grid["annual_delivered_m3"], grid["annual_energy_kwh"]
    grid["derived_from"] = {
        "method": "representative_period_scaling.v1",
        "periods": [
            {
                "source_kind": "hourly_energy_aware_mpc",
                "source_digest": schedule["schedule_digest"],
                "source_ref": "summer week",
                "represented_hours_per_year": 2160,
                "result": schedule,
            }
        ],
    }
    client, headers = pumping_http
    payload = {"area_ha": 50, "yield_t_per_ha": 1, "price_per_t": 10}
    payload["lifecycle_scenario"] = scenario
    response = client.post("/api/v1/economics/feasibility", json=payload, headers=headers)
    assert response.status_code == 422, response.text
    assert "field_id: text or null" in response.text


UUID_TENANT = "aaaaaaaa-0000-4000-8000-0000000fea5a"


@pytest.fixture
def uuid_tenant_http(monkeypatch):
    """The same authenticated client as ``pumping_http`` for a UUID tenant (RLS shape)."""
    from secrets import token_urlsafe

    from api import main
    from core.canonical_schemas import UserRole, UserSchema
    from core.jwt_denylist import InMemoryDenylist
    from fastapi.testclient import TestClient

    key = token_urlsafe(48)
    monkeypatch.setattr(main, "JWT_SECRET", key)
    monkeypatch.setattr(main, "JWT_VERIFY_KEY", key)
    monkeypatch.setattr(main, "JWT_VERIFY_ALGORITHM", main.JWT_ALGORITHM)
    monkeypatch.setattr(main, "_DENYLIST", InMemoryDenylist())
    user = UserSchema(
        user_id="feasibility-reader", tenant_id=UUID_TENANT, role=UserRole.MANAGER, name_ar="مدير"
    )
    client = TestClient(main.app)
    try:
        yield client, {"Authorization": f"Bearer {main.create_token(user)}"}, main
    finally:
        client.close()


class _FakeConn:
    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.calls = rows or [], error, []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if self.error:
            raise self.error
        return self.rows


def _fake_tenant_connection(monkeypatch, main, conn, opened):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def tenant_connection(user):
        opened.append(str(user.tenant_id))
        yield conn

    monkeypatch.setattr(main, "tenant_connection", tenant_connection)


def _stored_reference_payload(digest):
    scenario = comparison()
    grid = scenario["options"][0]
    del grid["annual_delivered_m3"], grid["annual_energy_kwh"]
    grid["derived_from"] = {
        "method": "representative_period_scaling.v1",
        "periods": [
            {
                "source_kind": "hourly_energy_aware_mpc",
                "source_digest": digest,
                "source_ref": "stored summer schedule",
                "represented_hours_per_year": 2160,
            }
        ],
    }
    return {"area_ha": 50, "yield_t_per_ha": 1, "price_per_t": 10, "lifecycle_scenario": scenario}


def test_route_reads_a_referenced_schedule_from_the_tenants_store(uuid_tenant_http, monkeypatch):
    import json

    client, headers, main = uuid_tenant_http
    schedule = _solved_schedule(UUID_TENANT)
    digest = schedule["schedule_digest"]
    conn = _FakeConn(rows=[{"schedule_digest": digest, "payload": json.dumps(schedule)}])
    opened = []
    _fake_tenant_connection(monkeypatch, main, conn, opened)
    response = client.post(
        "/api/v1/economics/feasibility", json=_stored_reference_payload(digest), headers=headers
    )
    assert response.status_code == 200, response.text
    assert opened == [UUID_TENANT]
    sql, args = conn.calls[0]
    assert "hourly_irrigation_mpc_schedules" in sql and "tenant_id = $1::uuid" in sql
    assert args == (UUID_TENANT, [digest])
    row = response.json()["lifecycle_scenario"]["options"][0]
    period = row["quantity_provenance"]["derivation"]["periods"][0]
    assert period["source_custody"] == "stored_tenant_record"
    assert row["assumptions"]["annual_energy_kwh"] == pytest.approx(4.8 * 500 * 0.3 * 2160 / 24)


def test_route_refuses_a_digest_the_tenant_has_not_stored(uuid_tenant_http, monkeypatch):
    client, headers, main = uuid_tenant_http
    _fake_tenant_connection(monkeypatch, main, _FakeConn(rows=[]), [])
    response = client.post(
        "/api/v1/economics/feasibility", json=_stored_reference_payload("7" * 64), headers=headers
    )
    assert response.status_code == 422
    assert "no stored schedule" in response.text


def test_route_reports_an_unavailable_store_as_503(uuid_tenant_http, monkeypatch):
    client, headers, main = uuid_tenant_http
    _fake_tenant_connection(monkeypatch, main, _FakeConn(error=OSError("down")), [])
    response = client.post(
        "/api/v1/economics/feasibility", json=_stored_reference_payload("7" * 64), headers=headers
    )
    assert response.status_code == 503


def test_inline_and_manual_scenarios_never_open_a_connection(uuid_tenant_http, monkeypatch):
    client, headers, main = uuid_tenant_http
    opened = []
    _fake_tenant_connection(monkeypatch, main, _FakeConn(), opened)
    payload = {"area_ha": 50, "yield_t_per_ha": 1, "price_per_t": 10}
    payload["lifecycle_scenario"] = comparison()
    assert (
        client.post("/api/v1/economics/feasibility", json=payload, headers=headers).status_code
        == 200
    )
    assert opened == []


def test_stored_reference_needs_a_uuid_tenant(pumping_http):
    client, headers = pumping_http
    response = client.post(
        "/api/v1/economics/feasibility", json=_stored_reference_payload("7" * 64), headers=headers
    )
    assert response.status_code == 422
    assert "UUID tenant" in response.text


def test_booster_plan_cannot_be_referenced_by_digest_alone():
    payload = _stored_reference_payload("7" * 64)
    period = payload["lifecycle_scenario"]["options"][0]["derived_from"]["periods"][0]
    period["source_kind"] = "reservoir_booster_hourly_plan"
    with pytest.raises(ValueError, match="only MPC schedules are stored"):
        model(payload["lifecycle_scenario"])
