"""Private, signed revalidation. Auth subjects and platform user row IDs need not coincide."""

import json
import os

import asyncpg
from core.authorization import Permission, authorize
from core.canonical_schemas import UserSchema
from fastapi import HTTPException

from api import platform_runtime
from api.farm_scope import require_server_farm_scope
from api.routers.rbac import load_specialties
from shared.security import claim_check
from shared.security.service_tenant_assertion import verify_tenant_assertion
from shared.security.specialty_authority import holds_specialty

_PERMISSIONS = {
    "reviewed_by": Permission.DECISION_APPROVE,
    "authorized_by": Permission.DECISION_DISPATCH_AUTHORIZE,
    "requested_by": Permission.DECISION_EXECUTE,
}


async def _memberships(tenant, subjects):
    # A dedicated read-only DSN, explicitly pointing to auth's users (ADR-0053).
    dsn = os.getenv("DECISION_CLAIM_AUTH_DATABASE_URL")
    if not dsn:
        raise HTTPException(503, "claim_auth_unavailable")
    conn = await asyncpg.connect(dsn, timeout=1, command_timeout=1)
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
            rows = await conn.fetch(
                """SELECT id::text AS subject, role FROM users
                     WHERE tenant_id=$1::uuid AND active IS TRUE AND id=ANY($2::int[])""",
                tenant,
                [int(s) for s in subjects],
            )
            return {r["subject"]: platform_runtime._normalize_role(r["role"]) for r in rows}
    finally:
        await conn.close()


async def _allowed(tenant, field, data):
    snapshot = data.get("task_snapshot")
    if snapshot is not None:
        from api.task_dispatch_evidence import current

        # Re-read in a tenant scope with the actual reviewer's field visibility below.
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("task_source"), dict):
            return False
    permissions = _PERMISSIONS
    if snapshot is not None and data.get("stage") == "authorize":
        permissions = {k: v for k, v in permissions.items() if k != "requested_by"}
    subjects = {data.get(k) for k in permissions}
    if any(
        not isinstance(s, str)
        or not s.isascii()
        or not s.isdigit()
        or len(s) > 10
        or int(s) > 2147483647
        or str(int(s)) != s
        for s in subjects
    ):
        return False
    if data["reviewed_by"] == data["authorized_by"]:
        return False
    roles = await _memberships(tenant, subjects)
    if subjects != roles.keys():
        return False
    for actor, permission in permissions.items():
        subject = data[actor]
        user = UserSchema(user_id=subject, tenant_id=tenant, role=roles[subject], name_ar="")
        async with platform_runtime.tenant_connection(user, read_only=True) as conn:
            await require_server_farm_scope(conn, user)
            row = await conn.fetchrow(
                "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2", tenant, field
            )
            if not row or (not row["farm_id"] and not user.farm_access_all):
                return False
            if not authorize(
                user, permission, resource_tenant_id=tenant, farm_id=row["farm_id"]
            ).allowed:
                return False
            if actor == "reviewed_by" and snapshot is not None:
                season = snapshot["task_source"].get("season_id")
                if snapshot != await current(conn, tenant, field, season):
                    return False
            if actor == "reviewed_by" and data["specialty"] is not None:
                if not holds_specialty(await load_specialties(conn, user), data["specialty"]):
                    return False
    return True


async def check(request, tenant):
    try:
        field = request.path_params["field_id"]
        (context,) = request.headers.getlist(claim_check.HEADER)
        (assertion,) = request.headers.getlist("x-tenant-assertion")
        (request_id,) = request.headers.getlist("x-request-id")
        if (
            list(request.query_params.multi_items()) != [("tenant_id", tenant)]
            or request.headers.getlist("x-service-name") != [claim_check.SERVICE]
            or request.headers.getlist("x-tenant-id") != [tenant]
        ):
            raise ValueError("wrong claim route")
        verify_tenant_assertion(
            assertion,
            {"current": claim_check.key()},
            claim_check.SERVICE,
            tenant,
            expected_method=request.method,
            expected_path=claim_check.path_for(field, context),
            expected_request_id=request_id,
            max_age_seconds=10,
        )
        data = json.loads(context)
        if not isinstance(data, dict) or "specialty" not in data:
            raise ValueError("missing claim context")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "claim_signature_invalid") from exc
    allowed = await _allowed(tenant, field, data)
    return {"allowed": allowed, "proof": claim_check.proof(assertion, allowed)}
