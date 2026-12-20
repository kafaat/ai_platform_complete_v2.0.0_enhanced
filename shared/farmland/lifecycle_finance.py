"""Incremental cash savings for alternatives with the same annual water service.

These estimates compare costs only. Revenue, taxes, financing and salvage are
outside the quoted lifecycle model. The soil service's constant-annuity model
cannot express the equipment renewal years in this comparison.
"""

import math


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


def _energy_bill(row: dict) -> float:
    inputs = row["assumptions"]
    return inputs["annual_energy_kwh"] * inputs["energy_price_per_kwh"]


def add_incremental_finance(report: dict) -> None:
    """Attach the comparison before the caller hashes the complete evaluation."""
    base = next(row for row in report["options"] if row["source"] == report["baseline"])
    rate = report["discount_rate"]
    for row in report["options"]:
        row["incremental_finance"] = None
        row["incremental_roi_pct"] = None
        if (
            row is base
            or not row["comparable_water_service"]
            or row["energy_scope_comparison"] == "different_or_mixed_scope"
        ):
            continue
        # Cancel common works before rounding, including repeated replacements.
        capital = {}
        for variant, sign in ((base, 1), (row, -1)):
            for line in variant["boq_lines"]:
                capital.setdefault(line["service_life_years"], []).append(sign * line["amount"])
        amounts = {life: math.fsum(values) for life, values in capital.items()}
        horizon = report["horizon_years"]
        operating = math.fsum(
            [
                _energy_bill(base),
                -_energy_bill(row),
                base["assumptions"]["annual_maintenance"],
                -row["assumptions"]["annual_maintenance"],
            ]
        )
        savings = [
            math.fsum(
                [
                    operating,
                    *(v for life, v in amounts.items() if year < horizon and year % life == 0),
                ]
            )
            for year in range(1, horizon + 1)
        ]
        flows = [math.fsum(amounts.values()), *savings]
        if flows[0] < 0:
            roi = 100 * math.fsum(flows) / -flows[0]
            row["incremental_roi_pct"] = roi if math.isfinite(roi) else None
        irr, reason = _irr(flows)
        # Discrete, undiscounted end-of-year recovery, sustained through the horizon.
        recovery = None
        if flows[0] < 0:
            balance = flows[0]
            for year, amount in enumerate(savings, start=1):
                balance += amount
                if balance < 0:
                    recovery = None
                elif recovery is None:
                    recovery = year

        discounted = [amount / (1 + rate) ** year for year, amount in enumerate(savings, start=1)]
        npv = math.fsum([flows[0], *discounted])
        annuity = math.fsum((1 + rate) ** -year for year in range(1, len(flows)))
        energy = (_energy_bill(base) - _energy_bill(row)) * annuity
        maintenance = (
            base["assumptions"]["annual_maintenance"] - row["assumptions"]["annual_maintenance"]
        ) * annuity
        # Apply the same relative shock to both alternatives, one driver at a time.
        row["incremental_finance"] = {
            "basis": "baseline_minus_option_costs_end_of_year",
            "scope": row["energy_scope_comparison"],
            "cash_flows_from_year_zero": flows,
            "npv": npv,
            "irr_fraction": irr,
            "irr_status": reason,
            "sustained_simple_payback_year": recovery,
            "common_price_sensitivity_npv": {
                driver: {"minus_10_pct": npv - delta * 0.1, "plus_10_pct": npv + delta * 0.1}
                for driver, delta in (
                    ("energy", energy),
                    ("maintenance", maintenance),
                    ("equipment_and_replacements", npv - energy - maintenance),
                )
            },
        }
