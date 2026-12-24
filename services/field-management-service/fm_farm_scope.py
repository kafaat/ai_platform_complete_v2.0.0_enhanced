"""Who may touch a farm's records, and what a database refusal answers (v320 routes).

Shared by fm_corrective_findings.py and fm_farm_assets.py. The farm rule is ADR-0053's: an owner
reaches every farm of the tenant, any other role only a farm with an active row in
``farm_access_grants`` (v287, keyed by the JWT ``sub``), whatever ``SAHOOL_FARM_SCOPE_ENFORCE``
says. A missing grant is a refusal, never "every farm". A field with no farm recorded stays
readable to the tenant and is written only by an owner, as v287's policies decide. Either way the
caller's account is read again before a write.
"""

from __future__ import annotations

from fastapi import HTTPException
from fm_gateway import Caller, canonical_role

# Codes raised by v320's guards (SQLSTATE SH030) whose answer is not the default 409.
_REFUSAL_STATUS = {
    "action_owner_required": 403,
    "self_verification_refused": 403,
    "closing_evidence_reviewed_by_action_owner": 403,
    "closing_evidence_other_equipment": 422,
    "maintenance_not_for_finding_equipment": 422,
    "finding_equipment_mismatch": 422,
    "asset_reference_kind_mismatch": 422,
    "asset_reference_other_farm": 422,
    "asset_reference_farm_unknown": 422,
    "design_not_for_asset": 422,
    "asset_parent_cycle": 422,
}
_STORE_REFUSALS = {
    "23505": (409, "changed_concurrently"),
    "23503": (422, "reference_not_found"),
    "23514": (422, "value_refused"),
    "42501": (403, "farm_access_denied"),
}


def db_refusal(exc: Exception) -> HTTPException:
    """The answer for a failed statement: a named refusal, or 503 for anything unexpected."""
    state = getattr(exc, "sqlstate", None)
    if state == "SH030":
        code = str(getattr(exc, "message", "") or exc)
        return HTTPException(_REFUSAL_STATUS.get(code, 409), code)
    if state in _STORE_REFUSALS:
        return HTTPException(*_STORE_REFUSALS[state])
    return HTTPException(503, "field_management_store_unavailable")


async def account_role(conn, caller: Caller, user_id: str) -> str:
    """The canonical role of an active account of the caller's tenant, or ""."""
    return canonical_role(
        await conn.fetchval(
            "SELECT role FROM users WHERE tenant_id=$1::uuid AND id::text=$2 AND active",
            caller.tenant_id,
            user_id,
        )
    )


async def require_farm(conn, caller: Caller, farm_id: str, *, write: bool = False) -> None:
    if not await conn.fetchval(
        "SELECT true FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2",
        caller.tenant_id,
        farm_id,
    ):
        raise HTTPException(404, "farm_not_found")
    if caller.role != "owner" and not await conn.fetchval(
        "SELECT is_active FROM farm_access_grants "
        "WHERE tenant_id=$1::uuid AND user_id=$2 AND farm_id=$3",
        caller.tenant_id,
        caller.user_id,
        farm_id,
    ):
        raise HTTPException(403, "farm_access_denied")
    if write:
        await _require_live_account(conn, caller)


async def _require_live_account(conn, caller: Caller) -> None:
    """The role claim may outlive the account: before a write, the account is read again."""
    if await account_role(conn, caller, caller.user_id) != caller.role:
        raise HTTPException(403, "account_inactive_or_role_changed")


async def require_field(conn, caller: Caller, field_id: str, *, write: bool = False) -> str | None:
    """The field's farm, after checking that the caller may read or write there."""
    row = await conn.fetchrow(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        caller.tenant_id,
        field_id,
    )
    if row is None:
        raise HTTPException(404, "field_not_found")
    if row["farm_id"] is None:
        if write:
            if caller.role != "owner":
                raise HTTPException(403, "farm_access_denied")
            await _require_live_account(conn, caller)
        return None
    await require_farm(conn, caller, row["farm_id"], write=write)
    return row["farm_id"]
