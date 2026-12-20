from test_farmland_lifecycle import comparison
from test_farmland_water_cost_feasibility import pumping_http
from test_w3_project_cashflows import project


def test_project_auth(pumping_http):
    client, headers = pumping_http
    req = {
        "area_ha": 1,
        "yield_t_per_ha": 1,
        "price_per_t": 10,
        "lifecycle_scenario": {**comparison(), "project_cashflows": project()},
    }
    url = "/api/v1/economics/feasibility"
    reply = client.post(url, json=req, headers=headers)
    assert reply.status_code == 200, reply.text
    lifecycle = reply.json()["lifecycle_scenario"]
    assert lifecycle["project_cashflows"]["options"][0]["npv"] == 170
    req["expected_lifecycle_digest"] = lifecycle["evaluation_digest"]
    req["lifecycle_scenario"]["project_cashflows"]["years_by_source"]["grid"][0][
        "crop_input_cost"
    ] = 120
    assert client.post(url, json=req, headers=headers).status_code == 409
