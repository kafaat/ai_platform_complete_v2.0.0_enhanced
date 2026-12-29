from typing import Annotated

import pytest
from api.farm_economics import feasibility
from api.farm_ledger_amounts import BudgetLinesIn, finance_request_errors
from api.feasibility_models import FeasibilityRequest
from fastapi import FastAPI
from fastapi.testclient import TestClient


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


@pytest.mark.parametrize("name", ["n", "🌾" * 300])
def test_thousands_of_bad_budget_lines_are_answered_briefly(name):
    app = FastAPI()

    @app.post("/budgets")
    async def budgets(req: Annotated[BudgetLinesIn, finance_request_errors]):
        return len(req.lines)

    line = {"season_id": "s", "category": "seed", "planned_cost": name}
    answer = TestClient(app).post("/budgets", json={"lines": [line] * 2000})
    assert answer.status_code == 422 and len(answer.content) <= 64 * 1024
    assert len(answer.json()["detail"]) == 50
