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
