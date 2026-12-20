"""Allocate one modeled service year to crop seasons by declared water shares."""

from __future__ import annotations

import math
from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SupplyOption(Protocol):
    source: str
    source_ref: str
    delivered_m3: float
    energy_kwh: float
    energy_price_per_kwh: float
    annual_maintenance: float


_Label = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]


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

    def evaluate(self, options: list[SupplyOption], currency: str) -> dict:
        reports = []
        for option in options:
            water = option.delivered_m3
            energy = option.energy_kwh
            energy_cost = energy * option.energy_price_per_kwh
            operating_cost = energy_cost + option.annual_maintenance
            # A zero technical tariff does not imply free capital or zero maintenance.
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
                        "maintenance_cost": option.annual_maintenance * fraction,
                        "operating_cost": operating_cost * fraction,
                    }
                )
            reports.append(
                {
                    "source": option.source,
                    "option_ref": option.source_ref,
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
