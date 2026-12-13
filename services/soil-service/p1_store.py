"""Tenant-scoped persistence for governed P1 products."""

from __future__ import annotations

import json

from jsonb_values import decode_jsonb_object


async def _tenant(conn, tenant_id):
    await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant_id)


class SpatialEvidenceConflict(ValueError):
    """A spatial product or its observation is bound to different evidence."""


def _spatial_payload(row):
    try:
        payload = decode_jsonb_object(row["payload"])
    except (TypeError, ValueError) as exc:
        raise SpatialEvidenceConflict("invalid spatial product payload") from exc
    if payload is None or any(
        payload.get(key) != row[key]
        for key in ("product_id", "tenant_id", "field_id", "dataset_version", "geometry_hash")
    ):
        raise SpatialEvidenceConflict("spatial product identity mismatch")
    return payload


async def save_spatial_in_transaction(conn, p):
    """Preserve the product and its evidence identity on exact retries."""
    await _tenant(conn, p.tenant_id)
    content = p.model_dump(mode="json")
    row = await conn.fetchrow(
        """INSERT INTO soil_spatial_products(product_id,tenant_id,field_id,product_type,dataset_version,geometry_hash,payload)
           VALUES($1,$2,$3,'soilgrids_polygon',$4,$5,$6::jsonb) ON CONFLICT DO NOTHING
           RETURNING product_id,tenant_id,field_id,dataset_version,geometry_hash,payload""",
        p.product_id,
        p.tenant_id,
        p.field_id,
        p.dataset_version,
        p.geometry_hash,
        json.dumps(content),
    )
    if row is None:
        row = await conn.fetchrow(
            """SELECT product_id,tenant_id,field_id,dataset_version,geometry_hash,payload
               FROM soil_spatial_products WHERE tenant_id=$1 AND field_id=$2
               AND product_type='soilgrids_polygon' AND dataset_version=$3 AND geometry_hash=$4
               FOR SHARE""",
            p.tenant_id,
            p.field_id,
            p.dataset_version,
            p.geometry_hash,
        )
    if row is None:
        raise SpatialEvidenceConflict("spatial product identity unavailable")
    stored = _spatial_payload(row)
    if stored != {**content, "product_id": row["product_id"]}:
        raise SpatialEvidenceConflict("spatial product content differs from original")
    return row["product_id"]


async def save_spatial(pool, p):
    async with pool.acquire() as c:
        async with c.transaction():
            return await save_spatial_in_transaction(c, p)


def spatial_observations(payload, pid):
    """Derive the same observation identity on ingestion and owner readback."""
    import hashlib

    from shared.contracts.soil import SoilObservation, SoilObservationQuality, SoilObservationSource

    t, field_id = payload.tenant_id, payload.field_id
    for lyr in payload.layers:
        legacy_key = (
            f"soilgrids:{payload.dataset_version}:{payload.geometry_hash}:"
            f"{lyr.property}:{lyr.depth_from_cm}:{lyr.depth_to_cm}"
        )
        key = hashlib.sha256(
            json.dumps(
                [field_id, pid, lyr.property, lyr.depth_from_cm, lyr.depth_to_cm],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        o = SoilObservation(
            tenant_id=t,
            field_id=field_id,
            property=lyr.property,
            value=lyr.mean,
            unit=lyr.unit,
            depth_from_cm=lyr.depth_from_cm,
            depth_to_cm=lyr.depth_to_cm,
            observed_at=payload.generated_at,
            source_type=SoilObservationSource.SOILGRIDS,
            source_id=pid,
            quality_status=SoilObservationQuality.ACCEPTED,
            confidence=0.45,
            idempotency_key=f"soilgrids:v2:{key}",
            provenance={
                "dataset_version": payload.dataset_version,
                "geometry_hash": payload.geometry_hash,
                "product_id": pid,
                "uncertainty": {"p05": lyr.p05, "p95": lyr.p95, "native": lyr.uncertainty},
                "evidence_class": "modelled",
            },
        )
        yield o, legacy_key


async def read_spatial_observation(conn, observation, legacy_key):
    """Read and verify a projection without creating or changing evidence."""
    import soil_store

    rows = await conn.fetch(
        """SELECT observation_id,field_id,property,value_json,unit,depth_from_cm,depth_to_cm,
                  observed_at,source_type,source_id,provenance,quality_status,confidence
           FROM soil_observations WHERE tenant_id=$1::uuid AND field_id=$2
           AND idempotency_key IN ($3,$4)""",
        observation.tenant_id,
        observation.field_id,
        observation.idempotency_key,
        legacy_key,
    )
    if not rows:
        return None
    if len(rows) != 1:
        raise SpatialEvidenceConflict("ambiguous spatial observation")
    row = rows[0]
    if (
        not soil_store.stored_observation_matches(row, observation)
        or decode_jsonb_object(row["provenance"]) != observation.provenance
        or row["quality_status"] != observation.quality_status.value
        or float(row["confidence"]) != observation.confidence
    ):
        raise SpatialEvidenceConflict("spatial observation differs from original")
    return row["observation_id"]


async def persist_spatial_observation(conn, observation, legacy_key):
    """Return the persisted ID, including an exact same-field legacy projection."""
    import soil_store

    existing = await read_spatial_observation(conn, observation, legacy_key)
    if existing is not None:
        return existing
    if await soil_store.persist_observation_in_transaction(conn, observation):
        return observation.observation_id
    existing = await read_spatial_observation(conn, observation, legacy_key)
    if existing is None:
        raise SpatialEvidenceConflict("spatial observation identity unavailable")
    return existing


async def save_sampling(pool, p):
    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, p.tenant_id)
            await c.execute(
                "INSERT INTO soil_sampling_plans(plan_id,tenant_id,field_id,status,mode,payload) VALUES($1,$2,$3,$4,$5,$6::jsonb)",
                p.plan_id,
                p.tenant_id,
                p.field_id,
                p.status,
                p.mode,
                json.dumps(p.model_dump(mode="json")),
            )


async def approve_sampling(pool, tenant_id, plan_id, actor):
    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, tenant_id)
            row = await c.fetchrow(
                "UPDATE soil_sampling_plans SET status='approved',approved_by=$3,approved_at=now(),payload=jsonb_set(payload,'{status}','\"approved\"') WHERE tenant_id=$1 AND plan_id=$2 AND status='draft' RETURNING payload",
                tenant_id,
                plan_id,
                actor,
            )
            return decode_jsonb_object(row["payload"]) if row else None


class HydraulicEvidenceConflict(ValueError):
    """The stored hydraulic projection does not match its owner identity."""


def _hydraulic_payload(row):
    try:
        payload = decode_jsonb_object(row["payload"])
    except (TypeError, ValueError) as exc:
        raise HydraulicEvidenceConflict("invalid hydraulic projection payload") from exc
    if payload is None or any(
        payload.get(key) != row[column]
        for key, column in (
            ("profile_id", "hydraulic_profile_id"),
            ("tenant_id", "tenant_id"),
            ("field_id", "field_id"),
            ("source_soil_profile_hash", "source_soil_profile_hash"),
        )
    ):
        raise HydraulicEvidenceConflict("hydraulic projection identity mismatch")
    return payload


async def save_hydraulic(pool, p):
    """Keep the first projection for a snapshot, just as automatic projection does."""
    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, p.tenant_id)
            row = await c.fetchrow(
                """INSERT INTO soil_hydraulic_profiles(hydraulic_profile_id,tenant_id,field_id,source_soil_profile_hash,payload)
       VALUES($1,$2,$3,$4,$5::jsonb) ON CONFLICT(tenant_id,field_id,source_soil_profile_hash) DO NOTHING
       RETURNING hydraulic_profile_id,tenant_id,field_id,source_soil_profile_hash,payload""",
                p.profile_id,
                p.tenant_id,
                p.field_id,
                p.source_soil_profile_hash,
                json.dumps(p.model_dump(mode="json")),
            )
            if row is None:
                # A separate statement sees the concurrent winner under READ COMMITTED.
                row = await c.fetchrow(
                    """SELECT hydraulic_profile_id,tenant_id,field_id,source_soil_profile_hash,payload
       FROM soil_hydraulic_profiles
       WHERE tenant_id=$1 AND field_id=$2 AND source_soil_profile_hash=$3""",
                    p.tenant_id,
                    p.field_id,
                    p.source_soil_profile_hash,
                )
            if row is None:
                raise HydraulicEvidenceConflict("hydraulic projection unavailable after insert")
            return _hydraulic_payload(row)


async def project_hydraulic_in_transaction(conn, p) -> bool:
    """W1-04: the projection written beside a new soil snapshot, in the caller's transaction.

    One profile per ``(tenant, field, source_soil_profile_hash)``: a rebuild that lands on a
    hash already projected keeps the stored profile (and its id) instead of churning it, so the
    projection runs only when ``profile_hash`` changes. Returns whether a row was written.
    """
    await _tenant(conn, p.tenant_id)
    written = await conn.fetchval(
        """INSERT INTO soil_hydraulic_profiles(hydraulic_profile_id,tenant_id,field_id,source_soil_profile_hash,payload)
       VALUES($1,$2,$3,$4,$5::jsonb) ON CONFLICT(tenant_id,field_id,source_soil_profile_hash) DO NOTHING RETURNING hydraulic_profile_id""",
        p.profile_id,
        p.tenant_id,
        p.field_id,
        p.source_soil_profile_hash,
        json.dumps(p.model_dump(mode="json")),
    )
    return written is not None


async def get_current_hydraulic(pool, tenant_id, field_id):
    """The hydraulic profile built from the field's *current* soil snapshot, or ``None``.

    Joined on ``source_soil_profile_hash`` = the current snapshot's ``profile_hash``. A profile
    projected from an older snapshot is never served as current (it would describe soil the
    canonical profile no longer reports); absence reads as unavailable, never synthesized.
    """
    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, tenant_id)
            # soil_profile_current / soil_profile_snapshots are isolated on app.current_tenant.
            await c.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await c.fetchrow(
                """SELECT h.hydraulic_profile_id,h.tenant_id,h.field_id,h.source_soil_profile_hash,h.payload
       FROM soil_profile_current cur
       JOIN soil_profile_snapshots s
         ON s.tenant_id=cur.tenant_id AND s.field_id=cur.field_id AND s.profile_id=cur.current_profile_id
       JOIN soil_hydraulic_profiles h
         ON h.tenant_id=$1 AND h.field_id=cur.field_id AND h.source_soil_profile_hash=s.profile_hash
       WHERE cur.tenant_id=$1::uuid AND cur.field_id=$2""",
                tenant_id,
                field_id,
            )
            return _hydraulic_payload(row) if row else None


class WaterEvidenceConflict(ValueError):
    """A water sample identity is already bound to different evidence."""


async def save_water(pool, s, p):
    """Persist the sample and its derived profile atomically; preserve exact replays."""
    if (p.tenant_id, p.field_id, p.source_id, p.sample_id, p.effective_at) != (
        s.tenant_id,
        s.field_id,
        s.source_id,
        s.sample_id,
        s.sampled_at,
    ):
        raise WaterEvidenceConflict("water profile does not reference its sample")
    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, s.tenant_id)
            sample_args = (
                s.sample_id,
                s.tenant_id,
                s.field_id,
                s.source_id,
                s.sampled_at,
                s.approved,
                json.dumps(s.model_dump(mode="json")),
            )
            row = await c.fetchrow(
                """INSERT INTO irrigation_water_samples
                   (sample_id,tenant_id,field_id,source_id,sampled_at,approved,payload)
                   VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)
                   ON CONFLICT(sample_id) DO NOTHING RETURNING payload""",
                *sample_args,
            )
            if row is None:
                # Separate statement observes a concurrent winner at READ COMMITTED.
                row = await c.fetchrow(
                    """SELECT payload FROM irrigation_water_samples
                       WHERE sample_id=$1 AND tenant_id=$2 AND field_id IS NOT DISTINCT FROM $3::text
                         AND source_id=$4 AND sampled_at=$5 AND approved=$6 AND payload=$7::jsonb
                       FOR SHARE""",
                    *sample_args,
                )
            if row is None:
                raise WaterEvidenceConflict("water sample identity unavailable")
            profile_args = (
                p.profile_id,
                p.tenant_id,
                p.field_id,
                p.source_id,
                p.sample_id,
                json.dumps(p.model_dump(mode="json")),
                p.effective_at,
            )
            row = await c.fetchrow(
                """INSERT INTO irrigation_water_profiles
                   (water_profile_id,tenant_id,field_id,source_id,sample_id,payload,effective_at)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb,$7)
                   ON CONFLICT DO NOTHING RETURNING payload""",
                *profile_args,
            )
            if row is None:
                # The builder generates a fresh ID; compare everything except that ID.
                row = await c.fetchrow(
                    """SELECT payload FROM irrigation_water_profiles
                       WHERE tenant_id=$1 AND field_id IS NOT DISTINCT FROM $2::text
                         AND source_id=$3 AND sample_id=$4 AND effective_at=$6
                         AND payload->>'profile_id'=water_profile_id
                         AND (payload - 'profile_id')=($5::jsonb - 'profile_id')""",
                    *profile_args[1:],
                )
            if row is None:
                raise WaterEvidenceConflict("water profile differs from stored evidence")
            return decode_jsonb_object(row["payload"])


async def get_water_profile(pool, tenant_id, source_id):
    """Consume the latest profile only when it reproduces its scoped owner sample."""
    from p1_products import build_water_profile
    from pydantic import ValidationError

    from shared.contracts.soil import IrrigationWaterSample

    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, tenant_id)
            row = await c.fetchrow(
                """SELECT p.water_profile_id,p.tenant_id,p.field_id,p.source_id,p.sample_id,
                          p.effective_at,p.payload,s.payload AS sample_payload,s.approved AS sample_approved
                   FROM irrigation_water_profiles p
                   LEFT JOIN irrigation_water_samples s
                     ON s.sample_id=p.sample_id AND s.tenant_id=p.tenant_id
                     AND s.field_id IS NOT DISTINCT FROM p.field_id
                     AND s.source_id=p.source_id AND s.sampled_at=p.effective_at
                   WHERE p.tenant_id=$1 AND p.source_id=$2
                   ORDER BY p.created_at DESC,p.water_profile_id DESC LIMIT 1""",
                tenant_id,
                source_id,
            )
    if row is None:
        return None
    try:
        sample = IrrigationWaterSample.model_validate(decode_jsonb_object(row["sample_payload"]))
        if (
            sample.tenant_id,
            sample.field_id,
            sample.source_id,
            sample.sample_id,
            sample.sampled_at,
            sample.approved,
        ) != (
            row["tenant_id"],
            row["field_id"],
            row["source_id"],
            row["sample_id"],
            row["effective_at"],
            row["sample_approved"],
        ):
            raise WaterEvidenceConflict("water sample metadata mismatch")
        expected = (
            build_water_profile(sample)
            .model_copy(update={"profile_id": row["water_profile_id"]})
            .model_dump(mode="json")
        )
        payload = decode_jsonb_object(row["payload"])
        if payload != expected:
            raise WaterEvidenceConflict("water profile differs from owner sample")
    except (ValidationError, TypeError) as exc:
        raise WaterEvidenceConflict("water sample evidence invalid") from exc
    return payload


async def get_current_spatial(pool, tenant_id, field_id):
    """Serve the latest polygon product only with its matching stored observations."""
    import soil_store

    from shared.contracts.soil import SoilGridsSpatialProduct

    async with soil_store.tenant_transaction(pool, tenant_id) as conn:
        await _tenant(conn, tenant_id)
        row = await conn.fetchrow(
            """SELECT product_id,tenant_id,field_id,dataset_version,geometry_hash,payload
               FROM soil_spatial_products WHERE tenant_id=$1 AND field_id=$2
               AND product_type='soilgrids_polygon'
               ORDER BY created_at DESC,product_id DESC LIMIT 1""",
            tenant_id,
            field_id,
        )
        if row is None:
            return None
        try:
            payload = _spatial_payload(row)
            product = SoilGridsSpatialProduct.model_validate(payload)
            layers = {
                (layer.property, layer.depth_from_cm, layer.depth_to_cm) for layer in product.layers
            }
            if len(layers) != len(product.layers):
                raise SpatialEvidenceConflict("duplicate spatial layer")
            for observation, legacy_key in spatial_observations(product, product.product_id):
                if await read_spatial_observation(conn, observation, legacy_key) is None:
                    raise SpatialEvidenceConflict("spatial observation missing")
        except (TypeError, ValueError) as exc:
            raise SpatialEvidenceConflict("invalid spatial projection") from exc
        return payload


async def get_latest(pool, tenant_id, table, field, field_id):
    if (table, field) == ("soil_spatial_products", "field_id"):
        return await get_current_spatial(pool, tenant_id, field_id)
    if (table, field) == ("irrigation_water_profiles", "source_id"):
        return await get_water_profile(pool, tenant_id, field_id)
    allowed = {
        ("soil_sampling_plans", "field_id"): "payload",
        ("soil_hydraulic_profiles", "field_id"): "payload",
    }
    column = allowed.get((table, field))
    if not column:
        raise ValueError("unsupported_lookup")
    async with pool.acquire() as c:
        async with c.transaction():
            await _tenant(c, tenant_id)
            row = await c.fetchrow(
                f"SELECT {column} FROM {table} WHERE tenant_id=$1 AND {field}=$2 ORDER BY created_at DESC LIMIT 1",
                tenant_id,
                field_id,
            )
            return decode_jsonb_object(row[column]) if row else None
