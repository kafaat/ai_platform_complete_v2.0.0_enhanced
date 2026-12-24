"""api/routers/rbac.py — حوكمة الصلاحيّات (RBAC Governance)
======================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ الثلاث حرفيّاً مع تغيير ``@app`` إلى ``@router``.
لا تُمسّ منطق الصلاحيّات (الاستعلامات نقيّة فوق core.rbac_governance).

الاعتماديّات المشتركة (التبعيات/الأذونات) تبقى مُعرَّفة في ``api.main`` وتُستورَد
من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات. لتفادي
الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

from core.authorization import (
    AuthorityRefused,
    Permission,
    specialist_approval_problem,
    specialty_for_decision,
)
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Request

from api.farm_scope import require_visible_decision
from api.platform_runtime import _is_production, require_permission, tenant_connection
from shared import automatic_irrigation_run as automatic_run
from shared.security.gateway_deps import VerifiedIdentity, signed_identity, verified_approver
from shared.security.specialty_authority import (
    require_distinct_approver,
    require_specialty,
    same_actor,
)

router = APIRouter()


@router.get("/api/v1/rbac/who-can")
def rbac_who_can(
    permission: str,
    user: UserSchema = Depends(require_permission(Permission.AUDIT_VIEW)),
):
    """الاستعلام العكسي: أيّ الأدوار تملك صلاحيّة معيّنة؟ (تدقيق أمني)."""
    from core.authorization import Permission as _P
    from core.rbac_governance import who_can

    try:
        perm = _P(permission)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"صلاحيّة غير معروفة: {permission}") from e
    return who_can(perm)


@router.get("/api/v1/rbac/permission-matrix")
def rbac_permission_matrix(
    user: UserSchema = Depends(require_permission(Permission.AUDIT_VIEW)),
):
    """مصفوفة الصلاحيّات الكاملة (كلّ دور × كلّ صلاحيّة) — شفافيّة الحوكمة."""
    from core.rbac_governance import permission_matrix

    return permission_matrix()


@router.get("/api/v1/rbac/preview-role-change")
def rbac_preview_role_change(
    current_role: str,
    new_role: str,
    user: UserSchema = Depends(require_permission(Permission.USER_CHANGE_ROLE)),
):
    """معاينة أثر تغيير دور قبل تطبيقه (ما يُكتسَب/يُفقَد + تنبيه التصعيد)."""
    from core.rbac_governance import preview_role_change

    return preview_role_change(current_role, new_role)


# ─── Specialist authority (F180-N04, ADR-0052) — no new route ─────────────────────
# Server-side specialty grants (v317 ``user_specialty_events``, keyed by the JWT sub). This is
# the platform's only reader and writer of that table. A specialty never comes from a token
# claim, a header or a request body: callers load it here inside ``tenant_connection`` and then
# use ``core.authorization.has_specialty`` / ``require_specialty``.


# One switch for every approving service (re-exported for callers of this module).
from shared.security.specialty_authority import (  # noqa: E402, F401
    SPECIALTY_FLAG,
    specialty_enforcement_requested,
)

_SPECIALTY_PROBE = "SELECT to_regclass('public.user_specialty_events') IS NOT NULL"
# Latest event per specialty for this user; held when it is an unexpired grant (database time).
_SPECIALTY_CURRENT = (
    "SELECT specialty FROM ("
    " SELECT DISTINCT ON (specialty) specialty, action, expires_at"
    " FROM user_specialty_events WHERE tenant_id = $1::uuid AND user_id = $2"
    " ORDER BY specialty, event_seq DESC) latest "
    "WHERE action = 'grant' AND (expires_at IS NULL OR expires_at > now()) ORDER BY specialty"
)
_SPECIALTY_INSERT = (
    "INSERT INTO user_specialty_events "
    "(tenant_id, user_id, specialty, action, actor_user_id, reason, expires_at) "
    "VALUES ($1::uuid, $2, $3, $4, $5, $6, $7) RETURNING event_seq, recorded_at"
)


async def load_specialties(conn, user) -> frozenset[str] | None:
    """Hydrate ``user.specialties`` from its current grants and return them.

    ``user`` is anything with ``tenant_id`` and ``user_id``: the JWT ``UserSchema`` today, the
    signed approver identity (``verified_approver``, #2016) in the carrier.
    Called on a connection whose tenant, user and role GUCs are already set (tenant_connection):
    the read is under RLS. Without v317 the user stays unloaded (``None``), which every check
    refuses, so a missing migration never reads as "has the specialty". A failed read raises.
    """
    import logging

    if await conn.fetchval(_SPECIALTY_PROBE) is not True:
        logging.getLogger(__name__).warning(
            "specialty grants (v317) are not applied: specialist approvals are refused"
        )
        return None
    rows = await conn.fetch(_SPECIALTY_CURRENT, str(user.tenant_id), str(user.user_id))
    held = frozenset(str(r["specialty"]) for r in rows)
    try:
        user.specialties = held
    except (AttributeError, TypeError):  # a frozen identity (the signed approver): caller keeps it
        pass
    return held


async def _write_specialty_event(
    conn, actor, subject_user_id: str, specialty: str, action: str, reason: str, expires_at
) -> dict:
    from core.authorization import AuthorityRefused, can_manage_specialties

    from shared.security.specialty_authority import normalize_specialty, same_actor

    if not can_manage_specialties(actor):
        raise AuthorityRefused("specialty_grant_requires_owner")
    name = normalize_specialty(specialty)
    subject = str(subject_user_id or "").strip()
    if not subject:
        raise AuthorityRefused("specialty_subject_unknown")
    if same_actor(subject, actor.user_id):
        raise AuthorityRefused("specialty_self_grant_refused", specialty=name)
    text = str(reason or "").strip()
    if not 10 <= len(text) <= 2000:
        raise AuthorityRefused("specialty_reason_required", specialty=name)
    row = await conn.fetchrow(
        _SPECIALTY_INSERT,
        str(actor.tenant_id),
        subject,
        name,
        action,
        str(actor.user_id),
        text,
        expires_at,
    )
    return {
        "event_seq": int(row["event_seq"]),
        "recorded_at": row["recorded_at"],
        "tenant_id": str(actor.tenant_id),
        "user_id": subject,
        "specialty": name,
        "action": action,
        "actor_user_id": str(actor.user_id),
    }


async def grant_specialty(
    conn, actor, subject_user_id: str, specialty: str, *, reason: str, expires_at=None
) -> dict:
    """Record that the tenant owner ``actor`` grants ``specialty`` to ``subject_user_id`` (a sub).

    Owner only (identity roles owner/admin), never to oneself, with a reason; v317's RLS and
    CHECKs refuse the same things for any caller that skips this function."""
    if expires_at is not None and getattr(expires_at, "tzinfo", None) is None:
        from core.authorization import AuthorityRefused

        raise AuthorityRefused("specialty_expiry_needs_timezone")
    return await _write_specialty_event(
        conn, actor, subject_user_id, specialty, "grant", reason, expires_at
    )


async def revoke_specialty(
    conn, actor, subject_user_id: str, specialty: str, *, reason: str
) -> dict:
    """Record that the tenant owner ``actor`` revokes ``specialty`` from ``subject_user_id``."""
    return await _write_specialty_event(
        conn, actor, subject_user_id, specialty, "revoke", reason, None
    )


async def require_current_specialty(conn, user, specialty: str) -> None:
    """ADR-0052, for a rule that already names its people (the water-quality second specialist,
    ADR-0045): while SAHOOL_SPECIALTY_ENFORCE is on, ``user`` must currently hold ``specialty``."""
    if not specialty_enforcement_requested():
        return
    try:
        require_specialty(await load_specialties(conn, user), specialty)
    except AuthorityRefused as refused:
        raise HTTPException(status_code=403, detail=refused.detail()) from refused


async def require_specialist_approver(conn, user, specialty: str, recorded_by: object) -> None:
    """ADR-0052 for an approval the platform itself records, inside the caller's transaction:
    while SAHOOL_SPECIALTY_ENFORCE is on, ``user`` must currently hold ``specialty`` and must not
    be the person who recorded the item. Refused as 403 with the rule's code; off, nothing."""
    await require_current_specialty(conn, user, specialty)
    if not specialty_enforcement_requested():
        return
    try:
        require_distinct_approver(recorded_by, user)
    except AuthorityRefused as refused:
        raise HTTPException(status_code=403, detail=refused.detail()) from refused


# ─── the approver of a decision review ───────────────────────────────────────────────
# Beside the grants it reads, and out of decision_review.py (router size ratchet).


async def _decision_under_review(decision_id: str, user: UserSchema) -> dict:
    """The candidate, read from its owner before an approval is forwarded; 503 when unproven."""
    from api.decision_service_client import (
        get_decision_agronomic_evidence as ds_get_decision_evidence,
    )

    try:
        evidence = await ds_get_decision_evidence(
            decision_id, tenant_id=str(user.tenant_id) if user.tenant_id else None
        )
    except HTTPException as exc:
        if exc.status_code in {502, 503, 504}:
            raise HTTPException(
                status_code=503, detail="decision-service unavailable — approval not applied"
            ) from exc
        raise
    decision = evidence.get("decision") if isinstance(evidence, dict) else None
    if not (
        evidence.get("authoritative") is True
        and user.tenant_id is not None
        and evidence.get("tenant_id") == str(user.tenant_id)
        and evidence.get("decision_id") == decision_id
        and isinstance(decision, dict)
        and decision.get("decision_id") == decision_id
    ):
        raise HTTPException(
            status_code=503, detail="non-authoritative candidate read — approval not applied"
        )
    return decision


async def _require_run_evidence_in_force(decision: dict, user: UserSchema) -> None:
    """ADR-0060: an automatic run is approved only while its valve, flow, soak, area and efficiency
    are what the records say now. An approval already given is decision-service's to answer."""
    from api import irrigation_state_guard

    value = decision.get("decision_value")
    source = value.get(automatic_run.SOURCE_KEY) if isinstance(value, dict) else None
    if (
        source is None
        or not automatic_run.automatic_runs_enabled()
        or decision.get("review_state") != "pending_approval"
    ):
        return
    changed = await irrigation_state_guard.changed_run_evidence(
        lambda: tenant_connection(user),
        source,
        tenant_id=str(user.tenant_id),
        field_id=decision["field_id"],
    )
    if changed:
        detail = {"error": "automatic_run_evidence_not_in_force", "changed": changed}
        raise HTTPException(status_code=409, detail=detail)


async def _require_specialist_approval(
    decision: dict, user: UserSchema, approver: UserSchema | VerifiedIdentity
) -> None:
    """F180-N04 (ADR-0052), only while SAHOOL_SPECIALTY_ENFORCE is on: if the candidate's
    decision type needs a specialty, the approver must hold it (server-side grant, v317) and must
    not be the candidate's creator.

    A type that needs no specialty is left to the role permission above and to decision-service's
    own separation of duties (with its single-operator exception). A specialist sign-off has no
    such exception: it is independent or it is not a sign-off. Unknown creator: refused. A decision
    type outside the policy (shared.security.specialty_authority) is refused, never waved through."""
    try:
        required = specialty_for_decision(
            decision.get("decision_type"), decision.get("decision_value")
        )
    except AuthorityRefused as refused:  # a type outside the policy: never "no specialty"
        raise HTTPException(status_code=403, detail=refused.detail()) from None
    if required is None:
        return
    problem = specialist_approval_problem(decision, approver)
    if problem is not None:
        raise HTTPException(status_code=403, detail=problem.detail())
    try:
        held = await _held_specialties(user, approver)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed grant read never reads as "granted"
        raise HTTPException(
            status_code=503, detail="specialty grants unavailable — approval not applied"
        ) from exc
    try:
        require_specialty(held, required)
    except AuthorityRefused as refused:
        raise HTTPException(status_code=403, detail=refused.detail()) from None


async def _held_specialties(
    user: UserSchema, approver: UserSchema | VerifiedIdentity
) -> frozenset[str] | None:
    """The approver's current grants (v317), read on the server under ``user``'s tenant."""
    async with tenant_connection(user) as conn:
        return await load_specialties(conn, approver)


def _approver_identity(request: Request | None, user: UserSchema) -> UserSchema | VerifiedIdentity:
    """The approver of record: the signed identity of this request (owner decision 2026-12-23,
    cryptographically signed approver identity; ADR-0053), bound to the JWT user's tenant.

    Refused when it names another user or tenant than the JWT ``user``. Without a signed identity:
    401 in production; development keeps the authenticated ``user``."""
    if request is None or (signed_identity(request) is None and not _is_production()):
        return user
    approver = verified_approver(request, tenant=str(user.tenant_id))
    if not same_actor(approver.user_id, user.user_id):
        raise HTTPException(status_code=403, detail="approver_identity_mismatch")
    return approver


async def signed_review_approver(
    request: Request | None, user: UserSchema, decision_id: str, action: str
) -> tuple[UserSchema | VerifiedIdentity, dict[str, str]]:
    """Who reviews ``decision_id``, after every platform check, and the approver's own token to
    forward: decision-service verifies the same signature and does not take our word for who."""
    approver = _approver_identity(request, user)
    specialty = specialty_enforcement_requested()
    if action == "approve" and (specialty or automatic_run.automatic_runs_enabled()):
        await require_visible_decision(user, decision_id)  # 404 before its type is told
        decision = await _decision_under_review(decision_id, user)
        if specialty:
            await _require_specialist_approval(decision, user, approver)
        await _require_run_evidence_in_force(decision, user)
    token = request.headers.get("authorization") if request is not None else None
    return approver, ({"approver_authorization": token} if token else {})
