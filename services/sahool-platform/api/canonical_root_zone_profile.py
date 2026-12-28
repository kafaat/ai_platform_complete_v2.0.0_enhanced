"""Canonical M2.2 root-zone hydraulic truth.

Combines a governed soil hydraulic profile with an explicit crop root policy.
No generic texture or root-depth fallback is eligible for operational control.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from core.crop_intelligence.roots import build_root_state
from core.salinity_policy import root_zone_ece

from api.connection_lease import released
from api.lab_store import ECE_EXTRACTION_METHOD, soil_ece_evidence
from api.soil_hydraulic_client import get_soil_hydraulic_profile
from shared.contracts.soil.moisture_policy import FUTURE_SKEW_TOLERANCE_S

SCHEMA_VERSION = "canonical_root_zone_profile.v1"
PRODUCT_VERSION = "root-zone-hydraulics/1.2.1"
MAX_PROFILE_AGE_DAYS = 730.0
_DEPTH_TOLERANCE_CM = 1e-6


def _utc_instant(text: str) -> datetime:
    """An ISO stamp in UTC; without an offset it is read as UTC, never as the server's zone.

    Raises ``ValueError`` when unreadable and ``OverflowError`` for a stamp whose UTC instant
    falls outside the calendar (year 1 with a positive offset).
    """
    parsed = datetime.fromisoformat(text)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _hydraulic_value(node: Any) -> tuple[float | None, str | None, float | None]:
    if not isinstance(node, dict):
        return None, None, None
    return (
        _number(node.get("value")),
        str(node.get("origin") or "unknown"),
        _number(node.get("confidence")),
    )


@dataclass(frozen=True)
class CanonicalRootZoneProfile:
    schema_version: str
    product_version: str
    tenant_id: str
    field_id: str
    season_id: str
    crop: str
    root_policy_id: str
    root_policy_version: str
    soil_hydraulic_profile_id: str
    source_soil_profile_hash: str
    generated_at: str
    effective_at: str
    root_depth_m: float
    effective_root_zone_m: float
    taw_mm: float
    raw_fraction: float
    raw_mm: float
    root_zone_refill_cap_mm: float
    field_capacity_weighted: float
    wilting_point_weighted: float
    available_water_capacity_weighted: float
    infiltration_mm_h: float | None
    ksat_mm_h: float | None
    soil_ec_ds_m: float | None
    layer_contributions: list[dict[str, Any]]
    evidence: dict[str, Any]
    quality_status: str
    operational_eligible: bool
    limitations: list[str]
    profile_digest: str
    # Policy specificity provenance: the exact variety string of the selected
    # crop_root_policies row ('' = generic crop policy). Without it the snapshot
    # alone cannot prove whether policy_id was variety-specific or generic.
    root_policy_variety: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_canonical_root_zone_profile(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    crop: str,
    phenology_progress: float | None,
    raw_fraction: float,
    root_policy: dict[str, Any],
    soil_profile: dict[str, Any],
    soil_ec_ds_m: float | None = None,
    now: datetime | None = None,
    soil_ec_evidence: dict[str, Any] | None = None,
    soil_ece_layers: list[dict[str, Any]] | None = None,
    surface_status: str | None = None,
) -> CanonicalRootZoneProfile | dict[str, Any]:
    """Build the canonical profile or return a fail-closed blocked payload.

    ``soil_ece_layers`` (``soil_ece_evidence``): the root zone's salinity is their depth-weighted
    mean over this crop's current rooting depth, None while a part of it is not measured."""
    now = now or datetime.now(UTC)
    if not isinstance(soil_profile, dict) or not soil_profile.get("executable"):
        return {"status": "blocked", "reason": "soil_hydraulic_profile_not_executable"}
    layers = soil_profile.get("layers")
    if not isinstance(layers, list) or not layers:
        return {"status": "blocked", "reason": "soil_hydraulic_layers_missing"}

    root_state = build_root_state(
        phenology_progress=phenology_progress,
        initial_depth_m=root_policy.get("initial_depth_m"),
        maximum_depth_m=root_policy.get("maximum_depth_m"),
        effective_fraction=root_policy.get("effective_fraction", 0.8),
        policy_version=root_policy.get("policy_version"),
        source_ids=root_policy.get("evidence_ids") or [],
    )
    if root_state.get("status") != "available":
        return {"status": "blocked", "reason": "validated_root_policy_and_phenology_required"}

    p = _number(raw_fraction)
    if p is None or not 0 < p <= 1:
        return {"status": "blocked", "reason": "invalid_raw_fraction"}

    root_depth_m = float(root_state["current_depth_m"])
    root_depth_cm = root_depth_m * 100.0
    taw_mm = 0.0
    weighted_fc = 0.0
    weighted_wp = 0.0
    weighted_awc = 0.0
    total_depth_cm = 0.0
    contributions: list[dict[str, Any]] = []
    limitations: list[str] = []
    infiltration_candidates: list[float] = []
    ksat_candidates: list[float] = []
    measured_core = True

    # The root zone must be tiled by the layers exactly once: each included
    # layer starts where the previous one ended, from the surface down to the
    # root depth. Summing thicknesses alone lets overlapping layers double-count
    # storage (0-50 + 20-60 cm inflates TAW by 50 %) and lets an overlap mask
    # an uncovered depth (0-30 + 20-50 cm "covers" 60 cm). Fail closed on both.
    covered_to_cm = 0.0
    if any(not isinstance(layer, dict) for layer in layers):
        return {"status": "blocked", "reason": "invalid_soil_layer_geometry"}
    for layer in sorted(layers, key=lambda x: _number(x.get("depth_from_cm")) or 0):
        if covered_to_cm >= root_depth_cm - _DEPTH_TOLERANCE_CM:
            break
        top = _number(layer.get("depth_from_cm"))
        bottom = _number(layer.get("depth_to_cm"))
        if top is None or bottom is None or bottom <= top:
            return {"status": "blocked", "reason": "invalid_soil_layer_geometry"}
        if top >= root_depth_cm:
            continue
        if top < covered_to_cm - _DEPTH_TOLERANCE_CM:
            return {"status": "blocked", "reason": "soil_layers_overlap_in_root_zone"}
        if top > covered_to_cm + _DEPTH_TOLERANCE_CM:
            return {"status": "blocked", "reason": "soil_profile_depth_gap_in_root_zone"}
        covered_to_cm = bottom
        included_cm = min(bottom, root_depth_cm) - top
        if included_cm <= 0:
            continue

        fc, fc_origin, fc_conf = _hydraulic_value(layer.get("field_capacity"))
        wp, wp_origin, wp_conf = _hydraulic_value(layer.get("wilting_point"))
        cf, _, _ = _hydraulic_value(layer.get("coarse_fragments"))
        infiltration, inf_origin, inf_conf = _hydraulic_value(layer.get("infiltration"))
        ksat, ks_origin, ks_conf = _hydraulic_value(layer.get("ksat"))
        if fc is None or wp is None or not 0 <= wp < fc <= 0.8:
            return {"status": "blocked", "reason": "invalid_field_capacity_or_wilting_point"}
        coarse_fraction = max(0.0, min(0.95, (cf or 0.0) / 100.0))
        awc = (fc - wp) * (1.0 - coarse_fraction)
        layer_taw = 10.0 * included_cm * awc
        taw_mm += layer_taw
        weighted_fc += fc * included_cm
        weighted_wp += wp * included_cm
        weighted_awc += awc * included_cm
        total_depth_cm += included_cm
        if infiltration is not None and infiltration > 0:
            infiltration_candidates.append(infiltration)
        if ksat is not None and ksat > 0:
            ksat_candidates.append(ksat)
        if fc_origin != "measured" or wp_origin != "measured":
            measured_core = False
        contributions.append(
            {
                "depth_from_cm": top,
                "depth_to_cm": bottom,
                "included_depth_cm": round(included_cm, 3),
                "field_capacity": fc,
                "wilting_point": wp,
                "coarse_fragments_pct": cf or 0.0,
                "available_water_capacity": round(awc, 6),
                "taw_contribution_mm": round(layer_taw, 4),
                "origins": {"field_capacity": fc_origin, "wilting_point": wp_origin},
                "confidence": {"field_capacity": fc_conf, "wilting_point": wp_conf},
            }
        )

    if total_depth_cm + 1e-6 < root_depth_cm:
        return {"status": "blocked", "reason": "soil_profile_does_not_cover_root_depth"}
    if taw_mm <= 0:
        return {"status": "blocked", "reason": "non_positive_taw"}

    generated_raw = soil_profile.get("generated_at")
    profile_age_days = None
    if generated_raw:
        try:
            generated = _utc_instant(str(generated_raw))
            profile_age_days = (now - generated).total_seconds() / 86400.0
            if -FUTURE_SKEW_TOLERANCE_S / 86400.0 <= profile_age_days < 0:
                profile_age_days = 0.0  # two services' clocks, not a date in the future
            if profile_age_days < 0:
                limitations.append("soil hydraulic profile timestamp in future")
            if profile_age_days > MAX_PROFILE_AGE_DAYS:
                limitations.append("soil hydraulic profile is stale")
        except (ValueError, OverflowError):
            limitations.append("soil hydraulic profile timestamp invalid")
    else:
        limitations.append("soil hydraulic profile timestamp missing")

    infiltration_mm_h = min(infiltration_candidates) if infiltration_candidates else None
    ksat_mm_h = min(ksat_candidates) if ksat_candidates else None
    if infiltration_mm_h is None:
        limitations.append("field infiltration measurement missing")
    if ksat_mm_h is None:
        limitations.append("ksat measurement missing")
    if not measured_core:
        limitations.append("field capacity or wilting point includes pedotransfer evidence")

    if soil_ece_layers is not None:
        # Never fill a missing ECe depth with ECw, another extract or a surface scalar.
        verified = [
            row
            for row in soil_ece_layers
            if row.get("accepted") is True
            and row.get("ece") is True
            and row.get("current") is True
            and row.get("extraction_method") == ECE_EXTRACTION_METHOD
            and row.get("analyte") == "ec_dsm"
            and row.get("evidence_ref")
            and _number(row.get("value")) is not None
            and row["value"] >= 0
        ]
        soil_ec_evidence = root_zone_ece(verified, root_depth_cm)
        soil_ec_evidence["samples"] = [
            {
                "evidence_ref": row["evidence_ref"],
                "sampled_on": str(row["sampled_on"]) if row.get("sampled_on") else None,
                "depth_from_cm": float(row["depth_from_cm"]),
                "depth_to_cm": float(row["depth_to_cm"]),
                "zone_id": row.get("zone_id"),
                "ece_ds_m": row["value"],
            }
            for row in verified
            if row["evidence_ref"] in soil_ec_evidence["evidence_refs"]
        ]
        if surface_status in {"conflicting", "other_extract", "unverified"}:
            soil_ec_evidence.update(ece=None, surface_status=surface_status)
            limitations.append("surface ECe requires review")
        soil_ec_ds_m = soil_ec_evidence["ece"]
    soil_ec = _number(soil_ec_ds_m)
    raw_mm = taw_mm * p
    # Root-zone-only refill cap. This is deliberately not named a final
    # safe irrigation event: equipment, runoff, slope and wind remain
    # downstream constraints owned by CanonicalSprinklerRunoffCapability.
    root_zone_refill_cap_mm = raw_mm
    operational = (
        measured_core
        and infiltration_mm_h is not None
        and profile_age_days is not None
        and 0 <= profile_age_days <= MAX_PROFILE_AGE_DAYS
    )
    quality = "verified" if operational else "degraded"
    effective_at = str(generated_raw or now.isoformat())
    base = {
        "schema_version": SCHEMA_VERSION,
        "product_version": PRODUCT_VERSION,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "crop": crop,
        "root_policy_id": str(root_policy.get("policy_id") or ""),
        "root_policy_version": str(root_policy.get("policy_version") or ""),
        "root_policy_variety": None
        if root_policy.get("variety") is None
        else str(root_policy.get("variety")),
        "soil_hydraulic_profile_id": str(soil_profile.get("profile_id") or ""),
        "source_soil_profile_hash": str(soil_profile.get("source_soil_profile_hash") or ""),
        "generated_at": now.isoformat(),
        "effective_at": effective_at,
        "root_depth_m": round(root_depth_m, 4),
        "effective_root_zone_m": round(float(root_state["effective_root_zone_m"]), 4),
        "taw_mm": round(taw_mm, 4),
        "raw_fraction": round(p, 4),
        "raw_mm": round(raw_mm, 4),
        "root_zone_refill_cap_mm": round(root_zone_refill_cap_mm, 4),
        "field_capacity_weighted": round(weighted_fc / total_depth_cm, 6),
        "wilting_point_weighted": round(weighted_wp / total_depth_cm, 6),
        "available_water_capacity_weighted": round(weighted_awc / total_depth_cm, 6),
        "infiltration_mm_h": None if infiltration_mm_h is None else round(infiltration_mm_h, 4),
        "ksat_mm_h": None if ksat_mm_h is None else round(ksat_mm_h, 4),
        "soil_ec_ds_m": soil_ec,
        "layer_contributions": contributions,
        "evidence": {
            "soil_hydraulic_profile": str(soil_profile.get("profile_id") or ""),
            "source_soil_profile_hash": str(soil_profile.get("source_soil_profile_hash") or ""),
            "root_policy_evidence_ids": list(root_policy.get("evidence_ids") or []),
            "root_state_evidence_ids": list(root_state.get("evidence_ids") or []),
            "soil_profile_age_days": None
            if profile_age_days is None
            else round(profile_age_days, 2),
            "root_zone_refill_cap_semantics": "readily_available_water_refill_cap",
            **({"soil_ec": dict(soil_ec_evidence)} if soil_ec_evidence else {}),
        },
        "quality_status": quality,
        "operational_eligible": operational,
        "limitations": limitations,
    }
    return CanonicalRootZoneProfile(**base, profile_digest=_digest(base))


def _stored_instant(value: str, *, fallback: str) -> datetime:
    """The instant bound to ``timestamptz``: asyncpg takes a ``datetime``, never its text.

    An unreadable stamp from soil-service is already named in the profile's limitations and makes
    it non-operational; the row then carries the evaluation time instead of failing the field.
    """
    try:
        return _utc_instant(value)
    except (ValueError, OverflowError):
        return _utc_instant(fallback)


async def persist_canonical_root_zone_profile(conn, profile: CanonicalRootZoneProfile) -> None:
    """Persist an immutable, tenant-scoped snapshot for evidence and replay."""
    payload = profile.to_dict()
    profile_id = f"rzp_{profile.profile_digest[:24]}"
    await conn.execute(
        "INSERT INTO canonical_root_zone_profiles("
        "root_zone_profile_id,tenant_id,field_id,season_id,soil_hydraulic_profile_id,"
        "source_soil_profile_hash,root_policy_id,effective_at,quality_status,"
        "operational_eligible,root_depth_m,effective_root_zone_m,taw_mm,raw_fraction,"
        "raw_mm,infiltration_mm_h,ksat_mm_h,soil_ec_ds_m,profile_digest,payload) "
        "VALUES($1,$2::uuid,$3,$4,$5,$6,$7::uuid,$8::timestamptz,$9,$10,$11,$12,$13,$14,"
        "$15,$16,$17,$18,$19,$20::jsonb) ON CONFLICT(tenant_id,field_id,season_id,profile_digest) DO NOTHING",
        profile_id,
        profile.tenant_id,
        profile.field_id,
        profile.season_id,
        profile.soil_hydraulic_profile_id,
        profile.source_soil_profile_hash,
        profile.root_policy_id,
        _stored_instant(profile.effective_at, fallback=profile.generated_at),
        profile.quality_status,
        profile.operational_eligible,
        profile.root_depth_m,
        profile.effective_root_zone_m,
        profile.taw_mm,
        profile.raw_fraction,
        profile.raw_mm,
        profile.infiltration_mm_h,
        profile.ksat_mm_h,
        profile.soil_ec_ds_m,
        profile.profile_digest,
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str),
    )


async def resolve_canonical_root_zone_profile(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    crop: str,
    phenology_progress: float | None,
    raw_fraction: float,
    variety: str | None = None,
) -> CanonicalRootZoneProfile | dict[str, Any]:
    """Resolve governed soil hydraulics and root policy for operational consumers.

    Policy resolution is deliberately two-tiered and fail-closed:
      1. validated, currently-effective policy for the exact requested variety;
      2. validated, currently-effective generic crop policy (``variety=''``);
      3. blocked when neither exists.

    An exact variety policy always wins over the generic crop policy, independent of
    ``valid_from`` recency between the two tiers.
    """
    requested_variety = (variety or "").strip()
    policy = None

    if requested_variety:
        policy = await conn.fetchrow(
            "SELECT policy_id, initial_depth_m, maximum_depth_m, effective_fraction, "
            "policy_version, evidence_ids, variety FROM crop_root_policies "
            "WHERE tenant_id=$1::uuid AND crop_id=$2 AND variety=$3 "
            "AND status='validated' "
            "AND valid_from <= now() AND (valid_to IS NULL OR valid_to > now()) "
            "ORDER BY valid_from DESC LIMIT 1",
            tenant_id,
            crop,
            requested_variety,
        )

    if policy is None:
        policy = await conn.fetchrow(
            "SELECT policy_id, initial_depth_m, maximum_depth_m, effective_fraction, "
            "policy_version, evidence_ids, variety FROM crop_root_policies "
            "WHERE tenant_id=$1::uuid AND crop_id=$2 AND variety='' "
            "AND status='validated' "
            "AND valid_from <= now() AND (valid_to IS NULL OR valid_to > now()) "
            "ORDER BY valid_from DESC LIMIT 1",
            tenant_id,
            crop,
        )

    if policy is None:
        return {"status": "blocked", "reason": "validated_crop_root_policy_missing"}
    policy = dict(policy)
    if isinstance(policy.get("evidence_ids"), str):  # asyncpg returns jsonb as its text
        policy["evidence_ids"] = json.loads(policy["evidence_ids"])
    async with released(conn):  # PERF-09: no pooled connection is held across this HTTP call
        soil_profile = await get_soil_hydraulic_profile(tenant_id=tenant_id, field_id=field_id)
    if soil_profile is None:
        return {"status": "blocked", "reason": "governed_soil_hydraulic_profile_missing"}
    # W1-03: ECe المعتمَدة لكلّ عمق من المخزن القانونيّ (lab_store)، تُوزَن على عمق الجذور؛ غيابُ
    # القياس لجزءٍ منه ⇒ None (لا صفر، ولا ملوحةُ السطح بدلها).
    salinity = await soil_ece_evidence(conn, field_id=field_id, tenant_id=tenant_id)
    profile = build_canonical_root_zone_profile(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        crop=crop,
        phenology_progress=phenology_progress,
        raw_fraction=raw_fraction,
        root_policy=dict(policy),
        soil_profile=soil_profile,
        soil_ece_layers=salinity["layers"],
        surface_status=salinity.get("surface_status"),
    )
    if isinstance(profile, CanonicalRootZoneProfile):
        from api.water_ledger_inputs import measured_root_storage

        storage = await measured_root_storage(
            conn,
            tenant_id=tenant_id,
            field_id=field_id,
            root_depth_cm=round(profile.root_depth_m * 100, 6),
            now=_utc_instant(profile.generated_at),
        )
        snapshot = profile.to_dict()
        del snapshot["profile_digest"]
        snapshot["evidence"]["measured_storage"] = storage
        profile = CanonicalRootZoneProfile(**snapshot, profile_digest=_digest(snapshot))
        await persist_canonical_root_zone_profile(conn, profile)
    return profile
