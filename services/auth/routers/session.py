"""routers/session.py — الجلسة (تسجيل دخول/خروج/تجديد + من أنا).

مسارات: POST /v1/auth/login · POST /v1/auth/logout · POST /v1/auth/refresh · GET /v1/auth/me

شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ). نُقلت المُعالِجات
حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ التبعيّات المشتركة (مساعِدات JWT، مسبح DB،
النماذج، الاعتماديّات) تبقى في ``main`` ويُشار إليها عبر ``main.X`` (ربط متين بلا
ربط ساكن قديم).
"""

from __future__ import annotations

import functools
import secrets
from typing import Annotated

import main
import mfa_enrollment
from client_address import client_ip
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from jwt import InvalidIssuerError, PyJWTError
from pydantic import BaseModel
from session_tokens import consume_refresh_token
from starlette.responses import JSONResponse

from shared.security.access_tokens import decode_access_token

router = APIRouter()


@functools.cache
def _timing_equaliser_hash(rounds: int) -> bytes:
    """S16(c): تجزئة bcrypt بكلفة BCRYPT_ROUNDS نفسها لمسار «لا مستخدم/معطَّل»."""
    return main.bcrypt.hashpw(secrets.token_bytes(16), main.bcrypt.gensalt(rounds))


async def _load_login_row(email: str):
    async with main._acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, email, password_hash, role, full_name, tenant_id, active, "
            "mfa_enabled, mfa_secret, encrypted_mfa_secret, mfa_failed_attempts, "
            "mfa_locked_until FROM users WHERE email=$1",
            email,
        )


class MfaEnrollmentRequired(BaseModel):
    """403 من /v1/auth/login لدور حسّاس بلا MFA (توثيق OpenAPI فقط — الشكل لم يتغيّر).

    ضمن نطاق MFA_SELF_ENROLLMENT_SCOPE يحمل ``enrollment_token`` (Bearer لـ/v1/auth/mfa/setup،
    صالح ``expires_in`` ثانية)؛ خارجه ``detail`` وحده: يُطلَب من مسؤول مُفعِّل لـMFA.
    """

    detail: str
    enrollment_token: str | None = None
    expires_in: int | None = None
    token_type: str | None = None


_LOGIN_RESPONSES = {
    403: {
        "model": MfaEnrollmentRequired,
        "description": "MFA enrollment required (header X-MFA-Enrollment-Required: true)",
    }
}


@router.post("/v1/auth/login", response_model=main.TokenResponse, responses=_LOGIN_RESPONSES)
async def login(req: main.LoginRequest, request: Request, response: Response):
    ip = client_ip(request)
    await main.check_ip_rate(ip)
    await main.check_lockout(req.email)  # ✅ account lockout check

    row = await _load_login_row(req.email)

    # S16(c): تحقّق bcrypt واحد **دائماً** — كان المستخدم المجهول/المعطَّل يتخطّاه فيُجيب
    # أسرع بـ~٢٥٠ms ويكشف وجود الحساب بالتوقيت. الآن تجزئة وهميّة بالكلفة نفسها والردّ نفسه.
    # S8: verify_password يُعيد False (لا 500 من bcrypt ٥) لكلمة > ٧٢ بايت أو تجزئةٍ تالفة.
    stored = row["password_hash"] if row and row["active"] else None
    password_ok = main.verify_password(
        req.password, stored or _timing_equaliser_hash(main.BCRYPT_ROUNDS)
    )
    if not row or not row["active"] or not stored or not password_ok:
        await main.record_failed_login(
            req.email
        )  # ✅ track failed attempts (locks account internally)
        main.LOGIN_COUNTER.labels(status="failed").inc()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "بيانات غير صحيحة")

    # المصادقة الثنائيّة (MFA): إن كانت مفعّلة، كلمة المرور وحدها لا تكفي.
    # fail-closed: مفعّل بلا سرّ ⇒ رفض (لا تجاوز صامت). التحقّق بنافذة ±30s.
    if row["mfa_enabled"]:
        if not req.mfa_code:
            await main.record_failed_login(req.email)
            main.LOGIN_COUNTER.labels(status="mfa_required").inc()
            # 401 برمز خاصّ ليعرف العميل أنّ كلمة المرور صحّت لكن يلزم رمز MFA
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "يتطلّب الحساب رمز المصادقة الثنائيّة (MFA)",
                headers={"X-MFA-Required": "true"},
            )
        # V29.5 — حوكمة MFA: قفل دائم في DB + سرّ مشفّر (توافق رجعيّ للنصّ) + رموز استرداد
        # لمرّة واحدة + تدقيق. fail-closed: locked ⇒ 429، سرّ مشفّر بلا مفتاح ⇒ رفض.
        ok, reason = await main.mfa_login_verify(row, req.mfa_code, ip=ip)
        if not ok:
            if reason == "locked":
                await main.record_failed_login(req.email)
                main.LOGIN_COUNTER.labels(status="mfa_locked").inc()
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "تجاوزت محاولات MFA — الحساب مقفل مؤقّتاً، حاول لاحقاً",
                    headers={"X-MFA-Locked": "true"},
                )
            # V29.6 — سرّ مشفّر بلا مفتاح / تالف ليس خطأ مستخدِم: 503 مميّز، لا نحسبه فشلاً
            # ولا نُدخِله في قفل الحساب (لا نُعاقِب المستخدِم على خلل تشفير الخادم).
            if reason in ("key_missing", "undecryptable"):
                main.LOGIN_COUNTER.labels(status="mfa_crypto_degraded").inc()
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "تعذّر التحقّق من MFA (خلل في تهيئة تشفير الخادم) — تواصل مع المسؤول",
                )
            await main.record_failed_login(req.email)
            main.LOGIN_COUNTER.labels(status="mfa_failed").inc()
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "رمز MFA غير صحيح")

    # فرض MFA للأدوار الحسّاسة (governance #411): دور حسّاس بلا MFA مفعّل
    # يُرفض دخوله ويُوجَّه للإعداد. مُعطَّل افتراضيّاً (ENV) كي لا يكسر CI/التطوير.
    if main._mfa_required_but_missing(row["role"], row["mfa_enabled"]):
        main.LOGIN_COUNTER.labels(status="mfa_enrollment_required").inc()
        # كلمة المرور وحدها تمنح قدرة تسجيل MFA (TOFU) — فتُحصَر بالنطاق: افتراضيّاً الإقلاع
        # فقط (حساب لم يُسجِّل قطّ، ولا مسؤول مُسجَّل في مستأجره). خارجه: 403 السابق بلا رمز.
        if not await mfa_enrollment.offer_allowed(row["id"]):
            await main._emit_mfa_audit(
                user_id=row["id"],
                event="mfa_enrollment_refused",
                outcome="out_of_scope",
                tenant_id=row["tenant_id"],
                ip=ip,
            )
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "حسابك بدور حسّاس يتطلّب تفعيل MFA، والتسجيل الذاتيّ بكلمة المرور غير متاح "
                "له — اطلب من مسؤولٍ مُفعِّلٍ لـMFA تمكين إعداده",
                headers={"X-MFA-Enrollment-Required": "true"},
            )
        challenge = await mfa_enrollment.issue(row, stage="setup")
        await main._emit_mfa_audit(
            user_id=row["id"],
            event="mfa_enrollment_offered",
            outcome="pending",
            tenant_id=row["tenant_id"],
            ip=ip,
        )
        await main.clear_failed_logins(req.email)
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "detail": "يتطلّب الحساب تفعيل MFA عبر /v1/auth/mfa/setup",
                "enrollment_token": challenge,
                "expires_in": mfa_enrollment.TTL_SECONDS,
                "token_type": "Bearer",
            },
            headers={"X-MFA-Enrollment-Required": "true", "Cache-Control": "no-store"},
        )

    await main.clear_failed_logins(req.email)  # ✅ reset on success
    tid = str(row["tenant_id"]) if row["tenant_id"] else f"tenant_{row['id']}"
    token, jti = main.create_access_token(
        row["id"], row["email"], row["role"], row["full_name"], tid
    )
    refresh = await main.create_refresh_token(row["id"], tid)

    main.logger.info(f"Login OK: user={row['id']} role={row['role']} ip={ip}")
    await main.audit_log("login", row["id"], ip, tenant_id=row["tenant_id"])
    main.LOGIN_COUNTER.labels(status="success").inc()

    # كوكي مصادقة البلاطات (HttpOnly) — يُغني عن تمرير JWT في رابط بلاطة <img>.
    main.set_tile_auth_cookie(response, token, request)

    return main.TokenResponse(
        access_token=token,
        refresh_token=refresh,
        expires_in=main.JWT_EXPIRE_MINUTES * 60,
        user_id=row["id"],
        role=row["role"],
        full_name=row["full_name"],
        tenant_id=tid,
    )


@router.post("/v1/auth/refresh", response_model=main.TokenResponse)
async def refresh_token(req: main.RefreshRequest, request: Request, response: Response):
    """✅ NEW: Refresh access token using refresh token."""
    if not main._redis:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Refresh tokens require Redis")
    # ── D02: استهلاكٌ **ذرّيّ** قبل أيّ عمل ───────────────────────────────────
    #
    # **العطل:** كان التدويرُ `get` ثمّ `delete` منفصلَين. فطلبان متزامنان يقرآن
    # القيمةَ القديمةَ نفسَها ثمّ يمضيان معاً إلى استجابتين ناجحتين بتوكنين جديدين
    # مختلفين **للجلسة نفسِها**. والحذفُ يُرجِع `1` للأوّل و`0` للثاني — لكنّ أحداً
    # لم يكن يقرأ ذلك الرقم، فالفائزُ لم يكن محسوماً.
    #
    # `consume_refresh_token` تحسمه: `GETDEL` عمليّةٌ واحدة؛ وبلا دعمها يُستعاض
    # بأنبوبٍ مُعامَلاتيٍّ يقرأ **عدَدَ المحذوف** لا وجودَ القيمة. وبذلك سقطت الحاجةُ
    # إلى `revoke_refresh_token` أدناه — الاستهلاكُ تمّ هنا.
    #
    # **حدُّ صدقٍ مُعلَن:** يُثبِت ذرّيّةَ **الاستهلاك** وحدَه. لا ذرّيّةَ السلسلة كلّها
    # (إنشاءُ الجديد وفهرستُه وإبطالُ العائلة)، ولا كشفَ إعادةِ الاستعمال بعد
    # التدوير، ولا معالجةَ انقطاعِ الشبكة بعد نجاحٍ خادميّ — وتلك بقيّةُ شرط الإغلاق
    # في D02، **لم تُنفَّذ في هذه الشريحة**.
    value = await consume_refresh_token(main._redis, req.refresh_token)
    if not value:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Refresh token غير صالح أو منتهي")

    user_id_str, tenant_id = value.split(":", 1)
    user_id = int(user_id_str)

    async with main._acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, email, role, full_name, tenant_id, active, mfa_enabled FROM users WHERE id=$1",
            user_id,
        )
    if not row or not row["active"]:
        # التوكنُ استُهلِك سلفاً بالقراءة الذرّيّة؛ لا حذفَ ثانٍ (وحذفُ مفتاحٍ غائبٍ
        # كان يُخفي أنّ الاستهلاكَ وقع في موضعٍ آخر).
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "المستخدم غير نشط")

    if main._mfa_required_but_missing(row["role"], row["mfa_enabled"]):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "MFA enrollment required; sign in with your password",
            headers={"X-MFA-Enrollment-Required": "true"},
        )

    # التدوير: القديمُ استُهلِك ذرّيّاً أعلاه، فلا يبقى إلّا إصدارُ الجديد.
    new_refresh = await main.create_refresh_token(user_id, tenant_id)
    token, jti = main.create_access_token(
        row["id"], row["email"], row["role"], row["full_name"], tenant_id
    )

    # جدّد كوكي مصادقة البلاطات كي يبقى صالحاً مع تجديد التوكن (وإلّا انتهت مع انتهاء JWT).
    main.set_tile_auth_cookie(response, token, request)

    return main.TokenResponse(
        access_token=token,
        refresh_token=new_refresh,
        expires_in=main.JWT_EXPIRE_MINUTES * 60,
        user_id=row["id"],
        role=row["role"],
        full_name=row["full_name"],
        tenant_id=tenant_id,
    )


@router.post("/v1/auth/logout")
async def logout(
    request: Request,
    response: Response,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(main.security)],
):
    """✅ NEW: Invalidate access token (JTI blacklist) + refresh token."""
    ip = client_ip(request)
    revocation_unavailable = False
    if credentials:
        try:
            payload = decode_access_token(
                credentials.credentials,
                main.JWT_VERIFY_KEY,
                algorithm=main.JWT_ALGORITHM,
                claim_semantics="python-jose",
                site="auth:logout",
            )
            # تدقيق B: افرض المُصدِر — توكن من مُصدِر مجهول يُعامَل كغير صالح (لا إبطال له).
            if payload.get("iss") not in main._ALLOWED_ISS:
                raise InvalidIssuerError("Invalid token issuer")
            jti = payload.get("jti")
            exp = payload.get("exp", 0)
            if jti:
                try:
                    await main.revoke_jti(jti, exp)
                except Exception as exc:  # noqa: BLE001 — clear the cookie even during an outage
                    revocation_unavailable = True
                    main.logger.warning(
                        "logout: access revocation unavailable (%s)", type(exc).__name__
                    )
        except PyJWTError:
            # توكن غير صالح عند الخروج — لا شيء لإبطاله (نسجّل للتدقيق)
            main.logger.debug("logout: توكن غير صالح، لا jti لإبطاله")

    # Also revoke refresh token if provided in body
    body = {}
    try:
        body = await request.json()
    except Exception as e:  # noqa: BLE001
        # لا جسم JSON (خروج بلا refresh token) — سلوك مقبول، نسجّل
        main.logger.debug("logout: لا جسم JSON في الطلب: %s", type(e).__name__)
    # DT-04: a JSON body that is not an object (`"x"`, `[]`, `null`) used to raise
    # AttributeError ⇒ 500. It carries no refresh token, so logout proceeds as without one.
    if not isinstance(body, dict):
        main.logger.debug("logout: جسم JSON ليس كائناً (%s)", type(body).__name__)
        body = {}
    if rt := body.get("refresh_token"):
        try:
            await main.revoke_refresh_token(rt)
        except Exception as exc:  # noqa: BLE001 — attempt both credentials, never claim false success
            revocation_unavailable = True
            main.logger.warning("logout: refresh revocation unavailable (%s)", type(exc).__name__)

    # امسح كوكي مصادقة البلاطات كي لا تبقى صالحة بعد الخروج على متصفّح مشترك.
    main.clear_tile_auth_cookie(response, request)

    if revocation_unavailable:
        # Local logout still completes; 503 reports that server-side invalidation is unconfirmed.
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        await main.audit_log("logout_revocation_unavailable", None, ip)
        return {"detail": "تعذّر تأكيد إبطال الجلسة على الخادم. حاول تسجيل الخروج مجدداً."}
    await main.audit_log("logout", None, ip)
    return {"message": "تم تسجيل الخروج بنجاح"}


@router.get("/v1/auth/me")
async def me(user: Annotated[dict, Depends(main.get_current_user)]):
    # DT-03: tokens auth accepts but did not issue for a user session (e.g. platform
    # tokens) may lack `email`/`full_name`; indexing raised KeyError ⇒ 500. Identity
    # claims stay mandatory (401); descriptive ones are reported as null.
    if any(
        not isinstance(user.get(k), str) or not user[k].strip()
        for k in ("sub", "role", "tenant_id")
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token lacks identity claims")
    if any(
        user.get(k) is not None and not isinstance(user[k], str) for k in ("email", "full_name")
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token has invalid descriptive claims")
    return {k: user.get(k) for k in ("sub", "email", "role", "full_name", "tenant_id")}
