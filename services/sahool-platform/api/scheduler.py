"""
api/scheduler.py — جدولة المهام الدوريّة (أتمتة داخليّة خفيفة)

الفجوة التي يسدّها:
  المنصّة فيها event_bus بنمط outbox موثوق (للأحداث) وNATS (للتنسيق)، لكن
  لا يوجد ما **يُطلق** المهام الدوريّة تلقائيّاً: سحب الطقس يوميّاً، فحص صور
  Sentinel الجديدة كلّ دورة قمر، تنظيف البيانات، فحص نضارة القرارات.

لماذا هذا بدل n8n (قرار صريح):
  ✓ قابل للاختبار آليّاً (جزء من 283 اختبار)، عكس صناديق n8n
  ✓ يستخدم event_bus + asyncio الموجودين — بلا تبعيّة خارجيّة جديدة
  ✓ المنطق يبقى في كود مُراجَع، لا في طبقة بصريّة منفصلة
  ✗ ليس بديلاً لـNATS (التنسيق الحدثي) — مكمّل له (الإطلاق الزمني)
  n8n يبقى مناسباً للأتمتة المحيطيّة الخارجيّة (Telegram/Odoo/بريد) لو رغبت
  لاحقاً، لكنّ منطق القرار الزراعي يبقى هنا.

التصميم:
  - تسجيل مهامّ بفاصل زمني (seconds) + دالّة async
  - كلّ مهمّة معزولة: فشلها لا يُسقط البقيّة (try/except + backoff)
  - asyncio خالص، يبدأ/يتوقّف مع دورة حياة التطبيق (lifespan)
  - يسجّل آخر تشغيل/نجاح/فشل لكلّ مهمّة (مراقبة)
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from weakref import WeakValueDictionary

logger = logging.getLogger("sahool.scheduler")

# نوع دالّة المهمّة: async بلا وسائط، تُرجع None
TaskFn = Callable[[], Awaitable[None]]


# R7: القفل الاستشاريّ يمنع **التداخل** فقط؛ نسخٌ بأطوارٍ مختلفة تُشغّل المهمّة N مرّة لكلّ
# فترة متتابعةً. نحجز «الفترة» في Redis (SET NX PX) فتعمل مرّة واحدة عبر العنقود لكلّ فترة.
# الحجز يستخدم Redis الكاش (REDIS_URL)؛ بلا Redis أو عند عطله
# ⇒ fail-open إلى سلوك القفل وحده (عمل مكرّر أهون من تخطّي سحب الطقس).
_PERIOD_KEY_PREFIX = "sahool:scheduler:period:"
_PERIOD_SLACK_MAX_SECONDS = 30.0
_period_client: Any = None
_period_client_url: str | None = None


def _period_redis() -> Any:
    """عميل Redis للحجز الدوريّ أو None (يُبنى كسولاً من REDIS_URL؛ لا اتّصال عند البناء)."""
    global _period_client, _period_client_url
    url = os.getenv("REDIS_URL", "")
    if not url:
        return None
    if _period_client is None or _period_client_url != url:
        import redis as _redis

        _period_client = _redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        _period_client_url = url
    return _period_client


def _period_ttl_ms(period_seconds: float) -> int:
    """TTL الحجز = الفترة ناقص هامش صغير (≤5%، ≤30ث).

    التكّة التالية لنسخةٍ واحدة تأتي بعد ``period`` كاملة من نهاية التشغيل ⇒ الحجز قد
    انقضى دائماً ⇒ سلوك النسخة الواحدة لا يتغيّر. الهامش يمتصّ انجراف الساعات/المؤقّتات.
    """
    slack = min(period_seconds * 0.05, _PERIOD_SLACK_MAX_SECONDS)
    return max(1, int((period_seconds - slack) * 1000))


async def _claim_period(task_name: str, period_seconds: float) -> str | bool:
    """يحجز فترة هذه المهمّة عبر العنقود. يُرجِع رمز الحجز، أو False إن حجزتها نسخة
    أخرى، أو True إن تعذّر Redis (fail-open: يُشغَّل كما قبل R7)."""
    client = _period_redis()
    if client is None:
        return True
    token = secrets.token_hex(8)
    try:
        claimed = await asyncio.to_thread(
            client.set,
            _PERIOD_KEY_PREFIX + task_name,
            token,
            nx=True,
            px=_period_ttl_ms(period_seconds),
        )
    except Exception as e:  # noqa: BLE001 — عطل Redis لا يُجمّد المهامّ (fail-open)
        logger.warning("مهمّة %s: تعذّر حجز الفترة في Redis (%s) — تشغيل بالقفل وحده", task_name, e)
        return True
    return token if claimed else False


def _release_period_if_owner(client: Any, key: str, token: str) -> None:
    """Release a failed claim while the watched token still belongs to this task."""
    from redis.exceptions import WatchError

    with client.pipeline() as pipe:
        pipe.watch(key)
        # The pipeline context unwatches automatically on an early return.
        if pipe.get(key) not in (token, token.encode()):
            return
        pipe.multi()
        pipe.delete(key)
        try:
            pipe.execute()
        except WatchError:
            # Expiry or a competing write invalidated the reservation.
            pass


async def _settle_period(task_name: str, period_seconds: float, token: str, ok: bool) -> None:
    """نجاح ⇒ تُعاد الفترة من **نهاية** التشغيل (التشغيل الطويل لا يُقصِّرها).
    فشل ⇒ يُحرَّر الحجز ليُعاد المحاولة (backoff أو نسخة أخرى) — تُسجَّل الفترة الناجحة فقط."""
    client = _period_redis()
    if client is None:
        return
    key = _PERIOD_KEY_PREFIX + task_name
    try:
        if ok:
            await asyncio.to_thread(client.set, key, token, px=_period_ttl_ms(period_seconds))
        else:
            await asyncio.to_thread(_release_period_if_owner, client, key, token)
    except Exception as e:  # noqa: BLE001 — أسوأ الحالات: تشغيل إضافيّ، لا تجميد
        logger.warning("مهمّة %s: تعذّر تسوية حجز الفترة (%s)", task_name, e)


@asynccontextmanager
async def _advisory_session_lock(pool: Any, lock_key: str) -> AsyncIterator[bool]:
    """قفل استشاريّ جلسيّ غير حاجب؛ يُعطي True إن مُلِك، ويُحرَّر على نفس الاتّصال."""
    async with pool.acquire() as conn:
        locked = await conn.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", lock_key)
        if not locked:
            yield False
            return
        try:
            yield True
        finally:
            # نفس الاتّصال ⇒ نفس الجلسة ⇒ تحرير صحيح (القفل جلسيّ لا معامليّ).
            await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", lock_key)


# Local admission is separate from the cross-replica advisory lock. In the
# four-session jobs pool, four simultaneous scheduler lock holders could leave
# no connection for their own queries or for the outbox relay at cold startup.
# Weak values keep idle pools/event loops from being retained by this registry.
_local_admission: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, int], asyncio.Lock] = (
    WeakValueDictionary()
)


def _local_scheduler_admission(pool: Any) -> asyncio.Lock:
    max_size = getattr(pool, "get_max_size", None)
    if max_size is not None and max_size() < 2:
        raise RuntimeError("Scheduler advisory locks require at least two pool connections")
    key = (asyncio.get_running_loop(), id(pool))
    return _local_admission.setdefault(key, asyncio.Lock())


def cluster_singleton(fn: TaskFn, *, task_name: str, pool_getter: Callable[[], Any]) -> TaskFn:
    """يلفّ مهمّة مجدولة لتعمل على **نسخة واحدة فقط** عبر نسخ المنصّة (أفضل ممارسة).

    المُجدوِل يعمل داخل العمليّة (asyncio) في كلّ نسخة؛ بلا تنسيق، N نسخة تُطلق نفس
    المهمّة الدوريّة N مرّة (ضرب مزوّد مكرّر، عمل زائد). هذا اللفّ يحصل على قفل استشاريّ
    **غير حاجب على مستوى الجلسة** (``pg_try_advisory_lock``): النسخة التي تملك القفل
    تُشغّل المهمّة، والبقيّة تتخطّى هذه التكّة بلا خطأ. جلسة لا معاملة مفتوحة (المهمّة قد
    تطول — لا نُبقي transaction مفتوحاً)؛ القفل يُحرَّر في ``finally``، ويُحرِّره Postgres
    تلقائيّاً إن ماتت الجلسة (انهيار النسخة لا يُجمِّد المهمّة أبداً).

    والقفل وحده يمنع التداخل لا التكرار (R7): تحته يُحجَز «الفترة» عبر Redis فتعمل المهمّة
    مرّة لكلّ فترة عبر العنقود. الفترة = فاصل التسجيل، يربطها ``Scheduler.register`` عبر
    ``bind_period`` (مصدر واحد للحقيقة). بلا ربط ⇒ القفل وحده (السلوك السابق).

    بلا مسبح (تطوير/متدهور): تعمل المهمّة محليّاً — عمليّة واحدة أصلاً، لا تنازع.
    """
    lock_key = f"sahool-scheduler:{task_name}"
    period: dict[str, float | None] = {"seconds": None}

    async def _run_once_per_period() -> None:
        seconds = period["seconds"]
        if seconds is None:
            await fn()
            return
        claim = await _claim_period(task_name, seconds)
        if claim is False:
            logger.info("مهمّة %s: تُخطّيت — نُفِّذت في هذه الفترة على نسخة أخرى", task_name)
            return
        if claim is True:  # Redis غير متاح ⇒ القفل وحده
            await fn()
            return
        try:
            await fn()
        except BaseException:
            await _settle_period(task_name, seconds, claim, ok=False)
            raise
        await _settle_period(task_name, seconds, claim, ok=True)

    async def _wrapped() -> None:
        pool = pool_getter()
        if pool is None:
            await fn()
            return
        async with _local_scheduler_admission(pool):
            async with _advisory_session_lock(pool, lock_key) as locked:
                if not locked:
                    logger.info(
                        "مهمّة %s: تُخطّيت هذه التكّة — نسخة أخرى تحمل القفل الاستشاريّ",
                        task_name,
                    )
                    return
                await _run_once_per_period()

    def _bind_period(seconds: float) -> None:
        period["seconds"] = float(seconds)

    _wrapped.bind_period = _bind_period  # type: ignore[attr-defined]
    return _wrapped


@dataclass
class ScheduledTask:
    name: str
    interval_seconds: float
    fn: TaskFn
    enabled: bool = True
    # حالة المراقبة
    last_run_at: str | None = None
    last_success_at: str | None = None
    last_error: str | None = None
    run_count: int = 0
    error_count: int = 0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "interval_seconds": self.interval_seconds,
            "enabled": self.enabled,
            "last_run_at": self.last_run_at,
            "last_success_at": self.last_success_at,
            "last_error": self.last_error,
            "run_count": self.run_count,
            "error_count": self.error_count,
        }


class _SeasonRefreshDeferred(RuntimeError):
    """Report a failed projection without backing off unrelated healthy tenants."""


class Scheduler:
    """جدولة خفيفة قائمة على asyncio. كلّ مهمّة في حلقتها المستقلّة."""

    def __init__(self) -> None:
        self._tasks: dict[str, ScheduledTask] = {}
        self._handles: list[asyncio.Task] = []
        self._running = False

    def register(
        self,
        name: str,
        interval_seconds: float,
        fn: TaskFn,
        enabled: bool = True,
    ) -> None:
        """يسجّل مهمّة دوريّة. الاسم فريد — التسجيل المكرّر يستبدل."""
        if interval_seconds <= 0:
            raise ValueError(f"interval_seconds يجب أن يكون موجباً: {name}")
        # R7: المهمّة الملفوفة بـcluster_singleton تأخذ فترتها من فاصل التسجيل نفسه.
        bind_period = getattr(fn, "bind_period", None)
        if callable(bind_period):
            bind_period(interval_seconds)
        self._tasks[name] = ScheduledTask(name, interval_seconds, fn, enabled)
        logger.info(f"مهمّة مُسجّلة: {name} كلّ {interval_seconds}ث")

    async def _run_task_loop(self, task: ScheduledTask) -> None:
        """حلقة مهمّة واحدة — معزولة: فشلها لا يؤثّر على غيرها."""
        # backoff تصاعدي عند الفشل المتكرّر (سقف ساعة)
        backoff = task.interval_seconds
        while self._running:
            if not task.enabled:
                await asyncio.sleep(task.interval_seconds)
                continue
            task.last_run_at = datetime.now(UTC).isoformat()
            task.run_count += 1
            try:
                await task.fn()
                task.last_success_at = datetime.now(UTC).isoformat()
                task.last_error = None
                backoff = task.interval_seconds  # أعِد الضبط عند النجاح
                await asyncio.sleep(task.interval_seconds)
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001 — عزل المهمّة مقصود
                task.error_count += 1
                task.last_error = f"{type(e).__name__}: {e}"
                logger.exception(f"فشل المهمّة {task.name}: {e}")
                # backoff تصاعدي بسقف ساعة
                backoff = (
                    task.interval_seconds
                    if isinstance(e, _SeasonRefreshDeferred)
                    else min(backoff * 2, 3600)
                )
                await asyncio.sleep(backoff)

    def start(self) -> None:
        """يبدأ كلّ المهامّ المسجّلة (يُستدعى في lifespan startup)."""
        if self._running:
            return
        self._running = True
        for task in self._tasks.values():
            self._handles.append(asyncio.create_task(self._run_task_loop(task)))
        logger.info(f"الجدولة بدأت — {len(self._handles)} مهمّة")

    async def stop(self) -> None:
        """يوقف كلّ المهامّ بأمان (يُستدعى في lifespan shutdown)."""
        self._running = False
        for h in self._handles:
            h.cancel()
        # انتظر إلغاءها
        if self._handles:
            await asyncio.gather(*self._handles, return_exceptions=True)
        self._handles.clear()
        logger.info("الجدولة توقّفت")

    def status(self) -> dict:
        """حالة كلّ المهامّ — للمراقبة عبر endpoint."""
        return {
            "running": self._running,
            "task_count": len(self._tasks),
            "tasks": [t.to_dict() for t in self._tasks.values()],
        }

    def set_enabled(self, name: str, enabled: bool) -> bool:
        """تفعيل/تعطيل مهمّة وقت التشغيل."""
        if name in self._tasks:
            self._tasks[name].enabled = enabled
            return True
        return False


# مثيل وحيد للتطبيق
scheduler = Scheduler()


# ─── المهامّ الافتراضيّة (placeholders صادقة — تُربط بالمنطق الفعلي) ──
# ملاحظة صدق: هذه الدوال تُعرّف ماذا يُؤتمت ومتى. الربط بالمصادر الفعليّة
# (Open-Meteo، STAC، event_bus) يتمّ في lifespan التطبيق حيث تتوفّر الـpool
# والـhttp client. هنا نُعرّف الهيكل القابل للاختبار فقط.


def _jobs_pool():
    from api import main as platform_main

    return platform_main._JOBS_POOL or platform_main._DB_POOL


def register_default_tasks(
    *,
    fetch_weather: TaskFn | None = None,
    scan_new_imagery: TaskFn | None = None,
    check_decision_freshness: TaskFn | None = None,
    run_alerts_evaluation: TaskFn | None = None,
    alerts_evaluation_interval_seconds: float = 21600,
) -> None:
    """يسجّل المهامّ الدوريّة القياسيّة لـSAHOOL.

    تُمرَّر الدوال الفعليّة من lifespan (حيث الـpool متاح). إن لم تُمرَّر
    دالّة، تُتخطّى مهمّتها — صدق: لا نسجّل مهمّة فارغة تدّعي عملاً.
    """
    if fetch_weather:
        # الطقس يوميّاً (Open-Meteo) — 24 ساعة
        scheduler.register("fetch_weather", 86400, fetch_weather)
    if scan_new_imagery:
        # فحص صور Sentinel الجديدة — كلّ 24 ساعة. الكنس اليوميّ كافٍ (دورة القمر
        # ~5 أيّام)، والحقل نفسه لا يُعاد فحصه إلّا بعد مرور 24 ساعة على وقت التقاط
        # صورته السابقة (حارس per-field في imagery_automation.scan_all).
        scheduler.register("scan_new_imagery", 86400, scan_new_imagery)

        # واعتمادُ صورةٍ قد يُسحَب بعد حفظ متوسّطها: يُعاد السؤال عن المحفوظ كلّ ساعة لا كلّ يوم.
        async def recheck() -> None:
            from api.imagery_automation import imagery_automation

            if changed := await imagery_automation.recheck_stored_ndvi():
                logger.info("NDVI المحفوظ: تغيّر أو سُحب لـ%s حقل", changed)

        scheduler.register(
            "recheck_stored_ndvi",
            3600,
            cluster_singleton(recheck, task_name="recheck_stored_ndvi", pool_getter=_jobs_pool),
        )
    if check_decision_freshness:
        # فحص نضارة القرارات — كلّ ساعة
        scheduler.register("check_decision_freshness", 3600, check_decision_freshness)
    if run_alerts_evaluation:
        # تقييم تنبيهات كلّ الحقول دوريّاً — الكادينس قابل للضبط (افتراض 6 ساعات).
        # يُعرَض في scheduler-status ليتأكّد المشغّل من جريانه (أو ضربه خارجيّاً).
        scheduler.register(
            "alerts_evaluation",
            alerts_evaluation_interval_seconds,
            run_alerts_evaluation,
        )
    # D1: تسليمُ نيّات إبطال كاش الراستر إلى مالكها بعد الالتزام. يُسجَّل هنا لا في
    # main.py (سقفُ أسطره ممتلئ)، ومسبحُه يُقرأ عند كلّ تكّة من main (العقد في الوحدة).
    from api.onboarding import register_bootstrap_tasks
    from api.spatial_sync import register_dispatch_task

    register_dispatch_task(scheduler, cluster_singleton)
    register_bootstrap_tasks(scheduler, cluster_singleton, _jobs_pool)

    # ADR-0049: تسويةُ الريّ الآليّ من إيصالات الصمّام. مُطفأة افتراضاً (العلم يُقرأ في الوحدة).
    # ADR-0060: مُشغِّل فتحات الريّ الآليّ المُعتمَد، مُطفأ افتراضاً كذلك.
    from api.irrigation_closed_loop_runtime import register_runner_task, register_settlement_task

    register_settlement_task(scheduler, cluster_singleton)
    register_runner_task(scheduler, cluster_singleton)

    from api.harvest_models import register_harvest_dispatch

    register_harvest_dispatch(scheduler, cluster_singleton)

    async def refresh() -> None:
        await run_season_learning_refresh(_jobs_pool())

    scheduler.register(
        "season_learning_refresh",
        60,
        cluster_singleton(refresh, task_name="season_learning_refresh", pool_getter=_jobs_pool),
    )

    async def overdue() -> None:
        await alert_overdue_findings(_jobs_pool())

    scheduler.register(
        "overdue_corrective_findings",
        3600,
        cluster_singleton(overdue, task_name="overdue_corrective_findings", pool_getter=_jobs_pool),
    )


# ─── سرد المستأجرين لمسوح المُجدوِل الدوريّة (التنبيهات/النضارة) — عبر مسبح المهامّ ──
# العطل (R1): المسحان كانا يسردان ``SELECT DISTINCT tenant_id FROM fields`` على مسبح
# التطبيق (``sahool_app``، NOBYPASSRLS) **بلا سياق مستأجِر**. وسياسة ``tenant_isolation``
# على ``fields`` (FORCE، ``migrations/v9_rls_tenant_isolation.sql``) فاشلةٌ-مغلقة: سياقٌ
# فارغ ⇒ صفر صفوف ⇒ لا مستأجِر ⇒ لا تنبيه يُقيَّم أبداً، بصمت.
#
# الآليّة القائمة لا الجديدة: مسبح المهامّ (``sahool_jobs``، BYPASSRLS، يُمنح SELECT على
# كلّ الجداول في ``migrations/apply_in_compose.sh``) — نفسُ ``pool_getter`` الذي يُمرَّر
# إلى ``cluster_singleton`` أعلاه، ونفسُ ما يستعمله مجدوِل الطقس والصور والمرسِل. يُقرأ
# منه **المعرّف وحده**؛ قراءة الحقول نفسها تبقى بسياق المستأجِر (``tenant_connection``،
# RLS) في المُستدعي. يسكن هنا لا في ``main.py`` (سقف أسطره) ولا في وحدةٍ جديدة (ميزانيّة
# وحدات المنصّة): المُجدوِل مالكُ مسبح التكّة.
#
# وإن عاد المسبح إلى دورٍ مُقيَّد (لا ``JOBS_DATABASE_URL``) فالصفر لا يُقرأ «لا مستأجرين»:
# يُقاس الدور كما في ``imagery_automation.bind_recovery_pool`` (مراجعة #1009) ويُعلَن حرجاً.
TENANTS_WITH_FIELDS_SQL = "SELECT DISTINCT tenant_id FROM fields WHERE tenant_id IS NOT NULL"


async def list_sweep_tenant_ids(pool: Any, *, sweep: str) -> list[str]:
    """يُرجِع معرّفات المستأجرين ذوي الحقول عبر ``pool`` (مسبح المهامّ عابر المستأجرين).

    ``pool=None`` ⇒ قائمة فارغة. أخطاء الاتّصال/الاستعلام تُرفَع للمُستدعي (يتخطّى التكّة).
    صفرُ صفوفٍ تحت دورٍ مُقيَّد يُعلَن بمستوى حرج بدل أن يمرّ صمتاً.
    """
    if pool is None:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(TENANTS_WITH_FIELDS_SQL)
        if not rows:
            await _probe_restricted_role_zero(conn, sweep)
    return [str(r["tenant_id"]) for r in rows]


async def _probe_restricted_role_zero(conn: Any, sweep: str) -> None:
    from core.db_role_guard import ROLE_PROBE_SQL

    try:
        row = await conn.fetchrow(ROLE_PROBE_SQL)
    except Exception as e:  # noqa: BLE001 — تعذّر القياس ⇒ لا حكم (كحارس الدور)
        logger.debug("%s: تعذّر فحص دور مسبح السرد: %s", sweep, type(e).__name__)
        return
    declare_restricted_role_zero(row, sweep=sweep)


def declare_restricted_role_zero(role_row: Any, *, sweep: str) -> bool:
    """حكمُ صفرِ السرد على صفّ ``ROLE_PROBE_SQL``: يُعلَن حرجاً تحت دورٍ مُقيَّد.

    يُرجِع ``True`` إن أُعلِن. صفٌّ غائب (تعذّر القياس) أو دورٌ عابر ⇒ الصفرُ حقيقيّ (لا حقول).
    """
    from core.db_role_guard import role_can_bypass_rls

    if role_row is None or role_can_bypass_rls(role_row["rolsuper"], role_row["rolbypassrls"]):
        return False
    logger.critical(
        "🔓 %s: سرد المستأجرين أعاد صفراً بدورٍ مُقيَّد (NOBYPASSRLS) و`fields` تحت FORCE RLS "
        "⇒ لا شيء يُقيَّم. اضبط JOBS_DATABASE_URL على دور المهامّ (sahool_jobs).",
        sweep,
    )
    return True


async def run_season_learning_refresh(jobs_pool: Any) -> int:
    """Discover pending tenant IDs on the jobs pool, then switch to tenant RLS.

    Bound each tick to 128 attempts and 16 per tenant. Independent transactions
    release the tenant pool lock between projections. A failed projection keeps
    its identity and is tried again on a later tick, behind healthy requests.
    """
    from core.canonical_schemas import UserRole, UserSchema

    from api.learning_feedback import process_pending_season_refresh
    from api.platform_runtime import tenant_connection

    if jobs_pool is None:
        return 0
    async with jobs_pool.acquire() as discovery:
        tenants = await discovery.fetch(
            """SELECT tenant_id FROM season_learning_refresh_requests
               WHERE request_id IS NOT NULL GROUP BY tenant_id
               ORDER BY min(queued_at), tenant_id LIMIT 32"""
        )
        if not tenants:
            await _probe_restricted_role_zero(discovery, "season_learning_refresh")
    processed = 0
    failed = 0
    quota = min(16, 128 // max(1, len(tenants)))
    for row in tenants:
        tenant_id = str(row["tenant_id"])
        user = UserSchema(
            user_id="system-scheduler",
            tenant_id=tenant_id,
            role=UserRole.OWNER,
            name_ar="نظام الجدولة",
        )
        deferred_ids = set()
        for _ in range(quota):
            try:
                async with tenant_connection(user) as conn:
                    result = await process_pending_season_refresh(
                        conn, tenant_id=tenant_id, deferred_ids=deferred_ids
                    )
            except Exception as exc:
                failed += 1
                logger.warning(
                    "season learning refresh deferred for %s: %s", tenant_id, type(exc).__name__
                )
                break
            if result is None:
                break
            if result["status"] == "deferred":
                failed += 1
                deferred_ids.add(result["request_id"])
                logger.warning(
                    "season learning refresh %s deferred for %s: %s",
                    result["request_id"],
                    tenant_id,
                    result["error"],
                )
            else:
                processed += 1
    if failed:
        raise _SeasonRefreshDeferred(f"season learning refresh deferred for {failed} attempt(s)")
    return processed


# ─── Corrective findings that passed their due date (ADR-0057) ───────────────────────────────
# field-management-service owns the findings; here they are only read. The alert's id names the
# finding and the revision it was overdue at, so a deadline is told once however often this runs, and
# a date that was set and passed between two runs is still known to be another date.
_LATEST_FINDINGS = """
WITH latest AS (
    SELECT DISTINCT ON (finding_id) finding_id, field_id, revision, state, due_at,
           replace(finding_id::text, '-', '') AS hex
      FROM corrective_finding_events
     WHERE tenant_id = $1::uuid
     ORDER BY finding_id, revision DESC)
"""
# The ids are read first, as a list: joined to the alerts, a thousand findings took from seconds to a
# minute on tables the database had not analysed yet, as after a restore.
_SETTLE_FINDING_ALERTS_SQL = """
UPDATE alerts SET status = 'resolved'
 WHERE tenant_id = $1::uuid AND status <> 'resolved' AND alert_id = ANY (ARRAY(
    SELECT alert_id FROM (
    SELECT 'alr_cf_' || replace(finding_id::text, '-', '') || '_' || revision AS alert_id, due_at,
           first_value(state) OVER newest AS state_now, first_value(due_at) OVER newest AS due_now
      FROM corrective_finding_events
     WHERE tenant_id = $1::uuid
    WINDOW newest AS (PARTITION BY finding_id ORDER BY revision DESC)) told
     WHERE state_now = 'closed' OR due_now <> due_at))
"""
_ALERT_OVERDUE_FINDINGS_SQL = (
    _LATEST_FINDINGS
    + """
INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity, title_ar, message_ar, status)
SELECT 'alr_cf_' || l.hex || '_' || l.revision, $1::uuid, l.field_id, 'other',
       CASE f.severity WHEN 'critical' THEN 'critical' WHEN 'major' THEN 'warning' ELSE 'info' END,
       'مخالفة تجاوزت موعد معالجتها',
       'المخالفة «' || f.title || '» في الحقل ' || l.field_id || ' كان موعد معالجتها '
           || to_char(l.due_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI')
           || ' (UTC) ولم تُغلَق بعد. ' || CASE l.state WHEN 'action_done'
               THEN 'سُجّلت معالجتها، وتنتظر مراجعاً يتحقّق منها ويغلقها.'
               ELSE 'عالِجها ثمّ وثّق الإغلاق، أو حدّد لها موعداً جديداً.' END,
       'active'
  FROM latest l
  JOIN corrective_findings f
    ON f.tenant_id = $1::uuid AND f.field_id = l.field_id AND f.finding_id = l.finding_id
 WHERE l.state <> 'closed' AND l.due_at < $2::timestamptz
   AND l.hex <> ALL (ARRAY(
       -- read once for the tenant, not once per finding: alr_cf_<finding>_<revision>
       SELECT split_part(a.alert_id, '_', 3) FROM alerts a
        WHERE a.tenant_id = $1::uuid AND a.status <> 'resolved'
          AND starts_with(a.alert_id, 'alr_cf_')))
ON CONFLICT DO NOTHING  -- both alerts_pkey and v355's tenant-scoped parent key
RETURNING alert_id, field_id, severity
"""
)


async def alert_overdue_findings(jobs_pool: Any, *, now: datetime | None = None) -> int:
    """Tell the people of a field, once, of a finding whose due date has passed.

    The alert is settled when the finding is closed or gets another date; if it is overdue again
    after that, it is told again. An alert is kept only with its event. One tenant that fails does
    not hold back the others.
    """
    from core.canonical_schemas import UserRole, UserSchema

    from api.platform_runtime import _emit_domain_event, tenant_connection

    if jobs_pool is None:
        return 0
    async with jobs_pool.acquire() as discovery:
        if await discovery.fetchval("SELECT to_regclass('public.corrective_findings')") is None:
            return 0  # v320 is not applied here
        tenants = await discovery.fetch("SELECT DISTINCT tenant_id FROM corrective_findings")
        if not tenants:
            await _probe_restricted_role_zero(discovery, "overdue_corrective_findings")
    told, failed = 0, 0
    for tenant in tenants:
        user = UserSchema(
            user_id="system-scheduler",
            tenant_id=str(tenant["tenant_id"]),
            role=UserRole.OWNER,
            name_ar="نظام الجدولة",
        )
        asked = (user.tenant_id, now or datetime.now(UTC))
        try:
            async with tenant_connection(user) as conn:
                await conn.execute(_SETTLE_FINDING_ALERTS_SQL, user.tenant_id)
                alerts = await conn.fetch(_ALERT_OVERDUE_FINDINGS_SQL, *asked)
                for alert in alerts:
                    what = {"alert_type": "other", "field_id": alert["field_id"]}
                    what["severity"] = alert["severity"]
                    # Critical: an alert kept without its event would never be told.
                    await _emit_domain_event(
                        conn, user, "ALERT_CREATED", "alert", alert["alert_id"], what, critical=True
                    )
            told += len(alerts)
        except Exception as exc:  # noqa: BLE001 — its transaction rolled back; the rest go on
            failed += 1
            logger.warning("overdue findings of %s: %s", user.tenant_id, type(exc).__name__)
    if failed:
        raise RuntimeError(f"overdue findings not read for {failed} tenant(s)")
    return told
