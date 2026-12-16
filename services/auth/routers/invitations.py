"""routers/invitations.py — دعوات أعضاء المستأجِر (انضمام بأدوار أدنى).

مسارات: GET /v1/auth/invitations · POST /v1/auth/invitations ·
        POST /v1/auth/invitations/accept · DELETE /v1/auth/invitations/{invitation_id}

شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ). نُقلت المُعالِجات
حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ التبعيّات المشتركة (can_invite،
is_inviteable_role، INVITATION_EXPIRY_DAYS، مسبح DB، النماذج) تبقى في ``main`` ويُشار
إليها عبر ``main.X``.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

import auth_owner_writes
import main
from client_address import client_ip
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from routers.users import _validate_team_actor

router = APIRouter()

# T8: الرمز يُخزَّن مُجزّأً لا صريحاً — من يقرأ جدول invitations (أو audit/نسخة احتياطيّة)
# لا يحصل على رمز قابل للاستعمال. token_urlsafe(32) = ٢٥٦ بتّاً عشوائيّة ⇒ SHA-256 بلا سرّ
# كافٍ (لا قاموس يُعكَس) ويُبقي البحث بفهرس token الفريد القائم بلا هجرة ولا سرّ يُدار تدويره.
# الصفوف القديمة (نصّ صريح بلا البادئة) لا تطابق أبداً ⇒ تُعامَل منتهية (≤٧ أيّام؛ تُعاد الدعوة).
INVITATION_TOKEN_HASH_PREFIX = "sha256:"


def hash_invitation_token(token: str) -> str:
    """القيمة المخزَّنة في invitations.token لرمز دعوة (لا يُخزَّن الرمز نفسه أبداً)."""
    return INVITATION_TOKEN_HASH_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def invitation_token_matches(stored: str | None, token: str) -> bool:
    """مقارنة بزمن ثابت؛ صفّ قديم بنصّ صريح (بلا البادئة) لا يطابق — fail-closed."""
    if not stored or not stored.startswith(INVITATION_TOKEN_HASH_PREFIX):
        return False
    return secrets.compare_digest(stored, hash_invitation_token(token))


@router.post("/v1/auth/invitations", status_code=201)
async def create_invitation(
    req: main.InvitationCreateRequest,
    request: Request,
    user: Annotated[dict, Depends(main.get_current_user)],
):
    """يُنشئ دعوة عضو لمستأجِر الداعي. owner/admin فقط، وبأدوار أدنى حصراً.

    أمان: tenant_id يُؤخَذ من توكن الداعي (لا من العميل)؛ الدور مُقيَّد بـ
    {expert,farmer,viewer} (Literal + فحص صريح) — owner/admin مرفوضان (تصعيد).
    """
    ip = client_ip(request)
    if not main.can_invite(user.get("role")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "الدعوة تتطلّب دور مالك المستأجِر")
    # دفاع عمق: حتى لو تجاوز Literal، نرفض أيّ دور غير قابل للدعوة صراحةً.
    if not main.is_inviteable_role(req.role):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "الدور غير قابل للدعوة — المسموح: expert/farmer/viewer (لا owner/admin)",
        )

    tenant_id = user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "لا مستأجِر مرتبط بالحساب الداعي")
    inviter_id = int(user["sub"])
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(days=main.INVITATION_EXPIRY_DAYS)

    async with main._acquire() as conn:
        # A signed owner/admin claim is not enough: the inviter must still be an active
        # owner/admin of that tenant in the DB (same check as the team routes).
        tenant_id = await _validate_team_actor(conn, user)
        row = await conn.fetchrow(
            """
            INSERT INTO invitations
                (token, email, tenant_id, role, invited_by, status, expires_at)
            VALUES ($1, $2, $3, $4, $5, 'pending', $6)
            RETURNING id, email, role, tenant_id, expires_at, created_at
            """,
            hash_invitation_token(token),
            req.email,
            tenant_id,
            req.role,
            inviter_id,
            expires_at,
        )

    await main.audit_log("invite_created", inviter_id, ip, details=req.email, tenant_id=tenant_id)
    # لا إرسال بريد هنا (SMTP غير مضمون) — نُعيد الرابط لتعرضه الواجهة للنسخ.
    accept_url = f"/accept-invitation?token={token}"
    return {
        "id": row["id"],
        "email": row["email"],
        "role": row["role"],
        "tenant_id": str(row["tenant_id"]),
        "token": token,
        "accept_url": accept_url,
        "expires_at": row["expires_at"].isoformat(),
        "status": "pending",
    }


@router.get("/v1/auth/invitations")
async def list_invitations(user: Annotated[dict, Depends(main.get_current_user)]):
    """يسرد الدعوات المعلّقة لمستأجِر الداعي (owner/admin فقط)، tenant-scoped."""
    if not main.can_invite(user.get("role")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "يتطلّب دور مالك المستأجِر")
    tenant_id = user.get("tenant_id")
    if not tenant_id:
        return []
    async with main._acquire() as conn:
        tenant_id = await _validate_team_actor(conn, user)
        rows = await conn.fetch(
            """
            SELECT id, email, role, expires_at, created_at,
                   -- دعوة قديمة بنصّ صريح لا تُقبَل بعد T8 ⇒ تظهر منتهية لا معلّقة.
                   CASE WHEN token LIKE 'sha256:%' THEN status ELSE 'expired' END AS status
            FROM invitations
            WHERE tenant_id = $1 AND status = 'pending'
            ORDER BY created_at DESC
            """,
            tenant_id,
        )
    return [
        {
            "id": r["id"],
            "email": r["email"],
            "role": r["role"],
            "status": r["status"],
            "expires_at": r["expires_at"].isoformat() if r["expires_at"] else None,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


@router.post("/v1/auth/invitations/accept", response_model=main.TokenResponse, status_code=201)
async def accept_invitation(
    req: main.InvitationAcceptRequest, request: Request, response: Response
):
    """قبول دعوة (عموميّ، محميّ بالـtoken): يُنشئ مستخدِماً ينضمّ لمستأجِر الداعي.

    أمان: الدور والمستأجِر يُؤخذان من **صفّ الدعوة فقط** — العميل لا يختارهما.
    يرفض إن كان الـtoken غير صالح/منتهٍ/مستهلَكاً أو البريد مسجّلاً مسبقاً.
    """
    ip = client_ip(request)
    await main.check_ip_rate(ip)
    now = datetime.now(UTC)

    # Atomic acceptance: reading, inserting and consuming share a row-locked transaction.
    owner = auth_owner_writes.enabled()
    async with auth_owner_writes.transaction(main, owner) as conn:
        if owner:
            inv = await conn.fetchrow(
                "SELECT id, token, email, tenant_id, role, status, expires_at FROM public.lock_invitation($1)",
                hash_invitation_token(req.token),
            )
        else:
            inv = await conn.fetchrow(
                """
                SELECT id, token, email, tenant_id, role, status, expires_at
                FROM invitations
                WHERE token = $1
                FOR UPDATE
                """,
                hash_invitation_token(req.token),
            )
        # البحث بالـhash فقط؛ ثمّ تأكيد بزمن ثابت (صفّ قديم بنصّ صريح لا يطابق).
        if not inv or not invitation_token_matches(inv["token"], req.token):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "دعوة غير صالحة أو مستهلَكة")
        if inv["status"] != "pending":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "دعوة غير صالحة أو مستهلَكة")
        if inv["expires_at"] and inv["expires_at"] <= now:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "انتهت صلاحيّة الدعوة")
        # حزام أمان نهائيّ: ارفض الدور المميَّز ولو سرّب إلى صفّ الدعوة بأيّ شكل.
        if not main.is_inviteable_role(inv["role"]):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "دور الدعوة غير مسموح")

        invited_tenant = inv["tenant_id"]
        hashed = main.hash_password(req.password, main.BCRYPT_ROUNDS)
        # المستخدِم الجديد ينضمّ لمستأجِر الداعي بدوره المدعوّ — كلاهما من صفّ الدعوة.
        try:
            new_user = await conn.fetchrow(
                "SELECT * FROM public.write_users_accept_user($1,$2,$3,$4,$5)"
                if owner else """
                INSERT INTO users (email, password_hash, full_name, role, tenant_id)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id, email, role, full_name, tenant_id
                """,
                inv["email"],
                hashed,
                req.full_name,
                inv["role"],
                invited_tenant,
            )
        except main.asyncpg.UniqueViolationError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, "البريد مسجّل مسبقاً") from e

        # وسم الدعوة مقبولة (idempotent: شرط status='pending' يمنع قبولاً مزدوجاً متسابِقاً).
        consumed = await conn.fetchval(
            "SELECT * FROM public.write_invitations_accept($1,$2)"
            if owner else "UPDATE invitations SET status='accepted', accepted_at=$1 "
            "WHERE id=$2 AND status='pending' RETURNING id",
            now,
            inv["id"],
        )
        if consumed is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "الدعوة استُهلِكت بالتزامن")

    tid = str(new_user["tenant_id"])
    token, _jti = main.create_access_token(
        new_user["id"], new_user["email"], new_user["role"], new_user["full_name"], tid
    )
    refresh = await main.create_refresh_token(new_user["id"], tid)
    await main.audit_log(
        "invite_accepted", new_user["id"], ip, details=new_user["email"], tenant_id=tid
    )

    # كوكي مصادقة البلاطات — المدعوّ مُصادَق فوراً، فتعمل بلاطاته دون JWT في الرابط.
    main.set_tile_auth_cookie(response, token, request)

    return main.TokenResponse(
        access_token=token,
        refresh_token=refresh,
        expires_in=main.JWT_EXPIRE_MINUTES * 60,
        user_id=new_user["id"],
        role=new_user["role"],
        full_name=new_user["full_name"],
        tenant_id=tid,
    )


@router.delete("/v1/auth/invitations/{invitation_id}")
async def revoke_invitation(
    invitation_id: int,
    request: Request,
    user: Annotated[dict, Depends(main.get_current_user)],
):
    """يلغي دعوة معلّقة (owner/admin فقط)، tenant-scoped — لا يطال دعوات مستأجِر آخر."""
    ip = client_ip(request)
    if not main.can_invite(user.get("role")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "يتطلّب دور مالك المستأجِر")
    tenant_id = user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "الدعوة غير موجودة")
    async with main._acquire() as conn:
        tenant_id = await _validate_team_actor(conn, user)
        row = await conn.fetchrow(
            """
            UPDATE invitations SET status='revoked'
            WHERE id=$1 AND tenant_id=$2 AND status='pending'
            RETURNING id
            """,
            invitation_id,
            tenant_id,
        )
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "الدعوة غير موجودة أو غير معلّقة")
    await main.audit_log("invite_revoked", int(user["sub"]), ip, tenant_id=tenant_id)
    return {"message": "تم إلغاء الدعوة", "id": invitation_id}
