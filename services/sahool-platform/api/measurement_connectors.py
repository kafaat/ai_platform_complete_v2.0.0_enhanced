"""Device profiles for existing owner feeds and signed, single-channel field probes."""

import hmac
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from core.measurement_catalog import measurement_catalog, normalize_values
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictFloat

from api.measurement_sources import effective_mode
from api.persisted_canonical_repositories import decode_jsonb

# A channel is opt-in. Never treat unverified device_telemetry as proof.
_SPECS = {s["code"]: s for s in measurement_catalog()}
_CHANNELS = {
    **{k: ("station", ["weather_station"]) for k in ("C1", "C4", "C5")},
    **{k: ("soil", ["soil_moisture"]) for k in ("S1", "S2")},
    **{k: ("signed", ["weather_station", "other"]) for k in ("C2", "C3", "C6", "C8")},
    **{k: ("signed", ["water_meter", "other"]) for k in ("I2", "I7", "I8")},
    "P3": ("signed", ["other"]),
}
OPTIONS = {
    k: {
        "kind": kind,
        "types": types,
        "max_minutes": min(_SPECS[k]["max_age_seconds"] // 60, 60 if kind == "signed" else 1440),
    }
    for k, (kind, types) in _CHANNELS.items()
}
ACTIONS = {"bind", "unbind", "review_binding", "sample"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


Number = Annotated[StrictFloat, Field(ge=-1e9, le=1e9)]


class Calibration(_Strict):
    low: Number
    high: Number
    standard_low: Number
    standard_high: Number
    check: Number
    standard_check: Number
    tolerance: Number = Field(gt=0)


class Profile(_Strict):
    device_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    certificate: str = Field(
        min_length=1, max_length=120, pattern=r"^[\p{L}\p{N}][\p{L}\p{N} .:/_-]*$"
    )
    valid_from: AwareDatetime
    valid_until: AwareDatetime
    max_minutes: int = Field(strict=True, ge=1, le=1440)
    channel: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    raw_unit: str | None = Field(
        default=None, min_length=1, max_length=20, pattern=r"^[\p{L}\p{N} .°%/_-]+$"
    )
    calibration: Calibration | None = None
    depth_from_cm: Number | None = Field(default=None, ge=0)
    depth_to_cm: Number | None = Field(default=None, gt=0)


class SignedSample(_Strict):
    action: Literal["sample"]
    request_id: UUID
    field_id: str = Field(min_length=1, max_length=128)
    season_id: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=2, max_length=5)
    binding_id: UUID
    raw: str = Field(pattern=r"^-?[0-9]{1,10}(\.[0-9]{1,10})?$")
    observed_at: str = Field(
        min_length=20, max_length=40, pattern=r"^[0-9]{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z$"
    )
    signature: str = Field(pattern=r"^[a-f0-9]{64}$")


def _key(tenant, device):
    # Both file path segments are constrained. Only the sensor and server hold the key.
    root = os.getenv("SAHOOL_CONNECTOR_KEY_DIR")
    if not root or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", device):
        return None
    try:
        with (Path(root) / str(UUID(str(tenant))) / (device + ".key")).open("rb") as f:
            key = f.read(4097)
        return key if 32 <= len(key) <= 4096 else None
    except (OSError, ValueError):
        return None


def corrected(c, raw):
    if not c.low <= raw <= c.high or c.low >= c.high or c.standard_low >= c.standard_high:
        raise HTTPException(422, "outside_calibration")
    return c.standard_low + (raw - c.low) / (c.high - c.low) * (c.standard_high - c.standard_low)


def _profile(code, p, now):
    option = OPTIONS.get(code)
    if (
        not option
        or p.max_minutes > option["max_minutes"]
        or not p.valid_from <= now < p.valid_until
    ):
        raise HTTPException(422, "invalid_calibration_window")
    kind = option["kind"]
    if kind == "soil":
        if (
            p.depth_from_cm is None
            or p.depth_to_cm is None
            or not p.depth_from_cm < p.depth_to_cm
            or any(round(x, 2) != x for x in (p.depth_from_cm, p.depth_to_cm))
        ):
            raise HTTPException(422, "invalid_probe_depth")
    elif p.depth_from_cm is not None or p.depth_to_cm is not None:
        raise HTTPException(422, "unexpected_probe_depth")
    c = p.calibration
    if kind == "signed":
        if not (
            p.channel
            and p.raw_unit
            and c
            and c.low < c.check < c.high
            and c.standard_low < c.standard_check < c.standard_high
        ):
            raise HTTPException(422, "three_points_required")
        try:
            for point in (c.standard_low, c.standard_high, c.standard_check):
                normalize_values(code, {"value": point})
        except ValueError as exc:
            raise HTTPException(422, "standard_out_of_range") from exc
        error = abs(corrected(c, c.check) - c.standard_check)
        if (
            not math.isfinite(error)
            or error > c.tolerance
            or c.tolerance >= c.standard_high - c.standard_low
        ):
            raise HTTPException(422, "calibration_check_failed")
    elif any(v is not None for v in (c, p.channel, p.raw_unit)):
        raise HTTPException(422, "owner_already_calibrated")
    return {"kind": kind, **p.model_dump(mode="json", exclude_none=True)}


async def devices(conn, scope):
    return [
        dict(r)
        for r in await conn.fetch(
            """SELECT device_id,name,type,last_seen_at FROM iot_devices
           WHERE tenant_id=$1::uuid AND field_id=$2 AND type IN
           ('soil_moisture','weather_station','water_meter','other') ORDER BY name,device_id""",
            scope.tenant_id,
            scope.field_id,
        )
    ]


_LOAD = """
WITH latest AS (
   SELECT DISTINCT ON (code) * FROM field_connector_events
   WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
     AND farm_id IS NOT DISTINCT FROM $4::text AND action IN ('bind','unbind')
   ORDER BY code,event_seq DESC
)
SELECT b.*, d.type, r.payload->>'decision' AS decision, r.payload->>'review_note' AS note,
       r.event_seq AS reviewed, r.recorded_at AS approved_at,
       s.request_id AS sample_id, s.observed_at AS sampled_at, s.payload AS sample
 FROM latest b
 LEFT JOIN iot_devices d ON d.device_id=b.payload->>'device_id' AND d.field_id=b.field_id
    AND d.tenant_id=b.tenant_id AND d.created_at<=b.recorded_at
 LEFT JOIN field_connector_events r ON r.tenant_id=b.tenant_id AND r.binding_id=b.request_id
    AND r.action='review_binding'
 LEFT JOIN LATERAL (
    SELECT request_id,observed_at,payload FROM field_connector_events
     WHERE tenant_id=b.tenant_id AND binding_id=b.request_id AND action='sample'
     ORDER BY observed_at DESC LIMIT 1
 ) s ON true
"""


async def load_bindings(conn, scope, stored):
    for r in await conn.fetch(
        _LOAD, scope.tenant_id, scope.field_id, scope.season_id, scope.farm_id
    ):
        code = r["code"]
        entry = stored.setdefault(
            code, dict(revision=0, mode=None, pending=None, approved=None, latest=None)
        )
        entry["revision"] = (entry["revision"], r["event_seq"], r["reviewed"])
        if r["action"] == "unbind":
            continue
        p = decode_jsonb(r["payload"], {})
        status = r["decision"] or "pending"
        try:
            profile = Profile(**{k: v for k, v in p.items() if k != "kind"})
            p = _profile(code, profile, r["recorded_at"])
        except (HTTPException, ValueError, TypeError, OverflowError):
            # An invalid pin cannot silently fall through to another device.
            status = "invalid"
            p = {"kind": "invalid"}

        if r["material_digest"] != scope.material_digest or r["type"] not in OPTIONS.get(
            code, {}
        ).get("types", []):
            status = "invalid"
        entry["binding"] = {
            "id": str(r["request_id"]),
            "profile": p,
            "status": status,
            "submitted_by": r["actor_id"],
            "review_note": r["note"],
            "approved_at": r["approved_at"],
            "sampled_at": r["sampled_at"],
        }
        if r["sample_id"]:
            entry["sample"] = {**decode_jsonb(r["sample"], {}), "id": str(r["sample_id"])}
    resolve_modes(stored)
    return True


def resolve_modes(stored):

    for code, entry in stored.items():
        approved = entry.get("binding", {}).get("status") == "approved"
        entry["mode"] = effective_mode(code, entry["mode"], approved)


def public_binding(tenant, entry):
    b = entry.get("binding")
    if b and b["profile"]["kind"] == "signed":
        return {**b, "key_ready": bool(_key(tenant, b["profile"]["device_id"]))}
    return b


def _sample(req, scope, b, entry, now):
    p = b["profile"]
    if p["kind"] != "signed" or b["status"] != "approved" or entry["mode"] != "auto":
        raise HTTPException(409, "connector_not_active")
    key = _key(scope.tenant_id, p["device_id"])
    if not key:
        raise HTTPException(503, "connector_key_unavailable")
    signed = {
        **req.model_dump(mode="json", exclude={"signature"}),
        "schema": "field_probe.v1",
        "tenant_id": str(scope.tenant_id),
        "device_id": p["device_id"],
        "channel": p["channel"],
        "raw_unit": p["raw_unit"],
    }
    blob = json.dumps(signed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if not hmac.compare_digest(hmac.digest(key, blob, "sha256").hex(), req.signature):
        raise HTTPException(403, "invalid_sensor_signature")
    try:
        at = datetime.fromisoformat(req.observed_at)
    except ValueError as exc:
        raise HTTPException(422, "invalid_device_time") from exc
    if (
        not (b["approved_at"] <= at <= now < datetime.fromisoformat(p["valid_until"]))
        or (now - at).total_seconds() > 60 * p["max_minutes"]
    ):
        raise HTTPException(422, "outside_connector_window")
    value = corrected(Calibration(**p["calibration"]), float(req.raw))
    return {
        "raw": req.raw,
        "value": value,
        "signature": req.signature,
        "observed_at": req.observed_at,
    }, at


def verified_sample(scope, code, entry, now):
    """Recheck the device signature at read time, including after key withdrawal."""
    b = entry["binding"]
    sample = entry.get("sample")
    if not sample:
        return {"status": "missing"}
    try:
        req = SignedSample(
            action="sample",
            request_id=sample["id"],
            binding_id=b["id"],
            field_id=scope.field_id,
            season_id=scope.season_id,
            code=code,
            signature=sample["signature"],
            observed_at=sample["observed_at"],
            raw=sample["raw"],
        )
        verified, at = _sample(req, scope, b, entry, now)
        if at != b["sampled_at"] or verified["value"] != sample["value"]:
            return {"status": "invalid"}
        from api.measurement_sources import checked

        return checked(code, {"value": verified["value"]}, at, now, "probe:" + sample["id"], "auto")
    except HTTPException as exc:
        if exc.status_code == 503:
            return {"status": "unavailable"}
        return {"status": "stale" if exc.detail == "outside_connector_window" else "invalid"}
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return {"status": "invalid"}


async def append(conn, scope, actor, req, entry, now, digest):
    action = req.action
    at = None
    if action == "bind":
        payload = _profile(req.code, req.profile, now)
        device = await conn.fetchval(
            """SELECT type FROM iot_devices WHERE tenant_id=$1::uuid
                AND field_id=$2 AND device_id=$3 FOR SHARE""",
            scope.tenant_id,
            scope.field_id,
            req.profile.device_id,
        )
        if device not in OPTIONS[req.code]["types"]:
            raise HTTPException(422, "connector_device_mismatch")
    else:
        b = entry.get("binding")
        if not b or b["id"] != str(req.binding_id):
            raise HTTPException(409, "binding_changed")
        if action == "review_binding":
            if b["status"] != "pending":
                raise HTTPException(409, "binding_not_pending")
            if b["submitted_by"].strip().casefold() == actor.strip().casefold():
                raise HTTPException(403, "independent_calibration_review_required")
            if req.decision == "approved":
                _profile(
                    req.code, Profile(**{k: v for k, v in b["profile"].items() if k != "kind"}), now
                )
            payload = {"decision": req.decision, "review_note": req.review_note}
        elif action == "sample":
            payload, at = _sample(req, scope, b, entry, now)
        else:
            payload = {}
    seq = await conn.fetchval(
        """INSERT INTO field_connector_events
        (tenant_id,field_id,farm_id,season_id,material_digest,code,request_id,request_digest,actor_id,
        action,binding_id,payload,observed_at)
        VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13)
        ON CONFLICT DO NOTHING RETURNING event_seq""",
        scope.tenant_id,
        scope.field_id,
        scope.farm_id,
        scope.season_id,
        scope.material_digest,
        req.code,
        req.request_id,
        digest,
        actor,
        action,
        getattr(req, "binding_id", None),
        json.dumps(payload, allow_nan=False),
        at,
    )
    if seq is None:
        raise HTTPException(409, "connector_request_conflict")
