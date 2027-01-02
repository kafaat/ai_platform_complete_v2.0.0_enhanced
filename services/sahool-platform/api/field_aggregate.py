"""api/field_aggregate.py — حدّ كتابة موحّد للحقل (Field Aggregate Root، P2).

المرحلة ٣ من خارطة ما بعد التشغيل: مصدر حقيقة واحد لكتابة الحقل وما يتفرّع عنه
(موسم/نشاط)، فتمرّ التغييرات عبر مسار موحّد:

    Command → FieldAggregate (تحقّق الـinvariants) → (تغيير حالة + أحداث) ذرّيّاً

هذه **الشريحة الأولى التدريجيّة غير الكاسرة**:
  • النواة النقيّة `FieldAggregate` (بلا I/O) — تأخذ لقطة حالة، تُرجِع الأحداث
    المقصودة أو ترفع `FieldInvariantError`. قابلة للاختبار offline بالكامل.
  • معالِجات أوامر تُسجَّل على `CommandDispatcher` القائم (`command_store.py`)،
    مُحقَّنة بمنفذَي (تحميل الحالة + تطبيق ذرّيّ يكتب الحالة ويُصدِر الأحداث معاً)
    فتُختبَر بمتجر ومنافذ وهميّة.

⚠ هذا التعريف **مطابِق لسلوك endpoints الإنتاج الحيّة** (مصدر الحقيقة:
`api/routers/fields.py` + المساعِدات في `api/main.py`) — فُصِّل ليكون مواصفةً
أمينةً لها تمهيداً لتوصيله لاحقاً دون تراجع سلوكيّ. توجيه endpoint حيّ فعليّ عبر
هذا المسار = الشريحة التالية (يحتاج اختبار تكامل على قاعدة حيّة — موثَّق في
POST_DEPLOYMENT_ROADMAP المرحلة ٣، خطوة ٣). حتى ذلك يبقى **غير موصول** (لا
يستعمله أيّ endpoint حيّ)، فهذا الملفّ لا يغيّر أيّ سلوك تشغيليّ.

⚠ الـinvariants (مطابِقة لما تفرضه الـendpoints فعليّاً، مكان واحد لا تكرار):
  • إنشاء حقل موجود → 409: يطابق `_persist_field` (تكرار الاسم ⇒ 409
    `duplicate_field_name`). [main.py ~L1093]
  • تحديث/موسم/نشاط على حقل غير موجود → 404: يطابق `_assert_field_in_tenant`
    (و`update_field` يؤكّد الوجود قبل الكتابة). [main.py ~L1498؛ fields.py ~L338]
  • بدء موسم وهناك نشط = **استبدال (supersede) لا رفض**: مطابِق لثابت v44 في
    `create_season` — يُغلق الموسم النشط آليّاً (SEASON_CLOSED بسبب
    `superseded_by_new_season`) ثمّ يُنشئ الجديد (SEASON_CREATED) ضمن معاملة
    واحدة. [fields.py ~L462–533]
  • النواة **نقيّة حتميّة**: لا تكتب القاعدة ولا تُصدِر — تصف الأثر فقط.
  • الأحداث من `EventType` القائم (لا قيم سحريّة)؛ خريطة أحداث النشاط مطابِقة لما
    يُصدِره `create_activity` فعليّاً عبر `_activity_event_type`. [fields.py ~L1085]
  • لا يستبدل المسارات الحاليّة دفعةً واحدة — يُمهِّد لتوجيهها تدريجيّاً.

  ملاحظة حدّ نقاء (honesty): معرّف الموسم الجديد (`season_id`) يُولّده الـendpoint
  (I/O، `ssn_…uuid`) لا النواة. نمرّره عبر `data["season_id"]` كي يتمكّن الأثر من
  الإشارة إليه في `superseded_by`؛ وإن غاب، نُصدِر SEASON_CLOSED **دون** المفتاح
  `superseded_by` ويملؤه منفذ `apply` بعد توليد المعرّف (نفس المعاملة).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, datetime
from enum import Enum
from typing import Any

from api.event_bus import EventType


class FieldCommandType(str, Enum):
    """أنواع أوامر الحقل (أمريّة) — مميَّزة عن أحداثه (الماضية في EventType)."""

    CREATE_FIELD = "field.create"
    UPDATE_FIELD = "field.update"
    START_SEASON = "field.season.start"
    RECORD_ACTIVITY = "field.activity.record"


class FieldInvariantError(Exception):
    """انتهاك invariant للحقل — يحمل رسالة عربيّة ورمز HTTP لترجمته في الـendpoint."""

    def __init__(self, message_ar: str, http_status: int, code: str | None = None, **extra: Any):
        super().__init__(message_ar)
        self.message_ar = message_ar
        self.http_status = http_status
        self.code = code
        self.extra = extra

    def detail(self) -> dict:
        """جسم HTTPException: الرسالة والرمز وما يلزم العميلَ للمصالحة (مثل الصفّ الحاليّ)."""
        return {"message_ar": self.message_ar, "code": self.code, **self.extra}


@dataclass
class FieldState:
    """لقطة حالة الحقل المحمّلة من القاعدة — مدخل نقيّ للـaggregate (لا I/O داخله)."""

    field_id: str
    exists: bool
    has_active_season: bool = False
    active_season_id: str | None = None
    lifecycle_state: str | None = None


@dataclass
class FieldEffect:
    """أثر العمليّة المقصود: الأحداث الواجب إصدارها (type, payload) — لا تغييرٌ مُطبَّق."""

    events: list[tuple[str, dict]] = dc_field(default_factory=list)


def _payload(field_id: str, data: dict) -> dict:
    """payload الحدث: field_id + بقيّة الحقول (دون تكرار field_id)."""
    return {"field_id": field_id, **{k: v for k, v in data.items() if k != "field_id"}}


# خريطة نوع النشاط **المُنفَّذ** (status=done) → حدث عمليّة محدَّد (operation.*). مصدر
# واحد لدلالة أحداث النشاط — يستعمله الـaggregate و(تفويضاً) endpoint النشاط في main.
# صفّ مُخطَّط (planned) أو مُتخطّى (skipped) ليس «بدءاً»: كان المُخطَّط يُصدِر *_STARTED
# فيقرؤه الإسقاط عمليّةً جارية. صار ACTIVITY_RECORDED العامّ وحالته في الحمولة.
_ACTIVITY_OP_EVENT = {
    "planting": EventType.PLANTING_COMPLETED,
    "irrigation": EventType.IRRIGATION_COMPLETED,
    "harvest": EventType.HARVEST_COMPLETED,
    "fertilization": EventType.FERTILIZER_APPLIED,
    "spraying": EventType.PESTICIDE_APPLIED,
}

# انتقالات دورة حياة النشاط المسموحة على الصفّ نفسه (v319، ACTIVITY-LIFECYCLE-CREATE-ONLY-01):
# planned → in_progress → done، وplanned|in_progress → cancelled، وplanned → skipped (قديم).
# done/skipped/cancelled نهائيّة؛ تعديل فعليّات done تصحيحٌ مسجَّل لا انتقال. يطابق
# activities_lifecycle_guard في v319 (القاعدة ترفض ما ترفضه هذه الآلة).
ACTIVITY_TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("planned", "in_progress"),
        ("planned", "done"),
        ("planned", "skipped"),
        ("planned", "cancelled"),
        ("in_progress", "done"),
        ("in_progress", "cancelled"),
    }
)


def activity_event_for(activity_type: str, status: str) -> EventType:
    """يربط نوع النشاط + حالته بحدث عمليّة محدَّد حين done فقط، وإلّا ACTIVITY_RECORDED.

    مصدر واحد للدلالة (لا تكرار): الـaggregate يستعمله مباشرةً، و`main._activity_event_type`
    يفوّض إليه — فيُصدِر المساران الحدثَ نفسه.
    """
    if status != "done":
        return EventType.ACTIVITY_RECORDED
    return _ACTIVITY_OP_EVENT.get(activity_type, EventType.ACTIVITY_RECORDED)


def activity_event_payload(
    field_id: str,
    season_id: str | None,
    activity_type: str,
    status: str,
    scheduled_for: Any = None,
    performed_on: Any = None,
) -> dict:
    """حمولة أحداث النشاط: تحمل تاريخَي الخطّة والتنفيذ (ISO) فيُسقِط الإعادةُ تاريخ
    التنفيذ الحقيقيّ لا زمن تسجيل الحدث (occurred_at)."""

    def _iso(v: Any) -> str | None:
        if v is None:
            return None
        return v.isoformat() if hasattr(v, "isoformat") else str(v)

    return {
        "field_id": field_id,
        "season_id": season_id,
        "activity_type": activity_type,
        "status": status,
        "scheduled_for": _iso(scheduled_for),
        "performed_on": _iso(performed_on),
    }


def check_activity_transition(current: str, target: str) -> bool:
    """يتحقّق من انتقال حالة نشاط: True = طبِّق، False = لا شيء (الحالة نفسها، idempotent).

    أيّ انتقال آخر (done→planned، skipped→done…) يرفع FieldInvariantError(409).
    """
    if current == target:
        return False
    if (current, target) not in ACTIVITY_TRANSITIONS:
        raise FieldInvariantError(
            f"انتقال حالة النشاط غير مسموح: {current} → {target}",
            409,
            "activity_transition_refused",
            current_status=current,
        )
    return True


_ACTUAL_DETAIL_KEYS = (
    ("actual_quantity", "quantity"),
    ("actual_unit", "unit"),
    ("actual_product", "product_name"),
    ("actual_cost", "cost"),
)


def merge_activity_actuals(details: dict | None, actuals: dict) -> dict:
    """يدمج القيم الفعليّة في details بالمفاتيح التي يقرؤها دفتر المدخلات
    (quantity/unit/product_name/cost). القيمة المُخطَّطة المختلفة تُحفَظ planned_<key>
    (مرّة واحدة) فلا يمحو الفعليُّ الخطّة. القيم None تُتجاهَل."""
    merged = dict(details or {})
    for src, key in _ACTUAL_DETAIL_KEYS:
        value = actuals.get(src)
        if value is None:
            continue
        previous = merged.get(key)
        if previous is not None and previous != value and f"planned_{key}" not in merged:
            merged[f"planned_{key}"] = previous
        merged[key] = value
    return merged


# ─── دورة حياة النشاط على صفّه (v319) ─────────────────────────────────────────
# أمر دورة الحياة → الحالة المستهدَفة. «correct» ليس انتقالاً: done يبقى done بنسخةٍ أحدث
# وقيدٍ في سجلّ المدخلات يحمل الفرق.
LIFECYCLE_TARGET: dict[str, str] = {
    "start": "in_progress",
    "complete": "done",
    "skip": "skipped",
    "cancel": "cancelled",
    "correct": "done",
}

_STOCK_EPSILON = 0.0005  # inventory_batches.quantity NUMERIC(14, 3)


def _number(value: Any) -> float | None:
    """رقم من details/actuals (int/float/Decimal)؛ bool وNone والنصّ ليست كمّيّة."""
    from decimal import Decimal

    if isinstance(value, bool) or value is None:
        return None
    return float(value) if isinstance(value, (int, float, Decimal)) else None


def refuse_bad_amounts(details: dict) -> None:
    """كمّيّةٌ أو كلفة سالبة أو NaN أو لا نهائيّة ⇒ 422: السالبةُ كانت تزيد المخزون بدل خصمه."""
    import math

    for key in ("quantity", "cost"):
        value = _number(details.get(key))
        if value is not None and not (math.isfinite(value) and value >= 0):
            raise FieldInvariantError(
                "الكمّيّة والكلفة رقمٌ غير سالب ومحدود", 422, "activity_amount_invalid", field=key
            )


def _delta(new: float | None, old: float | None) -> float | None:
    if new is None and old is None:
        return None
    return round((new or 0.0) - (old or 0.0), 6)


def journal_totals(journal: list | None) -> tuple[float | None, float | None]:
    """مجموع ما استهلكه النشاط من سجلّه: (الكمّيّة، الكلفة). None = لم يُسجَّل رقم."""
    qty = cost = None
    for entry in journal or []:
        q, c = _number(entry.get("quantity_delta")), _number(entry.get("cost_delta"))
        if q is not None:
            qty = (qty or 0.0) + q
        if c is not None:
            cost = (cost or 0.0) + c
    return qty, cost


@dataclass
class ActivityLifecyclePlan:
    """أثر أمر دورة الحياة على الصفّ: الأعمدة المكتوبة وقيد السجلّ وحركة المخزون والحدث."""

    status: str
    noop: bool = False
    changes: dict = dc_field(default_factory=dict)
    journal_entry: dict | None = None
    stock_delta: float | None = None  # موجب = خصم من الدفعة، سالب = إرجاع إليها
    event: str = EventType.ACTIVITY_RECORDED.name


def input_journal_entry(
    kind: str, details: dict, *, revision: int, actor_id: str, at: str, **delta: Any
) -> dict:
    """قيد واحد في سجلّ مدخلات النشاط (append-only في v319)."""
    return {
        "kind": kind,
        "revision": revision,
        "product_name": details.get("product_name") or details.get("product"),
        "unit": details.get("unit"),
        "inventory_batch_id": details.get("inventory_batch_id"),
        "quantity_delta": delta.get("quantity_delta"),
        "cost_delta": delta.get("cost_delta"),
        "reason": delta.get("reason"),
        "by": actor_id,
        "at": at,
        "stock_moved": False,
    }


def correction_stock_delta(journal: list | None, new_quantity: float | None) -> float | None:
    """كم تتحرّك الدفعة في تصحيحٍ: None = لا حركة.

    التصحيح يحرّك المخزون فقط إن سُجِّل الإنجاز وحسابُ المخزون مُفعَّل، أي يحمل قيدُه
    ``stock_quantity`` (صفراً إن لم يكن ما يُخصم)، وبالفرق عن الكمّيّة التي خُصمت فعلاً
    (مجموع ``stock_quantity``) لا عن المسجَّلة: إنجازٌ سُجِّل والعلم مطفأ (بلا المفتاح) ثمّ صُحِّح
    والعلم مُفعَّل لا يُرجِع ما لم يُخصم قطّ."""
    entries = list(journal or [])
    completion = next((e for e in entries if e.get("kind") == "completion"), None)
    if not completion or completion.get("stock_quantity") is None:
        return None
    moved = sum(_number(e.get("stock_quantity")) or 0.0 for e in entries)
    return round((new_quantity or 0.0) - moved, 6)


def completion_stock(entry: dict, details: dict) -> float | None:
    """خصمُ الإنجاز من دفعته المسمّاة: 0 حين لا كمّيّة (فيُسجَّل أنّ الحساب مُفعَّل)، None بلا دفعة."""
    return (entry["quantity_delta"] or 0.0) if details.get("inventory_batch_id") else None


def completion_entry(details: dict, *, revision: int, actor_id: str, at: str) -> dict:
    """قيد الإنجاز: الكمّيّة والكلفة الفعليّتان كما في details بعد دمج الفعليّات."""
    return input_journal_entry(
        "completion",
        details,
        revision=revision,
        actor_id=actor_id,
        at=at,
        quantity_delta=_number(details.get("quantity")),
        cost_delta=_number(details.get("cost")),
    )


def plan_activity_lifecycle(
    row: dict, cmd: Any, *, actor_id: str, now: datetime, performed: date | None
) -> ActivityLifecyclePlan:
    """نقيّ: يتحقّق من أمر دورة الحياة على لقطة الصفّ ويصف أثره، أو يرفع FieldInvariantError.

    ``cmd`` يحمل transition/expected_version/actuals()/reason. ``performed`` تاريخ التنفيذ
    المحسوم (للإنجاز والتصحيح). النسخة المتوقَّعة إلزاميّة وتطابق النسخة الحاليّة، وإلّا
    409 مع الصفّ الحاليّ: جهازان يُنجزان معاً ⇒ إنجاز واحد، والثاني يرى ما سُجِّل.
    """
    current, version = row["status"], int(row["version"])
    if cmd.expected_version != version:
        raise FieldInvariantError(
            "تغيّر النشاط منذ قراءته — أعِد التحميل ثمّ حاول",
            409,
            "activity_version_conflict",
            current_status=current,
            current_version=version,
        )
    details = dict(row.get("details") or {})
    actuals = cmd.actuals()
    at = now.isoformat()
    revision = version + 1
    if cmd.transition == "correct":
        return _plan_correction(row, cmd, details, actuals, revision, actor_id, at, performed)
    target = LIFECYCLE_TARGET[cmd.transition]
    if not check_activity_transition(current, target):
        return ActivityLifecyclePlan(status=current, noop=True)
    if target != "done" and (actuals or performed is not None):
        raise FieldInvariantError(
            "البدء والإلغاء والتخطّي لا تحمل تاريخ تنفيذ ولا قيماً فعليّة",
            422,
            "transition_has_no_execution",
        )
    if target == "in_progress":
        return ActivityLifecyclePlan(
            status=target, changes={"status": target, "started_at": now, "started_by": actor_id}
        )
    if target in ("cancelled", "skipped"):
        return ActivityLifecyclePlan(
            status=target,
            changes={
                "status": target,
                "cancelled_at": now,
                "cancelled_by": actor_id,
                "status_reason": cmd.reason,
            },
        )
    merged = merge_activity_actuals(details, actuals)
    refuse_bad_amounts(merged)
    entry = completion_entry(merged, revision=revision, actor_id=actor_id, at=at)
    return ActivityLifecyclePlan(
        status="done",
        changes={
            "status": "done",
            "performed_on": performed,
            "completed_at": now,
            "completed_by": actor_id,
            "details": merged,
            "actuals": actuals or None,
        },
        journal_entry=entry,
        stock_delta=completion_stock(entry, merged),
        event=activity_event_for(row["activity_type"], "done").name,
    )


def _plan_correction(row, cmd, details, actuals, revision, actor_id, at, performed):
    if row["status"] != "done":
        raise FieldInvariantError(
            "التصحيح لنشاطٍ مُنفَّذ فقط", 409, "activity_correction_requires_done"
        )
    if not cmd.reason:
        raise FieldInvariantError(
            "تصحيح فعليّات نشاطٍ مُنفَّذ يتطلّب سبباً مسجَّلاً", 422, "correction_requires_reason"
        )
    recorded = {
        "actual_unit": details.get("unit"),
        "actual_product": details.get("product_name") or details.get("product"),
    }
    for src, value in recorded.items():
        if value is not None and actuals.get(src) not in (None, value):
            raise FieldInvariantError(
                "التصحيح يغيّر الكمّيّة أو الكلفة لا هويّة المُدخَل (المنتج/الوحدة)",
                422,
                "correction_changes_input_identity",
            )
    merged = merge_activity_actuals(details, actuals)
    refuse_bad_amounts(merged)
    q_delta = _delta(_number(merged.get("quantity")), _number(details.get("quantity")))
    c_delta = _delta(_number(merged.get("cost")), _number(details.get("cost")))
    moved_date = performed is not None and performed != row.get("performed_on")
    if not q_delta and not c_delta and not moved_date:
        raise FieldInvariantError("التصحيح لا يغيّر شيئاً", 422, "correction_changes_nothing")
    entry = input_journal_entry(
        "correction",
        merged,
        revision=revision,
        actor_id=actor_id,
        at=at,
        quantity_delta=q_delta,
        cost_delta=c_delta,
        reason=cmd.reason,
    )
    changes = {
        "details": merged,
        "actuals": {**(row.get("actuals") or {}), **actuals} or None,
        "status_reason": cmd.reason,
    }
    if moved_date:  # التاريخان في القيد: v319 ترفض نقل تاريخ نشاطٍ مُنفَّذ بلا قيدٍ يحملهما
        changes["performed_on"] = performed
        before = row.get("performed_on")
        entry["performed_on_from"] = before.isoformat() if before else None
        entry["performed_on_to"] = performed.isoformat()
    stock = None
    if merged.get("inventory_batch_id"):
        stock = correction_stock_delta(row.get("input_journal"), _number(merged.get("quantity")))
    return ActivityLifecyclePlan(
        status="done",
        changes=changes,
        journal_entry=entry,
        stock_delta=stock,
    )


_PHI_OVERRIDE_KEYS = frozenset({"phi_override", "phi_override_reason"})


def lifecycle_event_payload(field_id: str, row: Any, transition: str, entry: dict | None) -> dict:
    """حمولة حدث أمر دورة الحياة: حمولة النشاط + النسخة والأمر وفرق القيد.

    النسخة تجعل كلّ حدث مميّزاً: تصحيحان في اليوم نفسه حدثان، ويُتتبَّع كلٌّ بفرقه. منذ v318
    لا تُسقط ``emit_event`` المتشابه في اليوم، بل المعاد بمعرّف الأمر نفسه (ADR-0050)."""
    payload = activity_event_payload(
        field_id,
        row["season_id"],
        row["activity_type"],
        row["status"],
        row["scheduled_for"],
        row["performed_on"],
    )
    payload.update({"version": row["version"], "transition": transition})
    if entry is not None:
        payload["quantity_delta"] = entry.get("quantity_delta")
        payload["cost_delta"] = entry.get("cost_delta")
    return payload


# الصفّ كما هو: على قاعدةٍ لم تُطبَّق عليها v319 بعدُ تبقى القائمة والإنشاء يعملان، وتغيب من
# الردّ حقول دورة الحياة وحدها. لا خطط مخزَّنة تتقادم (المسبح بـstatement_cache_size=0).
ACTIVITY_COLUMNS = "*"


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        import json

        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def activity_lifecycle_view(row: Any) -> dict:
    """الصفّ كما يردّه المساران (إنشاء/دورة حياة/قائمة): ActivitySummary + حقول دورة الحياة."""
    from api.field_models import ActivityLifecycleSummary
    from api.platform_runtime import _row_to_activity

    def _ts(name: str) -> str | None:
        v = row.get(name) if hasattr(row, "get") else None
        return v.isoformat() if v is not None else None

    base = _row_to_activity(row).model_dump()
    return ActivityLifecycleSummary(
        **base,
        version=row.get("version"),
        started_at=_ts("started_at"),
        started_by=row.get("started_by"),
        completed_at=_ts("completed_at"),
        completed_by=row.get("completed_by"),
        cancelled_at=_ts("cancelled_at"),
        cancelled_by=row.get("cancelled_by"),
        status_reason=row.get("status_reason"),
        actuals=_json_value(row.get("actuals")),
        input_journal=_json_value(row.get("input_journal")) or [],
    ).model_dump()


def stock_movement_enabled() -> bool:
    """حركة المخزون من النشاط تتبع علم دفتر المزرعة نفسه (F-D11، مُطفأ افتراضاً)."""
    import os

    from api.feature_registry import is_enabled

    name = "FEATURE_LEDGER_INVENTORY_DEDUCTION"
    return is_enabled(name, os.getenv(name, ""))


async def move_activity_stock(
    conn,
    user,
    activity_id: str,
    entry: dict,
    details: dict,
    idem,
    amount: float | None,
    performed: date,
):
    """يحرّك دفعة المخزون المسمّاة في details بفرق القيد مرّةً (داخل معاملة الكتابة).

    ``amount`` موجب ⇒ خصم، سالب ⇒ إرجاع؛ None أو مُطفأ العلم أو بلا دفعة ⇒ لا حركة ولا
    ``stock_quantity``. وصفرٌ والعلم مُفعَّل ⇒ ``stock_quantity`` = 0 بلا حركة (``stock_moved``
    يبقى False)، فيعرف التصحيحُ اللاحق أنّ الحساب كان مُفعَّلاً. عند التفعيل: ``inventory:manage`` و``Idempotency-Key``
    إلزاميّان كدفتر المزرعة، والرفض يُرجِع المعاملة كلّها (لا صفّ بلا حركته)."""
    from core import farm_operations_ledger as ledger_core
    from fastapi import HTTPException

    delta = _number(amount)
    batch_id = details.get("inventory_batch_id")
    if not batch_id or delta is None or not stock_movement_enabled():
        return entry
    if abs(delta) < _STOCK_EPSILON:
        return {**entry, "stock_quantity": 0.0}
    refusal = ledger_core.inventory_deduction_refusal(
        enabled=True, has_batches=True, idempotency_key=idem, status="completed", user=user
    )
    if refusal:
        raise HTTPException(status_code=refusal[0], detail=refusal[1])
    from decimal import Decimal

    line = ledger_core.InventoryDeductionLine(
        batch_id,
        details.get("inventory_item_id"),
        details.get("unit") or "",
        Decimal(str(abs(delta))).quantize(Decimal("0.001")),
    )
    try:
        if delta > 0:
            (receipt,) = await ledger_core.apply_inventory_deduction(
                conn,
                tenant_id=str(user.tenant_id),
                operation_id=activity_id,
                operation_date=performed,
                plan=[line],
            )
        else:
            receipt = await ledger_core.apply_inventory_return(
                conn, tenant_id=str(user.tenant_id), operation_id=activity_id, line=line
            )
    except ledger_core.InventoryDeductionRefused as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    return {
        **entry,
        "stock_moved": True,
        "stock_quantity": float(delta),
        "stock_after": receipt["quantity_after"],
    }


async def apply_activity_lifecycle(conn, user, field_id: str, cmd: Any, *, idem, performed):
    """ينفّذ أمر دورة الحياة على الصفّ نفسه تحت RLS (معاملة tenant_connection).

    قفل الصفّ (FOR UPDATE) ثمّ الخطّة النقيّة ثمّ بوّابة PHI للحصاد ثمّ حركة المخزون ثمّ
    UPDATE مشروط بالنسخة ثمّ الحدث وإعادة حساب حالة الحقل — كلّها أو لا شيء."""
    import json
    from datetime import UTC
    from types import SimpleNamespace

    from fastapi import HTTPException

    from api.platform_runtime import _emit_domain_event

    row = await conn.fetchrow(
        f"SELECT {ACTIVITY_COLUMNS} FROM activities "
        "WHERE activity_id = $1 AND field_id = $2 FOR UPDATE",
        cmd.activity_id,
        field_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="العمليّة غير موجودة لهذا الحقل")
    snapshot = dict(row)
    snapshot["details"] = _json_value(row["details"]) or {}
    snapshot["actuals"] = _json_value(row["actuals"])
    snapshot["input_journal"] = _json_value(row["input_journal"]) or []
    try:
        plan = plan_activity_lifecycle(
            snapshot, cmd, actor_id=str(user.user_id), now=datetime.now(UTC), performed=performed
        )
    except FieldInvariantError as e:
        if e.code == "activity_version_conflict":
            e.extra["current"] = activity_lifecycle_view(row)
        raise HTTPException(status_code=e.http_status, detail=e.detail()) from e
    if plan.noop:
        return activity_lifecycle_view(row)
    changes = dict(plan.changes)
    entry = plan.journal_entry
    if cmd.transition == "correct":
        from api.field_context import phi_correction_override

        # رشّةٌ يُنهي تصحيحُها حجبَ الحصاد أبكر: سلطة التجاوز نفسها، قبل أيّ كتابة.
        override = phi_correction_override(
            user,
            row,
            changes.get("performed_on", row["performed_on"]),
            changes["details"],
            cmd.details,
        )
        if override:
            entry["phi_override"] = override
    # الحصاد يُفحَص حين يُحسَم تاريخه (إنجازاً أو نقلاً)؛ تصحيح كمّيّته أو كلفته لا يعيد الفحص.
    if row["activity_type"] == "harvest" and "performed_on" in changes:
        from api.field_context import activity_details_with_phi_gate

        # التجاوز من أمر الإنجاز نفسه فقط: ما خُزِّن في تفاصيل الخطّة لا يُعفي الإنجاز.
        phi_details = {k: v for k, v in changes["details"].items() if k not in _PHI_OVERRIDE_KEYS}
        phi_details.update(
            {k: v for k, v in (cmd.details or {}).items() if k in _PHI_OVERRIDE_KEYS}
        )
        changes["details"] = await activity_details_with_phi_gate(
            conn,
            user,
            field_id,
            SimpleNamespace(
                activity_type="harvest",
                details=phi_details,
                performed_on=changes["performed_on"].isoformat(),
                scheduled_for=None,
            ),
        )
        # phi_check الجديد يحلّ محلّ القديم في التفاصيل؛ التجاوز المسجَّل يبقى في القيد. الصفّ
        # بلا أيّ تاريخ لم يُفحَص قطّ، فما في تفاصيله من العميل لا سجلُّ الخادم.
        replaced = snapshot["details"].get("phi_check")
        dated = row["performed_on"] or row["scheduled_for"]
        if dated and isinstance(replaced, dict) and replaced.get("override"):
            entry["phi_check_replaced"] = replaced
    journal = list(_json_value(row["input_journal"]) or [])
    if entry is not None:
        entry = await move_activity_stock(
            conn,
            user,
            cmd.activity_id,
            entry,
            changes.get("details", {}),
            idem,
            plan.stock_delta,
            changes.get("performed_on", row["performed_on"]),
        )
        journal.append(entry)
        # A date-only correction or partial return can move an earlier debit
        # without issuing another deduction. A full return leaves no consumption.
        if (
            "performed_on_to" in entry
            and entry.get("inventory_batch_id")
            and (entry.get("stock_quantity") or 0) <= 0
            and sum(_number(e.get("stock_quantity")) or 0 for e in journal) >= _STOCK_EPSILON
        ):
            batch_id = entry["inventory_batch_id"]
            from core.farm_operations_ledger import current_lab_release_sql

            batch = await conn.fetchrow(
                f"""SELECT received_at, expiry_date, on_hold, {current_lab_release_sql(lock=True)} AS lab_valid
                   FROM inventory_batches b
                   WHERE batch_id=$1 AND tenant_id=$2::uuid FOR UPDATE""",
                batch_id,
                str(user.tenant_id),
            )
            day = changes["performed_on"]
            if not batch or batch["received_at"] is None or batch["received_at"] > day:
                raise HTTPException(
                    409, {"reason": "inventory_batch_not_received", "batch_id": batch_id}
                )
            if batch["expiry_date"] is not None and batch["expiry_date"] < day:
                raise HTTPException(
                    409, {"reason": "inventory_batch_expired", "batch_id": batch_id}
                )
            if batch["on_hold"] or not batch["lab_valid"]:
                reason = (
                    "inventory_batch_on_hold"
                    if batch["on_hold"]
                    else "inventory_lab_document_unavailable"
                )
                raise HTTPException(409, {"reason": reason, "batch_id": batch_id})
        changes["input_journal"] = journal
    for key in ("details", "actuals", "input_journal"):
        if key in changes:
            changes[key] = None if changes[key] is None else json.dumps(changes[key])
    names = list(changes)
    casts = {"details": "::jsonb", "actuals": "::jsonb", "input_journal": "::jsonb"}
    sets = ", ".join(f"{n} = ${i + 4}{casts.get(n, '')}" for i, n in enumerate(names))
    updated = await conn.fetchrow(
        f"UPDATE activities SET {sets}, version = version + 1 WHERE activity_id = $1 "
        f"AND version = $2 AND field_id = $3 RETURNING {ACTIVITY_COLUMNS}",
        cmd.activity_id,
        int(row["version"]),
        field_id,
        *[changes[n] for n in names],
    )
    if updated is None:  # لا يحدث تحت FOR UPDATE؛ يبقى 409 لا كتابة صامتة
        raise HTTPException(status_code=409, detail={"code": "activity_version_conflict"})
    await _emit_domain_event(
        conn,
        user,
        plan.event,
        "activity",
        cmd.activity_id,
        lifecycle_event_payload(field_id, updated, cmd.transition, plan.journal_entry),
    )
    from api.field_state_projection import recompute_field_state

    state = await recompute_field_state(conn, field_id)
    if state["changed"]:
        await _emit_domain_event(
            conn,
            user,
            "FIELD_STATE_CHANGED",
            "field",
            field_id,
            {
                "validity": state["state"]["validity"],
                "execution_mode": state["state"]["execution_mode"],
                "trigger": "activity.recorded",
            },
        )
    return activity_lifecycle_view(updated)


@dataclass(frozen=True)
class InsertExtra:
    """أعمدة دورة الحياة المُضافة إلى INSERT الإنشاء (بعد معاملاته العشرة)، أو لا شيء."""

    columns: str = ""
    params: str = ""
    values: tuple = ()


async def create_time_completion(conn, user, activity_id, details, performed, idem) -> InsertExtra:
    """نشاطٌ يُسجَّل مُنفَّذاً عند إنشائه إنجازٌ أيضاً: من/متى وقيد إنجاز واحد وحركة مخزونه.

    على قاعدةٍ بلا v319 يُسجَّل النشاط كما كان قبلها (بلا قيدٍ ولا حركة مخزون)."""
    import json
    from datetime import UTC

    from fastapi import HTTPException

    try:
        refuse_bad_amounts(details)
    except FieldInvariantError as e:
        raise HTTPException(status_code=e.http_status, detail=e.detail()) from e
    if performed is None or not await conn.fetchval(
        "SELECT 1 FROM pg_attribute WHERE attrelid = 'activities'::regclass "
        "AND attname = 'input_journal' AND NOT attisdropped"
    ):
        return InsertExtra()
    now = datetime.now(UTC)
    entry = completion_entry(details, revision=1, actor_id=str(user.user_id), at=now.isoformat())
    amount = completion_stock(entry, details)
    entry = await move_activity_stock(
        conn, user, activity_id, entry, details, idem, amount, performed
    )
    return InsertExtra(
        ", completed_at, completed_by, input_journal",
        ", $11, $12, $13::jsonb",
        (now, str(user.user_id), json.dumps([entry])),
    )


async def activity_lifecycle_command(field_id: str, req: Any, idem, user) -> dict:
    """أمر دورة الحياة من ``POST …/activities`` (جسم يحمل activity_id): معاملة المستأجر
    وIdempotency-Key (الإعادة تُرجِع النتيجة المخزَّنة فلا إنجاز ثانٍ ولا خصم ثانٍ)."""
    import asyncpg
    from fastapi import HTTPException

    from api import idempotency
    from api.command_store import CommandStore
    from api.platform_runtime import (
        _assert_field_in_tenant,
        _db_unavailable,
        get_pool,
        tenant_connection,
    )

    dated = req.transition in ("complete", "correct") or req.performed_on or req.executed_at
    performed = req.execution_date() if dated else None
    try:
        async with tenant_connection(user) as conn:

            async def _work():
                await _assert_field_in_tenant(conn, field_id)
                return await apply_activity_lifecycle(
                    conn, user, field_id, req, idem=idem, performed=performed
                )

            if not idem:
                return await _work()
            return await idempotency._idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="activity.lifecycle",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={
                    "field_id": field_id,
                    "activity_id": req.activity_id,
                    "transition": req.transition,
                },
                request_digest=idempotency.model_digest(req, field_id),
            )
    except HTTPException:
        raise
    except asyncpg.CheckViolationError as e:  # حارس v319 في القاعدة: رفضٌ لا عطل
        raise HTTPException(
            status_code=409,
            detail={
                "code": "activity_lifecycle_refused",
                "constraint": getattr(e, "constraint_name", None) or str(e).split(":")[0],
            },
        ) from e
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق لا 500
        raise _db_unavailable("تحديث العمليّة", e) from e


class FieldAggregate:
    """حدّ الحقل: يتحقّق من الـinvariants ويصف الأثر (أحداث) — نقيّ، لا I/O."""

    def __init__(self, state: FieldState):
        self.state = state

    def create(self, data: dict) -> FieldEffect:
        if self.state.exists:
            raise FieldInvariantError("الحقل موجود مسبقاً — لا إنشاء مكرّر", 409)
        return FieldEffect([(EventType.FIELD_CREATED.value, _payload(self.state.field_id, data))])

    def update(self, data: dict) -> FieldEffect:
        self._require_exists()
        return FieldEffect([(EventType.FIELD_UPDATED.value, _payload(self.state.field_id, data))])

    def start_season(self, data: dict) -> FieldEffect:
        """بدء موسم بدلالة **الاستبدال (supersede)** المطابِقة لثابت v44 في
        `create_season`: إن وُجد موسم نشط، يُغلق آليّاً (SEASON_CLOSED) قبل إنشاء
        الجديد (SEASON_CREATED) — لا رفض 409. حقل غير موجود → 404 (`_require_exists`،
        مطابِق لـ`_assert_field_in_tenant`).

        ترتيب الأحداث (مطابِق لترتيب الـendpoint): SEASON_CLOSED ثمّ SEASON_CREATED.
        payload الإغلاق: {field_id, season_id, reason:"superseded_by_new_season", superseded_by}.
        معرّف الموسم الجديد I/O (يولّده الـendpoint) — يُمرَّر عبر `data["season_id"]`؛
        وإن غاب يُحذف `superseded_by` ويملؤه منفذ `apply` بعد التوليد (نفس المعاملة).
        """
        self._require_exists()
        events: list[tuple[str, dict]] = []
        if self.state.has_active_season:
            close_payload = {
                "field_id": self.state.field_id,
                "reason": "superseded_by_new_season",
            }
            # عاملُ التعلّم يقرأ معرّف الموسم المُغلَق من الحمولة (المغلّف يحمله كـentity_id).
            if self.state.active_season_id is not None:
                close_payload["season_id"] = self.state.active_season_id
            new_season_id = data.get("season_id")
            if new_season_id is not None:
                close_payload["superseded_by"] = new_season_id
            events.append((EventType.SEASON_CLOSED.value, close_payload))
        events.append((EventType.SEASON_CREATED.value, _payload(self.state.field_id, data)))
        return FieldEffect(events)

    def record_activity(self, data: dict) -> FieldEffect:
        self._require_exists()
        # الحدث محدَّد بنوع النشاط/حالته (operation.*) — أدقّ من ACTIVITY_RECORDED العامّ.
        event = activity_event_for(data.get("activity_type", ""), data.get("status", ""))
        return FieldEffect([(event.value, _payload(self.state.field_id, data))])

    def _require_exists(self) -> None:
        if not self.state.exists:
            raise FieldInvariantError("الحقل غير موجود ضمن هذا المستأجِر", 404)


# منافذ مُحقَنة (تجعل المعالِجات قابلة للاختبار بلا قاعدة):
StateLoader = Callable[[str], Awaitable[FieldState]]  # field_id → لقطة الحالة
# منفذ تطبيق **ذرّيّ** واحد: يكتب الحالة ويُصدِر الأحداث في وحدة واحدة (معاملة واحدة).
# (command, state, events) → dict نتيجة. سبب الدمج (إصلاح عقد): مسار الكتابة الحيّ
# يُصدِر حدث الـdomain ضمن **نفس معاملة** كتابة الحالة (نمط outbox — راجع
# `_emit_domain_event`/savepoint)؛ فصلُ apply ثمّ emit كان يكسر الذرّيّة (كتابة بلا
# حدث عند فشل بينهما). المنفذ الواحد يضمن state+events معاً أو لا شيء.
ApplyPort = Callable[[Any, FieldState, "list[tuple[str, dict]]"], Awaitable[dict]]

_OP_BY_COMMAND = {
    FieldCommandType.CREATE_FIELD.value: "create",
    FieldCommandType.UPDATE_FIELD.value: "update",
    FieldCommandType.START_SEASON.value: "start_season",
    FieldCommandType.RECORD_ACTIVITY.value: "record_activity",
}


def build_field_handlers(
    *,
    load_state: StateLoader,
    apply: ApplyPort,
) -> dict[str, Callable[[Any], Awaitable[dict]]]:
    """يبني معالِجات أوامر الحقل فوق منافذ مُحقَنة (للتسجيل على CommandDispatcher).

    كلّ معالِج: حمّل الحالة → FieldAggregate (تحقّق invariant + يحسب الأحداث المقصودة)
    → `apply(command, state, events)` يكتب الحالة ويُصدِر الأحداث **ذرّيّاً** (معاملة
    واحدة). انتهاك invariant يرفع FieldInvariantError (يلتقطه الـdispatcher → FAILED؛
    والـendpoint لاحقاً يترجمه لرمز HTTP). يُرجِع المعالِج نتيجة apply (dict) إن كانت
    dict، وإلّا ملخّصاً قياسيّاً (field_id + الأحداث المُصدَرة).
    """

    async def _handle(command: Any) -> dict:
        field_id = (command.payload or {}).get("field_id")
        if not field_id:
            raise FieldInvariantError("payload يفتقد field_id", 422)
        state = await load_state(field_id)
        agg = FieldAggregate(state)
        effect: FieldEffect = getattr(agg, _OP_BY_COMMAND[command.command_type])(command.payload)
        result = await apply(command, state, effect.events)
        if isinstance(result, dict):
            return result
        return {
            "field_id": field_id,
            "command_type": command.command_type,
            "events_emitted": [et for et, _ in effect.events],
        }

    return {ct.value: _handle for ct in FieldCommandType}


def register_field_handlers(
    dispatcher: Any,
    *,
    load_state: StateLoader,
    apply: ApplyPort,
) -> list[str]:
    """يسجّل معالِجات الحقل على CommandDispatcher القائم. يُرجِع الأنواع المُسجَّلة."""
    handlers = build_field_handlers(load_state=load_state, apply=apply)
    for command_type, handler in handlers.items():
        dispatcher.register(command_type, handler)
    return sorted(handlers)
