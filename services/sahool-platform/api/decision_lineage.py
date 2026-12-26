"""api/decision_lineage.py — نَسَب القرار (Decision Lineage) — المرحلة ١

العمود الفقري للسلسلة القابلة للتدقيق: Decision → Outcome → Evidence → Adaptation.
يُسَكّ `decision_id` موحَّد عند القرار، ويُمرَّر ويُعاد في كلّ خطوة لاحقة — فيُربَط
القياس بالقرار، والدليل بالقياس، والتكيّف بالدليل، بمعرّف واحد قابل للتتبّع.

المرحلة ١ (نَسَب): المعرّف يُمرَّر ويُعاد في الاستجابات (ربط منطقيّ كامل end-to-end).
المرحلة ٢ (تخزين): تُضاف الكتابة الدائمة + أحداث outbox (تتطلّب async session) — مؤجَّلة.

نقيّ حتميّ عدا `new_decision_id` (UUID). `lineage_stage` حتميّة بالكامل (قابلة للاختبار).
"""

from __future__ import annotations

import json as _json
import uuid

# ترتيب مراحل السلسلة — المصدر الموحّد للنَّسَب.
LINEAGE_STAGES: tuple[str, ...] = ("decision", "outcome", "evidence", "adaptation")


def new_decision_id() -> str:
    """يَسُكّ معرّف قرار جديداً (بادئة dec_ + 16 خانة hex)."""
    return "dec_" + uuid.uuid4().hex[:16]


def ensure_decision_id(decision_id: str | None) -> str:
    """يُعيد المعرّف الممرَّر إن وُجد (إعادة استخدام للسلسلة)، وإلّا يَسُكّ جديداً."""
    did = (decision_id or "").strip()
    return did or new_decision_id()


def _parent_of(stage: str) -> str | None:
    """المرحلة الأمّ في السلسلة (None للأولى)."""
    if stage in LINEAGE_STAGES:
        i = LINEAGE_STAGES.index(stage)
        return LINEAGE_STAGES[i - 1] if i > 0 else None
    return None


def lineage_stage(
    decision_id: str,
    stage: str,
    *,
    field_id: str | None = None,
    region: str | None = None,
) -> dict:
    """يُنتج كتلة نَسَب متّسقة لمرحلة في السلسلة — نقيّ حتميّ.

    تربط المرحلة بالقرار (decision_id) وبمرحلتها الأمّ، مع موقعها في السلسلة. صدق:
    مرحلة غير معروفة تُعلَن صراحةً (known=False) لا تُرفَض — لا يُختلق ترتيب.
    """
    known = stage in LINEAGE_STAGES
    out = {
        "decision_id": decision_id,
        "stage": stage,
        "stage_known": known,
        "parent_stage": _parent_of(stage),
        "position": (LINEAGE_STAGES.index(stage) + 1) if known else None,
        "total_stages": len(LINEAGE_STAGES),
        "chain": list(LINEAGE_STAGES),
    }
    if field_id is not None:
        out["field_id"] = field_id
    if region is not None:
        out["region"] = region
    return out


# حالات الحَوكمة التي تُقِرّ التوزيع (مطابِقة لـcoordinator/decision_dispatch). أيّ حالة
# أخرى (not_evaluated/error/مجهولة) ⇒ القرار استشاريّ فقط (fail-closed، لا موافقة مُختلقة).
_GOVERNANCE_APPROVED_STATES = frozenset({"approved", "passed", "cleared", "ok"})


def decision_is_executable(decision_value: dict, executable: bool | None) -> bool:
    """هل القرار قابل للتنفيذ؟ (executable = actionable AND governance_permits_dispatch).

    يُؤخذ من المُمرَّر صراحةً (executable) إن وُجد، وإلّا يُستنبَط من decision_value
    (مفتاح executable الصريح، أو actionable مع governance.status موافِقة). fail-closed:
    أيّ غموض ⇒ يُعامَل القرار كاستشاريّ في تحديد الإلزاميّة، لكنّ كلّ ما هو executable
    يقيناً يُحجَز للإدامة الإلزاميّة (لا يُتصرَّف به بلا سجلّ دائم)."""
    if executable is not None:
        return bool(executable)
    if not isinstance(decision_value, dict):
        return False
    if isinstance(decision_value.get("executable"), bool):
        return decision_value["executable"]
    gov = decision_value.get("governance")
    status = ""
    if isinstance(gov, dict):
        status = str(gov.get("status", "")).strip().lower()
    actionable = bool(decision_value.get("actionable"))
    return actionable and status in _GOVERNANCE_APPROVED_STATES


def replayed_decision_matches(
    stored, *, decision_value: dict, field_id: str | None, decision_type: str, stage: str
) -> bool:
    """إعادةٌ على `decision_id` قائم صادقةٌ فقط إن كانت **السجلَّ نفسَه** (نقيّ).

    كان `ON CONFLICT DO NOTHING` يُسقِط المحتوى الجديد بصمت ثمّ يُعلن الإدامة؛ الآن يُقارَن
    المحفوظ (مرئيّاً للمستأجِر عبر RLS) بالمُرسَل، وأيُّ اختلاف ⇒ 409 لا نجاح."""
    if stored is None:  # غير مرئيّ لهذا المستأجِر ⇒ ليس سجلَّه
        return False
    value = stored["decision_value"]
    if isinstance(value, str):
        value = _json.loads(value)
    return (
        value == _json.loads(_json.dumps(decision_value))
        and (stored["field_id"] or None) == (field_id or None)
        and stored["decision_type"] == decision_type
        and stored["stage"] == stage
    )
