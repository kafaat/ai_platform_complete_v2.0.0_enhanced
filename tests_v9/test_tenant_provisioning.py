"""اختبارات وحدة لمسار تهيئة مستأجِر جديد + أوّل مالك (مدير المنصّة، B2B).

تُغطّي المنطق النقيّ + حُرّاس المصدر دون قاعدة بيانات/Redis/شبكة:
  (أ) النقطة محميّة بـrequire_role("admin") — مدير المنصّة فقط يُهيّئ
      (غيره 403). الحارس: الاعتماديّة require_role("admin") على المعالِج.
  (ب) المستخدِم المُهيَّأ يحصل على الدور 'owner' حصراً (مكتوب نصّاً، لا من
      العميل) ومستأجِر جديد معزول (tenant_id افتراضيّ gen_random_uuid — لا
      يُمرَّر في INSERT، نفس نمط register).
  (ج) البريد المكرّر مرفوض (409) عبر التقاط UniqueViolationError.
  (د) نموذج الطلب لا يسمح للعميل باختيار role/password/tenant_id.

يُحمَّل services/auth/main.py عبر importlib؛ يُتخطّى الاختبار بأمان إن غابت
تبعيّات الخدمة (fastapi/asyncpg…) في بيئة الوحدات بـCI (allow_module_level،
نفس نمط test_auth_mfa_enforcement / test_invitations).
"""

from __future__ import annotations

import pathlib
import re

import pytest

from tests_v9.service_module import load_service_main

ROOT = pathlib.Path(__file__).resolve().parent.parent
_AUTH_DIR = str(ROOT / "services" / "auth")

# كان هذا الملفّ يستورد ``main`` عارياً ويتخطّى على ``ImportError`` وحده. والتخطّي
# لا يقع أصلاً حين تكون وحدةُ خدمةٍ **أخرى** مخزَّنةً بالاسم نفسه: ٢٤ خدمة تحمل
# ``main.py`` و``sys.modules`` مفتاحه الاسم لا المسار. فكانت صحّةُ هذا الملفّ تتوقّف
# على ترتيب الاختبارات وعلى أيّ تبعيّاتٍ اختياريّة صادف وجودُها — لا على شيءٍ يملكه.
#
# مقيسٌ لا مفترَض (2026-08-25): بغياب ``pydantic[email]`` محلّيّاً تتخطّى ملفّات
# ``test_auth_*`` فلا تخزّن وحدةَ auth، فتخزّن ملفّاتٌ لاحقة وحدةَ خدمتها، فيقرأ هذا
# الملفّ الوحدةَ الخطأ ويسقط بـ``module 'main' has no attribute 'require_role'``.
# وفي CI (حيث التبعيّة مُعلَنة) يصادف أن يقرأ الصحيحة — فيمرّ **بالحظّ لا بالعقد**.
#
# العلاج قائمٌ في الشجرة منذ نمط #570: ``load_service_main`` يُسقط المُخبّأ العامّ ثمّ
# **يُثبِت هويّة الوحدة بمسارها** (``is_relative_to``) لا بسماتها — فالنجاح الكاذب
# على وحدةٍ شقيقة يصير مستحيلاً بدل أن يكون غيرَ محتمَل.
main = load_service_main(_AUTH_DIR, required_attrs=("TenantProvisionRequest", "require_role"))


def _provision_src() -> str:
    """جسم دالّة provision_tenant (من تعريفها حتى نهاية الوحدة).

    بعد تفكيك مسارات auth انتقل المُعالِج إلى routers/tenants.py (سلوك محفوظ). نمسح
    المصدر المُسلسَل (main.py + routers/*.py) ثمّ نلتقط من تعريف الدالّة حتى نهايته
    التقريبيّة (تعريف لاحق أو نهاية النصّ) — يبقى الحارس صحيحاً بلا إضعاف أيّ تأكيد.
    """
    from auth_route_source import auth_combined_source

    src = auth_combined_source(str(ROOT))
    start = src.index("async def provision_tenant")
    nxt = re.search(r"\n(?:@\w|async def |def |class )", src[start + 1 :])
    return src[start : (start + 1 + nxt.start()) if nxt else len(src)]


def _provision_gate():
    """The dependency actually wired on POST /v1/auth/tenants in the loaded app."""
    route = next(
        r
        for r in main.app.routes
        if getattr(r, "path", "") == "/v1/auth/tenants" and "POST" in getattr(r, "methods", ())
    )
    calls = [d.call for d in route.dependant.dependencies]
    gate = next(c for c in calls if getattr(c, "__name__", "") == "require_platform_admin")
    return gate


# ── (د) نموذج الطلب: العميل لا يختار role/password/tenant_id ──────────
@pytest.mark.unit
class TestProvisionRequestModel:
    def test_fields_are_only_owner_email_full_name_and_tenant_name(self):
        fields = set(main.TenantProvisionRequest.model_fields.keys())
        assert fields == {"owner_email", "owner_full_name", "tenant_name"}

    def test_no_role_password_or_tenant_id_field(self):
        """العميل (مدير المنصّة) لا يُمرّر دوراً/كلمة مرور/مستأجِراً — كلّها مفروضة
        خادميّاً (الدور 'owner'، كلمة المرور عشوائيّة، المستأجِر gen_random_uuid)."""
        fields = set(main.TenantProvisionRequest.model_fields.keys())
        assert "role" not in fields
        assert "password" not in fields
        assert "tenant_id" not in fields

    def test_tenant_name_optional(self):
        m = main.TenantProvisionRequest(owner_email="o@x.io", owner_full_name="مالك جديد")
        assert m.tenant_name is None


# ── (أ) الحارس: النقطة محميّة بـadmin حصراً (مدير المنصّة) ─────────────
@pytest.mark.unit
@pytest.mark.security
class TestAdminOnlyGuard:
    def test_handler_depends_on_the_fail_closed_platform_admin_gate(self):
        """C-35: provision_tenant is gated by require_platform_admin, not a tenant role."""
        body = _provision_src()
        assert "Depends(require_platform_admin)" in body
        assert 'require_role("admin")' not in body, "a tenant admin must not provision tenants"

    def test_platform_admin_gate_refuses_every_role(self):
        """No role, including tenant admin/owner and a forged platform_admin claim, passes."""
        import asyncio

        from fastapi import HTTPException

        gate = _provision_gate()
        for role in ("admin", "owner", "expert", "farmer", "viewer", "platform_admin", ""):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(gate(user={"role": role, "sub": "1"}))
            assert exc.value.status_code == 403
            assert exc.value.detail["code"] == "platform_admin_required"


# ── (ب) الدور 'owner' + مستأجِر جديد معزول (حارس مصدر) ────────────────
@pytest.mark.unit
@pytest.mark.security
class TestOwnerRoleAndFreshTenant:
    def test_insert_hardcodes_owner_role(self):
        """INSERT users يكتب role='owner' نصّاً — لا من العميل (لا req.role)."""
        body = _provision_src()
        assert "'owner'" in body, "الدور 'owner' ليس مكتوباً نصّاً في INSERT"
        assert "req.role" not in body  # العميل لا يختار الدور

    def test_tenant_id_not_passed_uses_default_gen_random_uuid(self):
        """tenant_id لا يُمرَّر في INSERT ⇒ يأخذ الافتراضيّ gen_random_uuid (مستأجِر
        جديد معزول). لا req.tenant_id (العميل لا يختار المستأجِر — منع تصادم/تصعيد)."""
        body = _provision_src()
        # عمود tenant_id لا يَرِد في قائمة أعمدة INSERT (الافتراضيّ يتكفّل به).
        assert "identity.register_founder(" in body
        commands = ROOT / "services" / "sahool-platform" / "owner_commands" / "identity.py"
        founder = (
            commands.read_text(encoding="utf-8")
            .split("async def register_founder(", 1)[1]
            .split("\nasync def ", 1)[0]
        )
        assert "INSERT INTO users (email, password_hash, full_name, role)" in founder
        assert "VALUES ($1, $2, $3, 'owner')" in founder
        assert "req.tenant_id" not in body

    def test_returns_fresh_tenant_and_owner_user_id(self):
        """الاستجابة تُعيد tenant_id الجديد + owner_user_id (عقد B2B onboarding)."""
        body = _provision_src()
        assert '"tenant_id"' in body
        assert '"owner_user_id"' in body


# ── (ج) البريد المكرّر مرفوض 409 ─────────────────────────────────────
@pytest.mark.unit
class TestDuplicateEmailRejected:
    def test_unique_violation_maps_to_409(self):
        body = _provision_src()
        assert "asyncpg.UniqueViolationError" in body
        assert "HTTP_409_CONFLICT" in body


# ── إعداد كلمة المرور عبر آليّة إعادة التعيين القائمة (لا كلمة من المُهيِّئ) ──
@pytest.mark.unit
@pytest.mark.security
class TestPasswordSetupReusesResetMechanism:
    def test_uses_reset_redis_key_and_send_reset_email(self):
        """المالك يضبط كلمته عبر رمز إعادة التعيين (sahool:reset:) + send_reset_email
        — لا كلمة مرور مسبقة يعرفها المُهيِّئ (أوّليّة عشوائيّة غير قابلة للاستعمال)."""
        body = _provision_src()
        assert "sahool:reset:" in body, "لا يعيد استخدام آليّة إعادة التعيين"
        assert "send_reset_email" in body
        # كلمة مرور أوّليّة عشوائيّة (token_urlsafe) ⇒ غير قابلة للاستعمال.
        assert "secrets.token_urlsafe" in body

    def test_audit_action_is_tenant_provisioned(self):
        body = _provision_src()
        assert '"tenant_provisioned"' in body
