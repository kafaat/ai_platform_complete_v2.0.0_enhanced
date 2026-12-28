"""Farm settings as advisory checks on field recommendations.

Only the field's persisted farm selects the policy. Measurements never come from the
request. The returned checks can call for review, never authorize execution, change
the recommended dose, or switch on the separate advice expiry gate.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from core.agronomic_state_engine import MIN_FIELD_COVERAGE
from core.authorization import Permission

from api.evidence_policy import current_ndvi
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.farm_settings import read_farm_settings
from api.field_context import normalize_irrigation_type
from api.platform_runtime import tenant_connection
from api.raster_service_client import latest_index_points
from api.soil_telemetry import pick_latest_soil_moisture
from shared.contracts.soil.moisture_policy import (
    SOIL_MOISTURE_SENSOR_TTL_S,
    moisture_eligibility,
)

_LOG = logging.getLogger(__name__)


def _missing(reason: str) -> dict:
    return {"status": "unavailable", "reason": reason}


def _outcome(alert: bool, message: str, **evidence) -> dict:
    if alert:
        return {"status": "alert", "message_ar": message, **evidence}
    return {"status": "within_limit", **evidence}


def _efficiency(field, limits: dict) -> dict:
    registered = normalize_irrigation_type(field["irrigation_type"])
    method = normalize_irrigation_type(field["season_method"]) or registered
    if not method:
        return _missing("irrigation_method_unknown")
    if method not in limits:
        return {"status": "not_configured_for_method", "selector": method}
    if method != registered:
        return _missing("field_efficiency_for_other_method")
    pct = field["efficiency"]
    if pct is None or not 0 <= pct <= 100:
        return _missing("field_efficiency_unknown")
    return _outcome(
        pct < limits[method],
        "كفاءة الري المسجّلة دون الحد المحدد لطريقة الري. راجع القياس.",
        selector=method,
        threshold=limits[method],
        measured_pct=pct,
    )


# One newest observation per device, channel and depth. Do not revive an older reading
# merely because the newer one failed quality checks. Exclude superseded records.
_SENSOR_SQL = """
    SELECT DISTINCT ON (o.source_id, o.provenance->>'channel_id', o.depth_from_cm, o.depth_to_cm)
           o.source_id AS device_id, o.field_id, o.observation_id, o.unit,
           o.observed_at AS recorded_at, o.depth_from_cm, o.depth_to_cm,
           o.calibration_id, o.quality_status, (d.metadata -> 'installation')::text AS installation,
           (o.provenance->'depth_declared' = 'true'::jsonb)::text AS depth_declared,
           CASE WHEN jsonb_typeof(o.value_json) = 'number'
                 AND o.quality_flags = '[]'::jsonb AND o.observed_at <= o.received_at
                 AND (o.provenance->>'observed_at_source') IS DISTINCT FROM 'server_receipt'
                THEN o.value_json #>> '{}' END AS value
      FROM soil_observations o JOIN iot_devices d
        ON d.tenant_id=o.tenant_id AND d.field_id=o.field_id AND d.device_id=o.source_id
     WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.source_type='sensor'
       AND o.property='soil_moisture' AND d.type='soil_moisture'
       AND o.observed_at >= now() - make_interval(secs => $3)
       AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions s
                        WHERE s.tenant_id=o.tenant_id
                          AND s.superseded_observation_id=o.observation_id)
     ORDER BY o.source_id, o.provenance->>'channel_id', o.depth_from_cm, o.depth_to_cm, o.observed_at DESC,
              o.received_at DESC, o.observation_id DESC
"""


async def _sensor_check(conn, tenant: str, field_id: str, threshold: float) -> dict:
    from api.routers.devices import _boundaries, _installation

    rows = await conn.fetch(_SENSOR_SQL, tenant, field_id, SOIL_MOISTURE_SENSOR_TTL_S)
    boundaries = await _boundaries(conn, rows, tenant)
    now = datetime.now(UTC)
    groups: dict[tuple, list] = {}
    for row in rows:
        reading = pick_latest_soil_moisture([dict(row)])
        if (
            not reading
            or not (reading.device_id or "").strip()
            or not (reading.calibration_id or "").strip()
            or reading.depth_declared is not True
            or reading.recorded_at > now
            or reading.depth_from_cm is None
            or reading.depth_to_cm is None
            or not 0 <= reading.depth_from_cm < reading.depth_to_cm
        ):
            continue
        quality = moisture_eligibility(
            reading.unit_kind, reading.quality_status, reading.recorded_at, now
        )
        if not quality.measurement_current or not reading.unit_declared:
            continue
        point = _installation(row, tenant, boundaries)["installation"]
        if not point:
            continue
        # Exact coincidence only. There is no approved spatial or temporal tolerance.
        key = (
            point["lat"],
            point["lon"],
            row["depth_from_cm"],
            row["depth_to_cm"],
            reading.unit_kind,
            reading.recorded_at,
        )
        groups.setdefault(key, []).append(reading)
    pairs = []
    for group in groups.values():
        if len(group) < 2:
            continue
        # The widest pair includes an extreme, but both extremes can belong
        # to different channels of one device. Never compare a device to itself.
        lo = min(group, key=lambda reading: reading.value_pct)
        hi = max(group, key=lambda reading: reading.value_pct)
        for probe in group:
            if probe.device_id != lo.device_id:
                pairs.append((round(probe.value_pct - lo.value_pct, 12), lo, probe))
            if probe.device_id != hi.device_id:
                pairs.append((round(hi.value_pct - probe.value_pct, 12), probe, hi))
    if not pairs:
        return _missing("no_synchronous_verified_sensor_pair")
    difference, lo, hi = max(pairs, key=lambda entry: entry[0])
    return _outcome(
        difference > threshold,
        "تجاوز فرق قراءتي رطوبة التربة حد المزرعة. تحقق من الحساسين.",
        selector="soil_moisture",
        threshold=threshold,
        difference=difference,
        observation_ids=[lo.observation_id, hi.observation_id],
        unit_kind=lo.unit_kind,
        observed_at=lo.recorded_at.isoformat(),
        depth_cm=[lo.depth_from_cm, lo.depth_to_cm],
    )


async def _ndvi_check(tenant: str, field_id: str, revision: int | None, threshold: float) -> dict:
    from api.routers.nl_gis import _common_mask_pair

    if type(revision) is not int or revision < 1:
        return _missing("current_geometry_unknown")
    points = await latest_index_points(
        field_id, tenant_id=tenant, index="ndvi", count=2, common_mask=True, timeout_s=4.0
    )
    if points is None:
        return _missing("raster_unavailable")
    if len(points) != 2:
        return _missing("two_scenes_required")
    # Raster emits quality_gate_passed only for failures. Its affirmative evidence
    # is the successful common mask over these two dates on the current boundary.
    if points[0].get("common_mask") != points[1].get("common_mask") or any(
        p.get("quality_gate_passed", True) is not True
        or p.get("successor_unreadable")
        or p.get("drone_image")
        or type(p.get("geometry_revision")) is not int
        or p["geometry_revision"] != revision
        or p.get("field_id", field_id) != field_id
        or p.get("tenant_id", tenant) != tenant
        for p in points
    ):
        return _missing("incompatible_scenes")
    pair = _common_mask_pair(*points)
    if isinstance(pair, str):
        return _missing(pair)
    latest, previous, coverage = pair
    if not (MIN_FIELD_COVERAGE <= coverage <= 1 and -1 <= latest <= 1 and -1 <= previous <= 1):
        return _missing("invalid_coverage_or_index")
    try:
        days = [date.fromisoformat(p["datetime"]) for p in points]
    except (ValueError, KeyError, TypeError):
        return _missing("stale_or_invalid_scene_dates")
    today = datetime.now(UTC).date()
    if not days[1] < days[0] <= today or current_ndvi(previous, days[1], today) is None:
        return _missing("stale_or_invalid_scene_dates")
    delta = round(latest - previous, 12)
    return _outcome(
        abs(delta) >= threshold and delta != 0,
        "تغيّر مؤشر الغطاء النباتي. راجع صور الحقل.",
        selector="absolute",
        threshold=threshold,
        delta=delta,
        dates=[d.isoformat() for d in days],
        common_coverage_ratio=coverage,
        geometry_revision=revision,
    )


async def farm_checks(user, field_id: str, *, expected_farm: str | None = None) -> dict:
    """Take a scoped snapshot, release the DB before raster I/O, surface any read failure."""
    tenant = str(user.tenant_id)
    try:
        async with tenant_connection(user) as conn:
            field = await conn.fetchrow(
                """SELECT f.farm_id, f.irrigation_type, f.irrigation_efficiency_pct::float8 AS efficiency,
                    (SELECT s.irrigation_type FROM seasons s WHERE s.field_id=f.field_id
                        AND s.tenant_id=f.tenant_id AND s.status='active'
                        AND (s.sowing_date IS NULL OR s.sowing_date <= CURRENT_DATE)
                        AND (s.season_end IS NULL OR s.season_end >= CURRENT_DATE)
                     ORDER BY s.created_at DESC, s.season_id LIMIT 1) AS season_method
                    FROM fields f WHERE f.tenant_id=$1::uuid AND f.field_id=$2 FOR SHARE OF f""",
                tenant,
                field_id,
            )
            farm = field["farm_id"] if field else None
            if not farm or (expected_farm is not None and farm != expected_farm):
                return {"status": "unbound", "requires_review": True}
            await require_server_farm_scope(conn, user)
            if not allowed_on_server_farm(user, Permission.SETTINGS_VIEW, farm):
                return {"status": "restricted", "requires_review": True}
            settings = await read_farm_settings(conn, farm)
            checks = {
                k: {
                    "value": s["value"],
                    "unit": s["definition"]["unit"],
                    "version": s["version"],
                    "status": "configured" if s["value"] else "unset",
                }
                for k, s in settings.items()
            }
            sensor = checks["sensor_difference"]
            efficiency = checks["irrigation_min_efficiency_pct"]
            ndvi = checks["ndvi_change"]
            if efficiency["value"]:
                efficiency.update(_efficiency(field, efficiency["value"]))
            if sensor["value"]:
                try:
                    async with conn.transaction():
                        sensor.update(
                            await _sensor_check(
                                conn, tenant, field_id, sensor["value"]["soil_moisture"]
                            )
                        )
                except Exception:  # noqa: BLE001 — isolate one unavailable evidence source
                    _LOG.exception("farm sensor comparison unavailable")
                    sensor.update(_missing("sensor_data_unavailable"))
            revision = None
            if ndvi["value"]:
                try:
                    async with conn.transaction():
                        revision = await conn.fetchval(
                            "SELECT max(revision) FROM field_geometry_history WHERE tenant_id=$1::uuid AND field_id=$2",
                            tenant,
                            field_id,
                        )
                except Exception:  # noqa: BLE001 — _ndvi_check will refuse an unknown boundary
                    _LOG.exception("field geometry revision unavailable")
    except Exception:  # noqa: BLE001 — no guessed limits, no implicit clearance
        _LOG.exception("farm recommendation checks unavailable")
        return {"status": "unavailable", "requires_review": True}
    if ndvi["value"]:
        try:
            ndvi.update(await _ndvi_check(tenant, field_id, revision, ndvi["value"]["absolute"]))
        except Exception:  # noqa: BLE001 — do not erase unrelated checks
            _LOG.exception("farm NDVI comparison unavailable")
            ndvi.update(_missing("raster_unavailable"))
    return {
        "farm_id": farm,
        "field_id": field_id,
        "checks": checks,
        "status": "assessed" if any(r["value"] for r in checks.values()) else "unset",
        "requires_review": any(r["status"] in {"alert", "unavailable"} for r in checks.values()),
    }


async def field_review(user, field_id: str, field_state: dict) -> dict:
    """A farm check may require human review, never waive the field's own restriction."""
    checks = await farm_checks(user, field_id)
    return {
        "farm_checks": checks,
        "requires_review": field_state["execution_mode"] != "auto" or checks["requires_review"],
    }


async def attach_farm_checks(user, req, response) -> None:
    """Keep the exact check results with their recommendation, outside the numeric feature map."""
    enriched = getattr(response, "enriched", None)
    if (
        response.status_code != 200
        or not enriched
        or not isinstance(enriched.get("provenance"), dict)
    ):
        return
    snapshot = await farm_checks(user, req.field_id, expected_farm=req.farm_id or None)
    response.body["farm_checks"] = snapshot
    enriched["provenance"]["farm_checks"] = snapshot
    if snapshot["requires_review"]:
        response.body["requires_review"] = True


def visible_provenance(user, row, provenance):
    """History needs the grant on the original settings as well as today's field."""
    if not isinstance(provenance, dict) or "farm_checks" not in provenance:
        return provenance
    snapshot = provenance["farm_checks"]
    farm = snapshot.get("farm_id") if isinstance(snapshot, dict) else None
    if (
        not farm
        or farm != row["farm_id"]
        or snapshot.get("field_id") != row["field_id"]
        or not allowed_on_server_farm(user, Permission.SETTINGS_VIEW, farm)
    ):
        return {k: v for k, v in provenance.items() if k != "farm_checks"}
    return provenance
