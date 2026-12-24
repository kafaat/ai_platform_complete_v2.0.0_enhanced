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


def ledger_chain_applied_water_status(rows) -> str | None:
    """حالةُ الماء المضاف **للسلسلة** التي يقوم عليها أحدثُ قيد — لا ليومه وحدَه.

    ``rows``: قيودُ الدفتر للحقل، الأحدثُ أوّلاً، كلٌّ بمفتاحَي ``decision`` و``depletion_mm``.
    يمشي إلى الخلف حتّى مرساة: قيدٌ يدويّ (الإنسان سيّد الدفتر) · استنزافٌ صفر (مضبوط) ·
    تهيئةٌ بريٍّ مقيس. قيدٌ ريُّه مجهولٌ قبل المرساة ⇒ ``inherited_unknown``. **ونفادُ النافذة
    بلا مرساة ⇒ ``inherited_unknown``**: لا دليلَ أنّ السلسلة بدأت من حالةٍ معلومة، والغيابُ
    لا يُقرأ «مُسجَّلاً».

    ``None`` حين لا قيد أو حين أحدثُ قيدٍ يدويّ/قديم — لا يُدَّعى عنه ما لم يُعلِنه.
    """
    if not rows:
        return None
    head = ledger_notes_from_decision(rows[0].get("decision"))
    if head is None:
        return None
    own = applied_water_status(head)
    if own != APPLIED_WATER_RECORDED:
        return own
    for row in rows:
        notes = ledger_notes_from_decision(row.get("decision"))
        depletion = row.get("depletion_mm")
        if notes is not None and DIRECTION_UNKNOWN_NOTE in notes:
            return APPLIED_WATER_INHERITED_UNKNOWN  # no known beginning, whatever its figure
        if notes is None or (depletion is not None and float(depletion) <= 0.0):
            return APPLIED_WATER_RECORDED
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


async def resolve_applied_water_status(conn, field_id, latest_row) -> str | None:
    """حالةُ الماء المضاف لأحدث قيد، **موروثةً** عبر السلسلة حين يقول اليومُ «مُسجَّل».

    علَمُ القيد يوميٌّ لا يرث: يومٌ مُسجَّلٌ فوق أيّامٍ بلا سجلّ استنزافُه الموروث مبنيٌّ على
    ريٍّ مجهول (UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01)، فتُمشى السلسلةُ إلى
    مرساتها. ``None`` لقيدٍ لم يكتبه العامل (يدويّ/قديم): لا يُفترَض «مُسجَّلاً».
    """
    notes = ledger_notes_from_decision(latest_row.get("decision")) if latest_row else None
    status = applied_water_status(notes) if notes is not None else None
    if status == APPLIED_WATER_RECORDED:
        chain = await conn.fetch(
            "SELECT ledger_date, depletion_mm, decision FROM water_ledger "
            "WHERE field_id = $1 ORDER BY ledger_date DESC LIMIT $2",
            field_id,
            LEDGER_CHAIN_WINDOW,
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
#: Applied water that is not in the balance, and whether the ledger was re-anchored after it.
#:
#: * a registered valve run with a device-confirmed open that is not booked ('reconciled' only: a
#:   'persisted' reconciliation is verified water that did NOT enter the balance);
#: * a dispatched OPEN no run holds as its confirmed open, unless the log shows that it cannot have
#:   run: refused by the device or before dispatch, or simulated. ``publish_failed`` shows no such
#:   thing (actuator-service writes it for a broker that was down and for a lost PUBACK alike), and
#:   nor does ``expired`` (no answer, or an answer that came too late). The field is the command's own (the valve may be moved, unassigned or deleted since), or the
#:   device's when it names none. It needs neither the settlement task nor decision-service;
#: * a verified manual irrigation that is not booked;
#: * an irrigation run or a farm record of a day whose balance a person had already stated: nothing
#:   writes over that figure, so its water is in no row.
#:
#: Only a later anchor releases any of them (``ledger_anchor``: $3 its day, $4 when a person stated
#: it), never age: until then every balance is computed from one that lacks the water.
_UNBOOKED_WATER_SQL = """
WITH unbooked AS (
    SELECT TRUE AS registered, r.execution_plan_id AS name, NULL::date AS day,
           COALESCE(c.closed, c.opened + make_interval(secs => $8)) AS ended
      FROM as_applied_irrigation_runs r
      JOIN LATERAL (
           SELECT min(x.observed_at) FILTER (WHERE x.state = ANY($9::text[])) AS opened,
                  max(x.observed_at) FILTER (WHERE x.state <> ALL($9::text[])) AS closed
             FROM as_applied_irrigation_receipts x
            WHERE x.run_id = r.id AND x.tenant_id = r.tenant_id) c ON c.opened IS NOT NULL
     WHERE r.field_id = $1 AND r.application_profile = 'fixed_block_valve'
       AND NOT EXISTS (SELECT 1 FROM irrigation_water_ledger_reconciliations w
            WHERE w.run_id = r.id AND w.tenant_id = r.tenant_id AND w.status = 'reconciled')
    UNION ALL
    SELECT FALSE, COALESCE(x.payload ->> 'execution_plan_id', x.command_id, x.log_id::text), NULL,
           COALESCE(x.device_acked_at, x.published_at, x.sent_at) + make_interval(secs => $8)
      FROM fields f JOIN device_commands_log x
        ON x.tenant_id = f.tenant_id
       AND x.sent_at >= (COALESCE($3::date, current_date - $7::int)::timestamp AT TIME ZONE $2)
                        - interval '1 day'
     WHERE f.field_id = $1
       AND x.triggered_by = $5 AND lower(btrim(x.command)) = ANY($6::text[])
       AND COALESCE(NULLIF(x.payload ->> 'field_id', ''), (SELECT d.field_id FROM iot_devices d
            WHERE d.device_id = x.device_id AND d.tenant_id = x.tenant_id)) = $1
       AND COALESCE(x.delivery_state, x.status, 'untracked')
           NOT IN ('device_rejected', 'simulated', 'blocked', 'rejected')
       AND NOT EXISTS (
           SELECT 1 FROM as_applied_irrigation_runs r
             JOIN as_applied_irrigation_receipts y ON y.run_id = r.id AND y.tenant_id = r.tenant_id
            WHERE r.tenant_id = x.tenant_id
              AND r.execution_plan_id = x.payload ->> 'execution_plan_id'
              AND y.receipt_id = 'cmd:' || x.command_id AND y.state = ANY($9::text[]))
    UNION ALL
    SELECT FALSE, 'manual:' || m.execution_id, NULL, m.stopped_at
      FROM irrigation_manual_executions m
     WHERE m.field_id = $1 AND m.state = 'verified'
    UNION ALL
    SELECT FALSE, v.name, l.ledger_date, v.ended
      FROM water_ledger l
      JOIN LATERAL (
           SELECT 'irrigation_run:' || i.id AS name, COALESCE(i.stopped_at, 'infinity') AS ended
             FROM irrigation_runs i
            WHERE i.field_id = l.field_id AND i.tenant_id = l.tenant_id AND i.status = 'completed'
              AND i.started_at >= l.ledger_date::timestamp AT TIME ZONE $2
              AND i.started_at < (l.ledger_date + 1)::timestamp AT TIME ZONE $2
           UNION ALL
           SELECT 'farm_operation:' || o.operation_id, GREATEST(w.created_at, o.updated_at)
             FROM farm_water_records w JOIN farm_operation_ledger o
               ON o.operation_id = w.operation_id AND o.tenant_id = w.tenant_id
            WHERE w.tenant_id = l.tenant_id AND w.field_id = l.field_id
              AND w.record_date = l.ledger_date AND o.status = 'completed'
              AND w.water_volume_m3 IS DISTINCT FROM 0) v ON v.ended > l.created_at
     WHERE l.field_id = $1 AND l.created_by IS DISTINCT FROM $10 AND l.depletion_mm IS NOT NULL
       AND l.ledger_date >= COALESCE($3::date, current_date - $7::int)
), held AS (
    SELECT u.registered, u.name,
           COALESCE($3::date > d.day OR ($3::date = d.day AND $4::timestamptz >= u.ended), FALSE)
           AS anchored
      FROM unbooked u
      CROSS JOIN LATERAL (
           SELECT COALESCE(u.day, (u.ended AT TIME ZONE $2)::date) AS day) d
)
SELECT name, bool_and(anchored) AS anchored FROM held
 WHERE registered OR NOT anchored GROUP BY name ORDER BY name
"""

_BALANCES_SQL = (
    "SELECT ledger_date, depletion_mm, decision, created_by, created_at, irrigation_reported_by,"
    " etc_mm, rain_mm, rain_source, irrigation_mm, taw_mm, raw_mm FROM water_ledger"
    " WHERE field_id = $1 AND depletion_mm IS NOT NULL ORDER BY ledger_date DESC LIMIT $2"
)


def ledger_anchor(rows) -> tuple[_dt.date | None, _dt.datetime | None, list[str]]:
    """The newest day today's balance rests on that owes nothing to the days before it.

    ``rows``: the field's balances, newest first. Returns the day, when a person stated it
    (``None`` for the worker's own) and the days whose water a person reported after stating the
    balance, which are in no figure. An anchor is:

    * a worker's bootstrap, or its zero (an upper bound of zero is exact) unless the row shows that
      it was computed from another start, or it rests on a balance that is no upper bound;
    * a person's depletion, zero included, when every later balance is the one it gives.
    """
    from api.water_ledger_inputs import measured_start, rests_on

    unbounded = False  # does the row stand on a balance whose error has no known direction?
    bounded: list[bool] = []
    for row in reversed(rows):
        notes = ledger_notes_from_decision(row["decision"]) or []
        if DIRECTION_UNKNOWN_NOTE in notes:
            unbounded = True
        elif (
            row["created_by"] != AUTO_CREATED_BY
            or _BOOTSTRAP_NOTE in notes
            or measured_start(row) is not None
        ):
            unbounded = False  # a start of its own
        bounded.append(not unbounded)
    bounded.reverse()

    reported: list[str] = []
    rests = True
    for row, before, sound in zip(rows, [*rows[1:], None], bounded, strict=True):
        day = row["ledger_date"]
        if row["created_by"] == AUTO_CREATED_BY:
            notes = ledger_notes_from_decision(row["decision"]) or []
            link = rests_on(row, before)
            zero = float(row["depletion_mm"]) <= 0 and sound
            if _BOOTSTRAP_NOTE in notes or (zero and link is not False):
                return day, None, reported
            rests = rests and link is True
        elif row["decision"] in _LEGACY_AS_APPLIED_DECISIONS:
            rests = False
        else:
            if row["irrigation_reported_by"] is not None:
                reported.append(f"irrigation_reported_after_balance:{day}")
            if rests:
                return day, row["created_at"], reported
    return None, None, reported


async def provisional_automatic_runs(conn, field_id) -> dict[str, list[str]]:
    """The field's applied water that is not in the balance, by plan id or by its own record.

    ``blocking``: not re-anchored since — the balance is an upper bound because of it.
    ``carried_unmeasured``: valve runs re-anchored since — unmeasured estimates, not blocking.
    """
    out: dict[str, list[str]] = {"blocking": [], "carried_unmeasured": []}
    if not await conn.fetch(_V316_PROFILE_COLUMN_SQL):  # no row: v316 not applied
        return out
    from api import irrigation_closed_loop_runtime as loop
    from api.water_ledger_compute import ledger_timezone

    balances = await conn.fetch(_BALANCES_SQL, field_id, LEDGER_CHAIN_WINDOW)
    day, stated_at, reported = ledger_anchor(balances)
    out["blocking"].extend(reported)
    rows = await conn.fetch(
        _UNBOOKED_WATER_SQL,
        field_id,
        ledger_timezone(),
        day,
        stated_at,
        loop._DISPATCH_TRIGGERED_BY,
        sorted(loop.OPEN_COMMANDS),
        LEDGER_CHAIN_WINDOW,
        float(loop.ACTUATOR_MAX_OPEN_SECONDS),
        sorted(loop.START_RECEIPT_STATES),
        AUTO_CREATED_BY,
    )
    for r in rows:
        key = "blocking" if not r["anchored"] else "carried_unmeasured"
        out[key].append(str(r["name"]))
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
    entry (the human owns the ledger), a bootstrap row, or a balance clipped at TAW (a lower
    bound at TAW is exact). Returns the forecast-rain days and their total, or ``None``.
    """
    from api.water_ledger_inputs import RAIN_SOURCE_FORECAST

    days: list[str] = []
    total = 0.0
    for row in rows:
        decision = row.get("decision")
        notes = ledger_notes_from_decision(decision)
        if (
            notes is None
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
        if notes is not None and _BOOTSTRAP_NOTE in notes:
            break
    if not days:
        return None
    return {"forecast_rain_days": days, "forecast_rain_mm": round(total, 2)}


async def resolve_forecast_rain_in_chain(conn, field_id) -> dict | None:
    """:func:`ledger_chain_forecast_rain` over the field's ledger chain window."""
    chain = await conn.fetch(
        "SELECT ledger_date, depletion_mm, decision, created_by, rain_source, rain_mm, taw_mm "
        "FROM water_ledger WHERE field_id = $1 ORDER BY ledger_date DESC LIMIT $2",
        field_id,
        LEDGER_CHAIN_WINDOW,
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
        "أو بإدخال استنزاف اليوم."
    ),
    APPLIED_WATER_INHERITED_UNKNOWN: (
        "applied_water_inherited_unknown — ريُّ يوم القيد مُسجَّل، لكنّ الاستنزافَ موروثٌ من "
        "أيّامٍ بلا سجلّ ريّ: الريُّ فيها مجهولٌ لا صفر، فالاستنزافُ حدٌّ أعلى. ينتهي ذلك "
        "بإدخال استنزاف اليوم."
    ),
}


def applied_water_limitation_notes(status: str | None) -> list[str]:
    """قيدُ المخرَج الذي يُسمّي **لماذا** الاستنزافُ حدٌّ أعلى (لا خصمَ ثانٍ من الثقة)."""
    note = _APPLIED_WATER_LIMITATION.get(status)
    return [note] if note else []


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
        # ⇒ ~18 ملم) ويتأخّر الريّ. يُقدَّر استهلاكُها بـETc اليوم بلا مطرٍ (لا مطرَ مقيساً
        # لها: تقديرٌ محافِظ نحو استنزافٍ أعلى)، ويُطرَح ريُّها المسجَّل — ويُعلَن ويُخفِّض الثقة.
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
    if irrigation_unobserved:
        # لا صفَّ ريٍّ لهذا اليوم: «لم يُرصَد سجلٌّ» لا «لم يُروَ». يبقى `irrigation_mm`
        # صفراً (لا بيانات تُضاف) والقيدُ أدنى تقدير — والثقةُ تهبط بإعلان.
        notes.append("irrigation_unobserved")
    if not bootstrap and _carries_unknown_applied_water(prev_applied_water_status, prev):
        # الاستنزافُ الموروث حدٌّ أعلى بُنِي على ريٍّ مجهول — يُسمّى ولا يُغسَل بريّةِ اليوم.
        notes.append("irrigation_unknown_inherited")

    raw_depletion = prev + etc_mm - p_eff - irrigation_mm
    depletion_mm = round(min(max(raw_depletion, 0.0), taw_mm), 2)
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
) -> tuple[list[float], bool, bool]:
    """Per-day irrigation for the skipped days strictly between the last entry and today.

    ``rows`` are completed-run aggregates per local date (``d``, ``mm``, ``untracked``,
    ``runs``). Returns ``(mm_per_day, any_day_unobserved, any_volume_untracked)``: a skipped
    day with no run row is "unobserved", not "zero irrigation", exactly as for today.

    ``reported`` maps a skipped day to the applied water reported on its uncomputed row (a
    person's report, W0-13, or the farm-ledger projection, W1-13). Like today's report it is the
    day's measured total: it replaces that day's run sum and the day is neither unobserved nor
    untracked.
    """
    by_day = {r["d"]: r for r in rows}
    reported = reported or {}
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
        day += _dt.timedelta(days=1)
    return mm, unobserved, untracked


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
