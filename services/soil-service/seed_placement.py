"""How deep the seed was found: one door for a person's own measurement.

It says what an operation did, not what the soil is: it never enters a soil profile. The platform
proves the field, the farm and the season before it forwards the request, and names the signed-in
person in ``X-Actor-Id``; whatever the request itself says about who measured is not taken.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime, timedelta

import soil_store

from shared.contracts.soil import SoilObservation, SoilObservationSource
from shared.contracts.soil.observation import OBSERVATION_CLOCK_SKEW_TOLERANCE_S

PROCEDURE = "manual-seed-placement.v1"
SURFACE_REFERENCE = "finished_mineral_soil_surface"
CUSTODY = "authenticated_operator_report_unverified"
#: The deepest value the platform's reader takes as a depth.
MAX_DEPTH_MM = 300
_MAX_TEXT = 200
#: What ``soil_observations`` keeps of these.
_COLUMNS = {"zone_id": 128, "calibration_id": 160}
_MAX_SAMPLE = 160
#: No sown season is this long: an older time is a typing mistake.
MAX_AGE = timedelta(days=400)
_OPTIONAL_CLAIMS = ("plot_id", "evidence_ref")


def _text(value, name: str, limit: int = _MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"placement_{name}_required")
    return value.strip()


def _storable(value) -> bool:
    """PostgreSQL keeps neither a NUL nor half of a surrogate pair."""
    if isinstance(value, dict):
        return all(_storable(k) and _storable(v) for k, v in value.items())
    if isinstance(value, list):
        return all(map(_storable, value))
    return not (isinstance(value, str) and re.search("[\x00\ud800-\udfff]", value))


def placement_record(
    observation: SoilObservation, actor_id: str, *, now: datetime
) -> SoilObservation:
    """The row to store, with who, when and which season bound by the service."""
    try:
        storable = _storable(observation.model_dump(mode="python"))
    except RecursionError:  # a claim nested deeper than any real one
        storable = False
    if not storable:
        raise ValueError("placement_text_invalid")
    claims = observation.provenance
    season_id = _text(claims.get("season_id"), "season_id")
    sample_id = _text(observation.source_id, "sample_id", _MAX_SAMPLE)
    columns = {
        name: _text(getattr(observation, name), name, limit)
        for name, limit in _COLUMNS.items()
        if getattr(observation, name) is not None
    }
    if (
        observation.source_type != SoilObservationSource.FIELD
        or observation.procedure_id != PROCEDURE
        or claims.get("surface_reference") != SURFACE_REFERENCE
    ):
        raise ValueError("placement_method_not_declared")
    value, unit = observation.value, observation.unit
    if isinstance(value, bool) or not isinstance(value, (int, float)) or unit not in {"mm", "cm"}:
        raise ValueError("placement_value_or_unit_invalid")
    depth_mm = round(float(value) * (10 if unit == "cm" else 1), 3)
    top, bottom = observation.depth_from_cm, observation.depth_to_cm
    # The contract's default band is 0-30 cm: a band nobody said is not where the seed was looked for.
    if not {"depth_from_cm", "depth_to_cm"} <= observation.model_fields_set:
        raise ValueError("placement_sample_band_required")
    if not all(math.isfinite(n) for n in (depth_mm, top, bottom)):
        raise ValueError("placement_value_or_unit_invalid")
    top_mm, bottom_mm = round(top * 10, 3), round(bottom * 10, 3)  # 0.57 * 10 is below 5.7
    if not 0 <= top_mm <= depth_mm <= bottom_mm <= MAX_DEPTH_MM:
        raise ValueError("placement_outside_sample_band")
    # The table keeps two decimals of a centimetre; a rounded band could leave the value outside it.
    if round(top, 2) != top or round(bottom, 2) != bottom:
        raise ValueError("placement_sample_band_too_precise")
    observed = observation.observed_at
    if observed.tzinfo is None:
        raise ValueError("placement_time_without_zone")
    if observed - now > timedelta(seconds=OBSERVATION_CLOCK_SKEW_TOLERANCE_S):
        raise ValueError("placement_time_in_the_future")
    if now - observed > MAX_AGE:
        raise ValueError("placement_time_too_old")
    provenance = {
        "season_id": season_id,
        "surface_reference": SURFACE_REFERENCE,
        "observer_id": actor_id,
        "custody_status": CUSTODY,
        "physical_verification": False,
        **{k: _text(claims[k], k) for k in _OPTIONAL_CLAIMS if claims.get(k) is not None},
    }
    # One sample of a season is one record, whoever sends it and however often.
    identity = hashlib.sha256(
        json.dumps(
            [observation.tenant_id, observation.field_id, season_id, sample_id],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    return observation.model_copy(
        update={
            "observation_id": f"sob_{identity[:32]}",
            "idempotency_key": f"seed-placement:{identity}",
            "source_id": sample_id,
            "value": depth_mm,
            "unit": "mm",
            "observed_at": observed.astimezone(UTC),
            "received_at": now,
            "provenance": provenance,
            **columns,
        }
    )


async def record(pool, observation: SoilObservation, actor_id: str) -> dict[str, object]:
    """Store the measurement once. The same sample with another content is a conflict; a wrong
    entry is corrected by a new sample that names the one it replaces, in the same season."""
    row = placement_record(observation, actor_id, now=datetime.now(UTC))
    async with soil_store.tenant_transaction(pool, row.tenant_id) as conn:
        # Two sends of one sample at once: the second waits, then finds the first's row. The
        # insert forgives a repeated key, not a repeated row id, and here both repeat together.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", row.idempotency_key
        )
        if row.supersedes_observation_id and not await conn.fetchval(
            "SELECT 1 FROM soil_observations WHERE tenant_id=$1::uuid AND observation_id=$2"
            " AND field_id=$3 AND property=$4 AND provenance->>'season_id'=$5",
            row.tenant_id,
            row.supersedes_observation_id,
            row.field_id,
            soil_store.SEED_PLACEMENT_PROPERTY,
            row.provenance["season_id"],
        ):
            raise soil_store.SoilIngestConflict("placement_correction_of_another_season")
        inserted = await soil_store.persist_observation_in_transaction(conn, row)
        # A sample already recorded corrects nothing by being sent again: said, not swallowed.
        if (
            not inserted
            and row.supersedes_observation_id
            and not await conn.fetchval(
                "SELECT 1 FROM soil_observation_supersessions WHERE tenant_id=$1::uuid"
                " AND superseded_observation_id=$2 AND replacement_observation_id=$3",
                row.tenant_id,
                row.supersedes_observation_id,
                row.observation_id,
            )
        ):
            raise soil_store.SoilIngestConflict("placement_sample_already_recorded")
    if not inserted:
        stored = await soil_store.load_observation_by_key(pool, row.tenant_id, row.idempotency_key)
        claims = stored["provenance"] if stored else None
        claims = json.loads(claims) if isinstance(claims, str) else claims
        if claims != row.provenance or not soil_store.stored_observation_matches(stored, row):
            raise soil_store.SoilIngestConflict("placement_sample_already_recorded")
    return {
        "status": "created" if inserted else "duplicate",
        "observation_id": row.observation_id,
        "custody_status": CUSTODY,
        "physical_verification": False,
        "operational_eligible": False,
    }
