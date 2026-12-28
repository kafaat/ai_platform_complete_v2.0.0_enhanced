"""Opt-in field-season analysis of caller-supplied, field-clipped scene statistics.

No database reads, inferred imagery or writes. Scope and provenance are declarations
by the authenticated caller, never proof of ownership or calibration. UTC days are
temporal masks, not spatial common-pixel masks.
"""

from __future__ import annotations

from datetime import UTC, date, timedelta
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from raster_api_models import TimeSeriesAnalyzeRequest

Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Positive = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Fraction = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


def _iso_text(value):
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("expected ISO timestamp")
    return value


Timestamp = Annotated[AwareDatetime, BeforeValidator(_iso_text)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OpticalBand(Contract):
    band_id: Key
    native_gsd_m: Positive
    central_wavelength_nm: Positive
    bandwidth_nm: Positive
    radiometric_unit: Literal["surface_reflectance", "toa_reflectance"]


class RadarBand(Contract):
    band_id: Key
    native_gsd_m: Positive
    polarization: Literal["VV", "VH", "HH", "HV"]
    incidence_angle_deg: Annotated[Positive, Field(lt=90)]
    radiometric_unit: Literal["sigma0_linear", "sigma0_db"]


class Scope(Contract):
    tenant_id: Key
    field_id: Key
    season_id: Key
    indicator: Literal["ndvi", "ndmi", "ndre", "rvi"]


class Season(Scope):
    start: date
    end: date
    as_of: Timestamp
    min_valid_fraction: Annotated[Fraction, Field(gt=0)]

    @model_validator(mode="after")
    def check_period(self):
        if not 0 <= (self.end - self.start).days < 3660:
            raise ValueError("invalid season extent")
        if self.as_of.astimezone(UTC).date() < self.start:
            raise ValueError("cutoff precedes season")
        return self


# Service acceptance windows in nm for the second operand of (NIR-X)/(NIR+X).
# These are plausibility checks, not a sensor response calibration.
_PARTNER_NM = {"ndvi": (620, 690), "ndre": (690, 790), "ndmi": (1500, 1800)}


class Observation(Scope):
    provider: Key
    scene_id: Key
    sensor_id: Key
    platform: Key
    processing_level: Key
    resampling_method: Literal["native", "nearest", "bilinear", "average", "cubic"]
    bands: list[OpticalBand | RadarBand] = Field(min_length=2, max_length=32)
    provenance: Literal["DERIVED"]
    datetime: Timestamp
    available_at: Timestamp
    valid_pixel_fraction: Fraction | None
    mean: Annotated[float, Field(strict=True, ge=-1, le=1)] | None

    @model_validator(mode="after")
    def validate_physics(self):
        if self.available_at < self.datetime:
            raise ValueError("availability precedes capture")
        if len({b.band_id for b in self.bands}) != len(self.bands):
            raise ValueError("duplicate band")
        if len({b.radiometric_unit for b in self.bands}) != 1:
            raise ValueError("inconsistent units")
        if self.indicator == "rvi":
            if len(self.bands) != 2 or {getattr(b, "polarization", None) for b in self.bands} != {
                "VV",
                "VH",
            }:
                raise ValueError("RVI requires VV and VH")
            if self.mean is not None and self.mean < 0:
                raise ValueError("negative normalized RVI")
        else:
            centers = {b.central_wavelength_nm for b in self.bands if isinstance(b, OpticalBand)}
            if len(centers) != len(self.bands):
                raise ValueError("expected distinct reflectance bands")
            lower, upper = _PARTNER_NM[self.indicator]
            if not any(790 <= c < 1000 for c in centers) or not any(
                lower <= c < upper for c in centers
            ):
                raise ValueError("missing NIR or index-specific spectral band")
        return self


class SeasonAnalysisRequest(TimeSeriesAnalyzeRequest):
    season: Season | None = None

    def prepare(self):
        """Keep legacy generic requests unchanged. Validate season rows after authentication."""
        season = self.season
        if season is None:
            return self.scene_values, {}
        if self.index and self.index.strip().lower() != season.indicator:
            raise ValueError("mixed field, tenant, season or indicator")
        self.index = season.indicator
        reference = None
        best = {}
        seen = set()
        rejected = {}
        for raw in self.scene_values:
            row = Observation.model_validate(raw)
            if any(getattr(row, k) != getattr(season, k) for k in Scope.model_fields):
                raise ValueError("mixed field, tenant, season or indicator")
            day = row.datetime.astimezone(UTC).date()
            if not season.start <= day <= season.end:
                raise ValueError("outside season")
            if row.available_at > season.as_of:
                continue
            key = row.provider, row.scene_id
            if key in seen:
                raise ValueError("duplicate provider and scene")
            seen.add(key)
            if row.mean is None:
                rejected.setdefault(day, set()).add("missing_value")
            elif (
                row.valid_pixel_fraction is None
                or row.valid_pixel_fraction < season.min_valid_fraction
            ):
                rejected.setdefault(day, set()).add("insufficient_coverage")
            else:
                # Do not silently combine top-of-atmosphere and surface products.
                if isinstance(row.bands[0], OpticalBand):
                    unit = row.bands[0].radiometric_unit
                    if reference is not None and reference != unit:
                        raise ValueError("incompatible reflectance bases")
                    reference = unit
                rank = (row.valid_pixel_fraction, row.datetime, *key)
                if day not in best or rank > best[day][0]:
                    best[day] = rank, row

        stop = min(season.end, season.as_of.astimezone(UTC).date())
        masks = []
        values = []
        for offset in range((stop - season.start).days + 1):
            day = season.start + timedelta(days=offset)
            if day in best:
                row = best[day][1]
                values.append({"date": day.isoformat(), "mean": row.mean})
                masks.append({"day": day, "valid": True, "source": row.model_dump(mode="json")})
            else:
                masks.append(
                    {
                        "day": day,
                        "valid": False,
                        "reasons": sorted(rejected.get(day, {"no_observation"})),
                    }
                )
        return values, {
            "field_season": {
                "context": season.model_dump(mode="json"),
                "source": "caller_declared",
                "daily_mask": masks,
            }
        }
