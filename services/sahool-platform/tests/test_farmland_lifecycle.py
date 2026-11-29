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


def test_route_costs_a_schedule_derived_option_and_reports_its_provenance(pumping_http):
    from datetime import UTC, datetime, timedelta

    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    start = datetime(2026, 7, 13, 6, tzinfo=UTC)
    schedule = solve_hourly_energy_aware_mpc(
        tenant_id="tenant-a",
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
    expected_energy = schedule["objectives"]["j2_total_energy_kwh"] * 2160 / 24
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
