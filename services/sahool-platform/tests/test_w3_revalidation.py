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
