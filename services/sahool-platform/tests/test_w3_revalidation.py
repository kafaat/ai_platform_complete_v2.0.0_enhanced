import json

import pytest
from test_farmland_water_cost_feasibility import pumping_http  # noqa: F401


def test_revalidate_inputs_before_rounding(pumping_http):
    client, headers = pumping_http
    url = "/api/v1/economics/feasibility"
    body = dict(
        area_ha=2, yield_t_per_ha=1, price_per_t=10, total_cost=5, include_feasibility_digest=True
    )
    response = client.post(url, json=body, headers=headers)
    assert response.status_code == 200
    digest = response.json()["feasibility_digest"]
    assert len(digest) == 64
    body["expected_feasibility_digest"] = digest
    replay = client.post(url, json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == response.json()
    body["total_cost"] = 5.00001
    stale = client.post(url, json=body, headers=headers)
    assert stale.status_code == 409
    assert stale.json()["detail"] == "feasibility_evaluation_changed"
    body["expected_feasibility_digest"] = "invalid"
    assert client.post(url, json=body, headers=headers).status_code == 422


@pytest.mark.parametrize(
    ("fragment", "location"),
    [
        ('"total_cost":1e309', ["total_cost"]),
        ('"total_cost":1e309,"costs":{"irrigation":10}', ["total_cost"]),
        ('"costs":{"irrigation":1e309}', ["costs", "irrigation"]),
        (
            '"water_cost_scenario":{"pumped_m3_per_ha":1e309}',
            ["water_cost_scenario", "pumped_m3_per_ha"],
        ),
    ],
)
def test_nonfinite_json_input_returns_serializable_validation_error(
    pumping_http, fragment, location
):
    client, headers = pumping_http
    payload = json.dumps(dict(area_ha=1, yield_t_per_ha=2, price_per_t=10))
    response = client.post(
        "/api/v1/economics/feasibility",
        content=payload[:-1] + "," + fragment + "}",
        headers={**headers, "Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    prefix = ["body", *location]
    assert any(error["loc"][: len(prefix)] == prefix for error in response.json()["detail"])


def test_a_budget_error_names_the_budgets_own_field_and_nothing_else(pumping_http):
    """The body may also be a levelling request; a budget's caller is not told about that one."""
    client, headers = pumping_http
    response = client.post(
        "/api/v1/economics/feasibility", json=dict(area_ha=1, yield_t_per_ha=2), headers=headers
    )
    assert response.status_code == 422, response.text
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "price_per_t"]]


def test_an_earthworks_quote_hides_the_survey_not_the_budgets_errors(pumping_http):
    client, headers = pumping_http
    survey = {"survey_csv": "secret-mark,1,2"}
    for body, detail in (
        (dict(area_ha=1, yield_t_per_ha=2), [["body", "price_per_t"]]),
        (
            dict(area_ha=1, yield_t_per_ha=2, price_per_t=1, earthworks_cost_scenario=survey),
            "invalid_earthworks_cost_scenario",
        ),
        (dict(area_ha="x", yield_t_per_ha=2, price_per_t=1, earthworks_cost_scenario=None), None),
    ):
        response = client.post("/api/v1/economics/feasibility", json=body, headers=headers)
        assert response.status_code == 422 and "secret-mark" not in response.text
        answer = response.json()["detail"]
        if isinstance(detail, str):
            assert answer == detail
        else:
            assert [e["loc"] for e in answer] == (detail or [["body", "area_ha"]])


def test_budget_with_discount_and_matching_total_preserves_http_result(pumping_http):
    client, headers = pumping_http
    url = "/api/v1/economics/feasibility"
    payload = dict(
        area_ha=1,
        yield_t_per_ha=2,
        price_per_t=100,
        costs={"pump": 140, "discount": -20},
        total_cost=120,
    )
    reply = client.post(url, json=payload, headers=headers)
    assert reply.status_code == 200, reply.text
    assert reply.json()["net_profit"] == 80
    assert reply.json()["cost_breakdown"] == payload["costs"]
    conflict = client.post(url, json={**payload, "total_cost": 121}, headers=headers)
    assert conflict.status_code == 422, conflict.text
    assert "input" in conflict.json()["detail"][0]
