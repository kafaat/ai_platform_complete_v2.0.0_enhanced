"""Optional, caller-declared project scenarios in the lifecycle quote currency."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.farmland.lifecycle_finance import (
    _COST_CONTEXT,
    _costs,
    _decimal,
    _flow_irr,
    _present_value,
    _sensitivity,
    _sustained_payback,
)

Amount = Annotated[float, Field(ge=0, le=1e15)]
Source = Literal["grid", "diesel", "solar"]


class ProjectYear(BaseModel):
    """Incremental agricultural items only; pumping and replacements come from the quote."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    year: int = Field(ge=1, le=100)
    crop_sales_revenue: Amount
    crop_input_cost: Amount
    water_tariff_per_delivered_m3_excluding_pumping: Amount
    other_operating_cost: Amount


class ProjectCashflows(BaseModel):
    """Year-zero investment and end-of-year receipts, before tax and financing."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    source_ref: str = Field(min_length=1, max_length=500, pattern=r"\S")
    initial_cost_excluding_boq: Amount
    years_by_source: dict[Source, Annotated[list[ProjectYear], Field(min_length=1, max_length=100)]]

    def check_scope(self, currency: str, horizon: int) -> None:
        if self.currency != currency:
            raise ValueError("project cashflows must use the lifecycle currency")
        if set(self.years_by_source) != {"grid", "diesel", "solar"}:
            raise ValueError("explicit project cashflows required for each source")
        for years in self.years_by_source.values():
            if [entry.year for entry in years] != list(range(1, horizon + 1)):
                raise ValueError("provide each project year once, in chronological order")

    def evaluate(self, report: dict) -> dict:
        horizon = report["horizon_years"]
        self.check_scope(report["currency"], horizon)
        results = []
        with localcontext(_COST_CONTEXT):
            rate = _decimal(report["discount_rate"])
            for option in report["options"]:
                results.append(self._evaluate_option(option, rate, horizon))
        return {
            "basis": "declared_pre_tax_unlevered_end_of_year_no_salvage",
            "booked": False,
            "inputs": self.model_dump(),
            "sensitivity_basis": "one_driver_at_a_time_fixed_quantities",
            "combined_sensitivity_basis": {
                "fraction": 0.1,
                "adverse_decrease": ["crop_price"],
                "adverse_increase": ["crop_inputs", "water_tariff", "energy_price"],
                "favorable": "reverse_adverse_shocks",
                "quantities": "fixed",
            },
            "options": results,
        }

    def _evaluate_option(self, option: dict, rate: Decimal, horizon: int) -> dict:
        source = option["source"]
        volume = _decimal(option["assumptions"]["annual_delivered_m3"])
        costs, energy, _ = _costs(option, horizon)
        flows = [-_decimal(self.initial_cost_excluding_boq) - costs[0]]
        impacts = dict.fromkeys(
            ("crop_price", "crop_inputs", "water_tariff", "energy_price"), Decimal(0)
        )
        water_fees = []
        for entry, annual_cost in zip(self.years_by_source[source], costs[1:], strict=True):
            revenue = _decimal(entry.crop_sales_revenue)
            inputs = _decimal(entry.crop_input_cost)
            water = _decimal(entry.water_tariff_per_delivered_m3_excluding_pumping) * volume
            water_fees.append(float(water))
            flows.append(
                revenue - inputs - _decimal(entry.other_operating_cost) - water - annual_cost
            )
            factor = (1 + rate) ** -entry.year
            impacts["crop_price"] += revenue * factor
            impacts["crop_inputs"] -= inputs * factor
            impacts["water_tariff"] -= water * factor
            impacts["energy_price"] -= energy * factor
        npv = _present_value(flows, rate)
        irr, reason = _flow_irr(flows)
        stress = sum(map(abs, impacts.values())) * Decimal("0.1")
        return {
            "source": source,
            "water_fee_by_year": water_fees,
            "cash_flows_from_year_zero": list(map(float, flows)),
            "npv": float(npv),
            "irr_fraction": irr,
            "irr_status": "no_initial_investment" if flows[0] == 0 else reason,
            "sustained_simple_payback_year": _sustained_payback(flows),
            "sensitivity_npv": _sensitivity(npv, impacts),
            "combined_sensitivity_npv": {
                "adverse": float(npv - stress),
                "favorable": float(npv + stress),
            },
        }
