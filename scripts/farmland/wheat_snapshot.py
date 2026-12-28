"""Offline cross-check of owner-provided survey exports. Never authorizes operation.

Run with platform on PYTHONPATH. Read a single JSON object from stdin. Route stdout
only to the authorized reviewer: the snapshot contains precise survey coordinates.
"""

import json
import math
import sys
from datetime import UTC, date, datetime

from api.gis_geometry_guard import guard_field_geometry
from api.routers.devices import _survey_boundary, _surveyed_point
from shapely.geometry import Point


def _id(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def review(data, tenant, field, now):
    """Match a survey and registry excerpt against independent caller scope."""
    try:
        if (
            not all(_id(v) for v in (tenant, field))
            or data["tenant_id"] != tenant
            or data["field_id"] != field
        ):
            return None

        def matches(row):
            return row["tenant_id"] == tenant and row["field_id"] == field

        def dated(row):
            at = datetime.fromisoformat(row["verified_at"])
            return at.tzinfo is not None and at <= now

        (season,) = [s for s in data["seasons"] if s["status"] == "active"]
        if (
            not matches(season)
            or season["crops"] not in (["wheat"], ["قمح"], ["القمح"])
            or not _id(season["season_id"])
            or not _id(season["cultivar"])
        ):
            return None
        if date.fromisoformat(season["sowing_date"]) > now.date() or (
            season.get("season_end") is not None
            and date.fromisoformat(season["season_end"]) < now.date()
        ):
            return None
        survey = data["survey"]
        if (
            not matches(survey)
            or not dated(survey)
            or survey["verified"] is not True
            or not _id(survey["survey_id"])
            or survey["source"] != "survey"
            or not _positive(survey["area_ha"])
        ):
            return None
        boundary = _survey_boundary(json.dumps(survey["geometry"], allow_nan=False))
        zones = survey["zones"]
        if (
            not boundary
            or not zones
            or len({z["zone_id"] for z in zones}) != len(zones)
            or not all(_id(z["zone_id"]) and _positive(z["area_ha"]) for z in zones)
        ):
            return None
        if not math.isclose(sum(z["area_ha"] for z in zones), survey["area_ha"], rel_tol=1e-6):
            return None
        area = guard_field_geometry(survey["geometry"], repair=False).area_ha
        if area <= 0 or abs(area - survey["area_ha"]) > 0.0051:
            return None
        scope = {
            "tenant_id": tenant,
            "field_id": field,
            "survey_id": survey["survey_id"],
            "season_id": season["season_id"],
        }
        devices = data["devices"]
        for item in [survey, season, survey["geometry"], *zones, *devices]:
            if any(k in item and item[k] != v for k, v in scope.items()):
                return None
        zone_ids = {z["zone_id"] for z in zones}
        if {d["role"] for d in devices} != {"meter", "probe"} or len(
            {d["device_id"] for d in devices}
        ) != len(devices):
            return None
        for d in devices:
            if not _id(d["device_id"]) or d["survey_id"] != survey["survey_id"] or not dated(d):
                return None
            if "zone_id" in d and d["zone_id"] not in zone_ids:
                return None
            point = _surveyed_point(json.dumps(d, allow_nan=False), tenant, field, d["device_id"])
            if not point or not boundary.covers(Point(point["lon"], point["lat"])):
                return None
        return dict(
            tenant_id=tenant,
            field_id=field,
            season=season,
            survey=survey,
            devices=devices,
            checked_at=now.isoformat(),
        )
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError, RecursionError):
        return None


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: wheat_snapshot.py TENANT FIELD < export.json")
    snapshot = review(json.load(sys.stdin), *sys.argv[1:], datetime.now(UTC))
    print(
        json.dumps(
            {"result": "MATCHED_INPUT" if snapshot else "BLOCKED_INPUT", "snapshot": snapshot},
            allow_nan=False,
        )
    )
    sys.exit(0 if snapshot else 2)
