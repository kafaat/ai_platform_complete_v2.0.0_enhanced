"""Load and reconcile tenant-scoped evidence for both recommendation outcome writers."""

from __future__ import annotations

from core.outcome_reconciler import (
    OutcomeLabelConflict,
    reconcile_recommendation_outcome_labels,
    resolve_outcome_identity,
)
from fastapi import HTTPException

from api.api_models import OutcomeRecordRequest


async def lock_existing_outcome(conn, tenant: str, req: OutcomeRecordRequest):
    """Reuse a previously bound season only after independently checking it again."""
    existing = None
    if req.recommendation_id:
        from api.learning_feedback import existing_recommendation_outcome

        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            f"reco-outcome:{tenant}:{req.recommendation_id}",
        )
        existing = await existing_recommendation_outcome(conn, tenant, req.recommendation_id)
        if existing and existing["season_id"] is not None and req.season_id is None:
            req = req.model_copy(update={"season_id": existing["season_id"]})

    return req, existing


async def server_outcome_labels(
    conn, req: OutcomeRecordRequest, *, measured_at: str | None = None
) -> dict:
    """تسميتا التعلّم من التوصية المُخزَّنة (F4): التوقّع يُقرأ منها والنضج يُشتقّ من طوابعها."""
    stored = None
    if req.recommendation_id:
        # A rec_id is not unique (v77). Never resolve a collision by taking the newest row.
        # Read only the season sealed by the producer or explicitly named by the caller.
        stored = await conn.fetchrow(
            """
            WITH issued AS (
                SELECT r.*, COUNT(*) OVER() AS match_count,
                       r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}'
                           AS sealed_season,
                       (COALESCE(r.issued_at, r.created_at) AT TIME ZONE 'UTC')::date AS issued_day
                FROM recommendations r
                WHERE r.rec_id=$1
                  AND r.tenant_id=NULLIF(current_setting('app.current_tenant', TRUE), '')::uuid
                LIMIT 1
            )
            SELECT r.field_id, r.farm_id, r.crop, r.delivered, r.recommendation, r.issued_at, r.created_at,
                   r.match_count, r.sealed_season, f.farm_id AS owner_farm_id,
                   (r.sealed_season IS NULL AND EXISTS (
                       SELECT FROM seasons alt WHERE alt.tenant_id=r.tenant_id
                         AND alt.field_id=r.field_id AND alt.season_id<>s.season_id
                         AND alt.sowing_date<=r.issued_day
                         AND (alt.season_end IS NULL OR r.issued_day<=alt.season_end)
                   )) AS overlapping_season,
                   s.season_id AS owner_season, s.crops AS season_crops,
                   (s.sowing_date <= r.issued_day AND
                    (s.season_end IS NULL OR r.issued_day <= s.season_end)) AS valid_window
            FROM issued r
            JOIN fields f ON f.tenant_id=r.tenant_id AND f.field_id=r.field_id
            LEFT JOIN seasons s ON s.tenant_id=r.tenant_id AND s.field_id=r.field_id
                AND s.season_id=COALESCE(r.sealed_season, $2::text)
            """,
            req.recommendation_id,
            req.season_id,
        )
        if stored is None:
            raise HTTPException(status_code=422, detail={"code": "recommendation_unverified"})
    try:
        labels = reconcile_recommendation_outcome_labels(
            stored=dict(stored) if stored is not None else None,
            client_predicted=req.predicted_yield_t_ha,
            client_matured=req.matured_within_lag,
            actual=req.actual_yield_t_ha,
            now=measured_at,
            crop=req.crop,
            field_id=req.field_id,
        )
        if stored is None:
            # Unlinked legacy observations cannot acquire a learning season by assertion.
            if req.season_id is not None:
                raise OutcomeLabelConflict("season_requires_recommendation")
            return {**labels, "farm_id": req.farm_id, "season_id": None}
        if not stored["delivered"]:
            raise OutcomeLabelConflict("recommendation_not_delivered")
        if labels["matured_within_lag"] and labels["maturity_source"] != "derived_from_timestamps":
            raise OutcomeLabelConflict("unverified_maturity")
        return {
            **labels,
            **resolve_outcome_identity(
                dict(stored),
                field_id=req.field_id,
                crop=req.crop,
                farm_id=req.farm_id,
                season_id=req.season_id,
            ),
        }
    except OutcomeLabelConflict as e:
        raise HTTPException(status_code=422, detail=e.detail) from e


async def require_outcome_farm(conn, user, field_id):
    """Check current server grant even for cached commands, not the mobile farm hint."""
    from core.authorization import Permission

    from api.farm_scope import allowed_on_stored_farm, require_server_farm_scope

    await require_server_farm_scope(conn, user)
    field = await conn.fetchrow(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
        str(user.tenant_id),
        field_id,
    )
    if field is None or not allowed_on_stored_farm(
        user, Permission.RECOMMENDATION_REQUEST, field["farm_id"]
    ):
        raise HTTPException(403, "recommendation_farm_unavailable")
