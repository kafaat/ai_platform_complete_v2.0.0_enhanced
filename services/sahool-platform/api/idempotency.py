"""idempotency لنقاط الكتابة: مفتاح `Idempotency-Key` وسجلّ الأوامر.

نُقل من `api/main.py` كما هو، ويُعاد تصديره هناك لأنّ الراوترات تستورده من `api.main`.
وأُضيف هنا شرطُ المستأجر: صفٌّ مخزَّن لمستأجرٍ آخر لا يُعاد ناتجه أبداً.

عقد الخادم (D4، 2026-10-27):

* **المفتاح مربوطٌ بالمستأجر ونوع العمليّة.** صفٌّ لمستأجرٍ آخر، أو لنوع عمليّةٍ آخر
  (`command_type`)، لا يُعاد ناتجه ولا يُنفَّذ العمل؛ الردّ 409 ``payload_mismatch``.
  والوصول إلى الناتج المخزَّن يمرّ أوّلاً بترخيص المسار نفسه (``require_permission``).
* **البصمة من تمثيلٍ موحَّد للحمولة المؤثّرة** (`request_digest`): JSON بمفاتيح مرتّبة
  لنموذج الطلب بعد التحقّق (القيم الافتراضيّة مُطبَّقة)، فترتيب مفاتيح JSON لا يصنع تعارضاً.
  **وهي إلزاميّة** في ``_idempotent`` (T6، 2026-11-01): كان تمريرها اختياريّاً فأعادت المواضع
  التي لا تمرّرها ناتجَ الطلب الأوّل لجسمٍ مختلف (أمر صمّام V2 أعاد ناتج V1 بلا تنفيذ).
  تُخزَّن في ``commands.payload`` (لا عمود جديد)؛ والمسار/الطريقة مربوطان بـ``command_type``
  وبمعاملات المسار في ``scope``. صفٌّ قديم بلا بصمة ⇒ 409 ``payload_mismatch`` (لا يُثبَت التطابق).
* **الأمر والتغيير في معاملة PostgreSQL واحدة:** `_idempotent` يُستدعى داخل
  ``tenant_connection`` فيُدرَج صفّ الأمر ويُنفَّذ العمل ويُسجَّل الناتج على الاتّصال
  نفسه؛ فشل العمل يُرجِع الثلاثة معاً. أثرٌ خارج القاعدة (HTTP/طابور) لا تشمله المعاملة
  ويحتاج ضمانه الخاصّ.
* **409 بسببٍ ثابت** في ``detail.reason``: ``payload_mismatch`` (المفتاح نفسه لحمولةٍ أو
  عمليّةٍ أو مستأجرٍ آخر) · ``in_progress`` (الأصل لم يكتمل) · ``retention_expired``
  (انقضت مدّة الاحتفاظ). ونصّ ``message_ar`` لا يدفع أبداً إلى إنشاءٍ بمفتاحٍ جديد.
* **مدّة الاحتفاظ:** يُعاد الناتج المخزَّن ``SAHOOL_IDEMPOTENCY_RETENTION_DAYS`` يوماً
  (الافتراضيّ 30) من إنشاء الأمر. بعدها يُردّ 409 ``retention_expired``: لا يُعاد الناتج
  (قد يكون المورد تغيّر) **ولا يُنفَّذ العمل ثانيةً**، والعميل يُصالِح بقراءة الموارد. صفوف
  ``commands`` لا تُحذف (لا مهمّة تنظيف في المنصّة)، وبقاء الصفّ هو ما يمنع التنفيذ المكرّر
  بعد المدّة؛ حذفُها يدويّاً يُعيد فتح المفتاح للتنفيذ.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Header, HTTPException

#: أسباب 409 الثابتة — يقرؤها المستهلك (الموبايل) بدل نصّ الرسالة.
REASON_PAYLOAD_MISMATCH = "payload_mismatch"
REASON_IN_PROGRESS = "in_progress"
REASON_RETENTION_EXPIRED = "retention_expired"

DEFAULT_RETENTION_DAYS = 30

_MSG_PAYLOAD_MISMATCH = (
    "هذه العملية أُرسلت سابقاً بنفس المعرّف. استعِد نتيجة المحاولة السابقة أولاً، ولا تُنشئ سجلاً جديداً."
)
_MSG_IN_PROGRESS = (
    "المحاولة السابقة بنفس المعرّف ما زالت قيد المعالجة — تحقّق منها لاحقاً بالمعرّف نفسه."
)
_MSG_RETENTION_EXPIRED = (
    "انقضت مدّة الاحتفاظ بنتيجة هذه العملية على الخادم. لم تُنفَّذ ثانيةً — راجع السجلّات "
    "القائمة لمطابقة النتيجة، ولا تُنشئ سجلاً جديداً."
)


#: How long a request waits for a lock whose holder may be waiting for the owner of tasks.
LOCK_WAIT_S = 2


class WriteInProgress(HTTPException):
    """503: another request held the lock for ``LOCK_WAIT_S``; nothing was written, try again."""

    def __init__(self):
        super().__init__(
            503,
            {
                "reason_code": "write_in_progress",
                "message_ar": "طلب آخر يكتب على هذا الحقل الآن؛ لم يُحفَظ شيء، أعد المحاولة بعد لحظات.",
            },
            headers={"Retry-After": str(LOCK_WAIT_S)},
        )


@asynccontextmanager
async def short_lock_waits(conn) -> AsyncIterator[None]:
    """Inside, a statement waits at most ``LOCK_WAIT_S`` for each lock it asks for, its triggers'
    locks too, else :class:`WriteInProgress`. A waiter holds a pool connection, so an unbounded
    wait behind a slow owner stops requests that have nothing to do with it. Needs an open
    transaction, which the refusal must end; ``take_lock`` inside it ends the limit early.
    """
    await conn.execute(f"SET LOCAL lock_timeout = '{LOCK_WAIT_S}s'")
    try:
        yield
    except Exception as exc:
        if getattr(exc, "sqlstate", None) != "55P03":  # lock_not_available
            raise
        raise WriteInProgress() from None
    await conn.execute("SET LOCAL lock_timeout TO DEFAULT")


@asynccontextmanager
async def conflict_means_try_again() -> AsyncIterator[None]:
    """Around a whole transaction: a lock refused at once (55P03) or a deadlock that PostgreSQL ended
    here (40P01) is :class:`WriteInProgress`, not a fault. Either way nothing was written."""
    try:
        yield
    except Exception as exc:
        if getattr(exc, "sqlstate", None) not in ("55P03", "40P01"):
            raise
        raise WriteInProgress() from exc


async def take_lock(conn, sql: str, *args) -> None:
    """Run the locking statement ``sql`` under :func:`short_lock_waits`. Other statements keep
    their own limit."""
    from shared.owner_calls import owner_db

    async with short_lock_waits(conn):
        # PostgreSQL requires UPDATE privileges for row locks, including FOR KEY SHARE.
        executor = owner_db(conn) if "FROM fields " in sql else conn
        await executor.execute(sql, *args)


def retention_days() -> int:
    """مدّة إعادة الناتج المخزَّن بالأيّام (``SAHOOL_IDEMPOTENCY_RETENTION_DAYS``، ≥ 1)."""
    raw = os.getenv("SAHOOL_IDEMPOTENCY_RETENTION_DAYS", "")
    try:
        days = int(raw) if raw.strip() else DEFAULT_RETENTION_DAYS
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    return max(days, 1)


def _now() -> datetime:
    return datetime.now(UTC)


def request_digest(effective_payload) -> str:
    """بصمة SHA-256 لتمثيلٍ موحَّد (JSON بمفاتيح مرتّبة) للحمولة المؤثّرة.

    التسلسل نفسه الذي خزّنته جداول الريّ منذ UI-M2، فالبصمات المخزَّنة قبله تبقى مطابقة.
    """
    canonical = json.dumps(effective_payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def evidence_request_id(producer: str, digest: str) -> str:
    """Stable replay identity for a producer's evidence, independent of commands.command_id."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{producer}:{digest}"))


def _explicit_defaults(model) -> list[str]:
    """الحقول المُرسَلة صراحةً بقيمةٍ تساوي افتراضيّها — وحدها لا يُفرّقها ``model_dump`` عن الغائبة."""
    fields = type(model).model_fields
    explicit = []
    for name in model.model_fields_set:
        info = fields.get(name)
        if info is None or info.is_required():
            continue
        if getattr(model, name) == info.get_default(call_default_factory=True):
            explicit.append(name)
    return sorted(explicit)


def model_digest(model, scope=None) -> str:
    """بصمة نموذج الطلب بعد التحقّق؛ و``scope`` (مثل حقل المسار) جزءٌ من الحمولة المؤثّرة.

    نموذجٌ دلالتُه جزئيّة (PATCH يكتب ``model_fields_set`` وحده) يُعلن
    ``IDEMPOTENCY_DIGEST_PRESENCE = True``، فتدخل البصمةَ أسماءُ الحقول المُرسَلة صراحةً
    بقيمتها الافتراضيّة: ``{"name":"x"}`` يُبقي ``soil_ph`` و``{"name":"x","soil_ph":null}``
    يمسحه، و``model_dump()`` يُخرجهما متطابقَين (مراجعة PR #1324). تُضاف فقط حين توجد،
    فجسمٌ بلا قيمةٍ افتراضيّة صريحة — ونماذج الإنشاء كلّها — تبقى ببصمتها المخزَّنة سابقاً.
    """
    effective = model.model_dump(mode="json")
    if getattr(type(model), "IDEMPOTENCY_DIGEST_PRESENCE", False):
        explicit = _explicit_defaults(model)
        if explicit:
            effective = {"request": effective, "explicit_defaults": explicit}
    return request_digest(effective if scope is None else {"scope": scope, "request": effective})


def _conflict(reason: str, message_ar: str, **extra) -> HTTPException:
    detail = {"code": "idempotency_conflict", "reason": reason, "message_ar": message_ar}
    detail.update(extra)
    return HTTPException(status_code=409, detail=detail)


def _same_tenant(stored, requested) -> bool:
    """مقارنة معرّفَي مستأجر بصيغتهما القانونيّة (UUID)، لا بنصّهما الحرفيّ."""
    try:
        return uuid.UUID(str(stored)) == uuid.UUID(str(requested))
    except ValueError:
        return str(stored) == str(requested)


# ─── idempotency لنقاط الموبايل (إعادات offline لا تُكرّر الكتابة) ──────────────
# الموبايل قد يُعيد POST نفسه (شبكة ضعيفة/مزامنة batch بعد انقطاع). بمفتاح
# Idempotency-Key (UUID) يُسجَّل الأمر مرّة واحدة في جدول commands؛ الإعادة تُعيد
# النتيجة المخزّنة بلا إعادة تنفيذ. كلّ شيء داخل معاملة tenant_connection (RLS +
# ذرّيّة): فشل العمل ⇒ ارتداد كامل (بما فيه أثر الأمر) ⇒ إعادة آمنة. بلا مفتاح ⇒
# تنفيذ عاديّ (توافق خلفيّ كامل — لا يتغيّر سلوك العملاء القائمين).
def _idem_key(idempotency_key: str | None = Header(None, alias="Idempotency-Key")) -> str | None:
    """يستخرج مفتاح الإيدمبوتنسي (UUID) ويتحقّق من شكله.

    فارغ/مسافات ⇒ يُعامَل كغياب (None، تنفيذ عاديّ)؛ قيمة غير فارغة غير صالحة ⇒ 400
    (لا تضيع idempotency بصمت لمفتاح مُشوَّه). يُعيد المفتاح بعد strip.
    """
    if idempotency_key is None:
        return None
    key = idempotency_key.strip()
    if not key:
        return None
    try:
        uuid.UUID(key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Idempotency-Key يجب أن يكون UUID") from e
    return key


async def _idempotent(
    store,
    command_id,
    do_work,
    *,
    command_type,
    actor_id,
    tenant_id,
    payload,
    request_digest,
    present_replay: Callable[[Any], Awaitable[Any]] | None = None,
    source=None,
):
    """منطق idempotency نقيّ (store مُحقَن ⇒ قابل للاختبار). يُرجِع نتيجة العمل (JSON).

    ``request_digest`` إلزاميّ (بصمة الحمولة المؤثّرة، انظر ``model_digest``): يُخزَّن مع
    الأمر، والإعادة بالمفتاح نفسه وبصمةٍ أخرى ⇒ 409 ``payload_mismatch`` لا ناتج الأوّل.

    أوّل مرّة: يُدرِج الأمر، ينفّذ do_work، يسجّل النتيجة. الإعادة الناجحة: يُعيد
    النتيجة المخزّنة بلا تنفيذ. الإعادة بينما الأصل قيد المعالجة/فشل: 409 ``in_progress``؛
    مستأجر/نوع/بصمة مختلفة: 409 ``payload_mismatch``؛ بعد مدّة الاحتفاظ: 409
    ``retention_expired`` (انظر عقد الوحدة أعلاه).

    يستدعى ``present_replay`` قبل عرض النتيجة المخزّنة لتطبيق صلاحيات المورد الحالية.

    قيد تصميميّ مهمّ: يجب استدعاؤه **داخل معاملة تَرتدّ عند الفشل** (مثل
    tenant_connection). الاعتماد على الارتداد هو ما يجعله سليماً: فشل do_work ⇒
    ارتداد إدراج الأمر أيضاً ⇒ لا أمر «pending» يتيم، والإعادة اللاحقة تُنفَّذ من
    جديد بأمان (لا تعلّق على 409 أبديّ). لذا لا نُعلّم processing/failed صراحةً —
    الارتداد يتكفّل، والتعليم داخل المعاملة سيُرتَدّ بلا فائدة. لا تستخدمه خارج معاملة.
    """
    from api.command_store import Command, CommandSource, CommandStatus

    # بلا بصمة لا يمكن تمييز الإعادة الصادقة من إعادة استعمال المفتاح ⇒ خطأ برمجيّ لا تخمين.
    if not isinstance(request_digest, str) or not request_digest.strip():
        raise ValueError("_idempotent: request_digest إلزاميّ (بصمة الحمولة المؤثّرة)")
    stored_payload = dict(payload or {})
    if stored_payload.setdefault("request_digest", request_digest) != request_digest:
        raise ValueError("_idempotent: payload.request_digest يخالف request_digest")

    cmd = Command.new(
        command_type,
        actor_id,
        tenant_id,
        stored_payload,
        source=CommandSource.MOBILE if source is None else CommandSource(source),
        command_id=command_id,
    )
    if await store.insert(cmd):  # أُدرِج الآن ⇒ تنفيذ أوّل
        result = await do_work()
        await store.mark_succeeded(command_id, result)
        return result
    existing = await store.get(command_id)  # موجود مسبقاً
    # المفتاح فريدٌ عبر كلّ المستأجرين (`commands.command_id` مفتاح أساسيّ). تحت دورٍ
    # مقيّد يُخفي RLS صفَّ غيرك فيصل `None` — ولا تفسير آخر له، فالمعاملة المرتدّة كانت
    # ستُبقي الإدراج ناجحاً. وتحت دورٍ يتجاوز RLS يصل الصفّ نفسه. في الحالتين: لا ناتج،
    # ولا «أعد المحاولة» لمفتاحٍ لن يصير لك، والرسالة رسالة تعارض الحمولة
    # (PLATFORM-IDEMPOTENCY-STORE-NOT-TENANT-BOUND-01).
    if existing is None or not _same_tenant(existing.tenant_id, tenant_id):
        raise _conflict(REASON_PAYLOAD_MISMATCH, _MSG_PAYLOAD_MISMATCH)
    # D4: المفتاح مربوطٌ بنوع العمليّة أيضاً — مفتاح «إنشاء حقل» لا يُعيد ناتجه لـ«إنشاء موسم».
    # A command key is not a bearer token. Preserve existing digests and compare
    # the authenticated actor already stored on every command before any replay.
    if existing.command_type != command_type or str(existing.actor_id) != str(actor_id):
        raise _conflict(REASON_PAYLOAD_MISMATCH, _MSG_PAYLOAD_MISMATCH)
    # U06/T6: البصمة تُقارَن دائماً؛ صفٌّ قديم بلا بصمة لا يُعامَل إعادةً صادقة (Copilot #1001).
    stored = (existing.payload or {}).get("request_digest")
    if stored is None or stored != request_digest:
        raise _conflict(REASON_PAYLOAD_MISMATCH, _MSG_PAYLOAD_MISMATCH)
    if existing.status != CommandStatus.SUCCEEDED:
        raise _conflict(REASON_IN_PROGRESS, _MSG_IN_PROGRESS)
    days = retention_days()
    created = existing.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)  # TIMESTAMPTZ يصل واعياً؛ الساذج يُقرأ UTC
    if created is not None and _now() - created > timedelta(days=days):
        # بعد المدّة: لا ناتج قديم ولا تنفيذ ثانٍ — مصالحةٌ لا إنشاء (R13).
        raise _conflict(REASON_RETENTION_EXPIRED, _MSG_RETENTION_EXPIRED, retention_days=days)
    if present_replay is not None:
        return await present_replay(existing.result)
    return existing.result  # نتيجة مخزّنة — لا إعادة تنفيذ (idempotent)


# ────────────────────────────────────────────────────────────────────────────
# A missing or temporarily unavailable owner may never supply a positive proof.
# ────────────────────────────────────────────────────────────────────────────


async def read_optional(conn, source, limitations, reader, *args, **kwargs):
    """Keep a failed optional statement out of the transaction issuing the receipt.

    Only local timeouts, canceled statements and busy locks degrade. Privilege errors,
    cancellation of the request, scope conflicts and lost transactions must propagate.
    """
    try:
        async with conn.transaction():
            async with asyncio.timeout(2):
                return await reader(conn, *args, **kwargs)
    except Exception as exc:
        if not isinstance(exc, TimeoutError) and getattr(exc, "sqlstate", None) not in {
            "57014",
            "55P03",
        }:
            raise
        logging.warning("Timed out reading recommendation source %s", source)
        limitations.append(source + "_unavailable")
        return None
