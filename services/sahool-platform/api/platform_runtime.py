"""Shared runtime dependencies of the platform routers (ARCH-02).

Database access, authentication and authorisation dependencies, domain-event emission and the
small row/parse helpers that routers share. They lived in ``api/main.py``, which made every
router import the bootstrap module and forced the late-registration cycle
``main -> router_registry -> router -> main``. This module imports neither ``api.main`` nor any
router, so a router can be imported and mounted without building the application.

``api.main`` assigns the pool here during startup and shutdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import jwt
from core.authorization import Permission, has_permission
from core.canonical_schemas import UserRole, UserSchema
from core.jwt_denylist import (
    REVOCATION_REVOKED,
    REVOCATION_UNVERIFIABLE,
    InMemoryDenylist,
    RedisDenylist,
    denylist_redis_url,
    revocation_status,
    strict_revocation_for,
    unverifiable_allows,
)
from core.offline_first import OfflineQueue
from fastapi import Depends, Header, HTTPException, Request
from jwt.exceptions import InvalidTokenError

from api.alert_models import AlertSummary
from api.api_models import (
    ActivitySummary,
    NotificationPreferences,
    SoilLabTestSummary,
    TaskSummary,
    WalkPlanRequest,
)
from api.evidence_policy import DEFAULT_MAX_NDVI_AGE_DAYS
from api.farm_scope import load_farm_scope
from api.field_aggregate_ports import fields as field_commands
from api.field_context import (
    _historical_rain_3d_mm,
    _latest_soil_moisture,
    alert_rain_context,
)
from api.manual_converter import ApplicationMethod, EquipmentSpec
from api.prescriptions import PrescriptionGenerator
from api.trueup import TrueUpEngine
from api.walk_plan import ZoneRateInput, generate_walk_plan
from shared.security.access_tokens import decode_access_token

logger = logging.getLogger("sahool.api")


# ─── إعدادات ──────────────────────────────────────────────────────
JWT_ALGORITHM = "HS256"  # خوارزميّة توقيع المنصّة (تُصدِر توكنات dev بـHS256؛ لا مفتاح خاصّ لديها).
JWT_EXPIRY_HOURS = 24
# RS256 (غير متماثل) لإنهاء shared trust domain: auth يوقّع بمفتاحه الخاصّ والمنصّة
# تتحقّق بالمفتاح العامّ (آمن للتوزيع). عند ضبط JWT_PUBLIC_KEY تتحقّق المنصّة بـRS256 من
# توكنات auth؛ وإلّا HS256 (سرّ مشترَك — تطوير). تطابق أسماء متغيّرات خدمة auth.
JWT_PUBLIC_KEY = os.getenv("JWT_PUBLIC_KEY", "").strip()  # PEM للتحقّق (RS256)
JWT_VERIFY_ALGORITHM = "RS256" if JWT_PUBLIC_KEY else "HS256"
# المُصدِرون الداخليّون المسموح بهم — يُفرَض بعد فكّ التوكن لرفض توكن
# من مُصدِر مجهول رغم صحّة التوقيع/الجمهور (تدقيق B: لم يكن iss يُفحَص).
_ALLOWED_ISS = {"sahool-auth", "sahool-platform"}


# تحصين: RS256 إلزاميّ في الإنتاج (fail-closed) — يطابق سياسة خدمة auth
# (services/auth/main.py::_refuse_hs256_in_production). HS256 سرّ متماثل مشترَك لا يُنهي
# shared trust domain (أيّ خدمة تحمله تُزوّر توكناً)؛ RS256 (مفتاح خاصّ لـauth) يُنهيه. في
# الإنتاج نرفض الإقلاع بلا RS256 ما لم يُعطَّل صراحةً (مهرب ترحيل SAHOOL_ALLOW_HS256_IN_PROD=1).
def _refuse_hs256_in_production(
    has_rs256: bool, is_production: bool, allow_hs256_env: str | None
) -> bool:
    """يقرّر رفض الإقلاع: إنتاج + بلا RS256 + بلا مهرب صريح ⇒ رفض (نقيّ، قابل للاختبار)."""
    if has_rs256 or not is_production:
        return False
    return (allow_hs256_env or "").strip().lower() not in {"1", "true", "yes", "on"}


# سياسة أمنيّة: لا سرّ افتراضيّ معروف. السرّ الحرفيّ المنشور سابقاً
# ("dev-secret-CHANGE-IN-PRODUCTION") كان يسمح لأيّ مَن يعرفه بتزوير توكن لأيّ
# مستأجِر/دور (owner). الآن:
#   • الإنتاج (SAHOOL_ENV=production): يجب ضبط سرّ قويّ (≥32) وإلّا توقّف (fail-closed).
#   • التطوير: إن غاب/ضعف نولّد سرّاً عشوائيّاً لهذه العمليّة فقط — لا يُزوَّر عبر
#     سرّ منشور، والتوكنات تُمنَح وتُتحقَّق داخل العمليّة نفسها (يكفي للاختبار/dev).
def _is_production() -> bool:
    """True إن كانت SAHOOL_ENV∈{production, prod} — متّسقة مع services/auth/mfa_crypto.py.

    تقرأ os.getenv عند الاستدعاء (لا تُجمَّد عند الاستيراد) كي تتمكّن البوّابات التي
    تُقيَّم وقت الإقلاع (مثل بنّاء denylist) من رؤية البيئة الفعليّة.
    """
    return os.getenv("SAHOOL_ENV", "development").strip().lower() in {"production", "prod"}


_IS_PRODUCTION = _is_production()
# strip: مسافات/أسطر لاحقة لا تُحوّل سرّاً ضعيفاً/افتراضيّاً إلى «قويّ» (التفاف على الفحص).
_ENV_SECRET = os.getenv("SAHOOL_JWT_SECRET", "").strip()
_WEAK_SECRET = (
    not _ENV_SECRET or _ENV_SECRET == "dev-secret-CHANGE-IN-PRODUCTION" or len(_ENV_SECRET) < 32
)
# تحصين الإنتاج (fail-closed): RS256 إلزاميّ ما لم يُعطَّل صراحةً للترحيل.
if _IS_PRODUCTION and _refuse_hs256_in_production(
    has_rs256=bool(JWT_PUBLIC_KEY),
    is_production=True,
    allow_hs256_env=os.getenv("SAHOOL_ALLOW_HS256_IN_PROD"),
):
    logger.error(
        "🛑 RS256 مطلوب في الإنتاج: اضبط JWT_PUBLIC_KEY (مفتاح auth العامّ) للتحقّق من توكنات "
        "auth — HS256 لا يُنهي shared trust domain. للترحيل المؤقّت فقط: "
        "SAHOOL_ALLOW_HS256_IN_PROD=1 (مع سرّ HS256 قويّ ≥32)."
    )
    sys.exit(1)
# وضع HS256 (تطوير أو مهرب ترحيل في الإنتاج): يتطلّب سرّاً قويّاً (لا يُزوَّر بسرّ منشور).
if not JWT_PUBLIC_KEY and _WEAK_SECRET and _IS_PRODUCTION:
    logger.error(
        "🛑 SAHOOL_JWT_SECRET غير مضبوط/ضعيف في الإنتاج (وضع HS256) — توقّف. "
        "عيّن سرّاً قويّاً (≥32 محرفاً) أو انتقل إلى RS256 (JWT_PUBLIC_KEY)."
    )
    sys.exit(1)
if _WEAK_SECRET:
    # عشوائيّ لكلّ عمليّة (تطوير فقط). لا نُصدر تحذيراً عند import كي تبقى
    # اختبارات/فحوصات الاستيراد صامتة؛ التحذير التشغيلي يُسجَّل عند startup فقط.
    JWT_SECRET = secrets.token_urlsafe(48)
else:
    JWT_SECRET = _ENV_SECRET
# مفتاح التحقّق: العامّ (RS256) إن ضُبط، وإلّا السرّ المتماثل (HS256).
JWT_VERIFY_KEY = JWT_PUBLIC_KEY if JWT_PUBLIC_KEY else JWT_SECRET

# دخول dev بلا كلمة مرور (/api/v1/auth/{login,signup}) يُصدِر توكناً كامل الصلاحيّة
# من جسم الطلب — تجاوز مصادقة لو وصلته الطلبات. لا يُفعَّل إلّا بإقرار صريح
# (SAHOOL_DEV_AUTH=1) وفي غير الإنتاج. الافتراض **مُعطَّل**: staging/فارغ/غير مضبوط
# لا يكشفه (المصادقة الحقيقيّة عبر خدمة sahool-auth بـbcrypt).
_DEV_AUTH_ENABLED = (
    os.getenv("SAHOOL_DEV_AUTH", "").strip().lower() in ("1", "true", "yes") and not _IS_PRODUCTION
)
if _DEV_AUTH_ENABLED:
    logger.warning("⚠️ SAHOOL_DEV_AUTH مُفعَّل — دخول dev بلا كلمة مرور (تطوير فقط).")

# Offline queue واحد على مستوى التطبيق.
# ⚠️ N2: حالة في الذاكرة → يتطلّب --workers 1. عاملان = طابوران منفصلان =
# تضارب بيانات. قبل رفع العمّال: انقله لـRedis (LIST/Stream لكلّ مستأجر).
_OFFLINE_QUEUE = OfflineQueue(max_per_tenant=1000)


# يُنشأ pool واحد عند الإقلاع لو DATABASE_URL مضبوط؛ وإلّا يبقى None
# (الـendpoints المعتمدة على DB تُرجع 503 بوضوح بدل التعطّل).
# لتشغيل القاعدة: migrations/bootstrap_postgres.sh ثم ضبط DATABASE_URL.
_DB_POOL = None  # asyncpg.Pool | None — مسبح التطبيق (sahool_app، NOBYPASSRLS، معزول)


def get_pool():
    """اعتماديّة: تُرجع الـpool أو 503 لو القاعدة غير مفعّلة."""
    if _DB_POOL is None:
        raise HTTPException(
            status_code=503,
            detail="قاعدة البيانات غير مفعّلة. شغّل migrations/bootstrap_postgres.sh واضبط DATABASE_URL.",
        )
    return _DB_POOL


@asynccontextmanager
async def tenant_connection(user, *, read_only: bool = False, consistent_snapshot: bool = False):
    """يفتح اتّصالاً ضمن معاملة ويضبط سياق المستأجر لتفعيل RLS فعليّاً.

    إصلاح ثغرة عزل المستأجرين: سياسات RLS تعتمد على
    current_setting('app.current_tenant'). بدون ضبطه على الاتّصال، إمّا
    تُرفض الاستعلامات (لو فُرض RLS) أو يقرأ المستأجر بيانات غيره (IDOR).

    الاستخدام:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(...)   # مُرشّحة تلقائيّاً بـRLS
    """
    # Multi-query evidence reads must bind grants, season and assays to a single snapshot.
    if consistent_snapshot and not read_only:
        raise ValueError("consistent_snapshot_requires_read_only")
    isolation = "repeatable_read" if consistent_snapshot else "read_committed"
    pool = get_pool()
    async with pool.acquire() as conn:
        options = {"isolation": isolation, "readonly": True} if read_only else {}
        async with conn.transaction(**options):
            # SET LOCAL — يدوم ضمن المعاملة فقط (آمن مع connection pooling)
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, true), "
                "       set_config('app.current_user_id', $2, true), "
                "       set_config('app.current_role', $3, true)",
                str(user.tenant_id),
                str(user.user_id),
                user.role.value if hasattr(user.role, "value") else str(user.role),
            )
            if await load_farm_scope(conn, user):  # SAHOOL_FARM_SCOPE_ENFORCE + v287 applied
                await conn.execute("SELECT set_config('app.enforce_farm_scope', 'on', true)")
            yield conn


# قائمة بيضاء صريحة دنيا لأنواع الأحداث التي لا يجوز فيها «كتابة عمل بلا حدث»: أحداث
# الحوكمة/المال/تبدّل الحالة (توزيع قرار/تنفيذ، سجلّ قرار/نتيجة، نَسَب التنفيذ، تبدّل
# حالة الصمّام الفيزيائيّ، تعيين/تدقيق المعايرة). لهذه الأنواع: لو فشل إدراج الـoutbox
# يُعاد رفع الخطأ ⇒ تُجهَض معاملة العمل الخارجيّة (لا commit بلا حدثه ⇒ at-least-once).
# أيّ نوع خارج هذه القائمة (تيليمتري/إشارات لينة: تنبيهات، توصيات، إشعارات، تحديث مهمّة،
# إنشاء مزرعة/مخزون/معدّة …) يبقى best-effort (تحذير-ومتابعة) كي لا تتحوّل الإشارة اللينة
# إلى انقطاع صلب. المجهول ⇒ غير حرج افتراضاً (تجنّباً لانقطاعات مفاجئة)، والحرج مُعلَّم هنا.
CRITICAL_EVENT_TYPES: frozenset[str] = frozenset(
    {
        # توزيع/تنفيذ القرار (FOES) — حوكمة موافقات الإرسال (ريّ/تسميد/رشّ) وتنفيذها.
        "DISPATCH_DECISION_RECORDED",
        "DISPATCH_EXECUTION_RECORDED",
        # سجلّ القرار ونتيجته الميدانيّة — رأس سلسلة النَّسَب (decision→outcome).
        "DECISION_RECORDED",
        "OUTCOME_MEASURED",
        # ربط نَسَب التنفيذ الموحّد (lineage) — سلامة سلسلة المساءلة.
        "LINEAGE_LINKED",
        # تبدّل حالة الصمّام الفيزيائيّ — تحوّل حالة فِعليّ (actuator state transition).
        "IRRIGATION_VALVE_STATE_CHANGED",
        # حوكمة المعايرة — تعيين قيمة معايرة مُتحكِّمة (تغيّر سلوك القرار لكلّ منطقة).
        # (CALIBRATION_AUDIT_RECORDED best-effort عمداً: savepoint في _append_calibration_audit)
        "CALIBRATION_OVERRIDE_SET",
        # دليلٌ حقليّ ثابت (PA-003) وسلسلةُ حيازة الحصاد المبصومة: لا صفَّ بلا حدث نَسَبه.
        "YIELD_MAP_INGESTED",
        "HARVEST_LOT_CREATED",
        "CUSTODY_EVENT_RECORDED",
    }
)


async def _emit_domain_event(
    conn, user, event_type_name, entity_type, entity_id, payload, *, critical: bool | None = None
) -> bool:
    """يُصدر حدث domain ضمن نفس معاملة الكتابة (نمط outbox: الحدث + صفّ outbox
    يُكتبان ذرّيّاً مع تغيير الحالة) داخل **savepoint**. يُعيد ``True`` حين كُتب الحدث
    و``False`` حين ابتُلع فشلٌ غير حرج (فيُبلِغ المُنادي الإدامةَ الحقيقيّة — P0).

    سلوك الفشل يحكمه ``critical``:
      - حرج (``critical=True`` أو نوع ضمن ``CRITICAL_EVENT_TYPES``): فشل الإدراج
        **يُعاد رفعه** ⇒ تُجهَض معاملة العمل الخارجيّة (fail-closed: لا commit بلا
        حدثه — يضمن at-least-once للأحداث الحرجة). لا نبتلع الخطأ هنا.
      - غير حرج: يُسجَّل تحذير ويُتابَع (best-effort) — فلا تكسر إشارةٌ لينة (تنبيه/
        توصية/إشعار) مسارَ الكتابة (غياب جداول الأحداث في dev/CI لا يُسقط النقطة).

    ``critical=None`` (الافتراضيّ) ⇒ يُشتقّ من ``CRITICAL_EVENT_TYPES`` حسب النوع،
    فلا حاجة لتعديل كلّ نقطة نداء؛ التمرير الصريح يَغلِب الاشتقاق عند الحاجة.
    """
    from api.event_bus import EventBus, EventSource, EventType

    is_critical = (event_type_name in CRITICAL_EVENT_TYPES) if critical is None else critical

    # اسم حدث غير معروف = خطأ مطوّر (لا فشل قاعدة) — يُكشَف فوراً (KeyError) لا يُبتلَع
    # صامتاً؛ خارج try حتى لا يُخفيه التقاط فشل الإصدار التالي.
    et = EventType[event_type_name]
    try:
        async with conn.transaction():  # SAVEPOINT داخل معاملة tenant_connection
            await EventBus(get_pool(), conn=conn).emit(
                event_type=et,
                entity_type=entity_type,
                entity_id=str(entity_id),
                tenant_id=str(user.tenant_id),
                payload=payload,
                source=EventSource.WEB,
                actor_id=str(user.user_id),
            )
    except Exception as e:  # noqa: BLE001
        if is_critical:
            # fail-closed: حدث حرج تعذّرت كتابته للـoutbox ⇒ أعِد الرفع كي تُجهَض
            # معاملة العمل الخارجيّة (لا «كتابة عمل بلا حدثها الحرج»).
            logger.error("emit حدث حرج %s فشل ⇒ إجهاض المعاملة: %s", event_type_name, e)
            raise
        # غير حرج: فشل الإصدار (غياب جداول/DB) لا يكسر الكتابة (تصميم متعمّد).
        logger.warning("emit %s تخطّي: %s", event_type_name, e)
        return False
    return True


_rate_buckets: dict[str, tuple[int, float]] = {}  # client → (count, window_start_epoch)


# الحدّ الأقصى الصلب لنافذة القائمة — سقف أمان يمنع over-fetch على القوائم غير
# المحدودة (alerts/activities…) مهما طلب العميل.
_LIST_WINDOW_MAX = 500


_LIST_WINDOW_DEFAULT = 100


def _clamp_list_window(
    limit: int | None,
    offset: int | None,
    *,
    default: int = _LIST_WINDOW_DEFAULT,
    maximum: int = _LIST_WINDOW_MAX,
) -> tuple[int, int]:
    """يحُدّ نافذة القائمة (limit/offset) لتقييد القوائم غير المحدودة — دالّة نقيّة.

    - ``limit``: غياب ⇒ ``default``؛ وإلّا يُقصَر إلى المجال [1, ``maximum``] (يمنع
      طلب صفوف لا نهائيّة + تحميل DOM زائد في الواجهة).
    - ``offset``: غياب/سالب ⇒ 0؛ وإلّا قيمته (للترقيم المستقبليّ).
    يُرجِع (limit, offset) جاهزَين للاستعلام. لا I/O — قابل للاختبار offline.
    """
    lim = default if limit is None else max(1, min(int(limit), maximum))
    off = 0 if offset is None else max(0, int(offset))
    return lim, off


_build_versioned_update = field_commands.versioned_update


# تطبيع الأدوار عبر حدود الخدمات: خدمة auth تُصدر admin/expert/farmer، والنواة
# تستخدم النموذج الخماسي (owner/manager/agronomist/worker/viewer). يطابق
# frontend/src/lib/permissions.ts (ROLE_ALIASES) حتى لا يهبط 'admin' صامتاً إلى
# أدنى صلاحية. fail-closed: المجهول/الناقص ⇒ viewer (أقلّ صلاحية، مبدأ "شكّ = منع").
_ROLE_ALIASES: dict[str, UserRole] = {
    "owner": UserRole.OWNER,
    # 'admin' (خدمة الهويّة تُصدِر admin/expert/farmer فقط) ⇒ OWNER، مطابقةً لما
    # تفترضه الواجهة (frontend/src/lib/permissions.ts: admin→owner) ولِواقع أنّ
    # 'admin' هو مالك المستأجِر العمليّ — وإلّا لُحجِب كلّ admin عن بيانات حقله (403).
    # حوكمة platform_admin ≠ tenant_owner تبقى محفوظة عبر سلسلة دور صريحة منفصلة
    # ('platform_admin' أدناه) لا عبر اسم 'admin' العامّ.
    "admin": UserRole.OWNER,
    "platform_admin": UserRole.PLATFORM_ADMIN,
    "manager": UserRole.MANAGER,
    "agronomist": UserRole.AGRONOMIST,
    "expert": UserRole.AGRONOMIST,
    "worker": UserRole.WORKER,
    "farmer": UserRole.WORKER,
    "viewer": UserRole.VIEWER,
}


def _normalize_role(raw: str | None) -> UserRole:
    """يطبّع دور الـJWT للنموذج الخماسي. fail-closed: مجهول/ناقص ⇒ viewer."""
    if not raw:
        return UserRole.VIEWER
    return _ROLE_ALIASES.get(str(raw).strip().lower(), UserRole.VIEWER)


def create_token(user: UserSchema) -> str:
    payload = {
        "sub": user.user_id,
        "tenant_id": user.tenant_id,
        "role": user.role.value,
        "name_ar": user.name_ar,
        "aud": "sahool",  # توحيد: يطابق auth ويُقبل عبر كلّ الخدمات
        "iss": "sahool-platform",  # المُصدِر — تفرضه الخدمات للتحقّق من مصدر التوكن
        "jti": secrets.token_hex(16),  # معرّف توكن فريد — يتيح الإبطال (denylist)
        "iat": (issued := datetime.now(UTC)),  # لحظةٌ **واحدة** يُشتقّ منها الحقلان
        "exp": issued + timedelta(hours=JWT_EXPIRY_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _build_denylist():
    """backend الإبطال: Redis (مشترك مع auth) إن توفّر DENYLIST_REDIS_URL/REDIS_URL وحيّ، وإلّا ذاكرة.

    fail-safe (تطوير): أيّ تعذّر اتّصال/استيراد ⇒ ذاكرة (يُبطِل داخل العمليّة على الأقلّ،
    مع fail-open على الفحص). الإنتاج متعدّد العمّال يحتاج Redis لمشاركة الإبطال.

    حوكمة #408 — Redis إلزاميّ في الإنتاج (fail-closed): الذاكرة لا تُشارَك بين العمّال
    وتفقد الإبطالات عند إعادة التشغيل، و«fail-open على الفحص» يُمرّر التوكنات المُبطَلة.
    لذا في الإنتاج (SAHOOL_ENV=production) نرفض الإقلاع إن غاب Redis بدل التنازل صامتاً.
    """
    url = denylist_redis_url()
    if url:
        try:
            import redis as _redis

            client = _redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
            client.ping()
            logger.info("denylist: Redis مفعّل (إبطال مشترك مع auth)")
            return RedisDenylist(client)
        except Exception as e:  # noqa: BLE001 — تعذّر Redis
            if _is_production():
                raise RuntimeError("Redis مطلوب في الإنتاج — الإبطال/lockout fail-closed") from e
            logger.warning("denylist: تعذّر Redis (%s) — fallback ذاكرة داخل العمليّة", e)
    elif _is_production():
        # لا REDIS_URL أصلاً في الإنتاج ⇒ رفض الإقلاع (لا إبطال مشترك ممكن).
        raise RuntimeError("Redis مطلوب في الإنتاج — الإبطال/lockout fail-closed")
    return InMemoryDenylist()


_DENYLIST = _build_denylist()


def get_current_user(
    authorization: str = Header(None),
    request: Request = None,  # FastAPI يحقنه؛ المستدعي المباشر بلا طلب ⇒ فعلٌ غير آمن
) -> UserSchema:
    """يستخرج المستخدم من JWT. fail-closed."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.replace("Bearer ", "", 1)
    try:
        payload = decode_access_token(
            token, JWT_VERIFY_KEY, algorithm=JWT_VERIFY_ALGORITHM, backend="pyjwt", site="platform"
        )
    except InvalidTokenError as e:
        logging.warning("JWT validation failed: %s", type(e).__name__)
        raise HTTPException(status_code=401, detail="Invalid token") from e

    # تدقيق B: افرض المُصدِر بعد فكّ ناجح — توكن من مُصدِر مجهول يُرفَض كتوكن غير صالح.
    if payload.get("iss") not in _ALLOWED_ISS:
        raise HTTPException(status_code=401, detail="Invalid token issuer")

    # إبطال: jti مُبطَل (خروج) أو iat أقدم من أرضيّة auth (إبطال كلّ الجلسات) ⇒ 401 رغم سريانه.
    status = revocation_status(_DENYLIST, payload)
    if status == REVOCATION_REVOKED:
        raise HTTPException(status_code=401, detail="التوكن مُبطَل — سجّل الدخول من جديد")
    # C-02 + قرار المالك (2026-11-14): تعذّرُ التحقّق أثناء التشغيل ⇒ القراءة الآمنة
    # (GET/HEAD/OPTIONS) تمرّ بتحذير، والكتابة 503 في الإنتاج (السياسة في core.jwt_denylist).
    if status == REVOCATION_UNVERIFIABLE:
        if not unverifiable_allows(getattr(request, "method", None), production=_is_production()):
            raise _revocation_unverifiable()
        if request is not None:  # قراءةٌ مُرِّرت: المسار الصارم (require_permission) يقرأ العلامة
            request.state.revocation_unverifiable = True

    role = _normalize_role(payload.get("role"))

    # توكن ناقص الحقول الأساسيّة → 401 (لا 500). استخدم .get ثمّ تحقّق.
    sub = payload.get("sub")
    tenant_id = payload.get("tenant_id")
    if not sub or not tenant_id:
        raise HTTPException(status_code=401, detail="Token missing required claims")

    return UserSchema(
        user_id=sub,
        tenant_id=tenant_id,
        role=role,
        name_ar=payload.get("name_ar", ""),
    )


def _revocation_unverifiable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "token_revocation_unverifiable",
            "message": "تعذّر التحقّق من إبطال التوكن — أعد المحاولة لاحقاً",
        },
    )


def require_permission(permission: Permission, *, strict_revocation: bool | None = None):
    """تبعيّة FastAPI: تُصادِق (JWT) ثمّ تفرض صلاحية الدور — fail-closed 403.

    ``strict_revocation`` (مراجعة #1449): قراءةٌ مرّت والإبطال مجهول (المخزن ساقط) تُرَدّ 503 في
    الإنتاج إن كان المسار صارماً. الافتراضيّ ``strict_revocation_for(permission)``: كلّ صلاحية غير
    ``:view`` (إدارة/تنفيذ/موافقة/منصّة). ``True`` صراحةً لـGET بأثرٍ جانبيّ تحت صلاحية عرض.

    تربط طبقة HTTP بمحرّك الصلاحيات (core.authorization) الذي كان مفروضاً في خطّ
    التوصيات فقط لا عند نقاط الـHTTP. تُرجِع المستخدم فيبقى جسد الـendpoint بلا
    تغيير:
        user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD))

    العزل بين المستأجرين يبقى على RLS + tenant_id؛ هذه الطبقة تفصل الصلاحيات
    *داخل* المستأجر (الفجوة المعياريّة: RBAC غير مفروض في platform).
    """

    strict = (
        strict_revocation_for(permission.value) if strict_revocation is None else strict_revocation
    )

    def _dep(
        user: UserSchema = Depends(get_current_user),
        request: Request = None,  # FastAPI يحقنه؛ النداء المباشر (اختبارات) بلا طلب ⇒ لا علامة
    ) -> UserSchema:
        marked = getattr(getattr(request, "state", None), "revocation_unverifiable", False)
        if strict and marked and _is_production():
            raise _revocation_unverifiable()
        if not has_permission(user, permission):
            # سجلّ تدقيق الرفض الأمنيّ (صلاحية غير كافية) — يُرى عبر /admin/security/denials.
            from core.tenant_audit import AUDIT

            AUDIT.record(
                "permission",
                user_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                action=permission.value,
                reason_ar=f"الدور '{user.role.value}' لا يملك الصلاحية",
            )
            raise HTTPException(
                status_code=403,
                detail=f"الدور '{user.role.value}' لا يملك صلاحية '{permission.value}'",
            )
        return user

    return _dep


def _reverse_geocode(lat: float | None, lon: float | None) -> tuple[str | None, str | None]:
    """يكشف آليّاً الدولة + الإقليم (المحافظة) من مركز الحقل — دالّة نقيّة offline.

    الدولة = "اليمن" إن وقعت النقطة داخل YEMEN_BBOX (geospatial_integrity)، وإلّا
    "غير محدّد". الإقليم = المحافظة اليمنيّة عبر geo_zone_locator (صناديق إحداثيّة
    + الأصغر/الأدقّ عند التداخل). تُعاد (country, region)؛ region قد يكون None خارج
    اليمن أو خارج المحافظات المعرّفة. لا I/O — قابلة للاختبار دون قاعدة/شبكة.
    """
    from api.geo_zone_locator import locate_field
    from api.geospatial_integrity import YEMEN_BBOX

    if lat is None or lon is None:
        return None, None

    inside_yemen = (
        YEMEN_BBOX["min_lat"] <= lat <= YEMEN_BBOX["max_lat"]
        and YEMEN_BBOX["min_lng"] <= lon <= YEMEN_BBOX["max_lng"]
    )
    country = "اليمن" if inside_yemen else "غير محدّد"

    region: str | None = None
    if inside_yemen:
        loc = locate_field(lat, lon)
        if loc.get("supported"):
            gov = loc.get("governorate_ar")
            # locate_field يُرجع نصّاً افتراضيّاً عند تعذّر المطابقة الدقيقة
            if gov and gov != "غير محدّدة بدقّة":
                region = gov
    return country, region


def _db_unavailable(action_ar: str, exc: Exception) -> HTTPException:
    """يحوّل خطأ DB (انقطاع اتّصال، عمود/هجرة غير مطبّقة…) إلى 503 صريح بدل 500.

    يُبقي الـendpoint مطابقاً للموثَّق (والواجهة تعرض فشلاً صادقاً لا «خطأ غير
    متوقّع»). يُعاد استخدامه في قراءة/كتابة الحقول.
    """
    logging.warning("fields DB error during %s: %s", action_ar, type(exc).__name__)
    return HTTPException(
        status_code=503,
        detail=f"تعذّر {action_ar} (القاعدة غير متاحة أو الهجرات غير مطبّقة). حاول لاحقاً.",
    )


async def _assert_field_in_tenant(conn, field_id: str) -> None:
    """يتأكّد أنّ الحقل يخصّ المستأجِر (RLS) قبل ربط موسم به — 404 وإلّا."""
    exists = await conn.fetchval("SELECT 1 FROM fields WHERE field_id = $1", field_id)
    if not exists:
        raise HTTPException(status_code=404, detail="الحقل غير موجود ضمن هذا المستأجِر")


async def _active_alerts(conn, tenant_id, field_id: str) -> list[tuple]:
    """``(type, severity, title)`` of a field's active alerts, for one who is about to add to them.

    One writer at a time until the transaction ends: two that read together would each find the
    alert missing, and both would tell it. The wait has the limit of ``take_lock``.
    """
    from api.idempotency import take_lock

    await take_lock(
        conn,
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"field_alerts:{str(tenant_id).lower()}:{field_id}",
    )
    rows = await conn.fetch(
        "SELECT DISTINCT alert_type, severity, title_ar FROM alerts"
        " WHERE tenant_id = $1::uuid AND field_id = $2 AND status = 'active'",
        str(tenant_id),
        field_id,
    )
    return [tuple(r) for r in rows]


_ACTIVITY_TYPES = {
    "planting",
    "fertilization",
    "irrigation",
    "spraying",
    "pruning",
    "harvest",
    "scouting",
}


def _activity_event_type(activity_type: str, status: str) -> str:
    """يربط نوع النشاط + حالته (done/planned) بحدث عمليّة محدَّد (operation.*) حين
    ينطبق، وإلّا ACTIVITY_RECORDED العامّ — لإثراء سجلّ الأحداث بدلالة أدقّ.

    يفوّض إلى `field_aggregate.activity_event_for` (مصدر واحد للدلالة) ويُرجِع اسم
    العضو (لتوافق `_emit_domain_event` الذي يستقبل الاسم)."""
    from api.field_aggregate import activity_event_for

    return activity_event_for(activity_type, status).name


def _row_to_activity(r) -> ActivitySummary:
    def _obj(v):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (ValueError, TypeError):
                return {}
        return v or {}

    def _d(v):
        return v.isoformat() if v is not None else None

    return ActivitySummary(
        activity_id=r["activity_id"],
        field_id=r["field_id"],
        season_id=r["season_id"],
        activity_type=r["activity_type"],
        title_ar=r["title_ar"],
        details=_obj(r["details"]),
        scheduled_for=_d(r["scheduled_for"]),
        performed_on=_d(r["performed_on"]),
        status=r["status"],
        created_at=r["created_at"].isoformat() if r["created_at"] else None,
    )


_TASK_STATUSES = {"pending", "in_progress", "completed", "cancelled"}


_TASK_COLS = (
    "task_id, field_id, task_type, priority, status, recommended_date, "
    "estimated_duration_min, estimated_cost_usd, actual_cost_usd, source_scouting_pin_id, assigned_to, notes, photo_url, "
    "completed_at, created_at, satellite_sources::text AS satellite_sources, terrain_sources::text AS terrain_sources"
)


def _row_to_task(r, user: UserSchema | None = None) -> TaskSummary:
    return TaskSummary(
        terrain_sources=json.loads(r.get("terrain_sources") or "[]"),
        satellite_sources=json.loads(r.get("satellite_sources") or "[]"),
        task_id=str(r["task_id"]),
        field_id=r["field_id"],
        task_type=r["task_type"],
        priority=r["priority"] if r["priority"] is not None else 3,
        status=r["status"],
        recommended_date=r["recommended_date"].isoformat()
        if r["recommended_date"] is not None
        else None,
        estimated_duration_min=r["estimated_duration_min"],
        estimated_cost_usd=float(r["estimated_cost_usd"])
        if r["estimated_cost_usd"] is not None
        else None,
        actual_cost_usd=r.get("actual_cost_usd")
        if user and has_permission(user, Permission.ANALYTICS_VIEW)
        else None,
        source_scouting_pin_id=r.get("source_scouting_pin_id"),
        assigned_to=r["assigned_to"],
        notes=r["notes"],
        photo_url=r["photo_url"],
        completed_at=r["completed_at"].isoformat() if r["completed_at"] is not None else None,
        created_at=r["created_at"].isoformat() if r["created_at"] is not None else None,
    )


def _row_to_soil_test(r) -> SoilLabTestSummary:
    def _obj(v):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (ValueError, TypeError):
                return {}
        return v or {}

    def _d(v):
        return v.isoformat() if v is not None else None

    return SoilLabTestSummary(
        test_id=r["test_id"],
        field_id=r["field_id"],
        status=r["status"],
        lab_name=r["lab_name"],
        sampled_on=_d(r["sampled_on"]),
        result=_obj(r["result"]),
        notes_ar=r["notes_ar"],
        approved_by=r["approved_by"],
        published_at=_d(r["published_at"]),
        created_at=_d(r["created_at"]),
    )


_NOTIF_EVENT_TYPES = {
    "satellite",
    "weather_alert",
    "pest_alert",
    "irrigation_rec",
    "fertilizer_rec",
    "low_stock",
    "task_assigned",
    "economic_analysis",
    # أنواع تنبيهات الحقل (v36) — لتطابق التوجيه مع alert_type الفعليّ.
    "low_moisture",
    "heavy_rain",
    "drought_risk",
    "flood_risk",
    "vegetation_stress",
    "disease_risk",
    "heat_stress",
    "frost_risk",
    "other",
}


def _row_to_prefs(r) -> NotificationPreferences:
    """يطبّع صفّ notification_preferences إلى نموذج الاستجابة (event_types قائمة)."""
    raw_events = r["event_types"]
    if isinstance(raw_events, str):
        try:
            raw_events = json.loads(raw_events)
        except (ValueError, TypeError):
            raw_events = []
    return NotificationPreferences(
        email_enabled=bool(r["email_enabled"]),
        email_address=r["email_address"],
        sms_enabled=bool(r["sms_enabled"]),
        sms_number=r["sms_number"],
        push_enabled=bool(r["push_enabled"]),
        push_token=r["push_token"],
        whatsapp_enabled=bool(r["whatsapp_enabled"]),
        whatsapp_number=r["whatsapp_number"],
        event_types=list(raw_events) if raw_events else [],
        min_severity=r["min_severity"],
    )


_PREF_SELECT_COLS = (
    "email_enabled, email_address, sms_enabled, sms_number, "
    "push_enabled, push_token, whatsapp_enabled, whatsapp_number, "
    "event_types, min_severity"
)


async def _log_alert_deliveries(conn, user, alert: AlertSummary) -> None:
    """يحسب قنوات تسليم تنبيه مُنشأ ويُسلّمه عبر مُرسِل حقيقيّ، ثمّ يُسجّل النتيجة.

    يقرأ تفضيلات المستخدم، يبني NotificationPrefs/AlertInput، ويستدعي
    alert_delivery.deliver بمُرسِل حقيقيّ (real_channel_sender): إرسال فعليّ
    عبر القنوات المهيّأة (بريد/SMS/واتساب/تلغرام/Push)، و'logged_not_sent' لغير
    المهيّأة (لا ادّعاء إرسال). غير كاسر: أيّ خطأ (قراءة التفضيلات أو التسليم)
    يُبتلَع ويُسجَّل تحذيراً فلا يفشل إنشاء التنبيه.
    """
    from api.alert_delivery import AlertInput, NotificationPrefs, deliver
    from api.alert_senders import real_channel_sender

    try:
        row = await conn.fetchrow(
            f"SELECT {_PREF_SELECT_COLS} FROM notification_preferences "
            "WHERE tenant_id = $1::uuid AND user_ref = $2",
            str(user.tenant_id),
            str(user.user_id),
        )
    except Exception as e:  # noqa: BLE001 — تسجيل تسليم لا يكسر إنشاء التنبيه
        logger.warning("تعذّر قراءة تفضيلات الإشعار للتسليم: %s", e)
        return
    if row is None:
        return
    prefs_model = _row_to_prefs(row)
    prefs = NotificationPrefs(
        email_enabled=prefs_model.email_enabled,
        email_address=prefs_model.email_address,
        sms_enabled=prefs_model.sms_enabled,
        sms_number=prefs_model.sms_number,
        push_enabled=prefs_model.push_enabled,
        push_token=prefs_model.push_token,
        whatsapp_enabled=prefs_model.whatsapp_enabled,
        whatsapp_number=prefs_model.whatsapp_number,
        event_types=prefs_model.event_types or None,
        min_severity=prefs_model.min_severity,
    )
    alert_input = AlertInput(
        alert_type=alert.alert_type,
        severity=alert.severity,
        title_ar=alert.title_ar,
        message_ar=alert.message_ar,
        field_id=alert.field_id,
    )
    # مُرسِل حقيقيّ (بريد/SMS/واتساب/تلغرام/Push عند تهيئتها، وإلّا logged_not_sent).
    # متزامن (I/O) فنشغّله في خيط كي لا يحجب حلقة الأحداث. غير كاسر: أيّ استثناء
    # تسليم (شبكة/SMTP) يُبتلَع ويُسجَّل — لا يفشل إنشاء التنبيه.
    try:
        plan = await asyncio.to_thread(deliver, prefs, alert_input, real_channel_sender)
    except Exception as e:  # noqa: BLE001 — تسليم لا يكسر الإنشاء
        logger.warning("تعذّر تسليم التنبيه %s عبر القنوات: %s", alert.alert_id, e)
        return
    for channel, ok, detail in plan.results:
        logger.info(
            "تسليم تنبيه %s ← قناة=%s نجَح=%s (%s)",
            alert.alert_id,
            channel,
            ok,
            detail,
        )


async def _read_alert_policy(conn):
    """The tenant's alert-threshold overrides, or None for the defaults (best-effort)."""
    try:
        row = await conn.fetchrow(
            "SELECT value FROM settings WHERE scope = 'platform' AND key = 'alert_thresholds'"
        )
        if row is None:
            return None
        value = row["value"]
        return json.loads(value) if isinstance(value, str) else value
    except Exception:  # noqa: BLE001 — best-effort: any error means the defaults
        return None


# The mean is compared with what the crop's stage of today should show, so only a recent one
# counts: a new image that is refused leaves the older mean in its place.
_CURRENT_NDVI = (
    f"CASE WHEN last_ndvi_date BETWEEN CURRENT_DATE - {int(DEFAULT_MAX_NDVI_AGE_DAYS)}"
    " AND CURRENT_DATE + 1"
    " THEN last_ndvi_mean END AS ndvi"
)


async def alert_run_context(conn) -> dict:
    """PERF-05: what an all-fields alert run reads once instead of once per field.

    The policy is tenant-wide and the NDVI means come from one table, so both are read in
    one statement each for the whole run. RLS scopes both to the caller's tenant.
    """
    rows = await conn.fetch(
        f"SELECT field_id, last_ndvi_date, {_CURRENT_NDVI} FROM imagery_automation_fields"
    )
    return {
        "policy": await _read_alert_policy(conn),
        "ndvi": {r["field_id"]: r["ndvi"] for r in rows},
        "ndvi_dates": {r["field_id"]: r["last_ndvi_date"] for r in rows},
    }


async def record_generated_alert(conn, user, field_id, alert, active, trace) -> str | None:
    """Record an escalation and its evidence under the caller's _active_alerts lock."""
    from uuid import uuid4

    from api.alert_rules import previous_severity, says_nothing_new

    told = (alert.alert_type, alert.severity, alert.title_ar)
    if says_nothing_new(told, active):
        return None
    alert_id = "alr_" + uuid4().hex[:12]
    await conn.execute(
        """INSERT INTO alerts
            (alert_id, tenant_id, field_id, alert_type, severity, title_ar, message_ar, status)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, 'active')""",
        alert_id,
        str(user.tenant_id),
        field_id,
        alert.alert_type,
        alert.severity,
        alert.title_ar,
        alert.message_ar,
    )
    await _emit_domain_event(
        conn,
        user,
        "ALERT_CREATED",
        "alert",
        alert_id,
        {
            **trace,
            "severity": alert.severity,
            "alert_type": alert.alert_type,
            "field_id": field_id,
            "previous_severity": previous_severity(told, active),
        },
    )
    active.append(told)
    return alert_id


async def _evaluate_field_alerts_persist(
    user: UserSchema, field_id: str, run_context: dict | None = None
) -> tuple[list[AlertSummary], int, list[str], dict]:
    """ينفّذ تقييم تنبيهات حقل واحد ويُدرِج الجديد منها في alerts (v36).

    منطق مشترك بين endpoint الحقل المفرد (/fields/{id}/alerts/evaluate) وتشغيل
    «كلّ الحقول» الدوريّ (/automation/alerts/run) — لتفادي التكرار. يبني السياق
    من الطقس الحيّ (weather-service) ومحصول/مرحلة الموسم النشط، يُشغّل قواعد التنبيه
    النقيّة (api.alert_rules)، ثمّ يُدرِج النتائج مع تجاوز أيّ نوع تنبيه له تنبيه
    'active' قائم بشدّته أو أشدّ (dedupe): التحذيرُ القائم لا يحجب الحرج.

    يُرجع (created, skipped_existing, not_evaluated, assessment). يرفع HTTPException عند تعذّر القاعدة/الطقس
    أو غياب الحقل (404/422/503) — المُستدعي المفرد يُمرّره؛ تشغيل «كلّ الحقول»
    يلتقطه ليتدهور رشيقاً (يتخطّى الحقل، لا 500).
    """
    from dataclasses import asdict

    from api.alert_exposure import field_assessment, field_exposure, forecast_peak
    from api.alert_rules import (
        FieldAlertContext,
        alert_types_without_data,
        evaluate_field_alerts,
        thresholds_from_policy,
    )
    from api.soil_telemetry import decision_soil_moisture
    from api.weather_advice import irrigation_advice
    from api.weather_service_client import current_reading, forecast_readings

    # سياسة عتبات التنبيهات لكلّ مستأجِر (best-effort): تُضبَط عبر النقطة الموجودة
    #   PUT /api/v1/settings  مع scope='platform', key='alert_thresholds',
    #   value = قاموس تجاوزات (مثل {"LOW_MOISTURE_SOIL_PCT": 20}).
    # نقرؤها داخل الاتّصال المنطاقيّ القائم (RLS يحصره بالمستأجِر). أيّ خطأ ⇒ None،
    # و thresholds_from_policy(None) يُرجع الافتراضات ⇒ سلوك مطابق تماماً للسابق.
    alert_policy = None
    try:
        async with tenant_connection(user) as conn:
            scope = await field_exposure(conn, user.tenant_id, field_id)
            lat, lon = scope["point"]["lat"], scope["point"]["lon"]
            crop, stage, days_since_sowing = (
                scope["crop"],
                scope["growth_stage"],
                scope["days_since_sowing"],
            )
            # رطوبة تربة حيّة من telemetry الأجهزة (إن وُجدت) — تُغذّي قاعدة low_moisture.
            soil_reading = await _latest_soil_moisture(conn, field_id)
            # NDVI الحاليّ من آخر صورة Sentinel (imagery_automation يكتب last_ndvi_mean) —
            # يُغذّي قاعدة vegetation_stress (هبوط النباتيّ ⇒ تنبيه كشف ميدانيّ).
            if run_context is not None:
                ndvi_current = run_context["ndvi"].get(field_id)
                ndvi_date = run_context["ndvi_dates"].get(field_id)
                alert_policy = run_context["policy"]
            else:
                ndvi = await conn.fetchrow(
                    f"SELECT last_ndvi_date, {_CURRENT_NDVI} FROM imagery_automation_fields WHERE field_id = $1",
                    field_id,
                )
                ndvi_current = ndvi["ndvi"] if ndvi else None
                ndvi_date = ndvi["last_ndvi_date"] if ndvi else None
                alert_policy = await _read_alert_policy(conn)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة سياق الحقل", e) from e

    try:
        forecast = await forecast_readings(lat, lon, days=3)
        current = await current_reading(lat, lon)
    except Exception as e:  # noqa: BLE001 — أيُّ تعذّرٍ لخدمة الطقس (502/504/4xx أيضاً) ⇒ 503 الموثَّق
        raise HTTPException(
            status_code=503,
            detail="تعذّر جلب الطقس (خدمة الطقس غير متاحة). حاول لاحقاً.",
        ) from e

    # SOIL-MOISTURE-ELIGIBILITY-01: المؤهَّلةُ وحدَها (جودة/عمر/وحدة) تبلغ التوصيةَ والتنبيه.
    # Finish provider I/O before checking sensor expiry or opening the write transaction.
    historical_rain = await _historical_rain_3d_mm(lat, lon, None)
    assessed_at = datetime.now(UTC)
    soil_pct, soil_unit_kind = decision_soil_moisture(soil_reading, now=assessed_at)
    today = forecast[0] if forecast else None
    # احتياج الريّ الصافي (FAO-56) — يُستخدم لقاعدة low_moisture حين لا قراءة تربة.
    irrigation_need_mm: float | None = None
    recent_rain, fc_rain_48h, rain_fc_3d = alert_rain_context(forecast)
    if today is not None and today.et0_mm is not None and None not in (recent_rain, fc_rain_48h):
        from core.season_phenology import resolve_crop_id, stage_kc

        # Kc طوريّ (FAO-56) من بطاقة المحصول إن توفّرت phenology وعمر المحصول — أدقّ
        # من اشتقاق المرحلة الخشن داخل irrigation_advice؛ None ⇒ سلوك ثابت (رجعيّ).
        kc_phen = stage_kc(resolve_crop_id(crop), days_since_sowing)
        advice = irrigation_advice(
            et0_mm=today.et0_mm,
            crop=crop,
            stage=stage,
            rain_recent_mm=recent_rain,
            forecast_rain_mm=fc_rain_48h,
            soil_moisture_pct=soil_pct,
            kc_override=kc_phen,
            soil_moisture_unit_kind=soil_unit_kind,
        )
        irrigation_need_mm = advice.get("recommended_mm")

    # مطر آخر ٣ أيام تاريخيّاً (disease_risk = رطوبة سابقة)؛ fallback للتوقّع.
    rain_hist_3d = historical_rain if historical_rain is not None else rain_fc_3d
    # خطّ أساس NDVI متوقّع حسب الطور (قرينة محافِظة: النباتيّ يرتفع خلال النموّ ويبلغ
    # ذروته في mid). يُقارَن بـndvi_current؛ هبوط معتبَر ⇒ تنبيه كشف ميدانيّ (لا تشخيص).
    # غياب الطور/NDVI ⇒ None ⇒ القاعدة لا تُطلَق (صدق، لا إنذار كاذب).
    _STAGE_EXPECTED_NDVI = {"initial": 0.35, "development": 0.55, "mid": 0.65, "late": 0.45}
    ndvi_baseline = _STAGE_EXPECTED_NDVI.get(stage) if ndvi_current is not None else None
    ctx = FieldAlertContext(
        field_id=field_id,
        soil_moisture_pct=soil_pct,  # رطوبة تربة حيّة من telemetry إن وُجدت، وإلّا None.
        soil_moisture_unit_kind=soil_unit_kind,
        irrigation_need_mm=irrigation_need_mm,
        forecast_rain_mm=rain_fc_3d,
        temp_c=current.temperature_c,
        humidity_pct=current.humidity_pct,
        rain_mm_3d=rain_hist_3d,
        tmax_c=today.temp_max_c if today is not None else None,
        tmin_c=today.temp_min_c if today is not None else None,
        crop=crop,
        growth_stage=stage,  # طور خاصّ بالمحصول ⇒ تصعيد الإجهاد عند التزهير (mid)
        ndvi_current=float(ndvi_current) if ndvi_current is not None else None,
        ndvi_baseline=ndvi_baseline,
        season_id=scope["season_id"],
        weather_point_covered=scope["point_covered"],
        historical_rain_mm_3d=historical_rain,
        forecast_peak_daily_mm=forecast_peak(forecast, rain_fc_3d, assessed_at.date()),
    )
    # نمرّر عتبات المستأجِر (أو الافتراضات حين لا سياسة). thresholds_from_policy(None)
    # == AlertThresholds() ⇒ مسار «لا سياسة» مطابق تماماً للسلوك السابق.
    thresholds = thresholds_from_policy(alert_policy)
    generated = evaluate_field_alerts(ctx, thresholds=thresholds)
    assessment = field_assessment(
        ctx, scope, current, soil_reading, ndvi_date, thresholds, now=assessed_at
    )

    created: list[AlertSummary] = []
    skipped = 0
    try:
        async with tenant_connection(user) as conn:
            # التنبيهات النشطة القائمة لهذا الحقل (dedupe على النوع وشدّته).
            active = await _active_alerts(conn, user.tenant_id, field_id)
            if generated and scope != await field_exposure(
                conn, user.tenant_id, field_id, lock=True
            ):
                raise HTTPException(409, "تغيّر الحقل أو الموسم أثناء تقييم التنبيهات. أعد التقييم.")
            for ga in generated:
                trace = {
                    "season_id": scope["season_id"],
                    "geometry_digest": scope["geometry_digest"],
                    "point_covered": scope["point_covered"],
                }
                if ga.alert_type in assessment["missing_inputs"]:
                    trace["assessment"] = assessment
                alert_id = await record_generated_alert(conn, user, field_id, ga, active, trace)
                if alert_id is None:
                    skipped += 1
                    continue
                created.append(
                    AlertSummary(
                        alert_id=alert_id, field_id=field_id, status="active", **asdict(ga)
                    )
                )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق لا 500
        raise _db_unavailable("حفظ التنبيهات المُولَّدة", e) from e

    return created, skipped, alert_types_without_data(ctx), assessment


def _parse_date(value: str | None, field: str) -> date | None:
    """يحوّل سلسلة ISO (YYYY-MM-DD) إلى date؛ يرفع 400 واضحة على قيمة غير صالحة
    بدل تمريرها للقاعدة فتُسقِط 500 (ملاحظة المراجعة). فارغة/None ⇒ None."""
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400, detail=f"تاريخ غير صالح في {field} — استخدم صيغة YYYY-MM-DD"
        ) from None


_trueup_engine = TrueUpEngine()  # pure-compute mode (pool=None)


_rx_generator = PrescriptionGenerator()


def _parse_iso_utc(value: str) -> datetime:
    """يحلّل تاريخ ISO ويضمن أنّه واعٍ بالمنطقة (UTC افتراضاً).

    H8 FIX: `fromisoformat` لتاريخ بلا إزاحة يُنتج datetime ساذجاً، فطرحه من
    `datetime.now(timezone.utc)` يرمي TypeError (= 500). هنا نطبّع للمنطقة
    ونُرجع 422 للمدخل غير القابل للتحليل بدل 500.
    """
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as err:
        raise HTTPException(status_code=422, detail=f"تاريخ ISO غير صالح: {value!r}") from err
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


# يجلب أحداث الحقل من events table (RLS مُطبَّق) ويستنتج القضايا المتكرّرة.
# يستهلكه memory_adapter في حلقة القرار (run_field_intelligence).
def _issue_tags_from_event(event_type: str, payload: dict) -> list[str]:
    """يستنتج وسوم القضايا من نوع الحدث/الحمولة (للكشف عن التكرار).

    صدق: استنتاج صريح من البيانات الموجودة، لا تخمين. القضايا الزراعيّة
    المتكرّرة (ملوحة/إجهاد مائي/آفة/تدهور) تُغني القرار بالسياق التاريخي.
    """
    tags: list[str] = []
    et = (event_type or "").lower()
    p = payload or {}
    # من نوع الحدث
    if "salin" in et or p.get("salinity_class") in ("critical", "moderate"):
        tags.append("ملوحة")
    if "water_stress" in et or "drought" in et or p.get("water_stress"):
        tags.append("إجهاد مائي")
    if "pest" in et or "disease" in et or p.get("pest_detected"):
        tags.append("آفة")
    if "degrad" in et or (p.get("degraded_pct") or 0) >= 10:
        tags.append("تدهور")
    if "heat" in et or p.get("heat_risk", 0) and p.get("heat_risk", 0) >= 0.7:
        tags.append("إجهاد حراري")
    return tags


def _build_walk_plan(req: WalkPlanRequest):
    try:
        method = ApplicationMethod(req.method)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"طريقة غير معروفة: {req.method}") from None
    equip = EquipmentSpec(
        terrace_area_m2=req.equipment.terrace_area_m2,
        cap_weight_kg=req.equipment.cap_weight_kg,
        tank_capacity_l=req.equipment.tank_capacity_l,
        tree_spacing_m2=req.equipment.tree_spacing_m2,
        can_capacity_l=req.equipment.can_capacity_l,
        concentration_kg_l=req.equipment.concentration_kg_l,
    )
    zones = [ZoneRateInput(z.zone_id, z.rate_kg_ha, z.area_ha, z.zone_class) for z in req.zones]
    try:
        return generate_walk_plan(
            req.field_id,
            req.crop,
            zones,
            method,
            equip,
            product_name_ar=req.product_name_ar,
            minutes_per_ha=req.minutes_per_ha,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


# ═══════════════════════════════════════════════════════════════════
# تصعيد الآفة — endpoint حيّ يشغّل/يستأنف workflow تصعيد الآفة (كان معزولاً)
# يحقن المخزن المعمّر (PostgresWorkflowStore) إن DATABASE_URL مضبوط ⇒ الاستئناف
# يصمد عبر إعادة التشغيل؛ وإلّا InMemory (مفرد على مستوى العمليّة للتطوير).
# ═══════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════
# مفرد InMemory لكلّ مستأجر (تطوير فقط). كان مفرداً واحداً مشتركاً يفهرس بـ
# workflow_id فقط ⇒ مستأجران بنفس workflow_id يتصادمان/يقرأ أحدهما حالة الآخر.
# عزلٌ بمخزن منفصل لكلّ tenant (الإنتاج يستعمل Postgres+RLS فلا يمسّه هذا).
_INMEM_WORKFLOW_STORES: dict = {}


def _get_workflow_store(tenant_id: str | None = None):
    """يُرجِع المخزن المعمّر (Postgres) إن توفّرت القاعدة، وإلّا مفرد InMemory
    معزول لكلّ مستأجر.

    tenant_id: سياق المستأجر لـRLS. workflow_state عليه RLS+FORCE، فالقراءة (load)
    تحتاج ضبط app.current_tenant وإلّا تُحجب الصفوف ⇒ الاستئناف لا يعمل. يُمرَّر
    للمخزن المعمّر ليضبطه عند load (الحفظ يأخذه من حالة الـworkflow). وفي مسار
    InMemory يفصل مخزن كلّ مستأجر (عزل تطويريّ — لا خلط workflow_id عبر المستأجرين).

    صدق: InMemory يُفقَد عند إعادة التشغيل (تطوير فقط)؛ الإنتاج (DATABASE_URL)
    يستعمل workflow_state (v16+v17) فيصمد التقدّم. PostgresWorkflowStore متزامن
    فوق asyncio.run ⇒ يُستدعى عبر thread من endpoint async (لا داخل الحلقة)."""
    from core.workflow_engine import InMemoryWorkflowStore, PostgresWorkflowStore

    dsn = os.getenv("DATABASE_URL", "")
    if dsn:
        from uuid import uuid4

        # Each HTTP attempt owns its own lease, even on the same worker process.
        return PostgresWorkflowStore(dsn, tenant_id=tenant_id, worker_id=str(uuid4()))
    key = str(tenant_id or "")
    store = _INMEM_WORKFLOW_STORES.get(key)
    if store is None:
        store = InMemoryWorkflowStore()
        _INMEM_WORKFLOW_STORES[key] = store
    return store


def _own_names() -> frozenset[str]:
    """Names this module defines (not the ones it imports)."""
    import types

    return frozenset(
        name
        for name, value in globals().items()
        if not name.startswith("__")
        and not isinstance(value, types.ModuleType)
        and getattr(value, "__module__", __name__) == __name__
    )


RUNTIME_NAMES = _own_names()
