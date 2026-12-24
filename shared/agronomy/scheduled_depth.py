"""Which depth fills the volumes of a stored hourly irrigation schedule.

The schedule's depths are net: what the root zone receives. Its volumes are what the pump must
give, net divided by the application efficiency. Volume and area therefore meet at the GROSS
depth, and the schedule states it in ``application`` so that no reader derives it again::

    {"application_efficiency": 0.8, "depth_basis": "net", "volume_basis": "pumped",
     "gross_irrigation_mm": 3.456}

``gross_irrigation_mm`` is null when the efficiency is unknown or implausible: the volumes are
then net too (``volume_basis`` "net", named in the schedule's limitations). A schedule stored
before these keys existed has net volumes as well. Both are read against the net depth. An
``application`` that is present but is not an object is a contradiction, never a net record. So
is one whose stated bases do not fit its gross depth: ``depth_basis`` is always "net", "pumped"
volumes need the gross depth and "net" volumes have none.
"""

from __future__ import annotations

import math
from typing import Any

# Net and gross are each rounded to six places when they are stored.
_ROUNDING_MM = 0.000001


def application_block(
    net_mm: float, efficiency: float | None, *, volumes_are_net: bool
) -> dict[str, Any]:
    """The ``application`` record of a schedule whose net depth is ``net_mm``."""
    return {
        "application_efficiency": efficiency,
        "depth_basis": "net",
        "volume_basis": "net" if volumes_are_net else "pumped",
        "gross_irrigation_mm": None if volumes_are_net else round(net_mm / efficiency, 6),
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def depth_behind_volume(schedule: dict[str, Any]) -> float | None:
    """Volume = this depth x 10 x area. ``ValueError`` when the record contradicts itself."""
    net = _number(schedule.get("scheduled_irrigation_mm"))
    application = schedule.get("application")
    if application is None:
        return net
    if not isinstance(application, dict):
        raise ValueError("application: must be an object")
    stated = application.get("gross_irrigation_mm")
    volumes = "net" if stated is None else "pumped"
    if application.get("depth_basis") != "net" or application.get("volume_basis") != volumes:
        raise ValueError(
            "application: the depth and volume bases do not agree with the stated gross depth"
        )
    if stated is None:
        return net
    gross = _number(stated)
    efficiency = _number(application.get("application_efficiency"))
    if (
        net is None
        or gross is None
        or efficiency is None
        or not 0 < efficiency <= 1
        or abs(gross * efficiency - net) > _ROUNDING_MM
    ):
        raise ValueError(
            "application.gross_irrigation_mm: the gross depth, the efficiency and the scheduled "
            "net depth do not agree"
        )
    return gross


# ``depth_behind_volume`` for a row ``s`` of hourly_irrigation_mpc_schedules. A record that
# contradicts itself gives NULL, which matches no area. Casts are guarded by CASE: a malformed
# payload hides its row, it does not fail the query.
DEPTH_BEHIND_VOLUME_SQL = """
(CASE
   WHEN coalesce(jsonb_typeof(s.payload->'application'), 'null') NOT IN ('null', 'object')
     THEN NULL
   WHEN jsonb_typeof(s.payload->'application') = 'object'
        AND (s.payload#>'{application,depth_basis}' IS DISTINCT FROM '"net"'::jsonb
             OR s.payload#>'{application,volume_basis}' IS DISTINCT FROM
                CASE WHEN coalesce(jsonb_typeof(s.payload#>'{application,gross_irrigation_mm}'),
                                   'null') = 'null'
                     THEN '"net"'::jsonb ELSE '"pumped"'::jsonb END)
     THEN NULL
   WHEN coalesce(jsonb_typeof(s.payload#>'{application,gross_irrigation_mm}'), 'null') = 'null'
     THEN s.scheduled_irrigation_mm::numeric
   WHEN jsonb_typeof(s.payload#>'{application,gross_irrigation_mm}') = 'number'
        AND jsonb_typeof(s.payload#>'{application,application_efficiency}') = 'number'
     THEN CASE
       WHEN (s.payload#>'{application,application_efficiency}')::numeric > 0
            AND (s.payload#>'{application,application_efficiency}')::numeric <= 1
            AND abs((s.payload#>'{application,gross_irrigation_mm}')::numeric
                    * (s.payload#>'{application,application_efficiency}')::numeric
                    - s.scheduled_irrigation_mm::numeric) <= 0.000001
         THEN (s.payload#>'{application,gross_irrigation_mm}')::numeric
     END
 END)"""
