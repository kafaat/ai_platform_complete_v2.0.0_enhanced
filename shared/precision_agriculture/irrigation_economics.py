"""Cost comparisons and declared crop cash flows for a modeled irrigation service."""

from __future__ import annotations

import math
from collections import defaultdict
from decimal import Context, Decimal, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

EnergySource = Literal["grid", "diesel", "solar"]
Amount = Annotated[float, Field(ge=0, le=1e15)]
_Label = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]

# Allow exact sums of decimal inputs across the model's float range. Products
# can extend to 648 fractional digits, while the item and year caps bound the
# integral part. Round only when publishing values or solving the periodic IRR.
_COST_CONTEXT = Context(prec=700)
_TEN_PERCENT = Decimal("0.1")


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _irr(flows: list[float]) -> tuple[float | None, str]:
    """Unique periodic IRR only for conventional cash flows. Rates are fractions."""
    if flows[0] >= 0:
        return None, "no_incremental_investment"
    if min(flows[1:]) < 0:
        return None, "nonconventional_cash_flows"
    if max(flows[1:]) == 0:
        return None, "no_positive_savings"
    if math.fsum(flows) == 0:
        return 0.0, "unique"

    # Solve for 1+r. Discount backwards to avoid powering rates over 100 years.
    lo = 0.0
    hi = max(1.0, math.fsum(flows[1:]) / -flows[0])
    if not math.isfinite(hi):
        return None, "rate_outside_numeric_range"
    for _ in range(160):
        factor = lo + (hi - lo) / 2
        if factor in (lo, hi):
            break
        pv = 0.0
        for amount in reversed(flows[1:]):
            pv = (pv + amount) / factor
        if pv > -flows[0]:
            lo = factor
        else:
            hi = factor
    if hi <= 1e-15 or hi - lo > 1e-12 * hi:
        return None, "rate_outside_numeric_range"
    return hi - 1, "unique"


def _costs(option: dict, horizon: int) -> tuple[list[Decimal], Decimal, Decimal]:
    """Year-zero capital and annual costs under the active decimal context."""
    capital_by_life: dict[int, Decimal] = defaultdict(Decimal)
    for line in option["boq_lines"]:
        capital_by_life[line["service_life_years"]] += _decimal(line["quantity"]) * _decimal(
            line["unit_price"]
        )
    inputs = option["assumptions"]
    energy = _decimal(inputs["annual_energy_kwh"]) * _decimal(inputs["energy_price_per_kwh"])
    maintenance = _decimal(inputs["annual_maintenance"])
    operating = energy + maintenance
    first_cost = sum(capital_by_life.values(), Decimal(0))
    annual_costs = [
        operating
        + sum(cost for life, cost in capital_by_life.items() if year < horizon and year % life == 0)
        for year in range(1, horizon + 1)
    ]
    return [first_cost, *annual_costs], energy, maintenance


def _present_value(flows: list[Decimal], rate: Decimal) -> Decimal:
    factor = 1 + rate
    return sum((amount / factor**year for year, amount in enumerate(flows)), Decimal(0))


def _sustained_payback(flows: list[Decimal]) -> int | None:
    balance = flows[0]
    if balance >= 0:
        return None
    recovery = None
    for year, amount in enumerate(flows[1:], start=1):
        balance += amount
        if balance < 0:
            recovery = None
        elif recovery is None:
            recovery = year
    return recovery


def _flow_irr(flows: list[Decimal]) -> tuple[float | None, str]:
    # Normalize before converting to binary64 so tiny currencies and large
    # modeled works use the same root-finding scale.
    if flows[0] >= 0:
        return None, "no_incremental_investment"
    if min(flows[1:]) < 0:
        return None, "nonconventional_cash_flows"
    if sum(flows) == 0:
        return 0.0, "unique"
    scale = max(-flows[0], max(flows[1:]))
    normalized = [float(amount / scale) for amount in flows]
    if normalized[0] == 0 or (max(flows[1:]) > 0 and max(normalized[1:]) == 0):
        return None, "rate_outside_numeric_range"
    return _irr(normalized)


def _sensitivity(npv: Decimal, impacts: dict[str, Decimal]) -> dict:
    return {
        driver: {
            "minus_10_pct": float(npv - impact * _TEN_PERCENT),
            "plus_10_pct": float(npv + impact * _TEN_PERCENT),
        }
        for driver, impact in impacts.items()
    }


def add_incremental_finance(report: dict) -> None:
    """Attach cost savings before the caller pins the evaluation."""
    base = next(row for row in report["options"] if row["source"] == report["baseline"])
    horizon = report["horizon_years"]
    with localcontext(_COST_CONTEXT):
        rate = _decimal(report["discount_rate"])
        base_costs, base_energy, base_maintenance = _costs(base, horizon)
        annuity = _present_value([Decimal(0)] + [Decimal(1)] * horizon, rate)
        for row in report["options"]:
            row["incremental_finance"] = None
            row["incremental_roi_pct"] = None
            if (
                row is base
                or not row["comparable_water_service"]
                or row["energy_scope_comparison"] == "different_or_mixed_scope"
            ):
                continue
            costs, energy, maintenance = _costs(row, horizon)
            flows = [a - b for a, b in zip(base_costs, costs, strict=True)]
            if flows[0] < 0:
                roi = float(100 * sum(flows) / -flows[0])
                row["incremental_roi_pct"] = roi if math.isfinite(roi) else None
            irr, reason = _flow_irr(flows)
            npv = _present_value(flows, rate)
            energy_delta = base_energy - energy
            maintenance_delta = base_maintenance - maintenance
            capital_flows = [flows[0], *(f - energy_delta - maintenance_delta for f in flows[1:])]
            row["incremental_finance"] = {
                "basis": "baseline_minus_option_costs_end_of_year",
                "scope": row["energy_scope_comparison"],
                "cash_flows_from_year_zero": list(map(float, flows)),
                "npv": float(npv),
                "irr_fraction": irr,
                "irr_status": reason,
                "sustained_simple_payback_year": _sustained_payback(flows),
                "common_price_sensitivity_npv": _sensitivity(
                    npv,
                    {
                        "energy": energy_delta * annuity,
                        "maintenance": maintenance_delta * annuity,
                        "capital_and_replacements": _present_value(capital_flows, rate),
                    },
                ),
            }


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
    years_by_source: dict[
        EnergySource, Annotated[list[ProjectYear], Field(min_length=1, max_length=100)]
    ]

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
        return {
            "source": source,
            "water_fee_by_year": water_fees,
            "cash_flows_from_year_zero": list(map(float, flows)),
            "npv": float(npv),
            "irr_fraction": irr,
            "irr_status": "no_initial_investment" if flows[0] == 0 else reason,
            "sustained_simple_payback_year": _sustained_payback(flows),
            "sensitivity_npv": _sensitivity(npv, impacts),
        }


class CropShare(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    crop_code: _Label
    season_id: _Label
    water_share_ppm: int = Field(gt=0, le=1_000_000)


class SeasonalAllocation(BaseModel):
    """Allocate only operating estimates. No cross-currency or journal entries."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    service_year: int = Field(ge=1, le=9999)
    source_ref: _Label
    shares: list[CropShare] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def check_partition(self) -> SeasonalAllocation:
        keys = {(s.crop_code, s.season_id) for s in self.shares}
        if len(keys) != len(self.shares):
            raise ValueError("duplicate crop and season")
        if sum(s.water_share_ppm for s in self.shares) != 1_000_000:
            raise ValueError("water shares must sum to 1000000 ppm")
        return self

    def evaluate(self, options: list[dict], currency: str) -> dict:
        reports = []
        for option in options:
            assumptions = option["assumptions"]
            water = assumptions["annual_delivered_m3"]
            energy = assumptions["annual_energy_kwh"]
            maintenance = assumptions["annual_maintenance"]
            energy_cost = energy * assumptions["energy_price_per_kwh"]
            operating_cost = option["annual_opex"]
            unit_cost = operating_cost / water
            rows = []
            for share in self.shares:
                fraction = share.water_share_ppm / 1_000_000
                rows.append(
                    {
                        **share.model_dump(),
                        "delivered_m3": water * fraction,
                        "energy_kwh": energy * fraction,
                        "energy_cost": energy_cost * fraction,
                        "maintenance_cost": maintenance * fraction,
                        "operating_cost": operating_cost * fraction,
                    }
                )
            reports.append(
                {
                    "source": option["source"],
                    "option_ref": assumptions["source_ref"],
                    "annual_energy_cost": energy_cost,
                    "annual_operating_cost": operating_cost,
                    "operating_cost_per_delivered_m3": unit_cost
                    if math.isfinite(unit_cost)
                    else None,
                    "rows": rows,
                }
            )
        return {
            "service_year": self.service_year,
            "source_ref": self.source_ref,
            "currency": currency,
            "basis": "declared_water_shares_constant_specific_energy",
            "status": "scenario_estimate",
            "booked": False,
            "includes_capital_and_replacements": False,
            "options": reports,
        }
