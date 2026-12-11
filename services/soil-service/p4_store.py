from __future__ import annotations

import json


async def save(
    pool,
    *,
    table: str,
    id_column: str,
    record_id: str,
    tenant_id: str,
    field_id: str,
    payload: dict,
    extra: dict | None = None,
):
    extra = extra or {}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            cols = [id_column, "tenant_id", "field_id"] + list(extra) + ["payload"]
            vals = (
                [record_id, tenant_id, field_id]
                + list(extra.values())
                + [json.dumps(payload, default=str)]
            )
            ph = ",".join(f"${i}" for i in range(1, len(vals) + 1))
            sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph}) ON CONFLICT ({id_column}) DO UPDATE SET payload=EXCLUDED.payload RETURNING payload"
            row = await conn.fetchrow(sql, *vals)
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


class ValidationWriteConflict(ValueError):
    """An existing validation identity cannot be used for different evidence."""


async def insert_field_validation(pool, *, payload: dict):
    """Create an immutable owner snapshot; only an exact replay is idempotent."""
    keys = (
        "validation_id", "tenant_id", "field_id", "governorate", "crop", "campaign_id", "accepted"
    )
    args = [payload[key] for key in keys] + [json.dumps(payload)]
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", payload["tenant_id"])
            row = await conn.fetchrow(
                """INSERT INTO soil_field_validations
                   (validation_id, tenant_id, field_id, governorate, crop, campaign_id, accepted, payload)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)
                   ON CONFLICT (validation_id) DO NOTHING RETURNING payload""",
                *args,
            )
            if row is None:
                # Separate statement at READ COMMITTED also sees a concurrent winner.
                # RLS and the explicit tenant predicate prevent cross-tenant readback.
                row = await conn.fetchrow(
                    """SELECT payload FROM soil_field_validations
                       WHERE validation_id=$1 AND tenant_id=$2 AND field_id=$3
                         AND governorate=$4 AND crop IS NOT DISTINCT FROM $5::text
                         AND campaign_id=$6 AND accepted=$7 AND payload=$8::jsonb""",
                    *args,
                )
            if row is None:
                raise ValidationWriteConflict("validation identity unavailable for this evidence")
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


async def get(pool, *, table: str, id_column: str, record_id: str, tenant_id: str):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                f"SELECT payload FROM {table} WHERE {id_column}=$1", record_id
            )
            if not row:
                return None
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


class ValidationSourceMismatch(ValueError):
    """The owner row and its stored validation payload disagree."""


async def get_field_validation(pool, *, validation_id: str, tenant_id: str):
    """Read the validation from the soil owner with explicit scope and metadata."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT validation_id, tenant_id, field_id, governorate, crop,
                          campaign_id, accepted, payload
                   FROM soil_field_validations WHERE validation_id=$1 AND tenant_id=$2""",
                validation_id,
                tenant_id,
            )
            if row is None:
                return None
            payload = (
                json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
            )
            keys = (
                "validation_id",
                "tenant_id",
                "field_id",
                "governorate",
                "crop",
                "campaign_id",
                "accepted",
            )
            if not isinstance(payload, dict) or any(
                key not in payload or payload[key] != row[key] for key in keys
            ):
                raise ValidationSourceMismatch("validation owner metadata mismatch")
            return payload


async def get_regional_calibration(pool, *, calibration_id: str, tenant_id: str):
    """Read the regional artifact from the owner, not the evaluating caller."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT calibration_id, tenant_id, field_id, governorate, crop,
                          product_type, status, payload
                   FROM soil_regional_calibrations WHERE calibration_id=$1 AND tenant_id=$2""",
                calibration_id,
                tenant_id,
            )
            if row is None:
                return None
            try:
                payload = (
                    json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
                )
            except ValueError as exc:
                raise ValidationSourceMismatch("calibration payload invalid") from exc
            keys = ("calibration_id", "tenant_id", "governorate", "crop", "product_type", "status")
            if row["field_id"] != "regional" or not isinstance(payload, dict) or any(
                key not in payload or payload[key] != row[key] for key in keys
            ):
                raise ValidationSourceMismatch("calibration owner metadata mismatch")
            return payload


async def list_field(pool, *, table: str, tenant_id: str, field_id: str, limit: int = 100):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            rows = await conn.fetch(
                f"SELECT payload FROM {table} WHERE field_id=$1 ORDER BY created_at DESC LIMIT $2",
                field_id,
                limit,
            )
            return [
                json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
                for r in rows
            ]
