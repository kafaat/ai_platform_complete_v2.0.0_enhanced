import pytest
from api.farm_economics import break_even_price, feasibility
from api.feasibility_models import FeasibilityRequest
from pydantic import ValidationError
from test_farmland_lifecycle import comparison, model


@pytest.mark.parametrize(
    "values",
    [
        (-2, -3, 10),
        (1, 1, -1),
        (float("nan"), 1, 1),
        (1e300, 1e300, 1),
        (1e-300, 1, 1e300),
    ],
)
def test_invalid_break_even(values):
    assert break_even_price(*values)["supported"] is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"total_cost": -1},
        {"costs": {"pump": -1}},
        {"total_cost": float("inf")},
        {"costs": {"a": 1e308, "b": 1e308}},
        {"costs": {"a": 1}, "total_cost": 2},
    ],
)
def test_bad_budget(kwargs):
    assert feasibility(1, 1, 1, **kwargs)["supported"] is False
    with pytest.raises(ValidationError):
        FeasibilityRequest(area_ha=1, yield_t_per_ha=1, price_per_t=1, **kwargs)


def test_normal_budget():
    assert feasibility(1, 2, 10, total_cost=0)["net_profit"] == 20
    assert feasibility(1, 2, 10)["complete"] is False
    assert break_even_price(2, 5, 100)["break_even_price_per_t"] == 10


@pytest.mark.parametrize(
    "key,value",
    [
        ("discount_rate", 0.1),
        ("horizon_years", 3),
        ("currency", "USD"),
        ("baseline", "solar"),
    ],
)
def test_evaluation_identity(key, value):
    data = comparison()
    original = model(data).evaluate()
    changed = model({**data, key: value}).evaluate()
    assert original["evaluation_digest"] == model(data).evaluate()["evaluation_digest"]
    assert original["evaluation_digest"] != changed["evaluation_digest"]
    assert (
        original["options"][0]["traceability_digest"]
        == changed["options"][0]["traceability_digest"]
    )


def test_overflow():
    assert feasibility(1e300, 1e300, 1)["supported"] is False
    assert feasibility(1, 1e-300, 1, total_cost=1e300)["supported"] is False
