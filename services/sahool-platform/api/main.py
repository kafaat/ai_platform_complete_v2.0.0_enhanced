"""
api/main.py — FastAPI application للنواة سهول
================================================
يربط api_adapter (المحايد عن الإطار) بـHTTP routes حقيقية.

النمط Hexagonal:
  HTTP Request → FastAPI route → ApiRequest dict →
  api_adapter.handle_*() → ApiResponse → HTTP Response

ما يُقدّمه:
  GET  /healthz                    → liveness (لا dependency)
  GET  /readyz                     → readiness (يفحص النواة)
  POST /api/v1/recommendations     → توصية جديدة (uses recommendation_engine)
  POST /api/v1/observations        → تسجيل مشاهدة (يدخل في offline queue إن offline)
  POST /api/v1/sync                → دفعة sync من العميل offline-first
  POST /api/v1/auth/login          → JWT issue (دخول dev بـHS256؛ مُعطَّل في الإنتاج)
  GET  /api/v1/me                  → معلومات المستخدم

الحالة الحاليّة (مُحدَّثة — لم تعد ملاحظات MVP صحيحة):
  • قاعدة بيانات: PostgreSQL حقيقيّة عبر asyncpg + عزل مستأجرين RLS (FORCE + WITH CHECK)
    على مسبح sahool_app (NOBYPASSRLS، معزول). لا in-memory. انظر _DB_POOL/DATABASE_URL.

التحقّق من التوكن (JWT):
  • RS256 مدعوم: عند ضبط JWT_PUBLIC_KEY تتحقّق المنصّة بـRS256 من توكنات auth (مفتاح عامّ
    آمن للتوزيع) — يُنهي shared trust domain. الإنتاج fail-closed: يرفض الإقلاع بلا RS256 ما لم
    يُعطَّل صراحةً (SAHOOL_ALLOW_HS256_IN_PROD=1). انظر _refuse_hs256_in_production/JWT_VERIFY_KEY.
  • HS256 يبقى للتطوير (سرّ مشترَك) ولإصدار توكنات دخول dev (مُعطَّلة في الإنتاج).

ما زال مُؤجَّلاً بمبرّر (لم يُبنَ بعد — صدقاً، ليس production-grade):
  • حدّ المعدّل: عدّاد Redis مشترَك عبر العمّال/النُّسَخ (INCR+EXPIRE) عند توفّر REDIS_URL،
    وإلّا تدهور رشيق إلى عدّاد in-process لكلّ عامل (rate_limit_middleware/_rate_check_redis).
  • OAuth2/SSO.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
import logging
import os
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path

from shared.tracing import configure_tracing

# جعل النواة قابلة للاستيراد
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.api_adapter import (
    db_probe_ok,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    handle_healthz,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    handle_readyz,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
)
from core.canonical_schemas import UserRole, UserSchema
from fastapi import (  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    JSONResponse,
    PlainTextResponse,
)
from pydantic import BaseModel

from api import platform_runtime
from api.platform_runtime import (  # noqa: F401
    _ACTIVITY_TYPES,
    _ALLOWED_ISS,
    _DENYLIST,
    _DEV_AUTH_ENABLED,
    _ENV_SECRET,
    _INMEM_WORKFLOW_STORES,
    _IS_PRODUCTION,
    _LIST_WINDOW_DEFAULT,
    _LIST_WINDOW_MAX,
    _NOTIF_EVENT_TYPES,
    _OFFLINE_QUEUE,
    _PREF_SELECT_COLS,
    _ROLE_ALIASES,
    _TASK_COLS,
    _TASK_STATUSES,
    _WEAK_SECRET,
    CRITICAL_EVENT_TYPES,
    JWT_ALGORITHM,
    JWT_EXPIRY_HOURS,
    JWT_PUBLIC_KEY,
    JWT_SECRET,
    JWT_VERIFY_ALGORITHM,
    JWT_VERIFY_KEY,
    _activity_event_type,
    _assert_field_in_tenant,
    _build_denylist,
    _build_versioned_update,
    _build_walk_plan,
    _clamp_list_window,
    _db_unavailable,
    _emit_domain_event,
    _evaluate_field_alerts_persist,
    _get_workflow_store,
    _is_production,
    _issue_tags_from_event,
    _log_alert_deliveries,
    _normalize_role,
    _parse_date,
    _parse_iso_utc,
    _rate_buckets,
    _refuse_hs256_in_production,
    _reverse_geocode,
    _revocation_unverifiable,
    _row_to_activity,
    _row_to_prefs,
    _row_to_soil_test,
    _row_to_task,
    _rx_generator,
    _trueup_engine,
    create_token,
    get_current_user,
    get_pool,
    logger,
    require_permission,
    tenant_connection,
)
from shared.pool_shutdown import close_pools_bounded
from shared.security.cors_policy import PLATFORM_ALLOW_HEADERS, parse_cors_origins
from shared.startup_retry import retry_startup_connect


class _PlatformMainModule(types.ModuleType):
    """``api.main.<name>`` stays an alias of ``api.platform_runtime.<name>`` (ARCH-02).

    Routers read the shared dependencies from ``api.platform_runtime``. Callers that still
    replace them on ``api.main`` (the test-suite swaps the pool and the dependencies there)
    must reach the module the routers read; otherwise the replacement would silently not apply.
    """

    _before_set: dict = {}

    def __getattr__(self, name: str):
        if not name.startswith("__") and hasattr(platform_runtime, name):
            return getattr(platform_runtime, name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value) -> None:
        if not name.startswith("__") and hasattr(platform_runtime, name):
            self._before_set[name] = getattr(platform_runtime, name)
            setattr(platform_runtime, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        # ``mock.patch`` removes an attribute it believes it added; undo the forwarded value too.
        super().__delattr__(name)
        if name in self._before_set:
            setattr(platform_runtime, name, self._before_set.pop(name))


sys.modules[__name__].__class__ = _PlatformMainModule


# ─── FastAPI app lifecycle ───────────────────────────────────────
@asynccontextmanager
async def _lifespan(_: FastAPI):
    """Own platform startup/shutdown through one ordered lifespan context.

    The database pools must be ready before the scheduler and outbox relay.
    Teardown runs in reverse order and also covers partially-started resources
    when startup fails.
    """
    from api.agronomic_context_composer import agronomic_context_startup_error

    if ac1_error := agronomic_context_startup_error():  # W2-02: AC-1 on, composer off
        raise RuntimeError(ac1_error)
    try:
        await _warn_weak_dev_jwt_secret()
        await _init_db_pool()
        _start_denial_store()
        await _start_scheduler()
        await _start_outbox_worker()
        yield
    finally:
        await _stop_outbox_worker()
        await _stop_scheduler()
        await _stop_denial_store()
        await _close_db_pool()


app = FastAPI(
    title="SAHOOL Core API",
    description="API للنواة سهول — decision-system زراعي offline-first",
    version="1.0.0",
    lifespan=_lifespan,
)


configure_tracing(app, "sahool-platform")


async def _warn_weak_dev_jwt_secret():
    """يسجّل تحذير سرّ JWT الضعيف وقت الإقلاع فقط، لا وقت الاستيراد.

    الهدف: import sweeps وأدوات التحليل لا تُصدر ضجيجاً، بينما التشغيل الحقيقي
    في التطوير يبقى صريحاً. الإنتاج ما زال fail-closed أعلاه عند الاستيراد/الإقلاع
    إذا كان السرّ ضعيفاً.
    """
    if _WEAK_SECRET and not _IS_PRODUCTION:
        logger.warning(
            "⚠️ SAHOOL_JWT_SECRET غير مضبوط/ضعيف — وُلِّد سرّ تطوير عشوائيّ لهذه العمليّة "
            "فقط. عيّن سرّاً قويّاً (≥32) واستخدم RS256 قبل أيّ نشر."
        )


# ─── PostgreSQL pool (lifespan) ─────────────────────────────────
# مسبح المهامّ الخلفيّة (المرسِل/المجدوِل) — دور sahool_jobs (BYPASSRLS) يقرأ عابراً
# للمستأجرين قصداً (HIGH-002: جداول event_outbox/الطقس تُقرأ بلا سياق مستأجِر بالتصميم).
# منفصل عن _DB_POOL: التطبيق يبقى معزولاً (RLS)، والوظائف وحدها تتجاوز عبر هذا المسبح.
# JOBS_DATABASE_URL يشير لدور sahool_jobs؛ غيابه ⇒ يعود إلى DATABASE_URL (تطوير).
_JOBS_POOL = None  # asyncpg.Pool | None
# Mirror of ``platform_runtime._DB_POOL``; the two are assigned together (startup, shutdown,
# and ``_PlatformMainModule.__setattr__``).
_DB_POOL = None


async def _init_db_pool():
    global _DB_POOL, _JOBS_POOL
    dsn = os.getenv("DATABASE_URL", "")
    if not dsn:
        logging.warning("DATABASE_URL غير مضبوط — endpoints القاعدة معطّلة (503)")
        return
    try:
        import asyncpg

        # statement_cache_size=0 لتوافق PgBouncer. BLOCKER-01: max_size=10 الثابت أوقف المنصّة
        # عند 10 طلبات متزامنة؛ صار DB_POOL_MIN/MAX (افتراض 5/20). وإعادةُ المحاولة: RESTART-01.
        _pool_min = int(os.getenv("DB_POOL_MIN", "5"))
        _pool_max = max(_pool_min, int(os.getenv("DB_POOL_MAX", "20")))
        _DB_POOL = await retry_startup_connect(
            asyncpg.create_pool, dsn, statement_cache_size=0, min_size=_pool_min, max_size=_pool_max
        )
        platform_runtime._DB_POOL = _DB_POOL  # routers read the pool from the runtime module
        app.state.db_pool = _DB_POOL
        logging.info("✓ pool القاعدة جاهز (min=%d max=%d)", _pool_min, _pool_max)
        await _assert_db_role_rls_safe(_DB_POOL)
    except RuntimeError:
        await _close_db_pool()  # A rejected role must not leave its newly created pool open.
        raise  # رفض إقلاع متعمَّد (دور يتجاوز RLS، أو مهلة إقلاع Postgres) — لا تبتلعه
    except asyncio.CancelledError:
        await _close_db_pool()
        raise
    except Exception as e:  # noqa: BLE001
        logging.error("فشل إنشاء pool القاعدة: %s", e)
        await _close_db_pool()
        return
    # مسبح الوظائف: لا يُطبَّق عليه حارس RLS (BYPASSRLS مقصود لمساره فقط).
    jobs_dsn = os.getenv("JOBS_DATABASE_URL", "") or dsn
    try:
        _JOBS_POOL = await retry_startup_connect(
            asyncpg.create_pool, jobs_dsn, statement_cache_size=0, min_size=1, max_size=4
        )
        logging.info("✓ pool المهامّ الخلفيّة جاهز (sahool_jobs)")
    except Exception as e:  # noqa: BLE001 — غيابه يُعطّل المرسِل لا المنصّة
        logging.warning("فشل pool المهامّ: %s — المرسِل سيعود إلى مسبح التطبيق", e)
        _JOBS_POOL = None


async def _assert_db_role_rls_safe(pool) -> None:
    """يتحقّق أنّ دور الاتّصال لا يتجاوز RLS (لينشين عزل المستأجرين) — fail-closed.

    تنفيذٌ واحد مع الخدمات السبع (shared.db_role_guard): دورٌ superuser/BYPASSRLS، أو
    فحصٌ متعذّر (خطأ/مهلة/لا صفّ)، يرفض الإقلاع عند الفرض؛ تجاوز التطوير الصريح يُحذِّر فقط."""
    from shared.db_role_guard import assert_db_role_rls_safe

    await assert_db_role_rls_safe(pool, service="sahool-platform")


async def _start_scheduler():
    """يبدأ جدولة المهامّ الدوريّة (أتمتة داخليّة).

    صدق: المهامّ تُسجَّل فقط إن توفّر منطقها الفعلي. fetch_weather مربوط
    بـOpen-Meteo عبر weather_automation (يسحب فقط للإحداثيّات المسجّلة).
    فحص النضارة لا يحتاج تبعيّات. لا نسجّل مهمّة فارغة تدّعي عملاً.
    """
    from api.agronomic_consistency import check_decision_freshness, compute_data_ages
    from api.imagery_automation import bind_recovery_pool, imagery_automation
    from api.scheduler import (
        cluster_singleton,
        list_sweep_tenant_ids,
        register_default_tasks,
        scheduler,
    )
    from api.weather_automation import weather_automation

    # أفضل ممارسة: مسبح تنسيق النسخ (BYPASSRLS إن توفّر، وإلّا مسبح التطبيق) —
    # القفل الاستشاريّ للمُجدوِل تنسيقٌ عبر-مستأجِر لا بيانات مستأجِر. يُقرأ عند كلّ تكّة.
    def _scheduler_pool():
        return _JOBS_POOL or _DB_POOL

    # اربط pool القاعدة للاستمرار الدائم + حمّل ما سبق تسجيله (إن توفّر)
    if _DB_POOL is not None:
        # HIGH-002: مجدوِل الطقس (load_from_db/refresh_all) يقرأ إحداثيّات كلّ المستأجرين
        # بلا سياق ⇒ مسبح المهامّ (sahool_jobs/BYPASSRLS) كي لا تكسره RLS الجديدة (v73)
        # على weather_automation_locations/cache. التطبيق يقرأ طقس حقله بسياق المستأجِر
        # (RLS) في مسار آخر. ومجدوِل الصور مثلُه: جدولُه تحت ENABLE+FORCE بقراءةٍ
        # فاشلةٍ-مغلقة، فمسبح التطبيق يُنتِج صفراً صامتاً (العقد في docstring الوحدة).
        weather_automation.set_pool(_JOBS_POOL or _DB_POOL)
        await bind_recovery_pool(_JOBS_POOL or _DB_POOL)
        try:
            wn = await weather_automation.load_from_db()
            inum = await imagery_automation.load_from_db()
            logging.info("أتمتة: حُمّل %s إحداثيّة طقس و%s حقل صور من القاعدة", wn, inum)
        except Exception as e:  # noqa: BLE001
            logging.warning("فشل تحميل حالة الأتمتة من القاعدة: %s", e)

    async def _freshness_sweep():
        # تُقرأ إشارات الصور والتربة والطقس لكلّ دفعة ضمن سياق مستأجرها.
        # صدق: النضارة لا تحجب شيئاً — تُسجّل وتُعلِم فقط (طبقة ثقة لا بوّابة).
        # معزول: فشل حقل/مستأجِر لا يُسقط البقيّة. لو لا حقول → لا عمل.
        if _DB_POOL is None:
            return
        import time as _time

        from core.canonical_schemas import UserSchema

        try:  # R1: السرد عبر مسبح المهامّ — مسبح التطبيق بلا سياق يُرجِع صفراً (FORCE RLS)
            tids = await list_sweep_tenant_ids(_scheduler_pool(), sweep="فحص النضارة")
        except Exception as e:  # noqa: BLE001 — تعذّر سرد المستأجرين ⇒ تخطٍّ صامت
            logging.warning("فحص النضارة: تعذّر سرد المستأجرين: %s", type(e).__name__)
            return

        from core.automation_ledger import LEDGER

        from api.freshness_store import PAGE_SIZE, read_freshness_page

        rec = LEDGER.start_run("freshness_check", 0)
        stale_fields = 0
        for tid in tids:
            sys_user = UserSchema(
                user_id="system-scheduler",
                tenant_id=tid,
                role=UserRole.OWNER,
                name_ar="نظام الجدولة",
            )
            after = None
            while True:
                try:
                    async with tenant_connection(sys_user) as conn:
                        page = await read_freshness_page(conn, tid, after)
                except Exception as exc:
                    rec.mark_tenant_errored(tid, exc)
                    logging.warning("فحص النضارة: تخطّي مستأجِر %s: %s", tid, type(exc).__name__)
                    break
                rec.add_fields(len(page))
                for field_id, ndvi_at, soil_at, weather_at in page:
                    try:
                        ages = compute_data_ages(
                            _time.time(),
                            ndvi_at_epoch=ndvi_at,
                            soil_at_epoch=soil_at,
                            weather_at_epoch=weather_at,
                        )
                        result = check_decision_freshness(
                            ndvi_age_days=ages["ndvi_age_days"],
                            soil_age_days=ages["soil_age_days"],
                            weather_age_hours=ages["weather_age_hours"],
                        )
                        rec.mark_evaluated()
                        if not result.consistent:
                            stale_fields += 1
                            reasons = ", ".join(c.rule_id for c in result.conflicts)
                            logging.warning(
                                "فحص النضارة: بيانات قديمة للحقل %s — %s", field_id, reasons
                            )
                    except Exception as exc:
                        rec.mark_errored(field_id, exc)
                if len(page) < PAGE_SIZE:
                    break
                after = page[-1][0]
        rec.finish()
        if stale_fields:
            logging.info("فحص النضارة: %s حقل ببيانات قديمة (تُعلِم لا تحجب)", stale_fields)

    async def _weather_sweep():
        # سحب الطقس دوريّاً للإحداثيّات المسجّلة (Open-Meteo، مجّاني).
        # لو لا إحداثيّات → لا يضرب المصدر (صدق).
        result = await weather_automation.refresh_all()
        if result.get("refreshed"):
            logging.info("أتمتة الطقس: حُدّثت %s إحداثيّة", result["refreshed"])

    async def _imagery_sweep():
        # فحص صور Sentinel الجديدة للحقول المتابَعة + حساب المؤشّرات.
        # لو لا حقول → لا يضرب raster-service (صدق).
        result = await imagery_automation.scan_all()
        if result.get("new_images"):
            logging.info(
                "أتمتة الصور: %s صورة جديدة، فُحص %s حقل", result["new_images"], result["scanned"]
            )

    async def _alerts_sweep():
        # تقييم تنبيهات كلّ الحقول دوريّاً لكلّ مستأجِر. لا واجهة/مستخدم هنا،
        # لذا نبني مبدأً نظاميّاً (OWNER) لكلّ tenant من جدول fields ونمرّره
        # لنفس مسار التقييم/الحفظ (المُعاد استخدامه في endpoint عند الطلب).
        # معزول: فشل حقل/مستأجِر لا يُسقط البقيّة. صدق: لو لا حقول → لا عمل.
        if _DB_POOL is None:
            return
        from core.canonical_schemas import UserSchema

        try:  # R1: السرد عبر مسبح المهامّ — مسبح التطبيق بلا سياق يُرجِع صفراً (FORCE RLS)
            tids = await list_sweep_tenant_ids(_scheduler_pool(), sweep="أتمتة التنبيهات")
        except Exception as e:  # noqa: BLE001 — تعذّر سرد المستأجرين ⇒ تخطٍّ صامت
            logging.warning("أتمتة التنبيهات: تعذّر سرد المستأجرين: %s", type(e).__name__)
            return

        from core.automation_ledger import LEDGER

        # مرحلة الجمع: اجمع (مستخدم النظام، حقل) عبر المستأجِرين أوّلاً — لمعرفة
        # إجماليّ الحقول المُخطَّط تقييمها (سجلّ التشغيل)، مع عزل خطأ كلّ مستأجِر.
        pairs: list[tuple[UserSchema, str]] = []
        for tid in tids:
            sys_user = UserSchema(
                user_id="system-scheduler",
                tenant_id=tid,
                role=UserRole.OWNER,
                name_ar="نظام الجدولة",
            )
            try:
                async with tenant_connection(sys_user) as conn:
                    frows = await conn.fetch(
                        "SELECT field_id FROM fields WHERE tenant_id = $1::uuid", tid
                    )
                pairs.extend((sys_user, fr["field_id"]) for fr in frows)
            except Exception as te:  # noqa: BLE001 — عزل لكلّ مستأجِر
                logging.warning("أتمتة التنبيهات: تخطّي مستأجِر %s: %s", tid, type(te).__name__)

        # مرحلة التقييم: سجلّ تشغيل واحد يرصد المُقيَّم/المُخفِق + التنبيهات المُنشأة.
        rec = LEDGER.start_run("alerts_evaluation", len(pairs))
        total_created = 0
        for sys_user, field_id in pairs:
            try:
                created, *_ = await _evaluate_field_alerts_persist(sys_user, field_id)
                rec.mark_evaluated()
                rec.add_alerts(len(created))
                total_created += len(created)
            except Exception as fe:  # noqa: BLE001 — عزل لكلّ حقل
                rec.mark_errored(field_id, fe)
                logging.warning("أتمتة التنبيهات: تخطّي حقل %s: %s", field_id, type(fe).__name__)
        rec.finish()
        if total_created:
            logging.info("أتمتة التنبيهات: أُنشئ %s تنبيهاً عبر كلّ الحقول", total_created)

    # كلّ مهمّة دوريّة تُلَفّ بقفل نسخة-واحدة: مع تعدّد نسخ المنصّة، تُشغّلها نسخة
    # واحدة فقط لكلّ تكّة (لا ضرب مزوّد/عمل مكرّر). بلا مسبح ⇒ تشغيل محلّيّ (نسخة واحدة).
    register_default_tasks(
        fetch_weather=cluster_singleton(
            _weather_sweep, task_name="fetch_weather", pool_getter=_scheduler_pool
        ),
        scan_new_imagery=cluster_singleton(
            _imagery_sweep, task_name="scan_new_imagery", pool_getter=_scheduler_pool
        ),
        check_decision_freshness=cluster_singleton(
            _freshness_sweep,
            task_name="check_decision_freshness",
            pool_getter=_scheduler_pool,
        ),
        run_alerts_evaluation=cluster_singleton(
            _alerts_sweep, task_name="alerts_evaluation", pool_getter=_scheduler_pool
        ),
        alerts_evaluation_interval_seconds=int(
            os.getenv("SAHOOL_ALERTS_EVAL_INTERVAL_SECONDS", "21600")
        ),
    )
    scheduler.start()


# ── OutboxWorker: relay الأحداث من event_outbox إلى NATS (نمط outbox الموثوق) ──
# يُغلق فجوة «الأحداث تُكتب ولا تُنشَر»: emit_event يكتب الحدث + صفّ outbox ذرّيّاً
# مع تغيير الحالة، وهذا العامل يقرأ المعلّق ويُنشره لـNATS (backoff/retry).
_OUTBOX_WORKER = None  # OutboxWorker | None
_OUTBOX_TASK = None  # asyncio.Task | None
_NATS_CONN = None  # nats client | None
from shared.broker_url import NATS_RELAY, start_relay  # noqa: E402 — R2: اتّصال أوّل محدود
from shared.nats_stream_contract import NATS_PREFLIGHT  # noqa: E402 — W3-01


async def _start_outbox_worker():
    """يبدأ relay الأحداث (outbox → NATS). تدهور رشيق: لو غاب NATS/القاعدة، نتخطّى
    بتحذير دون إسقاط الإقلاع — الأحداث تبقى في outbox لتُنشَر عند توفّر NATS لاحقاً."""
    # H2 (feature flag، default OFF): يُحرَس تشغيل الناشر. OFF ⇒ الأحداث تبقى في outbox
    # (record_decision_only) ويُعلَن السبب صراحةً؛ ON ⇒ يُشغَّل الناشر (publish_event).
    from api.event_bus import NATS_PUBLISHERS_FLAG, nats_publishers_enabled

    if not nats_publishers_enabled():
        logging.info(
            "ناشرو NATS معطّلون (%s off) — الأحداث تُسجَّل في outbox فقط "
            "(record_decision_only)، بلا تسليم NATS.",
            NATS_PUBLISHERS_FLAG,
        )
        return
    if _DB_POOL is None:
        logging.warning("OutboxWorker: لا pool قاعدة — relay الأحداث معطّل")
        return
    try:
        import nats
        from api.event_bus import OutboxWorker
        from shared.broker_url import make_jetstream_publisher, redact_broker_url

        nats_url = os.getenv("NATS_URL", "nats://sahool-nats:4222")
        inbox = "_INBOX_sahool-platform"  # صندوقُ ردٍّ بهويّتها في nats.conf — لا يقرؤه غيرُها

        async def _connect():  # R2: start_relay يحدّ الاتّصال الأوّل بمهلة؛ الأبديّ بعده فقط
            return await nats.connect(nats_url, max_reconnect_attempts=-1, inbox_prefix=inbox)

        async def _start_worker():
            global _OUTBOX_WORKER, _OUTBOX_TASK
            # عقدُ النشر يسكن مع عاملِه لا هنا — حجّتُه في `event_bus` بفجوتها.
            _publish = make_jetstream_publisher(_NATS_CONN)
            # المرسِل عابر للمستأجرين ⇒ مسبح الوظائف (sahool_jobs/BYPASSRLS، RLS v72).
            _OUTBOX_WORKER = OutboxWorker(_JOBS_POOL or _DB_POOL, _publish)
            _OUTBOX_TASK = asyncio.create_task(_OUTBOX_WORKER.run())
            # `NATS_URL` يحمل الاعتماد (NATS-BROKER-HAS-NO-AUTHENTICATION-…-01): يُطبَع مُنقّى.
            logging.info("✓ OutboxWorker بدأ — relay الأحداث إلى %s", redact_broker_url(nats_url))

        async def _on_connected(conn):
            global _NATS_CONN
            _NATS_CONN = conn
            # W3-01: لا relay قبل preflight (الدفق + المستهلكون) — وإلّا استُنفدت محاولاتُ المعلَّق.
            await NATS_PREFLIGHT.gate(conn, _start_worker, url=nats_url)

        await start_relay(_connect, _on_connected, label=redact_broker_url(nats_url))
    except Exception as e:  # noqa: BLE001 — غياب NATS لا يُسقط المنصّة
        logging.warning("OutboxWorker معطّل (NATS؟): %s — الأحداث تبقى في outbox", e)


async def _stop_outbox_worker():
    global _OUTBOX_WORKER, _OUTBOX_TASK, _NATS_CONN
    await NATS_RELAY.reset()  # R2: أوقف إعادة الاتّصال الخلفيّة قبل العامل
    await NATS_PREFLIGHT.reset()  # W3-01: وبوّابةَ preflight المعلَّقة
    if _OUTBOX_WORKER is not None:
        _OUTBOX_WORKER.stop()
    if _OUTBOX_TASK is not None:
        _OUTBOX_TASK.cancel()
        # EXPECTED-CONTROL-FLOW-EXCEPTION (العلّة في docs/architecture/expected_control_flow_exceptions.json)
        with contextlib.suppress(asyncio.CancelledError):
            await _OUTBOX_TASK
    if _NATS_CONN is not None:
        # drain قد يرمي لو انقطع الاتّصال — لا نُفشِل الإيقاف بسببه.
        try:
            await _NATS_CONN.drain()
        except Exception as e:  # noqa: BLE001
            logging.warning("NATS drain أثناء الإيقاف: %s", e)
    _OUTBOX_WORKER = _OUTBOX_TASK = _NATS_CONN = None


async def _stop_scheduler():
    from api.scheduler import scheduler

    await scheduler.stop()


def _start_denial_store():
    """Persist security denials to audit_log (core.tenant_audit.DenialStore) when a pool exists.

    Recording stays an in-memory append; a background task writes batches. No pool ⇒ unbound,
    and the denial log stays in process memory as before.
    """
    from core.tenant_audit import DENIAL_STORE

    if _DB_POOL is not None:
        DENIAL_STORE.bind(lambda: _DB_POOL)
        DENIAL_STORE.start()


async def _stop_denial_store():
    """Stop the writer and flush what is pending, before the pool closes."""
    from core.tenant_audit import DENIAL_STORE

    await DENIAL_STORE.stop()


async def _close_db_pool():
    global _DB_POOL, _JOBS_POOL
    pools, _DB_POOL, _JOBS_POOL = [(_JOBS_POOL, "jobs"), (_DB_POOL, "app")], None, None
    platform_runtime._DB_POOL = None
    app.state.db_pool = None
    await close_pools_bounded(pools)  # the jobs pool too, which used to stay open


# ─── الأحداث الحرجة (fail-closed) ───────────────────────────────────────────────


# idempotency لنقاط الموبايل: _idem_key و_idempotent في api/idempotency.py، ويُعاد
# تصديرهما هنا لأنّ الراوترات تستوردهما من api.main.
from api.idempotency import _idem_key, _idempotent, model_digest  # noqa: E402,F401

# المتغيّر: SAHOOL_CORS_ORIGINS = "https://app.sahool.ye,https://www.sahool.ye"
# للتطوير: SAHOOL_CORS_ORIGINS = "http://localhost:3000,http://10.0.2.2:8000"
# مرونة: بقيّة الخدمات (auth/raster/vegetation/guardrails) تقرأ CORS_ORIGINS. نقبله
# كاحتياط حتى لا ينكسر CORS إن غُذِّيت المنصّة بـCORS_ORIGINS وحدها. الأسبقيّة:
# SAHOOL_CORS_ORIGINS ⇐ CORS_ORIGINS ⇐ "" (فيبقى منطق dev-مفتوح/prod-مغلق أدناه كما هو).
_cors_raw = os.getenv("SAHOOL_CORS_ORIGINS") or os.getenv("CORS_ORIGINS") or ""
# المُعقِّم المركزيّ (shared.security.cors_policy): يجرّد الفراغات، يُسقِط الفارغ، يرفض
# wildcard مع credentials، وعند غياب الـENV: dev مفتوح (localhost) / prod مغلق ([]).
_cors_origins = parse_cors_origins(
    _cors_raw,
    allow_credentials=True,
    production=os.getenv("SAHOOL_ENV", "development") == "production",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],  # PATCH: 7 مسارات (MW-01)
    allow_headers=PLATFORM_ALLOW_HEADERS,  # يشمل Idempotency-Key (Copilot على #1001)
    expose_headers=["X-Artifact-Id", "X-Package-SHA256"],  # ISOXML receipt in the web client
)

# تتبّع موزّع: معرّف ربط (Correlation-Id) لكلّ طلب — يُضبَط في السياق ويُعاد في
# الاستجابة (انتشار عبر الخدمات/السجلّات). يستهلك core.correlation القائم.
from api.correlation_middleware import CorrelationIdMiddleware  # noqa: E402
from shared.security.forwarded_client import rate_client_key  # noqa: E402 — DT-07

app.add_middleware(CorrelationIdMiddleware)


# ─── حدّ المعدّل (Rate Limiting) ─────────────────────────────────
# الفجوة المسدودة (تدقيق التغطية، الأمن): platform API كان بلا أيّ حدّ معدّل
# (خدمة auth تملك check_ip_rate، لكن النواة لا). نافذة ثابتة في الذاكرة لكلّ IP.
# ⚠ N: الحالة في الذاكرة (لكلّ worker). كافٍ كحاجز DoS أساسيّ في MVP؛ قبل توزيع
# العمّال انقله لـRedis (INCR+EXPIRE، نفس نمط auth) لعدّاد مشترك دقيق.
_RATE_LIMIT_PER_MIN = int(os.getenv("SAHOOL_RATE_LIMIT_PER_MIN", "120"))
_RATE_EXEMPT_PATHS = {"/healthz", "/readyz", "/metrics"}
_RATE_MAX_BUCKETS = 50000  # سقف المفاتيح — يمنع نموّ الذاكرة بلا حدّ من IPs فريدة


def _rate_client_key(request) -> str:
    """العميل الحقيقي خلف البروكسي: أوّل عنصر غير موثوق من **يمين** X-Forwarded-For، ولا
    يُقرأ XFF إلّا من نظيرٍ موثوق (DT-07: أوّل قفزة يكتبها العميل فتختار دلوه)."""
    return rate_client_key(request)


def _prune_rate_buckets(now: float) -> None:
    """تنظيف كسول: يحذف النوافذ المنتهية حين يتضخّم القاموس (لا مؤقّت خلفيّ)."""
    for k in [k for k, (_, start) in _rate_buckets.items() if now - start >= 60.0]:
        _rate_buckets.pop(k, None)


def _build_rate_redis():
    """عميل Redis لعدّاد الحدّ المشترَك عبر العمّال/النُّسَخ (INCR+EXPIRE)، أو None.

    حدّ المعدّل **ليس** fail-closed أمنيّاً (حاجز DoS لا تحكّم وصول مثل denylist):
    تعذّر Redis ⇒ تدهور رشيق إلى عدّاد in-process لكلّ عامل (السلوك السابق). لذا لا
    نرفض الإقلاع هنا. الإنتاج متعدّد العمّال/النُّسَخ يحصل على عدّ مشترَك دقيق حين يتوفّر
    Redis (وهو إلزاميّ للـdenylist في الإنتاج أصلاً ⇒ متاح عمليّاً). يُنشأ مرّة عند الإقلاع.
    """
    url = os.getenv("REDIS_URL", "")
    if not url:
        return None
    try:
        import redis as _redis

        client = _redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        client.ping()
        logger.info("rate-limit: Redis مفعّل (عدّاد مشترَك عبر العمّال/النُّسَخ)")
        return client
    except Exception as e:  # noqa: BLE001 — تعذّر Redis ⇒ fallback in-process (غير حاجب)
        logger.warning("rate-limit: تعذّر Redis (%s) — fallback عدّاد in-process لكلّ عامل", e)
        return None


_RATE_REDIS = _build_rate_redis()


def _rate_check_redis(key: str) -> tuple[bool, int]:
    """عدّ نافذة ثابتة مشترَك عبر Redis (INCR ثمّ EXPIRE 60ث على أوّل ضربة).

    يُرجِع (مسموح, retry_after). fail-open صريح: أيّ خطأ Redis ⇒ (True, 0) — عطل
    عابر في Redis لا يكسر مسار الطلب (الحدّ حاجز DoS لا بوّابة أمن). نفس نمط auth.
    """
    rkey = f"sahool:ratelimit:{key}"
    try:
        n = _RATE_REDIS.execute_command("INCR", rkey)
        if n == 1:  # أوّل ضربة في النافذة ⇒ اضبط انتهاءها (نافذة منزلقة لكلّ مفتاح)
            _RATE_REDIS.expire(rkey, 60)
        if n > _RATE_LIMIT_PER_MIN:
            ttl = _RATE_REDIS.ttl(rkey)
            return False, max(1, ttl if isinstance(ttl, int) and ttl > 0 else 60)
        return True, 0
    except Exception:  # noqa: BLE001 — fail-open: لا نكسر الطلب على عطل Redis عابر
        logging.warning("rate-limit: خطأ Redis — fail-open للطلب")
        return True, 0


@app.middleware("http")
async def rate_limit_middleware(request, call_next):
    """حاجز DoS أساسيّ: يحدّ طلبات كلّ عميل في نافذة دقيقة (fail-open عند الشكّ).

    المسار المُفضَّل: عدّاد Redis مشترَك (دقيق عبر العمّال/النُّسَخ). عند غياب Redis
    (تطوير/تعذّر): عدّاد in-process لكلّ عامل (السلوك السابق المحفوظ).
    """
    if _RATE_LIMIT_PER_MIN <= 0 or request.url.path in _RATE_EXEMPT_PATHS:
        return await call_next(request)
    key = _rate_client_key(request)

    if _RATE_REDIS is not None:
        # Redis متزامن ⇒ نشغّله في خيط كي لا يحجب حلقة الأحداث على كلّ طلب.
        allowed, retry = await asyncio.to_thread(_rate_check_redis, key)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "طلبات كثيرة — تجاوزت الحدّ المسموح، حاول لاحقاً"},
                headers={"Retry-After": str(retry)},
            )
        return await call_next(request)

    # fallback: عدّاد in-process لكلّ عامل (تطوير أو تعذّر Redis) — السلوك السابق حرفيّاً.
    import time as _t

    now = _t.time()
    # تنظيف كسول عند التضخّم (burst من IPs فريدة لا يُنمّي الذاكرة بلا حدّ)
    if len(_rate_buckets) > _RATE_MAX_BUCKETS:
        _prune_rate_buckets(now)
    count, start = _rate_buckets.get(key, (0, now))
    if now - start >= 60.0:  # نافذة جديدة
        count, start = 0, now
    count += 1
    _rate_buckets[key] = (count, start)
    if count > _RATE_LIMIT_PER_MIN:
        retry = max(1, int(60.0 - (now - start)))
        return JSONResponse(
            status_code=429,
            content={"detail": "طلبات كثيرة — تجاوزت الحدّ المسموح، حاول لاحقاً"},
            headers={"Retry-After": str(retry)},
        )
    return await call_next(request)


# ─── Pydantic models للـrequest/response ─────────────────────────

# نماذج Pydantic نُقِلت إلى api/api_models.py (تفكيك — سلوك محفوظ) وتُعاد
# استيرادها هنا كي يبقى main.<Model> يَحُلّ لكلّ مرجع خارجيّ وداخليّ كما كان.
# ─── نطاق الحقول (Fields) — تفكيك B1 (نقل عنقوديّ) ────────────────
# نماذج الحقل (FieldSummary/FieldDetail/FieldCreate/Import/Update/Recommendation)
# ومُطبِّعاتها (_row_to_field_summary/_row_to_field_detail) وبنّاء التحديث الجزئيّ
# (_build_field_update) وأعمدة SELECT (_FIELD_ADVANCED_COLUMNS/_FIELD_DETAIL_SELECT)
# ومُرشِّح التداخل (_significant_overlaps/_MIN_FIELD_OVERLAP_M2) نُقِلت إلى
# api/field_models.py ويستوردها routers/fields وrouters/recommendations مباشرةً.
# المساعِدات العامّة (_clamp_list_window/_build_versioned_update) ومساعِدا الترميز
# الجغرافيّ (_centroid_from_bbox/_reverse_geocode) يبقيان هنا (مشتركان عبر نطاقات).
# معالِج الحفظ _persist_field (I/O) انتقل إلى routers/fields (مستهلِكه الوحيد).
# نماذج FieldDetail/FieldUpdateRequest وبنّاء _build_field_update نُقِلت إلى
# api/field_models.py (تفكيك B1) ويستوردها routers/fields.
# ─── Auth helpers ────────────────────────────────────────────────
# ─── إبطال JWT: jti وأرضيّة auth على خادمه (denylist_redis_url)، وإلّا ذاكرة ──

from api.api_models import (  # noqa: E402,F401
    ActivityCreateRequest,
    ActivitySummary,
    AstronomicalCrossCheckRequest,
    ChemicalCheckRequest,
    ConfidenceGateRequest,
    CorroborationRequest,
    CropSuitabilityRequest,
    DailyTempInput,
    DiagnoseRequest,
    EngineSignalInput,
    EquipmentInput,
    EscalationAssessRequest,
    EvidenceInput,
    ExternalPriorBlendRequest,
    FailureCheckRequest,
    FarmCreateRequest,
    FieldFitRequest,
    GDDRequest,
    GeometryValidateRequest,
    GrowthNarrativeRequest,
    ImageryFieldRegister,
    IntegratedAdviceRequest,
    InternalAIAdviceEventRequest,
    IrrigationConfRequest,
    LoginRequest,
    MeasurementInput,
    NdviConfidenceRequest,
    NDVIObservationIn,
    NitrogenRxRequest,
    NotificationPreferences,
    ObservationRequest,
    OnboardingSubmitRequest,
    OperationReportRequest,
    OutcomeRecordRequest,
    PestEscalationRequest,
    PinCreateRequest,
    ReadinessRequest,
    RecommendationRequest,
    RegisterCameraRequest,
    ReplayRequest,
    ReportFieldInput,
    RequestValidationError,
    RotationRequest,
    SalinityRequest,
    SeedSourceRequest,
    ShareKeyRequest,
    SharingKeyCreateRequest,
    SnapshotEvidenceRequest,
    Soil4RRequest,
    SoilLabTestCreateRequest,
    SoilLabTestSummary,
    SoilLabTestUpdateRequest,
    StressRiskRequest,
    SyncBatchRequest,
    TaskListResponse,
    TaskSummary,
    TaskUpdateRequest,
    TemporalCheckRequest,
    TemporalCoherenceRequest,
    TimelineRequest,
    TokenResponse,
    TransitionCheckRequest,
    TrueUpRequest,
    WalkPlanRequest,
    WaterAnalysisRequest,
    WhatIfPlantingRequest,
    WhatIfRainRequest,
    WhatIfRequest,
    WhatIfTempRequest,
    YieldEstimateRequest,
    ZoneCellInput,
    ZoneInput,
    ZoneRateInputModel,
    ZoningRequest,
    refused_request,
)

app.add_exception_handler(RequestValidationError, refused_request)

# ─── Endpoints ────────────────────────────────────────────────────
# Health/readiness/metrics routes moved to api/routers/platform_health.py (P1 residual bootstrap).


# نقاط /api/v1/auth/{login,me,logout,signup} نُقلت إلى api/routers/auth.py (نمط P0).
# نقطة /api/v1/me نُقلت إلى api/routers/me.py (نمط P0). النماذج (LoginRequest/
# TokenResponse) والتبعيات/الأسرار تبقى هنا وتُستورَد من الموجِّهات (نماذج/تبعيات لا تُنقَل).


# نقطتا /api/v1/recommendations و /api/v1/recommendations/for-field نُقلتا إلى
# api/routers/recommendations.py (نمط P0) — النموذج FieldRecommendationRequest
# يبقى هنا (لا تُنقَل النماذج).
# FieldRecommendationRequest نُقِل إلى api/field_models.py (تفكيك B1)
# ويستوردها routers/recommendations.


# نقطة /api/v1/observations نُقلت إلى api/routers/observations.py (نمط P0).
# النموذج يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# نقطة /api/v1/sync نُقلت إلى api/routers/sync.py (نمط P0) — والاستيرادات المرافقة
# (OperationKind/SyncStatus/apply_supersession/record_operation_offline من
# core.offline_first) نُقلت معها لإزالة F401. النموذج SyncBatchRequest يبقى هنا.


# نقطة /api/v1/queue/status نُقلت إلى api/routers/queue.py،
# /api/v1/capabilities إلى api/routers/capabilities.py، و/api/v1/reports/build إلى
# api/routers/reports.py (مع بقيّة /reports) — نمط P0.


def _centroid_from_bbox(bbox: dict | None) -> tuple[float | None, float | None]:
    """مركز تقريبيّ من bbox {min_lat,max_lat,min_lng,max_lng}. (lat, lon).

    مفاتيح lng (لا lon) لمطابقة compute_bbox في geospatial_integrity.
    """
    if not bbox:
        return None, None
    try:
        lat = round((bbox["min_lat"] + bbox["max_lat"]) / 2, 6)
        lon = round((bbox["min_lng"] + bbox["max_lng"]) / 2, 6)
    except (KeyError, TypeError):
        return None, None
    return lat, lon


# _row_to_field_summary نُقِل إلى api/field_models.py (تفكيك B1) ويستوردها routers/fields.


# نماذج FieldCreateRequest/FieldImportRequest ومُطبِّع _row_to_field_detail وأعمدة
# _FIELD_DETAIL_SELECT نُقِلت إلى api/field_models.py (تفكيك B1) ويستوردها
# routers/fields. معالِج الحفظ _persist_field (I/O على القاعدة) انتقل إلى
# routers/fields أيضاً (مستهلِكه الوحيد).


# ─── حدود الحقل: provenance + مراجعة + تنظيف (HIL) — #15 ──────────────────
# نقاط حدود الحقل في api/routers/boundaries.py، ونماذجها وثابتها
# (_BOUNDARY_REVIEW_STATES + Boundary{Review,Score,Clean}Request) نُقِلت إلى
# api/boundary_models.py (تفكيك B1) ويستوردها الموجِّه منه مباشرةً.


# نقطة /api/v1/geo/reverse نُقلت إلى api/routers/geo.py (نمط P0) — والمساعِد
# _reverse_geocode يبقى هنا (يستخدمه أيضاً معالِج إنشاء الحقل) ويُستورَد من الموجِّه.


# ─── المواسم الزراعيّة (Seasons) — نمط FieldView (v32) ────────────
# نماذج/مساعدات المواسم (_IRRIGATION_TYPES، StageItem، Season{Create,Update}Request،
# SeasonSummary، _row_to_season، _SEASON_SELECT_COLS، SeasonSimResponse،
# _SIM_MAX_WINDOW_DAYS) نُقِلت إلى api/season_models.py (تفكيك B1 — نقل عنقوديّ)
# ويستوردها routers/fields (CRUD المواسم) وrouters/seasons (المحاكاة). المساعِد
# المشترك _assert_field_in_tenant يبقى هنا (يستخدمه عدّة راوترات، ليس خاصّاً بالمواسم).


# SeasonUpdateRequest و_SEASON_SELECT_COLS نُقِلا إلى api/season_models.py (تفكيك B1).


# ─── تتبّع سلسلة الإمداد (farm-to-market) — v65 ──────────────────
# نماذج/مساعدات دفعات الحصاد وسلسلة الحيازة نُقِلت إلى api/harvest_models.py (تفكيك
# B1: تقليص الوحدة الضخمة) ويستهلكها routers/harvest_traceability مباشرةً منها.


# ─── محاكاة الموسم (Crop-model simulation) — v39 ─────────────────
# نموذج محصولي حقيقي خفيف (RUE/FAO-56، نقيّ ومُختبَر في api.season_simulation):
# تراكم GDD + كتلة حيويّة عبر كفاءة استخدام الإشعاع + مؤشّر LAI + احتياج الماء،
# ثمّ الإنتاج = الكتلة × مؤشّر الحصاد، مُحجَّماً بإجهاد مائي. النواة تجمع السياق
# (الموسم من القاعدة، الطقس التاريخي من Open-Meteo) وتكتب الناتج على صفّ الموسم.
# تقديرات نموذجيّة بنطاق وثقة صريحة — لا أرقام قاطعة. تعذّر الطقس ⇒ 503.

# نقطة /api/v1/seasons/{season_id}/simulate في api/routers/seasons.py (نمط P0).
# النموذج SeasonSimResponse والثابت _SIM_MAX_WINDOW_DAYS نُقِلا إلى
# api/season_models.py (تفكيك B1) ويستوردهما الموجِّه.


# ─── الطقس والريّ (Weather-driven advice) — Sprint 5a ────────────
# نقطتان للحقل: توصية ريّ (FAO-56) + مخاطر أمراض، تُحسبان من الطقس الحيّ
# (نفس مصدر /api/v1/weather: Open-Meteo) ومحصول الموسم النشط إن وُجد.
# منطق التهديف نقيّ في api.weather_advice (مُختبَر offline). تعذّر الطقس ⇒ 503.

# مساعِدات اشتقاق السياق الزراعيّ للحقل (طقس/تربة/موسم/سياسة محرّكات التوصيات) نُقِلت
# إلى api/field_context.py (تفكيك B1 — عنقود مشترَك بين عدّة موجِّهات: fields/recommendations/
# field_completeness)، وتُعاد هنا (إعادة تصدير) كي تبقى نقاط الاستدعاء `from api.main import …`
# في الموجِّهات صحيحة دون تغيير سلوكيّ. تستقبل conn كمعامل (لا اقتران بإدارة الاتّصال).
from api.field_context import (  # noqa: E402, F401
    _STAGE_DAY_BOUNDS,
    _field_season_context,
    _field_weather_context,
    _growth_stage,
    _historical_rain_3d_mm,
    _latest_soil_moisture,
    _load_recommendation_policy,
    _resolve_recommendation_policy,
    alert_rain_context,
)

# ─── العمليّات الزراعيّة (Activities) — نمط seasons (v35) ─────────


# ─── المهامّ الميدانيّة (field_tasks) — كانت الواجهة تنادي /tasks بلا خلفيّة ─
# تُسلسِل قائمة مهامّ المستأجِر + تحديث الحالة، مدعومة بجدول field_tasks (RLS).


# نقطتا /api/v1/tasks و/api/v1/tasks/{task_id} نُقلتا إلى api/routers/tasks.py (نمط P0).
# النماذج/الثوابت/المساعِدات (TaskListResponse/TaskSummary/TaskUpdateRequest/_TASK_COLS/
# _TASK_STATUSES/_row_to_task) تبقى هنا وتُستورَد من الموجِّه (حفظاً
# لـ_rebuild_pydantic_models/الاختبارات).


# ─── Workflow مخبري للتربة (Soil lab tests) — دورة حياة v50 ──────────
_SOIL_TEST_SELECT = (
    "test_id, field_id, status, lab_name, sampled_on, result, notes_ar, "
    "approved_by, published_at, created_at"
)


# ─── التنبيهات الزراعيّة (Alerts) — نمط activities (v36) ──────────
# الطبقة النقيّة (ثوابت _ALERT_*/AlertCreateRequest/AlertSummary/_row_to_alert/
# AlertEvaluateResponse) نُقِلت إلى api/alert_models.py (تفكيك B1) ويستوردها
# routers/alerts/notifications/reports/fields. محرّك التوليد/التسليم
# (_evaluate_field_alerts_persist/_log_alert_deliveries، I/O + اقتران بالإشعارات
# + استدعاء داخليّ من جدولة الأتمتة) يبقى هنا. AlertSummary يُستورَد أعلاه من
# alert_models لمستهلِكه الداخليّ الوحيد (المحرّك يبني AlertSummary للنتائج).
# نقاط /api/v1/alerts (قائمة/إنشاء/إقرار) في api/routers/alerts.py (نمط P0).

# ─── تفضيلات الإشعار + قنوات التسليم (notification_preferences v9 + v38) ──
# تخزّن قنوات المستخدم (بريد/SMS/Push/واتساب) + عناوينها + أنواع الأحداث المُشترَك
# بها لكلّ (مستأجِر، مستخدم) — تُقرأ/تُحدَّث عبر GET/PUT /api/v1/notifications/
# preferences (FIELD_VIEW/FIELD_EDIT). نُعيد استخدام جدول v9 (لا جدول جديد) مع
# توسعة v38 (sms/whatsapp/user_ref/min_severity). UPSERT على (tenant_id, user_ref)
# ⇒ صفّ واحد لكلّ مستخدم لكلّ مستأجِر (tenant-isolated عبر RLS + شرط tenant صريح).
# منطق التوجيه (أيّ قناة تتلقّى أيّ تنبيه) صرف في api.alert_delivery (مُختبَر offline).


# ─── توليد التنبيهات التلقائيّ (Alert engine) — يكتب في جدول alerts (v36) ──
# يبني سياق الحقل من مساعِدات الطقس/الحقل الموجودة (_field_weather_context +
# Open-Meteo + توصية الريّ FAO-56)، يُشغّل قواعد alert_rules النقيّة، ثمّ يُدرِج
# التنبيهات المُولَّدة في نفس جدول v36 — بحذف تكرار (dedupe) لكلّ نوع نشط في الحقل.
# لا جدول/هجرة جديدة. تعذّر الطقس/القاعدة ⇒ 503 صريح.


# AlertEvaluateResponse نُقِل إلى api/alert_models.py (تفكيك B1) ويستوردها routers/fields.


# ─── المزارع (Farms) — هرميّة المزرعة→الحقل (v19) ─────────────────


# نقاط /api/v1/farms (إنشاء/قائمة/حقول-المزرعة) نُقلت إلى api/routers/farms.py (نمط P0).
# النموذج FarmCreateRequest يبقى هنا ويُستورَد من الموجِّه (حفظاً
# لـ_rebuild_pydantic_models/الاختبارات).


# ─── المخزون (Inventory) — الطبقة ١٠ (v22) ───────────────────────
# نماذج المخزون نُقِلت إلى api/inventory_models.py (تفكيك B1) ويستوردها routers/inventory.


# ─── المعدّات (Equipment) — الطبقة ١١ (v23) ──────────────────────
# نماذج المعدّات/الصيانة نُقِلت إلى api/equipment_models.py (تفكيك B1) ويستوردها routers/equipment.


# ─── أجهزة IoT (سجلّ + صحّة + telemetry) — الطبقة ٤ (v24) ─────────
# نماذج/ثوابت الأجهزة نُقِلت إلى api/device_models.py (تفكيك B1) ويستوردها routers/devices.


# ─── الري التشغيلي (صمامات + جداول) — الطبقة ٣ (v25) ─────────────
# نماذج الري (Valve*/Schedule*) والمساعِد _parse_time نُقِلت إلى
# api/irrigation_models.py (تفكيك B1) ويستوردها routers/irrigation.
# نقاط /api/v1/irrigation/{valves,valves/{id}/state,schedules,schedules/{id}}
# في api/routers/irrigation.py.


# ─── البيانات المرجعيّة (Master Data) + الدورات الزراعيّة — (v26) ─
# MasterDataRequest نُقِل إلى api/master_data_models.py (تفكيك B1) ويستورده
# routers/master_data. RotationRequest يبقى هنا (يستهلكه routers/fields).


# نقاط /api/v1/master-data نُقلت إلى api/routers/master_data.py (نمط P0).
# النموذج يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# ─── الإعدادات (Settings) — منصّة/مزرعة/ريّ/إشعارات — (v28) ───────
# نقاط /api/v1/settings في api/routers/settings.py، ونموذج SettingRequest نُقِل
# إلى api/setting_models.py (تفكيك B1) ويستورده الموجِّه منه.


# ─── تكوين المستأجِر (Tenant Config) — هويّة/وحدات/لغة/محاصيل — (#13) ─
# نقطة /api/v1/tenant/config نُقلت إلى api/routers/tenant.py (نمط P0).


# ─── تحليلات التكاليف الفعليّة (Cost Analytics) ──────────────────
# يستبدل ملخّص التكاليف الثابت في ReportsPage. يُجمّع تكاليف حقيقيّة من جداول
# قائمة: field_tasks.actual_cost_usd + equipment_maintenance.cost_usd. لا ترحيل.


# ─── التقارير والتحليلات (Reports & Analytics) — تجميع جداول قائمة، لا ترحيل ─
# يُجمّع ملخّصات (مزرعة/حقل/موسم) من fields/seasons/activities/alerts/farms عبر
# COUNT/SUM/GROUP BY مُرشَّحة بالمستأجِر (RLS + tenant_id). تشكيل الصفوف نقيّ
# (دوالّ _shape_* مُختبَرة offline) كي يبقى المنطق قابلاً للاختبار بلا قاعدة.


# دوالّ تشكيل التقارير (_count_by_key/_shape_area_by_crop/_shape_farm_summary) نُقِلت
# إلى api/analytics_shapers.py (تفكيك B1) ويستوردها routers/reports.
# نقاط /api/v1/reports/{farm-summary,field/{id}/summary,season/{id}/summary}
# نُقلت إلى api/routers/reports.py (نمط P0).


# ═══════════════════════════════════════════════════════════════════
# INDICATORS DASHBOARD — لوحة المؤشّرات المُجمَّعة (tenant-scoped, FIELD_VIEW)
# ───────────────────────────────────────────────────────────────────
# صدق المصدر: indicators-service خدمة stub صحّيّة فقط (لا منطق). كانت الواجهة
# تطلب :8091/indicators/dashboard|catalog فتسقط على mock أو فراغ. هنا نوفّر
# لوحة *حقيقيّة* مُجمَّعة من الجداول القائمة (fields/seasons/alerts) عبر البوّابة
# الموحّدة /api/v1/. لا نخترع قيم NDVI/طقس (تلك في vegetation/weather/raster) —
# نُجمّع ما هو محفوظ فعلاً ونصنّف الحقول حسب وجود/غياب موسم نشط. أيّ خطأ DB ⇒ 503.
# ═══════════════════════════════════════════════════════════════════

# كتالوج المؤشّرات (_INDICATOR_CATALOG) ومُشكِّلاه (_shape_indicator_catalog/
# _shape_indicators_dashboard) نُقِلت إلى api/analytics_shapers.py (تفكيك B1)
# ويستوردها routers/indicators. دوالّ نقيّة (لا قاعدة) — مُختبَرة offline.
# ─── إدارة المستندات (Document Management — سجلّ بيانات وصفيّة) — (v29) ─
# ⚠️ سجلّ بيانات وصفيّة فقط: لا يخزّن الملفّ الثنائيّ (blob). تخزين الكائنات
#    الفعليّ (PDF/صورة/...) يحتاج S3/MinIO — نحفظ هنا storage_ref فقط.
# نقاط /api/v1/documents في api/routers/documents.py، ونموذج DocumentRequest نُقِل
# إلى api/document_models.py (تفكيك B1) ويستورده الموجِّه منه مباشرةً.


# ═══════════════════════════════════════════════════════════════════
#   Open-Meteo Weather Integration (مجاني، بدون مفتاح)
# ═══════════════════════════════════════════════════════════════════


# ─── TrueUp (yield calibration) — موصَّل end-to-end ──────────────
# جلسة التصحيح الذاتي: بند ١ — توصيل وحدة واحدة فعلاً بدل الجزر المعزولة.
# TrueUpEngine.compute هو pure logic (مُختبَر في test_v12_modules.py: 23/23).
# هنا نوصّله بـendpoint حقيقي. الـpersist (apply) يحتاج DB pool — يُفعّل
# عند توفّر PostgreSQL؛ حتّى ذلك الحين الـendpoint يحسب ويُرجع النتيجة.


# ─── Geometry validation — موصَّل end-to-end ─────────────────────
# جلسة التصحيح الذاتي: توصيل وحدة ثانية. geospatial_integrity.py مُختبَر
# (test_geospatial.py: 29/29). هذا الـendpoint يستخدمه للتحقّق من حدود الحقل
# قبل الحفظ — يمنع CRS mismatch + self-intersection + إحداثيّات خارج اليمن.


# ═══════════════════════════════════════════════════════════════
# توصيل الوحدات pure-logic المتبقّية (جلسة "بناء الكل")
# كلّها مُختبَرة كـpure logic؛ هنا نوصّلها بـendpoints حقيقيّة.
# الوحدات التي تحتاج DB (command_store, event_bus, event_replay, sharing,
# data_lineage) تبقى غير موصَّلة حتّى توفّر PostgreSQL — لا نزيّف توصيلها.
# ═══════════════════════════════════════════════════════════════

# ─── ١. Prescriptions (variable-rate N) ──────────────────────────


# ─── ٢. Yield estimate ───────────────────────────────────────────


# ─── ٣. Confidence (NDVI) ────────────────────────────────────────


# ─── ٤. Confidence aggregation (recommendation-level) ────────────
# (نُقل استيراد irrigation_confidence إلى api/routers/confidence.py بعد نقل
#  المعالِج — لم يبقَ له مستخدِم في main.py.)


# ─── ٥. Failure detection ────────────────────────────────────────
# نقطة /api/v1/failures/check نُقلت إلى api/routers/failures.py (نمط P0) —
# والاستيرادات المرافقة (detect_sentinel_issues/detect_soil_issues/
# detect_weather_issues) نُقلت معها لإزالة F401. النموذج FailureCheckRequest
# يبقى هنا (يُستورَد من الموجِّه + _rebuild_pydantic_models).


# ─── ٦. Temporal arbitration ─────────────────────────────────────
# (نُقل استيراد DataSource/Measurement/TemporalArbiter إلى
#  api/routers/temporal.py بعد نقل المعالِجَين — لم يبقَ لها مستخدِم في main.py.)


# ─── ٧. Reports (operation CSV) ──────────────────────────────────
# نقطة /api/v1/reports/operation نُقلت إلى api/routers/reports.py (نمط P0)؛
# واستيرادا fastapi PlainTextResponse و api.reports نُقلا معها لإزالة F401.
# النموذجان ReportFieldInput/OperationReportRequest يبقيان هنا (لا تُنقَل النماذج).


# ─── ٨. Field lifecycle transition validation (pure) ─────────────
# نقطة /api/v1/lifecycle/validate-transition نُقلت إلى api/routers/lifecycle.py (نمط P0).
# النموذج TransitionCheckRequest يبقى هنا ويُستورَد من الموجِّه (حفظاً
# لـ_rebuild_pydantic_models/الاختبارات)؛ LifecycleStage/is_valid_transition صارتا
# يتيمتين هنا فاستُورِدتا في الموجِّه من api.field_lifecycle مباشرةً.


# ─── ٩. Event replay — state reconstruction (pure) ───────────────
# نقطة /api/v1/replay/reconstruct نُقلت إلى api/routers/replay.py (نمط P0).
# النموذج ReplayRequest يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/
# الاختبارات)؛ FieldStateReconstructor صار يتيماً هنا فاستُورِد في الموجِّه من
# api.event_replay مباشرةً.


# ─── ١٠. Field Timeline (المرحلة ١، البند ٧) ─────────────────────
# خطّ زمني موحّد لكلّ ما حدث على الحقل. pure assembler (يأخذ الأحداث).
# النسخة المُوصَّلة بالـDB (تجلب من events table) تحتاج PostgreSQL.


# ─── السياق التاريخي للحقل (farm memory) — يغذّي Runtime Cohesion ──


# ─── محاكاة what-if — تغذّي Runtime Cohesion (simulate_adapter) ────
# يشغّل WOFOST مرّتين (baseline مقابل سيناريو) ويقارن المحصول/الماء.
# يستهلكه simulate_adapter في حلقة القرار. محاكاة علميّة حقيقيّة (لا أرقام
# مخترَعة): تعتمد طقساً حيّاً من Open-Meteo داخل simulate_wofost.


# نقطة /api/v1/simulate/what-if نُقلت إلى api/routers/simulate.py (نمط P0).
# النموذج يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# ─── ١١. Scouting Pins (المرحلة ١، البند ٨) ──────────────────────
# مشاهدات ميدانيّة: GPS + صورة + taxonomy يمنيّة + شدّة + حالة + موسمي/دائم.
# التحقّق والـtaxonomy هنا (pure)؛ الحفظ في الموبايل SQLite + mediaStore + syncEngine.

# كتالوجات scouting (NUTRIENT_DEFICIENCY_GUIDE/YEMEN_CROP_ISSUES/get_crop_issues)
# انتقل استعمالها مع نقطة /api/v1/scouting/taxonomy إلى api/routers/scouting.py.


# نقطة /api/v1/scouting/taxonomy نُقلت إلى api/routers/scouting.py (نمط P0).


# ─── ١٢. Manual Application Mode (المرحلة ١، البند ٩) ────────────
# يحوّل وصفة kg/ha إلى خطة مشي قابلة للتنفيذ (كغ/مصطبة، أغطية/خزّان،
# سقايات/شجرة) + PDF عربي للطباعة. يبني على prescriptions.py.


# ─── ١٣. Sharing credentials (persisted and revocable) ────────────
# المسار القديم POST /api/v1/sharing/generate-key أُلغي لأنه لم يحفظ المفتاح.
# إنشاء المفاتيح المحفوظة وسردها وإلغاؤها في api/routers/sharing.py.
# يتطلب الإنشاء والإلغاء USER_INVITE؛ تستخدم العمليات tenant_connection لعزل المستأجر.
# يُعرَض المفتاح الصريح مرّةً واحدة عند الإنشاء، ثم تُدار صلاحية الوصول عبر سجلّه المحفوظ.


# ─── ١٤. الوحدات المعتمدة على PostgreSQL (سدّ الفجوة ١) ──────────
# توصيل command_store / event_bus / data_lineage / sharing (الحفظ).
# نقاط الاستبطان نُقلت إلى موجِّهات P0:
#   GET /api/v1/lineage/{entity_type}/{entity_id} → api/routers/lineage.py
#   GET /api/v1/events/{entity_type}/{entity_id}  → api/routers/events.py
#   GET /api/v1/commands/{command_id}             → api/routers/commands.py
# LineageAssembler/EventBus صارا يتيمين هنا فاستُورِدا في موجِّهيهما من وحدتيهما
# الحقيقيّتين مباشرةً (data_lineage/event_bus). CommandStore يبقى مُستورَداً هنا لأنّ
# موجِّهات أخرى (fields/irrigation) تستورده من api.main (إعادة تصدير).
from api.command_store import CommandStore  # noqa: E402, F401  (إعادة تصدير لموجِّهات أخرى)

# المساران POST/GET /api/v1/sharing/keys مُستخرَجان إلى routers/sharing.py.


# ─── ١٥. محرّك التجارب t-test/LSD (المرحلة ٢، البند ١١) ──────────
# الميزة الرئيسيّة لـ"الصدق الإحصائي": يُجيب هل الفرق مؤكّد أم تباين طبيعي.
# نقطة /api/v1/trials/analyze في api/routers/trials.py، ونماذجها
# (TrialBlockInput المتداخل + TrialAnalysisRequest) نُقِلت إلى api/trial_models.py
# (تفكيك B1) ويستوردها الموجِّه منها.


# ─── ١٦. ميزان الماء ET0 (المرحلة ٢، البند ١٢) ──────────────────
# توصية ريّ FAO-56 (Penman-Monteith / Hargreaves) — أزمة مياه اليمن.
# نقطة /api/v1/water-balance في api/routers/water_balance.py (نمط P0).
# نموذج WaterBalanceRequest نُقِل إلى api/water_balance_models.py (تفكيك B1)
# ويستوردها الموجِّه.


# ─── ١٧. قواعد 4R للتربة الكلسيّة (المرحلة ٢، البند ١٣) ──────────
# توصية تسميد محجوبة حتى توفّر تحليل مختبر (الاستشعار يوجّه/المختبر يحكم).
# نقطة /api/v1/nutrients/4r-plan نُقلت إلى api/routers/nutrients.py (نمط P0).
# النموذج يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# ─── ١٨. مناطق NDVI k-means (المرحلة ٣، البند ١٤) ───────────────
# اقتراح مناطق إدارة من NDVI (بديل منخفض التكلفة) — للفحص لا للقرار الآلي.


# ─── ١٩. تتبّع GDD (المرحلة ٣، البند ١٥) ────────────────────────
# النموّ بالحرارة المتراكمة لا بالأيّام — توقيت أدقّ للريّ/التسميد/الحصاد.
# نقطة /api/v1/gdd/track نُقلت إلى api/routers/gdd.py (نمط P0).
# النماذج تبقى هنا وتُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# ─── ٢٠. تشخيص بقواعد الأعراض (المرحلة ٣، البند ١٦) ─────────────
# شجرة قواعد شفّافة (لا ML) — تربط الأعراض بمرشّحين + توصية تأكيد بشري.


# ─── ٢١. بوابة الثقة الموحّدة (مُستلهَمة من DSS، مُكيّفة بصدق) ────
# تجمع إشارات المحرّكات وتقرّر: واثقة/مراجعة/محجوبة. لا ML غامض.
# نقطة /api/v1/confidence-gate نُقلت إلى api/routers/confidence_gate.py (نمط P0) —
# والاستيرادان المرافقان (EngineSignal/evaluate) نُقلا معها لإزالة F401. النماذج
# (EngineSignalInput/ConfidenceGateRequest) تبقى هنا (تُستورَد من الموجِّه).


# ─── ٢٢. اكتمال البيانات + ملاءمة المحاصيل (مُستلهَم من المستندَين) ─
# ملاحظة: نقطة /api/v1/crop-suitability نُقلت إلى api/routers/crop_suitability.py
# (نمط P0) — والاستيراد المرافق (FieldConditions/rank_crops) نُقل معها لإزالة F401.
# نموذج CropSuitabilityRequest يبقى هنا (يُستورَد من الموجِّه + _rebuild_pydantic_models).


# نقطة /api/v1/data-readiness نُقلت إلى api/routers/data_readiness.py (نمط P0).
# النموذج يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# نقطة /api/v1/crop-suitability نُقلت إلى api/routers/crop_suitability.py (نمط P0).


# ─── ٢٣. سيناريوهات "ماذا لو" الفيزيائيّة (مُستلهَم من ورقة DT) ──
# حساب فيزيائي offline فوق ميزان الماء/GDD — لا توأم رقمي، لا M2M، لا ML.
# نقاط /api/v1/scenario/* نُقلت إلى api/routers/scenario.py (نمط P0) — والاستيرادات
# المرافقة (DailyTemp/WeatherInput/whatif_*) نُقلت معها لإزالة F401. النماذج تبقى هنا
# (تُستورَد من الموجِّه + _rebuild_pydantic_models).


# نقطة /api/v1/scenario/temperature نُقلت إلى api/routers/scenario.py (نمط P0).


# نقطة /api/v1/scenario/planting-date نُقلت إلى api/routers/scenario.py (نمط P0).


# نقطة /api/v1/scenario/rainfall نُقلت إلى api/routers/scenario.py (نمط P0).


# ─── ٢٤. تظافر القرائن ودرجات التوصية (اتّفاق: القرائن المتظافرة ترقى) ─
# نقطة /api/v1/evidence/corroborate نُقلت إلى api/routers/evidence.py (نمط P0) —
# والاستيراد المرافق (Evidence/EvidenceType/corroborate) نُقل معها لإزالة F401.
# النماذج (EvidenceInput/CorroborationRequest) تبقى هنا (تُستورَد من الموجِّه).


# ─── ٢٥. التقويم الثقافي (عرض فقط — خارج محرّك القرار صراحةً) ────
# نقطة /api/v1/cultural-calendar نُقلت إلى api/routers/cultural_calendar.py (نمط P0).


# ─── ٢٦. التوقيت الفلكي الرصدي (مرساة موسميّة + تحقّق مع GDD) ────
# الشروق الاحتراقي كأداة توقيت رصديّة (لا تنجيم) — يعمل offline، يُعرَض مع GDD.


# نقطة /api/v1/regional-calendar نُقلت إلى api/routers/regional_calendar.py (نمط P0).


# نقاط /api/v1/recommendations/{economic-adaptation,capacity-profiles,candidates}
# نُقلت إلى api/routers/recommendations.py (نمط P0).


# نقاط /api/v1/rbac/{who-can,permission-matrix,preview-role-change} نُقلت إلى
# api/routers/rbac.py (نمط P0). نقاط /api/v1/admin/events/dead-letter[/...] نُقلت
# إلى api/routers/admin.py (نمط P0). التبعيات/المساعِدات تبقى هنا وتُستورَد من الموجِّهات.


# نقطة /api/v1/recommendations/outcomes نُقلت إلى api/routers/recommendations.py
# (نمط P0) — النموذج OutcomeRecordRequest يبقى هنا (نماذج/تبعيات لا تُنقَل).


# نقطة /api/v1/indices/coverage-report نُقلت إلى api/routers/indices.py (نمط P0).


# نقاط /api/v1/crops/* (drought-resilience) نُقلت إلى api/routers/crops.py (نمط P0).


# ─── ٢٧. التماسك الزمني الموحّد (Convergence) ──────────────────────
# يضمن أنّ المحرّكات الزمنيّة (GDD/water_balance/astronomical) على مرجع واحد.


# ─── ٢٨. حاجز سلامة المدخلات الكيميائيّة (مُكيَّف من v9، سدّ فجوة سلامة) ─
# نقاط /api/v1/chemical-safety/* نُقلت إلى api/routers/chemical_safety.py (نمط P0) —
# والاستيراد المرافق (check_chemical/list_banned) نُقل معها لإزالة F401. النموذج يبقى
# هنا (يُستورَد من الموجِّه + _rebuild_pydantic_models).


# ─── ٢٩. مراقبة الحقول بالكاميرا (عين ميدانيّة، لا كشف آلي بالـML) ──
# مسارات /api/v1/cameras/* نُقلت إلى api/routers/cameras.py (نمط P0).
# النماذج تبقى هنا وتُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# ─── ٣٠. نماذج طلب حساسيّة المراحل للإجهاد المائي ─────────────────
# الدوالّ نُقلت إلى api.routers.water_sensitivity؛ النماذج تبقى هنا وتُستورَد منه
# (إبقاء النماذج في main يحفظ _rebuild_pydantic_models واستيرادات الاختبارات).


# ─── ٣١. الدورة الزراعيّة (تعاقب المحاصيل — خصوبة وقائيّة) ──────────
# نقاط /api/v1/rotation/* نُقلت إلى api/routers/rotation.py (نمط P0) — والاستيراد
# المرافق (evaluate_rotation/rotation_principles/suggest_next_crop) نُقل معها لإزالة F401.


# ─── ٣٢. تقويم مواعيد الزراعة المثلى (نوافذ + تحذيرات التبكير/التأخير) ─
# نقاط /api/v1/planting/* نُقلت إلى api/routers/planting.py (نمط P0) — والاستيرادات
# المرافقة (check_planting_date/planting_window/supported_crops) نُقلت معها لإزالة F401.


# ─── ٣٣. الإدارة المتكاملة للآفات (IPM — نهج متدرّج، الكيميائي ملاذ أخير) ─
# نقاط /api/v1/ipm/* نُقلت إلى api/routers/ipm.py (نمط P0) — والاستيرادات المرافقة
# (ipm_plan/pests_for_crop/supported_pests) نُقلت معها لإزالة F401.


# ─── ٣٤. إدارة الملوحة (تصنيف + غسيل + صوديوم — معايير FAO) ────────
# نقطة /api/v1/salinity/assess نُقلت إلى api/routers/salinity.py (نمط P0).
# النموذج يبقى هنا ويُستورَد من الموجِّه (حفظاً لـ_rebuild_pydantic_models/الاختبارات).


# ─── ٣٥. دليل البنّ اليمني (محصول نقدي للمرتفعات — شجري دائم) ──────
# مسارات /api/v1/coffee/* مُستخرَجة إلى routers/coffee.py.


# ─── ٣٦. ما بعد الحصاد (التخزين وتقليل الفقد) ─────────────────────
# مسارات /api/v1/postharvest/* نُقلت إلى api/routers/postharvest.py (نمط P0).


# ─── ٣٧. البذور المحسّنة + الأساليب الزراعيّة المحسّنة ─────────────
# نقاط /api/v1/practices/* نُقلت إلى api/routers/practices.py (نمط P0) — والاستيراد
# المرافق (practice_guide/supported_practices) نُقل معها لإزالة F401. نقاط /api/v1/seed/*
# في api/routers/seed.py تستورد رموزها مباشرةً من api.seed_and_practices.


# نموذج طلب تقييم مصدر البذار — يبقى مُعرَّفاً هنا ويُستورَد من api.routers.seed
# (إبقاء النماذج في main يحفظ _rebuild_pydantic_models واستيرادات الاختبارات).


# ─── ٣٨. إدخال محاصيل/أشجار جديدة (استلهام من جازان/نجران) ─────────


# ─── ٣٩. بروتوكول أخذ عيّنة التربة (دقّة التحليل تبدأ من العيّنة) ──
# مسارات /api/v1/soil-sampling/* مُستخرَجة إلى routers/soil_sampling.py.


# ─── ٤١. دراسة الجدوى الاقتصاديّة (هل سأربح؟) ─────────────────────
# نموذج FeasibilityRequest نُقِل إلى api/feasibility_models.py (تفكيك B1)
# ويستوردها routers/economics.


# ─── ٤٢. الإكثار الخضري (اللاجنسي) + اختيار الأصل المقاوم ─────────
# مسارات /api/v1/propagation/* مُستخرَجة إلى routers/propagation.py.


# ─── ٤٣. تصنيف الأقاليم المناخيّة-الزراعيّة لليمن (أين أنت → ماذا يناسبك) ──
# نُقلت نقاط /api/v1/agro-zones/* إلى api/routers/agro_zones.py (نمط P0)؛
# واستيراد api.agro_climate_zones المرافق نُقل معها لإزالة F401.


# ─── ٤٤. تحديد الإقليم من إحداثيّات الحقل (GPS → محافظة + إقليم + مناخ) ──
# نقطتا /api/v1/geo-locate/{field,recommend} نُقلتا إلى api/routers/geo_locate.py
# (نمط P0) — والاستيراد المرافق (locate_field/locate_and_recommend) نُقل معها لإزالة
# F401. (الكشف العكسي _reverse_geocode يبقى هنا — يستورد locate_field كسولاً داخله.)


# ─── ٤٥. نوافذ المخاطر المناخيّة الموسميّة + ساعات البرودة ──
# نقاط /api/v1/seasonal-risk/* نُقلت إلى api/routers/seasonal_risk.py (نمط P0) —
# والاستيرادات المرافقة (chill_hours_estimate/stage_risk_check/zone_risk_calendar)
# نُقلت معها لإزالة F401.


# ─── ٤٧. تحليل سجلّ الطقس اليومي → ذكاء زراعي (إجهاد حراري + ET0 + عجز مائي) ──


# ─── ٤٩. محرّك القرار الزراعي الموحّد (عقل الحقل) ──


# ─── طبقة تفسير القرار بالذكاء الاصطناعي (Claude يشرح، القواعد تقرّر) ──


# ─── ٥٠. مخطّط البستان المختلط الاستثماري (لوز/زيتون/فستق) ──
# نقاط /api/v1/orchard/* نُقلت إلى api/routers/orchard.py (نمط P0) — والاستيراد
# المرافق (mixed_orchard_plan/orchard_economics_note) نُقل معها لإزالة F401.


# ─── ٥١. محاصيل عالية القيمة قليلة الانتشار (فرص دخول مبكر) ──
# نقاط /api/v1/high-value-crops/* نُقلت إلى api/routers/high_value_crops.py (نمط P0) —
# والاستيراد المرافق (high_value_crop_detail/list_high_value_crops) نُقل معها لإزالة F401.


# ─── ٥٢. منتجات تصديريّة متخصّصة (موجة ثانية: أصماغ/توابل/أصباغ) ──
# نقاط /api/v1/niche-crops/* نُقلت إلى api/routers/niche_crops.py (نمط P0) — والاستيراد
# المرافق (list_niche_crops/niche_crop_detail) نُقل معها لإزالة F401.


# ─── ٥٣. زيوت عطريّة + أعلاف موفّرة للماء (موجة رابعة) ──
# نقطة /api/v1/aromatic-crops/list نُقلت إلى api/routers/aromatic_crops.py ونقطة
# /api/v1/fodder-alternatives/list إلى api/routers/fodder_alternatives.py (نمط P0) —
# والاستيراد المرافق (list_aromatic_crops/list_fodder_alternatives) نُقل معها لإزالة F401.


# ─── ٥٤. الريّ الذكي: قراءة مستشعر الرطوبة + قرار RWC ──
# نُقلت نقاط /api/v1/irrigation/{soil-types,moisture-decision} إلى
# api/routers/irrigation.py (نمط P0) — والاستيراد المرافق نُقل معها لإزالة F401.


# ─── ٥٥. WOFOST عبر المحاصيل: دليل تعديل البارامترات ──
# نقاط /api/v1/wofost/* نُقلت إلى api/routers/wofost.py (نمط P0) — والاستيراد المرافق
# (list_supported_crop_types/wofost_adaptation_guidance) نُقل معها لإزالة F401.


# ─── ٥٦. فحص التناقض الزراعي + نضارة القرار ──
# (نُقل استيراد check_decision_freshness/check_irrigation_consistency إلى
#  api/routers/consistency.py بعد نقل المعالِجَين — لم يبقَ لهما مستخدِم
#  على مستوى الوحدة في main.py؛ الاستيراد الكسول داخل startup يبقى مستقلّاً.)


# ─── ٥٧. الحالة التشغيليّة الموحّدة للحقل ──
# نقطة /api/v1/field/operational-state نُقلت إلى api/routers/field_single.py (نمط P0)
# — والاستيراد المرافق (resolve_field_state) نُقل معها لإزالة F401.


# ─── ٥٧-ب. الحالة القانونيّة الموحّدة للحقل (Canonical Field State — Phase 1) ──
# مصدر الحقيقة الواحد للحالة الزراعيّة: على عكس /operational-state أعلاه (آلة
# حاسبة بلا مصادقة، يمرّر المتّصِل كلّ المدخلات)، هذه النقطة tenant-scoped وتجمع
# مدخلات القرار من مصادرها القانونيّة في قاعدة المنصّة بنفسها (نضارة NDVI/تربة/طقس)
# ثمّ تركّبها عبر نفس resolve_field_state. تُرجِع المدخلات أيضاً (شفافيّة التدقيق:
# أيّ مصدر دخل في القرار). الإسقاط المُخزَّن + توجيه بقيّة المستهلكين = مراحل لاحقة.


# ─── ٥٧-ب-٢. تنبيهات مُشتقّة من الحالة القانونيّة الموحّدة (Stage F — derived) ──
# على عكس POST /api/v1/alerts (محتواه من المتّصِل: title_ar/message_ar يدويّ)، هذه
# النقطة تشتقّ تنبيهات صادقة **من الحالة** (مثل مسار المايسترو الذي يقيّم الحالة
# الموحّدة): تُعيد حساب field_state ثمّ تشتقّ تنبيهات بسيطة من agronomic.operational_
# truths + نمط التنفيذ عبر دالّة نقيّة _derive_alerts_from_state (مُختبَرة بلا قاعدة).
# اشتقاق للعرض فقط: لا تكتب في جدول alerts ولا تُصدِر أحداثاً. صدق: لا حقائق ⇒ [].


# ─── ٥٧-ج. قناة خدمة-لخدمة للحالة القانونيّة (للمنسّق/guardrails) ──
# Internal service-to-service routes moved to api/routers/internal_service.py (P1 residual bootstrap).


# ─── ٦٠. أتمتة الصور الجوّية + المؤشّرات (Sentinel عبر raster-service) ──
# نموذج طلب تسجيل حقل للصور — يبقى مُعرَّفاً هنا ويُستورَد من api.routers.automation
# (إبقاء النماذج في main يحفظ _rebuild_pydantic_models واستيرادات الاختبارات).


# ─── ٦١. أتمتة تقييم التنبيهات (تشغيل دوريّ/عند الطلب لكلّ حقول المستأجِر) ──
# الكادينس (ثوان) الذي يُتوقَّع أن يُطلَق فيه التقييم الدوريّ لكلّ الحقول.
# يُعرَض في scheduler-status. الافتراض ٦ ساعات (توقّع الطقس يومي عمليّاً؛
# ٦ ساعات تلتقط تحوّلات الحرارة/المطر دون إغراق Open-Meteo). قابل للضبط عبر ENV.
ALERTS_EVAL_INTERVAL_SECONDS = int(os.getenv("SAHOOL_ALERTS_EVAL_INTERVAL_SECONDS", "21600"))


# ─── استبيان دخول المزارع (ONBOARDING) ──────────────────────────


# نموذج EdgeSyncRequest نُقِل إلى api/edge_models.py (تفكيك B1) ويستوردها routers/edge.


# ─── Entry point للتطوير ─────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn

    # P1-2: reload فقط في التطوير (SAHOOL_ENV=development)، مطفأ افتراضيّاً
    _reload = os.getenv("SAHOOL_ENV", "production").lower() == "development"
    uvicorn.run(
        "api.main:app",
        host="0.0.0.0",
        port=8000,
        reload=_reload,
        log_level="info",
    )


# ─── مرشد أخذ عيّنات التربة (البند ٣ تكملة) ──────────────────────
# نقطة /api/v1/sampling/strategy نُقلت إلى api/routers/sampling.py (نمط P0).


# ═══════════════════════════════════════════════════════════════════
# Field Intelligence — endpoint التشغيل الحيّ للمايسترو
# يربط: auth → tenant → محوّلات حيّة → المايسترو → الحالة → حدث الحفظ
# ═══════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════
# تحليل ماء الريّ — endpoint حيّ يستدعي irrigation_water_analysis (كان معزولاً)
# نقيّ-حسابيّ (SAR/RSC + تصنيف FAO-29/USDA-197/USSL)، بلا قاعدة. tenant من التوكن.
# ═══════════════════════════════════════════════════════════════════


# ── OpenAPI FIX: إعادة بناء نماذج pydantic ذات التعليقات المؤجّلة ──────────
# مع `from __future__ import annotations` تصبح كل التعليقات نصوصاً مؤجّلة، فبعض
# النماذج (forward refs) تحتاج model_rebuild() وإلّا يفشل توليد مخطّط OpenAPI
# بـ500 (مثل OnboardingSubmitRequest) ويتعطّل /openapi.json وexport_openapi.py.
# نُعيد بناء كل نماذج هذه الوحدة بأمان بعد تعريفها جميعاً.
def _rebuild_pydantic_models() -> None:
    import sys as _sys

    _mod = _sys.modules[__name__]
    for _name in dir(_mod):
        _obj = getattr(_mod, _name, None)
        try:
            if isinstance(_obj, type) and issubclass(_obj, BaseModel) and _obj is not BaseModel:
                _obj.model_rebuild()
        except Exception:  # noqa: BLE001 — إعادة البناء أفضل-جهد، لا تُفشل الإقلاع
            pass


_rebuild_pydantic_models()


# ─── تسجيل موجِّهات APIRouter (تفكيك main تدريجيّاً، نمط P0) ────────────────
# يُستورَد في نهاية الوحدة فقط — بعد تعريف كلّ التبعيات/النماذج المشتركة — كي
# يُحلّ الاستيراد الدائريّ: routers/boundaries.py يستورد من api.main، وحين يصل
# المُفسّر إلى هنا تكون كلّ تلك الرموز مُعرَّفة. التسجيل يحدث وقت الاستيراد فتُسجَّل
# المسارات على ``app`` كما لو كانت مُعرَّفة هنا (مخطّط OpenAPI مطابق).
# دفعة 7 (routers-batch7): ١٥ نطاقاً مُستخرَجاً (تحليلات/مؤشّرات/ثقة/زمن/تشخيص/
# تعلّم/سوق/اتّساق/إدخال/اقتصاد/تهيئة/طقس-تحليلي/قرار/أمثال/توقيت-فلكي).
# دفعة الأمن/الهوية (routers-sec) — نطاقات auth/me/tenant/rbac/admin مُفكَّكة من main
# (نمط P0، سلوك محفوظ بالكامل: مسارات/أذونات/توكن/OpenAPI مطابقة).

# الدفعة ٩ (Batch 9) — نطاقات CQRS/استبطان + كتابات (commands/events/lineage/replay/
# lifecycle/seasons/alerts/tasks/farms) مُفكَّكة من main (نمط P0).

# الدفعة ٨ (Batch 8) — نطاقات إضافيّة مُفكَّكة من main (نمط P0)

# routers-plat: نطاقات منصّيّة مُستخرَجة (سلوك محفوظ، نمط P0)
# ── تسجيل الراوترات (مُستخرَج إلى api/router_registry.py — تقليص الوحدة الأحاديّة) ──
# يُستدعى هنا في نهاية الوحدة بعد تعريف app وكلّ الرموز المشتركة كي يُحلّ الاستيراد
# الدائريّ (وحدات الراوتر تستورد من api.main). السلوك/الترتيب محفوظ تماماً: مراحل
# 9-12 صراحةً + تسجيل تلقائيّ لـapi/routers/ + service_proxy متأخّراً.
from api.router_registry import register_routers  # noqa: E402

register_routers(app)
