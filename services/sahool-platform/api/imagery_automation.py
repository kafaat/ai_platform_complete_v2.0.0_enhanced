"""
api/imagery_automation.py — أتمتة سحب الصور الجوّية وحساب المؤشّرات

الفجوة التي يسدّها:
  raster-service يوفّر بحث الصور (/v1/imagery/search) وحساب المؤشّرات
  (/process → NDVI/EVI/...). لكن لا شيء **يفحص دوريّاً** عن صور Sentinel
  جديدة لحقول المستخدم، ثمّ **يُطلق** حساب المؤشّرات تلقائيّاً عند توفّرها.
  دورة Sentinel-2 ~5 أيّام، فالفحص اليدوي يفوّت صوراً.

ما يفعله:
  ✓ يسجّل حقولاً (bbox + إحداثيّات) للمتابعة الدوريّة
  ✓ كلّ دورة: يبحث عن صور جديدة عبر raster-service (STAC)
  ✓ يتتبّع آخر صورة معروفة لكلّ حقل (لا يعيد معالجة القديم)
  ✓ عند صورة جديدة: يسجّلها ويطلب حساب المؤشّرات (NDVI أولويّة)
  ✓ معزول: فشل حقل لا يوقف البقيّة
  ✗ لا يعالج بكسلات هنا (raster-service يفعل) — هذا منسّق (orchestrator)
  ✗ لا يخترع حقولاً — يتابع فقط المسجّلة صراحةً

مبدأ الصدق: لو لا حقول مسجّلة → لا يضرب raster-service. ولو raster-service
غير متاح → يسجّل فشلاً واضحاً، لا يدّعي نجاحاً.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta

from api.evidence_policy import DEFAULT_MAX_NDVI_AGE_DAYS
from api.gis_geometry_guard import guard_field_geometry
from api.raster_service_client import (
    approved_field_mean,
    get_best_imagery_scene,
    get_indicator_grid,
    get_job_result,
    get_job_status,
    newest_approved_ndvi,
    process_field_cdse,
    process_field_from_stac,
    process_indicator_batch,
    raster_service_url,
    search_imagery_scenes,
)
from shared.owner_calls import owner_db

logger = logging.getLogger("sahool.imagery_automation")

# حالات المهمّة **النهائيّة** في raster-service (`raster_api_models.JobStatus`): بعدها لا
# يتغيّر شيء، فالانتظار بعدها انتظار بلا نهاية. `processed_unpublished` نهائيّة أيضاً —
# نجاح معالجة بلا إدامة — وإغفالها كان سيُنتِج انتظاراً حتّى نفاد المهلة في كلّ دورة
# تعمل بوضع الإدامة «أفضل-جهد».
_BATCH_TERMINAL_STATUSES = frozenset({"completed", "processed_unpublished", "failed", "cancelled"})

# احتواء مسار Element84→VRT (raster-service ``radiometry_containment``): المسار لا يملك تحويلاً
# إشعاعيّاً محسوماً (المقياس · محاذاة 10/20م · NoData)، فلا يُطلَب ``process-from-stac`` ما دام
# محجوباً — لا تحويل صامت إلى CDSE ولا ارتداد إلى المسار المحجوب. يُرفَع مع عقد التطبيع
# (قرارٌ صريح بسطرٍ واحد، يُثبته ``test_element84_vrt_containment``).
ELEMENT84_VRT_CONTAINED = True


def _batch_wait_budget_s() -> float:
    """أقصى انتظار لاكتمال دفعة واحدة (ثوانٍ). صفر أو أقلّ ⇒ لا انتظار (سلوك ما قبل الإصلاح)."""
    try:
        return float(os.getenv("IMAGERY_BATCH_WAIT_BUDGET_S", "120"))
    except ValueError:
        return 120.0


def _batch_poll_interval_s() -> float:
    """الفاصل بين استطلاعين. يُقيَّد بحدّ أدنى كي لا يتحوّل الاستطلاع إلى حلقة مشغولة."""
    try:
        return max(0.05, float(os.getenv("IMAGERY_BATCH_POLL_INTERVAL_S", "2")))
    except ValueError:
        return 2.0


def _scene_max_attempts() -> int:
    """أقصى محاولات معالجة لمشهد واحد قبل تعليمه «معالَجاً» رغم الفشل (G13).

    ٣ افتراضاً: الكنس يوميّ، فثلاث محاولات = ثلاثة أيّام — أقلّ من دورة Sentinel-2
    (~٥ أيّام)، فلا يحجب مشهدٌ معطوب دائماً المشهدَ التالي ولا يُعاد بلا نهاية.
    """
    try:
        return max(1, int(os.getenv("IMAGERY_SCENE_MAX_ATTEMPTS", "3")))
    except ValueError:
        return 3


def _scan_concurrency() -> int:
    """عدد الحقول المفحوصة معاً في كنسة واحدة (IMAGERY-SCAN-SERIAL-WAIT-01).

    ٨ افتراضاً — نفس سقف ``GAP-B1-ALLFIELDS-SEQ``: يكفي لإخفاء زمن الانتظار ولا يُغرِق
    raster-service. الحدّ الأدنى ١ (تسلسليّ) لأنّ صفراً أو سالباً يعني ``Semaphore``
    لا يُفتَح أبداً — تعليقاً تامّاً لا «بلا حدّ».
    """
    try:
        return max(1, int(os.getenv("IMAGERY_SCAN_CONCURRENCY", "8")))
    except ValueError:
        return 8


# مؤشّرات تُحسب تلقائيّاً عند صورة جديدة (دفعةً من نفس المشهد):
#   NDVI صحّة نباتيّة · NDRE نيتروجين (red-edge) · NDSI ملوحة (حرج لليمن الجافّ)
#   NDMI رطوبة المحتوى · MSI إجهاد مائيّ — (D2b) يغذّيان تأكيد الإجهاد الطيفيّ.
DEFAULT_INDICATORS = ["ndvi", "ndre", "ndsi", "ndmi", "msi"]


class ImageryTrackingConflict(Exception):
    """The field or its saved tracking state advanced during processing."""


_TRACKING_FIELDS = """
    f.field_id, f.tenant_id, f.geometry, f.geometry_version,
    i.geometry_version AS tracked_geometry_version, i.tracking_revision,
    i.bbox_west, i.bbox_south, i.bbox_east, i.bbox_north,
    i.last_image_id, i.last_image_date, i.last_indicator_job,
    i.new_images_found, i.check_errors
"""


@dataclass
class TrackedField:
    field_id: str
    bbox: list[float]  # [west, south, east, north]
    tenant_id: str | None = None  # لتمرير الهويّة لـraster /process
    last_image_id: str | None = None
    last_image_date: str | None = None
    last_checked_at: str | None = None
    last_indicator_job: str | None = None
    last_ndvi_mean: float | None = None  # Stage D: آخر متوسّط NDVI محسوب (Sentinel)
    last_ndvi_date: str | None = None  # تاريخ صورة آخر NDVI ("YYYY-MM-DD")
    last_ndmi_mean: float | None = None  # D2b: آخر متوسّط NDMI (رطوبة المحتوى)
    last_ndmi_date: str | None = None  # تاريخ صورة آخر NDMI
    last_msi_mean: float | None = None  # D2b: آخر متوسّط MSI (إجهاد مائيّ)
    last_msi_date: str | None = None  # تاريخ صورة آخر MSI
    new_images_found: int = 0
    check_errors: int = 0
    # G13: محاولات المشهد المعلَّق (لم تُحفَظ مؤشّراته بعد). بالذاكرة فقط — لا عمود
    # له في الجدول، فإعادة التشغيل تُصفّره (محاولات أكثر لا فقدان بيانات).
    pending_scene_id: str | None = None
    pending_scene_attempts: int = 0
    pending_scene_state: tuple[TrackedField, str | None] | None = None
    geometry_version: int | None = None
    tracking_revision: int | None = None
    needs_reconciliation: bool = False
    # What the field's stored means were before this scene's own were asked for.
    means_before: dict | None = None

    def to_dict(self) -> dict:
        return {
            "field_id": self.field_id,
            "bbox": self.bbox,
            "last_image_id": self.last_image_id,
            "last_image_date": self.last_image_date,
            "last_checked_at": self.last_checked_at,
            "last_indicator_job": self.last_indicator_job,
            "new_images_found": self.new_images_found,
            "check_errors": self.check_errors,
        }


def _parse_capture_time(value: date | datetime | str | None) -> datetime | None:
    """يحلّل وقت التقاط STAC (``last_image_date``) إلى datetime واعٍ بالمنطقة الزمنيّة.

    يقبل ISO8601 كامل (``2026-07-25T10:30:00Z``) أو تاريخاً وحده (``2026-07-25``).
    يُعيد ``None`` إن غاب أو تعذّر التحليل (فيُفحَص الحقل بدل تخطّيه — لا نُسكِت خطأ
    التحليل بتخطٍّ صامت). التاريخ الخام يُثبَّت على منتصف الليل UTC، والقيمة بلا منطقة
    زمنيّة تُعامَل UTC كي تبقى المقارنة مع ``datetime.now(UTC)`` سليمة (لا date↔datetime).
    """
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


async def read_ndvi_projection_state(conn, tenant_id: str, field_id: str):
    """Read the scoped projection under the existing transaction's field lock."""
    return await owner_db(conn).fetchrow(
        """
SELECT i.last_ndvi_date, i.last_ndvi_mean, i.last_image_date, i.last_image_id,
 i.last_ndmi_date, i.last_ndmi_mean, i.last_msi_date, i.last_msi_mean,
 (SELECT MAX(h.revision) FROM public.field_geometry_history h
  WHERE h.tenant_id = f.tenant_id AND h.field_id = f.field_id) AS revision
FROM public.fields f
JOIN public.imagery_automation_fields i
 ON i.field_id = f.field_id AND i.tenant_id = f.tenant_id
WHERE f.tenant_id = $1::uuid AND f.field_id = $2 AND f.geometry IS NOT NULL
FOR SHARE OF f
""",
        tenant_id,
        field_id,
    )


def _coerce_pg_date(value: date | datetime | str | None) -> date | None:
    """Convert ISO date/timestamp strings or date objects to ``datetime.date`` for asyncpg."""
    captured = _parse_capture_time(value)
    return captured.date() if captured is not None else None


_WRITE_VEGETATION = (
    "SELECT public.write_imagery_automation_fields_vegetation($1::text, $2::float8, $3::date)"
)
# Requests in a row that raster did not answer before the pass stops asking: each may take the
# whole time limit. The fields are asked in another order every pass, so the same slow ones do not
# keep the others out.
_MAX_UNREACHED = 5
# The hourly question about the stored NDVI, and the field states computed again after it: neither
# starts another field after this long, and so many states at once.
_RECHECK_BUDGET_S = 120.0
_RECOMPUTED_AT_ONCE = 500
# A kept state names the NDVI it was computed from. One written before it did is compared by its
# NDVI age. A withdrawn value comes first: that state may call a field ready.
_OUTDATED_STATES = """
SELECT s.field_id, s.tenant_id FROM field_state s
JOIN imagery_automation_fields i ON i.field_id = s.field_id AND i.tenant_id = s.tenant_id
WHERE (s.inputs->>'ndvi_mean')::float8 IS DISTINCT FROM i.last_ndvi_mean
   OR s.inputs->>'ndvi_date' IS DISTINCT FROM to_char(i.last_ndvi_date, 'YYYY-MM-DD')
   OR (i.last_ndvi_mean IS NULL AND s.ndvi_age_days IS NOT NULL)
ORDER BY i.last_ndvi_mean IS NOT NULL, random() LIMIT $1
"""


def _stored_since(before, row, index: str) -> bool:
    """Was the index stored, or withdrawn, after ``before`` was read? A day does not order two
    computations of that day, so an answer asked for earlier does not replace what is there."""
    if row[f"last_{index}_date"] != before[f"last_{index}_date"]:
        return True
    had, now = before[f"last_{index}_mean"], row[f"last_{index}_mean"]
    return had != now and not (had != had and now != now)  # a stored NaN equals itself


async def _lock_means(conn, tf: TrackedField) -> None:
    """Two workers: the later one reads what the earlier one stored."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"imagery-means:{tf.tenant_id}:{tf.field_id}",
    )


class ImageryAutomation:
    """يتابع حقولاً، يكتشف صوراً جديدة، يُطلق حساب المؤشّرات.

    التخزين: بالذاكرة افتراضيّاً، مع استمرار اختياري للقاعدة (set_pool +
    load_from_db) — لو توفّر pool. بلا pool يعمل بالذاكرة (صدق).
    """

    def __init__(self) -> None:
        self._fields: dict[str, TrackedField] = {}
        self._pool = None
        # عدّادات انتظار الدفعة — الانتظار الذي لا يُقاس يعود صمتاً بشكل آخر
        # (SPECTRAL-COLLECTOR-ASYNC-RACE-01). ثلاث حالات مفصولة عمداً:
        #   terminal  = بلغت الدفعة حالة نهائيّة فقُرِئت النتيجة (المسار المقصود)
        #   timed_out = المهمّة معروفة ولم تكتمل ضمن الميزانيّة (بطء/تشبّع)
        #   unknown   = raster-service لا يعرف المهمّة أصلاً (404) — عطل مختلف تماماً،
        #               غالباً حالة مهامّ بالذاكرة موزَّعة على أكثر من نسخة.
        self._batch_waits_terminal = 0
        self._batch_waits_timed_out = 0
        self._batch_waits_unknown = 0
        #   disabled  = الانتظار مُعطَّل بالميزانيّة (IMAGERY_BATCH_WAIT_BUDGET_S=0)
        self._batch_waits_disabled = 0
        self._persist_failures = 0
        self._last_persist_error: str | None = None

    def set_pool(self, pool) -> None:
        """يربط pool القاعدة لتمكين الاستمرار الدائم."""
        self._pool = pool

    @asynccontextmanager
    async def _tenant_write_transaction(self, conn, tenant_id: str | None):
        """Keep the local tenant context and the owner write in the same transaction."""
        async with conn.transaction():
            if tenant_id:
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true), "
                    "set_config('app.tenant_id', $1, true)",
                    str(tenant_id),
                )
            yield

    def _tracking_from_row(self, row) -> TrackedField:
        version = row["geometry_version"]
        current = row["tracked_geometry_version"] == version
        bbox = [row["bbox_west"], row["bbox_south"], row["bbox_east"], row["bbox_north"]]
        if not current:
            geometry = row["geometry"]
            if isinstance(geometry, str):
                geometry = json.loads(geometry)
            if not isinstance(geometry, dict):
                raise ValueError("imagery requires owner geometry")
            bbox = self._bbox_from_guard_bbox(guard_field_geometry(geometry).bbox)
        return TrackedField(
            field_id=row["field_id"],
            bbox=bbox,
            tenant_id=str(row["tenant_id"]),
            geometry_version=version,
            tracking_revision=row["tracking_revision"],
            needs_reconciliation=not current,
            last_image_id=row["last_image_id"] if current else None,
            last_image_date=row["last_image_date"] if current else None,
            last_indicator_job=row["last_indicator_job"] if current else None,
            new_images_found=row["new_images_found"] or 0,
            check_errors=row["check_errors"] or 0,
        )

    async def load_from_db(self, *, only_new: bool = False) -> int | None:
        """Refresh tracked fields from the owner geometry and database snapshot."""
        if self._pool is None:
            return 0
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    f"SELECT {_TRACKING_FIELDS} FROM imagery_automation_fields i "
                    "JOIN fields f ON f.field_id = i.field_id AND f.tenant_id = i.tenant_id"
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("فشل تحميل أتمتة الصور من القاعدة: %s", e)
            return None

        loaded = 0
        tracked = set()
        for row in rows:
            field_id = row["field_id"]
            try:
                fresh = self._tracking_from_row(row)
            except (TypeError, ValueError):
                logger.warning("Invalid owner geometry for imagery field=%s", field_id)
                continue
            tracked.add(field_id)
            current = self._fields.get(field_id)
            if (
                only_new
                and current is not None
                and (
                    current.tenant_id,
                    current.bbox,
                    current.geometry_version,
                    current.tracking_revision,
                )
                == (fresh.tenant_id, fresh.bbox, fresh.geometry_version, fresh.tracking_revision)
            ):
                continue
            self._fields[field_id] = fresh
            loaded += 1
        for field_id in self._fields.keys() - tracked:
            self._fields.pop(field_id)
        return loaded

    async def _read_tracking(self, field_id: str, tenant_id: str):
        async with self._pool.acquire() as conn:
            async with self._tenant_write_transaction(conn, tenant_id):
                return await conn.fetchrow(
                    f"SELECT {_TRACKING_FIELDS}, "
                    "(SELECT max(h.revision) FROM field_geometry_history h "
                    "WHERE h.field_id = f.field_id AND h.tenant_id = f.tenant_id) AS geometry_revision "
                    "FROM fields f LEFT JOIN imagery_automation_fields i "
                    "ON i.field_id = f.field_id AND i.tenant_id = f.tenant_id "
                    "WHERE f.field_id = $1 AND f.tenant_id = $2::uuid",
                    field_id,
                    tenant_id,
                )

    _IMAGERY_CALLER_ROLE = "sahool_r27_call_platform"

    async def _execute_as_imagery_caller(self, conn, query: str, *args) -> None:
        """Switch locally to ``sahool_r27_call_platform`` for a v307 SECURITY DEFINER call
        and restore the prior ``current_user`` immediately on success."""
        previous_role: str | None = None
        if hasattr(conn, "fetchval"):
            previous_role = await conn.fetchval("SELECT current_user")
        switched = False
        if previous_role and previous_role != self._IMAGERY_CALLER_ROLE:
            await conn.execute(f"SET LOCAL ROLE {self._IMAGERY_CALLER_ROLE}")
            switched = True
        await conn.execute(query, *args)
        if switched and previous_role:
            quoted = previous_role.replace('"', '""')
            await conn.execute(f'SET LOCAL ROLE "{quoted}"')

    async def register_on_connection(
        self, conn, *, field_id: str, tenant_id: str, bbox: list[float]
    ) -> None:
        """Commit the initial tracking intent with the field; no provider I/O.

        The caller owns the tenant transaction. A failure must roll it back,
        otherwise an acknowledged field could again lose its processing intent.
        Switches locally to ``sahool_r27_call_platform`` for the duration of the
        SECURITY DEFINER owner-write call and restores the prior role immediately
        on success (if the call raises, the aborted transaction/savepoint rolls
        back the local role automatically without masking the original error).
        """
        if not tenant_id or len(bbox) != 4:
            raise ValueError("tenant and four bounds are required")
        await self._execute_as_imagery_caller(
            conn,
            "SELECT public.write_imagery_automation_fields_track("
            "$1::varchar, $2::uuid, $3::float8, $4::float8, $5::float8, $6::float8)",
            field_id,
            tenant_id,
            *bbox,
        )

    async def _still_current_means(self, conn, tf: TrackedField) -> TrackedField:
        """``tf`` without the means that another worker stored or withdrew while its scene was
        being computed, or that are of an older image than the stored one."""
        before = tf.means_before
        if before is None:
            return tf
        await _lock_means(conn, tf)
        row = await read_ndvi_projection_state(conn, tf.tenant_id, tf.field_id)
        kept = replace(tf)
        for index in ("ndvi", "ndmi", "msi"):
            day, had = _coerce_pg_date(getattr(tf, f"last_{index}_date")), None
            if row is not None and row["revision"] == before["revision"]:
                had = row[f"last_{index}_date"]
                if not _stored_since(before, row, index) and (
                    had is None or (day is not None and day >= had)
                ):
                    continue
            setattr(kept, f"last_{index}_mean", None)
            setattr(kept, f"last_{index}_date", None)
        return kept

    async def _persist_field(self, tf: TrackedField) -> bool:
        if self._pool is None:
            return True
        try:
            async with self._pool.acquire() as conn:
                async with self._tenant_write_transaction(conn, tf.tenant_id):
                    means = await self._still_current_means(conn, tf)
                    saved = await conn.fetchval(
                        "SELECT public.write_imagery_tracking_snapshot("
                        "$1::varchar,$2::text::uuid,$3::bigint,$4::bigint,$5::float8[],"
                        "$6::varchar,$7::date,$8::varchar,$9::int4,$10::int4)",
                        tf.field_id,
                        tf.tenant_id,
                        tf.geometry_version,
                        tf.tracking_revision,
                        [float(value) for value in tf.bbox],
                        tf.last_image_id,
                        _coerce_pg_date(tf.last_image_date),
                        tf.last_indicator_job,
                        int(tf.new_images_found),
                        int(tf.check_errors),
                    )
                    if saved is not None:
                        await self._write_indicators(conn, means)
        except Exception as e:  # noqa: BLE001
            self._persist_failures += 1
            self._last_persist_error = f"refresh:{tf.field_id}:{e}"
            logger.warning("فشل حفظ حقل الصور %s: %s", tf.field_id, e)
            return False
        if saved is None:
            raise ImageryTrackingConflict(tf.field_id)
        tf.tracking_revision = saved
        tf.needs_reconciliation = False
        return True

    def register_field(
        self, field_id: str, bbox: list[float], tenant_id: str | None = None
    ) -> None:
        """يسجّل حقلاً للمتابعة (بالذاكرة فوراً). bbox = [west,south,east,north]."""
        if len(bbox) != 4:
            raise ValueError("bbox يجب أن يكون [west, south, east, north]")
        current = self._fields.get(field_id)
        effective_tenant = tenant_id or (current.tenant_id if current else None)
        if current is None or current.bbox != bbox or current.tenant_id != effective_tenant:
            # A changed registration cannot reuse markers or unsaved scene state from the old scope.
            self._fields[field_id] = TrackedField(
                field_id=field_id, bbox=list(bbox), tenant_id=effective_tenant
            )

    async def register_field_persistent(
        self, field_id: str, bbox: list[float], tenant_id: str | None = None
    ) -> None:
        """يسجّل + يحفظ في القاعدة (لو توفّر pool)."""
        if self._pool is None:
            self.register_field(field_id, bbox, tenant_id)
            return
        row = await self._read_tracking(field_id, tenant_id)
        if row is None:
            raise ImageryTrackingConflict(field_id)
        tf = self._tracking_from_row(row)
        if bbox != tf.bbox:
            raise ImageryTrackingConflict(field_id)
        if await self._persist_field(tf) is False:
            raise RuntimeError("imagery_tracking_not_persisted")
        self._fields[field_id] = tf

    def unregister_field(self, field_id: str) -> bool:
        return self._fields.pop(field_id, None) is not None

    def tracked_count(self) -> int:
        return len(self._fields)

    def tenant_status(self, tenant_id: str) -> dict:
        """عرض المستأجِر: حقولُه وحدها — لا معرّفات ولا هندسة حقول غيره (R-H1).

        ``status()`` يعرض المتعقِّب المشترك كلّه (كلّ المستأجرين) فيبقى عرضَ مدير
        المنصّة وحده. الحقلُ بلا ``tenant_id`` (تسجيلٌ قديم/مجهول) لا يُنسَب لأحد،
        فلا يظهر لأيّ مستأجِر (fail closed). لا تفاصيل تشغيليّة داخليّة هنا.
        """
        wanted = str(tenant_id)
        own = [f for f in self._fields.values() if f.tenant_id and str(f.tenant_id) == wanted]
        return {
            "scope": "tenant",
            "tracked_fields": len(own),
            "auto_indicators": DEFAULT_INDICATORS,
            "default_provider": "cdse",
            "fallback_provider": "element84",
            "fields": [f.to_dict() for f in own],
        }

    def status(self) -> dict:
        """عرض المنصّة الكامل (عابر للمستأجرين) — لا يُعاد إلّا لـ``PLATFORM_MANAGE``."""
        return {
            "scope": "platform",
            "tracked_fields": len(self._fields),
            "raster_service_url": raster_service_url(),
            "auto_indicators": DEFAULT_INDICATORS,
            # المزوّد الافتراضيّ CDSE (إن هُيّئ في raster-service) مع fallback إلى Element84.
            "default_provider": "cdse",
            "fallback_provider": "element84",
            # قابليّة قراءة السباق المُصلَح: بلا هذه الأرقام يعود «لم تُكتَب القيم» غير
            # مرئيّ من الخارج تماماً كما كان قبل الإصلاح.
            "batch_waits": {
                "terminal": self._batch_waits_terminal,
                "timed_out": self._batch_waits_timed_out,
                "unknown": self._batch_waits_unknown,
                "disabled": self._batch_waits_disabled,
                "budget_s": _batch_wait_budget_s(),
                "poll_interval_s": _batch_poll_interval_s(),
            },
            "scan_concurrency": _scan_concurrency(),
            "persist_failures": self._persist_failures,
            "last_persist_error": self._last_persist_error,
            "fields": [f.to_dict() for f in self._fields.values()],
        }

    @staticmethod
    def _bbox_from_guard_bbox(bbox: dict) -> list[float]:
        """Convert SAHOOL guard bbox dict to STAC bbox [west,south,east,north]."""
        return [
            float(bbox["min_lng"]),
            float(bbox["min_lat"]),
            float(bbox["max_lng"]),
            float(bbox["max_lat"]),
        ]

    @staticmethod
    def _scene_id(scene: dict) -> str | None:
        return scene.get("item_id") or scene.get("id") or scene.get("image_id")

    @staticmethod
    def _band_hrefs_from_scene(scene: dict) -> dict[str, str]:
        """Normalize raster-service /v1/imagery/best STAC asset names to process-from-stac names.

        Element84 returns `bands_urls` with Sentinel-2 asset keys such as rededge1,
        swir16 and swir22. raster-service/stac_vrt expects canonical names:
        red/nir/green/blue/swir1/swir2/rededge/scl. We only pass existing links;
        missing bands make the raster service fail honestly instead of inventing data.
        """
        bands = scene.get("bands_urls") or scene.get("band_urls") or scene.get("assets") or {}

        def pick(*keys: str) -> str | None:
            for k in keys:
                v = bands.get(k)
                if isinstance(v, dict):
                    v = v.get("href")
                if v:
                    return str(v)
            return None

        out = {
            "red": pick("red", "B04"),
            "nir": pick("nir", "nir08", "B08", "B8A"),
            "green": pick("green", "B03"),
            "blue": pick("blue", "B02"),
            "rededge": pick("rededge", "rededge1", "rededge2", "rededge3", "B05", "B06", "B07"),
            "swir1": pick("swir1", "swir16", "B11"),
            "swir2": pick("swir2", "swir22", "B12"),
            "scl": pick("scl", "SCL"),
        }
        return {k: v for k, v in out.items() if v}

    async def _try_cdse(
        self,
        *,
        field_id: str,
        tenant_id: str,
        bbox: list[float],
        geometry: dict | None,
        inds: list[str],
        lookback_days: int,
        max_cloud_pct: float,
        reason: str,
        tf,
        date_from: str | None = None,
        date_to: str | None = None,
        geometry_revision: int | None = None,
        admission_key: str | None = None,
    ) -> dict | None:
        """Try CDSE (the default, stronger provider) first.

        * queued ⇒ the queued result dict;
        * CDSE not configured / gate off (``available:false``) ⇒ ``None`` — no CDSE path here;
        * transport or processing error, or available-but-not-queued ⇒ a ``provider_failed``
          dict. A provider failure is reported as such: it is **not** an empty search and does
          **not** fall back to the Element84 path (contained — ``ELEMENT84_VRT_CONTAINED``).
        Never fabricates data.
        """
        try:
            body = (
                await process_field_cdse(
                    field_id,
                    tenant_id=tenant_id,
                    payload={
                        "tenant_id": tenant_id,
                        **({"admission_key": admission_key} if admission_key else {}),
                        "indicators": inds,
                        "bbox": bbox,
                        "geometry": geometry,
                        "lookback_days": lookback_days,
                        "max_cloud_pct": max_cloud_pct,
                        "geometry_revision": geometry_revision,  # v143: نَسَب هندسة الحقل
                        **(
                            {"date_from": date_from, "date_to": date_to or date_from}
                            if date_from or date_to
                            else {}
                        ),
                    },
                )
                or {}
            )
        except Exception as e:  # noqa: BLE001 — CDSE متعذّر ⇒ فشل مزوّد صريح، لا ارتداد
            failed = self._cdse_provider_failed(field_id, reason, type(e).__name__)
            if admission_key and getattr(e, "status_code", None) in (400, 401, 403, 404, 409, 422):
                failed["permanent_refusal"] = True
            return failed
        # CDSE غير مُهيّأ / البوّابة غير مُفعّلة ⇒ لا مسار CDSE (يقرّر المُستدعي، لا ارتداد صامت).
        if not body.get("available"):
            return None
        if not body.get("queued"):
            return self._cdse_provider_failed(field_id, reason, "cdse_not_queued")
        snapshot = replace(
            tf, new_images_found=tf.new_images_found + 1, last_indicator_job=body.get("job_id")
        )
        error = await self._commit_manual_snapshot(tf, snapshot)
        if error:
            return self._tracking_failure(field_id, error, job_id=snapshot.last_indicator_job)
        return {
            "status": "queued",
            **({"durable": body.get("durable") is True} if admission_key else {}),
            "queued": True,
            "provider": "cdse",
            "field_id": field_id,
            "reason": reason,
            "job_id": body.get("job_id"),
            "indicators": body.get("indicators", inds),
            "real_data": False,
            "note_ar": (
                "أُطلقت معالجة CDSE (Sentinel-2 الافتراضيّ الأقوى). real_data=true فقط بعد "
                "اكتمال COG وقراءته. تعذّر CDSE يُبلَّغ فشلَ مزوّد — لا ارتداد إلى Element84."
            ),
        }

    async def _commit_manual_snapshot(
        self, tracked: TrackedField, snapshot: TrackedField
    ) -> str | None:
        if self._fields.get(tracked.field_id) is not tracked:
            return "imagery_tracking_conflict"
        try:
            if await self._persist_field(snapshot) is False:
                if self._fields.get(tracked.field_id) is tracked:
                    tracked.pending_scene_state = (snapshot, None)
                return "imagery_tracking_unavailable"
        except ImageryTrackingConflict:
            if self._fields.get(tracked.field_id) is tracked:
                self._fields.pop(tracked.field_id)
            return "imagery_tracking_conflict"
        if self._fields.get(tracked.field_id) is not tracked:
            return "imagery_tracking_conflict"
        self._fields[tracked.field_id] = snapshot
        return None

    @staticmethod
    def _cdse_provider_failed(field_id: str, reason: str, error: str) -> dict:
        return {
            "status": "provider_failed",
            "queued": False,
            "provider": "cdse",
            "field_id": field_id,
            "reason": reason,
            "error": error,
            "real_data": False,
            "note_ar": (
                "تعذّر مزوّد CDSE — فشلُ مزوّد لا «لا مشهد»، ولا ارتداد إلى مسار Element84 المحجوب."
            ),
        }

    @staticmethod
    def _tracking_failure(field_id: str, error: str, *, job_id: str | None = None) -> dict:
        return {
            "status": "tracking_failed",
            "queued": False,
            "field_id": field_id,
            "error": error,
            "job_id": job_id,
            "real_data": False,
        }

    async def trigger_field_imagery_processing(
        self,
        *,
        field_id: str,
        tenant_id: str,
        bbox: list[float] | dict,
        geometry: dict | None = None,
        reason: str = "manual.refresh",
        lookback_days: int = 30,
        max_cloud_pct: float = 40.0,
        indicators: list[str] | None = None,
        date: str | None = None,
        geometry_revision: int | None = None,
        admission_key: str | None = None,
    ) -> dict:
        """Find the best real Sentinel-2 STAC scene and launch raster processing.

        This is the real-data activation bridge. It does not synthesize values:
        - no STAC scene => no job, honest `queued:false`;
        - missing band hrefs => no job, honest `queued:false`;
        - raster-service error => propagated in `status:error` for UI/operator visibility.
        """
        if isinstance(bbox, dict):
            stac_bbox = self._bbox_from_guard_bbox(bbox)
        else:
            stac_bbox = [float(x) for x in bbox]
        if len(stac_bbox) != 4:
            raise ValueError("bbox must be [west,south,east,north]")
        inds = indicators or DEFAULT_INDICATORS
        # Ensure the field is tracked by the scheduler as well as processed once now.
        if self._pool is None:
            self.register_field(field_id, stac_bbox, tenant_id=tenant_id)
            tf = self._fields[field_id]
        else:
            try:
                row = await self._read_tracking(field_id, tenant_id)
                if row is None or (
                    geometry_revision is not None and row["geometry_revision"] != geometry_revision
                ):
                    return self._tracking_failure(field_id, "imagery_tracking_conflict")
                tf = self._tracking_from_row(row)
                authoritative = row["geometry"]
                if isinstance(authoritative, str):
                    authoritative = json.loads(authoritative)
                if tf.bbox != stac_bbox or (
                    geometry is not None
                    and geometry != guard_field_geometry(authoritative).geometry
                ):
                    return self._tracking_failure(field_id, "imagery_tracking_conflict")
                if tf.needs_reconciliation and await self._persist_field(tf) is False:
                    return self._tracking_failure(field_id, "imagery_tracking_unavailable")
            except ImageryTrackingConflict:
                return self._tracking_failure(field_id, "imagery_tracking_conflict")
            except Exception:  # noqa: BLE001
                logger.exception("Could not confirm imagery tracking for field=%s", field_id)
                return self._tracking_failure(field_id, "imagery_tracking_unavailable")
            self._fields[field_id] = tf

        # ── المزوّد الافتراضيّ: CDSE (أقوى) ───────────────────────────────
        # نجرّب CDSE أوّلاً (يحسب المؤشّر خادميّاً على نطاقات Sentinel-2 الكاملة).
        # متعذّر ⇒ provider_failed يُعاد كما هو. غير مُهيّأ ⇒ None ⇒ مسار Element84 أدناه،
        # وهو محجوب ما دام ELEMENT84_VRT_CONTAINED (radiometry_unresolved، بلا طلب raster).
        cdse = await self._try_cdse(
            field_id=field_id,
            tenant_id=tenant_id,
            bbox=stac_bbox,
            geometry=geometry,
            inds=inds,
            lookback_days=lookback_days,
            max_cloud_pct=max_cloud_pct,
            reason=reason,
            tf=tf,
            date_from=f"{date[:10]}T00:00:00Z" if date else None,
            date_to=f"{date[:10]}T23:59:59Z" if date else None,
            geometry_revision=geometry_revision,
            **({"admission_key": admission_key} if admission_key else {}),
        )
        if cdse is not None:
            if cdse.get("status") == "provider_failed":
                tf.check_errors += 1
                await self._persist_field(tf)
            return cdse
        if ELEMENT84_VRT_CONTAINED:
            await self._persist_field(tf)
            return {
                "status": "radiometry_unresolved",
                "queued": False,
                "provider": "element84",
                "field_id": field_id,
                "reason": reason,
                "real_data": False,
                "note_ar": (
                    "CDSE غير مُهيّأ لهذه البيئة، ومسار Element84→VRT محجوب حتّى يُبنى عقد "
                    "التطبيع والمحاذاة وNoData — لم تُطلَق معالجة."
                ),
            }
        try:
            best_body = await get_best_imagery_scene(
                bbox=stac_bbox,
                lookback_days=lookback_days,
                max_cloud_pct=max_cloud_pct,
            )
        except Exception as e:  # noqa: BLE001
            tf.check_errors += 1
            await self._persist_field(tf)
            return {
                "status": "error",
                "queued": False,
                "field_id": field_id,
                "reason": reason,
                "error": type(e).__name__,
                "note_ar": "تعذّر البحث عن مشهد Sentinel-2 حقيقي عبر raster-service.",
            }

        scene = best_body.get("best")
        if not scene:
            await self._persist_field(tf)
            return {
                "status": "no_scene",
                "queued": False,
                "field_id": field_id,
                "reason": reason,
                "candidates": best_body.get("candidates", 0),
                "note_ar": best_body.get("note") or "لا يوجد مشهد Sentinel-2 مطابق ضمن المعايير.",
            }

        captured = scene.get("datetime") or scene.get("date")
        if captured is not None and _parse_capture_time(captured) is None:
            return self._tracking_failure(field_id, "invalid_scene_date")
        band_hrefs = self._band_hrefs_from_scene(scene)
        required = {"red", "nir"}
        if not required.issubset(band_hrefs):
            await self._persist_field(tf)
            return {
                "status": "missing_bands",
                "queued": False,
                "field_id": field_id,
                "reason": reason,
                "scene_id": self._scene_id(scene),
                "available_bands": sorted(band_hrefs),
                "note_ar": "المشهد لا يحتوي على نطاقات كافية لحساب NDVI الحقيقي.",
            }

        jobs: list[dict] = []
        failures: list[dict] = []
        for indicator in inds:
            try:
                body = await process_field_from_stac(
                    field_id,
                    tenant_id=tenant_id,
                    payload={
                        "tenant_id": tenant_id,
                        "indicator": indicator,
                        "band_hrefs": band_hrefs,
                        "scene_id": self._scene_id(scene),
                        "capture_datetime": scene.get("datetime") or scene.get("date"),
                        "apply_cloud_mask": True,
                        "clip_polygon_geojson": geometry,
                        "source_format": "sentinel2_l2a",
                        "geometry_revision": geometry_revision,  # v143: نَسَب هندسة الحقل
                    },
                )
                jobs.append({"indicator": indicator, **(body or {})})
            except Exception as e:  # noqa: BLE001
                failures.append({"indicator": indicator, "error": type(e).__name__})

        snapshot = replace(
            tf,
            pending_scene_state=None,
            last_image_id=self._scene_id(scene),
            last_image_date=captured,
            last_indicator_job=jobs[0].get("job_id") if jobs else tf.last_indicator_job,
            new_images_found=tf.new_images_found + int(bool(jobs)),
            check_errors=tf.check_errors + len(failures),
        )
        error = await self._commit_manual_snapshot(tf, snapshot)
        if error:
            return self._tracking_failure(
                field_id, error, job_id=snapshot.last_indicator_job if jobs else None
            )
        return {
            "status": "queued" if jobs else "error",
            "queued": bool(jobs),
            "field_id": field_id,
            "reason": reason,
            "scene_id": snapshot.last_image_id,
            "capture_datetime": snapshot.last_image_date,
            "jobs": jobs,
            "failures": failures,
            "real_data": False,
            "note_ar": "أُطلقت معالجة COG من Sentinel-2 الحقيقي. تصبح real_data=true فقط بعد اكتمال COG وقراءته.",
        }

    async def scan_all(
        self, lookback_days: int = 10, min_hours_since_last_capture: float = 24.0
    ) -> dict:
        """يفحص كلّ الحقول المتابَعة عن صور جديدة (تُستدعى من scheduler).

        معزول لكلّ حقل. يُرجع ملخّص: كم حقل فُحص، كم تُخطّي، كم صورة جديدة، كم فشل.
        صدق: لو لا حقول → لا يضرب raster-service.

        كادينس لكلّ حقل: لا يُعاد فحص حقل إلّا بعد مرور ``min_hours_since_last_capture``
        (افتراض 24 ساعة) على **وقت التقاط صورته السابقة** (``last_image_date``). حقل بلا
        وقت التقاط معروف (لم تُلتقَط له صورة بعد) يُفحَص دائماً. هذا يجعل المزامنة فعليّاً
        «كلّ 24 ساعة من وقت التقاط الصورة السابقة» لا كنساً أعمى لكلّ حقل كلّ دورة.

        **التزامن المحدود (IMAGERY-SCAN-SERIAL-WAIT-01):** كان المرور تسلسليّاً، وهو ما
        كان مقبولاً حين كان العمل لكلّ حقل نداءً أو نداءين. بعد
        SPECTRAL-COLLECTOR-ASYNC-RACE-01 صار كلّ حقل بصورة جديدة **ينتظر اكتمال دفعته**
        حتّى ``IMAGERY_BATCH_WAIT_BUDGET_S`` (افتراض ١٢٠ث)، و``load_from_db`` يجلب حقول
        كلّ المستأجرين بلا حدّ ⇒ أسوأ حالة للدورة = عدد الحقول × الميزانيّة. الجدولة لا
        تضع مهلة على المهمّة (`scheduler.py`)، فالأثر انزياح دورة لا تداخل — لكنّه انزياح
        ينمو خطّيّاً مع عدد الحقول. نفس علاج ``GAP-B1-ALLFIELDS-SEQ``: ``gather`` بتزامن
        محدود بـ``Semaphore``. زمن الجدار = أبطأ حقل لا مجموع الحقول.

        العزل والحتميّة محفوظان: الفشل يبقى لكلّ حقل، و``gather`` يُرجِع بترتيب الدخل لا
        بترتيب الإتمام فتبقى قائمة ``errors`` مستقرّة بين التشغيلات.
        """
        # Recover committed registrations even if the HTTP BackgroundTask was
        # lost. The existing scheduler remains the single retry owner.
        if await self.load_from_db(only_new=True) is None:
            return {
                "scanned": 0,
                "skipped": 0,
                "new_images": 0,
                "failed": 1,
                "errors": ["imagery_tracking_unavailable"],
            }
        if not self._fields:
            return {
                "scanned": 0,
                "skipped": 0,
                "new_images": 0,
                "failed": 0,
                "note": "لا حقول مُتابَعة",
            }

        now = datetime.now(UTC)
        start = (now - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        end = now.strftime("%Y-%m-%d")
        min_gap = timedelta(hours=max(0.0, min_hours_since_last_capture))

        skipped = 0
        due: list[tuple[str, TrackedField]] = []
        for field_id, tf in list(self._fields.items()):
            # حارس per-field: تخطَّ الحقل إن لم تمرّ 24 ساعة على وقت التقاط صورته
            # السابقة (لا وقت التقاط ⇒ يُفحَص). لا يُعدّ فحصاً ولا يضرب raster-service.
            # قرار محلّيّ بلا شبكة ⇒ يبقى تسلسليّاً: لا شيء يُكسَب من موازاته.
            last_capture = _parse_capture_time(tf.last_image_date)
            if (
                tf.pending_scene_state is None
                and last_capture is not None
                and (now - last_capture) < min_gap
            ):
                skipped += 1
                continue
            tf.last_checked_at = now.isoformat()
            due.append((field_id, tf))

        semaphore = asyncio.Semaphore(_scan_concurrency())
        results = await asyncio.gather(
            *(self._scan_one(field_id, tf, start, end, semaphore) for field_id, tf in due),
            return_exceptions=True,
        )

        scanned = len(due)
        new_images = 0
        failed = 0
        errors: list[str] = []
        for (field_id, tf), outcome in zip(due, results, strict=True):
            # الإلغاء ليس فشل حقل: `return_exceptions=True` يلتقط `BaseException` أيضاً،
            # فبلا هذا السطر كان إيقاف الخدمة يُسجَّل «فشل فحص N حقلاً» وتمضي الكنسة إلى
            # نهايتها بدل أن تنتهي — ابتلاعُ إشارة تحكّم وإعادة تسميتها عطلاً.
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            # ما عداه شبكة أمان لا مسار متوقَّع: `_scan_one` تلتقط أخطاء الحقل بنفسها
            # وتُرجِعها. ما يصل هنا استثناءً يعني تسرّباً منها — يُعَدّ فشلاً كغيره بدل
            # أن يُسقِط الكنسة كلّها.
            if isinstance(outcome, BaseException):
                tf.check_errors += 1
                failed += 1
                errors.append(f"{field_id}: {type(outcome).__name__}")
                logger.warning("فشل فحص صور الحقل %s: %s", field_id, outcome)
                continue
            found_new, error_name = outcome
            if error_name is not None:
                failed += 1
                errors.append(f"{field_id}: {error_name}")
            elif found_new:
                new_images += 1

        values_saved = await self._refresh_means(list(self._fields.values()))

        return {
            "scanned": scanned,
            "skipped": skipped,
            "new_images": new_images,
            "failed": failed,
            "errors": errors[:10],
            "values_saved": values_saved,
        }

    async def recheck_stored_ndvi(self) -> int:
        """Ask raster again about every NDVI kept as current; how many changed.

        An approval can end after the value was stored (a drone record withdrawn, an image refused
        since). Its readers (alerts, field state, completeness, the ETc page) ask no raster, and
        the scan comes once a day; a value past its age limit waits for that. Other scheduled jobs
        wait for this one, so after ``_RECHECK_BUDGET_S`` no other field is asked about.
        Then the kept field states that say another NDVI are computed again, whoever changed it."""
        if self._pool is None or await self.load_from_db(only_new=True) is None:
            return 0
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT field_id FROM imagery_automation_fields WHERE last_ndvi_date >= $1",
                date.today() - timedelta(days=int(DEFAULT_MAX_NDVI_AGE_DAYS) + 1),
            )
        held = [self._fields[r["field_id"]] for r in rows if r["field_id"] in self._fields]
        changed = await self._refresh_means(held, others=(), budget_s=_RECHECK_BUDGET_S)
        await self._recompute_outdated_states()
        return changed

    async def _refresh_means(
        self,
        fields: list[TrackedField],
        others: tuple[str, ...] = ("ndmi", "msi"),
        budget_s: float = math.inf,
    ) -> int:
        """Save raster's newest approved means of ``fields``, in another order each time; how many
        fields changed. No field is begun after ``budget_s``."""
        semaphore, unreached = asyncio.Semaphore(_scan_concurrency()), []
        until = asyncio.get_running_loop().time() + budget_s
        saved = await asyncio.gather(
            *(
                self._save_approved_means(tf, semaphore, unreached, others, until)
                for tf in random.sample(fields, len(fields))
            ),
            return_exceptions=True,
        )
        for outcome in saved:
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
        if len(unreached) >= _MAX_UNREACHED:
            logger.warning("توقّف حفظ قيم الصور لهذه الدورة: خدمة الصور لا تجيب")
        if late := sum(outcome is None for outcome in saved):
            logger.warning("NDVI المحفوظ: لم يُسأل عن %d حقل هذه المرّة", late)
        changed = sum(outcome is True for outcome in saved)
        logger.info("قيم الصور المعتمَدة: تغيّرت في %d من %d حقل", changed, len(saved))
        return changed

    async def _recompute_outdated_states(self) -> None:
        """The field list and its count of ready fields read the kept state as it is. What is out
        of date is asked of the database, not remembered: a pass that fails or is stopped leaves it
        to the next one."""
        from core.canonical_schemas import UserRole, UserSchema

        from api.field_state_projection import recompute_field_state
        from api.platform_runtime import _emit_domain_event, tenant_connection

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_OUTDATED_STATES, _RECOMPUTED_AT_ONCE)
        clock = asyncio.get_running_loop().time
        until = clock() + _RECHECK_BUDGET_S  # computing one may ask raster too
        if len(rows) == _RECOMPUTED_AT_ONCE:
            logger.warning("حالات حقول تنتظر إعادة الحساب في المرّة القادمة")
        for row in rows:
            if clock() >= until:
                logger.warning("إعادة حساب حالات الحقول توقّفت لطول وقتها، وتُكمَل لاحقاً")
                break
            tenant = str(row["tenant_id"])
            user = UserSchema("system-scheduler", tenant, UserRole.OWNER, "نظام الجدولة")
            try:
                async with tenant_connection(user) as conn:
                    done = await recompute_field_state(conn, row["field_id"])
                    if done["changed"]:
                        # Nobody asked for this one: the timeline is where it is learnt from.
                        said = {k: done["state"][k] for k in ("validity", "execution_mode")}
                        said["trigger"] = "imagery.recheck"
                        await _emit_domain_event(
                            conn, user, "FIELD_STATE_CHANGED", "field", row["field_id"], said
                        )
            except Exception as e:  # noqa: BLE001 — one field does not stop the others
                logger.warning(
                    "تعذّرت إعادة حساب حالة الحقل %s: %s", row["field_id"], type(e).__name__
                )

    async def _save_approved_means(
        self,
        tf: TrackedField,
        semaphore: asyncio.Semaphore,
        unreached: list[str],
        others: tuple[str, ...],
        until: float = math.inf,
    ) -> bool | None:
        """Bring the field's stored means up to raster's newest approved image, whoever had it
        processed: the catalogue search above only discovers scenes, and what CDSE computes for a
        field stays in raster-service. A value is replaced by one of a newer image, or by a
        recomputed one of the same day; one cut on another boundary is not of this field.

        An NDVI that raster no longer approves (kept before the approval rule, or its image
        withdrawn since) gives way to the newest approved one of the last 14 days, older as it is,
        and without any becomes unknown. NDMI and MSI have no writer that clears: they only move
        on, and nothing is decided on the stored ones. ``None``: its turn came after ``until``."""
        if self._pool is None or not tf.tenant_id:
            return False
        async with semaphore:
            if len(unreached) >= _MAX_UNREACHED:
                return False  # raster is away: the next pass asks again
            if asyncio.get_running_loop().time() >= until:
                return None
            try:
                async with self._pool.acquire() as conn:
                    async with self._tenant_write_transaction(conn, tf.tenant_id):
                        before = await read_ndvi_projection_state(conn, tf.tenant_id, tf.field_id)
                if before is None:
                    return False
                answered, ndvi = await self._approved_ndvi(tf, before, unreached)
                found = {"ndvi": ndvi} if ndvi else {}
                for index in others:
                    if mean := await self._shown_mean(tf, index, unreached):
                        found[index] = mean
                async with self._pool.acquire() as conn:
                    async with self._tenant_write_transaction(conn, tf.tenant_id):
                        await _lock_means(conn, tf)
                        row = await read_ndvi_projection_state(conn, tf.tenant_id, tf.field_id)
                        if row is None:
                            return False
                        # A value stored since the question was asked is not the one refused.
                        asked_about = answered and not _stored_since(before, row, "ndvi")
                        newer = TrackedField(field_id=tf.field_id, bbox=tf.bbox)
                        for index, (mean, day, revision) in found.items():
                            had = row[f"last_{index}_date"]
                            if revision is None or revision != row["revision"]:
                                continue
                            if _stored_since(before, row, index):
                                continue  # the next pass asks again
                            if had is not None and (
                                (day < had and not (index == "ndvi" and asked_about))
                                or (day == had and mean == row[f"last_{index}_mean"])
                            ):
                                continue
                            setattr(newer, f"last_{index}_mean", mean)
                            setattr(newer, f"last_{index}_date", day)
                        cleared = asked_about and ndvi is None and row["last_ndvi_mean"] is not None
                        if cleared:
                            await self._execute_as_imagery_caller(
                                conn, _WRITE_VEGETATION, tf.field_id, None, None
                            )
                        if newer == TrackedField(field_id=tf.field_id, bbox=tf.bbox):
                            return cleared
                        await self._write_indicators(conn, newer)
                return True
            except Exception as e:  # noqa: BLE001 — عزل لكلّ حقل
                logger.warning("تعذّر حفظ قيم الصور المعتمَدة للحقل %s: %s", tf.field_id, e)
                return False

    async def _approved_ndvi(self, tf: TrackedField, stored, unreached: list[str]):
        """``(raster answered, its newest approved NDVI or None)``. The ``stored`` value gives way
        to a newer one of this boundary. Without one raster is asked about the stored day alone,
        and must prove that it approves no image of it: what became of other days, unreadable ones
        too, says nothing about it."""
        since = date.today() - timedelta(days=int(DEFAULT_MAX_NDVI_AGE_DAYS))
        tenant, had = tf.tenant_id, stored["last_ndvi_date"]
        try:
            try:
                mean = await newest_approved_ndvi(tf.field_id, tenant_id=tenant, since=since)
            except Exception as exc:  # noqa: BLE001
                if had is None or exc.__cause__ is not None:
                    raise
                self._not_answered(tf, "ndvi", exc, unreached)
                mean = None
            if mean and (mean[2] is None or mean[2] != stored["revision"]):
                mean = None  # never stored, so it replaces nothing
            if had is not None and (mean is None or mean[1] < had):
                own = await newest_approved_ndvi(
                    tf.field_id, tenant_id=tenant, since=had, before=had + timedelta(days=1)
                )
                mean = own or mean
        except Exception as exc:  # noqa: BLE001
            self._not_answered(tf, "ndvi", exc, unreached)
            return False, None
        unreached.clear()
        return True, mean

    async def _shown_mean(self, tf: TrackedField, index: str, unreached: list[str]):
        """The approved mean of raster's newest image of ``index``, or ``None``. One index that
        cannot be read does not take the others from the field."""
        try:
            answer = await get_indicator_grid(tf.field_id, tenant_id=tf.tenant_id, index=index)
            mean = approved_field_mean(answer, field_id=tf.field_id, index=index)
        except Exception as exc:  # noqa: BLE001
            # 424: لا طبقة لهذا المؤشّر — ليس عطلاً.
            if getattr(exc, "status_code", None) != 424:
                self._not_answered(tf, index, exc, unreached)
                return None
            mean = None
        unreached.clear()
        # An image dated ahead would keep every real one out until then.
        return mean if mean and mean[1] <= date.today() + timedelta(days=1) else None

    @staticmethod
    def _not_answered(tf: TrackedField, index: str, exc: Exception, unreached: list[str]) -> None:
        if exc.__cause__ is not None:  # no answer at all, not an answer that failed
            unreached.append(tf.field_id)
        else:
            unreached.clear()
        logger.warning("تعذّرت قراءة %s للحقل %s: %s", index, tf.field_id, type(exc).__name__)

    async def _scan_one(
        self,
        field_id: str,
        tf: TrackedField,
        start: str,
        end: str,
        semaphore: asyncio.Semaphore,
    ) -> tuple[bool, str | None]:
        """يفحص حقلاً واحداً. يُرجِع ``(وُجدت صورة جديدة، اسم الخطأ أو None)``.

        العزل هنا لا في المستدعي: فشل حقل لا يُسقِط غيره ولا يُلغي الكنسة. النوع
        المُرجَع صريح بدل تحميل ``None`` معنيَين — «لا صورة جديدة» و«فشل» نتيجتان
        مختلفتان، وخلطهما كان سيجعل عدّاد ``failed`` يكذب.

        الـ``Semaphore`` يُؤخَذ حول العمل الشبكيّ كلّه — بما فيه انتظار الدفعة — وإلّا
        ظلّ الانتظار الطويل بلا حدّ تزامن وهو **بالضبط** ما يُراد تحديده.
        """
        async with semaphore:
            try:
                if tf.needs_reconciliation and await self._persist_field(tf) is False:
                    return (False, "SceneStateNotPersisted")
                if tf.pending_scene_state is not None:
                    return await self._persist_scanned_scene(tf)
                # ابحث عن صور Sentinel-2 جديدة لهذا الحقل
                body = await search_imagery_scenes(
                    bbox=tf.bbox,
                    datetime_start=start,
                    datetime_end=end,
                    limit=5,
                )
                items = body.get("items", [])
                if not items:
                    return (False, None)
                # الأحدث أوّلاً (نفترض ترتيب raster-service تنازليّاً)
                newest = items[0]
                newest_id = self._scene_id(newest)
                captured = newest.get("datetime") or newest.get("date")
                capture_time = _parse_capture_time(captured)
                if captured is not None and capture_time is None:
                    return (False, "InvalidSceneDate")
                previous_capture = _parse_capture_time(tf.last_image_date)
                if (
                    capture_time is not None
                    and previous_capture is not None
                    and capture_time < previous_capture
                ):
                    return (False, None)
                # صورة جديدة؟ (مختلفة عن آخر معروفة)
                if not newest_id or newest_id == tf.last_image_id:
                    return (False, None)
                # G13: المشهد يُعلَّم «معالَجاً» (last_image_id) **بعد** حفظ مؤشّراته لا
                # قبله. التعليم المسبق كان يجعل عطلاً عابراً (مهلة/شبكة/حفظ) يُفقد NDVI حتّى
                # المشهد التالي (~٥ أيّام): الدورة اللاحقة ترى المعرّف نفسه فتتخطّاه.
                if tf.pending_scene_id != newest_id:
                    tf.pending_scene_id = newest_id
                    tf.pending_scene_attempts = 0
                tf.pending_scene_attempts += 1
                # اطلب حساب المؤشّرات (NDVI) لو توفّر رابط الراستر. `False` صريحة فقط =
                # عطل عابر قابل للإعادة؛ None (نسخ قديمة/بدائل اختبار) = لا شيء يُعاد.
                snapshot = replace(
                    tf,
                    bbox=list(tf.bbox),
                    last_image_id=newest_id,
                    last_image_date=capture_time.isoformat() if capture_time else None,
                    new_images_found=tf.new_images_found + 1,
                )
                if self._pool is not None and tf.tenant_id:
                    async with self._pool.acquire() as conn:
                        async with self._tenant_write_transaction(conn, tf.tenant_id):
                            snapshot.means_before = await read_ndvi_projection_state(
                                conn, tf.tenant_id, field_id
                            )
                processed = await self._trigger_indicators(snapshot, newest)
                if processed is False and tf.pending_scene_attempts < _scene_max_attempts():
                    tf.check_errors += 1
                    # يُحفَظ عدّاد الأخطاء فقط؛ last_image_id يبقى القديم ⇒ يُعاد في الدورة التالية.
                    await self._persist_field(tf)
                    logger.warning(
                        "مؤشّرات المشهد %s للحقل %s لم تُحفَظ (محاولة %d/%d) — يُعاد لاحقاً",
                        newest_id,
                        field_id,
                        tf.pending_scene_attempts,
                        _scene_max_attempts(),
                    )
                    return (False, "IndicatorsNotPersisted")
                exhausted = processed is False
                tf.pending_scene_id = None
                tf.pending_scene_attempts = 0
                if exhausted:
                    # سقف المحاولات: لا يُعاد المشهد بلا نهاية؛ القيم تبقى NULL (لا تلفيق).
                    tf.check_errors += 1
                    logger.warning(
                        "استُنفدت محاولات مؤشّرات المشهد %s للحقل %s — يُعلَّم معالَجاً بلا قيم",
                        newest_id,
                        field_id,
                    )
                # Retry the same snapshot without launching another raster batch.
                snapshot.check_errors = tf.check_errors
                tf.pending_scene_state = (snapshot, "IndicatorsNotPersisted" if exhausted else None)
                return await self._persist_scanned_scene(tf)
            except Exception as e:  # noqa: BLE001 — عزل لكلّ حقل
                tf.check_errors += 1
                logger.warning("فشل فحص صور الحقل %s: %s", field_id, e)
                return (False, type(e).__name__)

    async def _persist_scanned_scene(self, tf: TrackedField) -> tuple[bool, str | None]:
        pending = tf.pending_scene_state
        if pending is None:
            return (False, None)
        snapshot, error = pending
        if self._fields.get(tf.field_id) is not tf or (
            tf.tenant_id,
            tf.bbox,
            tf.geometry_version,
            tf.tracking_revision,
        ) != (
            snapshot.tenant_id,
            snapshot.bbox,
            snapshot.geometry_version,
            snapshot.tracking_revision,
        ):
            tf.pending_scene_state = None
            return (False, None)
        try:
            if await self._persist_field(snapshot) is False:
                return (False, "SceneStateNotPersisted")
        except ImageryTrackingConflict:
            tf.pending_scene_state = None
            return (False, "ImageryTrackingConflict")
        if self._fields.get(tf.field_id) is not tf or tf.pending_scene_state is not pending:
            return (False, None)
        tf.last_image_id = snapshot.last_image_id
        tf.last_image_date = snapshot.last_image_date
        tf.last_indicator_job = snapshot.last_indicator_job
        tf.new_images_found = snapshot.new_images_found
        tf.tracking_revision = snapshot.tracking_revision
        tf.pending_scene_state = None
        return (True, error)

    async def _trigger_indicators(self, tf: TrackedField, image: dict) -> bool:
        """يطلب حساب المؤشّرات لصورة جديدة عبر raster-service /v1/process/batch.

        يحسب المؤشّرات الأساسيّة دفعةً من نفس المشهد (كفاءة): NDVI (صحّة) +
        NDRE (نيتروجين) + NDSI (ملوحة — حرج لليمن). صدق: لو لا رابط راستر
        صالح، لا يطلب (لا يدّعي معالجة).

        يجمع القيم على لقطة المشهد بعد اكتمال الدفعة. يعيد ``False`` عند تعذّر الجمع
        مؤقتًا. يحفظ المستدعي اللقطة وقيمها في معاملة واحدة بعد التحقق من إصدار الهندسة.
        """
        # A single STAC NIR asset is one spectral band, not a multi-band COG.
        # Never pretend it contains red/green/rededge/SWIR: that would publish
        # vegetation indices derived from unrelated or missing channels.
        # CDSE catalogue-only scenes have no raster_url and are discovery-only
        # until a normalized, multi-band raster contract is available.
        raster_url = image.get("raster_url")
        if not raster_url:
            # لا رابط صالح — نسجّل الصورة فقط دون معالجة (صدق)
            return True
        try:
            # batch: عدّة مؤشّرات من نفس المشهد في طلب واحد (كفاءة I/O).
            # NDVI صحّة + NDRE نيتروجين + NDSI ملوحة (سياق اليمن الجافّ).
            payload = {
                "tenant_id": tf.tenant_id or "",
                "field_id": tf.field_id,
                "raster_url": raster_url,
                "indicators": DEFAULT_INDICATORS,
                "source_format": "cog",
                "bands": {
                    "red": 1,
                    "green": 2,
                    "blue": 3,
                    "nir": 4,
                    "rededge": 5,
                    "swir1": 6,
                    "swir2": 7,
                },
                "scene_id": self._scene_id(image),
                "capture_datetime": image.get("datetime") or image.get("date"),
            }
            body = await process_indicator_batch(
                tenant_id=tf.tenant_id,
                payload=payload,
            )
            tf.last_indicator_job = body.get("job_id")
            # `/v1/process/batch` **غير متزامن**: يُرجِع `pending` فور جدولة المهمّة
            # الخلفيّة، والمهامّ الفرعيّة `{job_id}_{indicator}` تُنشَأ **داخلها**. القراءة
            # الفوريّة كانت تصطدم بـ404 دائماً فلا تُكتَب أيّ قيمة طيفيّة
            # (SPECTRAL-COLLECTOR-ASYNC-RACE-01). ننتظر حالة نهائيّة **مرّةً واحدة**
            # للدفعة، لا مرّةً لكلّ مؤشّر.
            if not await self._await_batch_terminal(tf, body):
                return False
            # Stage D: best-effort — اجمع متوسّط NDVI الحقيقيّ (fail-safe).
            ndvi_ok = await self._collect_ndvi_value(tf, image, body)
            # D2b: best-effort — اجمع NDMI/MSI (تأكيد الإجهاد الطيفيّ).
            spectral_ok = await self._collect_spectral_values(tf, image, body)
            # `is not False`: بدائل قديمة تُرجِع None تُعَدّ نجاحاً (لا تغيير سلوك لها).
            return ndvi_ok is not False and spectral_ok is not False
        except Exception as e:  # noqa: BLE001
            logger.warning("فشل طلب مؤشّرات الحقل %s: %s", tf.field_id, e)
            return False

    async def _await_batch_terminal(self, tf: TrackedField, batch_body: dict) -> bool:
        """ينتظر بلوغ دفعة المؤشّرات حالةً نهائيّة قبل قراءة نتائجها الفرعيّة.

        يُرجِع ``True`` حين يصحّ الشروع في القراءة، و``False`` حين لا يصحّ — وعندئذٍ
        **لا تُقرأ** النتائج أصلاً: نداء يعرف سلفاً أنّه سيصطدم بـ404 ليس «أفضل جهد»
        بل ضجيج يُخفي السبب.

        ثلاث نهايات مفصولة لأنّها ثلاثة أعطال مختلفة العلاج:

        * **نهائيّة** ⇒ ``True``. حتّى ``failed`` تُقرأ: قد تنجح مؤشّرات وتفشل أخرى،
          والمهمّة الفرعيّة الناجحة نتيجتها صالحة.
        * **نفاد الميزانيّة** والمهمّة ما تزال قيد التنفيذ ⇒ ``False`` + ``warning``
          + عدّاد. القيمة تُترَك ``NULL`` ولا تُختلَق، والدورة التالية تُعيد المحاولة.
        * **مهمّة مجهولة (404)** ⇒ ``False`` فوراً بلا انتظار + عدّاد منفصل. الانتظار
          هنا عبث: الحالة بالذاكرة قد تكون على نسخة أخرى من raster-service، والزمن
          لن يُصلح ذلك. خلطها بالمهلة كان سيُخفي عطل نشر خلف «بطء».

        ميزانيّة صفر تُعطّل الانتظار وتُعيد السلوك السابق حرفيّاً — بوّابة تراجع
        تشغيليّة، وهي أيضاً ما يجعل تكذيب هذا الإصلاح ممكناً في اختبار.
        """
        job_id = batch_body.get("job_id") or tf.last_indicator_job
        if not job_id:
            return False
        status = str(batch_body.get("status") or "")
        if status in _BATCH_TERMINAL_STATUSES:
            # مسار إلغاء التكرار: الدفعة مكتملة سلفاً وأُعيد job_id السلطويّ نفسه.
            self._batch_waits_terminal += 1
            return True
        budget = _batch_wait_budget_s()
        if budget <= 0:
            # الانتظار مُعطَّل صراحةً ⇒ قراءة بلا انتظار. يُعَدّ في عدّاده الخاصّ لا في
            # `terminal`: الأخير يعني «بلغت الدفعة نهايتها»، وهنا لم يُتحقَّق من شيء.
            # وبلا عدّاد أصلاً كان مجموع `batch_waits` أقلّ من عدد الدفعات بلا تفسير —
            # ثقب في عدّادات حجّتها الأولى أنّ ما لا يُقاس يعود صمتاً بشكل آخر.
            self._batch_waits_disabled += 1
            return True
        interval = _batch_poll_interval_s()
        deadline = datetime.now(UTC) + timedelta(seconds=budget)
        last_seen = status or "pending"
        while True:
            body = await get_job_status(job_id, tenant_id=tf.tenant_id)
            if body is None:
                self._batch_waits_unknown += 1
                logger.warning(
                    "دفعة مؤشّرات مجهولة لدى raster-service (%s/%s) — لا قراءة ولا انتظار",
                    tf.field_id,
                    job_id,
                )
                return False
            last_seen = str(body.get("status") or last_seen)
            if last_seen in _BATCH_TERMINAL_STATUSES:
                self._batch_waits_terminal += 1
                return True
            if datetime.now(UTC) >= deadline:
                self._batch_waits_timed_out += 1
                logger.warning(
                    "دفعة مؤشّرات لم تكتمل خلال %.0fث (%s/%s، آخر حالة: %s) — "
                    "تُترَك القيم NULL وتُعاد المحاولة في الدورة التالية",
                    budget,
                    tf.field_id,
                    job_id,
                    last_seen,
                )
                return False
            await asyncio.sleep(interval)

    async def _fetch_index_mean(
        self, job_id: str, indicator: str, tenant_id: str | None = None
    ) -> float | None:
        """best-effort: متوسّط مؤشّر من المهمّة الفرعيّة «{job_id}_{indicator}».

        raster-service: /v1/process/batch ينشئ مهمّة فرعيّة لكلّ مؤشّر بمعرّف
        «{batch_job_id}_{indicator}»، ونتيجتها GET /v1/jobs/{id}/result بشكل
        {stats:{mean, valid_pixels, ...}, evidence:{sufficient, reasons}}. صدق: نُرجِع المتوسّط
        فقط حين valid_pixels>0 (وإلّا 0.0 افتراضيّ بلا معنى). fail-safe تامّ: أيّ تعذّر ⇒ None.

        An image may be shown without being approved as a measurement of its field (cloud not
        accounted for, or under 60 % of the field valid). raster-service decides that; without its
        approval, or from a version that does not state it, there is no value.

        **409 يُترجَم None لا استثناءً:** الدفعة تبلغ حالةً نهائيّة وقد يفشل فيها مؤشّر
        واحد، فتبقى مهمّته الفرعيّة غير مكتملة ويردّ `/result` بـ409. تركُ الاستثناء
        ينتشر كان يُسقِط **بقيّة** المؤشّرات في المستدعي نفسه (`_collect_spectral_values`
        يقرأ NDMI ثمّ MSI بالتتابع)، فيضيع مؤشّر ناجح بسبب آخر فاشل. المؤشّر غير المكتمل
        ليس عطلاً في القراءة، بل **غياب قيمة** — وهذا تعريف None هنا.
        """
        from fastapi import HTTPException

        try:
            body = await get_job_result(f"{job_id}_{indicator}", tenant_id=tenant_id)
        except HTTPException as exc:
            if exc.status_code == 409:
                logger.debug(
                    "مهمّة فرعيّة غير مكتملة (%s_%s): %s — لا قيمة",
                    job_id,
                    indicator,
                    exc.detail,
                )
                return None
            raise
        if not body:
            return None
        stats = (body or {}).get("stats") or {}
        mean = stats.get("mean")
        valid = stats.get("valid_pixels")
        if mean is None or not valid:  # لا قيمة أو لا بكسلات صالحة ⇒ None
            return None
        evidence = body.get("evidence")
        if not isinstance(evidence, dict) or evidence.get("sufficient") is not True:
            reasons = (
                evidence.get("reasons") if isinstance(evidence, dict) else "evidence_not_stated"
            )
            logger.info("%s_%s: image not approved, no value (%s)", job_id, indicator, reasons)
            return None
        return float(mean)

    @staticmethod
    def _image_date(image: dict) -> str | None:
        captured = _coerce_pg_date(image.get("datetime") or image.get("date"))
        return captured.isoformat() if captured is not None else None

    async def _collect_ndvi_value(self, tf: TrackedField, image: dict, batch_body: dict) -> bool:
        """اجمع متوسّط NDVI الحقيقيّ. تعذّر القراءة قابل للإعادة، وغياب قيمة صالحة نهائي."""
        try:
            job_id = batch_body.get("job_id") or tf.last_indicator_job
            if not job_id:
                return True
            mean = await self._fetch_index_mean(job_id, "ndvi", tenant_id=tf.tenant_id)
            if mean is None:
                return True
            tf.last_ndvi_mean = mean
            tf.last_ndvi_date = self._image_date(image)
            return True
        except Exception as e:  # noqa: BLE001 — best-effort، لا يكسر الأتمتة أبداً
            logger.debug("جمع قيمة NDVI تخطٍّ للحقل %s: %s", tf.field_id, e)
            return False

    async def _collect_spectral_values(
        self, tf: TrackedField, image: dict, batch_body: dict
    ) -> bool:
        """اجمع قيم NDMI وMSI المتاحة. يعيد تعذّر القراءة نتيجة قابلة للإعادة."""
        try:
            job_id = batch_body.get("job_id") or tf.last_indicator_job
            if not job_id:
                return True
            img_date = self._image_date(image)
            ndmi = await self._fetch_index_mean(job_id, "ndmi", tenant_id=tf.tenant_id)
            if ndmi is not None:
                tf.last_ndmi_mean = ndmi
                tf.last_ndmi_date = img_date
            msi = await self._fetch_index_mean(job_id, "msi", tenant_id=tf.tenant_id)
            if msi is not None:
                tf.last_msi_mean = msi
                tf.last_msi_date = img_date
            return True
        except Exception as e:  # noqa: BLE001 — best-effort، لا يكسر الأتمتة أبداً
            logger.debug("جمع NDMI/MSI تخطٍّ للحقل %s: %s", tf.field_id, e)
            return False

    async def _write_indicators(self, conn, tf: TrackedField) -> None:
        """Commit the collected measurements with the guarded scene snapshot."""
        if tf.last_ndvi_mean is not None:
            await self._execute_as_imagery_caller(
                conn,
                _WRITE_VEGETATION,
                tf.field_id,
                tf.last_ndvi_mean,
                _coerce_pg_date(tf.last_ndvi_date),
            )
        if tf.last_ndmi_mean is not None or tf.last_msi_mean is not None:
            await self._execute_as_imagery_caller(
                conn,
                "SELECT public.write_imagery_automation_fields_moisture("
                "$1::text, $2::float8, $3::date, $4::float8, $5::date)",
                tf.field_id,
                tf.last_ndmi_mean,
                _coerce_pg_date(tf.last_ndmi_date),
                tf.last_msi_mean,
                _coerce_pg_date(tf.last_msi_date),
            )


# مثيل وحيد للتطبيق
imagery_automation = ImageryAutomation()


# ─── تفعيل الصور الحقيقيّة (Sentinel-2 عبر raster-service) ────────────────────
# عند إنشاء/تحديث حدّ حقل نُطلِق مساراً مُستهدَفاً للبيانات الحقيقيّة: بحث «أفضل مشهد»
# (raster GET /imagery/best عبر Element84) ثمّ معالجة COG لكلّ مؤشّر (raster POST
# /v1/fields/{id}/process-from-stac) → real_data=true في «المؤشّرات المكانيّة» فقط بعد
# قراءة COG حقيقيّ (لا محاكاة). نُشغّله عبر BackgroundTasks (بعد الالتزام، خارج معاملة
# المستأجِر) كي لا تُحبَس وصلة القاعدة طوال نداءات HTTP (حتى ٣٠ث). أفضل-جهد تامّ: فشل
# الأتمتة/raster لا يكسر إنشاء/تحديث الحقل (يُسجَّل تحذير، لا تلفيق).
async def bind_recovery_pool(pool) -> bool:
    """يربط مسبح الاستعادة **بعد إثبات** أنّ دوره يقرأ الجدول عبر المستأجرين.

    مراجعة #1009: `_JOBS_POOL or _DB_POOL` وحده لا يكفي. مسبح المهامّ يُصنَع من
    `JOBS_DATABASE_URL` وإلّا **من نفس وصلة التطبيق**، ويصير `None` عند فشل إنشائه —
    ففي نشرٍ يفرض RLS بدورٍ مُقيَّد يعود المُجدوِل إلى الدور نفسه ويُرجِع صفر صفوف
    بصمت: العطلُ عينُه الذي جاء هذا التغيير ليُغلقه.

    فالقرار يُتَّخذ بقياس الدور لا بهويّة الكائن: دورٌ يتجاوز RLS ⇒ يُربَط. دورٌ
    مُقيَّد ⇒ **لا يُربَط** ويُعلَن السبب بمستوى حرج، فيصير الصفرُ مُصرَّحاً به بدل
    أن يُقرأ «لا حقول مُتابَعة». وتعذُّرُ القياس نفسه (بيئةٌ بلا `pg_roles`) لا يحجب:
    يُربَط كما كان — لا نكسر بيئات التطوير على فحصٍ لم يجرِ.

    يُرجِع: هل رُبِط المسبح.
    """
    if pool is None:
        return False
    from core.db_role_guard import ROLE_PROBE_SQL, role_can_bypass_rls

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(ROLE_PROBE_SQL)
    except Exception as e:  # noqa: BLE001 — تعذّر القياس ⇒ لا يحجب (كحارس الدور)
        logger.debug("تعذّر فحص دور مسبح استعادة الصور: %s", e)
        imagery_automation.set_pool(pool)
        return True
    if row is None or role_can_bypass_rls(row["rolsuper"], row["rolbypassrls"]):
        imagery_automation.set_pool(pool)
        return True
    logger.critical(
        "🔓 مجدوِل الصور بلا مسبح: دور %s مُقيَّد (NOBYPASSRLS) و`imagery_automation_fields` "
        "تحت FORCE RLS بقراءةٍ فاشلةٍ-مغلقة ⇒ الاستعادة عبر المستأجرين مستحيلة. "
        "اضبط JOBS_DATABASE_URL على دورٍ خدميّ. لا يُربَط المسبح كي لا يُقرأ الصفرُ متابعةً.",
        row.get("rolname") if hasattr(row, "get") else "current_user",
    )
    return False


async def register_field_tracking_intents(
    conn,
    *,
    field_id: str,
    tenant_id: str,
    geometry: object,
    lat: float | None,
    lon: float | None,
) -> dict[str, bool]:
    """يُثبِّت نيّتَي متابعة الصور والطقس في معاملة إنشاء الحقل نفسها.

    المُستدعي يملك المعاملة، وأيّ فشل يُرجِعها: حقلٌ مُعترَفٌ به لا يجوز أن يفقد نيّة
    معالجته. الإطلاقُ بعد الردّ تسريعٌ فقط، والمُجدوِل يستعيد النيّة الملتزَمة.

    فجوة M4 كانت في الطقس لا في الصور: تسجيلُ الإحداثيّة كان في نقطة أتمتة يدويّة
    وحدها، فحقلٌ جديد لا يُسحَب طقسُه حتّى يمرّ عليه مشغّل. وبلا إحداثيّة مركز لا
    تسجيلَ طقس — لا يُختلَق موقع. أمّا التربةُ وتعبئةُ التاريخ فتبقيان خارج هذا
    العقد: الأولى مسارٌ مخبريّ بشريّ، والثانية نداءُ مزوّد لا يُنفَّذ داخل معاملة.
    """
    from api.weather_automation import weather_automation

    guarded = guard_field_geometry(geometry)
    await imagery_automation.register_on_connection(
        conn,
        field_id=field_id,
        tenant_id=tenant_id,
        bbox=imagery_automation._bbox_from_guard_bbox(guarded.bbox),
    )
    weather_registered = lat is not None and lon is not None
    if weather_registered:
        await weather_automation.register_on_connection(
            conn, lat=float(lat), lon=float(lon), field_id=field_id
        )
    return {"imagery": True, "weather": weather_registered}


async def _kick_imagery_processing(
    *,
    field_id: str,
    tenant_id: str,
    geometry: object,
    reason: str,
    geometry_revision: int | None = None,
) -> None:
    """يُطلِق المعالجة المُستهدَفة بعد إنشاء/تحديث حقل (BackgroundTasks، بعد الالتزام).

    يحسب bbox من الهندسة عبر حارس الهندسة ثمّ يستدعي trigger_field_imagery_processing
    (imagery/best + process-from-stac). معزول وأفضل-جهد: أيّ تعذّر يُبتلَع بصمت (لا يؤثّر
    على ردّ الكتابة). صدق: يعتمد raster-service الحقيقيّ؛ لا يُختلَق شيء عند تعذّره."""
    try:
        guarded = guard_field_geometry(geometry)
        if geometry_revision is None:
            # Older idempotency records lack the revision. Only recover an unambiguous
            # historical match when that exact boundary still belongs to this tenant.
            import json

            from api.platform_runtime import get_pool

            async with get_pool().acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", tenant_id
                    )
                    geometry_revision = await conn.fetchval(
                        """
                        SELECT min(h.revision)
                          FROM fields f JOIN field_geometry_history h
                            ON h.field_id = f.field_id AND h.tenant_id = f.tenant_id
                         WHERE f.field_id = $1 AND f.tenant_id = $2::uuid
                           AND f.geometry::jsonb = $3::jsonb AND h.geometry = f.geometry::jsonb
                        HAVING count(*) = 1
                        """,
                        field_id,
                        tenant_id,
                        json.dumps(guarded.geometry),
                    )
            if geometry_revision is None:
                logging.warning("No matching geometry revision for imagery task field=%s", field_id)
                return
        if os.getenv("FIELD_IMAGERY_RECOVERY_ENABLED", "").strip().lower() == "true":
            from api.onboarding import rollout
            from api.spatial_sync import CDSE_RECOVERY_FLAG, recover_cdse_admission

            if tenant_id in rollout(CDSE_RECOVERY_FLAG):
                await recover_cdse_admission(
                    tenant_id, field_id=field_id, revision=geometry_revision
                )
                return
        res = await imagery_automation.trigger_field_imagery_processing(
            field_id=field_id,
            tenant_id=tenant_id,
            bbox=guarded.bbox,
            geometry=guarded.geometry,
            reason=reason,
            geometry_revision=geometry_revision,
        )
        # تشخيص: أظهِر نتيجة الإطلاق في docker logs بدل الصمت — يكشف سبب عدم ظهور NDVI
        # الحقيقيّ (queued / no_scene / missing_bands / error) دون الحاجة لتتبّع الراستر.
        status = (res or {}).get("status")
        if (res or {}).get("queued"):
            logging.info(
                "إطلاق معالجة صور الحقل %s (%s): %s · scene=%s",
                field_id,
                reason,
                status,
                (res or {}).get("scene_id"),
            )
        else:
            logging.warning(
                "لم تُطلَق معالجة صور الحقل %s (%s): %s · %s",
                field_id,
                reason,
                status,
                (res or {}).get("note_ar") or (res or {}).get("error"),
            )
    except Exception as e:  # noqa: BLE001 — أفضل-جهد
        logging.warning(
            "تعذّر إطلاق معالجة الصور المُستهدَفة للحقل %s (%s): %s",
            field_id,
            reason,
            type(e).__name__,
        )
