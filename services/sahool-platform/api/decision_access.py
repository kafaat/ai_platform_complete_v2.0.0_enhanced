"""Read-side guards for decision data. Never write grants or issue an action here."""

from core.authorization import Permission, farm_restriction
from fastapi import HTTPException

from api import farm_scope
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.platform_runtime import tenant_connection
from shared.ai import engine_proposal_review as review
from shared.security.specialty_authority import holds_specialty


def issuance_replay(conn, user, req, scope):
    """Check the original caller now and again after a competing command finishes."""
    from api.recommendation_context_loader import read_field_inputs

    def check_legacy_farm():
        if (
            not scope.farm_id
            and req.farm_id
            and not allowed_on_server_farm(user, Permission.RECOMMENDATION_REQUEST, req.farm_id)
        ):
            raise HTTPException(403, "farm_access_denied")

    async def checked_replay(cached):
        # The unique insert may have waited for another transaction.
        # Re-read authorization and the field after that wait, before disclosure.
        current = await read_field_inputs(
            conn, user, req.field_id, permission=Permission.RECOMMENDATION_REQUEST
        )
        if current.scope != scope:
            raise HTTPException(409, "field_context_changed")
        check_legacy_farm()
        return cached

    check_legacy_farm()
    return checked_replay


async def specialist_proposals(conn, actor, field_id, load):
    from api.routers.rbac import load_specialties

    tenant_id = actor.tenant_id
    if str(actor.user_id).startswith("service:"):
        raise HTTPException(401, "field_actor_required")
    await require_server_farm_scope(conn, actor, refresh=True)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        str(tenant_id),
        field_id,
    )
    if not farm or not allowed_on_server_farm(actor, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field_not_found")
    # ADR-0052: ownership alone grants no specialty. Never use a prior JWT claim.
    held = await load_specialties(conn, actor)
    if not holds_specialty(held, "irrigation"):
        return review.review_envelope(
            tenant_id=tenant_id,
            field_id=field_id,
            enabled=True,
            reason_codes=["irrigation_specialty_required"],
        )
    result = await load(conn, tenant_id=tenant_id, field_id=field_id)
    return {**result, "verified_specialty": "irrigation"}


async def calibration_response(user, result, *, model_id, feature_set_id, summary_only):
    """Project a verified service response after existing farm filters."""
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("read_only") is True
        and result.get("model_id") == model_id
        and result.get("feature_set_id") == feature_set_id
        and isinstance(result.get("items"), list)
    )
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not prove an authoritative calibration dataset",
        )
    if summary_only:
        # Validate the owner response before projecting anything for a browser.
        items = result["items"]
        if (
            not user.tenant_id
            or result.get("tenant_id") != str(user.tenant_id)
            or type(result.get("count")) is not int
            or result["count"] != len(items)
            or not all(isinstance(row, dict) for row in items)
        ):
            raise HTTPException(503, "calibration_summary_unverified")
        count = len(items)
        if getattr(user.role, "value", user.role) != "owner" and items:
            # Even before RLS enforcement is enabled, limit summaries to current grants.
            fields = sorted(
                {row["field_id"] for row in items if isinstance(row.get("field_id"), str)}
            )
            async with tenant_connection(user) as conn:
                await farm_scope.require_server_farm_scope(conn, user, refresh=True)
                allowed = await conn.fetch(
                    """SELECT field_id FROM fields WHERE tenant_id=$1::uuid
                       AND field_id=ANY($2::text[]) AND farm_id=ANY($3::text[])""",
                    str(user.tenant_id),
                    fields,
                    sorted(farm_restriction(user) or ()),
                )
            seen = {row["field_id"] for row in allowed}
            count = sum(
                isinstance(item.get("field_id"), str) and item["field_id"] in seen for item in items
            )
        return {
            "tenant_id": str(user.tenant_id),
            "model_id": model_id,
            "feature_set_id": feature_set_id,
            "count": count,
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "summary_only": True,
            "scoped_only": count != len(items) or not result.get("dataset_fingerprint"),
        }
    return result
