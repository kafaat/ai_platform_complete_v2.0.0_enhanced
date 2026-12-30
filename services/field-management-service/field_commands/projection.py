"""Optimistic persistence of one field state inside the caller's transaction."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    import asyncpg


async def persist(
    conn: asyncpg.Connection,
    *,
    field_id: str,
    tenant_id: str,
    state: dict,
    inputs: dict,
    ndvi: object,
    expected_version: int | None,
) -> str:
    # Optimistic concurrency: with an expected version the conflict branch updates only while
    # the stored version still matches; a stale writer then affects no row ("INSERT 0 0").
    version_guard = "" if expected_version is None else "\n        WHERE field_state.version = $14"
    version_args = () if expected_version is None else (expected_version,)
    return await owner_db(conn).execute(
        """
        INSERT INTO field_state
            (field_id, tenant_id, validity, execution_mode, confidence_level,
             ndvi_age_days, soil_age_days, weather_age_hours,
             reasons_ar, conflicts, freshness_warnings, inputs, agronomic, computed_at,
             recomputed_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8,
                $9::jsonb, $10::jsonb, $11::jsonb, $12::jsonb, $13::jsonb, NOW(), NOW())
        ON CONFLICT (field_id) DO UPDATE SET
            validity = EXCLUDED.validity,
            execution_mode = EXCLUDED.execution_mode,
            confidence_level = EXCLUDED.confidence_level,
            ndvi_age_days = EXCLUDED.ndvi_age_days,
            soil_age_days = EXCLUDED.soil_age_days,
            weather_age_hours = EXCLUDED.weather_age_hours,
            reasons_ar = EXCLUDED.reasons_ar,
            conflicts = EXCLUDED.conflicts,
            freshness_warnings = EXCLUDED.freshness_warnings,
            inputs = EXCLUDED.inputs,
            agronomic = EXCLUDED.agronomic,
            computed_at = NOW(),
            version = field_state.version + 1,
            recomputed_at = NOW()"""
        + version_guard,
        field_id,
        tenant_id,
        state["validity"],
        state["execution_mode"],
        state.get("confidence_level"),
        inputs.get("ndvi_age_days"),
        inputs.get("soil_age_days"),
        inputs.get("weather_age_hours"),
        json.dumps(state.get("reasons_ar", [])),
        json.dumps(state.get("conflicts", [])),
        json.dumps(state.get("freshness_warnings", [])),
        # With the NDVI it was computed from: ``ImageryAutomation`` finds a state whose value was
        # withdrawn or replaced since. As text, exactly the number that was read.
        json.dumps(
            inputs
            | {
                "ndvi_mean": None if ndvi is None else str(ndvi),
                "ndvi_date": state["remote_sensing"]["ndvi_date"],
            }
        ),
        json.dumps(state.get("agronomic")),  # الحقائق الزراعيّة (NULL إن لا إشارات)
        *version_args,
    )
