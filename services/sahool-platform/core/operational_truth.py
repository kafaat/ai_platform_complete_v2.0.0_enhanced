"""Input contracts and canonicalization helpers for S3 historical weather and S11 ERP reconciliation."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

# Reserved for the weather-service adapter. Only its scheduler writes this source.
HISTORY_OWNER = "weather-service:advisor-history:v1"


def content_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def reconciliation_status(expected: Decimal | None, actual: Decimal | None, claimed: str) -> str:
    if claimed == "rejected":
        return claimed
    if expected is None or actual is None:
        raise ValueError("matched/difference reconciliation requires expected and actual amounts")
    calculated = "matched" if expected == actual else "difference"
    if claimed != calculated:
        raise ValueError(f"claimed status {claimed!r} conflicts with calculated {calculated!r}")
    return calculated


class HistoricalWeatherPayload(BaseModel):
    tmax_c: float | None = None
    tmin_c: float | None = None
    tmean_c: float | None = None
    humidity_pct: float | None = Field(None, ge=0, le=100)
    precipitation_mm: float | None = Field(None, ge=0)
    wind_speed_m_s: float | None = Field(None, ge=0)
    solar_radiation_mj_m2: float | None = Field(None, ge=0)
    et0_mm: float | None = Field(None, ge=0)
    gdd: float | None = Field(None, ge=0)
    provider_metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def at_least_one_measurement(self):
        measurements = self.model_dump(exclude={"provider_metadata"})
        if not any(value is not None for value in measurements.values()):
            raise ValueError("at least one historical weather measurement is required")
        if self.tmax_c is not None and self.tmin_c is not None and self.tmax_c < self.tmin_c:
            raise ValueError("tmax_c must be greater than or equal to tmin_c")
        return self


class HistoricalWeatherIn(BaseModel):
    source_record_id: str = Field(min_length=1, max_length=180)
    field_id: str
    season_id: str | None = None
    observed_on: date
    available_at: datetime
    source: str = Field(min_length=1, max_length=80)
    quality: str = "provisional"
    payload: HistoricalWeatherPayload
    supersedes_record_id: str | None = None

    @field_validator("quality")
    @classmethod
    def valid_quality(cls, value: str) -> str:
        if value not in {"validated", "provisional", "suspect"}:
            raise ValueError("quality must be validated|provisional|suspect")
        return value

    @field_validator("available_at")
    @classmethod
    def available_at_has_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("available_at must include a timezone")
        return value
