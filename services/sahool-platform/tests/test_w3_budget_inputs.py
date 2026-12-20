import pytest
from api.farm_economics import feasibility
from api.feasibility_models import FeasibilityRequest


@pytest.mark.parametrize(
    "extra",
    [
        {"total_cost": -5},
        {"costs": {"fuel": -1}},
        {"costs": {"fuel": 1}, "total_cost": 2},
        {"costs": {"a": 1e308, "b": 1e308}},
        {"price_per_t": float("inf")},
        {"area_ha": 1e308, "price_per_t": 100},
    ],
)
def test_invalid_budget_is_not_profit(extra):
    values = dict(area_ha=1, yield_t_per_ha=1, price_per_t=10) | extra
    with pytest.raises(ValueError):
        FeasibilityRequest(**values)
    assert feasibility(**values)["supported"] is False
