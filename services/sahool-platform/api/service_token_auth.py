"""api/service_token_auth.py — حارس التوكن الخدميّ مستقلّ (بلا دورة استيراد)
=========================================================================
نسخة مستقلّة من ``_require_service_token`` لا تستورد من ``api.main`` — كي تستطيع
وحدات الراوتر التي تُستورَد مباشرةً في الاختبارات (مثل phase9-12) أن تفرض المصادقة
على مستوى الراوتر (``APIRouter(dependencies=[Depends(_require_service_token)])``)
دون إطلاق دورة استيراد ``api.main`` (التي تُعيد استيراد الراوتر وهو جزئيّ بعد).

السلوك مطابق لنظيره في ``api.main``: fail-closed، مقارنة بزمن ثابت
(``hmac.compare_digest``) مع ``SAHOOL_AGENT_TOKEN``.
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Callable, Mapping
from uuid import UUID

from fastapi import Header, HTTPException, Request

from shared.security.gateway_deps import (
    AssertionChannel,
    claim_assertion_once,
    request_path,
)
from shared.security.gateway_deps import verify_request_tenant as _verify_request_tenant


def _require_service_token(x_agent_token: str | None = Header(None, alias="X-Agent-Token")) -> None:
    """يحمي النقاط الداخليّة بالتوكن الخدميّ (fail-closed): يُرفض إن غاب السرّ أو اختلف."""
    expected = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if not expected or not hmac.compare_digest(x_agent_token or "", expected):
        raise HTTPException(status_code=403, detail="نقطة داخليّة محميّة بـSAHOOL_AGENT_TOKEN")


# ─── Tenant assertions on service-to-service routes (W0-05, W0-07) ───────────────
# ``SAHOOL_AGENT_TOKEN`` is shared by about twenty services, so a valid token alone used to let
# any of them name any tenant in a query string or body (findings fields-5 / routes-5, scout-1).
# A caller now also proves which tenant it acts for: a short-lived HMAC assertion from
# ``shared.security.service_tenant_assertion`` bound to the caller's name, the tenant, the HTTP
# method, the path and ``X-Request-Id``. The caller must also be in the route's allowlist.
#
# One key per hop, so a holder of one key cannot speak on another hop:
#
# * ``PLATFORM_TENANT_ASSERTION_KEY``: ``/internal/fields/{id}/state`` and
#   ``/internal/events/ai-advice``; callers ``ai_agronomist`` and ``supervisor-agent``.
# * ``EDGE_SYNC_TENANT_ASSERTION_KEY``: ``/v1/edge/sync`` in service mode; caller
#   ``edge-inference``, the only service that holds this key. It is deliberately not
#   ``EDGE_TENANT_ASSERTION_KEY`` (the inbound hop video-processor/platform -> edge): with one
#   key for both hops, any caller of the edge could sign as ``edge-inference`` and write to
#   ``/v1/edge/sync`` directly, and the allowlist below would prove nothing.
#
# Everything fails closed: no key configured is 503, a missing assertion is 401, and a caller
# outside the allowlist, a wrong tenant, an expired or replayed assertion are 403.
# (Kept in this module: the platform's module count is a ratchet.)

# The receiver itself is ``shared.security.gateway_deps`` (ADR-0053): one implementation for the
# platform and the services that adopted the same assertion.

PLATFORM_INTERNAL = AssertionChannel(
    name="platform-internal",
    key_env="PLATFORM_TENANT_ASSERTION_KEY",
    allowed_env="PLATFORM_INTERNAL_ALLOWED_CALLERS",
    default_allowed=("ai_agronomist", "supervisor-agent", "notification-agent", "market-mcp"),
)

ACTUATOR_WATER = AssertionChannel(
    name="actuator-water",
    key_env="ACTUATOR_WATER_ASSERTION_KEY",
    allowed_env="ACTUATOR_WATER_ASSERTION_ALLOWED_CALLERS",
    default_allowed=("actuator-service",),
)

EDGE_SYNC = AssertionChannel(
    name="edge-sync",
    key_env="EDGE_SYNC_TENANT_ASSERTION_KEY",
    allowed_env="EDGE_SYNC_ALLOWED_CALLERS",
    default_allowed=("edge-inference",),
)


def _claim_once(replay_key: str) -> None:
    """Consume the nonce once, for both channels, in ``PLATFORM_TENANT_ASSERTION_REDIS_URL``.

    One store for the platform, not one per channel (EDGE_SYNC has no store of its own), and not
    ``REDIS_URL``: the platform's cache user may not SET (redis ACL matrix, user
    ``sahool-platform-assertion``)."""
    claim_assertion_once(PLATFORM_INTERNAL, replay_key)


def verify_request_tenant(
    channel: AssertionChannel,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    tenant_id: str,
    claim_once: Callable[[str], None] = _claim_once,
) -> str:
    """:func:`shared.security.gateway_deps.verify_request_tenant` on the platform's replay store."""
    return _verify_request_tenant(
        channel,
        method=method,
        path=path,
        headers=headers,
        tenant_id=tenant_id,
        claim_once=claim_once,
    )


def verify_channel_tenant(channel: AssertionChannel, request: Request, tenant_id: str) -> str:
    return verify_request_tenant(
        channel,
        method=request.method,
        path=request_path(request),
        headers=request.headers,
        tenant_id=tenant_id,
    )


def verify_platform_internal_tenant(request: Request, tenant_id: str) -> str:
    """The check for ``/internal/fields/{id}/state`` and ``/internal/events/ai-advice``."""
    return verify_channel_tenant(PLATFORM_INTERNAL, request, tenant_id)


def verify_actuator_water_preopen(request: Request, tenant_id: str) -> None:
    """Require the scoped actuator assertion over the exact opening request."""
    try:
        if str(UUID(tenant_id)) != tenant_id:
            raise ValueError("noncanonical tenant")
    except ValueError as exc:
        raise HTTPException(422, "invalid_water_preopen_tenant") from exc
    keys = [name for name, _ in request.query_params.multi_items()]
    allowed = {
        "tenant_id",
        "water_preopen",
        "device_id",
        "duration_ms",
        "execution_request_id",
        "dispatch_authorization_id",
        "execution_plan_id",
        "run_opening",
    }
    if len(keys) != len(set(keys)) or not set(keys) <= allowed:
        raise HTTPException(422, "invalid_water_preopen_parameters")
    # The internal action is selected by query. Bind exact device, window and request to it.
    raw_query = request.scope["query_string"].decode("latin-1")
    verify_request_tenant(
        ACTUATOR_WATER,
        method=request.method,
        path=f"{request_path(request)}?{raw_query}",
        tenant_id=tenant_id,
        headers=request.headers,
    )


async def _claim_memberships(tenant, subjects):
    import asyncpg

    from api import platform_runtime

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


async def _decision_claim_allowed(tenant, field, data):
    from core.authorization import Permission, authorize
    from core.canonical_schemas import UserSchema

    from api import platform_runtime
    from api.farm_scope import require_server_farm_scope
    from shared.security.specialty_authority import holds_specialty

    snapshot = data.get("task_snapshot")
    if snapshot is not None:
        from api.water_decision_bridge import current_task_evidence

        # Re-read in a tenant scope with the actual reviewer's field visibility below.
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("task_source"), dict):
            return False
    permissions = {
        "reviewed_by": Permission.DECISION_APPROVE,
        "authorized_by": Permission.DECISION_DISPATCH_AUTHORIZE,
        "requested_by": Permission.DECISION_EXECUTE,
    }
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
    roles = await _claim_memberships(tenant, subjects)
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
                if snapshot != await current_task_evidence(conn, tenant, field, season):
                    return False
            if actor == "reviewed_by" and data["specialty"] is not None:
                from api.routers.rbac import load_specialties

                if not holds_specialty(await load_specialties(conn, user), data["specialty"]):
                    return False
    return True


async def check_decision_claim(request: Request, tenant: str) -> dict:
    """Verify the signed request before resolving roles, farm grants and live evidence."""
    from shared.security import claim_check
    from shared.security.service_tenant_assertion import verify_tenant_assertion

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
    allowed = await _decision_claim_allowed(tenant, field, data)
    return {"allowed": allowed, "proof": claim_check.proof(assertion, allowed)}
