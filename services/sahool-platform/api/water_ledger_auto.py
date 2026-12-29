"""api/water_ledger_auto.py — منطق نقيّ لأتمتة ميزان الماء اليوميّ (FAO-56 accumulation).

يحسب قيد دفتر المياه لليوم من قيد الأمس + مدخلات اليوم الحقيقيّة:

    Dr_t = clamp( Dr_{t-1} + ETc_t − P_eff_t − I_t , 0 , TAW )

الصدق قبل كلّ شيء:
  • لا اختلاق مدخلات: ET0 يأتي من محرّك الطقس (المصدر الوحيد)، المطر من التوقّع
    اليوميّ، والريّ من دفتر التشغيلات ``irrigation_runs`` — غياب أيّها يوقف حساب
    اليوم (skip مُعلَّل) ولا يُستبدَل بصفر مُختلَق.
  • bootstrap مُعلَن: أوّل يوم بلا قيد سابق يبدأ من Dr=0 (افتراض سعة حقليّة بعد
    ترطيب — التهيئة القياسيّة في FAO-56) مع خفض الثقة وذكر الافتراض في القرار.
  • تشغيلات ريّ بلا حجم mm تُحتسَب صفراً مع علمٍ مُعلَن ``irrigation_volume_untracked``
    (القيد يبقى أدنى تقدير للريّ لا أعلاه).
  • القيد اليدويّ سيّد: العامل لا يلمس قيد يومٍ أنشأه إنسان (يُقرَّر خارج هذه الدالّة).

نقيّ حتميّ (لا I/O) — كلّ المدخلات تُمرَّر صراحةً؛ يُختبَر بلا قاعدة.
"""

from __future__ import annotations

import datetime as _dt
import math
from collections.abc import Mapping, Sequence
from zoneinfo import ZoneInfo

from api.water_balance import _effective_rain

# هويّة الكاتب الآليّ في created_by — بها يُميَّز قيد العامل من القيد اليدويّ.
AUTO_CREATED_BY = "water-balance-auto"

# ثقة القيد الآليّ: مدخلات حقيقيّة لكن TAW/Kc قد يكونان fallback — أدنى من قيد ميدانيّ.
CONFIDENCE_AUTO = 0.7
# أوّل قيد (bootstrap من Dr=0) أدنى ثقة حتى تتراكم أيّام حقيقيّة فوقه.
CONFIDENCE_BOOTSTRAP = 0.4

#: افتراضاتٌ مُعلَنةٌ **تُحيّز** النتيجة — `UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01`.
#:
#: **العطلُ مقيسٌ في هذا الملفّ نفسِه:** كانت الثقةُ دالّةً على `bootstrap` وحدَه، فيوماً
#: أقرّ فيه القيدُ صراحةً أنّ حدّاً من معادلة الميزان **مفترَضٌ لا مقيس** كان يخرج بـ
#: `CONFIDENCE_AUTO` — الثقةِ نفسِها ليومٍ قِيست مدخلاتُه كلُّها. الملاحظةُ تُكتب في
#: `notes` ولا يسمعها شيء: مَن يقرأ الصفَّ يرى رقمَ ثقةٍ كاملاً.
#:
#: **والاتّجاه واحدٌ وهو الأسوأ:** كلا الافتراضين يرفع `raw_depletion`
#: (`prev + etc − p_eff − irrigation_mm`) — ريٌّ غيرُ مُقاسٍ يُحتسَب أقلَّ ممّا وقع،
#: وهطولٌ مفقودٌ يُفترَض صفراً. فالنتيجةُ استنزافٌ مُبالَغٌ فيه ⇒ **توصيةُ ريٍّ فوق ريٍّ
#: حصل**، على خزّاناتٍ جوفيّةٍ متراجعة. حيازةٌ في اتّجاهٍ معروف، لا ضجيجٌ متماثل.
#:
#: **والسقفُ مُشتقٌّ لا مُختلَق:** يومٌ يقوم على حدٍّ مفترَضٍ لا يجوز أن يكون **أوثقَ**
#: من يومٍ افتُرِضت نقطةُ بدايته (`bootstrap`). فلا ثابتَ ثالثاً يُخترَع رقمُه.
#:
#: **ولا يشمل هذا «مقيسٌ = صفر»:** المُستدعي يفرّق (`_precip is None`)، فالعلَمُ لا
#: يُطلَق على يومٍ جافٍّ مقيس — وإلّا صارت أكثرُ الأيّام منخفضةَ الثقة بلا سبب.
#: **و`irrigation_unobserved` ثالثُها، وهو أوسعُها أثراً:** صفرُ صفوفٍ في
#: ``irrigation_runs`` كان يُقرأ «رُصد أنّه لم يُروَ» فيدخل الميزانَ ريّاً مقداره صفر.
#: والصادقُ «**لم يُرصَد له سجلُّ ريّ**» — عبارةٌ صحيحةٌ للحقل المطريّ وللمرويّ من بئرٍ
#: بلا تسجيل معاً. فلا يُخترَع تمييزٌ لا تسنده البيانات، ولا يُدَّعى قياسٌ لم يقع.
#:
#: ولا يُلغى حسابُ اليوم: الدفترُ يبقى **أدنى تقديرٍ للماء المضاف**، وتُخفَّض ثقتُه.
#: إلغاؤه كان سيحرم الحقلَ المطريَّ الصادقَ من ميزانه — عطلٌ معاكسُ الاتّجاه.
#:
#: **واثنان لا اتّجاهَ معروفاً لهما، ويدخلان بحجّة السقف نفسها لا بحجّة الاتّجاه:**
#: ``et0_reference_unavailable`` (ET0 بـHargreaves المتدهور لا Penman-Monteith) و
#: ``root_zone_texture_fallback`` (عمقٌ افتراضيّ من جدول قوام لا منطقةُ الجذور القانونيّة).
#: كلاهما حدٌّ مفترَضٌ في الميزان لا مقيس، فلا يكون يومٌ قام عليهما أوثقَ من التهيئة.
_BIASING_ASSUMPTIONS = frozenset(
    {
        "irrigation_volume_untracked",
        "precipitation_assumed_zero",
        "irrigation_unobserved",
        "et0_reference_unavailable",
        "root_zone_texture_fallback",
        "irrigation_unknown_inherited",
        "missing_days_consumption_estimated",
        "missing_days_irrigation_unobserved",
        "missing_days_irrigation_volume_untracked",
        # The probe read on a day whose rain is not recorded: rain after the reading would make
        # the measured start too dry (water_ledger_inputs, the calibrated anchor).
        "calibrated_day_rain_unknown",
        # The demand computed was more than the water left. ETc here is not reduced by stress, so
        # the cap hides either that or water nobody recorded: the figure is a bound, not a closure.
        "depletion_capped_at_taw",
    }
)


#: حالةُ **الماء المضاف** في القيد — ما يقوله الدفترُ عن حدِّ ``irrigation_mm`` نفسِه.
#:
#: **العطلُ الذي بقي بعد #1070:** خُفِّضت الثقةُ رقماً (0.4) ولم يُسمَّ السبب لمن يستهلك
#: القيد. الجسرُ المحكوم يقرأ ``deficit_mm`` ويُنفِّذ ريّاً آليّاً بمقداره، وتوصيةُ الحقل
#: تقرأ ``depletion_mm`` — وكلاهما لا يرى أنّ الريَّ في المعادلة **صفرٌ لأنّه مجهول** لا
#: لأنّه قِيس صفراً. رقمُ ثقةٍ لا يُميِّز «مجهولُ الريّ» من «تربةٌ افتراضيّة»، والأوّلُ
#: وحدَه يجعل كمّيّةَ الريّ الموصى بها **فوق** ما يلزم (الاتّجاه معروف، لا ضجيج).
#:
#: ``recorded``         صفوفُ ريٍّ مكتملةٌ بأحجامٍ مقيسة (أو مجموعٌ صفريٌّ من صفوفٍ موجودة).
#: ``unrecorded``       لا صفَّ أصلاً — «لم يُرصَد سجلُّ ريّ»، لا «لم يُروَ».
#: ``volume_untracked`` صفٌّ موجودٌ بحجمٍ غائب — رُصد ريٌّ وجُهِل مقدارُه.
#:
#: **ولا يُخترَع تمييزٌ لا تسنده البيانات:** الحقلُ المطريّ والمرويُّ من بئرٍ بلا تسجيل
#: كلاهما ``unrecorded`` — والتمييزُ بينهما شرطُ الإغلاق (إعدادُ مصادر الماء لكلّ حقلٍ
#: وموسم)، لا استنتاجٌ من غياب الصفوف.
#: ``inherited_unknown`` ريُّ اليوم مقيس، لكنّ الاستنزافَ **الموروث** من قيدٍ سابقٍ ريُّه مجهول.
#:
#: **العطلُ الذي بقي بعد الخطوة الجزئيّة:** العلَمُ يوميٌّ لا يرث — يومٌ له ريّةٌ مسجّلة فوق
#: أيّامٍ بلا سجلّ كان يعود ``recorded`` واستنزافُه ``prev + …`` مبنيٌّ على ريٍّ مجهول.
#: **والحدُّ الأعلى رياضيٌّ لا تقدير:** الريُّ المجهول لا يُنقِص إلّا ``raw_depletion``،
#: والقصُّ إلى ``[0, TAW]`` رتيب، فالاستنزافُ المحسوبُ **حدٌّ أعلى** للحقيقيّ ما دام في
#: السلسلة ريٌّ مجهول. ولذا ينقطع الإرث عند استنزافٍ محسوبٍ **صفر**: حدٌّ أعلى صفرٌ ⇒ الحقيقيّ
#: صفرٌ بالضبط، والماضي لا يُحيّز ما بعده. وينقطع عند التهيئة وعند القيد اليدويّ (بدايةُ سلسلة).
APPLIED_WATER_RECORDED = "recorded"
APPLIED_WATER_UNRECORDED = "unrecorded"
APPLIED_WATER_VOLUME_UNTRACKED = "volume_untracked"
APPLIED_WATER_INHERITED_UNKNOWN = "inherited_unknown"

#: كلُّ حالةٍ لا يكون فيها حدُّ الريّ في الميزان مقيساً (اليومَ أو موروثاً).
_APPLIED_WATER_UNKNOWN = frozenset(
    {APPLIED_WATER_UNRECORDED, APPLIED_WATER_VOLUME_UNTRACKED, APPLIED_WATER_INHERITED_UNKNOWN}
)

#: نافذةُ السلسلة التي يمشيها المستهلك بحثاً عن مرساة (> موسمٍ كامل من القيود اليوميّة).
LEDGER_CHAIN_WINDOW = 400

_BOOTSTRAP_NOTE = "bootstrap_assumed_field_capacity"

#: The day starts from a calibrated sensor measurement, not from the previous row. The measured
#: start itself is stored beside it (``water_ledger_inputs.CALIBRATED_START_NOTE``).
CALIBRATED_ANCHOR_NOTE = "prior_depletion_from_calibrated_sensor"

#: ``calibrated_sensor_not_checked:<reason>``: the day keeps the start an earlier pass measured,
#: and the evidence behind it could not be read again. It is a limit of the balance like those of
#: ``_BIASING_ASSUMPTIONS`` and lowers the confidence as they do; it carries its reason, so it is
#: matched by its first part.
CALIBRATED_NOT_CHECKED_NOTE = "calibrated_sensor_not_checked"

#: The reading behind the day's start was withdrawn and nothing better is stored. The error of
#: that balance has no known direction: it is not an upper bound, and its zero is not exact.
DIRECTION_UNKNOWN_NOTE = "depletion_direction_unknown"


def start_not_checked(notes) -> bool:
    return any(note.partition(":")[0] == CALIBRATED_NOT_CHECKED_NOTE for note in notes)


def stated_confidence(value: object) -> float | None:
    """A confidence stored with a balance, or ``None`` when it is no number from 0 to 1."""
    if value is None or isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return score if 0.0 <= score <= 1.0 else None  # NaN compares false


def applied_water_status(notes) -> str:
    """حالةُ الماء المضاف من أعلام القيد — مشتقّةٌ من ``notes`` لا من قائمةٍ ثانية.

    حالةُ اليوم نفسِه تتقدّم على الموروثة: ريٌّ مجهولٌ اليوم يُسمّى باسمه.
    """
    if "irrigation_unobserved" in notes:
        return APPLIED_WATER_UNRECORDED
    if "irrigation_volume_untracked" in notes:
        return APPLIED_WATER_VOLUME_UNTRACKED
    if "irrigation_unknown_inherited" in notes:
        return APPLIED_WATER_INHERITED_UNKNOWN
    # Copilot on #1342: a skipped day whose irrigation is unknown makes the carried balance
    # uncertain even when today's irrigation is recorded, so the bridge must not auto-approve it.
    if "missing_days_irrigation_unobserved" in notes:
        return APPLIED_WATER_UNRECORDED
    if "missing_days_irrigation_volume_untracked" in notes:
        return APPLIED_WATER_VOLUME_UNTRACKED
    return APPLIED_WATER_RECORDED


def irrigation_known(status: str | None) -> bool | None:
    """هل حدُّ الريّ في الميزان مقيس؟ ``None`` = القيد لم يُعلِن (يدويّ/قديم) — لا يُفترَض."""
    if status is None:
        return None
    return status == APPLIED_WATER_RECORDED


def depletion_is_upper_bound(status: str | None, depletion_mm) -> bool:
    """الاستنزافُ حدٌّ أعلى لا تقدير: ريٌّ مجهولٌ في السلسلة واستنزافٌ محسوبٌ فوق الصفر.

    حدٌّ أعلى صفرٌ ليس حدّاً بل قيمةٌ مضبوطة (الحقيقيّ ∈ [0, 0]) — فلا يُسقَط.
    """
    if status not in _APPLIED_WATER_UNKNOWN or depletion_mm is None:
        return False
    return float(depletion_mm) > 0.0


def _carries_unknown_applied_water(prev_status: str | None, prev_depletion_mm: float) -> bool:
    """هل يُحيّز ريٌّ مجهولٌ في قيد الأمس استنزافَ اليوم؟ (المرساةُ الصفريّة تقطع الإرث)."""
    return prev_status in _APPLIED_WATER_UNKNOWN and prev_depletion_mm > 0.0


def _zero_is_exact(older) -> bool:
    """A computed zero is exact unless it rests on a balance that may be too low."""
    from api.water_ledger_inputs import measured_start

    for row in older:
        notes = ledger_notes_from_decision(row.get("decision"))
        if notes is not None and DIRECTION_UNKNOWN_NOTE in notes:
            return False
        if row.get("depletion_mm") is None:
            continue  # no balance to anchor, even if a former start is still noted
        if notes is None or _BOOTSTRAP_NOTE in notes or measured_start(row) is not None:
            return True  # a start of its own
    return True


def ledger_chain_applied_water_status(rows) -> str | None:
    """حالةُ الماء المضاف **للسلسلة** التي يقوم عليها أحدثُ قيد — لا ليومه وحدَه.

    ``rows``: قيودُ الدفتر للحقل، الأحدثُ أوّلاً، كلٌّ بمفتاحَي ``decision`` و``depletion_mm``.
    يمشي إلى الخلف حتّى مرساة: قيدٌ يدويّ (الإنسان سيّد الدفتر) · استنزافٌ صفر (مضبوط، إلّا
    فوق قيدٍ مجهول الاتّجاه: ``_zero_is_exact``) ·
    تهيئةٌ بريٍّ مقيس. قيدٌ ريُّه مجهولٌ قبل المرساة ⇒ ``inherited_unknown``. **ونفادُ النافذة
    بلا مرساة ⇒ ``inherited_unknown``**: لا دليلَ أنّ السلسلة بدأت من حالةٍ معلومة، والغيابُ
    لا يُقرأ «مُسجَّلاً».

    ``None`` حين لا قيد أو حين أحدثُ قيدٍ يدويّ/قديم — لا يُدَّعى عنه ما لم يُعلِنه.
    """
    # A row without a balance (a skipped day's report, whatever is noted on it) anchors nothing:
    # today's balance goes past it to the one before. What the worker's own notes on it leave
    # unknown still counts: a later balance may rest on one that was cleared since.
    rows = list(rows)
    head_at = next((i for i, row in enumerate(rows) if row.get("depletion_mm") is not None), None)
    if head_at is None:
        return None
    rows = rows[head_at:]
    head = ledger_notes_from_decision(rows[0].get("decision"))
    if head is None:
        return None
    own = applied_water_status(head)
    if own != APPLIED_WATER_RECORDED:
        return own
    for at, row in enumerate(rows):
        notes = ledger_notes_from_decision(row.get("decision"))
        depletion = row.get("depletion_mm")
        if notes is not None and DIRECTION_UNKNOWN_NOTE in notes:
            return APPLIED_WATER_INHERITED_UNKNOWN  # no known beginning, whatever its figure
        if depletion is None:
            if notes is not None and applied_water_status(notes) != APPLIED_WATER_RECORDED:
                return APPLIED_WATER_INHERITED_UNKNOWN
            continue  # a remark, or a cleared balance, is not a new start
        if notes is None:
            return APPLIED_WATER_RECORDED
        if depletion is not None and float(depletion) <= 0.0:
            exact = _zero_is_exact(rows[at + 1 :])
            return APPLIED_WATER_RECORDED if exact else APPLIED_WATER_INHERITED_UNKNOWN
        if applied_water_status(notes) != APPLIED_WATER_RECORDED:
            return APPLIED_WATER_INHERITED_UNKNOWN
        if _BOOTSTRAP_NOTE in notes:
            return APPLIED_WATER_RECORDED
    return APPLIED_WATER_INHERITED_UNKNOWN


def ledger_notes_from_decision(decision: str | None) -> list[str] | None:
    """أعلامُ القيد الآليّ من عمود ``decision`` المخزَّن (``auto:a;b`` · ``auto:daily_balance``).

    ``None`` لقيدٍ لم يكتبه العامل (يدويّ أو قديم): لا يُدَّعى عنه ما لم يُعلِنه.
    """
    if not isinstance(decision, str) or not decision.startswith("auto:"):
        return None
    body = decision[len("auto:") :]
    if body == "daily_balance":
        return []
    return [note for note in body.split(";") if note]


#: The day's threshold (RAW) is the fraction an expert activated: ``name:<audit id>``.
EXPERT_FRACTION_NOTE = "depletion_fraction_expert"


def expert_fraction_version(decision: str | None) -> str | None:
    """The activation whose fraction set this row's RAW, or ``None``."""
    for note in ledger_notes_from_decision(decision) or []:
        name, _, version = note.partition(":")
        if name == EXPERT_FRACTION_NOTE and version:
            return version
    return None


def never_computed(row, auto_created_by: str = AUTO_CREATED_BY) -> bool:
    """A worker's row that holds a day's water and no balance: the worker never computed the day.

    It always writes a balance and its own flags, so a day without a balance whose ``decision`` is
    a person's remark is still not computed.
    """
    return row["created_by"] == auto_created_by and (
        row["decision"] is None
        or (row["depletion_mm"] is None and ledger_notes_from_decision(row["decision"]) is None)
    )


async def resolve_applied_water_status(conn, field_id, latest_row) -> str | None:
    """حالةُ الماء المضاف لأحدث قيد، **موروثةً** عبر السلسلة حين يقول اليومُ «مُسجَّل».

    علَمُ القيد يوميٌّ لا يرث: يومٌ مُسجَّلٌ فوق أيّامٍ بلا سجلّ استنزافُه الموروث مبنيٌّ على
    ريٍّ مجهول (UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01)، فتُمشى السلسلةُ إلى
    مرساتها. ``None`` لقيدٍ لم يكتبه العامل (يدويّ/قديم): لا يُفترَض «مُسجَّلاً».
    """
    notes = ledger_notes_from_decision(latest_row.get("decision")) if latest_row else None
    status = applied_water_status(notes) if notes is not None else None
    if status == APPLIED_WATER_RECORDED:
        from api.water_ledger_compute import last_entry_day

        chain = await conn.fetch(
            "SELECT ledger_date, depletion_mm, decision FROM water_ledger "
            "WHERE field_id = $1 AND ledger_date <= $3 "
            "AND (ledger_date < $3 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL) "
            "ORDER BY ledger_date DESC LIMIT $2",
            field_id,
            LEDGER_CHAIN_WINDOW,
            last_entry_day(),
        )
        status = ledger_chain_applied_water_status([dict(r) for r in chain])
    if (
        latest_row
        and status in (None, APPLIED_WATER_RECORDED)
        and (await provisional_automatic_runs(conn, field_id))["blocking"]
    ):
        # Applied water no balance holds, a person's newest one included (None): it is an upper
        # bound until the water is booked or re-anchored (APPLIED-IRRIGATION-NEVER-MEASURED-01).
        status = APPLIED_WATER_VOLUME_UNTRACKED
    return status


# v316 may not be applied yet: probe the column first, so the read never aborts the caller's
# transaction on a database without it (and then there is no automatic run to find). The
# catalogue is readable by every role; information_schema hides a table the role cannot read,
# and "cannot read" must raise below, never pass for "no run" (a recorded balance).
_V316_PROFILE_COLUMN_SQL = (
    "SELECT 1 AS present FROM pg_attribute WHERE attrelid ="
    " to_regclass('as_applied_irrigation_runs') AND attname = 'application_profile'"
    " AND NOT attisdropped"
)


def run_closed_sql(run: str) -> str:
    """When valve run ``run`` (an alias of ``irrigation_runs``) without a stop time ended, or NULL.

    An older CLOSE ended the newest run of its valve only and left the others ``running``. The
    valve is one thing: the CLOSE that ended a run opened later ended this one too, and so did the
    one that left the valve recorded closed. The earliest of them is when the water stopped. A
    run's age says nothing, and a valve still recorded open ends nothing.
    """
    return (
        "(SELECT min(c.closed) FROM ("
        "SELECT v.last_changed_at AS closed FROM irrigation_valves v"
        f" WHERE v.valve_id = {run}.valve_id AND v.tenant_id = {run}.tenant_id"
        " AND v.status = 'closed'"
        " UNION ALL"
        " SELECT n.stopped_at FROM irrigation_runs n"
        f" WHERE n.valve_id = {run}.valve_id AND n.tenant_id = {run}.tenant_id"
        f" AND n.status = 'completed' AND n.started_at > {run}.started_at) c"
        f" WHERE c.closed > {run}.started_at)"
    )


#: Every water the platform has evidence of since ``$3``, whatever became of it. Python decides
#: which of it today's balance holds (:class:`_Balance`). ``day`` is the ledger day whose row would
#: hold it, ``last_day`` the local day it ended on, ``booked`` a verified booking into that row.
#:
#: * a registered valve run with a device-confirmed open (booked: 'reconciled' only, a 'persisted'
#:   reconciliation is verified water that did NOT enter the balance);
#: * a dispatched OPEN no run holds as its confirmed open, unless the log shows that it cannot have
#:   run: refused by the device or before dispatch, or simulated. ``publish_failed`` shows no such
#:   thing (actuator-service writes it for a broker that was down and for a lost PUBACK alike), and
#:   nor does ``expired`` (no answer, or an answer that came too late). The field is the command's
#:   own (the valve may be moved, unassigned or deleted since), or the device's when it names none.
#:   It needs neither the settlement task nor decision-service;
#: * a manual irrigation that was started, whatever state it is in since;
#: * a valve run of the platform's own table: a completed one of a stored 0 mm is no water (the
#:   worker reads it so too), one without a volume is an unmeasured irrigation, and one that
#:   nobody stopped ends when its valve is known to have closed (:func:`run_closed_sql`), or never;
#: * a completed operation of the farm ledger. It has a day and no time: it ended with its day, or
#:   on the day of a person's own balance when it was recorded.
_WATER_SQL = f"""
SELECT 'automatic' AS source, r.execution_plan_id AS name, TRUE AS registered,
       w.ledger_date AS day, (c.ended AT TIME ZONE $2)::date AS last_day, c.ended,
       w.ledger_date IS NOT NULL AS booked, NULL::float8 AS volume_mm, TRUE AS completed
  FROM as_applied_irrigation_runs r
  CROSS JOIN LATERAL (
       SELECT COALESCE(max(x.observed_at) FILTER (WHERE x.state <> ALL($7::text[])),
                       min(x.observed_at) FILTER (WHERE x.state = ANY($7::text[]))
                         + make_interval(secs => $6)) AS ended,
              count(*) FILTER (WHERE x.state = ANY($7::text[])) AS opens
         FROM as_applied_irrigation_receipts x
        WHERE x.run_id = r.id AND x.tenant_id = r.tenant_id) c
  LEFT JOIN irrigation_water_ledger_reconciliations w
         ON w.run_id = r.id AND w.tenant_id = r.tenant_id AND w.status = 'reconciled'
 WHERE r.field_id = $1 AND r.application_profile = 'fixed_block_valve' AND c.opens > 0
   AND (w.ledger_date IS NULL OR w.ledger_date >= $3::date - 1)
UNION ALL
SELECT 'automatic', COALESCE(x.payload ->> 'execution_plan_id', x.command_id, x.log_id::text),
       FALSE, NULL, (e.ended AT TIME ZONE $2)::date, e.ended, FALSE, NULL, TRUE
  FROM fields f JOIN device_commands_log x
    ON x.tenant_id = f.tenant_id
   AND x.sent_at >= ($3::date::timestamp AT TIME ZONE $2) - interval '1 day'
 CROSS JOIN LATERAL (
       SELECT COALESCE(x.device_acked_at, x.published_at, x.sent_at)
              + make_interval(secs => $6) AS ended) e
 WHERE f.field_id = $1
   AND x.triggered_by = $4 AND lower(btrim(x.command)) = ANY($5::text[])
   AND COALESCE(NULLIF(x.payload ->> 'field_id', ''), (SELECT d.field_id FROM iot_devices d
        WHERE d.device_id = x.device_id AND d.tenant_id = x.tenant_id)) = $1
   AND COALESCE(x.delivery_state, x.status, 'untracked')
       NOT IN ('device_rejected', 'simulated', 'blocked', 'rejected')
   AND NOT EXISTS (
       SELECT 1 FROM as_applied_irrigation_runs r
         JOIN as_applied_irrigation_receipts y ON y.run_id = r.id AND y.tenant_id = r.tenant_id
        WHERE r.tenant_id = x.tenant_id
          AND r.execution_plan_id = x.payload ->> 'execution_plan_id'
          AND y.receipt_id = 'cmd:' || x.command_id AND y.state = ANY($7::text[]))
UNION ALL
SELECT 'manual', 'manual:' || m.execution_id, FALSE, w.ledger_date,
       (e.ended AT TIME ZONE $2)::date, e.ended, w.ledger_date IS NOT NULL, NULL, TRUE
  FROM irrigation_manual_executions m
 CROSS JOIN LATERAL (SELECT COALESCE(m.stopped_at, $9::timestamptz) AS ended) e
  LEFT JOIN irrigation_manual_ledger_reconciliations w
         ON w.execution_id = m.execution_id AND w.tenant_id = m.tenant_id
 WHERE m.field_id = $1 AND m.started_at IS NOT NULL
   AND (w.ledger_date IS NULL OR w.ledger_date >= $3::date - 1)
UNION ALL
SELECT 'run', 'irrigation_run:' || i.id, FALSE, (i.started_at AT TIME ZONE $2)::date,
       (e.ended AT TIME ZONE $2)::date, e.ended, FALSE, i.volume_mm::float8,
       i.status = 'completed'
  FROM irrigation_runs i
 CROSS JOIN LATERAL (
       SELECT COALESCE(i.stopped_at, {run_closed_sql("i")}, $9::timestamptz) AS ended) e
 WHERE i.field_id = $1
   AND (e.ended >= $3::date::timestamp AT TIME ZONE $2
        OR i.started_at >= $3::date::timestamp AT TIME ZONE $2)
   AND NOT (i.status = 'completed' AND i.volume_mm IS NOT DISTINCT FROM 0)
UNION ALL
SELECT 'farm', 'farm_operation:' || o.operation_id, FALSE, w.record_date, w.record_date,
       GREATEST(w.created_at, o.updated_at), FALSE, NULL, TRUE
  FROM farm_water_records w JOIN farm_operation_ledger o
    ON o.operation_id = w.operation_id AND o.tenant_id = w.tenant_id
 WHERE w.field_id = $1 AND w.record_date >= $3::date AND w.record_date <= $8::date
   AND o.status = 'completed' AND w.water_volume_m3 IS DISTINCT FROM 0
"""

_LEDGER_ROWS_SQL = (
    "SELECT ledger_date, depletion_mm, decision, created_by, created_at, updated_at,"
    " irrigation_reported_by,"
    " irrigation_source, etc_mm, rain_mm, rain_source, rain_provenance, irrigation_mm, taw_mm,"
    " raw_mm, confidence"
    " FROM water_ledger WHERE field_id = $1 AND ledger_date <= $3"
    " ORDER BY ledger_date DESC LIMIT $2"
)

#: The end of water that nobody saw stop: after every entry, and a time every driver can read.
_NOT_ENDED = _dt.datetime(9000, 1, 1, tzinfo=_dt.UTC)

#: Two sums of the same stored depths differ by rounding only (mm).
_SAME_DEPTH_MM = 0.005

#: When this tenant's ledger began to keep the time of an entry. Since then ``created_at`` of a row
#: a person wrote is when they stated its balance, or its total when it has none. In an older row it
#: is when the row was opened, which is the earliest that entry can have been. The setting is written
#: once, with the first entry a person makes through this code, and only its own ``created_at``
#: counts. Without it every row is an older one.
REPORT_TIMES_SETTING = "water_report_times_since"

#: ``<this>:<day>``: a day whose balance and irrigation a person entered through code that did not
#: keep which came first. The irrigation may be missing from the balance.
ENTRY_ORDER_NOT_KEPT = "entry_order_not_kept"

#: ``<this>:<day>``: a computed day whose balance is not the one the days before it give now, or
#: for which that cannot be told.
NOT_RECOMPUTED = "ledger_day_not_recomputed"

_REPORT_TIMES_SQL = (
    "SELECT s.created_at FROM fields f JOIN settings s ON s.tenant_id = f.tenant_id"
    " WHERE f.field_id = $1 AND s.scope = 'irrigation' AND s.key = $2"
)
_KEEP_REPORT_TIMES_SQL = (
    "INSERT INTO settings (setting_id, tenant_id, scope, key, updated_by, created_at, updated_at)"
    " SELECT 'set_' || substr(md5(tenant_id::text || $2), 1, 32), tenant_id, 'irrigation', $2,"
    " $3, now(), now() FROM fields WHERE field_id = $1"
    " ON CONFLICT (tenant_id, scope, key) DO NOTHING"
)


async def keep_report_times(conn, field_id: str) -> None:
    """From now on ``created_at`` of a person's entry is the time of the entry."""
    await conn.execute(_KEEP_REPORT_TIMES_SQL, field_id, REPORT_TIMES_SETTING, AUTO_CREATED_BY)


def _legacy_as_applied(row) -> bool:
    return row["decision"] in _LEGACY_AS_APPLIED_DECISIONS


def starts_itself(row) -> bool:
    """Does the worker's ``row`` owe nothing to the balance before it, so far as it says?"""
    notes = ledger_notes_from_decision(row["decision"]) or []
    return _BOOTSTRAP_NOTE in notes or CALIBRATED_ANCHOR_NOTE in notes or stated_over(row)


def _water_after_balance(row) -> list[str]:
    """The water a person put on a day after they had stated its balance: it is not in the figure,
    and the next day starts from the figure alone. Rain counts like irrigation; a day's rain that
    was corrected afterwards does too, as nobody said which amount the balance knew."""
    from api.water_ledger_inputs import stored_rain_provenance

    names = []
    if row["irrigation_reported_by"] is not None:
        names.append(f"irrigation_reported_after_balance:{row['ledger_date']}")
    stated = (stored_rain_provenance(row) or {}).get("stated_at")
    if stated and row["rain_mm"] and _dt.datetime.fromisoformat(stated) > row["created_at"]:
        names.append(f"rain_reported_after_balance:{row['ledger_date']}")
    return names


def ledger_anchor(
    rows, days=None, runs: Mapping | None = None
) -> tuple[_dt.date | None, _dt.datetime | None, list[str]]:
    """The newest day today's balance rests on that owes nothing to the days before it.

    ``rows``: the field's balances, newest first; ``days``: all its rows, those without a balance
    included; ``runs``: the completed valve runs of the skipped days. Returns the day, when a
    person stated it (``None`` for the worker's own) and the days since whose balance is not the
    one its water gives: reported after a person stated it, computed on another past, or not to
    be told (:func:`computed_again`). An anchor is:

    * a worker's bootstrap, or its zero (an upper bound of zero is exact) unless the row shows that
      it was computed from another start, or it rests on a balance that may be too low;
    * a person's depletion, zero included, when every later balance is the one it gives.
    """
    from api.water_ledger_compute import computed_again
    from api.water_ledger_inputs import SAME_BALANCE_MM, measured_start

    if not rows:
        return None, None, []
    unbounded = False  # does the row stand on a balance whose error has no known direction?
    #: Of each balance: is it no lower than the truth, and is it the one its figures give on the
    #: balance before it (``None``: that cannot be told)? The oldest has none before it.
    read: list[tuple[bool, bool | None, bool]] = []
    before = None
    for row in reversed(rows):
        notes = ledger_notes_from_decision(row["decision"]) or []
        again = None
        if row["created_by"] == AUTO_CREATED_BY:
            again = computed_again(row, before, days or rows, runs or {})
        by = None if again is None else again["depletion_mm"] - float(row["depletion_mm"])
        unread = False
        if before is not None and row["created_by"] == AUTO_CREATED_BY:
            unread = by is None and not starts_itself(row)
        elif before is not None and _legacy_as_applied(row):
            # It stood on the days before it, and keeps nothing to compute it from again.
            unread = before["updated_at"] > row["updated_at"]
        if DIRECTION_UNKNOWN_NOTE in notes or unread or (by is not None and by > SAME_BALANCE_MM):
            unbounded = True
        elif (
            (row["created_by"] != AUTO_CREATED_BY and not _legacy_as_applied(row))
            or _BOOTSTRAP_NOTE in notes
            or measured_start(row) is not None
            or stated_over(row)
        ):
            unbounded = False  # a start of its own
        read.append((not unbounded, None if by is None else abs(by) <= SAME_BALANCE_MM, unread))
        before = row
    read.reverse()

    missing: list[str] = []
    rests = True
    for row, (sound, link, unread) in zip(rows, read, strict=True):
        day = row["ledger_date"]
        if link is False or unread:
            missing.append(f"{NOT_RECOMPUTED}:{day}")
        if row["created_by"] == AUTO_CREATED_BY:
            notes = ledger_notes_from_decision(row["decision"]) or []
            zero = float(row["depletion_mm"]) <= 0 and sound
            starts = _BOOTSTRAP_NOTE in notes and not stated_over(row)
            if starts or (zero and link is not False):
                return day, None, missing
            rests = rests and link is True
        elif _legacy_as_applied(row):
            rests = False
        else:
            missing += _water_after_balance(row)
            if rests:
                return day, row["created_at"], missing
    return None, None, missing


class _Balance:
    """Which water the field's newest balance holds: read from the ledger's rows, never guessed.

    It rests on ``anchor`` (:func:`ledger_anchor`) and on the rows since. Water is in it when the
    anchor followed it, or when the row of its day since the anchor holds it and no person has
    stated a later day's balance before that water ended.
    """

    def __init__(
        self,
        rows,
        today: _dt.date,
        tz: str,
        times_since: _dt.datetime | None = None,
        runs: Mapping | None = None,
    ):
        from api.water_ledger_inputs import measured_start

        self.today, self.tz, self.times_since = today, tz, times_since
        self.days = {row["ledger_date"]: row for row in rows}
        balances = [row for row in rows if row["depletion_mm"] is not None]
        self.anchor, self.stated_at, self.missing = ledger_anchor(balances, rows, runs)
        self.missing += [
            f"{ENTRY_ORDER_NOT_KEPT}:{row['ledger_date']}"
            for row in balances
            if (self.anchor is None or row["ledger_date"] >= self.anchor)
            and not self._entry_times_kept(row)
            and self._order_unknown(row)
        ]
        self.balance_days = sorted(row["ledger_date"] for row in balances)
        self.newest = self.balance_days[-1] if balances else None
        self.stated = [row for row in balances if self._persons(row)]
        #: The newest measured start since the anchor, and its day: what is older reached the
        #: balance through the reading alone.
        self.measured = next(
            (
                (row["ledger_date"], start.observed_at)
                for row in balances
                if (self.anchor is None or row["ledger_date"] > self.anchor)
                and (start := measured_start(row)) is not None
            ),
            None,
        )

    @staticmethod
    def _owned(row) -> bool:
        return row["created_by"] != AUTO_CREATED_BY and not _legacy_as_applied(row)

    def _order_unknown(self, row) -> bool:
        """May the irrigation of this older row have been entered after the balance beside it?"""
        if not row["irrigation_mm"] or row["updated_at"] <= row["created_at"]:
            return False
        if self._persons(row):
            return row["irrigation_reported_by"] is None and row["irrigation_source"] is None
        return stated_over(row) and row["irrigation_reported_by"] is not None

    def _persons(self, row) -> bool:
        return self._owned(row) and row["depletion_mm"] is not None

    def _states_water(self, row) -> bool:
        """A person's row that says how much water the day had, and nothing of its balance."""
        return (
            self._owned(row)
            and row["depletion_mm"] is None
            and row["irrigation_mm"] is not None
            and row["irrigation_source"] is None
        )

    def _day_starts(self, day: _dt.date) -> _dt.datetime:
        return _dt.datetime.combine(day, _dt.time(), ZoneInfo(self.tz))

    def since(self) -> _dt.date:
        """The first day whose water may be missing."""
        if self.anchor is None:
            return self.today - _dt.timedelta(days=LEDGER_CHAIN_WINDOW)
        if self.stated_at is None:
            return self.anchor
        # An entry may be dated ahead of the day it was made on.
        return min(self.anchor, self.stated_at.astimezone(ZoneInfo(self.tz)).date())

    def _entry_times_kept(self, row) -> bool:
        """Is ``created_at`` when a person stated what is in ``row``?"""
        return self.times_since is not None and row["created_at"] >= self.times_since

    def _reported_by(self, row) -> _dt.datetime:
        """The latest a person can have said how much water the day of ``row`` had: not after the
        row was last written, nor after entry times were kept, unless ``created_at`` is that time.
        """
        latest = min(row["updated_at"], self.times_since or _NOT_ENDED)
        return max(row["created_at"], latest)

    def _read_before(self, day: _dt.date, ended: _dt.datetime) -> bool:
        """Did the balance start from a reading taken before this older water had ended?"""
        return self.measured is not None and day < self.measured[0] and ended > self.measured[1]

    def followed(self, last_day: _dt.date, ended: _dt.datetime) -> bool:
        """Was the anchor of a later day (the worker's), or stated once the water had ended?"""
        if self.anchor is None or self._read_before(last_day, ended):
            return False
        if self.stated_at is None:
            return self.anchor > last_day
        return self.anchor >= last_day and self.stated_at >= ended

    def reaches(self, day: _dt.date, ended: _dt.datetime) -> bool:
        """Does what the row of ``day`` holds go on into the newest balance?"""
        if self.newest is None or day > self.newest:
            return False
        if (self.anchor is not None and day < self.anchor) or self._read_before(day, ended):
            return False
        return all(row["created_at"] >= ended for row in self.stated if row["ledger_date"] >= day)

    def holds(self, water, runs) -> bool:
        """``runs``: the known depth of the completed valve runs of each day."""
        day, ended = water["day"], water["ended"]
        row = self.days.get(day)
        if water["source"] == "farm" and not (row and self._persons(row)):
            ended = min(ended, self._day_starts(day + _dt.timedelta(days=1)))
        if self.followed(water["last_day"], ended):
            return True
        if day is None or not self.reaches(day, ended):
            return False
        if row is not None and self._persons(row):
            return water["last_day"] <= day  # stated after it ended: ``reaches`` asked
        if row is not None and (is_persons_total(row) or self._states_water(row)):
            # The day's whole water, as a person knew it when they reported it.
            # ``created_at`` is that time, or in an older row the earliest it can have been.
            return row["created_at"] >= water["ended"]
        if water["source"] == "farm":
            # On a day a person owns the projection no longer writes, so its figure may be old.
            return (
                row is not None
                and row["irrigation_source"] == "farm_ledger"
                and not self._owned(row)
            )
        if water["source"] != "run":
            return True  # it has a day because it is booked on it
        if not water["completed"] or (row is not None and row["irrigation_reported_by"]):
            return False  # the worker sums completed runs, and none on a day with a report
        return self._run_counted(water, row, runs)

    def _run_counted(self, run, row, runs) -> bool:
        if row is not None and row["depletion_mm"] is not None:
            if run["volume_mm"] is None:
                return "irrigation_volume_untracked" in (
                    ledger_notes_from_decision(row["decision"]) or []
                )
            return abs(float(row["irrigation_mm"] or 0) - runs[run["day"]]) <= _SAME_DEPTH_MM
        # A skipped day: the next balance counted it if it had ended when that day began.
        after = min(d for d in self.balance_days if d > run["day"])
        return self._persons(self.days[after]) or run["ended"] <= self._day_starts(after)

    def _rain_known(self, row, day_ends: _dt.datetime) -> _dt.datetime | None:
        """When the rain of this row was known: as a person stated it, or once the day of a gauge
        was over. ``None``: no rain, a model's, an older entry that kept no time, or a gauge's on a
        day whose balance a person stated: the worker writes there no more, so they came after it.
        """
        from api.water_ledger_inputs import (
            RAIN_SOURCE_FIELD_MEASURED,
            RAIN_SOURCE_STATION_OBSERVED,
            stored_rain_provenance,
        )

        if not row["rain_mm"]:
            return None
        if row["rain_source"] in (RAIN_SOURCE_STATION_OBSERVED, RAIN_SOURCE_FIELD_MEASURED):
            return None if self._persons(row) else day_ends
        stated = (stored_rain_provenance(row) or {}).get("stated_at")
        return min(_dt.datetime.fromisoformat(stated), day_ends) if stated else None

    def reports_not_reached(self) -> list[str]:
        """Days whose reported water is in a row the newest balance does not rest on."""
        out = []
        for day, row in sorted(self.days.items()):
            if day > self.today:
                continue
            day_ends = self._day_starts(day + _dt.timedelta(days=1))
            names = _water_after_balance(row) if self._persons(row) else []
            rain = self._rain_known(row, day_ends)
            if (
                rain is not None
                and f"rain_reported_after_balance:{day}" not in names
                and not self.followed(day, rain)
                and not self.reaches(day, rain)
            ):  # a balance dated ahead was stated before this rain
                out.append(f"rain_not_in_balance:{day}")
            if names:
                # Reported after that day's balance, and an entry dated ahead was stated before
                # the day was over. (The rows since the anchor are in ``missing``.)
                if not self.followed(day, day_ends):
                    out += [name for name in names if name not in self.missing]
            elif f"{ENTRY_ORDER_NOT_KEPT}:{day}" in self.missing:
                continue  # named already
            elif row["irrigation_mm"] and (
                # A farm record has a time of its own, and is asked for by it.
                is_persons_total(row) or self._owned(row) and row["irrigation_source"] is None
            ):
                ended = min(self._reported_by(row), day_ends)
                if not self.followed(day, ended) and not self.reaches(day, ended):
                    out.append(f"irrigation_reported_not_in_balance:{day}")
        return out


def stated_over(row) -> bool:
    """A worker's computed row whose balance a person replaced before that took the row over."""
    return (
        row["created_by"] == AUTO_CREATED_BY
        and row["depletion_mm"] is not None
        and row["taw_mm"] is None
        and ledger_notes_from_decision(row["decision"]) is not None
    )


def is_persons_total(row) -> bool:
    """A worker's day whose water a person reported: the day's whole water when they did."""
    reporter = row["irrigation_reported_by"]
    return (
        row["created_by"] == AUTO_CREATED_BY
        and reporter is not None
        and not reporter.startswith(("as_applied:", "manual_as_applied:"))
        and row["irrigation_source"] is None
    )


#: What a held field's reasons say to a person. Any other name is a record of water by its id.
_HOLD_REASON_AR = {
    ENTRY_ORDER_NOT_KEPT: (
        "أُدخل ليوم {day} استنزافٌ وريٌّ قبل أن يحفظ النظامُ وقتَ الإدخال، فقد يكون الريُّ بعد "
        "الاستنزاف وغيرَ محسوبٍ فيه"
    ),
    "irrigation_reported_after_balance": "سُجِّل ريٌّ ليوم {day} بعد إدخال استنزافه، فهو ليس محسوباً فيه",
    "rain_reported_after_balance": "سُجِّل مطرُ يوم {day} أو صُحِّح بعد إدخال استنزافه، فقد لا يكون محسوباً فيه",
    "rain_not_in_balance": "المطرُ المسجَّل ليوم {day} ليس في الاستنزاف الحاليّ",
    "irrigation_reported_not_in_balance": "الريُّ المسجَّل ليوم {day} ليس في الاستنزاف الحاليّ",
    NOT_RECOMPUTED: (
        "تغيّر ماءُ يوم {day} أو رصيدُ يومٍ قبله ولم يُعَد حسابُ يوم {day} عليه. يُعاد في دورة "
        "العامل التالية إن أمكن"
    ),
}
_WATER_NOT_IN_BALANCE = "water_not_in_balance"
_WATER_NOT_IN_BALANCE_AR = "ماءٌ مسجَّل لا يثبت أنّه محسوبٌ في الاستنزاف"


async def _ledger_until_tomorrow(conn, field_id):
    """The field's ledger, newest first, without a day dated later than an entry may be: a mistyped
    year would otherwise stand as the newest balance and answer for the water of today."""
    from api.water_ledger_compute import last_entry_day

    return await conn.fetch(_LEDGER_ROWS_SQL, field_id, LEDGER_CHAIN_WINDOW, last_entry_day())


def marked_days(rows) -> list[str]:
    """The days since the last start that carry the mark of a past that did not reach them.

    ``rows``: the field's ledger, newest first. Their notes alone make the status unknown.
    """
    from api.water_ledger_inputs import measured_start

    marks = {DIRECTION_UNKNOWN_NOTE, "irrigation_unknown_inherited"}
    read = [
        (row, ledger_notes_from_decision(row["decision"]))
        for row in rows
        if row["depletion_mm"] is not None
    ]
    while read and not marks.intersection(read[-1][1] or []):
        read.pop()  # nothing marked is older than the days left
    out = []
    for at, (row, notes) in enumerate(read):
        if notes is None:
            break
        if float(row["depletion_mm"]) <= 0 and _zero_is_exact([r for r, _notes in read[at:]]):
            break
        if marks.intersection(notes):
            out.append(f"{NOT_RECOMPUTED}:{row['ledger_date']}")
        if _BOOTSTRAP_NOTE in notes or measured_start(row) is not None or stated_over(row):
            break
    return out


def hold_in_words(field_id: str, field_name: str | None, names: Sequence[str]) -> dict | None:
    """What a person reads of a held field. Codes, dates and record ids have keys of their own."""
    reasons = []
    for name in names:
        code, _, day = name.partition(":")
        if code in _HOLD_REASON_AR:
            text = _HOLD_REASON_AR[code].format(day=day)
            reasons.append({"code": code, "ledger_date": day, "text_ar": text})
        else:
            text = _WATER_NOT_IN_BALANCE_AR
            reasons.append({"code": _WATER_NOT_IN_BALANCE, "record": name, "text_ar": text})
    if not reasons:
        return None
    return {
        "field_id": field_id,
        "field_name": field_name,
        "reasons": reasons,
        "freed_by": "new_depletion_entry",
        "entry_column": "depletion_mm",
        "message_ar": (
            f"الحقل {field_name or field_id}: رصيدُ الماء موقوف، لأنّ ماءً قد لا يكون محسوباً فيه. فلا يُعتمَد "
            "للريّ الآليّ، ويُرفَض عليه هدفُ الريّ اليدويّ أيضاً. "
            "أغلِق أيَّ صمّامٍ مفتوح، وأوقِف أيَّ ريٍّ يدويٍّ بدأ ولم يُسجَّل إيقافُه، "
            "ثمّ أدخِل استنزافَ اليوم بعد انتهاء كلّ ريّ، فيُحرَّر الحقلُ فوراً. "
            "وإن كان الرقمُ هو المسجَّلَ لليوم نفسه فأدخِل استنزافَ اليوم التالي، "
            "وإن كان ليومٍ لاحقٍ رصيدٌ مُدخَلٌ مسبقاً فأدخِل رصيدَ ذلك اليوم من جديد."
        ),
    }


async def applied_water_hold(conn, field_id, status) -> dict | None:
    """Why the field's balance is not stated as recorded, and what frees it, for a person to read.

    ``None``: no water is known to be missing from the balance (``status`` alone says what is
    unknown, such as a day without any record of irrigation).
    """
    if status == APPLIED_WATER_RECORDED:
        return None
    names = (await provisional_automatic_runs(conn, field_id))["blocking"]
    names = names or marked_days(await _ledger_until_tomorrow(conn, field_id))
    if not names:
        return None
    found = await conn.fetch("SELECT name FROM fields WHERE field_id = $1", field_id)
    return hold_in_words(field_id, found[0]["name"] if found else None, names)


async def applied_water_facts(conn, field_id) -> dict:
    """The status of the field's newest balance and why it is held, as an answer carries them."""
    from api.irrigation_state_guard import fetch_latest_ledger_row

    latest = await fetch_latest_ledger_row(conn, field_id)
    status = await resolve_applied_water_status(conn, field_id, latest)
    hold = await applied_water_hold(conn, field_id, status) if latest else None
    return {"applied_water_status": status, "applied_water_hold": hold}


async def provisional_automatic_runs(conn, field_id) -> dict[str, list[str]]:
    """The field's applied water that is not in the balance, by plan id or by its own record.

    ``blocking``: not re-anchored since — the balance is an upper bound because of it.
    ``carried_unmeasured``: valve runs re-anchored since — unmeasured estimates, not blocking.
    """
    out: dict[str, list[str]] = {"blocking": [], "carried_unmeasured": []}
    if not await conn.fetch(_V316_PROFILE_COLUMN_SQL):  # no row: v316 not applied
        return out
    from api import irrigation_closed_loop_runtime as loop
    from api.water_ledger_compute import ledger_timezone, ledger_today, skipped_days_runs

    rows = await _ledger_until_tomorrow(conn, field_id)
    kept = await conn.fetch(_REPORT_TIMES_SQL, field_id, REPORT_TIMES_SETTING)
    since = kept[0]["created_at"] if kept else None
    between = await skipped_days_runs(conn, field_id, rows)
    balance = _Balance(rows, ledger_today(), ledger_timezone(), since, between)
    waters = await conn.fetch(
        _WATER_SQL,
        field_id,
        balance.tz,
        balance.since(),
        loop._DISPATCH_TRIGGERED_BY,
        sorted(loop.OPEN_COMMANDS),
        float(loop.ACTUATOR_MAX_OPEN_SECONDS),
        sorted(loop.START_RECEIPT_STATES),
        balance.today,
        _NOT_ENDED,
    )
    runs: dict[_dt.date, float] = {}
    for w in waters:
        if w["source"] == "run" and w["completed"]:
            runs[w["day"]] = runs.get(w["day"], 0.0) + (w["volume_mm"] or 0.0)
    held, anchored = set(), set()
    for w in waters:
        if not balance.holds(w, runs):
            held.add(w["name"])
        elif w["registered"] and not w["booked"]:
            anchored.add(w["name"])
    out["blocking"] = [*balance.missing, *balance.reports_not_reached(), *sorted(held)]
    out["carried_unmeasured"] = sorted(anchored - held)
    return out


#: Decisions the as-applied writers stored on rows they took before they wrote as reports.
#: Their depletion was ``before - applied`` on the same chain, so they are not anchors.
_LEGACY_AS_APPLIED_DECISIONS = frozenset({"measured_as_applied", "verified_manual_as_applied"})

FORECAST_RAIN_LIMITATION = (
    "depletion_lower_bound_forecast_rain — the balance counts forecast precipitation that no "
    "archive has confirmed yet: if it did not fall, depletion is higher than shown (if more "
    'fell, lower). A "not due" verdict is withheld; a "due" one may water more than needed.'
)


def ledger_chain_forecast_rain(rows, *, auto_created_by: str = AUTO_CREATED_BY) -> dict | None:
    """Forecast rain the latest balance still rests on, walking back to an anchor.

    The daily worker books the day's FORECAST precipitation as ``rain_mm`` with
    ``rain_source='forecast'`` and rewrites it only when the archive fills (days later, and
    never after its window). Every consumer read ``depletion_mm`` as if that rain fell. Rain
    only lowers ``raw_depletion`` and the clip to ``[0, TAW]`` is monotone, so while such a
    row is in the chain the computed depletion is a LOWER bound of the true one.

    ``rows``: ledger rows newest first with ``ledger_date``, ``decision``, ``created_by``,
    ``rain_source``, ``rain_mm``, ``depletion_mm`` and ``taw_mm``. The walk stops at a person's
    balance (the human owns the ledger), a bootstrap row, or a balance clipped at TAW (a lower
    bound at TAW is exact). A day without a balance starts nothing, but its rain
    is named: a later balance may have been computed before this one was cleared. Returns the forecast-rain days and their total, or ``None``.
    """
    from api.water_ledger_inputs import RAIN_SOURCE_FORECAST

    days: list[str] = []
    total = 0.0
    for row in rows:
        decision, balanced = row.get("decision"), row.get("depletion_mm") is not None
        notes = ledger_notes_from_decision(decision)
        if (
            balanced
            and notes is None
            and row.get("created_by") != auto_created_by
            and decision not in _LEGACY_AS_APPLIED_DECISIONS
        ):
            break
        depletion, taw = row.get("depletion_mm"), row.get("taw_mm")
        if depletion is not None and taw is not None and float(depletion) >= float(taw) > 0:
            break
        rain = row.get("rain_mm")
        if row.get("rain_source") == RAIN_SOURCE_FORECAST and rain is not None and float(rain) > 0:
            days.append(str(row.get("ledger_date")))
            total += float(rain)
        if balanced and notes is not None and _BOOTSTRAP_NOTE in notes:
            break
    if not days:
        return None
    return {"forecast_rain_days": days, "forecast_rain_mm": round(total, 2)}


async def resolve_forecast_rain_in_chain(conn, field_id) -> dict | None:
    """:func:`ledger_chain_forecast_rain` over the field's ledger chain window."""
    from api.water_ledger_compute import last_entry_day

    chain = await conn.fetch(
        "SELECT ledger_date, depletion_mm, decision, created_by, rain_source, rain_mm, taw_mm "
        "FROM water_ledger WHERE field_id = $1 AND ledger_date <= $3 "
        "AND (ledger_date < $3 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL) "
        "ORDER BY ledger_date DESC LIMIT $2",
        field_id,
        LEDGER_CHAIN_WINDOW,
        last_entry_day(),
    )
    return ledger_chain_forecast_rain([dict(r) for r in chain])


_APPLIED_WATER_LIMITATION = {
    APPLIED_WATER_UNRECORDED: (
        "applied_water_unrecorded — لا سجلَّ ريٍّ لهذا الحقل في يوم القيد: الريُّ في "
        "الميزان مجهولٌ لا صفر، فالاستنزافُ وكمّيّةُ الريّ الموصى بها حدٌّ أعلى. "
        "سجّل الريّات أو أعلِن مصدرَ الماء قبل الاعتماد."
    ),
    APPLIED_WATER_VOLUME_UNTRACKED: (
        "applied_water_volume_untracked — رُصدت ريّةٌ بلا حجم: الماءُ المضاف أدنى "
        "تقدير، فالاستنزافُ وكمّيّةُ الريّ الموصى بها حدٌّ أعلى. ينتهي ذلك بحجز الماء المقيس "
        "أو بإدخال استنزاف اليوم بعد انتهاء الماء؛ فإن كان صمّامٌ في الحقل ما زال مسجَّلاً مفتوحاً "
        "فأغلِقه أوّلاً. وريّةُ الصمّام تنتهي أيضاً بتسجيل كمّيّتها كلّها في يوم بدئها بعد إغلاقه. والرقمُ نفسُه إن أُعيد لليوم نفسه لا يُثبت أنّه "
        "بعد الماء: إن لم يتغيّر الاستنزافُ حقّاً فأدخِل استنزاف اليوم التالي."
    ),
    APPLIED_WATER_INHERITED_UNKNOWN: (
        "applied_water_inherited_unknown — ريُّ يوم القيد مُسجَّل، لكنّ الاستنزافَ موروثٌ من "
        "أيّامٍ بلا سجلّ ريّ: الريُّ فيها مجهولٌ لا صفر، فالاستنزافُ حدٌّ أعلى. وإن خُفِّض بلاغُ ريٍّ سابقٌ أو غُيِّر "
        "استنزافُ يومٍ سابقٍ ولم يبلغه التصحيح فقد يكون الاستنزافُ أعلى من هذا الرقم. ينتهي ذلك "
        "بإدخال استنزاف اليوم."
    ),
}


def applied_water_limitation_notes(status: str | None, hold: dict | None = None) -> list[str]:
    """قيدُ المخرَج الذي يُسمّي **لماذا** الاستنزافُ حدٌّ أعلى (لا خصمَ ثانٍ من الثقة)."""
    notes = [_APPLIED_WATER_LIMITATION.get(status)]
    if hold:
        notes.append(f"applied_water_hold — {hold['message_ar']}")
    return [note for note in notes if note]


def depth_within(raw_mm: float, taw_mm: float) -> float:
    """``raw_mm`` clipped to ``[0, TAW]`` at two decimals, and never rounded up past the TAW.

    The root zone states its TAW at four decimals: a dry field at 100.006 mm was stored 100.01, and
    every reader that checks ``Dr <= TAW`` then refused the driest fields as inconsistent.
    """
    return min(round(min(max(raw_mm, 0.0), taw_mm), 2), taw_mm)


def compute_daily_ledger_entry(
    *,
    prev_depletion_mm: float | None,
    taw_mm: float,
    raw_mm: float,
    et0_mm: float,
    kc: float,
    rain_mm: float,
    irrigation_mm: float,
    irrigation_volume_untracked: bool = False,
    irrigation_unobserved: bool = False,
    rain_assumed_zero: bool = False,
    et0_reference_unavailable: bool = False,
    root_zone_texture_fallback: bool = False,
    depletion_fraction_default: bool = False,
    depletion_fraction_expert: str | None = None,
    depletion_fraction_expert_unread: bool = False,
    prev_applied_water_status: str | None = None,
    missing_prior_days: int = 0,
    missing_days_irrigation_mm: float | Sequence[float] = 0.0,
    missing_days_irrigation_unobserved: bool = False,
    missing_days_irrigation_untracked: bool = False,
    prior_from_calibrated_sensor: bool = False,
    calibrated_sensor_disagrees: bool = False,
    irrigation_response: str | None = None,
    calibrated_sensor_notes: Sequence[str] = (),
) -> dict:
    """قيد اليوم من قيد الأمس + مدخلات اليوم — نقيّ، مع افتراضات مُعلَنة لا صامتة.

    Returns dict بمفاتيح أعمدة ``water_ledger`` الحسابيّة + ``notes`` (قائمة أعلام
    الافتراضات) و``bootstrap`` و``confidence``، و``irrigation_known`` و
    ``depletion_is_upper_bound`` صريحَين: صفرُ صفوفِ ريٍّ «مجهول» لا «صفر».

    ``prev_applied_water_status``: حالةُ الماء المضاف في قيد الأمس. ريٌّ مجهولٌ هناك يُورَّث
    (``irrigation_unknown_inherited``) ما لم يكن استنزافُ الأمس صفراً. ``None`` = لم يُعلَن.
    """
    # D08 — **التناهي قبل أيّ مقارنة.**
    #
    # العطل: كلُّ مقارنةٍ مع ``NaN`` تُرجِع ``False``، فيمرّ من ``taw_mm <= 0`` ومن
    # ``et0_mm < 0`` معاً. المقيس: ``et0_mm=NaN`` أنتج نواتجَ ``NaN`` **بثقة 0.7**،
    # و``Infinity`` أنتج ``ETc`` غيرَ منتهٍ ثمّ قُصَّ الاستنزافُ عند ``TAW`` — برقم
    # الثقة نفسِه. و``taw_mm=NaN`` لم يُرفَض أصلاً.
    #
    # والأثرُ ليس رقماً قبيحاً بل **حالةً غيرَ معرَّفةٍ تُحوَّل إلى قيمةٍ تبدو صحيحة**:
    # القصُّ عند ``TAW`` يُخفي اللانهاية خلف رقمٍ معقول، والثقةُ تُصدَّر كما لو قِيس.
    #
    # و``bool`` يُرفَض مع العدديّ: ``True`` عددٌ في بايثون (``True + 1 == 2``)، فـ
    # ``kc=True`` كان يمرّ ويُحسَب ``ETc = et0 * 1`` بلا أن يُعلن أحدٌ أنّ المعامل راية.
    for _name, _value in (
        ("taw_mm", taw_mm),
        ("raw_mm", raw_mm),
        ("et0_mm", et0_mm),
        ("kc", kc),
        ("rain_mm", rain_mm),
        ("irrigation_mm", irrigation_mm),
    ):
        if isinstance(_value, bool) or not isinstance(_value, (int, float)):
            raise ValueError(f"{_name} يجب أن يكون عدداً (لا رايةً ولا نصّاً) — وصل {_value!r}")
        if not math.isfinite(_value):
            raise ValueError(
                f"{_name} غيرُ منتهٍ ({_value!r}) — حالةٌ غيرُ معرَّفةٍ تُرفَض ولا تُحوَّل "
                "إلى رقمٍ يبدو صحيحاً في دفتر الماء"
            )
    if prev_depletion_mm is not None:
        if isinstance(prev_depletion_mm, bool) or not isinstance(prev_depletion_mm, (int, float)):
            raise ValueError(f"prev_depletion_mm يجب أن يكون عدداً — وصل {prev_depletion_mm!r}")
        if not math.isfinite(prev_depletion_mm):
            raise ValueError(f"prev_depletion_mm غيرُ منتهٍ ({prev_depletion_mm!r})")

    if (
        isinstance(missing_prior_days, bool)
        or not isinstance(missing_prior_days, int)
        or missing_prior_days < 0
    ):
        raise ValueError(
            f"missing_prior_days يجب أن يكون عدداً صحيحاً ≥ 0 — وصل {missing_prior_days!r}"
        )
    # Per skipped day (oldest first), or one total whose day is unknown. A total is applied on
    # the first skipped day: the earliest placement gives the highest carried depletion, so an
    # unknown day never understates the deficit.
    if isinstance(missing_days_irrigation_mm, (list, tuple)):
        gap_irrigation = list(missing_days_irrigation_mm)
        if len(gap_irrigation) != missing_prior_days:
            raise ValueError(
                "missing_days_irrigation_mm: قيمةٌ لكلّ يومٍ متخطّى — "
                f"{len(gap_irrigation)} قيمة لـ{missing_prior_days} يوماً"
            )
    else:
        gap_irrigation = [missing_days_irrigation_mm] + [0.0] * max(missing_prior_days - 1, 0)
    for _mm in gap_irrigation:
        if (
            isinstance(_mm, bool)
            or not isinstance(_mm, (int, float))
            or not math.isfinite(_mm)
            or _mm < 0
        ):
            raise ValueError(
                f"missing_days_irrigation_mm يجب أن يكون عدداً منتهياً ≥ 0 — وصل {_mm!r}"
            )

    if taw_mm <= 0:
        raise ValueError("TAW يجب أن يكون موجباً — لا يُحسب ميزان بلا سعة ماء متاح")
    if et0_mm < 0 or rain_mm < 0 or irrigation_mm < 0 or kc <= 0:
        raise ValueError("مدخلات سالبة/معدومة غير صالحة لميزان اليوم")
    if raw_mm > taw_mm:
        # RAW جزءٌ من TAW بالتعريف؛ انقلابُهما يجعل عتبةَ الريّ فوق السعة كلّها.
        raise ValueError(f"RAW ({raw_mm}) يتجاوز TAW ({taw_mm}) — علاقةُ سعاتٍ مقلوبة")

    notes: list[str] = []
    if prior_from_calibrated_sensor:
        # SM-05: yesterday's depletion is a calibrated sensor measurement, not the carried chain.
        notes.append(CALIBRATED_ANCHOR_NOTE)
    # The measured start (so a later rebuild of this row starts from it), or why the calibrated
    # sensor did not set the start today.
    notes.extend(calibrated_sensor_notes)
    if calibrated_sensor_disagrees:
        # SM-08: the carried balance and the calibrated probe disagree beyond 2 sigma: a field
        # check of the probe or of the recorded water is due. The calibration is not changed.
        notes.append("calibrated_sensor_disagrees_with_balance")
    if irrigation_response in {
        "irrigation_response_as_expected",
        "irrigation_response_less_than_booked",
        "irrigation_response_more_than_booked",
    }:
        # SM-07: how the soil answered yesterday's irrigation, as the calibrated probe saw it.
        notes.append(irrigation_response)
    if rain_assumed_zero:
        # الطقس لم يُرجِع هطولاً لهذا اليوم ⇒ يُفترَض 0mm **صراحةً** (تقدير محافِظ: أعلى
        # استنزاف) لا تعبئة صامتة. p_eff=0 عندئذٍ. القيد يبقى أدنى تقدير للماء المتاح.
        notes.append("precipitation_assumed_zero")
    bootstrap = prev_depletion_mm is None
    if bootstrap:
        # التهيئة القياسيّة: بداية من السعة الحقليّة (Dr=0) — افتراض مُعلَن لا قياس.
        prev = 0.0
        notes.append("bootstrap_assumed_field_capacity")
    else:
        # قيد أمس قد يكون خارج المدى نظريّاً (إدخال يدويّ قديم) — يُقصّ بإعلان.
        prev = float(prev_depletion_mm)
        if prev < 0 or prev > taw_mm:
            notes.append("previous_depletion_clamped")
            prev = min(max(prev, 0.0), taw_mm)

    etc_mm = round(kc * et0_mm, 2)
    if not bootstrap and missing_prior_days:
        # DAILY-WATER-LEDGER-SKIPPED-DAYS-DROP-CONSUMPTION-01: آخرُ قيدٍ أقدم من الأمس. كان
        # الميزانُ يبني على ذلك القيد كأنّه الأمس، فيضيع استهلاكُ الأيّام الفائتة (ثلاثةُ أيّام
        # ⇒ ~18 ملم) ويتأخّر الريّ. يُقدَّر استهلاكُها بـETc اليوم، ويُطرَح ماؤها المعلوم: ريُّها
        # المسجَّل ومطرٌ ذكره شخص (``gap_irrigation_by_day``). ومطرٌ لم يذكره أحدٌ لا يُحسَب
        # (تقديرٌ محافِظ نحو استنزافٍ أعلى) — ويُعلَن ويُخفِّض الثقة.
        # Daily recurrence, clamped after every day (Copilot on #1342): clamping once after the
        # sum let excess irrigation on an early day cancel later days' consumption, which
        # understated depletion and could delay irrigation.
        for _mm in gap_irrigation[:missing_prior_days]:
            prev = min(max(prev + etc_mm - float(_mm), 0.0), taw_mm)
        notes.append("missing_days_consumption_estimated")
        if missing_days_irrigation_unobserved:
            notes.append("missing_days_irrigation_unobserved")
        if missing_days_irrigation_untracked:
            notes.append("missing_days_irrigation_volume_untracked")
    p_eff = _effective_rain(rain_mm)
    if rain_mm > 0:
        notes.append("daily_rain_using_monthly_scs")
    if irrigation_volume_untracked:
        notes.append("irrigation_volume_untracked")
    if et0_reference_unavailable:
        notes.append("et0_reference_unavailable")
    if root_zone_texture_fallback:
        notes.append("root_zone_texture_fallback")
    if depletion_fraction_default:
        # عتبةُ الريّ (RAW) لا الاستنزاف: p بلا قيمة جدول للمحصول — يُعلَن ولا يُخفِّض ثقة
        # الاستنزاف نفسه، لأنّه لا يدخل معادلة الميزان.
        notes.append("depletion_fraction_default")
    if depletion_fraction_expert:
        notes.append(f"{EXPERT_FRACTION_NOTE}:{depletion_fraction_expert}")
    if depletion_fraction_expert_unread:  # the table's p stands in until a pass reads it
        notes.append("depletion_fraction_expert_unread")
    if irrigation_unobserved:
        # لا صفَّ ريٍّ لهذا اليوم: «لم يُرصَد سجلٌّ» لا «لم يُروَ». يبقى `irrigation_mm`
        # صفراً (لا بيانات تُضاف) والقيدُ أدنى تقدير — والثقةُ تهبط بإعلان.
        notes.append("irrigation_unobserved")
    if not bootstrap and _carries_unknown_applied_water(prev_applied_water_status, prev):
        # الاستنزافُ الموروث حدٌّ أعلى بُنِي على ريٍّ مجهول — يُسمّى ولا يُغسَل بريّةِ اليوم.
        notes.append("irrigation_unknown_inherited")

    raw_depletion = prev + etc_mm - p_eff - irrigation_mm
    depletion_mm = depth_within(raw_depletion, taw_mm)
    if raw_depletion > taw_mm:
        # استنزاف محسوب فوق السعة = إجهاد فعليّ فوق المتاح — يُعلَن لا يُخفى بالقصّ.
        notes.append("depletion_capped_at_taw")

    # العجز عن عتبة الريّ (RAW): موجب ⇒ الريّ مستحقّ بهذا المقدار.
    deficit_mm = round(max(depletion_mm - raw_mm, 0.0), 2)

    return {
        "etc_mm": etc_mm,
        "effective_rain_mm": round(p_eff, 2),
        "depletion_mm": depletion_mm,
        "deficit_mm": deficit_mm,
        "bootstrap": bootstrap,
        # الثقةُ دالّةٌ على **ما افتُرِض**، لا على `bootstrap` وحدَه — شرحُه عند
        # `_BIASING_ASSUMPTIONS`. وتُشتقّ من `notes` لا من الوسائط: علَمٌ يُضاف لاحقاً
        # إلى المجموعة يُخفَّض أثرُه تلقائيّاً، ولا يُنسى سطرٌ ثانٍ يُحدَّث معه.
        "confidence": (
            CONFIDENCE_BOOTSTRAP
            if (bootstrap or _BIASING_ASSUMPTIONS.intersection(notes)) or start_not_checked(notes)
            else CONFIDENCE_AUTO
        ),
        "notes": notes,
        # إضافيّ: يُسمّي سببَ انخفاض الثقة حين يكون الريُّ نفسُه مجهولاً — يقرؤه الجسرُ
        # المحكوم فلا يُنفِّذ آليّاً عجزاً بُنِي على ريٍّ مجهول (``water_decision_bridge``).
        "applied_water_status": applied_water_status(notes),
        # صريحان لا مُستنتَجان: الريُّ مجهولٌ ≠ صفر، والاستنزافُ عندئذٍ حدٌّ أعلى لا قياس.
        "irrigation_known": irrigation_known(applied_water_status(notes)),
        "depletion_is_upper_bound": depletion_is_upper_bound(
            applied_water_status(notes), depletion_mm
        ),
        "decision": ("auto:" + (";".join(notes) if notes else "daily_balance")),
    }


def gap_irrigation_by_day(
    rows: Sequence[Mapping],
    last_entry_date: _dt.date,
    ledger_date: _dt.date,
    reported: Mapping[_dt.date, float] | None = None,
    rain: Mapping[_dt.date, float] | None = None,
) -> tuple[list[float], bool, bool]:
    """The known water of the skipped days strictly between the last entry and today, day by day.

    ``rows`` are completed-run aggregates per local date (``d``, ``mm``, ``untracked``,
    ``runs``). Returns ``(mm_per_day, any_day_unobserved, any_volume_untracked)``: a skipped
    day with no run row is "unobserved", not "zero irrigation", exactly as for today.

    ``reported`` maps a skipped day to the applied water reported on its uncomputed row (a
    person's report, W0-13, or the farm-ledger projection, W1-13). Like today's report it is the
    day's measured total: it replaces that day's run sum and the day is neither unobserved nor
    untracked.

    ``rain`` maps a skipped day to what a person's rain on it left in the soil
    (:func:`stated_rain_by_day`). It is added to the day's irrigation; the two flags speak of the
    irrigation alone.
    """
    by_day = {r["d"]: r for r in rows}
    reported, rain = reported or {}, rain or {}
    mm: list[float] = []
    unobserved = untracked = False
    day = last_entry_date + _dt.timedelta(days=1)
    while day < ledger_date:
        r = by_day.get(day)
        if day in reported:
            mm.append(float(reported[day]))
        elif r is None or not int(r["runs"] or 0):
            unobserved = True
            mm.append(0.0)
        else:
            untracked = untracked or bool(r["untracked"])
            mm.append(float(r["mm"] or 0.0))
        mm[-1] += rain.get(day, 0.0)
        day += _dt.timedelta(days=1)
    return mm, unobserved, untracked


def stated_irrigation_by_day(rows) -> dict[_dt.date, float]:
    """The irrigation a person stated, or that was reported, for each skipped day of ``rows``."""
    return {
        row["ledger_date"]: float(row["irrigation_mm"])
        for row in rows
        if row["irrigation_mm"] is not None
        and (row["created_by"] != AUTO_CREATED_BY or row["irrigation_reported_by"] is not None)
    }


def stated_rain_by_day(rows) -> dict[_dt.date, float]:
    """The effective rain a person stated for each skipped day of ``rows``, computed or not."""
    out = {}
    for row in rows:
        mm = row["rain_mm"] if row["created_by"] != AUTO_CREATED_BY else reported_rain(row)
        if mm is not None and row["rain_source"] is None:
            out[row["ledger_date"]] = _effective_rain(float(mm))
    return out


def forecast_day_for_ledger_date(forecast: Mapping, ledger_date: _dt.date) -> dict | None:
    """The forecast day whose ``date`` is the ledger date, or ``None``.

    Copilot on #1342: the provider labels days in the field's location timezone, which can
    differ from ``WATER_LEDGER_TIMEZONE``; taking ``days[0]`` blindly can write tomorrow's
    weather against today's entry. No matching day ⇒ the caller skips the field (no entry is
    better than a misdated one).
    """
    wanted = ledger_date.isoformat()
    for day in forecast.get("days") or []:
        if isinstance(day, Mapping) and str(day.get("date") or "")[:10] == wanted:
            return dict(day)
    return None


def manual_entry_takes_precedence(existing_created_by: str | None) -> bool:
    """قيد اليوم الموجود يُحترَم إن لم يكن من العامل نفسه — الإنسان سيّد الدفتر.

    W0-13: only ``created_by`` decides. A person's applied-water report (v280) does not take the
    day: on a new day it opens a row whose ``created_by`` is the worker, and the reporter is in
    ``irrigation_reported_by`` (``reported_irrigation``). Any other writer that sets
    ``created_by`` (a full manual entry, the as-applied reconciliations) keeps the day from the
    worker, whatever ``irrigation_reported_by`` says.
    """
    return existing_created_by is not None and existing_created_by != AUTO_CREATED_BY


def reported_irrigation(existing: Mapping | None) -> float | None:
    """The applied water a person reported for the day, or ``None`` when there is no report.

    The report is the day's total (the mobile form asks for the water applied that day), so
    the worker uses it as the day's irrigation instead of the ``irrigation_runs`` sum, and it
    is measured, not unobserved. A report row whose figure was cleared is no report.
    """
    if not existing or existing.get("irrigation_reported_by") is None:
        return None
    value = existing.get("irrigation_mm")
    return None if value is None else float(value)


def reported_rain(existing: Mapping | None) -> float | None:
    """The day's rain as a person reported it, or ``None``: the forecast never replaces it."""
    from api.water_ledger_inputs import stored_rain_provenance

    if not existing or existing.get("rain_mm") is None or existing.get("rain_source") is not None:
        return None
    if "stated_at" not in (stored_rain_provenance(existing) or {}):
        return None
    return float(existing["rain_mm"])
