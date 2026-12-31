"""Append field evidence to an existing irrigation operation, never to the ledger.

Observation identity is durable across offline delivery. The existing append-only
event table supplies the uniqueness boundary; no lifecycle transition is performed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserRole
from core.impact_measurement import ImpactObservation, ImpactStudy
from fastapi import HTTPException
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StringConstraints,
    TypeAdapter,
)
from shapely.geometry import LineString, Point

from api import lab_store
from api.canonical_as_applied_irrigation import (
    METER_BRACKET_TOLERANCE_MINUTES,
    VOLUME_QUALITY_MEASURED,
)
from api.idempotency import request_digest
from api.irrigation_observations import IrrigationObservationInput
from api.irrigation_state_guard import _as_recorded
from api.nutrient_4r import SeasonalBudget, approved_sample_4r_plan, seasonal_plan
from shared.agronomy import pest_taxonomy
from shared.farm_clock import farm_zone
from shared.gis.spatial_buffer import distance_m

EVENT_TYPE = "task.irrigation_observation.v1"
#: Closed executions accept no new field evidence: a cancelled run never happened and a
#: reconciled run is already settled in the as-applied ledger. Honest replays of an
#: observation recorded before the close still return the stored payload.
CLOSED_EXECUTION_STATES = frozenset({"cancelled", "reconciled"})


def _payload(row):
    value = row["payload"]
    return json.loads(value) if isinstance(value, str) else dict(value)


async def _task(conn, user, task_id: str):
    # Explicit tenant predicates supplement RLS, including owner-role deployments.
    row = await conn.fetchrow(
        "SELECT task_id, field_id, source_scouting_pin_id, assigned_to, status FROM field_tasks "
        "WHERE task_id::text=$1 AND tenant_id=$2::uuid FOR SHARE",
        task_id,
        str(user.tenant_id),
    )
    if row is None:
        raise HTTPException(404, "المهمة غير موجودة")
    return row


async def record_observation(conn, user, task_id: str, req: IrrigationObservationInput):
    task = await _task(conn, user, task_id)
    execution = await conn.fetchrow(
        "SELECT execution_id, field_id, state FROM irrigation_manual_executions "
        "WHERE execution_id=$1::uuid AND tenant_id=$2::uuid FOR UPDATE",
        str(req.execution_id),
        str(user.tenant_id),
    )
    if execution is None:
        raise HTTPException(404, "عملية الري غير موجودة")
    if execution["field_id"] != task["field_id"]:
        raise HTTPException(422, "عملية الري والمهمة يجب أن تنتميا للحقل نفسه")

    identity = {
        **req.model_dump(mode="json"),
        "event_type": EVENT_TYPE,
        "task_id": str(task["task_id"]),
        "tenant_id": str(user.tenant_id),
        "actor_id": str(user.user_id),
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    await _require_inspector(conn, user, req, task, digest)
    if execution["state"] in CLOSED_EXECUTION_STATES:
        previous = await _replayed(conn, user, req, digest)
        if previous is not None:
            return previous
        raise HTTPException(409, f"عملية الري مغلقة ({execution['state']})؛ لا تُقبل ملاحظات جديدة")
    payload = {
        **identity,
        "request_digest": digest,
        "field_id": task["field_id"],
        "computed": req.computed_quantity(),
        "received_at": datetime.now(UTC).isoformat(),
    }
    inserted = await conn.fetchrow(
        """INSERT INTO irrigation_manual_execution_events
        (event_id,tenant_id,execution_id,from_state,to_state,actor_id,payload,event_digest)
        VALUES ($1::uuid,$2::uuid,$3::uuid,$4,$4,$5,$6::jsonb,$7)
        ON CONFLICT DO NOTHING RETURNING payload""",
        str(req.observation_id),
        str(user.tenant_id),
        str(req.execution_id),
        execution["state"],
        str(user.user_id),
        json.dumps(payload, ensure_ascii=False),
        digest,
    )
    if inserted is not None:
        return _payload(inserted)
    previous = await _replayed(conn, user, req, digest)
    if previous is not None:
        return previous
    raise HTTPException(409, "معرّف الملاحظة مستخدم؛ أعد إرسال الملاحظة الأصلية دون تعديل")


async def _require_inspector(conn, user, req, task, digest: str) -> None:
    """A pin inspection task's meter reading comes from its accepted inspector or a supervisor.

    v275 (inspection_handoffs, owner field-management-service; the platform only reads it): without
    field:edit the caller must be the task's current assignee, still an active inspector account,
    with an open task whose last hand-off event is an acceptance or a returned finding. An honest
    replay of an observation already recorded is answered before the gate, as before.
    """
    if not task.get("source_scouting_pin_id") or has_permission(user, Permission.FIELD_EDIT):
        return
    if await _replayed(conn, user, req, digest) is not None:
        return
    if task["assigned_to"] != str(user.user_id):
        raise HTTPException(403, "إفادة التفتيش متاحة للمفتش المعيّن أو المشرف")
    active = await conn.fetchval(
        """SELECT true FROM users WHERE tenant_id=$1::uuid AND id::text=$2 AND active
           AND role IN ('worker','farmer','agronomist','expert','manager','owner','admin')""",
        str(user.tenant_id),
        str(user.user_id),
    )
    if not active:
        raise HTTPException(403, "المفتش غير متاح")
    action = await conn.fetchval(
        """SELECT action FROM inspection_handoffs WHERE tenant_id=$1::uuid AND task_id=$2
           ORDER BY revision DESC LIMIT 1""",
        str(user.tenant_id),
        task["task_id"],
    )
    if task["status"] not in ("pending", "in_progress") or action not in ("accept", "return"):
        raise HTTPException(409, "يلزم تكليف مقبول ومفتوح لتسجيل إفادة التفتيش")


async def _replayed(conn, user, req: IrrigationObservationInput, digest: str):
    """The stored payload when this exact observation was already recorded, else None."""
    # A fresh READ COMMITTED statement sees the winning committed insert. Do not
    # compare lifecycle state: an operation may advance before an offline retry.
    prior = await conn.fetchrow(
        "SELECT payload FROM irrigation_manual_execution_events "
        "WHERE event_id=$1::uuid AND tenant_id=$2::uuid",
        str(req.observation_id),
        str(user.tenant_id),
    )
    if prior is not None:
        previous = _payload(prior)
        if (
            previous.get("request_digest") == digest
            and previous.get("actor_id") == str(user.user_id)
            and previous.get("event_type") == EVENT_TYPE
        ):
            return previous
    return None


async def list_observations(conn, user, task_id: str):
    task = await _task(conn, user, task_id)
    rows = await conn.fetch(
        """SELECT payload FROM irrigation_manual_execution_events
        WHERE tenant_id=$1::uuid AND payload->>'event_type'=$2
          AND payload->>'task_id'=$3
        ORDER BY occurred_at DESC, event_id DESC LIMIT 200""",
        str(user.tenant_id),
        EVENT_TYPE,
        str(task["task_id"]),
    )
    return {"observations": [_payload(row) for row in rows]}


# ────────────────────────────────────────────────────────────────────────────
# Field extension evidence, resolved from its owners (DOK-02/07/08/09).
#
# The actor supplies references, never approvals, doses, counts or volumes. The caller
# checks permissions on the field and supplies its open tenant-scoped transaction.
# All results are observations as of the read, never commands or new ledger entries.
# ────────────────────────────────────────────────────────────────────────────

_Ref = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^\S+$")]


class _Reference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class SensorCoverage(_Reference):
    kind: Literal["sensor_coverage"]
    device_id: _Ref
    lat: StrictFloat = Field(ge=-90, le=90)
    lon: StrictFloat = Field(ge=-180, le=180)


class FlowMeter(_Reference):
    kind: Literal["flow_meter"]
    run_id: UUID


class SoilPlan(_Reference):
    kind: Literal["soil_plan"]
    sample_id: _Ref
    seasonal_budget: SeasonalBudget | None = None


class PestVisit(_Reference):
    kind: Literal["pest_visit"]
    follow_up_reason: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True, min_length=3, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$"
            ),
        ]
        | None
    ) = None
    trap_id: _Ref
    telemetry_id: int = Field(strict=True, gt=0, le=2**63 - 1)
    pin_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")


Observation = Annotated[
    SensorCoverage | FlowMeter | SoilPlan | PestVisit, Field(discriminator="kind")
]


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


class _ProbeShare(_Reference):
    """Externally approved consent receipts. A device record alone cannot grant sharing."""

    share_id: _Ref
    tenant_id: UUID
    device_id: _Ref
    source_farm_id: _Ref
    source_field_id: _Ref
    source_season_id: _Ref
    target_farm_id: _Ref
    target_field_id: _Ref
    target_season_id: _Ref
    agronomist_id: _Ref
    source_consent_ref: _Ref
    target_consent_ref: _Ref
    valid_from: AwareDatetime
    expires_at: AwareDatetime
    active: StrictBool
    survey_digest: _Ref


async def _probe_share(conn, row, user, tenant_id, field_id, season_id, now, historical):
    from api.farm_ledger_amounts import _unique_pairs

    raw = os.getenv("SAHOOL_EXTENSION_PROBE_SHARES_JSON", "")
    pin = hashlib.sha256(raw.encode()).hexdigest()
    if not (
        user
        and str(user.tenant_id) == tenant_id
        and has_permission(user, Permission.DEVICE_VIEW)
        and raw
        and os.getenv("SAHOOL_EXTENSION_PROBE_SHARES_SHA256") == pin
    ):
        raise ValueError("sensor_not_found")
    try:
        grants = TypeAdapter(list[_ProbeShare]).validate_python(
            json.loads(raw, object_pairs_hook=_unique_pairs)
        )
        (grant,) = (
            item
            for item in grants
            if str(item.tenant_id) == tenant_id
            and item.device_id == row["device_id"]
            and item.target_field_id == field_id
            and item.target_season_id == season_id
        )
        installation = json.loads(row["installation"])
        review = installation["reviewed_targets"][field_id]
        if not (
            grant.active
            and grant.source_consent_ref != grant.target_consent_ref
            and grant.agronomist_id == (historical["actor"] if historical else str(user.user_id))
            and grant.source_farm_id == row["source_farm"]
            and grant.source_field_id == row["field_id"]
            and grant.target_farm_id == row["target_farm"]
            and review["share_id"] == grant.share_id
            and review["sharing_active"] is True
            and grant.valid_from
            <= datetime.fromisoformat(review["reviewed_at"])
            <= now
            <= (historical["checked_at"] if historical else now)
            < grant.expires_at
            and grant.survey_digest
            == request_digest(
                {
                    "installation": installation,
                    "source": json.loads(row["geometry"]),
                    "target": json.loads(row["target_geometry"]),
                }
            )
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("sensor_not_found") from exc

    # Recheck both active grants and both local seasons on every observation.
    for farm, field, season in (
        (grant.source_farm_id, grant.source_field_id, grant.source_season_id),
        (grant.target_farm_id, field_id, season_id),
    ):
        await _probe_window(
            conn, user, tenant_id, farm, field, season, grant.agronomist_id, now, bool(historical)
        )
    return {
        "share_id": grant.share_id,
        "share_registry_sha256": request_digest(grant.model_dump(mode="json")),
        "share_expires_at": _utc(grant.expires_at),
    }


async def _probe_window(conn, user, tenant_id, farm, field, season, actor, observed, retrospective):
    window = await conn.fetchrow(
        """SELECT a.timezone, s.sowing_date, s.season_end
             FROM farms a JOIN fields f USING (tenant_id,farm_id)
             JOIN seasons s USING (tenant_id,field_id)
             JOIN farm_access_grants g ON g.tenant_id=a.tenant_id AND g.farm_id=a.farm_id
            WHERE a.tenant_id=$1::uuid AND a.farm_id=$2 AND f.field_id=$3
              AND s.season_id=$4 AND (s.status='active' OR ($6 AND s.status='closed'))
              AND g.user_id=$5 AND g.is_active""",
        tenant_id,
        farm,
        field,
        season,
        # v287 restricts each non-owner to their own grants. The owner
        # independently rechecks the original engineer at cohort read time.
        actor if user.role == UserRole.OWNER else str(user.user_id),
        retrospective,
    )
    if not (
        window
        and (zone := farm_zone(window["timezone"]))
        and window["sowing_date"]
        and window["season_end"]
        and window["sowing_date"] <= observed.astimezone(zone).date() <= window["season_end"]
    ):
        raise ValueError("sensor_not_found")


async def _coverage(
    conn, obs: SensorCoverage, tenant_id, field_id, season_id, now, user, historical=None
):
    # Reuse the same check as the device map for the survey, CRS, polygon and its holes.
    from api.routers.devices import _installation, _survey_boundary

    row = await conn.fetchrow(
        """SELECT d.device_id, d.field_id, (d.metadata->'installation')::text AS installation,
                  f.farm_id AS source_farm, target.farm_id AS target_farm,
                  f.geometry::text AS geometry, target.geometry::text AS target_geometry
             FROM iot_devices d JOIN fields f USING (tenant_id,field_id)
             JOIN fields target ON target.tenant_id=f.tenant_id AND target.farm_id IS NOT NULL AND f.farm_id IS NOT NULL
            WHERE d.tenant_id=$1::uuid AND target.field_id=$2 AND d.device_id=$3
              AND d.type IN ('soil_moisture','weather_station')""",
        tenant_id,
        field_id,
        obs.device_id,
    )
    if not row:
        raise ValueError("sensor_not_found")
    permit = {}
    if row.get("source_farm") != row.get("target_farm"):
        permit = await _probe_share(
            conn, row, user, tenant_id, field_id, season_id, now, historical
        )
    elif historical:
        await _probe_window(
            conn,
            user,
            tenant_id,
            row["target_farm"],
            field_id,
            season_id,
            historical["actor"],
            now,
            True,
        )
    boundary = _survey_boundary(row["geometry"])
    source = row["field_id"]
    point = _installation(row, tenant_id, {source: boundary})["installation"]
    shared = {}
    if source != field_id:
        # A radius alone does not establish that a neighbour represents this season.
        # Only a target-specific approval on the owner's verified survey can do so.
        if not point:
            raise ValueError("sensor_not_found")
        targets = json.loads(row["installation"]).get("reviewed_targets")
        review = targets.get(field_id) if isinstance(targets, dict) else None
        if (
            not isinstance(review, dict)
            or review.get("verified") is not True
            or review.get("season_id") != season_id
            or not isinstance(review.get("reviewed_by"), str)
            or not review["reviewed_by"].strip()
        ):
            raise ValueError("sensor_not_found")
        try:
            reviewed = datetime.fromisoformat(review.get("reviewed_at"))
            if reviewed.utcoffset() is None or reviewed > now:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ValueError("sensor_not_found") from exc
        shared = {"source_field_id": source, "coverage_reviewed_at": _utc(reviewed)}
    target_boundary = _survey_boundary(row["target_geometry"]) if shared else boundary
    if not point or not target_boundary or not target_boundary.covers(Point(obs.lon, obs.lat)):
        raise ValueError("sensor_or_target_not_in_surveyed_field")
    radius = json.loads(row["installation"]).get("coverage_radius_m")
    if type(radius) not in (int, float) or not 0 < radius < math.inf:
        raise ValueError("missing_surveyed_coverage_radius")
    origin = (point["lat"], point["lon"])
    target = (obs.lat, obs.lon)
    distance = distance_m(origin, target)
    # A radius cannot silently bridge a hole or jump to another part of a multipolygon.
    if shared:
        boundary = boundary.context.union(target_boundary.context)
    contiguous = origin == target or boundary.covers(LineString([origin[::-1], target[::-1]]))
    covered = contiguous and distance <= radius
    return {
        "evidence_ref": f"sensor:{obs.device_id}:{obs.lat}:{obs.lon}",
        "observed_at": _utc(now),
        "status": "covered" if covered else "outside_radius" if contiguous else "disconnected",
        "covered": covered,
        "distance_m": distance,
        "coverage_radius_m": radius,
        "scope": "target_point",
        **shared,
        **permit,
    }


async def coverage_current(conn, event, scope, now, user) -> bool:
    """Recheck a recorded survey at its original date without returning private details.

    The journal gates reviewer consent. Both farm permissions and any cross-farm
    sharing approval must still be valid today, even after the trial closes.
    """
    tenant, field, season = scope
    if (
        not user
        or str(user.tenant_id) != tenant
        or not has_permission(user, Permission.DEVICE_VIEW)
    ):
        return False
    try:
        obs = SensorCoverage.model_validate({k: event[k] for k in SensorCoverage.model_fields})
        observed = datetime.fromisoformat(event["observed_at"])
        if not (
            observed.utcoffset() is not None
            and observed <= now
            and event["at"] == observed
            and (event["tenant_id"], event["field_id"], event["season_id"]) == scope
            and event["covered"] is True
            and event["execution_authorized"] is False
        ):
            return False
        current = await _coverage(
            conn,
            obs,
            tenant,
            field,
            season,
            observed,
            user,
            historical={"actor": event["actor"], "checked_at": now},
        )
        return current["covered"] and all(
            current.get(key) == event.get(key)
            for key in (
                *current,
                "share_id",
                "source_field_id",
                "share_registry_sha256",
                "share_expires_at",
            )
        )
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


# A measurement is the recorded meter delta of a device-confirmed, reconciled run.
# Compare the complete digest sets, including late corrections, as in water_ledger_inputs.
_METER_SQL = """
SELECT to_jsonb(r)::text AS run_row, to_jsonb(t)::text AS truth_row, w.applied_volume_m3
  FROM as_applied_irrigation_runs r
  JOIN irrigation_water_ledger_reconciliations w
    ON w.tenant_id=r.tenant_id AND w.run_id=r.id AND w.field_id=r.field_id
   AND w.season_id=r.season_id AND w.execution_plan_id=r.execution_plan_id
  JOIN canonical_as_applied_irrigation_truths t
    ON t.tenant_id=r.tenant_id AND t.run_id=r.id AND t.as_applied_digest=w.as_applied_digest
 WHERE r.tenant_id=$1::uuid AND r.field_id=$2 AND r.season_id=$3 AND r.id=$4::uuid
   AND r.application_profile='fixed_block_valve' AND w.status='reconciled'
   AND t.status='verified' AND t.verification_status='verified' AND t.water_ledger_eligible
   AND t.snapshot->>'volume_quality'=$5 AND t.actual_start_at<t.actual_end_at
   AND NOT EXISTS (SELECT 1 FROM canonical_as_applied_irrigation_truths newer
                    WHERE newer.tenant_id=r.tenant_id AND newer.run_id=r.id
                      AND newer.created_at>=t.created_at AND newer.as_applied_digest<>t.as_applied_digest)
   AND t.snapshot->'source_receipt_digests' = (
       SELECT jsonb_agg(x.receipt_digest::text ORDER BY x.receipt_digest)
         FROM as_applied_irrigation_receipts x WHERE x.tenant_id=r.tenant_id AND x.run_id=r.id)
   AND t.snapshot->'source_observation_digests' = (
       SELECT jsonb_agg(x.observation_digest::text ORDER BY x.observation_digest)
         FROM as_applied_irrigation_observations x WHERE x.tenant_id=r.tenant_id AND x.run_id=r.id)
"""


async def _meter(conn, obs: FlowMeter, tenant_id, field_id, season_id, now):
    row = await conn.fetchrow(
        _METER_SQL, tenant_id, field_id, season_id, obs.run_id, VOLUME_QUALITY_MEASURED
    )
    if not row or not _as_recorded(row["run_row"], row["truth_row"]):
        raise ValueError("reconciled_meter_evidence_required")
    truth = json.loads(row["truth_row"])["snapshot"]
    meter = truth["measurement"]["meter"]
    volume = truth["actual_volume_m3"]
    start, end = meter["start_reading"], meter["end_reading"]
    # A digest authenticates the recorded snapshot, not whether its readings bracket
    # the actual execution. Reuse the canonical owner's timing boundary.
    try:
        first, last, started, ended = (
            datetime.fromisoformat(value)
            for value in (start["at"], end["at"], truth["actual_start_at"], truth["actual_end_at"])
        )
        if any(at.utcoffset() is None for at in (first, last, started, ended)):
            raise ValueError("aware_meter_clock_required")
        tolerance = timedelta(minutes=METER_BRACKET_TOLERANCE_MINUTES)
        bracketed = started - tolerance <= first <= started < ended <= last <= ended + tolerance
    except (ValueError, TypeError, OverflowError, KeyError) as exc:
        raise ValueError("inconsistent_meter_evidence") from exc
    if (
        meter["reliable"] is not True
        or meter["volume_m3"] != volume
        or volume != row["applied_volume_m3"]
        or not all(
            type(v) in (float, int) and 0 <= v < math.inf
            for v in (volume, meter["volume_m3"], start["m3"], end["m3"])
        )
        or not math.isclose(end["m3"] - start["m3"], volume)
        or not bracketed
        or last > now
        or truth["tenant_id"] != tenant_id
        or truth["field_id"] != field_id
        or truth["season_id"] != season_id
    ):
        raise ValueError("inconsistent_meter_evidence")
    return {
        "evidence_ref": f"meter:{obs.run_id}",
        "meter_ref": str(obs.run_id),
        "status": VOLUME_QUALITY_MEASURED,
        "metered_m3": volume,
        "meter_start_m3": start["m3"],
        "meter_end_m3": end["m3"],
        "meter_start_at": start["at"],
        "meter_end_at": end["at"],
        "started_at": truth["actual_start_at"],
        "observed_at": truth["actual_end_at"],
        "as_applied_digest": truth["as_applied_digest"],
        "limitations": truth["limitations"],
    }


async def _soil_plan(conn, obs: SoilPlan, tenant_id, field_id, now, as_of, season, crops):
    if not crops or season["status"] not in ("planned", "active"):
        raise ValueError("cropped_open_season_required")
    # Match the field 4R route: a client cannot cherry-pick a superseded analysis.
    rows = await lab_store.latest_soil_4r_rows(
        conn, tenant_id=tenant_id, field_id=field_id, as_of=as_of
    )
    if not rows or any(
        row["sample_id"] != obs.sample_id
        or row["quality_status"] != "approved"
        or not row["approved_at"]
        or row["approved_at"] > now
        for row in rows
    ):
        raise ValueError("current_approved_sample_required")
    plan = approved_sample_4r_plan(field_id, rows, as_of=as_of)
    if plan["status"] != "available":
        raise ValueError("current_usable_sample_required")
    plan["sampled_on"] = plan["sampled_on"].isoformat()
    return {
        "evidence_ref": f"soil:{obs.sample_id}",
        "observed_at": _utc(max(row["approved_at"] for row in rows)),
        "status": "advisory",
        "season_crops": crops,
        "nutrient_plan": plan,
        **(
            {"seasonal_plan": seasonal_plan(obs.seasonal_budget, crops, plan)}
            if obs.seasonal_budget
            else {}
        ),
    }


# pest_count is the device's stored count. channel_id is its taxon. A pin has no
# season column, so the observation, pin and inspection must fit the crop window.
_VISIT_SQL = """
SELECT t.recorded_at, t.value, t.channel_id, p.crop, p.issue_code, p.created_at AS pinned,
       v.task_id, v.status, h.action, h.evidence_version, h.occurred_at,
       (ev.version=h.evidence_version AND ev.version=sub.evidence_version
         AND ev.pin_id=p.pin_id
         AND ev.photo_evidence_id IS NOT DISTINCT FROM ph.evidence_id
         AND ev.photo_content_sha256 IS NOT DISTINCT FROM ph.content_sha256) AS approval_current
  FROM device_telemetry t
  JOIN iot_devices d USING (tenant_id, field_id, device_id)
  JOIN scouting_pins p ON p.tenant_id=t.tenant_id AND p.field_id=t.field_id
  JOIN field_tasks v ON v.tenant_id=p.tenant_id AND v.field_id=p.field_id
   AND v.source_scouting_pin_id=p.pin_id AND v.task_type='scouting'
  LEFT JOIN LATERAL (
     SELECT action, evidence_version, occurred_at FROM inspection_handoffs
      WHERE tenant_id=v.tenant_id AND field_id=v.field_id AND task_id=v.task_id
      ORDER BY revision DESC LIMIT 1
  ) h ON TRUE
  LEFT JOIN LATERAL (
     SELECT evidence_version FROM inspection_handoffs
      WHERE tenant_id=v.tenant_id AND field_id=v.field_id AND task_id=v.task_id AND action='submit'
      ORDER BY revision DESC LIMIT 1
  ) sub ON TRUE
  LEFT JOIN LATERAL (
     SELECT version,pin_id,photo_evidence_id,photo_content_sha256 FROM inspection_evidence_versions
      WHERE tenant_id=v.tenant_id AND field_id=v.field_id AND task_id=v.task_id
      ORDER BY version DESC LIMIT 1
  ) ev ON TRUE
  LEFT JOIN scout_photo_evidence ph ON ph.tenant_id=p.tenant_id AND ph.field_id=p.field_id AND ph.pin_id=p.pin_id
 WHERE t.tenant_id=$1::uuid AND t.field_id=$2 AND t.device_id=$3 AND t.telemetry_id=$4
   AND d.type IN ('camera','other') AND t.sensor_type='pest_count' AND t.unit='count'
   AND t.recorded_at_declared AND t.value>=0 AND t.value=trunc(t.value) AND t.value<'Infinity'::numeric
   AND NOT EXISTS (SELECT 1 FROM device_telemetry x
                    WHERE x.tenant_id=t.tenant_id AND x.device_id=t.device_id
                      AND x.sensor_type=t.sensor_type AND x.channel_id=t.channel_id
                      AND x.recorded_at=t.recorded_at AND (x.value,x.unit) IS DISTINCT FROM (t.value,t.unit))
   AND p.pin_id=$5 AND p.issue_category='pest'
   AND (v.season_id IS NULL OR v.season_id=$6)
   AND v.status IN ('pending','in_progress','completed')
"""


async def _visit(conn, obs: PestVisit, tenant_id, field_id, season_id, now, crops):
    row = await conn.fetchrow(
        _VISIT_SQL, tenant_id, field_id, obs.trap_id, obs.telemetry_id, obs.pin_id, season_id
    )
    if not row or row["crop"] not in crops:
        raise ValueError("seasonal_pest_visit_required")
    taxon = pest_taxonomy.resolve(row["channel_id"])
    if (
        not taxon
        or taxon.category != "pest"
        or taxon.code != pest_taxonomy.resolve_code(row["issue_code"])
        or not row["recorded_at"] <= row["pinned"] <= now
        or row["occurred_at"]
        and not row["pinned"] <= row["occurred_at"] <= now
    ):
        raise ValueError("inconsistent_trap_and_inspection")
    reviewed = (
        row["status"] == "completed"
        and row["action"] == "approve"
        and bool(row["evidence_version"])
        and row["approval_current"] is True
    )
    return {
        "evidence_ref": f"trap:{obs.telemetry_id}:{obs.pin_id}",
        "observed_at": _utc(row["recorded_at"]),
        "status": "reviewed_visit" if reviewed else "visit_pending",
        "count": int(row["value"]),
        "crop_id": row["crop"],
        "visit_task_id": str(row["task_id"]),
        "visit_evidence_version": row["evidence_version"] if reviewed else None,
        "visit_updated_at": _utc(row["occurred_at"] or row["pinned"]),
        "diagnosis_code": taxon.code,
        "diagnosis_source": "scouting_pin",
        "ipm_plan_ref": pest_taxonomy.ipm_plan_ref(taxon.code),
        "chemical_authorized": False,
    }


async def resolve_observation(
    conn,
    observation: Observation,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    now: datetime,
    user=None,
) -> dict:
    """Resolve a typed reference in the authenticated field. Never accept client measurements."""
    if now.utcoffset() is None:
        raise ValueError("aware_clock_required")
    season = await conn.fetchrow(
        """SELECT s.status, s.crops::text AS crops, s.sowing_date, s.season_end,
                  a.timezone AS farm_timezone
             FROM seasons s JOIN fields f USING (tenant_id,field_id)
             JOIN farms a ON a.tenant_id=f.tenant_id AND a.farm_id=f.farm_id
            WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.season_id=$3""",
        tenant_id,
        field_id,
        season_id,
    )
    if not season or not (zone := farm_zone(season["farm_timezone"])):
        raise ValueError("field_season_clock_required")
    crops = json.loads(season["crops"])
    if not isinstance(crops, list) or not all(isinstance(c, str) and c.strip() for c in crops):
        raise ValueError("invalid_season_crops")
    obs = observation
    now = now.astimezone(UTC)
    end = season["season_end"]
    if isinstance(obs, (SensorCoverage, SoilPlan)):
        local_day = now.astimezone(zone).date()
        if season["status"] == "closed" or end and local_day > end:
            raise ValueError("season_ended")
        if isinstance(obs, SensorCoverage):
            data = await _coverage(conn, obs, tenant_id, field_id, season_id, now, user)
        else:
            data = await _soil_plan(conn, obs, tenant_id, field_id, now, local_day, season, crops)
    else:
        if isinstance(obs, FlowMeter):
            data = await _meter(conn, obs, tenant_id, field_id, season_id, now)
        else:
            data = await _visit(conn, obs, tenant_id, field_id, season_id, now, crops)
        start = season["sowing_date"]
        if not start or season["status"] == "planned":
            raise ValueError("season_window_required")
        for key in (
            "meter_start_at",
            "meter_end_at",
            "started_at",
            "observed_at",
            "visit_updated_at",
        ):
            if key in data:
                at = datetime.fromisoformat(data[key])
                day = at.astimezone(zone).date()
                if at > now or day < start or end and day > end:
                    raise ValueError("observation_outside_season")
    return {
        **obs.model_dump(mode="json", exclude_none=isinstance(obs, SoilPlan)),
        **data,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "execution_authorized": False,
    }


# ────────────────────────────────────────────────────────────────────────────
# A reported withdrawal is bound to all recorded runs in its field and season.
#
# The caller supplies the authorized study and the same tenant-scoped transaction
# as the report. Missing water stays missing. A single verified irrigation cannot
# stand in for a season containing other runs or manual applications.
# ────────────────────────────────────────────────────────────────────────────

# Start from all attempted runs. Starting from the reconciled subset would silently
# drop a run with no truth, a correction, a failed meter or a pending reconciliation.
_RUNS = """
SELECT ARRAY(SELECT r.id FROM as_applied_irrigation_runs r
              WHERE r.tenant_id=$1::uuid AND r.field_id=$2 AND r.season_id=$3
              ORDER BY r.id) AS run_ids,
       ARRAY(SELECT m.execution_id FROM irrigation_manual_executions m
              WHERE m.tenant_id=$1::uuid AND m.field_id=$2 AND m.season_id=$3
                AND m.state='reconciled' ORDER BY m.execution_id) AS manual_ids,
       EXISTS(SELECT 1 FROM irrigation_manual_executions m
               WHERE m.tenant_id=$1::uuid AND m.field_id=$2 AND m.season_id=$3
                 AND m.state IS DISTINCT FROM 'reconciled'
                 AND (m.started_at IS NOT NULL OR m.stopped_at IS NOT NULL
                      OR m.state IN ('started','stopped','confirmed','verified','reconciled')))
            AS manual
"""


# Manual executions have their own immutable owner events. Recheck the complete
# chain for meter pairs only. Measured flow x runtime is not a totalizer delta.
_MANUAL_METER_SQL = """
SELECT m.*, s.sowing_date, s.season_end, a.timezone, w.applied_volume_m3, w.applied_depth_mm
  FROM irrigation_manual_executions m
  JOIN fields f USING (tenant_id,field_id)
  JOIN farms a ON a.tenant_id=m.tenant_id AND a.farm_id=f.farm_id
  JOIN seasons s ON s.tenant_id=m.tenant_id AND s.field_id=m.field_id AND s.season_id=m.season_id
  JOIN irrigation_manual_ledger_reconciliations w
    ON w.tenant_id=m.tenant_id AND w.execution_id=m.execution_id AND w.field_id=m.field_id
   AND w.season_id=m.season_id AND w.status='reconciled' AND w.payload->'ledger_booked'='true'::jsonb
   AND w.as_applied_digest=m.as_applied_digest AND w.verification_digest=m.verification_digest
   AND w.ledger_event_digest=m.ledger_event_digest
 WHERE m.tenant_id=$1::uuid AND m.field_id=$2 AND m.season_id=$3 AND m.execution_id=$4
   AND m.state='reconciled' AND m.ledger_eligible AND m.execution_mode='manual_measured'
   AND s.status<>'planned' AND m.created_by<>m.verified_by
   AND m.started_at<m.stopped_at AND m.stopped_at<=m.verified_at
   AND m.verified_at<=m.reconciled_at AND m.reconciled_at<=$5 AND w.reconciled_at<=$5
   AND EXISTS (SELECT 1 FROM irrigation_manual_execution_events c
                WHERE c.tenant_id=m.tenant_id AND c.execution_id=m.execution_id
                  AND c.from_state='stopped' AND c.to_state='confirmed' AND c.actor_id<>m.verified_by
                  AND c.payload->>'as_applied_digest'=m.as_applied_digest)
   AND EXISTS (SELECT 1 FROM irrigation_manual_execution_events v
                WHERE v.tenant_id=m.tenant_id AND v.execution_id=m.execution_id
                  AND v.from_state='confirmed' AND v.to_state='verified' AND v.actor_id=m.verified_by
                  AND v.payload->>'verification_digest'=m.verification_digest)
"""


def _manual_meter(row) -> dict:
    from api.irrigation_manual_execution import (
        ManualExecutionConfirmation,
        derive_manual_as_applied,
        recommendation_from_execution,
    )
    from api.irrigation_manual_ledger_bridge import (
        ManualVerificationInput,
        build_manual_water_ledger_event,
        verify_manual_as_applied,
    )

    if not row:
        raise ValueError("incomplete_meter_coverage")
    try:
        plan = recommendation_from_execution(row)
        confirmation = json.loads(row["confirmation"])
        review = json.loads(row["verification"])
        reading = ManualExecutionConfirmation.model_validate(confirmation)
        applied = derive_manual_as_applied(plan, reading).model_dump(mode="json")
        request = ManualVerificationInput.model_validate(
            {key: review[key] for key in ManualVerificationInput.model_fields if key in review}
        )
        verified = verify_manual_as_applied(
            execution_id=plan.execution_id,
            stored_as_applied=applied,
            stored_as_applied_digest=row["as_applied_digest"],
            execution_mode=row["execution_mode"],
            confirmation=confirmation,
            request=request,
        )
        # Replay the input state of the ledger bridge, without writing or rebooking.
        event = build_manual_water_ledger_event(
            execution={
                **row,
                "state": "verified",
                "confirmation": confirmation,
                "as_applied": applied,
            },
            verification_digest=verified.verification_digest,
        )
        zone = farm_zone(row["timezone"])
        if (
            applied["quality"] != "measured_meter"
            or any(
                type(confirmation[k]) not in (float, int)
                for k in ("meter_start_m3", "meter_end_m3")
            )
            or applied != json.loads(row["as_applied"])
            or applied["as_applied_digest"] != row["as_applied_digest"]
            or verified.status != "verified"
            or verified.reviewer_id != row["verified_by"]
            or verified.verified_at != row["verified_at"]
            or verified.verification_digest != row["verification_digest"]
            or event.ledger_event_digest != row["ledger_event_digest"]
            or event.applied_volume_m3 != float(row["applied_volume_m3"])
            or event.applied_depth_mm != float(row["applied_depth_mm"])
            or reading.started_at != row["started_at"]
            or reading.stopped_at != row["stopped_at"]
            or not zone
            or not row["sowing_date"]
            or reading.started_at.astimezone(zone).date() < row["sowing_date"]
            or row["season_end"]
            and reading.stopped_at.astimezone(zone).date() > row["season_end"]
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("inconsistent_manual_meter_evidence") from exc
    return {
        "meter_ref": plan.execution_id,
        "as_applied_digest": event.as_applied_digest,
        "metered_m3": event.applied_volume_m3,
        "meter_start_at": _utc(reading.started_at),
        "meter_end_at": _utc(reading.stopped_at),
    }


def meter_bundle_ref(run_ids: Iterable[str | UUID]) -> str:
    """One run keeps its UUID. Multiple runs use an order-independent reference."""
    ids = sorted(str(UUID(str(run_id))) for run_id in run_ids)
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("distinct_meter_runs_required")
    return ids[0] if len(ids) == 1 else "bundle:" + request_digest({"run_ids": ids})


async def validate_withdrawals(
    conn, study: ImpactStudy, *, now: datetime
) -> dict[tuple[str, str], tuple[datetime, datetime]]:
    """Fail closed before saving measured-period ratios or independently reviewing them."""
    return await validate_periods(
        conn, (study.baseline, study.current, study.control_baseline, study.control), now=now
    )


async def validate_periods(
    conn, rows: Iterable[ImpactObservation], *, now: datetime
) -> dict[tuple[str, str], tuple[datetime, datetime]]:
    if now.utcoffset() is None:
        raise ValueError("aware_clock_required")
    seen: set[str] = set()
    spans = {}
    for row in rows:
        if row.metered_m3 is None:
            continue
        scope = (row.tenant_id, row.field_id, row.season_id)
        inventory = await conn.fetchrow(_RUNS, *scope)
        if inventory["manual"] or row.observed_at > now:
            raise ValueError("incomplete_meter_coverage")
        manual = set(inventory.get("manual_ids", ()))
        runs = [*inventory["run_ids"], *manual]
        if row.meter_ref != meter_bundle_ref(runs):
            raise ValueError("meter_bundle_mismatch")
        volumes = []
        windows = []
        for run in runs:
            if run in manual:
                result = _manual_meter(
                    await conn.fetchrow(_MANUAL_METER_SQL, *scope, run, row.observed_at)
                )
            else:
                result = await resolve_observation(
                    conn,
                    FlowMeter(kind="flow_meter", run_id=run),
                    tenant_id=row.tenant_id,
                    field_id=row.field_id,
                    season_id=row.season_id,
                    now=row.observed_at,
                )
            digest = result["as_applied_digest"]
            if not digest or digest in seen or result["meter_ref"] != str(run):
                raise ValueError("duplicate_or_misbound_meter_evidence")
            seen.add(digest)
            volumes.append(result["metered_m3"])
            windows.append(
                (
                    datetime.fromisoformat(result["meter_start_at"]),
                    datetime.fromisoformat(result["meter_end_at"]),
                )
            )
        # Without evidence of separate counters, overlapping brackets could count water twice.
        previous_end = None
        for start, end in sorted(windows):
            if start >= end or end > row.observed_at or previous_end and start < previous_end:
                raise ValueError("ambiguous_meter_intervals")
            previous_end = end
        try:
            total = math.fsum(volumes)
        except OverflowError as exc:
            raise ValueError("invalid_meter_total") from exc
        if not math.isclose(total, row.metered_m3, rel_tol=1e-12):
            raise ValueError("meter_total_mismatch")
        spans[(row.field_id, row.season_id)] = (min(windows)[0], max(windows)[1])
    return spans


async def validate_yield_reports(conn, user, rows: Iterable[ImpactObservation]) -> None:
    """Compare reported mass with the existing season-owner seal where available.

    Missing owner evidence leaves the observation a report; neither a match nor
    its absence makes the study's outcome a measured or independently verified one.
    """
    from api.harvest_models import read_sealed_season_harvest

    for row in rows:
        if row.yield_kg is None:
            continue
        harvest = await read_sealed_season_harvest(conn, user, row.field_id, row.season_id)
        if harvest is not None and (
            row.yield_kg != harvest["quantity_kg"] or row.area_ha != harvest["field_area_ha"]
        ):
            raise ValueError("reported_yield_conflicts_with_harvest")
