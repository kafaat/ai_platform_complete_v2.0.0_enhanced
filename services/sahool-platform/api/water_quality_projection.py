"""Optional water-only observation. No crop threshold or agronomic action is inferred."""

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from api.canonical_salinity_state import WaterQualityEvidence, build_canonical_salinity_state
from api.idempotency import request_digest
from api.irrigation_source_binding import resolve_active_bindings
from api.persisted_canonical_repositories import _EMIT_PROJECTION_SQL, decode_jsonb

PRODUCER = "water_quality_sample.record.v1"


def _claim(source):
    scope = {key: source[key] for key in ("tenant_id", "field_id", "season_id")}
    water = source["water_quality"]
    digest = request_digest(source)
    state = build_canonical_salinity_state(
        **scope,
        as_of=datetime.fromisoformat(source["recorded_at"]),
        crop_id=source["crop_id"],
        cultivar_id=source["cultivar_id"],
        phenology_stage="unknown",
        soil=None,
        drainage=None,
        tolerance=None,
        water=WaterQualityEvidence(
            ecw_dsm=float(water["ec_ds_m"]),
            sampled_at=datetime.fromisoformat(water["sampled_at"]),
            evidence_digest=digest,
            sar=water.get("sar"),
            chloride_mg_l=water.get("chloride_mg_l"),
            boron_mg_l=water.get("boron_mg_l"),
            rsc_meq_l=water.get("rsc_meq_l"),
        ),
    )
    evidence = dict(
        **scope,
        evidence_id=f"water-quality:{source['sample_id']}:{scope['field_id']}",
        evidence_type="water_quality",
        observed_at=water["sampled_at"],
        evidence_digest=digest,
        payload=source,
    )
    return str(uuid5(NAMESPACE_URL, f"{PRODUCER}:{digest}")), asdict(state), [evidence]


def validate_water_claim(request_id, claim, evidence):
    """Recompute the producer's immutable snapshot, even if a later sample has arrived."""
    if any(e.get("payload", {}).get("producer") == PRODUCER for e in evidence):
        expected, state, rows = _claim(evidence[0]["payload"])
        if (
            str(request_id) != expected
            or rows != evidence
            or json.loads(json.dumps(state)) != claim
        ):
            raise ValueError("WATER_CLAIM_MISMATCH")


async def enqueue_water_projection(conn, tenant_id, field_id, sample):
    """Called inside the original farm-scoped command and its idempotency boundary."""
    if (
        os.getenv("SAHOOL_WATER_QUALITY_PROJECTIONS") != "1"
        or not field_id
        or sample.get("already_approved")
        or not sample["decision_grade"]
        or sample["pending_second_approval"]
    ):
        return sample

    def skip(reason):
        return {**sample, "projection": {"status": "not_applicable", "reason": reason}}

    from shared.agronomy.agronomic_settings import enabled_links

    if not (await enabled_links(conn, tenant_id, field_id, ["salinity"]))["salinity"]:
        return skip("farm_link_disabled")
    at = datetime.fromisoformat(sample["created_at"]).astimezone(UTC)
    seasons = await conn.fetch(
        "SELECT season_id,crops,cultivar,sowing_date,season_end FROM seasons "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active' LIMIT 2 FOR SHARE",
        tenant_id,
        field_id,
    )
    if len(seasons) != 1:
        return skip("single_active_season_required")
    season = seasons[0]
    crops = decode_jsonb(season["crops"], [])
    if (
        not isinstance(crops, list)
        or len(crops) != 1
        or not isinstance(crops[0], str)
        or not crops[0].strip()
    ):
        return skip("single_crop_required")
    sampled = datetime.fromisoformat(sample["sampled_at"]).astimezone(UTC)
    if (
        not season["sowing_date"]
        or sampled.date() < season["sowing_date"]
        or sampled > at
        or (season["season_end"] and at.date() > season["season_end"])
    ):
        return skip("sample_outside_season")
    bindings = await resolve_active_bindings(conn, field_id, now=at)
    if len(bindings) != 1:
        return skip("single_source_required")
    binding = bindings[0]
    water = binding["water_quality"]
    if (
        binding["water_quality_sample_id"] != sample["sample_id"]
        or binding["water_source_id"] != sample["water_source_id"]
        or not water
        or water.get("ec_ds_m") is None
        or any(binding.get(k + "_hazard_present") for k in ("late", "unvalidated", "pending"))
    ):
        return skip("current_approved_conductivity_required")

    season_id = season["season_id"]
    request_id, state, evidence = _claim(
        dict(
            producer=PRODUCER,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            crop_id=crops[0].strip(),
            cultivar_id=season["cultivar"],
            recorded_at=at.isoformat(),
            water_source_id=sample["water_source_id"],
            sample_id=sample["sample_id"],
            water_quality=water,
        )
    )
    await conn.execute(
        "INSERT INTO canonical_projection_requests "
        "(request_id, tenant_id, projection_type, field_id, season_id, canonical_payload, evidence_payload) "
        "VALUES ($1::uuid,$2::uuid,'salinity',$3,$4,$5::jsonb,$6::jsonb)",
        request_id,
        tenant_id,
        field_id,
        season_id,
        json.dumps(state),
        json.dumps(evidence),
    )
    event_id = await conn.fetchval(
        _EMIT_PROJECTION_SQL,
        "agronomy.projection.requested",
        field_id,
        UUID(tenant_id),
        json.dumps({"request_id": request_id}),
        None,
        at,
    )
    if not event_id:
        raise RuntimeError("projection request has no outbox event")
    return {**sample, "projection": {"request_id": request_id, "event_id": str(event_id)}}
