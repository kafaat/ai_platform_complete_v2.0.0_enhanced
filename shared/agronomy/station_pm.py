"""Lineage shared by the station importer and the read-only PM consumer.

An existing HMAC authenticates the report at intake. The snapshot ID binds that
report to the current field, device, declared certificate and site. It is a change
detector, never a substitute for the station's signature or for database RLS.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date


def valid_certificate_id(value) -> bool:
    """Same identifier vocabulary as a field connector's certificate field."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 120
        and value == value.strip()
        and value[0].isalnum()
        and all(c.isalnum() or c in " .:/_-" for c in value)
    )


def validated_station_snapshot(
    *, tenant_id, field_id, station_id, obs_date: date, daily: dict, site: dict
) -> str:
    """Bind the declared certificate. Independent review is checked by the consumer."""
    if not valid_certificate_id(daily.get("calibration_id")):
        raise ValueError("station_calibration_identifier_required")
    bounds = {
        "tmin_c": (-20, 60),
        "tmax_c": (-20, 60),
        "solar_rad_mj_m2": (0, 120.96),
        "rh_mean_pct": (0, 100),
        "wind_2m_ms": (0, 50),
    }
    for name, (low, high) in bounds.items():
        value = daily.get(name)
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError("incomplete_station_day")
    if daily["tmin_c"] > daily["tmax_c"]:
        raise ValueError("invalid_station_extrema")
    for name, low, high in (("lat", -90, 90), ("lon", -180, 180), ("elevation_m", -450, 9000)):
        value = site.get(name)
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError("invalid_station_site")
    binding = {
        "tenant_id": str(tenant_id),
        "field_id": field_id,
        "station_id": station_id,
        "day": obs_date.isoformat(),
        "daily": daily,
        "site": site,
    }
    return (
        "station_daily_pm_v1:"
        + hashlib.sha256(
            json.dumps(
                binding,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
    )


def station_product_digest(product: dict) -> str:
    """Detect accidental drift of the owner product on a JSONB round trip."""
    return hashlib.sha256(
        json.dumps(product, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
