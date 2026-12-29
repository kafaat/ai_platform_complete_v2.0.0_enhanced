"""Geometry history, scoped spatial reads and raster invalidation."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

logger = logging.getLogger("sahool.spatial_sync")

#: نوعُ المهمّة في ``processing_jobs`` (مملوكٌ للمنصّة) الذي يحمل نيّةَ إبطال كاش الراستر.
RASTER_INVALIDATION_JOB_TYPE = "raster.cache_invalidation"

# المحارفُ التي يقبلها raster-service في مفتاح الطلب (routers/registry_writes.py).
_REQUEST_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._:-]+")
_REQUEST_ID_MAX = 128


async def save_field_geometry_revision(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    geometry: dict[str, Any],
    changed_by: str | None,
    reason: str,
    source: str,
    metadata: dict[str, Any] | None = None,
) -> int:
    """Append a field geometry revision on the caller's transaction; a failure fails the save.

    Every caller runs this right after it changed ``fields.geometry`` on the same
    ``tenant_connection`` transaction, where the v134 trigger has already bumped
    ``geometry_version``. The boundary, its version and its history row must move together.

    This used to be "best effort": the INSERT sat in ``try/except Exception: return None``
    with no savepoint. A failed INSERT aborts the whole transaction in PostgreSQL, so the
    swallowed error made every later statement fail too; the raster intent and the domain
    event swallow theirs, and COMMIT on an aborted transaction rolls back without raising.
    The handler then answered success with the new boundary while nothing was stored
    (``tests_v9/test_field_geometry_save_atomic_live_pg.py``). The stated reason, that the
    v96 table might not exist yet, no longer holds: v96 precedes every migration the live
    schema probes have reported as applied. The error now propagates and the caller's
    ``except`` maps it to 503 with nothing half-applied.
    """
    rev = await conn.fetchval(
        """
        INSERT INTO field_geometry_history
            (tenant_id, field_id, geometry, changed_by, reason, source, metadata)
        VALUES ($1::uuid, $2, $3::jsonb, $4, $5, $6, $7::jsonb)
        RETURNING revision
        """,
        tenant_id,
        field_id,
        json.dumps(geometry),
        changed_by,
        reason,
        source,
        json.dumps(metadata or {}),
    )
    if os.getenv("FIELD_IMAGERY_RECOVERY_ENABLED", "").strip().lower() == "true":
        await record_cdse_admission(conn, tenant_id, field_id, int(rev), geometry)
    return int(rev)


def invalidation_request_id(
    *, field_id: str, reason: str, metadata: dict[str, Any] | None = None
) -> str:
    """مفتاحُ idempotency لأمر الإبطال — حتميٌّ متى عُرفت مراجعةُ الهندسة.

    ``(reason, field_id, geometry_revision)`` يسمّي تغييراً واحداً بعينه: إعادةُ إرسال
    الأمر نفسِه (مهلة، إعادةُ محاولة) تُطابق الصفَّ القائم في raster-service ولا تُدرج
    ثانياً، ومراجعةٌ هندسيّة ثانية مفتاحٌ ثانٍ لا تكرارٌ للأولى. بلا مراجعةٍ (سجلُّ
    المراجعات لم يُكتب — جدول v96 غائب) لا هويّةَ للتغيير، فيُولَّد مفتاحٌ عشوائيّ ويُعلَن
    ذلك بالاسم (``norev``) بدل ادّعاء حتميّةٍ ليست هناك.
    """
    rev = (metadata or {}).get("geometry_revision")
    if isinstance(rev, int) and not isinstance(rev, bool):
        raw = f"{reason}:{field_id}:rev{rev}"
    else:
        raw = f"{reason}:{field_id}:norev-{uuid.uuid4().hex}"
    safe = _REQUEST_ID_UNSAFE.sub("-", raw).strip("-._:") or "invalidation"
    return safe[:_REQUEST_ID_MAX]


async def mark_raster_cache_stale(
    conn, *, tenant_id: str, field_id: str, reason: str, metadata: dict[str, Any] | None = None
) -> int | None:
    """Record a durable raster-invalidation **intent** on the caller's transaction (D1).

    ``raster_cache_invalidations`` is owned by raster-service; the platform no longer
    writes it. What the platform owns is the *intent*: a ``processing_jobs`` row
    (``job_type = raster.cache_invalidation``, platform-owned by contract) written on the
    same connection — and therefore in the same transaction — as the field write. A
    rollback drops the intent with the field change; a commit makes it durable. No HTTP
    happens here: delivery to raster-service's owned command
    (``POST /v1/fields/{field_id}/cache-invalidations``) is done **after COMMIT** by
    the dispatcher section of this module (``run_once``), which retries with the same deterministic
    ``request_id`` and marks the intent completed only on the owner's acknowledgement.

    Best-effort, as the old insert was: the intent write runs inside a savepoint, so a
    failure neither aborts the enclosing transaction nor breaks the field save — it is
    logged with the field and request id so the loss is visible. Returns the intent's
    job id (existing one when the same request id is already recorded in this tenant).

    ``metadata.geometry_changed_at`` تكتبه القاعدةُ لا Python: ``now()`` معاملةِ الحقل نفسِها —
    اللحظةُ ذاتُها التي يحملها ``field_geometry_history.changed_at`` للمراجعة المُسمّاة. المالكُ
    يُبطِل به **ما سبق التغيير** وحدَه. المقيس حيّاً (2026-09-29): بدونه كان عاملُ الإبطال يَسِم
    كلَّ أصلٍ ``ready`` للحقل ``stale`` — ومنها صورُ Sentinel-2 التي أُنتِجت **بعد** إنشاء الحقل
    بثوانٍ — فتعود مصغّراتُها 404. وساعةُ القاعدة لا ساعةُ الحاوية: ``raster_assets.created_at``
    تكتبه القاعدةُ نفسُها، فالمقارنةُ بلا انحراف ساعات.
    """
    request_id = invalidation_request_id(field_id=field_id, reason=reason, metadata=metadata)
    params = {"request_id": request_id, "reason": reason, "metadata": dict(metadata or {})}
    try:
        async with conn.transaction():  # savepoint داخل معاملة المُستدعي
            existing = await conn.fetchval(
                """
                SELECT id FROM processing_jobs
                WHERE tenant_id = $1::uuid AND field_id = $2 AND job_type = $3
                  AND parameters->>'request_id' = $4
                ORDER BY id
                LIMIT 1
                """,
                tenant_id,
                field_id,
                RASTER_INVALIDATION_JOB_TYPE,
                request_id,
            )
            if existing is not None:
                return int(existing)
            job_id = await conn.fetchval(
                """
                INSERT INTO processing_jobs
                    (tenant_id, field_id, job_type, status, priority, parameters, result)
                VALUES ($1::uuid, $2, $3, 'pending', 3,
                        jsonb_set($4::jsonb, '{metadata,geometry_changed_at}', to_jsonb(now())),
                        '{}'::jsonb)
                RETURNING id
                """,
                tenant_id,
                field_id,
                RASTER_INVALIDATION_JOB_TYPE,
                json.dumps(params),
            )
            return int(job_id) if job_id is not None else None
    except Exception as exc:  # noqa: BLE001 — أفضل-جهد: نيّةُ الإبطال لا تكسر حفظَ الحقل
        logger.warning(
            "raster cache invalidation intent not recorded field=%s request=%s: %s",
            field_id,
            request_id,
            exc,
        )
        return None


# ═══ التسليمُ بعد الالتزام — المُوصِّل (D1) ═══════════════════════════════════════
#
# النيّةُ أعلاه نصفُ العقد؛ هذا نصفُه الآخر: بعد COMMIT يطالب المُوصِّلُ النيّاتِ
# المستحقّة بإجارة، يُرسل كلَّ نيّة إلى أمر raster-service المملوك
# (``POST /v1/fields/{field_id}/cache-invalidations`` عبر ``api.raster_service_client``)،
# ولا يَسِمها ``completed`` إلّا بإقرار المالك. فشلُ التسليم يُعيدها ``pending`` بمهلةٍ
# متزايدة والمفتاحِ نفسِه (raster-service يُزيل التكرار، فضياعُ الردّ لا يُدرج ثانياً)؛
# ورفضٌ لا تغيّره إعادةُ المحاولة (توكن/مستأجِر/أمرٌ غيرُ صالح) ينتهي ``failed`` بسببه في
# ``error_msg`` — مرئيّاً للمُشغِّل لا صامتاً.
#
# لماذا هنا لا في وحدةٍ جديدة: ميزانيّةُ وحدات المنصّة مجمَّدة
# (``platform_python_module_baseline.json``)، وهذه الوحدةُ هي «تزامنُ الهندسة وإبطالُ
# الراستر» أصلاً. ولماذا ``processing_jobs`` لا جدولٌ جديد: مملوكٌ للمنصّة بالعقد ويحمل
# إجاراتِ JSON على سابقة ``PlatformBootstrapStore`` — فلا هجرةَ ولا تفويضَ مسارٍ مجمَّد.
# ولماذا مهمّةُ مُجدوِل لا خدمةُ compose: ``api/main.py`` على سقف أسطره، والمنصّةُ تُدير
# كنسَها الدوريّ داخل العمليّة (``api.scheduler``) تحت ``cluster_singleton`` فتُنفَّذ بنسخةٍ
# واحدة لكلّ تكّة. التسليمُ يقرأ النيّاتِ عبر المستأجرين فيحتاج مسبحَ الوظائف
# (``JOBS_DATABASE_URL``)؛ على مسبح التطبيق وحدَه يُخفي عزلُ الصفوف كلَّ شيء فلا يُطالَب
# شيء — مُعلَنٌ لا مخفيّ. العميلُ يُستورَد كسولاً داخل ``run_once`` فقط: لا HTTP في متناول
# ``mark_raster_cache_stale``.

TASK_NAME = "raster_invalidation_dispatch"
LEASE_SECONDS = 120.0
MAX_ATTEMPTS = 8
#: back-off بعد المحاولة n (ثوانٍ) — الأخيرةُ تتكرّر حتّى نفاد المحاولات.
BACKOFF_SECONDS = (5, 15, 60, 300, 900, 1800, 3600, 7200)
#: رفضٌ لا تغيّره إعادةُ المحاولة: توكن/مستأجِر/أمرٌ غيرُ صالح. 404 **ليس** منها — كاشُ
#: مالك الحقل السالب في raster-service (15ث) قد يسبق رؤيةَ حقلٍ التُزم للتوّ.
PERMANENT_STATUSES = frozenset({400, 401, 403, 422})

SendFn = Callable[..., Awaitable[dict[str, Any]]]


def backoff_seconds(attempt: int) -> int:
    """ثوانٍ قبل المحاولة التالية بعد ``attempt`` محاولاتٍ فاشلة (تبدأ من 1)."""
    return BACKOFF_SECONDS[min(max(attempt, 1), len(BACKOFF_SECONDS)) - 1]


def _jsonish(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _rows_touched(result: Any) -> int:
    try:
        return int(str(result).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return 0


async def claim_due(conn: Any, *, limit: int = 25) -> list[dict[str, Any]]:
    """يُطالِب دفعةً من النيّات المستحقّة ويُؤجّرها — عبارةٌ واحدة، ``FOR UPDATE SKIP LOCKED``.

    مستحقّة = ``pending`` بلا إجارةٍ حيّة وبلا ``next_attempt_at`` في المستقبل، **أو**
    ``running`` انتهت إجارتُه (R5: عاملٌ مات بين المطالبة والإنهاء — كانت تبقى ``running``
    للأبد فلا يُسلَّم الإبطال). ``running`` بلا إجارةٍ تُعدّ منتهيةً بعد ``LEASE_SECONDS``
    من ``updated_at``. الاستعادةُ تَعُدّ المحاولةَ الضائعة (``attempts``+1، ``reclaimed``)
    فتبقى المحاولاتُ محدودة و``deliver`` يُنهي المستنفَدةَ ``failed``. تُوسَم ``running``
    بإجارةٍ ذات رمزٍ ومهلة؛ الإنهاءُ لاحقاً CAS على الرمز، فلا يكتب عاملٌ انتهت إجارتُه
    فوق عمل من أعاد المطالبة.

    المطالبةُ عابرةٌ للمستأجرين بالتصميم (كعامل outbox): تعمل على مسبح الوظائف
    (``JOBS_DATABASE_URL``، دورٌ يتجاوز عزلَ الصفوف). على مسبح التطبيق بلا سياق مستأجِر
    تُعيد صفراً صامتاً تحت عزل ``processing_jobs`` — حدٌّ مُعلَن لا يُعالَج هنا. كلُّ صفٍّ
    يُعاد يحمل ``tenant_id`` ويُنهى به (``_finish`` تُقيّد بالمستأجِر إلى جانب الإجارة).
    """
    rows = await conn.fetch(
        """
        WITH due AS (
            SELECT id FROM processing_jobs
            WHERE job_type = $1
              AND ((status = 'pending'
                    AND (result->'lease' IS NULL OR result->'lease' = 'null'::jsonb
                         OR (result->'lease'->>'expires_at')::timestamptz <= clock_timestamp())
                    AND (result->>'next_attempt_at' IS NULL
                         OR (result->>'next_attempt_at')::timestamptz <= clock_timestamp()))
                OR (status = 'running'
                    AND COALESCE((result->'lease'->>'expires_at')::timestamptz,
                                 COALESCE(updated_at, started_at, created_at)
                                     + make_interval(secs => $3),
                                 '-infinity'::timestamptz) <= clock_timestamp()))
            ORDER BY priority, id
            LIMIT $2
            FOR UPDATE SKIP LOCKED
        )
        UPDATE processing_jobs AS j
        SET status = 'running',
            started_at = COALESCE(j.started_at, clock_timestamp()),
            updated_at = clock_timestamp(),
            result = COALESCE(j.result, '{}'::jsonb) || jsonb_build_object(
                'lease', jsonb_build_object(
                    'token', gen_random_uuid()::text,
                    'expires_at', (clock_timestamp() + make_interval(secs => $3))::text),
                -- j.status هنا القيمةُ السابقة: running ⇒ استعادةٌ تَعُدّ المحاولةَ الضائعة.
                'reclaimed', j.status = 'running',
                'attempts', COALESCE((j.result->>'attempts')::int, 0)
                            + CASE WHEN j.status = 'running' THEN 1 ELSE 0 END)
        FROM due
        WHERE j.id = due.id
        RETURNING j.id, j.tenant_id::text AS tenant_id, j.field_id,
                  j.parameters::text AS parameters, j.result::text AS result
        """,
        RASTER_INVALIDATION_JOB_TYPE,
        int(limit),
        float(LEASE_SECONDS),
    )
    return [dict(r) for r in rows]


async def deliver(conn: Any, job: dict[str, Any], *, send: SendFn) -> str:
    """يُسلّم نيّةً واحدة ويُنهيها بـCAS على رمز الإجارة.

    يُعيد ``delivered`` · ``retry`` · ``failed`` · ``lease_lost``. النجاحُ وحدَه يُكمِل
    الصفّ ويحفظ إقرارَ المالك (``ack``) فيه؛ ``deduplicated`` في الإقرار يعني أنّ محاولةً
    سابقة وصلت وضاع ردُّها — لا أثرَ مكرَّراً في طابور المالك.
    """
    params = _jsonish(job.get("parameters")) or {}
    result = _jsonish(job.get("result")) or {}
    token = (result.get("lease") or {}).get("token") if isinstance(result, dict) else None
    attempts = int(result.get("attempts") or 0) if isinstance(result, dict) else 0
    if attempts >= MAX_ATTEMPTS:
        # R5: استعادةٌ بعد إجاراتٍ منتهية استنفدت المحاولات (العاملُ يموت أثناءها) ⇒ نهائيّة.
        return await _finish(
            conn,
            job,
            token,
            status="failed",
            attempts=attempts,
            error="attempts exhausted: lease expired mid-delivery (worker lost)",
        )
    request_id = params.get("request_id")
    if not request_id:
        return await _finish(
            conn,
            job,
            token,
            status="failed",
            attempts=attempts + 1,
            error="intent without request_id",
        )
    try:
        ack = await send(
            job["field_id"],
            tenant_id=job["tenant_id"],
            reason=params.get("reason") or "field.geometry.updated",
            request_id=request_id,
            metadata=params.get("metadata") or {},
        )
    except Exception as exc:  # noqa: BLE001 — كلُّ فشلٍ يُصنَّف: دائمٌ أو يُعاد
        status_code = getattr(exc, "status_code", None)
        attempts += 1
        permanent = status_code in PERMANENT_STATUSES or attempts >= MAX_ATTEMPTS
        message = f"{type(exc).__name__}: {getattr(exc, 'detail', None) or exc}"[:500]
        if permanent:
            return await _finish(
                conn, job, token, status="failed", attempts=attempts, error=message
            )
        return await _finish(
            conn,
            job,
            token,
            status="pending",
            attempts=attempts,
            error=message,
            retry_in=backoff_seconds(attempts),
        )
    return await _finish(conn, job, token, status="completed", attempts=attempts + 1, ack=ack)


async def _finish(
    conn: Any,
    job: dict[str, Any],
    token: str | None,
    *,
    status: str,
    attempts: int,
    error: str | None = None,
    retry_in: int | None = None,
    ack: dict[str, Any] | None = None,
) -> str:
    patch: dict[str, Any] = {"attempts": attempts}
    if error is not None:
        patch["last_error"] = error
    if ack is not None:
        patch["ack"] = ack
    outcome = {"completed": "delivered", "pending": "retry", "failed": "failed"}[status]
    touched = await conn.execute(
        """
        UPDATE processing_jobs
        SET status = $4::text,
            updated_at = clock_timestamp(),
            progress = CASE WHEN $4::text = 'completed' THEN 100 ELSE progress END,
            finished_at = CASE WHEN $4::text IN ('completed', 'failed') THEN clock_timestamp() ELSE NULL END,
            error_msg = $6,
            result = (COALESCE(result, '{}'::jsonb) - 'lease' - 'next_attempt_at') || $5::jsonb
                     || CASE WHEN $7::float8 IS NULL THEN '{}'::jsonb
                        ELSE jsonb_build_object(
                            'next_attempt_at',
                            (clock_timestamp() + make_interval(secs => $7))::text) END
        WHERE id = $1 AND job_type = $2 AND result->'lease'->>'token' = $3
          AND tenant_id = $8::uuid
        """,
        job["id"],
        RASTER_INVALIDATION_JOB_TYPE,
        token or "",
        status,
        json.dumps(patch, default=str),
        error,
        float(retry_in) if retry_in is not None else None,
        job["tenant_id"],
    )
    if _rows_touched(touched) == 0:
        return "lease_lost"
    return outcome


async def run_once(
    pool: Any, *, batch_size: int = 25, send: SendFn | None = None
) -> dict[str, int]:
    """دورةٌ واحدة: مطالبةٌ مُلتزَمة (TX-1) ثمّ تسليمٌ خارج أيّ معاملة ثمّ إنهاءٌ بـCAS (TX-2)."""
    if send is None:
        from api.raster_service_client import enqueue_raster_cache_invalidation

        send = enqueue_raster_cache_invalidation
    counts = {
        "claimed": 0,
        "reclaimed": 0,
        "delivered": 0,
        "retry": 0,
        "failed": 0,
        "lease_lost": 0,
    }
    async with pool.acquire() as conn:
        async with conn.transaction():
            jobs = await claim_due(conn, limit=batch_size)
        for job in jobs:
            counts["claimed"] += 1
            if (_jsonish(job.get("result")) or {}).get("reclaimed"):
                counts["reclaimed"] += 1
            outcome = await deliver(conn, job, send=send)
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def dispatch_interval_seconds() -> float:
    return float(os.getenv("RASTER_INVALIDATION_DISPATCH_SECONDS", "15"))


def _platform_jobs_pool() -> Any:
    """مسبحُ الوظائف (دورٌ يتجاوز عزلَ الصفوف) وإلّا مسبحُ التطبيق — يُقرأ عند كلّ تكّة لا عند التسجيل."""
    from api import main as platform_main

    return platform_main._JOBS_POOL or platform_main._DB_POOL


def register_dispatch_task(scheduler: Any, cluster_singleton: Any, *, pool_getter=None) -> None:
    """يُسجّل مهمّةَ التسليم في مُجدوِل المنصّة (نسخةٌ واحدة لكلّ تكّة)."""
    getter = pool_getter or _platform_jobs_pool

    async def _sweep() -> None:
        pool = getter()
        if pool is None:
            return
        counts = await run_once(pool)
        if counts["claimed"]:
            logger.info("raster invalidation dispatch: %s", counts)

    scheduler.register(
        TASK_NAME,
        dispatch_interval_seconds(),
        cluster_singleton(_sweep, task_name=TASK_NAME, pool_getter=getter),
    )


# Track durable raster admission alongside the geometry revision that scheduled it.
CDSE_RECOVERY_FLAG = "FIELD_IMAGERY_RECOVERY_ENABLED"
CDSE_JOB_TYPE = "field_cdse_admission_v1"
CDSE_ADMISSION_ATTEMPTS = 6


async def record_cdse_admission(conn, tenant_id, field_id, revision, geometry):
    from api import onboarding

    if tenant_id not in onboarding.rollout(CDSE_RECOVERY_FLAG):
        return

    await onboarding._require_bootstrap_tenant(conn, tenant_id)
    # The revision is generated once by the history INSERT in the same transaction.
    await conn.execute(
        """INSERT INTO processing_jobs (tenant_id,field_id,job_type,status,parameters,result)
           VALUES ($1::uuid,$2,$3,'pending',$4::jsonb,'{"attempts":0}'::jsonb)""",
        tenant_id,
        field_id,
        CDSE_JOB_TYPE,
        json.dumps(
            {
                "revision": revision,
                "geometry_digest": onboarding.bootstrap_geometry_digest(geometry),
            }
        ),
    )


async def recover_cdse_admission(tenant_id, *, field_id=None, revision=None):
    from api import onboarding

    if tenant_id not in onboarding.rollout(CDSE_RECOVERY_FLAG):
        return
    token = str(uuid.uuid4())
    async with onboarding.scoped_connection(tenant_id) as conn:
        row = await conn.fetchrow(
            """WITH due AS (
                SELECT id FROM processing_jobs WHERE tenant_id=$1::uuid AND job_type=$2
                  AND status IN ('pending','running')
                  AND ($4::text IS NULL OR field_id=$4)
                  AND ($5::bigint IS NULL OR (parameters->>'revision')::bigint=$5)
                  AND COALESCE((result->>'due')::timestamptz, created_at)<=clock_timestamp()
                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE processing_jobs j SET status='running',updated_at=clock_timestamp(),
              result=j.result || jsonb_build_object('token',$3::text,
                'attempts',(j.result->>'attempts')::int+1,'due',clock_timestamp()+interval '2 minutes')
            FROM due WHERE j.id=due.id
            RETURNING j.id,j.field_id,j.job_id::text AS key,j.parameters,
                      (j.result->>'attempts')::int AS attempts""",
            tenant_id,
            CDSE_JOB_TYPE,
            token,
            field_id,
            revision,
        )
        if not row:
            return
        current = await onboarding.boundary(conn, tenant_id, row["field_id"])
    params = row["parameters"]
    if isinstance(params, str):
        params = json.loads(params)
    attempts = row["attempts"]
    job_id = None
    if not current or any(current[key] != params[key] for key in ("revision", "geometry_digest")):
        status, reason = "cancelled", "geometry_superseded"
    elif attempts > CDSE_ADMISSION_ATTEMPTS:
        status, reason = "failed", "admission_attempts_exhausted"
    else:
        from api.gis_geometry_guard import guard_field_geometry
        from api.imagery_automation import imagery_automation

        try:
            geometry = guard_field_geometry(current["geometry"])
            result = await imagery_automation.trigger_field_imagery_processing(
                field_id=row["field_id"],
                tenant_id=tenant_id,
                geometry=geometry.geometry,
                bbox=geometry.bbox,
                reason="field.admission",
                geometry_revision=current["revision"],
                admission_key=row["key"],
            )
        except Exception:
            result = {"status": "admission_unavailable"}
        reason = result.get("status", "admission_unconfirmed")
        if result.get("queued") is True and result.get("durable") is True and result.get("job_id"):
            status, reason, job_id = "completed", "durable_admission", result["job_id"]
        elif result.get("permanent_refusal") or attempts >= CDSE_ADMISSION_ATTEMPTS:
            status = "failed"
        else:
            status = "pending"
        if reason == "queued" and job_id is None:
            reason = "admission_unconfirmed"
    async with onboarding.scoped_connection(tenant_id) as conn:
        saved = await conn.fetchval(
            """UPDATE processing_jobs SET status=$5::text, updated_at=clock_timestamp(),
                finished_at=CASE WHEN $5='pending' THEN NULL ELSE clock_timestamp() END,
                result=(result-'token') || jsonb_build_object('reason',$6::text,'raster_job_id',$7::text,
                    'due',clock_timestamp()+make_interval(secs=>$8::float8))
             WHERE tenant_id=$1::uuid AND id=$2 AND job_type=$3 AND status='running'
               AND result->>'token'=$4 AND (result->>'due')::timestamptz>clock_timestamp()
             RETURNING id""",
            tenant_id,
            row["id"],
            CDSE_JOB_TYPE,
            token,
            status,
            reason,
            job_id,
            float(min(1800, 60 * 2 ** min(5, attempts - 1))),
        )
    if saved is None:
        raise RuntimeError("admission_lease_lost")
    if status != "completed":
        logger.warning("Field CDSE admission %s: %s (%d attempts)", status, reason, attempts)


def decode_gis_row(row):
    data = dict(row)
    for key in ("geometry", "undo_stack", "redo_stack", "viewport", "enabled_layers"):
        if key in data and isinstance(data[key], str):
            data[key] = json.loads(data[key])
    return data


async def export_field(conn, user, field, workspace_field):
    """Preserve legacy single-field exports without allowing a farm opt-out bypass."""
    from fastapi import HTTPException

    from api.farm_scope import (
        gis_allowed,
        match_workspace_field,
        require_gis_link,
        require_server_farm_scope,
    )

    match_workspace_field(workspace_field, field)
    if not field.strip():
        raise HTTPException(422, "field_id required for export")
    await require_server_farm_scope(conn, user)
    row = await conn.fetchrow(
        """SELECT field_id, farm_id, name, crop, area_ha, ST_AsGeoJSON(geom)::json AS geometry
             FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE""",
        str(user.tenant_id),
        field,
    )
    if row is None:
        raise HTTPException(404, "field unavailable")
    if row["farm_id"] is None:
        # A legacy field has no farm whose grant or opt-in could authorize the
        # workspace. Only a tenant-wide owner may use the original direct API.
        if (
            workspace_field is not None
            or not user.farm_access_all
            or not gis_allowed(user, None, "gis_export")
        ):
            raise HTTPException(404, "field unavailable")
    else:
        await require_gis_link(conn, user, field, "gis_export")
    data = decode_gis_row(row)
    data.pop("farm_id")
    return data


def download_geometry(payload):
    from fastapi.responses import Response

    from shared.gis.cloud_native_runtime import export_records_to_geoparquet

    with TemporaryDirectory(prefix="sahool-field-") as directory:
        result = export_records_to_geoparquet(payload, Path(directory) / "field.geoparquet")
        fallback = result["fallback"]
        suffix = "jsonl" if fallback else "geoparquet"
        return Response(
            Path(result["path"]).read_bytes(),
            media_type="application/x-ndjson" if fallback else "application/vnd.apache.parquet",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": f'attachment; filename="field.{suffix}"',
            },
        )


def visible_rasters_sql() -> str:
    """Share the visibility predicate between the catalogue and single-asset reads."""
    from api.farm_scope import ON_VISIBLE_RASTER

    return f"""SELECT id, tenant_id, field_id, scene_id, product_date, index_type, cog_url,
                     cloud_pct, quality_score, resolution_m, bbox, bands, metadata
                FROM raster_registry
               WHERE {ON_VISIBLE_RASTER}"""


def scene_preview(result):
    # A ranking needs identifiers and scores, never the asset URL or private provider metadata.
    for scene in result["ranked"]:
        scene["record"] = {
            key: scene["record"][key]
            for key in ("id", "tenant_id", "field_id", "index_type", "product_date")
        }
    return result


async def raster_records(conn, *, field_id: str | None, index_type: str | None, limit: int):
    from shared.gis.cloud_native_runtime import record_from_db_row

    rows = await conn.fetch(
        f"""
        {visible_rasters_sql()}
           AND ($1::text IS NULL OR field_id = $1)
           AND ($2::text IS NULL OR index_type = $2)
         ORDER BY product_date DESC, quality_score DESC NULLS LAST
         LIMIT $3
        """,
        field_id,
        index_type,
        limit,
    )
    return [record_from_db_row(r) for r in rows]
