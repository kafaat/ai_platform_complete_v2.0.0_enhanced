"""FastAPI dependency wrappers over the pure gateway-trusted identity helpers.

Kept separate from ``shared.security.trusted_tenant`` so the pure decision logic
stays importable without FastAPI (no-fastapi CI tier). These wrappers translate
the stdlib ``TrustedTenantError`` / token check into fail-closed ``403`` responses.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from fastapi import Header, HTTPException, Request

from .service_tenant_assertion import TenantAssertionError, verify_tenant_assertion
from .trusted_tenant import (
    ERROR_REVIEWER_ROLE_REQUIRED,
    SEASON_REVIEWER_ROLE,
    TrustedTenantError,
    edge_body_sha256,
    has_reviewer_role,
    resolve_trusted_tenant,
    service_token_ok,
    verify_edge_attestation,
)


def require_trusted_tenant(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
) -> str:
    """Header-only trusted tenant dependency (no request body). 403 fail-closed.

    For endpoints whose body also carries ``tenant_id`` use
    ``resolve_trusted_tenant(x_tenant_id, body_tenant_id)`` directly inside the
    handler so the body value can be checked for a mismatch.
    """
    try:
        return resolve_trusted_tenant(x_tenant_id, None)
    except TrustedTenantError as exc:
        raise HTTPException(status_code=403, detail=exc.code) from exc


def require_authenticated_user(
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> str:
    """Trusted authenticated-user dependency for human-governance endpoints.

    SEC-3.1: the gateway (``nginx`` ``auth_request``) injects ``X-User-Id`` from
    the verified JWT ``sub`` claim; ``proxy_params.conf`` clears any client-sent
    value first, so this header is the only trusted source of caller identity
    inside the service. Approve/deny/resume must be tied to an authenticated user
    (not just a JSON body), so a missing/blank id is rejected fail-closed (403).
    """
    if not x_user_id or not x_user_id.strip():
        raise HTTPException(status_code=403, detail="missing_user")
    return x_user_id.strip()


def require_service_token(
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
) -> None:
    """Internal service-token gate for write/mutating endpoints (fail-closed 403).

    Mirrors ``services/sahool-platform/api/main.py`` ``_require_service_token``:
    the secret is read from ``SAHOOL_AGENT_TOKEN`` at request time and compared in
    constant time; a missing/blank secret rejects all callers.
    """
    if not service_token_ok(x_agent_token, os.getenv("SAHOOL_AGENT_TOKEN", "")):
        raise HTTPException(status_code=403, detail="service_token_required")


async def require_attested_reviewer(
    request: Request,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_roles: str | None = Header(default=None, alias="X-Roles"),
    x_edge_attestation: str | None = Header(default=None, alias="X-Edge-Attestation"),
    x_edge_timestamp: str | None = Header(default=None, alias="X-Edge-Timestamp"),
) -> str:
    """SEASON-RECORD-ENTRY-01 §4-① — the sensitive-accept identity gate (destination-bound).

    The service-token proves *a mesh service* is calling; it does NOT prove *which
    human* reviewed. Accept releases ``calibration_eligible`` so it needs a real,
    edge-attested reviewer. The auth gateway signs the verified identity **bound to this
    request's method/path/body** with ``SEASON_EDGE_HMAC_KEY`` (secret-manager, never in
    compose); a container that bypasses the gateway and forges ``X-User-Id`` has no valid
    signature -> 401, and an attestation minted for another path can't be replayed here.

    Method/path/body are read from THIS request (not trusted headers). Returns the attested
    reviewer's user id, or raises 401 (unattested/stale/wrong-destination) / 403 (not a
    ``season-reviewer``).
    """
    body = await request.body()
    try:
        user_id = verify_edge_attestation(
            user_id=x_user_id,
            roles=x_roles,
            method=request.method,
            path=request.url.path,
            body_sha256=edge_body_sha256(body),
            timestamp=x_edge_timestamp,
            attestation=x_edge_attestation,
            secret=os.getenv("SEASON_EDGE_HMAC_KEY"),
            now_epoch=time.time(),
        )
    except TrustedTenantError as exc:
        raise HTTPException(status_code=401, detail=exc.code) from exc
    if not has_reviewer_role(x_roles, SEASON_REVIEWER_ROLE):
        raise HTTPException(status_code=403, detail=ERROR_REVIEWER_ROLE_REQUIRED)
    return user_id


# ─── Signed tenant on internal paths (F180-N06, ADR-0053) ────────────────────────────────────
# The W0-05 receiver of ``services/sahool-platform/api/service_token_auth.py`` (the
# ``AssertionChannel`` and ``verify_request_tenant`` there), lifted here unchanged in behaviour so
# that services outside the platform verify the same ``X-Tenant-Assertion``
# (``shared.security.service_tenant_assertion``) with the same codes instead of trusting a bare
# ``X-Tenant-Id``: no key configured 503, no assertion 401, a caller outside the allowlist, a
# missing tenant, a wrong tenant, method, path or request id, an expired or replayed assertion
# 403. No new crypto and no new header. One key per receiving hop (``<SERVICE>_TENANT_ASSERTION_KEY``,
# rotation through ``_PREVIOUS_KEY``), nonces consumed in ``<SERVICE>_TENANT_ASSERTION_REDIS_URL``.
#
# A path that users also reach through the gateway takes the tenant from one of two proofs,
# never from the header alone: the signed assertion of an allowed service, or the user's access
# token verified here with ``shared.security.access_tokens`` (the rag-retrieval precedent); the
# header may then only echo the token's tenant. Roll-out follows the field-management /
# decision-service staging: development without the hop's key keeps the header-only mode;
# production, or any environment where the key is set, refuses a header-only request.

MIN_ASSERTION_KEY_LENGTH = 32


@dataclass(frozen=True)
class AssertionChannel:
    """One signed hop: its key variables, its replay store and the callers allowed on it."""

    name: str
    key_env: str
    allowed_env: str
    default_allowed: tuple[str, ...]

    @property
    def prefix(self) -> str:
        return self.key_env.removesuffix("_KEY")

    def keys(self) -> dict[str, str]:
        """``<PREFIX>_KEY`` (+ ``_KEY_ID``) and, during rotation, ``<PREFIX>_PREVIOUS_KEY``
        (+ ``_PREVIOUS_KEY_ID``). A key shorter than 32 characters counts as absent."""
        keys: dict[str, str] = {}
        current = os.getenv(f"{self.prefix}_KEY", "")
        if len(current) >= MIN_ASSERTION_KEY_LENGTH:
            keys[os.getenv(f"{self.prefix}_KEY_ID", "current")] = current
        previous = os.getenv(f"{self.prefix}_PREVIOUS_KEY", "")
        if len(previous) >= MIN_ASSERTION_KEY_LENGTH:
            keys[os.getenv(f"{self.prefix}_PREVIOUS_KEY_ID", "previous")] = previous
        return keys

    def allowed_callers(self) -> frozenset[str]:
        raw = os.getenv(self.allowed_env)
        if raw is None:
            return frozenset(self.default_allowed)
        return frozenset(s.strip() for s in raw.split(",") if s.strip())

    def replay_store_url(self) -> str:
        return os.getenv(f"{self.prefix}_REDIS_URL", "")


def _production() -> bool:
    return os.getenv("SAHOOL_ENV", "development").strip().lower() in {"production", "prod"}


def claim_assertion_once(channel: AssertionChannel, replay_key: str) -> None:
    """Consume the nonce once. Production has no in-process fallback (it would not be shared
    between workers); outside production an unset store only skips replay detection."""
    redis_url = channel.replay_store_url()
    if not redis_url:
        if _production():
            raise HTTPException(503, "tenant_assertion_replay_store_unavailable")
        return
    try:
        import redis

        client = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
        first = client.set(replay_key, "1", nx=True, ex=70)
    except Exception as exc:  # noqa: BLE001 — store down ⇒ cannot prove freshness ⇒ closed
        raise HTTPException(503, "tenant_assertion_replay_store_unavailable") from exc
    if not first:
        raise HTTPException(403, "tenant_assertion_replayed")


def verify_request_tenant(
    channel: AssertionChannel,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    tenant_id: str,
    claim_once: Callable[[str], None] | None = None,
) -> str:
    """Return ``tenant_id`` only when the request carries a valid assertion for it.

    ``tenant_id`` is the tenant the route is about to act for (header, query or body); the
    assertion must name exactly that tenant, the caller in ``X-Service-Name``, and this request.
    """
    keys = channel.keys()
    if not keys:
        raise HTTPException(503, f"{channel.name}_tenant_assertion_unavailable")
    assertion = headers.get("x-tenant-assertion") or ""
    if not assertion:
        raise HTTPException(401, "tenant_assertion_required")
    caller = headers.get("x-service-name") or ""
    if caller not in channel.allowed_callers():
        raise HTTPException(403, "caller_not_allowed")
    if not tenant_id:
        raise HTTPException(403, "tenant_required")
    try:
        claims = verify_tenant_assertion(
            assertion,
            keys,
            caller,
            str(tenant_id),
            expected_method=method,
            expected_path=path,
            expected_request_id=headers.get("x-request-id") or "",
        )
    except TenantAssertionError as exc:
        raise HTTPException(403, f"invalid_tenant_assertion:{exc}") from None
    if claim_once is None:
        claim_assertion_once(channel, claims.replay_key)
    else:
        claim_once(claims.replay_key)
    return str(tenant_id)


def request_path(request: Request) -> str:
    """The path exactly as the caller sent and signed it (still percent-encoded)."""
    raw = request.scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)) and raw:
        return bytes(raw).decode("latin-1")
    return request.url.path


def verify_channel_tenant(channel: AssertionChannel, request: Request, tenant_id: str) -> str:
    return verify_request_tenant(
        channel,
        method=request.method,
        path=request_path(request),
        headers=request.headers,
        tenant_id=tenant_id,
    )


def assertion_enforced(channel: AssertionChannel) -> bool:
    """Header-only requests are refused once the hop's key is set, and always in production."""
    return _production() or bool(channel.keys())


def _bearer_token(authorization: str | None) -> str | None:
    parts = (authorization or "").split()
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1]:
        return parts[1]
    return None


def _token_claims(token: str) -> dict | None:
    """The claims of a verified access token; ``None`` when this service cannot verify one."""
    try:
        from .access_tokens import access_token_verification_key, verify_access_token

        access_token_verification_key()
    except (ImportError, ValueError):
        return None
    try:
        return verify_access_token(token)
    except ValueError as exc:
        raise HTTPException(401, "access_token_invalid") from exc


def _token_tenant(token: str) -> str | None:
    """The tenant of a verified access token; ``None`` when this service cannot verify one."""
    claims = _token_claims(token)
    return None if claims is None else str(claims["tenant_id"]).strip()


def resolve_internal_tenant(
    channel: AssertionChannel,
    request: Request,
    x_tenant_id: str | None,
    authorization: str | None,
) -> str:
    """The tenant this request may act for: an allowed service's signed assertion, or the
    user's verified access token; a bare ``X-Tenant-Id`` only in development before the hop's
    key is set. The header (when sent) must equal the proven tenant."""
    header = (x_tenant_id or "").strip() or None
    if request.headers.get("x-tenant-assertion"):
        return verify_channel_tenant(channel, request, header or "")
    enforced = assertion_enforced(channel)
    token = _bearer_token(authorization)
    if token is not None:
        tenant = _token_tenant(token)
        if tenant is None and enforced:
            raise HTTPException(503, f"{channel.name}_user_token_verification_unavailable")
        if tenant is not None:
            if header is not None and header != tenant:
                raise HTTPException(403, "tenant_mismatch")
            return tenant
    if enforced:
        raise HTTPException(401, "tenant_assertion_required")
    try:
        return resolve_trusted_tenant(header, None)
    except TrustedTenantError as exc:
        raise HTTPException(status_code=403, detail=exc.code) from exc


def require_internal_tenant(channel: AssertionChannel):
    """FastAPI dependency over :func:`resolve_internal_tenant` for one hop."""

    def dependency(
        request: Request,
        x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> str:
        return resolve_internal_tenant(channel, request, x_tenant_id, authorization)

    dependency.__name__ = f"require_{channel.name.replace('-', '_')}_tenant"
    return dependency


# ─── Signed approver identity (F180 B3, owner decision 2026-12-23, ADR-0053) ─────────────────
# Approval routes trusted ``X-User-Id`` / ``X-User-Role``: a viewer's token with a forged
# ``X-User-Role: owner`` approved, and self-approval was compared with a forgeable header. The
# approver now comes from the access token the auth service signed (``sub``, ``role``,
# ``tenant_id``, verified here with ``shared.security.access_tokens``); the headers are ignored
# when it exists. Without one, production answers 401; development keeps the gateway headers.


@dataclass(frozen=True)
class VerifiedIdentity:
    """Who acts: ``signed`` is True only when it came from a verified access token."""

    user_id: str
    role: str
    tenant_id: str
    signed: bool


# Where ``Authorization`` already carries a service credential (platform → decision-service, whose
# middleware compares it with DECISION_SERVICE_AUTH_TOKEN), the caller forwards the user's access
# token in this header instead. Same token, same verifier: only the place differs.
APPROVER_TOKEN_HEADER = "X-Approver-Authorization"


def signed_identity(
    request: Request, *, token_header: str = "Authorization"
) -> VerifiedIdentity | None:
    """The identity in the request's access token, or ``None`` when there is no token or this
    service cannot verify one. A token that does not verify is 401."""
    token = _bearer_token(request.headers.get(token_header))
    if token is None:
        return None
    claims = _token_claims(token)
    if claims is None:
        return None
    return VerifiedIdentity(
        user_id=str(claims["sub"]).strip(),
        role=str(claims.get("role") or "").strip().lower(),
        tenant_id=str(claims["tenant_id"]).strip(),
        signed=True,
    )


def verified_approver(
    request: Request, *, tenant: str | None = None, token_header: str = "Authorization"
) -> VerifiedIdentity:
    """The approver of a decision in ``tenant``: the signed identity, never the headers when one
    exists. 401 in production without a signed identity; 403 when it names another tenant (the
    route's tenant, or the ``X-Tenant-Id`` it was sent with).

    Reused by every human-decision route (advisor approvals here; in the carrier the water and
    calibration approvals of #2003, #2004, #2006 and #2011)."""
    identity = signed_identity(request, token_header=token_header)
    header_tenant = (request.headers.get("x-tenant-id") or "").strip() or None
    if identity is not None:
        for expected in (tenant, header_tenant):
            if expected is not None and str(expected).strip() != identity.tenant_id:
                raise HTTPException(403, "approver_tenant_mismatch")
        # The headers never decide; one that contradicts the signature is refused, not ignored.
        for header, signed in (("x-user-id", identity.user_id), ("x-user-role", identity.role)):
            sent = (request.headers.get(header) or "").strip()
            if sent and sent.lower() != signed.lower():
                raise HTTPException(403, "approver_identity_mismatch")
        return identity
    if _production():
        raise HTTPException(401, "verified_approver_required")
    # Development only: the gateway headers, as before (no signature to prefer).
    user_id = (request.headers.get("x-user-id") or "").strip()
    if not user_id:
        raise HTTPException(403, "missing_user")
    return VerifiedIdentity(
        user_id=user_id,
        role=(request.headers.get("x-user-role") or "").strip().lower(),
        tenant_id=(tenant or header_tenant or ""),
        signed=False,
    )


def verified_user_id(request: Request) -> str | None:
    """The acting user for stamping a record (e.g. the requester of an approval): the signed
    ``sub``; in development without one the ``X-User-Id`` header; in production ``None``."""
    identity = signed_identity(request)
    if identity is not None:
        return identity.user_id
    if _production():
        return None
    return (request.headers.get("x-user-id") or "").strip() or None
