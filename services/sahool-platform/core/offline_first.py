"""
sahool_core.offline_first
===========================
البنية الصريحة للعمل بدون اتصال شبكي — تجسيد ما هو ضمني.

الفجوة المُسدّاة من تحليل AI Ag Template:
  "Edge Devices → Gateway → Cloud Streaming" يفترض connectivity مستمرّة.
  السياق اليمني: إنترنت متقطّع، الكهرباء أحياناً، المزارع في
  مناطق نائية. النواة كلها pure-Python (التدقيق الآلي أثبت)،
  لكن لا توثيق صريح ولا آلية sync queue.

النمط الفلسفي المتبنّى:
  • offline as default: النظام يعمل كاملاً بلا شبكة
  • online as enhancement: الشبكة تُغني، لا تُحدّد
  • sync explicit: عند توفّر الاتصال، queue يُفرَّغ صراحةً
  • conflict-aware: ما يحدث لو نفس البيانات أُدخلت في offline ثمّ من مصدر آخر؟

التمييز عن الأنظمة الغربية:
  Cropwise/FieldView يفترضون 24/7 cloud streaming.
  سهول يفترض sync حين الاتصال يأتي.

المبادئ المحفوظة:
  • صفر اختراع: queue ينتظر sync، لا "افتراض" أنّ الشبكة موجودة
  • شفّافية: كل عملية معلّقة لها reason_ar
  • Tenant isolation: كل tenant عنده queue منفصل
  • Pure functions: لا I/O فعلي، tests يكفي in-memory

التكامل:
  ← يستخدمه api_adapter لـsync حين عودة الاتصال
  ← يستخدمه recommendation_bridge لـcaching النتائج
  ← يستخدمه source_of_truth لـconflict resolution
  → يُغذّي farm_memory بأحداث pending sync

ما لم يُبنَ هنا (مُؤجَّل بمبرّر):
  • الاتصال الفعلي بالشبكة (طبقة خارجية)
  • SQLite/IndexedDB embedded storage (في الواجهة)
  • Background sync workers (يحتاج runtime محدّد)
  → هذه wrappers خفيفة فوق ما يُبنى هنا
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum


def parse_operation_timestamp(value: object) -> datetime | None:
    """Compare stored legacy UTC and offset-aware timestamps as the same instant.

    Legacy producers used utcnow(), so a timestamp without an offset is UTC,
    never the host timezone. Unknown values stay unknown (no data deletion).
    """
    if not isinstance(value, str) or len(value) < 19 or value[10] != "T":
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


class SyncStatus(str, Enum):
    """حالة عملية معلّقة للـsync."""

    QUEUED = "queued"  # تنتظر sync
    SYNCING = "syncing"  # قيد المزامنة
    SYNCED = "synced"  # تمّت بنجاح
    FAILED = "failed"  # فشلت (سبب صريح)
    SUPERSEDED = "superseded"  # حلّت محلّها عملية أحدث
    CONFLICTED = "conflicted"  # تضارب مع server data


class OperationKind(str, Enum):
    """أنواع العمليات القابلة للـqueue.

    القيم القديمة محفوظة بقيمها النصّيّة كما هي (لا كسر للعقد ولا للبيانات
    المُخزّنة سلفاً). الإضافات تُعدِّد العمليّات القابلة للإنشاء offline التي
    تقبلها/تُرسلها مسارات المنصّة فعليّاً (تدقيق ‎api/routers/*‎)، فيتّسع
    التعداد ليطابق ما يُرسله العميل بدل رفضه بـ400.
    """

    # ── قيم أصليّة (محفوظة — لا تُغيَّر قيمها النصّيّة) ──────────────────
    OBSERVATION_CREATE = "observation_create"
    ACTIVITY_COMPLETE = "activity_complete"
    ACTIVITY_SKIP = "activity_skip"
    RECOMMENDATION_REQUEST = "recommendation_request"
    CALIBRATION_RECORD = "calibration_record"

    # ── توسيع: عمليّات mutating أخرى يُنشئها العميل offline ───────────
    TASK_UPDATE = "task_update"  # PATCH /api/v1/tasks/{id} (إكمال/تأجيل مهمّة)
    DECISION_RECORD = "decision_record"  # POST /api/v1/decision/record
    OUTCOME_RECORD = "outcome_record"  # POST /api/v1/outcome/record|measure
    IRRIGATION_PLAN = "irrigation_plan"  # POST /api/v1/irrigation-plan
    HARVEST_LOT_CREATE = "harvest_lot_create"  # POST /api/v1/harvest-lots
    RECOMMENDATION_OUTCOME = "recommendation_outcome"  # POST …/recommendations/outcomes
    SOIL_LAB_TEST = "soil_lab_test"  # نتيجة مختبر تربة تُسجَّل ميدانيّاً
    PHOTO_UPLOAD = "photo_upload"  # رفع صورة حقل ملتقطة offline


@dataclass
class PendingOperation:
    """عملية تنتظر sync. خفيفة، self-contained."""

    op_id: str  # UUID داخلي
    tenant_id: str
    kind: OperationKind
    payload: dict
    created_at: str  # ISO، حين أُنشئت offline
    user_id: str  # من أنشأها
    status: SyncStatus = SyncStatus.QUEUED
    retry_count: int = 0
    last_attempt_at: str | None = None
    last_error: str | None = None
    synced_at: str | None = None
    conflict_with: str | None = None  # op_id آخر إن تضارب
    client_device_id: str | None = None  # Sync client, independent of a probe in the payload


@dataclass
class SyncResult:
    """نتيجة دورة sync كاملة."""

    total_pending: int
    synced_count: int
    failed_count: int
    conflicted_count: int
    superseded_count: int
    duration_ms: float
    reason_ar: str


# ─── Queue Management (per-tenant) ───────────────────────────────


class OfflineQueue:
    """طابور عمليّات معلّقة. multi-tenant by design.

    قواعد ذهبية:
      • كل tenant عنده queue منفصل (isolation تامّ)
      • العمليات تُنفَّذ بترتيب الإنشاء (FIFO)
      • العمليات المتعلّقة (مثل observation ثمّ recommendation عليها)
        تُحفظ في الترتيب الصحيح
      • Superseded: لو عمليّة لاحقة تُغيّر نفس الكيان، الأقدم تُلغى
    """

    def __init__(self, max_per_tenant: int = 1000):
        self.max_per_tenant = max_per_tenant
        # tenant_id → deque[PendingOperation]
        self._queues: dict[str, deque] = defaultdict(lambda: deque(maxlen=max_per_tenant))

    def enqueue(self, op: PendingOperation) -> bool:
        """يضيف عملية للـqueue. يرفض إن تجاوز الحدّ.

        عند الامتلاء، يُفرّغ أوّلاً العمليّات المنتهية (SYNCED/SUPERSEDED/FAILED)
        ليحرّر السعة فور تصريف الطابور دون تعطيل الاحتفاظ التدقيقيّ قبل الامتلاء.
        """
        q = self._queues[op.tenant_id]
        if len(q) >= self.max_per_tenant:
            active = deque(
                (
                    item
                    for item in q
                    if item.status
                    not in (SyncStatus.SYNCED, SyncStatus.SUPERSEDED, SyncStatus.FAILED)
                ),
                maxlen=self.max_per_tenant,
            )
            self._queues[op.tenant_id] = active
            q = active
        if len(q) >= self.max_per_tenant:
            return False
        q.append(op)
        return True

    def find_operation(self, tenant_id: str, op_id: str) -> PendingOperation | None:
        """يبحث عن عمليّة قائمة في طابور المستأجر وفق op_id."""
        q = self._queues.get(tenant_id)
        if not q:
            return None
        for op in q:
            if op.op_id == op_id:
                return op
        return None

    def peek_pending(self, tenant_id: str, limit: int = 100) -> list[PendingOperation]:
        """يعرض العمليات المعلّقة دون إخراجها."""
        q = self._queues.get(tenant_id)
        if not q:
            return []
        return [op for op in q if op.status == SyncStatus.QUEUED][:limit]

    def operations(self, tenant_id: str, user_id: str | None = None) -> list[PendingOperation]:
        """كلّ عمليّات المستأجر، أو عمليّات ``user_id`` وحده إن ذُكر."""
        q = self._queues.get(tenant_id) or ()
        return [op for op in q if user_id is None or str(op.user_id) == str(user_id)]

    def queue_size(self, tenant_id: str, user_id: str | None = None) -> int:
        return len(self.operations(tenant_id, user_id))

    def total_pending(self, tenant_id: str, user_id: str | None = None) -> int:
        return sum(op.status == SyncStatus.QUEUED for op in self.operations(tenant_id, user_id))

    def mark_status(
        self, tenant_id: str, op_id: str, status: SyncStatus, error: str | None = None
    ) -> bool:
        """يحدّث حالة عمليّة معيّنة."""
        q = self._queues.get(tenant_id, deque())
        for op in q:
            if op.op_id == op_id:
                op.status = status
                op.last_attempt_at = datetime.now(UTC).isoformat()
                if error:
                    op.last_error = error
                    op.retry_count += 1
                if status == SyncStatus.SYNCED:
                    op.synced_at = datetime.now(UTC).isoformat()
                return True
        return False

    def discard(self, tenant_id: str, refused: PendingOperation) -> None:
        """يُخرج عمليّة رُفض معرّفها، هي نفسها: صاحبُ المعرّف قد يكون أدخل عمليّته به بعدها."""
        q = self._queues.get(tenant_id) or ()
        self._queues[tenant_id] = deque(
            (op for op in q if op is not refused), maxlen=self.max_per_tenant
        )

    def clear_synced(self, tenant_id: str, older_than_hours: int = 24) -> int:
        """ينظّف العمليّات المُنجزة. retention للـaudit."""
        cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
        q = self._queues.get(tenant_id)
        if not q:
            return 0
        before = len(q)
        # rebuild deque بدون العمليّات المُتقادمة
        kept = deque(
            (
                op
                for op in q
                if not (
                    op.status == SyncStatus.SYNCED
                    and (stamp := parse_operation_timestamp(op.synced_at)) is not None
                    and stamp < cutoff
                )
            ),
            maxlen=self.max_per_tenant,
        )
        self._queues[tenant_id] = kept
        return before - len(kept)

    def reset(self, tenant_id: str | None = None) -> None:
        """إعادة تعيين (للاختبارات)."""
        if tenant_id:
            self._queues.pop(tenant_id, None)
        else:
            self._queues.clear()


# ─── Supersession Logic ──────────────────────────────────────────


def detect_superseded(
    queue: list[PendingOperation],
) -> list[tuple[str, str]]:
    """يكشف العمليات التي حلّت محلّها أخرى.

    قاعدة: لو عمليّتان لنفس الشخص من نفس النوع على نفس الكيان (field_id, observable_id)،
    تنتمي القراءات إلى الجهاز نفسه، أو تكون كلتاهما يدويتين. ما سجّله شخص آخر سجلّ مستقلّ.

    يُرجع [(op_id_old, op_id_new), ...]
    """
    superseded_pairs: list[tuple[str, str]] = []

    # نمرّ على activity_complete مثلاً، لنفس activity_id
    # Keep manual observations independent from readings made by each device.
    by_key: dict[tuple, str] = {}
    for op in queue:
        if op.status != SyncStatus.QUEUED:
            continue
        if op.kind == OperationKind.OBSERVATION_CREATE:
            fid = op.payload.get("field_id")
            oid = op.payload.get("observable_id")
            if not isinstance(fid, (str, int, float)) or not isinstance(oid, (str, int, float)):
                continue
            raw_ts = op.payload.get("measured_at")
            ts_key = raw_ts if isinstance(raw_ts, (str, int, float)) else ""
            device_id = op.payload.get("device_id")
            if "device_id" in op.payload and (
                not isinstance(device_id, str)
                or not device_id.strip()
                or parse_operation_timestamp(raw_ts) is None
            ):
                # An ambiguous source or time cannot establish that a reading corrects another.
                continue
            source = op.payload.get("source", "manual")
            if not isinstance(source, str) or source not in (
                "manual",
                "sensor",
                "lab",
                "satellite",
            ):
                continue
            if source == "sensor" and device_id is None:
                continue
            client = op.client_device_id
            if client is not None and (
                not isinstance(client, str)
                or not client.strip()
                or parse_operation_timestamp(raw_ts) is None
            ):
                continue
            key = (op.tenant_id, op.user_id, op.kind, fid, oid, ts_key, source, device_id, client)
        else:
            fid = op.payload.get("field_id")
            eid = op.payload.get("activity_id") or op.payload.get("observable_id")
            if not isinstance(fid, (str, int, float)) or not isinstance(eid, (str, int, float)):
                continue
            key = (op.tenant_id, op.user_id, op.kind, fid, eid)
        prev = by_key.get(key)
        if prev:
            superseded_pairs.append((prev, op.op_id))
        by_key[key] = op.op_id

    return superseded_pairs


def apply_supersession(
    queue: OfflineQueue,
    tenant_id: str,
) -> int:
    """يطبّق supersession آلياً. يُرجع عدد العمليات المُلغاة."""
    pending = queue.peek_pending(tenant_id, limit=10000)
    pairs = detect_superseded(pending)
    count = 0
    for old_id, new_id in pairs:
        if queue.mark_status(tenant_id, old_id, SyncStatus.SUPERSEDED, error=f"حلّت محلّها {new_id}"):
            count += 1
    return count


# ─── Sync Cycle ──────────────────────────────────────────────────


def sync_cycle(
    queue: OfflineQueue,
    tenant_id: str,
    *,
    sync_handler,  # callable(op: PendingOperation) -> bool
    max_batch: int = 50,
) -> SyncResult:
    """ينفّذ دورة sync واحدة.

    sync_handler: دالّة يُمرّرها المستدعي (تتولّى الـHTTP الفعلي).
    Pure function: ECP لا يقرّر شيئاً في الشبكة، فقط يدير الـqueue.

    قاعدة ذهبية: لو الـhandler رفع exception، تُعتبر العمليّة FAILED
    لكنّها تبقى في الـqueue للمحاولة لاحقاً (لا تُحذف).
    """
    start = datetime.now(UTC)
    # ١. طبّق supersession أوّلاً (لا نُرسل عمليّات قديمة بلا داعٍ)
    superseded_now = apply_supersession(queue, tenant_id)

    # ٢. خذ الـpending الفعلية
    pending = queue.peek_pending(tenant_id, limit=max_batch)

    synced = 0
    failed = 0
    conflicted = 0

    for op in pending:
        queue.mark_status(tenant_id, op.op_id, SyncStatus.SYNCING)
        try:
            success = sync_handler(op)
            if success:
                queue.mark_status(tenant_id, op.op_id, SyncStatus.SYNCED)
                synced += 1
            else:
                queue.mark_status(
                    tenant_id, op.op_id, SyncStatus.FAILED, error="handler returned False"
                )
                failed += 1
        except Exception as e:
            err_msg = str(e)[:200]
            # تمييز conflict عن failure عادي
            if "conflict" in err_msg.lower() or "duplicate" in err_msg.lower():
                queue.mark_status(tenant_id, op.op_id, SyncStatus.CONFLICTED, error=err_msg)
                conflicted += 1
            else:
                queue.mark_status(tenant_id, op.op_id, SyncStatus.FAILED, error=err_msg)
                failed += 1

    duration = (datetime.now(UTC) - start).total_seconds() * 1000

    total = len(pending)
    if total == 0:
        reason = "✅ لا عمليّات معلّقة للـsync"
    elif failed == 0 and conflicted == 0:
        reason = f"✅ {synced} عمليّة sync بنجاح"
    elif conflicted > 0:
        reason = f"⚠️ {synced} sync، {conflicted} تضارب يحتاج مراجعة، {failed} فشل"
    else:
        reason = f"⚠️ {synced} sync، {failed} فشل (سيُعاد لاحقاً)"

    if superseded_now > 0:
        reason += f" (+{superseded_now} عمليّة مُلغاة بـsupersession)"

    return SyncResult(
        total_pending=total,
        synced_count=synced,
        failed_count=failed,
        conflicted_count=conflicted,
        superseded_count=superseded_now,
        duration_ms=round(duration, 2),
        reason_ar=reason,
    )


# ─── Offline-Aware Helpers للـClient ──────────────────────────────


@dataclass
class ConnectivityState:
    """حالة الاتصال الحالية — يضبطها client بناءً على ping أو network event."""

    is_online: bool
    last_check_at: str
    consecutive_failures: int = 0
    reason_ar: str = ""


def record_operation_offline(
    queue: OfflineQueue,
    *,
    tenant_id: str,
    user_id: str,
    kind: OperationKind,
    payload: dict,
    client_device_id: str | None = None,
) -> PendingOperation:
    """يسجّل عملية أثناء الـoffline. النواة المُوصى بها للـclient.

    التطبيق:
      • client يفحص ConnectivityState
      • لو offline: يستدعي record_operation_offline
      • لو online: يستدعي API مباشرة، fallback لـoffline عند فشل
    """
    import uuid as uuid_mod

    op = PendingOperation(
        op_id=str(uuid_mod.uuid4()),
        tenant_id=tenant_id,
        user_id=user_id,
        kind=kind,
        payload=payload,
        client_device_id=client_device_id,
        created_at=datetime.now(UTC).isoformat(),
    )
    if not queue.enqueue(op):
        op.status = SyncStatus.FAILED
        op.last_error = "offline_queue_full"
    return op


def queue_summary(queue: OfflineQueue, tenant_id: str, user_id: str | None = None) -> dict:
    """ملخّص الـqueue لـtenant، أو لعمليّات ``user_id`` وحده. للواجهة وللتشخيص."""
    q = queue.operations(tenant_id, user_id)
    by_status: dict = defaultdict(int)
    by_kind: dict = defaultdict(int)
    for op in q:
        by_status[op.status.value] += 1
        by_kind[getattr(op.kind, "value", op.kind)] += 1  # field.update نصّ لا عضو تعداد

    return {
        "tenant_id": tenant_id,
        "total_in_queue": len(q),
        "by_status": dict(by_status),
        "by_kind": dict(by_kind),
        "summary_ar": (
            f"queue: {len(q)} عمليّة، "
            f"{by_status.get('queued', 0)} منها معلّقة للـsync، "
            f"{by_status.get('failed', 0)} فشلت، "
            f"{by_status.get('conflicted', 0)} تحتاج مراجعة"
        ),
    }
