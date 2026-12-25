"""api/water_efficiency.py — كفاءة استخدام المياه (Outcome KPI، تجميع من دفتر المياه).

الغرض:
   مؤشّر **نتيجة** لكلّ حقل على فترة: كم من الماء المُورَّد (ريّ + مطر فعّال) ذهب فعلاً
   لتلبية الطلب المائيّ للمحصول (ETc)؟ يخدم هدف «خفض المياه» مباشرةً — كفاءة منخفضة =
   إفراط ريّ (هدر) قابل للخفض. يُجمَّع من حقول `water_ledger` اليوميّة الموجودة (etc/مطر/ريّ).

صدق صريح — ما هذا وما ليس هو:
   - **توازن مائيّ لا غلّة:** يقيس الكفاءة من ETc مقابل الماء المُورَّد. الـWUE القائم على
     **الغلّة** (kg/m³) **خارج النطاق** — لا حلقة غلّة-أرضيّة بمقياس، فلا يُقاس بصدق.
   - **بوّابات needs_data:** لا أيّام بطلب (ETc) ⇒ `needs_data`؛ لا ريّ فعليّ مُسجَّل ⇒
     `needs_irrigation_data` (المطر وحده لا يقيس الكفاءة) — لا رقم مُضلِّل، لا اختلاق.
   - **تبسيط مُعلَن:** المطر الفعّال = `min(rain, etc)` يوميّاً (الفائض يُفقَد جرياً/صرفاً) —
     تبسيط FAO-56 نمطيّ، موسوم `calibrated=False`.
   - دالّة **نقيّة** (لا I/O)، fail-safe: مدخل غير صالح ⇒ كتلة `needs_data` (لا رمي).
"""

from __future__ import annotations

import math

from api.water_ledger_auto import (
    AUTO_CREATED_BY,
    applied_water_status,
    irrigation_known,
    ledger_notes_from_decision,
    reported_rain,
)
from api.water_ledger_compute import IRRIGATION_SOURCE_FARM_LEDGER, parse_ledger_date
from api.water_ledger_inputs import (
    RAIN_SOURCE_FIELD_MEASURED,
    RAIN_SOURCE_STATION_OBSERVED,
    RAIN_SOURCES_RECORDED,
)

#: Reporters of one verified run (``irrigation_closed_loop_runtime.VERIFIED_REPORTER_PREFIXES``,
#: pinned by tests_v9/test_water_efficiency_observation.py): a run, not the day's total.
VERIFIED_REPORTER_PREFIXES = ("as_applied:", "manual_as_applied:")
#: Worker flags about the day's own applied water, which a whole-day report settles.
_DAY_OWN_IRRIGATION_UNKNOWN = frozenset({"irrigation_unobserved", "irrigation_volume_untracked"})

_BASE_NOTE = (
    "الكفاءة من التوازن المائيّ (ETc مقابل المُورَّد)؛ WUE القائم على الغلّة خارج النطاق (لا حلقة غلّة)."
)


def _num(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        number = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _period_complete(entries, date_from, date_to) -> bool:
    if not entries:
        return False
    # Undated pure callers may aggregate an explicit set of rows. The HTTP owner always
    # supplies ledger dates and any requested bounds, so gaps cannot masquerade as totals.
    if (
        date_from is None
        and date_to is None
        and not any(isinstance(row, dict) and "ledger_date" in row for row in entries)
    ):
        return True
    dates = []
    try:
        for row in entries:
            if not isinstance(row, dict):
                return False
            etc = _num(row.get("etc_mm"))
            if etc is None or etc < 0:
                return False
            dates.append(parse_ledger_date(row.get("ledger_date")))
        lower = parse_ledger_date(date_from) if date_from is not None else min(dates)
        upper = parse_ledger_date(date_to) if date_to is not None else max(dates)
    except ValueError:
        return False
    return (
        min(dates) == lower
        and max(dates) == upper
        and len(set(dates)) == len(dates) == (upper - lower).days + 1
    )


def compute_water_efficiency(entries, *, date_from=None, date_to=None) -> dict:
    """يجمّع كفاءة استخدام المياه من قيود دفتر المياه (entries: قائمة dict لكلّ يوم).

    يقرأ من كلّ قيد: ``etc_mm`` (الطلب) · ``rain_mm`` · ``irrigation_mm``. يُرجِع كتلة:
    ``status`` (ok|needs_data|needs_irrigation_data) · مجاميع · ``water_use_efficiency``
    (نسبة الماء المُورَّد المُستغَلّ، ≤1؛ أدنى = هدر) · ``demand_met_pct`` (تغطية الطلب) ·
    ``over_application_mm`` (الماء الزائد — ذراع الخفض) · ``calibrated=False`` · ``source``.
    """
    if not isinstance(entries, list):
        entries = []

    etc_total = irr_total = eff_rain_total = 0.0
    days_with_etc = days_with_irrigation = 0
    irrigation_incomplete = rain_incomplete = rain_modeled = False
    for e in entries:
        if not isinstance(e, dict):
            continue
        etc = _num(e.get("etc_mm"))
        if etc is None or etc < 0:
            continue  # يوم بلا طلب مائيّ معروف لا يدخل الحساب (لا تلفيق)
        if etc > 0:
            days_with_etc += 1
        etc_total += etc
        irr = _num(e.get("irrigation_mm"))
        decision = e.get("decision")
        notes = ledger_notes_from_decision(decision)
        automatic = notes is not None or e.get("created_by") == AUTO_CREATED_BY
        # A legacy worker row without a declared decision is not a measurement. The owner
        # also supports irrigation-only reports on worker-owned rows (including farm ledger).
        reporter = e.get("irrigation_reported_by")
        reported = (
            isinstance(reporter, str)
            and bool(reporter.strip())
            and e.get("irrigation_source") in (None, IRRIGATION_SOURCE_FARM_LEDGER)
        )
        declared = bool(notes) or decision == "auto:daily_balance"
        # A person's whole-day report replaces the worker's figure for that day, but the
        # worker only recomputes its own today: a late report for an ended day keeps the old
        # flags (Devin on #1782). Such a report settles that day's own unknown irrigation. A
        # verified single run (as_applied) or a farm-ledger projection does not prove the whole
        # day, and flags inherited from earlier days still stand.
        whole_day_report = (
            reported
            and e.get("irrigation_source") is None
            and not reporter.startswith(VERIFIED_REPORTER_PREFIXES)
        )
        if notes is not None and whole_day_report:
            notes = [n for n in notes if n not in _DAY_OWN_IRRIGATION_UNKNOWN]
        # Reuse the ledger owner's evidence classification; zero can be a lower bound.
        if (
            irr is None
            or irr < 0
            or (automatic and not declared and not reported)
            or (notes is not None and irrigation_known(applied_water_status(notes)) is False)
        ):
            irrigation_incomplete = True
        elif irr > 0:
            days_with_irrigation += 1
            irr_total += irr
        rain = _num(e.get("rain_mm"))
        source = e.get("rain_source")
        # A manual numeric entry can predate provenance; worker forecasts (including zero)
        # and assumed precipitation are not recorded rainfall. Reuse the owner's vocabulary. What a
        # person stated on the worker's day is, also over a note that the day's rain was assumed.
        stated = reported_rain(e) is not None
        if (
            rain is None
            or rain < 0
            or (not stated and "precipitation_assumed_zero" in (notes or ()))
            or (source is None and automatic and not stated)
            or (
                source is not None
                and (not isinstance(source, str) or source not in RAIN_SOURCES_RECORDED)
            )
        ):
            rain_incomplete = True
        else:
            eff_rain_total += min(rain, etc)
            # Only the owner's explicit measurement sources may omit the archive caveat.
            # This also preserves it for new recorded model sources (e.g. v304).
            if source is not None and source not in (
                RAIN_SOURCE_FIELD_MEASURED,
                RAIN_SOURCE_STATION_OBSERVED,
            ):
                rain_modeled = True

    supplied_total = irr_total + eff_rain_total
    base = {
        "days_counted": days_with_etc,
        "etc_mm_total": round(etc_total, 1),
        "irrigation_mm_total": None if irrigation_incomplete else round(irr_total, 1),
        "effective_rain_mm_total": None if rain_incomplete else round(eff_rain_total, 1),
        "supplied_mm_total": (
            None if irrigation_incomplete or rain_incomplete else round(supplied_total, 1)
        ),
        "water_use_efficiency": None,
        "demand_met_pct": None,
        "over_application_mm": None,
        "calibrated": False,  # تبسيط FAO-56، غير معايَر ميدانيّاً
        "source": "water_ledger",
    }

    if not _period_complete(entries, date_from, date_to):
        return {
            **base,
            "status": "needs_data",
            "etc_mm_total": None,
            "irrigation_mm_total": None,
            "effective_rain_mm_total": None,
            "supplied_mm_total": None,
            "note_ar": "قيود الفترة أو طلبها المائيّ غير مكتملة — لا مجاميع أو كفاءة للفترة.",
        }
    if days_with_etc == 0:
        return {
            **base,
            "status": "needs_data",
            "note_ar": "لا أيّام بطلب مائيّ (ETc) مُسجَّل — لا كفاءة محسوبة (صدق).",
        }
    if irrigation_incomplete:
        return {
            **base,
            "status": "needs_irrigation_data",
            "note_ar": "قياسات الريّ غير مكتملة — سجّل الريّ قبل حساب كفاءة الفترة.",
        }
    if days_with_irrigation == 0:
        return {
            **base,
            "status": "needs_irrigation_data",
            "note_ar": "لا ريّ فعليّ مُسجَّل — سجّل الريّ لقياس الكفاءة (المطر وحده لا يكفي).",
        }

    if rain_incomplete:
        return {
            **base,
            "status": "needs_data",
            "note_ar": "أدلة المطر غير مكتملة أو متوقّعة — لا كفاءة محسوبة للفترة.",
        }

    # WUE = نسبة الماء المُورَّد المُستغَلّ (مقصوصة ≤1: الفائض هدر، النقص لا يرفعها فوق 1).
    wue = round(min(1.0, etc_total / supplied_total), 3) if supplied_total > 0 else None
    return {
        **base,
        "status": "ok",
        "water_use_efficiency": wue,
        "demand_met_pct": round(min(1.0, supplied_total / etc_total) * 100.0, 1),
        "over_application_mm": round(max(0.0, supplied_total - etc_total), 1),
        "note_ar": (
            _BASE_NOTE
            + " يتضمّن المطر أرشيفاً نموذجياً أو من إعادة التحليل أو أرشيفاً قديماً، لا قياساً حقلياً."
            if rain_modeled
            else _BASE_NOTE
        ),
    }
