"""Field measurement settings and independent manual review under the platform tenant lease.

Only raw manual readings enter this journal. Automatic adapters and derived values are
owned by measurement_facts. A review is never a decision approval or a lab certificate.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC
from typing import Annotated, Any, Literal
from uuid import UUID

from core.authorization import Permission, has_permission
from core.canonical_field_state import DecisionScope, _digest
from core.measurement_catalog import (
    DERIVED_CODES,
    MEASUREMENT_CODES,
    measurement_catalog,
    validate_reading,
)
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from api import measurement_connectors as connectors
from api.idempotency import short_lock_waits
from api.measurement_sources import effective_mode, optional_source
from api.platform_runtime import _db_unavailable, tenant_connection
from api.recommendation_context_loader import read_field_inputs
from api.weather_advice import _refuse_point_outside_field
from shared.owner_calls import owner_db


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    field_id: str = Field(min_length=1, max_length=128)
    season_id: str = Field(min_length=1, max_length=128)
    scope_digest: str = Field(pattern="^[a-f0-9]{64}$")
    code: str = Field(min_length=2, max_length=5)

    @field_validator("code")
    @classmethod
    def supported(cls, code):
        if code not in MEASUREMENT_CODES:
            raise ValueError("unknown_measurement")
        return code


class ConfigureMeasurement(_Command):
    action: Literal["configure"]
    mode: Literal["auto", "manual", "disabled"]


class SubmitMeasurement(_Command):
    action: Literal["submit"]
    values: dict[str, Any] = Field(min_length=1, max_length=16)
    observed_at: AwareDatetime
    evidence_ref: str = Field(min_length=1, max_length=160)


class ReviewMeasurement(_Command):
    action: Literal["review"]
    reading_id: UUID
    decision: Literal["approved", "rejected"]
    review_note: str = Field(min_length=3, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")


class BindMeasurement(_Command):
    action: Literal["bind"]
    profile: connectors.Profile


class UnbindMeasurement(_Command):
    action: Literal["unbind"]
    binding_id: UUID


class ReviewBinding(_Command):
    action: Literal["review_binding"]
    binding_id: UUID
    decision: Literal["approved", "rejected"]
    review_note: str = Field(min_length=3, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")


class MeasurementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    measurement: Annotated[
        ConfigureMeasurement
        | SubmitMeasurement
        | ReviewMeasurement
        | BindMeasurement
        | UnbindMeasurement
        | ReviewBinding
        | connectors.SignedSample,
        Field(discriminator="action"),
    ]


# Mode belongs to the field's season. A changed decision subject (e.g. redrawn field)
# retains the operator's disabled setting but never inherits the old polygon's readings.
# Keep only current rows and the latest approved price per currency, basis and UTC day for the 30-day CV.
_LOAD = """
WITH scoped AS (
    SELECT * FROM field_measurement_events
     WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
       AND farm_id IS NOT DISTINCT FROM $4::text AND (action='configure' OR material_digest=$5)
), summary AS (
    SELECT code, max(event_seq) AS revision,
           (array_agg(mode ORDER BY event_seq DESC) FILTER (WHERE action='configure'))[1] AS mode
      FROM scoped GROUP BY code
), ranked AS (
    SELECT s.code,s.request_id,s.actor_id,s.components,s.observed_at,s.evidence_ref,
           r.actor_id AS reviewed_by, r.decision, r.review_note,
           row_number() OVER (PARTITION BY s.code ORDER BY s.event_seq DESC) AS latest,
           row_number() OVER (PARTITION BY s.code,r.decision
                              ORDER BY s.observed_at DESC,s.event_seq DESC) AS best,
           row_number() OVER (PARTITION BY s.code,r.decision,(s.observed_at AT TIME ZONE 'UTC')::date,
                                           s.components->>'currency',s.components->>'basis'
                              ORDER BY s.observed_at DESC,s.event_seq DESC) AS daily
      FROM scoped s LEFT JOIN scoped r ON r.reading_id=s.request_id
     WHERE s.action='submit'
)
SELECT m.code, m.revision, m.mode, p.request_id, p.actor_id, p.components, p.observed_at,
       p.evidence_ref, p.reviewed_by, p.decision, p.review_note, p.latest, p.best,
       (p.code='M1' AND p.decision='approved' AND p.daily=1
        AND p.observed_at >= statement_timestamp()-INTERVAL '720 hours') AS price
  FROM summary m LEFT JOIN ranked p ON m.code=p.code AND (
    p.latest=1 OR (p.best=1 AND p.decision IS DISTINCT FROM 'rejected')
    OR (p.code='M1' AND p.decision='approved' AND p.daily=1
        AND p.observed_at >= statement_timestamp()-INTERVAL '720 hours'))
 ORDER BY m.code,p.observed_at DESC
"""


async def _journal(conn, scope):
    if not scope.season_id:
        return {}
    rows = await conn.fetch(
        _LOAD,
        scope.tenant_id,
        scope.field_id,
        scope.season_id,
        scope.farm_id,
        scope.material_digest,
    )
    stored = {}
    for row in rows:
        code = row["code"]
        entry = stored.setdefault(
            code,
            {
                "mode": row["mode"],
                "revision": row["revision"],
                "approved": None,
                "pending": None,
                "latest": None,
            },
        )
        if not row["request_id"]:
            continue
        values = row["components"]
        reading = {
            "tenant_id": scope.tenant_id,
            "field_id": scope.field_id,
            "farm_id": scope.farm_id,
            "season_id": scope.season_id,
            "id": str(row["request_id"]),
            "status": row["decision"] or "pending",
            "values": json.loads(values) if isinstance(values, str) else values,
            "observed_at": row["observed_at"],
            "evidence_ref": row["evidence_ref"],
            "submitted_by": row["actor_id"],
            "reviewed_by": row["reviewed_by"],
            "review_note": row["review_note"],
        }
        if row["latest"] == 1:
            entry["latest"] = reading
        if row["best"] == 1 and reading["status"] in ("approved", "pending"):
            entry[reading["status"]] = reading
        if row["price"]:
            entry.setdefault("approved_history", []).append(reading)
    return stored


async def load_measurements(conn, scope: DecisionScope, limitations=None):
    """Require complete settings on writes. Give each advisory source its own timeout."""
    if limitations is None:
        stored = await _journal(conn, scope)
        if scope.season_id:
            await connectors.load_bindings(conn, scope, stored)
        return stored
    stored = await optional_source(conn, "measurement_settings", limitations, _journal, scope)
    if stored is None or not scope.season_id:
        return stored
    if not await optional_source(
        conn, "device_bindings", limitations, connectors.load_bindings, scope, stored
    ):
        # A missing binding guard must not re-enable an unselected automatic feed.
        for code in connectors.OPTIONS:
            entry = stored.setdefault(code, {"mode": None})
            entry["binding"] = {"status": "unavailable", "id": None}
        connectors.resolve_modes(stored)

    return stored


def _scope_digest(user, scope, stored):
    return _digest(
        {
            "actor": str(user.user_id),
            "scope": asdict(scope),
            "revisions": {k: v["revision"] for k, v in stored.items()},
        }
    )


def _specialty(code):
    if code in {"I6", "I8", "P2"}:
        return {"I6": "energy", "I8": "water_quality", "P2": "pesticides"}[code]
    return {"S": "soil", "I": "irrigation", "E": "energy", "R": "geospatial_lab_review"}.get(
        code[0]
    )


async def _reviewable_codes(conn, user):
    from api.routers.rbac import load_specialties, specialty_enforcement_requested

    codes = MEASUREMENT_CODES - DERIVED_CODES
    if not specialty_enforcement_requested():
        return sorted(codes)
    held = await load_specialties(conn, user) or set()
    return sorted(code for code in codes if not _specialty(code) or _specialty(code) in held)


async def read_measurement_workspace(field_id: str, user):
    from api.measurement_facts import measurement_status

    if not has_permission(user, Permission.OBSERVATION_VIEW):
        raise HTTPException(403, "measurement_access_denied")
    try:
        async with tenant_connection(user) as conn:
            inputs = await read_field_inputs(conn, user, field_id)
            scope = inputs.scope
            stored = await load_measurements(conn, scope)
            facts = await measurement_status(conn, inputs, stored)
            can_submit = bool(
                scope.season_id and has_permission(user, Permission.OBSERVATION_RECORD)
            )
            can_review = can_submit and has_permission(user, Permission.INSPECTION_REVIEW)
            setup = can_submit and has_permission(user, Permission.SETTINGS_MANAGE)
            inspect = setup or can_review
            return {
                "connector_options": connectors.OPTIONS,
                "devices": await connectors.devices(conn, scope)
                if inspect and has_permission(user, Permission.DEVICE_VIEW)
                else [],
                "bindings": {
                    code: connectors.public_binding(scope.tenant_id, entry)
                    for code, entry in stored.items()
                    if entry.get("binding")
                }
                if inspect
                else {},
                "field_id": field_id,
                "tenant_id": scope.tenant_id,
                "actor_id": str(user.user_id),
                "season_id": scope.season_id,
                "scope_digest": _scope_digest(user, scope, stored),
                "can_submit": can_submit,
                "can_review": can_review,
                "can_configure": setup,
                "reviewable_codes": await _reviewable_codes(conn, user) if can_review else [],
                "catalog": measurement_catalog(),
                "facts": facts,
                "stored": {
                    code: {
                        k: v
                        for k, v in item.items()
                        if k not in ("approved_history", "revision", "binding", "sample")
                    }
                    for code, item in stored.items()
                },
            }
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("قراءة القياسات الزراعية", exc) from exc


def _validated(code, values, observed_at, now, evidence_ref):
    try:
        return validate_reading(code, values, observed_at, now, evidence_ref)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "invalid_or_stale_measurement") from exc


def _prepare(req, entry, actor, now):
    if isinstance(req, ConfigureMeasurement):
        if req.code in DERIVED_CODES and req.mode == "manual":
            raise HTTPException(422, "measurement_is_derived")
        if req.mode != effective_mode(
            req.code, req.mode, entry.get("binding", {}).get("status") == "approved"
        ):
            raise HTTPException(422, "measurement_automatic_unsupported")
        return {"mode": req.mode}
    if req.code in DERIVED_CODES:
        raise HTTPException(422, "measurement_is_derived")
    pending = entry.get("pending")
    if isinstance(req, SubmitMeasurement):
        if entry.get("mode") == "disabled":
            raise HTTPException(409, "measurement_disabled")
        if pending:
            raise HTTPException(409, "measurement_review_pending")
        values = _validated(req.code, req.values, req.observed_at, now, req.evidence_ref)
        return {
            "components": json.dumps(values, allow_nan=False),
            "observed_at": req.observed_at.astimezone(UTC),
            "evidence_ref": req.evidence_ref,
        }
    if not pending or pending["id"] != str(req.reading_id):
        raise HTTPException(409, "measurement_not_pending")
    if pending["submitted_by"].strip().casefold() == actor.strip().casefold():
        raise HTTPException(403, "measurement_independent_reviewer_required")
    if req.decision == "approved":
        _validated(
            req.code, pending["values"], pending["observed_at"], now, pending["evidence_ref"]
        )
    return {"reading_id": req.reading_id, "decision": req.decision, "review_note": req.review_note}


async def _authorize(conn, user, req):
    from api.routers.rbac import require_current_specialty

    permission = {
        "submit": Permission.OBSERVATION_RECORD,
        "bind": Permission.SETTINGS_MANAGE,
        "unbind": Permission.SETTINGS_MANAGE,
        "review_binding": Permission.INSPECTION_REVIEW,
        "sample": Permission.OBSERVATION_RECORD,
        "configure": Permission.SETTINGS_MANAGE,
        "review": Permission.INSPECTION_REVIEW,
    }[req.action]
    if not has_permission(user, permission) or not has_permission(
        user, Permission.OBSERVATION_RECORD
    ):
        raise HTTPException(403, "measurement_access_denied")
    inputs = await read_field_inputs(conn, user, req.field_id, permission=permission)
    if inputs.scope.season_id != req.season_id:
        raise HTTPException(409, "measurement_season_changed")
    if req.action in ("review", "review_binding") and (specialty := _specialty(req.code)):
        await require_current_specialty(conn, user, specialty)
    return inputs.scope


async def record_measurement(conn, user, req):
    """Serialize writers per field, recheck authority even on a retry, and append exactly once."""
    tenant, actor = str(user.tenant_id), str(user.user_id)
    receipt = {"action": req.action, "code": req.code, "request_id": str(req.request_id)}
    try:
        digest = _digest({"actor": actor, "command": req.model_dump(mode="json")})
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "invalid_measurement_payload") from exc
    async with short_lock_waits(conn):
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
            f"measurements:{tenant}:{req.field_id}",
        )
        await owner_db(conn).execute(
            "SELECT 1 FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
            tenant,
            req.field_id,
        )
        await conn.execute(
            "SELECT 1 FROM seasons WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active' FOR SHARE",
            tenant,
            req.field_id,
        )
        scope = await _authorize(conn, user, req)
        previous = await conn.fetchrow(
            """SELECT request_digest,material_digest FROM field_measurement_events
                WHERE tenant_id=$1::uuid AND request_id=$2::uuid
               UNION ALL
               SELECT request_digest,material_digest FROM field_connector_events
                WHERE tenant_id=$1::uuid AND request_id=$2::uuid""",
            tenant,
            req.request_id,
        )
        if previous:
            if (
                previous["request_digest"] != digest
                or previous["material_digest"] != scope.material_digest
            ):
                raise HTTPException(409, "measurement_request_conflict")
            return receipt
        stored = await load_measurements(conn, scope)
        if req.action != "sample" and req.scope_digest != _scope_digest(user, scope, stored):
            raise HTTPException(409, "measurement_scope_changed")
        if req.action in connectors.ACTIONS:
            await connectors.append(
                conn,
                scope,
                actor,
                req,
                stored.get(req.code, {}),
                await conn.fetchval("SELECT clock_timestamp()"),
                digest,
            )
            if await _authorize(conn, user, req) != scope:
                raise HTTPException(409, "measurement_scope_changed")
            return receipt
        data = _prepare(
            req, stored.get(req.code, {}), actor, await conn.fetchval("SELECT clock_timestamp()")
        )
        if req.code == "FK1" and (req.action == "submit" or data.get("decision") == "approved"):
            point = req.values if req.action == "submit" else stored[req.code]["pending"]["values"]
            await _refuse_point_outside_field(conn, user, req.field_id, point["lat"], point["lon"])
        saved = await conn.fetchval(
            """INSERT INTO field_measurement_events
               (tenant_id, request_id, request_digest, actor_id, farm_id, field_id, season_id,
                material_digest, code, action, mode, components, observed_at, evidence_ref,
                reading_id, decision, review_note)
               VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13,$14,$15::uuid,$16,$17)
               ON CONFLICT DO NOTHING RETURNING event_seq""",
            tenant,
            req.request_id,
            digest,
            actor,
            scope.farm_id,
            scope.field_id,
            scope.season_id,
            scope.material_digest,
            req.code,
            req.action,
            data.get("mode"),
            data.get("components"),
            data.get("observed_at"),
            data.get("evidence_ref"),
            data.get("reading_id"),
            data.get("decision"),
            data.get("review_note"),
        )
        if saved is None:
            raise HTTPException(409, "measurement_request_conflict")
        if await _authorize(conn, user, req) != scope:
            raise HTTPException(409, "measurement_scope_changed")
    return receipt
