"""
sahool_core.authorization
==========================
RBAC + Farm Hierarchy — الحراسة المتعدّدة المستأجرين.

الفجوة المسدودة: tenant_id موجود في كل الجداول، لكن لا roles ولا
Farm hierarchy حقيقية. مع مئات المستخدمين، هذا فجوة أمنية حرجة:
كيف نضمن أن مهندس زراعي يرى توصيات حقوله فقط، لا حقول مزارع أخرى؟

الطبقات الثلاث للحراسة:
  ١. tenant_id              ← الخطّ الأحمر المطلق
                              لا cross-tenant queries أبداً
  ٢. user.role              ← ماذا يستطيع المستخدم فعله؟
  ٣. user.farm_ids_access   ← أيّ مزارع داخل tenant يصل لها؟

التمييز عن أنظمة كبيرة (Cropwise/Salesforce):
  • لا schema-per-tenant (tenant_id كافٍ < 200 مستأجر)
  • لا OAuth2/SSO/MFA في النواة (طبقة API لاحقاً)
  • لا UUID مفروض (TEXT id يكفي، Dual-ID لاحقاً)

المبادئ:
  • Fail closed: شكّ = منع. السماح صريح.
  • Defense in depth: tenant ثم role ثم farm — كلها يجب أن تنجح
  • Audit-ready: كل قرار صلاحية يحمل سبباً
  • محايد عن مصدر الـuser (DB/JWT/header) — يأخذ UserSchema جاهزة

التكامل:
  ← يأخذ UserSchema من canonical_schemas
  ← يحرس استدعاءات skills_registry (لاحقاً)
  ← يحرس cross_reference_finder (تفعيل عزل tenant آلياً)
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from core.canonical_schemas import UserRole, UserSchema


class Permission(str, Enum):
    """العمليات الجوهرية في النواة. مفصّلة عمداً لتجنّب 'صلاحية شاملة'."""

    # المزارع والحقول
    FARM_CREATE = "farm:create"
    FARM_EDIT = "farm:edit"
    FARM_DELETE = "farm:delete"
    FARM_VIEW = "farm:view"
    FIELD_CREATE = "field:create"
    FIELD_EDIT = "field:edit"
    FIELD_DELETE = "field:delete"
    FIELD_VIEW = "field:view"
    # التوصيات
    RECOMMENDATION_REQUEST = "recommendation:request"
    RECOMMENDATION_VIEW = "recommendation:view"
    RECOMMENDATION_OVERRIDE = "recommendation:override"  # حرج
    INSPECTION_REVIEW = "inspection:review"
    DECISION_APPROVE = "decision:approve"  # WX-10.7: مراجعة/موافقة مرشّح القرار (حرج)
    DECISION_DISPATCH_AUTHORIZE = "decision:dispatch-authorize"  # WX-10.10: تفويض الإرسال فقط
    DECISION_EXECUTE = "decision:execute"  # WX-10.11a: إنشاء طلب تنفيذ authoritative
    DECISION_LEARNING_ATTRIBUTE = (
        "decision:learning-attribute"  # WX-10.13: إسناد نتيجة متحققة للتعلم
    )
    DECISION_MODEL_ACTIVATION_REQUEST = (
        "decision:model-activation-request"  # WX-11.4: طلب تفعيل قابل للمراجعة فقط
    )
    DECISION_MODEL_ACTIVATION_APPROVE = (
        "decision:model-activation-approve"  # WX-11.5: موافقة حساسة وإنشاء أمر registry فقط
    )
    DECISION_MODEL_REGISTRY_EXECUTE = (
        "decision:model-registry-execute"  # WX-11.6: claim/receipt/rollback registry boundary
    )
    # الأنشطة
    ACTIVITY_PLAN = "activity:plan"
    ACTIVITY_EXECUTE = "activity:execute"  # mark_completed
    ACTIVITY_SKIP = "activity:skip"  # mark_skipped
    ACTIVITY_VIEW = "activity:view"
    # البيانات
    OBSERVATION_RECORD = "observation:record"
    OBSERVATION_VIEW = "observation:view"
    HISTORICAL_IMPORT = "historical:import"  # historical_loader
    # السلامة (حرجة)
    PESTICIDE_APPROVE = "pesticide:approve"  # safety_critical
    HARVEST_AUTHORIZE = "harvest:authorize"  # PHI gate override
    # الإدارة
    USER_INVITE = "user:invite"
    USER_REMOVE = "user:remove"
    USER_CHANGE_ROLE = "user:change_role"
    CALIBRATION_RUN = "calibration:run"
    # المخزون والمعدّات (إدارة الموارد — الطبقتان ١٠/١١ من تدقيق التغطية)
    INVENTORY_VIEW = "inventory:view"
    INVENTORY_MANAGE = "inventory:manage"  # إضافة/تعديل دفعات، خصم كمّيّات
    EQUIPMENT_VIEW = "equipment:view"
    EQUIPMENT_MANAGE = "equipment:manage"  # تسجيل معدّة/صيانة/عطل
    # أجهزة IoT (سجلّ + صحّة + telemetry — الطبقة ٤ من تدقيق التغطية)
    DEVICE_VIEW = "device:view"
    DEVICE_MANAGE = "device:manage"  # تسجيل/تعطيل جهاز، إدارة السجلّ
    # الري التشغيلي (جدولة + صمامات — الطبقة ٣ من تدقيق التغطية)
    IRRIGATION_VIEW = "irrigation:view"
    IRRIGATION_MANAGE = "irrigation:manage"  # جدولة، تسجيل صمّام، أمر فتح/إغلاق
    # البيانات المرجعيّة (Master Data: محاصيل/تربة/أسمدة/مبيدات/بذور — الطبقة المركزيّة)
    MASTER_DATA_VIEW = "master_data:view"
    MASTER_DATA_MANAGE = "master_data:manage"
    # الإعدادات (Settings: منصّة/مزرعة/ريّ/إشعارات — مخزن مفتاح/قيمة لكلّ مستأجر)
    SETTINGS_VIEW = "settings:view"
    SETTINGS_MANAGE = "settings:manage"
    # إدارة المستندات (Document Management: عقود/تقارير/صور/خرائط/نتائج مختبر)
    DOCUMENT_VIEW = "document:view"
    DOCUMENT_MANAGE = "document:manage"
    # التحليلات (تكاليف فعليّة مُجمَّعة — استبدال ملخّص ReportsPage الثابت)
    ANALYTICS_VIEW = "analytics:view"
    FINANCE_MANAGE = "finance:manage"  # budget/revenue, not task execution
    EVENT_REQUEUE = "event:requeue"  # DLQ mutation, not audit:view
    # التقارير والمراجعة
    AUDIT_VIEW = "audit:view"
    REPLAY_RECOMMENDATION = "replay:recommendation"  # recommendation_replay
    # ── إدارة المنصّة (نطاق platform_admin — منفصل عن بيانات المستأجِر) ──
    PLATFORM_MANAGE = "platform:manage"  # إدارة بنية/خدمات/مستأجِرين على مستوى المنصّة


# ─── مصفوفة الصلاحيات الافتراضية ──────────────────────────────────
# جدول صريح بدلاً من inheritance المُربك. كل دور يُعلن صلاحياته.
_ROLE_PERMISSIONS: dict[UserRole, set[Permission]] = {
    UserRole.OWNER: {
        # كل شيء — لكن صريحاً (لا magic admin)
        Permission.FARM_CREATE,
        Permission.FARM_EDIT,
        Permission.FARM_DELETE,
        Permission.FARM_VIEW,
        Permission.FIELD_CREATE,
        Permission.FIELD_EDIT,
        Permission.FIELD_DELETE,
        Permission.FIELD_VIEW,
        Permission.RECOMMENDATION_REQUEST,
        Permission.RECOMMENDATION_VIEW,
        Permission.RECOMMENDATION_OVERRIDE,
        Permission.INSPECTION_REVIEW,
        Permission.DECISION_APPROVE,
        Permission.DECISION_DISPATCH_AUTHORIZE,
        Permission.DECISION_EXECUTE,
        Permission.DECISION_LEARNING_ATTRIBUTE,
        Permission.DECISION_MODEL_ACTIVATION_REQUEST,
        Permission.DECISION_MODEL_ACTIVATION_APPROVE,
        Permission.DECISION_MODEL_REGISTRY_EXECUTE,
        Permission.ACTIVITY_PLAN,
        Permission.ACTIVITY_EXECUTE,
        Permission.ACTIVITY_SKIP,
        Permission.ACTIVITY_VIEW,
        Permission.OBSERVATION_RECORD,
        Permission.OBSERVATION_VIEW,
        Permission.HISTORICAL_IMPORT,
        Permission.PESTICIDE_APPROVE,
        Permission.HARVEST_AUTHORIZE,
        Permission.USER_INVITE,
        Permission.USER_REMOVE,
        Permission.USER_CHANGE_ROLE,
        Permission.CALIBRATION_RUN,
        Permission.AUDIT_VIEW,
        Permission.REPLAY_RECOMMENDATION,
        Permission.INVENTORY_VIEW,
        Permission.INVENTORY_MANAGE,
        Permission.EQUIPMENT_VIEW,
        Permission.EQUIPMENT_MANAGE,
        Permission.DEVICE_VIEW,
        Permission.DEVICE_MANAGE,
        Permission.IRRIGATION_VIEW,
        Permission.IRRIGATION_MANAGE,
        Permission.MASTER_DATA_VIEW,
        Permission.MASTER_DATA_MANAGE,
        Permission.SETTINGS_VIEW,
        Permission.SETTINGS_MANAGE,
        Permission.DOCUMENT_VIEW,
        Permission.DOCUMENT_MANAGE,
        Permission.ANALYTICS_VIEW,
        Permission.FINANCE_MANAGE,
        Permission.EVENT_REQUEUE,
    },
    UserRole.MANAGER: {
        # إدارة كاملة، لا حذف ملكية ولا تغيير أدوار
        Permission.FARM_VIEW,
        Permission.FARM_EDIT,
        Permission.FIELD_CREATE,
        Permission.FIELD_EDIT,
        Permission.FIELD_VIEW,
        Permission.RECOMMENDATION_REQUEST,
        Permission.RECOMMENDATION_VIEW,
        Permission.INSPECTION_REVIEW,
        Permission.DECISION_APPROVE,
        Permission.DECISION_DISPATCH_AUTHORIZE,
        Permission.DECISION_EXECUTE,
        Permission.DECISION_LEARNING_ATTRIBUTE,
        Permission.DECISION_MODEL_ACTIVATION_REQUEST,
        Permission.ACTIVITY_PLAN,
        Permission.ACTIVITY_EXECUTE,
        Permission.ACTIVITY_SKIP,
        Permission.ACTIVITY_VIEW,
        Permission.OBSERVATION_RECORD,
        Permission.OBSERVATION_VIEW,
        Permission.HISTORICAL_IMPORT,
        Permission.CALIBRATION_RUN,
        Permission.AUDIT_VIEW,
        Permission.REPLAY_RECOMMENDATION,
        Permission.USER_INVITE,  # دعوة، لا تغيير أدوار
        Permission.INVENTORY_VIEW,
        Permission.INVENTORY_MANAGE,
        Permission.EQUIPMENT_VIEW,
        Permission.EQUIPMENT_MANAGE,
        Permission.DEVICE_VIEW,
        Permission.DEVICE_MANAGE,
        Permission.IRRIGATION_VIEW,
        Permission.IRRIGATION_MANAGE,
        Permission.MASTER_DATA_VIEW,
        Permission.MASTER_DATA_MANAGE,
        Permission.SETTINGS_VIEW,
        Permission.SETTINGS_MANAGE,
        Permission.DOCUMENT_VIEW,
        Permission.DOCUMENT_MANAGE,
        Permission.ANALYTICS_VIEW,
        Permission.FINANCE_MANAGE,
        Permission.EVENT_REQUEUE,
    },
    UserRole.AGRONOMIST: {
        # توصيات + معايرة + بحث، لا إدارة بنيوية
        Permission.FARM_VIEW,
        Permission.FIELD_VIEW,
        Permission.RECOMMENDATION_REQUEST,
        Permission.RECOMMENDATION_VIEW,
        Permission.INSPECTION_REVIEW,
        Permission.DECISION_APPROVE,
        Permission.ACTIVITY_PLAN,
        Permission.ACTIVITY_VIEW,
        Permission.OBSERVATION_RECORD,
        Permission.OBSERVATION_VIEW,
        Permission.HISTORICAL_IMPORT,
        Permission.CALIBRATION_RUN,
        Permission.REPLAY_RECOMMENDATION,
        Permission.PESTICIDE_APPROVE,  # المهندس يوافق على المبيدات
        # لا HARVEST_AUTHORIZE (تخطّي PHI يحتاج OWNER)
        Permission.INVENTORY_VIEW,  # يرى المخزون (أيّ مبيدات/أسمدة متوفّرة)
        Permission.EQUIPMENT_VIEW,
        Permission.DEVICE_VIEW,
        Permission.IRRIGATION_VIEW,
        Permission.IRRIGATION_MANAGE,
        Permission.MASTER_DATA_VIEW,
        Permission.MASTER_DATA_MANAGE,
        Permission.SETTINGS_VIEW,
        Permission.DOCUMENT_VIEW,
        Permission.DOCUMENT_MANAGE,
        Permission.ANALYTICS_VIEW,
    },
    UserRole.WORKER: {
        # تنفيذ ميداني فقط
        Permission.FARM_VIEW,
        Permission.FIELD_VIEW,
        Permission.RECOMMENDATION_VIEW,
        Permission.ACTIVITY_EXECUTE,
        Permission.ACTIVITY_SKIP,
        Permission.ACTIVITY_VIEW,
        Permission.OBSERVATION_RECORD,
        Permission.OBSERVATION_VIEW,
        Permission.INVENTORY_VIEW,  # يرى المخزون والمعدّات المتاحة للتنفيذ
        Permission.EQUIPMENT_VIEW,
        Permission.DEVICE_VIEW,
        Permission.IRRIGATION_VIEW,
        Permission.MASTER_DATA_VIEW,
        Permission.SETTINGS_VIEW,
        Permission.DOCUMENT_VIEW,
    },
    UserRole.VIEWER: {
        # قراءة فقط
        Permission.FARM_VIEW,
        Permission.FIELD_VIEW,
        Permission.RECOMMENDATION_VIEW,
        Permission.ACTIVITY_VIEW,
        Permission.OBSERVATION_VIEW,
        Permission.INVENTORY_VIEW,
        Permission.EQUIPMENT_VIEW,
        Permission.DEVICE_VIEW,
        Permission.IRRIGATION_VIEW,
        Permission.MASTER_DATA_VIEW,
        Permission.SETTINGS_VIEW,
        Permission.DOCUMENT_VIEW,
    },
    # مدير المنصّة: نطاق إداريّ منفصل عن بيانات المستأجِر. يدير المستخدمين والتدقيق
    # وحوكمة الأحداث الفاشلة (DLQ) وإعدادات المنصّة — لكنّه **لا يملك** أيّ صلاحية على
    # بيانات المستأجِر (حقول/توصيات/أنشطة/ري/مخزون…). هذا يُجسّد `platform_admin ≠
    # tenant_owner`: الوصول لبيانات مستأجِر يكون عبر break-glass صريح (دور مؤقّت
    # tenant-scoped بسبب+مدّة+MFA+تدقيق) لا تلقائيّاً عبر هذا الدور.
    UserRole.PLATFORM_ADMIN: {
        Permission.PLATFORM_MANAGE,  # إدارة المنصّة/تهيئة المستأجرين (نطاق منصّة لا tenant)
        Permission.AUDIT_VIEW,  # حوكمة DLQ + سجلّ الأمان (admin_router)
        Permission.ANALYTICS_VIEW,
        Permission.SETTINGS_VIEW,
        # ملاحظة: عمداً **بلا** USER_INVITE/USER_REMOVE/USER_CHANGE_ROLE — تلك إدارة
        # مستخدمي **المستأجِر** (مهمّة tenant_owner؛ تحفظها لامركزيّةُ منع تصعيد
        # الصلاحيات). تهيئة مستأجِر جديد + أوّل مالك تكون عبر نقطة منصّة مُبوّبة
        # بـPLATFORM_MANAGE (بند لاحق)، لا عبر صلاحيات مستخدمي المستأجِر.
    },
}


@dataclass
class AuthDecision:
    """قرار صلاحية بسبب صريح — قابل للمراجعة."""

    allowed: bool
    reason_ar: str
    user_id: str | None = None
    role: str | None = None
    permission: str | None = None
    tenant_id: str | None = None
    resource_tenant_id: str | None = None
    farm_id: str | None = None


def has_permission(user: UserSchema, permission: Permission) -> bool:
    """فحص أساسي: هل دور المستخدم يملك الصلاحية؟"""
    if not user.is_active:
        return False
    return permission in _ROLE_PERMISSIONS.get(user.role, set())


FARM_SCOPE_NOT_FROM_SERVER_AR = "نطاق المزارع لم يُحمَّل من الخادم (F180-N06): غيابه لا يمنح أيّ مزرعة"


def authorize(
    user: UserSchema,
    permission: Permission,
    *,
    resource_tenant_id: str | None = None,
    farm_id: str | None = None,
) -> AuthDecision:
    """قرار صلاحية كامل — الثلاث طبقات معاً.

    الفحوصات بالترتيب (Fail closed):
      1. المستخدم نشط؟
      2. الدور يملك الصلاحية؟
      3. tenant يطابق resource؟  ← الخطّ الأحمر
      4. الحقل (إن وُجد) ضمن farm_ids_access؟"""

    base = AuthDecision(
        allowed=False,
        reason_ar="",
        user_id=user.user_id,
        role=user.role.value,
        permission=permission.value,
        tenant_id=user.tenant_id,
        resource_tenant_id=resource_tenant_id,
        farm_id=farm_id,
    )

    # 1. نشاط المستخدم
    if not user.is_active:
        base.reason_ar = f"المستخدم {user.user_id} غير نشط"
        return base

    # 2. صلاحية الدور
    role_perms = _ROLE_PERMISSIONS.get(user.role, set())
    if permission not in role_perms:
        base.reason_ar = f"الدور '{user.role.value}' لا يملك صلاحية '{permission.value}'"
        return base

    # 3. عزل tenant — الخطّ الأحمر المطلق
    if resource_tenant_id is not None and resource_tenant_id != user.tenant_id:
        base.reason_ar = (
            f"عزل tenant: المستخدم في '{user.tenant_id}'، المورد في '{resource_tenant_id}'"
        )
        return base

    # 4. صلاحية الوصول للمزرعة (إن طُلب) — farm_restriction: None = كل مزارع tenant
    if farm_id is not None:
        allowed_farms = farm_restriction(user)
        if allowed_farms is not None and farm_id not in allowed_farms:
            base.reason_ar = (
                f"المستخدم ليس له صلاحية على المزرعة '{farm_id}' (الوصول: {user.farm_ids_access})"
                if user.farm_scope_loaded
                else FARM_SCOPE_NOT_FROM_SERVER_AR
            )
            return base

    base.allowed = True
    base.reason_ar = f"مسموح: {user.role.value} لـ{permission.value}" + (
        f" في {farm_id}" if farm_id else ""
    )
    return base


# ─── Farm Hierarchy Helpers ──────────────────────────────────────


def farm_restriction(user: UserSchema) -> frozenset[str] | None:
    """The farms ``user`` is limited to inside its tenant; ``None`` means every farm.

    Hydrated from server-side grants (``farm_scope_loaded``, api.farm_scope): the grant list is
    exact, so an empty one means no farm, unless ``farm_access_all`` (an owner). Not loaded from
    the server means no farm (F180-N06, ADR-0053), so a path that forgets to load the scope
    refuses instead of widening it; ``farm_ids_access`` alone is never trusted."""
    if user.farm_scope_loaded:
        return None if user.farm_access_all else frozenset(user.farm_ids_access)
    return frozenset()


def farms_accessible_to_user(user: UserSchema, all_farms_in_tenant: list) -> list:
    """المزارع التي يستطيع المستخدم رؤيتها (farm_restriction: None = كل مزارع tenant)."""
    if not user.is_active:
        return []
    allowed = farm_restriction(user)
    return [
        f
        for f in all_farms_in_tenant
        if f.tenant_id == user.tenant_id and (allowed is None or f.farm_id in allowed)
    ]


def fields_in_farm_for_user(user: UserSchema, farm_id: str, all_fields: list) -> list:
    """الحقول داخل مزرعة، مع تطبيق الصلاحيات.

    شرط مزدوج: tenant_id يطابق + الحقل في المزرعة + المستخدم يصل للمزرعة."""
    # تحقّق صلاحية المزرعة أولاً
    decision = authorize(
        user, Permission.FIELD_VIEW, resource_tenant_id=user.tenant_id, farm_id=farm_id
    )
    if not decision.allowed:
        return []
    return [f for f in all_fields if f.tenant_id == user.tenant_id and f.farm_id == farm_id]


# ─── Audit Helpers ───────────────────────────────────────────────


def audit_user_permissions(user: UserSchema) -> dict:
    """تقرير: ما يستطيع هذا المستخدم فعله؟ مفيد للواجهة وللمراجعة."""
    perms = _ROLE_PERMISSIONS.get(user.role, set())
    return {
        "user_id": user.user_id,
        "tenant_id": user.tenant_id,
        "role": user.role.value,
        "is_active": user.is_active,
        "permissions_count": len(perms),
        "permissions": sorted(p.value for p in perms),
        "farm_access": (
            "all_in_tenant" if (allowed := farm_restriction(user)) is None else sorted(allowed)
        ),
        "summary_ar": (
            f"المستخدم {user.user_id} ({user.role.value}) "
            f"لديه {len(perms)} صلاحية في tenant {user.tenant_id}"
        ),
    }


def is_safety_critical_permission(permission: Permission) -> bool:
    """صلاحيات حرجة تحتاج double-check (تطابق مع skills_registry)."""
    critical = {
        Permission.PESTICIDE_APPROVE,
        Permission.HARVEST_AUTHORIZE,
        Permission.RECOMMENDATION_OVERRIDE,
        Permission.USER_CHANGE_ROLE,
        Permission.FARM_DELETE,
        Permission.FIELD_DELETE,
    }
    return permission in critical


# ─── Specialist authority and separation of duties (F180-N04, ADR-0052) ────────────
# Owner decision 2026-12-23, option 1: the roles above stay as they are; a specialty is a
# separate, independently managed attribute. The rules live in shared.security.specialty_authority
# so soil-service and decision-service call the same ones; these are the platform's entry points,
# next to has_permission. A user's specialties are read server-side (api.routers.rbac,
# load_specialties, v317 grants keyed by the JWT sub). No role implies a specialty: an owner
# manages specialties but holds none unless granted one by another owner.
from shared.security.specialty_authority import (  # noqa: E402, F401 — re-exported here
    SPECIALTIES,
    AuthorityRefused,
    approver_id,
    holds_specialty,
    require_distinct_approver,
    specialist_approval_problem,
    specialty_enforcement_requested,
    specialty_for_decision,
)
from shared.security.specialty_authority import (  # noqa: E402
    require_specialty as _require_specialty_in,
)


def has_specialty(user: UserSchema, specialty: str) -> bool:
    """Whether an active ``user`` holds ``specialty`` by a loaded server-side grant.

    Not loaded (``user.specialties is None``), inactive, or an unknown specialty name: False.
    ``user`` may also be the signed approver identity once its specialties are loaded."""
    if not getattr(user, "is_active", True):
        return False
    return holds_specialty(getattr(user, "specialties", None), specialty)


def require_specialty(user: UserSchema, specialty: str) -> None:
    """Raise :class:`AuthorityRefused` unless ``has_specialty(user, specialty)``."""
    if not getattr(user, "is_active", True):
        raise AuthorityRefused("user_inactive", specialty=str(specialty))
    _require_specialty_in(getattr(user, "specialties", None), specialty)


def can_manage_specialties(user: UserSchema) -> bool:
    """Only the tenant owner (identity roles owner/admin) grants or revokes a specialty.

    The same authority that changes roles (``USER_CHANGE_ROLE``: OWNER only); a manager,
    an agronomist or the platform admin cannot."""
    return has_permission(user, Permission.USER_CHANGE_ROLE)
