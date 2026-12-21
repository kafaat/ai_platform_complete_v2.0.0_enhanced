"""Incremental cash savings for alternatives with the same annual water service.

These estimates compare costs only. Revenue, taxes, financing and salvage are
outside the quoted lifecycle model. The soil service's constant-annuity model
cannot express the equipment renewal years in this comparison.
"""

import math
from collections import defaultdict
from decimal import Context, Decimal, localcontext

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
            sensitivity = row["incremental_finance"]["common_price_sensitivity_npv"]
            sensitivity["equipment_and_replacements"] = sensitivity[
                "capital_and_replacements"
            ].copy()
