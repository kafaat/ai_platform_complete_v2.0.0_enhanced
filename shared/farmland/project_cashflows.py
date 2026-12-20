"""Optional, caller-declared project scenarios in the lifecycle quote currency."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.farmland.lifecycle_finance import _irr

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
        self.check_scope(report["currency"], report["horizon_years"])
        rate = report["discount_rate"]
        results = []
        for option in report["options"]:
            source = option["source"]
            assumptions = option["assumptions"]
            volume = assumptions["annual_delivered_m3"]
            energy = assumptions["annual_energy_kwh"] * assumptions["energy_price_per_kwh"]
            flows = [-math.fsum([self.initial_cost_excluding_boq, option["capex"]])]
            impacts = {"crop_price": [], "crop_inputs": [], "water_tariff": [], "energy_price": []}
            water_fees = []
            recovery = None
            for entry, annual_cost in zip(
                self.years_by_source[source], option["annual_costs"], strict=True
            ):
                water = entry.water_tariff_per_delivered_m3_excluding_pumping * volume
                water_fees.append(water)
                flows.append(
                    math.fsum(
                        [
                            entry.crop_sales_revenue,
                            -entry.crop_input_cost,
                            -entry.other_operating_cost,
                            -water,
                            -annual_cost,
                        ]
                    )
                )
                factor = (1 + rate) ** -entry.year
                impacts["crop_price"].append(entry.crop_sales_revenue * factor)
                impacts["crop_inputs"].append(-entry.crop_input_cost * factor)
                impacts["water_tariff"].append(-water * factor)
                impacts["energy_price"].append(-energy * factor)
                if flows[0] < 0:
                    if math.fsum(flows) < 0:
                        recovery = None
                    elif recovery is None:
                        recovery = entry.year
            npv = math.fsum(amount / (1 + rate) ** t for t, amount in enumerate(flows))
            # For fixed delivered quantities all four prices enter NPV linearly.
            # Shock revenue and costs in opposite directions, leaving capital,
            # renewals, maintenance and other operating costs unchanged.
            stress = math.fsum(abs(math.fsum(values)) for values in impacts.values()) * 0.1
            irr, status = _irr(flows)
            results.append(
                {
                    "source": source,
                    "water_fee_by_year": water_fees,
                    "cash_flows_from_year_zero": flows,
                    "npv": npv,
                    "irr_fraction": irr,
                    "irr_status": "no_initial_investment" if flows[0] == 0 else status,
                    "sustained_simple_payback_year": recovery,
                    "combined_sensitivity_npv": {
                        "adverse": npv - stress,
                        "favorable": npv + stress,
                    },
                    "sensitivity_npv": {
                        key: {
                            "minus_10_pct": npv - math.fsum(values) * 0.1,
                            "plus_10_pct": npv + math.fsum(values) * 0.1,
                        }
                        for key, values in impacts.items()
                    },
                }
            )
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
