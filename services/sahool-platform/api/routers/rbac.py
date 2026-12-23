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

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.platform_runtime import require_permission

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
