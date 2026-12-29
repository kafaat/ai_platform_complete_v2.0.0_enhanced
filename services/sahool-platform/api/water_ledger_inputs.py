"""مدخلات دفتر الماء اليوميّ — نقيّة، خارج المسار المجمَّد، ومختبرة.

العامل اليوميّ (``phase_runtime_workers.run_water_ledger_once``، مسار GATE-01 مجمَّد) كان
يكتب قيد اليوم بمدخلاتٍ لا تمثّل الحقل، وكلّ واحدةٍ منها مقيسة في الكود:

* **Kc منتصف الموسم كلَّ يوم** (``kc_from_ndvi(None, kc_map, "mid")``)، والقمحُ لأيّ محصولٍ
  غير معروف — فبادرةُ الذرة تُحسَب بـKc 1.20 بدل 0.30 (FAO-56 Fig. 34).
* **عمق جذورٍ افتراضيّ 0.6م** من جدول قوام (``root_depth_m=None``) بدل منطقة الجذور
  القانونيّة (طبقات التربة المقيسة × سياسة جذور المحصول).
* **ET0 بـHargreaves دائماً:** لا تُمرَّر الرطوبة النسبيّة، فلا يعمل Penman-Monteith أبداً،
  وتُسقَط جودةُ ET0 (``degraded``) فلا تنعكس على ثقة القيد.

وكان يُخشى خطأٌ رابع كامن: الرياحُ المتاحة ``wind_speed_10m_max`` — **قصوى اليوم على
ارتفاع 10م** — تُمرَّر بوصفها ``wind_2m_ms``. لا تؤثّر اليوم لأنّ PM لا يعمل، لكنّها كانت
ستدخل حين تُضاف الرطوبة. فهنا: الرياحُ تُؤخَذ من **المتوسّط** فقط، وتُحوَّل إلى ارتفاع 2م
بمعادلة FAO-56 47، ولا تُشتقّ من القصوى أبداً.

ولا يُختلَق شيء: محصولٌ بلا بطاقة أو موسمٌ بلا تاريخ زراعة ⇒ ``None`` ويتخطّى العامل الحقل
بسببٍ معلن، ومنطقةُ جذورٍ محجوبة ⇒ احتياطُ القوام **بعلَمٍ** يُخفّض الثقة.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import NamedTuple
from urllib.parse import quote, unquote

from core.engines.fao56 import kc_for_age
from core.season_phenology import crop_kc_profile, resolve_crop_id

from api.water_ledger_auto import (
    AUTO_CREATED_BY,
    CALIBRATED_ANCHOR_NOTE,
    CALIBRATED_NOT_CHECKED_NOTE,
    DIRECTION_UNKNOWN_NOTE,
    depth_within,
    ledger_notes_from_decision,
    run_closed_sql,
    start_not_checked,
)
from shared.agronomy.agronomic_settings import (
    AGRONOMIC_SETTINGS,
    SENSOR_DIFFERENCE,
    read_settings,
)

_log = logging.getLogger(__name__)

#: FAO-56 Eq. 47 — تحويل سرعة الريح المقيسة على ارتفاع ``z`` م إلى ارتفاع 2م.
WIND_MEASUREMENT_HEIGHT_M = 10.0


def wind_2m_from_height(u_z_ms: float, z_m: float = WIND_MEASUREMENT_HEIGHT_M) -> float:
    """``u2 = uz · 4.87 / ln(67.8·z − 5.42)`` (FAO-56 Eq. 47). لـz=10م المعامل ≈ 0.748."""
    if z_m <= 0.1:
        raise ValueError("ارتفاع القياس يجب أن يتجاوز 0.1م")
    return u_z_ms * 4.87 / math.log(67.8 * z_m - 5.42)


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def et0_weather_inputs(day: dict | None) -> dict:
    """مدخلات PM الإضافيّة من يوم التوقّع المُطبَّع — **المتوسّط لا القصوى**.

    ``wind_mean_10m_ms`` ⇒ ``wind_2m_ms`` بالمعادلة 47. ``wind_max_ms`` لا يُستعمَل: قصوى
    اليوم تُضخّم ET0، ولا تحويلَ موثوقاً من القصوى إلى المتوسّط. غيابُ أيٍّ منها ⇒ ``None``
    فيسقط المحرّك إلى Hargreaves **مُعلَناً** (``degraded``) لا مُخفىً.
    """
    day = day or {}
    wind_mean = _finite(day.get("wind_mean_10m_ms"))
    rh = _finite(day.get("rh_mean_pct"))
    return {
        "solar_rad_mj_m2": _finite(day.get("solar_radiation_mj_m2")),
        "rh_mean_pct": rh if rh is not None and 0.0 <= rh <= 100.0 else None,
        "wind_2m_ms": (
            round(wind_2m_from_height(wind_mean), 3)
            if wind_mean is not None and wind_mean >= 0
            else None
        ),
    }


def et0_is_reference(product: dict | None) -> bool:
    """ET0 مرجعيّ (FAO-56 PM) أم احتياطٌ متدهور؟ ما لا يُعلِن طريقته يُعدّ متدهوراً.

    للطريقة وحدها: سلسلةُ ET0 (``/agro/et0/series``) تُعلِن ``methods`` لكلّ يوم ولا تُعلِن
    جودته، ومستهلكُها (``canonical_water_state``) يحجب قبلها إن غاب الارتفاع. لمنتجٍ واحدٍ
    يُعلِن جودته استعمل ``et0_product_is_reference``.
    """
    return (product or {}).get("method") == "fao56_penman_monteith"


def et0_product_is_reference(product: dict | None) -> bool:
    """منتجُ ET0 الواحد (``/agro/et0``) مرجعيّ؟ PM **و** ``quality_status='validated'``.

    weather-7: الطريقةُ وحدها لا تكفي. المحرّك يحسب PM بارتفاعٍ مفقود عند مستوى البحر، أو
    بمدخلٍ مرفوض، ويُعلِن ذلك ``degraded`` — وكان العامل يعدّه مرجعاً لأنّه يقرأ ``method``
    وحده. ما لا يُعلِن جودته يُعدّ متدهوراً.
    """
    return et0_is_reference(product) and (product or {}).get("quality_status") == "validated"


def field_elevation_m(value) -> float | None:
    """ارتفاع الحقل من ``fields.elevation_m`` (NUMERIC ⇒ ``Decimal``) أو ``None``.

    weather-7: كان العامل لا يمرّر الارتفاع فيحسب المحرّك PM عند مستوى البحر (ضغطٌ 101.3
    كيلوباسكال بدل ~77 عند 2300م). غائبٌ أو غيرُ منتهٍ ⇒ ``None`` ويتخطّى العامل اليوم
    بسببٍ معلن؛ لا يُفترَض ارتفاعٌ (لا 0 ولا 2000).
    """
    if isinstance(value, Decimal):
        value = float(value)
    return _finite(value)


#: v304: الأرشيف لا يثبت ERA5 بذاته؛ best_match اختيار مزوّد قد يمزج نماذج.
#: ``reanalysis`` يحتاج نموذجًا معلنًا، و``model_archive`` لا يدّعي نموذجًا بعينه.
#: ``observed`` القديمة تبقى بلا إثبات جديد؛ NULL في rain_provenance يعني نسبًا غير موثق.
RAIN_SOURCE_FORECAST = "forecast"
RAIN_SOURCE_REANALYSIS = "reanalysis"
RAIN_SOURCE_MODEL_ARCHIVE = "model_archive"
RAIN_SOURCE_STATION_OBSERVED = "station_observed"
RAIN_SOURCE_FIELD_MEASURED = "field_measured"
RAIN_SOURCE_LEGACY_OBSERVED = "observed"

#: كلُّ قيمةٍ يقبلها ``water_ledger_rain_source_check`` (v304)، بترتيب القيد.
RAIN_SOURCES = (
    RAIN_SOURCE_FORECAST,
    RAIN_SOURCE_REANALYSIS,
    RAIN_SOURCE_STATION_OBSERVED,
    RAIN_SOURCE_FIELD_MEASURED,
    RAIN_SOURCE_LEGACY_OBSERVED,
    RAIN_SOURCE_MODEL_ARCHIVE,
)

#: مطرٌ مسجَّلٌ من مصدرٍ غير التوقّع: رقمُه ليس افتراضاً، فلا يبقى معه علَمُ
#: ``precipitation_assumed_zero``. يشمل ``observed`` القديمة (معناها في v279: الأرشيف).
RAIN_SOURCES_RECORDED = frozenset(RAIN_SOURCES) - {RAIN_SOURCE_FORECAST}
_RECONCILABLE_RAIN_SOURCES = RAIN_SOURCES_RECORDED - {RAIN_SOURCE_LEGACY_OBSERVED}

#: نافذةُ إعادة تسجيل المطر (أيّام قبل اليوم). بعض نماذج الأرشيف، مثل ERA5، تتأخّر
#: (``season_simulation._ERA5_LAG_DAYS``)، وقد يغيب مطر الأمس عن المنتج المطلوب. لذلك
#: لا يُفحَص قيدُ الأمس وحده بل كلُّ قيدٍ آليٍّ متوقَّع المطر في النافذة، كلَّ دورة، حتّى
#: يمتلئ الأرشيف. النافذةُ أطولُ من التأخّر بهامش؛ ما يخرج منها متوقَّعاً يبقى معلَناً
#: ``rain_source='forecast'`` لا أرشيفاً.
RAIN_RECONCILE_WINDOW_DAYS = 10


@dataclass(frozen=True)
class RainInput:
    """Daily rain with the identity declared by the weather owner, not inferred from its value."""

    rain_mm: float
    rain_source: str | None
    provenance: dict | None


def rain_provenance(weather: dict | None, day: date, entry: dict | None = None) -> dict:
    """Keep declared per-day metadata (or the series metadata); missing identity stays null."""
    weather, entry = weather or {}, entry or {}

    def declared(key):
        value = entry[key] if key in entry else weather.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    return {
        "schema_version": 1,
        "source": declared("source"),
        "model": declared("model"),
        "source_kind": declared("source_kind"),
        "source_snapshot_id": declared("source_snapshot_id") or declared("weather_snapshot_id"),
        "valid_date": day.isoformat(),
        "timezone": declared("timezone"),
    }


def stored_rain_provenance(row) -> dict | None:
    """Read nullable JSONB without reconstructing missing evidence from a legacy label."""
    value = row.get("rain_provenance")
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else None


def _historical_rain_source(provenance: dict) -> str | None:
    source, model = provenance["source"], provenance["model"]
    if source == "open-meteo-archive":
        return (
            RAIN_SOURCE_REANALYSIS
            if model in {"era5", "era5_land", "era5_seamless"}
            else RAIN_SOURCE_MODEL_ARCHIVE
        )
    if (
        source
        and not model
        and provenance["source_kind"]
        in {
            RAIN_SOURCE_STATION_OBSERVED,
            RAIN_SOURCE_FIELD_MEASURED,
        }
    ):
        return provenance["source_kind"]
    return None


def observed_rain_by_date(historical: dict | None) -> dict[date, RainInput]:
    """هطولُ كلّ يوم مع نسبه المعلن في عرض الأرشيف (``/v1/weather/historical``).

    يُطابَق اليومُ بتاريخه لا بموضعه، ولا يُقرأ الغيابُ صفراً: يومٌ بلا ``precipitation_mm``
    منتهٍ غير سالب لا يظهر في الناتج، فيبقى قيدُه على التوقّع معلَناً.
    """
    # One daily total, never the sum of competing daily products. A conflict at the
    # best rank remains unresolved even if either product is replayed.
    rank = {
        RAIN_SOURCE_FIELD_MEASURED: 4,
        RAIN_SOURCE_STATION_OBSERVED: 3,
        RAIN_SOURCE_REANALYSIS: 2,
        RAIN_SOURCE_MODEL_ARCHIVE: 1,
        None: 0,
    }
    out: dict[date, RainInput] = {}
    conflicts: set[date] = set()
    for entry in (historical or {}).get("days") or []:
        if not isinstance(entry, dict):
            continue
        try:
            day = date.fromisoformat(str(entry.get("date") or "")[:10])
        except ValueError:
            continue
        rain = _finite(entry.get("precipitation_mm"))
        if rain is not None and rain >= 0:
            provenance = rain_provenance(historical, day, entry)
            candidate = RainInput(rain, _historical_rain_source(provenance), provenance)
            previous = out.get(day)
            if previous is None or rank[candidate.rain_source] > rank[previous.rain_source]:
                out[day] = candidate
                conflicts.discard(day)
            elif (
                rank[candidate.rain_source] == rank[previous.rain_source]
                and rain != previous.rain_mm
            ):
                conflicts.add(day)
    return {day: total for day, total in out.items() if day not in conflicts}


def observed_rain_for_date(historical: dict | None, day: date) -> float | None:
    """هطولُ ``day`` من عرض الأرشيف أو ``None`` (الغيابُ ليس صفراً)."""
    value = observed_rain_by_date(historical).get(day)
    return value.rain_mm if value is not None else None


def _row_rebuildable(row, auto_created_by: str) -> bool:
    """قيدٌ يمكن إعادة بناء استنزافه من بداية يومه؟

    كتبه العامل نفسه (اليدويّ وقيدُ الريّ المطبَّق لا يُلمَسان)، بأعلامٍ مقروءة، بلا أيّامٍ
    متخطّاةٍ قبله (بدايتُه عندئذٍ تقديرٌ لا يُعاد بناؤه)، بمدخلاتٍ منتهية، و**بـTAW/RAW
    المخزَّنين معه** (v279): لا يُعاد حسابُ قيدٍ قديمٍ بنسيج اليوم أو جذور اليوم.
    """
    if row is None or row["ledger_date"] is None or row["created_by"] != auto_created_by:
        return False
    notes = ledger_notes_from_decision(row["decision"])
    if notes is None or "missing_days_consumption_estimated" in notes:
        return False
    if any(_finite(row[k]) is None for k in ("etc_mm", "irrigation_mm", "rain_mm")):
        return False
    taw, raw = _finite(row["taw_mm"]), _finite(row["raw_mm"])
    return taw is not None and taw > 0 and raw is not None and 0 <= raw <= taw


def rain_reconcile_start(
    rows, today: date, auto_created_by: str, *, window_days: int = RAIN_RECONCILE_WINDOW_DAYS
) -> date | None:
    """أقدمُ يومٍ في النافذة قيدُه آليٌّ متوقَّعُ المطر قابلٌ لإعادة البناء، أو ``None``.

    ``None`` ⇒ لا طلبَ إلى الأرشيف في هذه الدورة (لا نداءَ شبكةٍ بلا قيدٍ ينتظره).

    A day anchored on a calibrated reading also asks for the day before it, the reading's own:
    rain there ends the anchor even when that day has no row, or one that cannot be rebuilt.
    """
    first = today - timedelta(days=window_days)
    for row in rows or []:
        day = row["ledger_date"]
        if (
            day is not None
            and first <= day < today
            and row["rain_source"] == RAIN_SOURCE_FORECAST
            and _row_rebuildable(row, auto_created_by)
        ):
            return day - timedelta(days=1) if measured_start(row) else day
    return None


# ── A day that starts from a calibrated measurement ──
#
# Its depletion is ``measured start + ETc - rain - irrigation``, not the previous row's balance
# plus the day. The start cannot be computed back from the stored depletion: a row clamped at 0
# or at TAW lost it, and a booking changes ``irrigation_mm`` before the row is rebuilt. So the
# worker stores it in the row's notes, and every path that rewrites a stored balance starts
# from it: the archive-rain pass (``rebuild_rain_chain``) and a booking on a past day
# (``plan_verified_chain_recompute``). It is replaced only when the evidence shows the reading
# may not follow yesterday's water; the row then says so, with the value it had.

#: ``calibrated_start:<mm>:<uncertainty mm>:<observation id>@<calibration id>:<time of the
#: reading>``. The ids are the evidence the start rests on: two readings can have one instant (a
#: correction, another probe), and two approved calibrations can cover one reading. They are free
#: text, so they are percent-encoded: no ``:``, ``;`` or ``@`` of their own reaches the note. A
#: note from before 2026-12-26 has no ``@<calibration id>``.
CALIBRATED_START_NOTE = "calibrated_start"
CALIBRATED_REVISION_NOTE = "calibrated_revision"
#: ``calibrated_difference_accepted:<points>``: another sensor of that depth read otherwise at the
#: same instant, within what the farm accepts (ADR-0064). Without that setting there is no start.
CALIBRATED_DIFFERENCE_NOTE = "calibrated_difference_accepted"
#: ``calibrated_sensor_not_used:<reason>[:<detail>][:<run>]`` on a day that could not anchor.
CALIBRATED_NOT_USED_NOTE = "calibrated_sensor_not_used"
#: ``calibrated_sensor_anchor_withdrawn:<mm it had>:<reason>[:<run>]``.
CALIBRATED_WITHDRAWN_NOTE = "calibrated_sensor_anchor_withdrawn"
CALIBRATED_RAIN_UNKNOWN_NOTE = "calibrated_day_rain_unknown"
_DISAGREES_NOTE = "calibrated_sensor_disagrees_with_balance"
#: The consumers' note for "this balance may lack water": an upper bound until re-anchored.
_STALE_CHAIN_NOTE = "irrigation_unknown_inherited"


@dataclass(frozen=True)
class MeasuredStart:
    depletion_mm: float
    uncertainty_mm: float
    observed_at: datetime
    observation_id: str
    calibration_id: str = ""  # "": not recorded
    calibration_revision: str | None = None
    observation_revision: str | None = None
    accepted_difference: float | None = None  # only when another sensor differed within it

    def note(self) -> str:
        evidence = "@".join(
            quote(i, safe="") for i in (self.observation_id, self.calibration_id) if i
        )
        return (
            f"{CALIBRATED_START_NOTE}:{self.depletion_mm}:{self.uncertainty_mm}"
            f":{evidence}:{self.observed_at.isoformat()}"
        )

    def evidence_notes(self) -> list[str]:
        notes = [self.note()]
        if self.calibration_id and self.calibration_revision and self.observation_revision:
            notes.append(
                f"{CALIBRATED_REVISION_NOTE}:v1:{quote(self.calibration_id, safe='')}:"
                f"{self.calibration_revision}:{self.observation_revision}"
            )
        if self.accepted_difference is not None:
            # In full: the day is asked again with the number its note names.
            points = repr(float(self.accepted_difference)).removesuffix(".0")
            notes.append(f"{CALIBRATED_DIFFERENCE_NOTE}:{points}")
        return notes


def measured_start(row) -> MeasuredStart | None:
    """The calibrated measurement a stored row starts from, or ``None``.

    Only a note :meth:`MeasuredStart.note` writes is read: another format, a part missing or cut
    short, a number that is not finite is no start, and the row is not rebuilt from a guess.
    """
    notes = ledger_notes_from_decision(row["decision"]) or []
    if CALIBRATED_ANCHOR_NOTE not in notes:
        return None
    for note in notes:
        kind, _, rest = note.partition(":")
        if kind == CALIBRATED_START_NOTE:
            try:
                mm, sigma, evidence, at = rest.split(":", 3)
                observation, _, calibration = evidence.partition("@")
                start = MeasuredStart(
                    float(mm),
                    float(sigma),
                    datetime.fromisoformat(at),
                    unquote(observation),
                    unquote(calibration),
                )
            except ValueError:
                return None
            if (
                0 <= start.depletion_mm < math.inf
                and 0 <= start.uncertainty_mm < math.inf
                and start.observed_at.tzinfo is not None
                and start.observation_id
                and start.note() == note
            ):
                for said in notes:
                    kind, _, points = said.partition(":")
                    if kind == CALIBRATED_DIFFERENCE_NOTE and re.fullmatch(r"\d+(\.\d+)?", points):
                        start = replace(start, accepted_difference=float(points))
                revisions = [n for n in notes if n.partition(":")[0] == CALIBRATED_REVISION_NOTE]
                if len(revisions) != 1:
                    return start
                parts = revisions[0].split(":")
                if (
                    len(parts) != 5
                    or parts[1] != "v1"
                    or not start.calibration_id
                    or parts[2] != quote(start.calibration_id, safe="")
                    or not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in parts[3:])
                ):
                    return start
                return replace(start, calibration_revision=parts[3], observation_revision=parts[4])
    return None


class Withdrawal(NamedTuple):
    """What a pass found about a stored day's measured start (``withdrawn_anchors``)."""

    why: str | None  # why it no longer holds; None: checked, and it holds (or went already)
    unbooked: bool = False  # water of the day before is not in that day's balance
    unread: bool = False  # part of the evidence could not be read: silence is not a check


def _reason(*parts) -> str:
    """Parts of a stored reason. ``;`` separates notes, so nothing outside this set is stored."""
    return ":".join(
        re.sub(r"[^\w.:+-]", "_", str(p))[:200] for p in parts if p is not None and p != ""
    )


def _is_anchor_note(note: str) -> bool:
    return (
        note in {CALIBRATED_ANCHOR_NOTE, CALIBRATED_RAIN_UNKNOWN_NOTE, _DISAGREES_NOTE}
        or note.startswith("irrigation_response_")
        or note.partition(":")[0]
        in {
            CALIBRATED_START_NOTE,
            CALIBRATED_REVISION_NOTE,
            CALIBRATED_DIFFERENCE_NOTE,
            CALIBRATED_NOT_CHECKED_NOTE,
        }
    )


def _without_not_checked(row):
    """The row without the note that its start was not checked; the same object without one."""
    notes = ledger_notes_from_decision(row["decision"]) or []
    kept = [n for n in notes if not start_not_checked([n])]
    return row if kept == notes else {**dict(row), "decision": "auto:" + ";".join(kept)}


def rain_refusal(day_before) -> str | None:
    """Why the rain of the reading's day rules the reading out, or ``None``.

    The ledger has a day's rain as one total, with no hours. A reading can only be known to
    follow that rain when it is taken at or after the end of the local day, and the readings
    that may anchor end there. So a day with any effective rain gives no anchor.
    """
    from api.water_balance import _effective_rain

    rain = day_before["rain_mm"] if day_before is not None else None
    if rain is None or _effective_rain(max(float(rain), 0.0)) == 0:
        return None
    return "rain_time_unknown"


def _rain_unknown(day_before) -> bool:
    """No figure for that day's rain, or a zero the worker assumed."""
    if day_before is None or day_before["rain_mm"] is None:
        return True
    notes = ledger_notes_from_decision(day_before["decision"]) or []
    return "precipitation_assumed_zero" in notes


def _anchor_notes(start: MeasuredStart, day_before, taw_mm: float) -> list[str]:
    """The notes of a day anchored on ``start``, against the day before as it is stored now."""
    notes = [CALIBRATED_ANCHOR_NOTE, *start.evidence_notes()]
    if _rain_unknown(day_before):
        notes.append(CALIBRATED_RAIN_UNKNOWN_NOTE)
    if day_before is not None:
        gap = balance_disagreement(
            _finite(day_before["depletion_mm"]),
            start.depletion_mm,
            start.uncertainty_mm,
            taw_mm=taw_mm,
        )
        if gap.get("disagrees"):
            notes.append(_DISAGREES_NOTE)
        verdict = irrigation_response(_finite(day_before["irrigation_mm"]), gap).get("verdict")
        if verdict:
            notes.append(verdict)
    return notes


def _about_water(why: str) -> bool:
    """Water the start does not have (it only lowers depletion), or a fault of the reading?"""
    return why.startswith(("irrigation_", "rain_")) or "not_after_irrigation_stop" in why


def _balance_lacks_water(why: str, unbooked: bool, day_before, its_start: float | None) -> bool:
    """Does the balance of ``day_before`` lack water behind the withdrawal ``why``?

    It does when its row lacks some of that day's water (``unbooked``), whatever ended the start.
    It does too when the row has the water and the balance was not computed from it: a person's
    edit of the water or the rain changes the figure alone. So the balance is computed again from
    ``its_start``; one that cannot be is not known to hold the water. A reading withdrawn for a
    reason of its own (superseded) gives no cause for that second question.
    """
    from api.water_ledger_auto import AUTO_CREATED_BY

    if unbooked:
        return True
    if not _about_water(why):
        return False
    if not _row_rebuildable(day_before, AUTO_CREATED_BY):
        return True
    own = rebuild_ledger_row(
        day_before,
        start_depletion_mm=its_start,
        rain_mm=max(float(day_before["rain_mm"]), 0.0),
        rain_source=day_before["rain_source"],
        taw_mm=float(day_before["taw_mm"]),
        raw_mm=float(day_before["raw_mm"]),
    )
    stored = _finite(day_before["depletion_mm"])
    return own is None or stored is None or abs(own["depletion_mm"] - stored) > 0.011


def _withdraw_without_rebuild(row, start: MeasuredStart, why: str) -> dict:
    """The anchor does not hold and there is no balance before it to start from instead.

    The figure stays, because nothing better is stored; the row stops calling it a measurement.
    When water ended the anchor the row says it may lack water, which consumers already read as
    an upper bound. When the reading itself was wrong, the true value may be on either side.
    """
    from api.water_ledger_auto import CONFIDENCE_BOOTSTRAP, applied_water_status

    notes = [n for n in ledger_notes_from_decision(row["decision"]) or [] if not _is_anchor_note(n)]
    notes.append(_reason(CALIBRATED_WITHDRAWN_NOTE, start.depletion_mm, why))
    limit = _STALE_CHAIN_NOTE if _about_water(why) else DIRECTION_UNKNOWN_NOTE
    if limit not in notes:
        notes.append(limit)
    return {
        "rain_mm": row["rain_mm"],
        "rain_source": row["rain_source"],
        "rain_provenance": stored_rain_provenance(row),
        "depletion_mm": row["depletion_mm"],
        "deficit_mm": round(max(float(row["depletion_mm"]) - float(row["raw_mm"]), 0.0), 2),
        "confidence": CONFIDENCE_BOOTSTRAP,
        "decision": "auto:" + ";".join(notes),
        "applied_water_status": applied_water_status(notes),
    }


def rebuild_ledger_row(
    row,
    *,
    start_depletion_mm: float | None,
    rain_mm: float,
    rain_source: str | None,
    taw_mm: float,
    raw_mm: float,
    rain_provenance: dict | None = None,
    day_before=None,
    anchor_withdrawn: str | None = None,
    water_missing: bool = False,
) -> dict | None:
    """قيدٌ آليٌّ مُعاداً حسابُه من بداية يومه — نقيّ.

    ``Dr = clamp(Dr_start + ETc − P_eff(rain) − I, 0, TAW)`` بالمعادلة نفسها في
    ``compute_daily_ledger_entry``، و``Dr_start`` استنزافُ القيد السابق (مُعاداً بناؤه إن
    تغيّر)، أو التهيئة المعلنة Dr=0 إن حمل القيدُ ``bootstrap_assumed_field_capacity``.
    بدايةٌ مفقودة في غير التهيئة ⇒ ``None`` (لا يُختلَق صفر). مطرٌ صار مرصوداً يُسقِط علَمَ
    ``precipitation_assumed_zero``؛ وتُشتقّ الثقةُ من الأعلام الباقية كما يشتقّها المُنتِج.

    A row anchored on a calibrated reading starts from its own measured start, whatever
    ``start_depletion_mm`` says, unless ``anchor_withdrawn`` gives the reason it no longer holds.
    ``water_missing`` says that the ``start_depletion_mm`` used lacks water of the day before.
    ``day_before`` is the previous day's row as it stands now: the notes that compare the probe
    with the balance are derived from it again.
    """
    from api.water_balance import _effective_rain
    from api.water_ledger_auto import (
        _BIASING_ASSUMPTIONS,
        _BOOTSTRAP_NOTE,
        CONFIDENCE_AUTO,
        CONFIDENCE_BOOTSTRAP,
        applied_water_status,
    )

    rain = _finite(rain_mm)
    if rain is None or rain < 0:
        raise ValueError(f"rain_mm يجب أن يكون عدداً منتهياً ≥ 0 — وصل {rain_mm!r}")
    if not (_finite(taw_mm) and taw_mm > 0) or _finite(raw_mm) is None or raw_mm > taw_mm:
        raise ValueError("TAW/RAW غير صالحين لإعادة حساب القيد")
    dropped = {"depletion_capped_at_taw", DIRECTION_UNKNOWN_NOTE}  # it now has a start
    if rain_source in RAIN_SOURCES_RECORDED:
        dropped.add("precipitation_assumed_zero")
    notes = [n for n in (ledger_notes_from_decision(row["decision"]) or []) if n not in dropped]
    if CALIBRATED_ANCHOR_NOTE in notes:
        measured = measured_start(row)
        if measured is None:
            return None  # its start is not stored: the row cannot be rebuilt, nor guessed
        unchecked = [n for n in notes if start_not_checked([n])]
        notes = [n for n in notes if not _is_anchor_note(n)]
        if anchor_withdrawn is None:
            start_depletion_mm = measured.depletion_mm
            notes = [*_anchor_notes(measured, day_before, taw_mm), *unchecked, *notes]
        else:
            notes.append(
                _reason(CALIBRATED_WITHDRAWN_NOTE, measured.depletion_mm, anchor_withdrawn)
            )
    if water_missing and _STALE_CHAIN_NOTE not in notes:
        notes.append(_STALE_CHAIN_NOTE)
    if _BOOTSTRAP_NOTE in notes:
        start = 0.0
    elif _finite(start_depletion_mm) is None:
        return None
    else:
        start = min(max(float(start_depletion_mm), 0.0), taw_mm)
    raw = start + float(row["etc_mm"]) - _effective_rain(rain) - float(row["irrigation_mm"])
    depletion = depth_within(raw, taw_mm)
    if raw > taw_mm:
        notes.append("depletion_capped_at_taw")
    return {
        "rain_mm": rain,
        "rain_source": rain_source,
        "rain_provenance": rain_provenance,
        "depletion_mm": depletion,
        "deficit_mm": round(max(depletion - raw_mm, 0.0), 2),
        "confidence": (
            CONFIDENCE_BOOTSTRAP
            if (
                _BOOTSTRAP_NOTE in notes
                or _BIASING_ASSUMPTIONS.intersection(notes)
                or start_not_checked(notes)
            )
            else CONFIDENCE_AUTO
        ),
        "decision": "auto:" + (";".join(notes) if notes else "daily_balance"),
        "applied_water_status": applied_water_status(notes),
    }


#: Two stored balances are one when they differ by no more than their rounding.
SAME_BALANCE_MM = 0.011


def _rebuilt_on(row, day_before, auto_created_by: str) -> dict | None:
    """The worker's ``row`` computed again on the row before it, or ``None`` when it cannot be."""
    if not _row_rebuildable(row, auto_created_by) or float(row["rain_mm"]) < 0:
        return None
    if day_before is None or (row["ledger_date"] - day_before["ledger_date"]).days != 1:
        day_before = None  # a skipped day: the row started from an estimate
    return rebuild_ledger_row(
        row,
        start_depletion_mm=None if day_before is None else _finite(day_before["depletion_mm"]),
        rain_mm=float(row["rain_mm"]),
        rain_source=row["rain_source"],
        taw_mm=float(row["taw_mm"]),
        raw_mm=float(row["raw_mm"]),
        day_before=day_before,
    )


#: What ended the carry of a person's balance: a day with a start of its own.
CARRY_ENDED_BY_PERSON = "person_entry"
CARRY_ENDED_BY_MEASUREMENT = "calibrated_measurement"
CARRY_ENDED_BY_BOOTSTRAP = "bootstrap_after_skipped_days"


def plan_correction_recompute(rows, auto_created_by: str = AUTO_CREATED_BY):
    """Carry a person's balance through the worker's days after it — pure.

    ``rows`` ascending, the person's own first. Returns ``(updates, stale_from, ended)``: the
    rebuilt rows, the first computed day that cannot be rebuilt (``None``: all were), and the day
    with a start of its own that ended the walk, with what it is: another person's, a calibrated
    measurement, or a bootstrap that does not follow a stated day (``None``: it reached the last).
    """
    from api.water_ledger_auto import _BOOTSTRAP_NOTE, never_computed

    updates: list[dict] = []
    previous = rows[0]
    for row in rows[1:]:
        day = row["ledger_date"]
        if never_computed(row, auto_created_by) or row["depletion_mm"] is None:
            continue  # it holds water and no balance, whoever wrote it
        if row["created_by"] != auto_created_by:
            return updates, None, (day, CARRY_ENDED_BY_PERSON)
        notes = ledger_notes_from_decision(row["decision"]) or []
        if measured_start(row) is not None:
            return updates, None, (day, CARRY_ENDED_BY_MEASUREMENT)
        if _BOOTSTRAP_NOTE in notes and (day - previous["ledger_date"]).days != 1:
            return updates, None, (day, CARRY_ENDED_BY_BOOTSTRAP)
        # What the old start lacked is not inherited from the new one, and a day that assumed
        # field capacity for want of a balance before it has one now.
        gone = (_STALE_CHAIN_NOTE, _BOOTSTRAP_NOTE)
        kept = ";".join(n for n in notes if n not in gone) or "daily_balance"
        fixed = _rebuilt_on({**dict(row), "decision": "auto:" + kept}, previous, auto_created_by)
        if fixed is None:
            return updates, day, None
        updates.append(
            {
                **fixed,
                "ledger_date": row["ledger_date"],
                "expected_depletion_mm": row["depletion_mm"],
            }
        )
        previous = {**dict(row), **fixed}
    return updates, None, None


def reconcile_forecast_rain(
    prev,
    *,
    start_depletion_mm: float | None,
    observed_rain_mm: float,
    taw_mm: float,
    raw_mm: float,
    rain_source: str | None = None,
    rain_provenance: dict | None = None,
) -> dict | None:
    """Compatibility helper: a bare amount cannot establish a model or a measurement source."""
    if rain_source not in _RECONCILABLE_RAIN_SOURCES or rain_provenance is None:
        return None
    return rebuild_ledger_row(
        prev,
        start_depletion_mm=start_depletion_mm,
        rain_mm=observed_rain_mm,
        rain_source=rain_source,
        rain_provenance=rain_provenance,
        taw_mm=taw_mm,
        raw_mm=raw_mm,
    )


def rebuild_rain_chain(
    rows,
    observed: dict[date, RainInput | float],
    today: date,
    auto_created_by: str,
    *,
    window_days: int = RAIN_RECONCILE_WINDOW_DAYS,
    withdrawn: dict[date, Withdrawal] | None = None,
) -> tuple[list[dict], float | None]:
    """إعادة تسجيل المطر ذي المصدر المعلن في النافذة وإعادة بناء السلسلة بعده — نقيّ.

    ``rows`` قيودُ الحقل قبل اليوم تصاعديّاً (بما فيها يومٌ قبل النافذة مرساةً). لكلّ قيد:

    * آلي متوقّع المطر داخل النافذة وله قيمة بمصدر معلوم ⇒ يُستبدل المطر مع نسبه؛
    * آليٌّ تغيّرت بدايتُه (القيدُ السابق المتّصل أُعيد بناؤه) ⇒ يُعاد بناؤه بمطره كما هو
      ومصدره كما هو (توقّعٌ لم يُرصَد بعد يبقى توقّعاً)؛
    * anchored on a calibrated reading ⇒ rebuilt from its own measured start, never from the
      day before. ``withdrawn`` (``withdrawn_anchors``: day ⇒ reason) and rain that now reached
      the day before end the anchor: the row then starts from the day before and says why, and
      that it is an upper bound when that balance lacks some of its day's water. The same is said
      of a row whose anchor went earlier, when such water is found later, and a start that was
      not checked on its own day loses that note once it is;
    * غيرُ ذلك (يدويّ، بعد فجوة، بلا TAW مخزَّن، …) ⇒ لا يُلمَس وتنقطع السلسلة عنده: قيمتُه
      هي البداية لما بعده كما هي مخزَّنة.

    يعيد ``(updates, carry)``: التحديثات بالترتيب، كلٌّ يحمل ما كان عليه القيد
    (``expected_*``) ليُشترَط في UPDATE، و``carry`` استنزافُ آخر قيدٍ إن أُعيد بناؤه أو ``None``.

    The walk ends at a skipped day: a balance after it was estimated with that day's water, which
    these rows alone do not say. The worker settles those days once the updates are stored
    (``catch_up_past_days``) and starts today from the stored balance, never from ``carry``.
    """
    first = today - timedelta(days=window_days)
    updates: list[dict] = []
    carry: float | None = None
    previous = None
    previous_start: float | None = None  # what ``previous`` started from
    for row in rows or []:
        day = row["ledger_date"]
        contiguous = (
            previous is not None
            and day is not None
            and previous["ledger_date"] is not None
            and day == previous["ledger_date"] + timedelta(days=1)
        )
        in_window = day is not None and first <= day < today
        rebuildable = in_window and _row_rebuildable(row, auto_created_by)
        incoming = observed.get(day)
        # Unknown identity cannot retire the forecast-rain limitation consumed by the
        # irrigation guards. Keep the forecast until the weather owner names its source.
        rain_fix = (
            rebuildable
            and row["rain_source"] == RAIN_SOURCE_FORECAST
            and isinstance(incoming, RainInput)
            and incoming.rain_source in _RECONCILABLE_RAIN_SOURCES
            and incoming.provenance is not None
        )
        start_changed = carry is not None and contiguous
        day_before = previous if contiguous else None
        anchor = measured_start(row) if rebuildable else None
        start = _finite(day_before["depletion_mm"]) if day_before is not None else None
        found = (withdrawn or {}).get(day)  # None: this pass did not ask, or could not
        why, unbooked, unread = found or Withdrawal(None, unread=True)
        current = row
        if anchor is not None:
            if not unread:
                current = _without_not_checked(row)
            elif found is not None and not why:
                notes = ledger_notes_from_decision(row["decision"]) or []
                if not start_not_checked(notes):
                    reason = (
                        "calibration_revision_unrecorded"
                        if not anchor.calibration_revision
                        else "calibration_revision_unread"
                    )
                    current = {
                        **dict(row),
                        "decision": "auto:"
                        + ";".join([*notes, _reason(CALIBRATED_NOT_CHECKED_NOTE, reason)]),
                    }
            why = why or rain_refusal(day_before)
            archived = observed.get(day - timedelta(days=1))
            if (
                why is None
                and isinstance(archived, RainInput)
                and archived.rain_source in _RECONCILABLE_RAIN_SOURCES
                and (day_before is None or day_before["rain_source"] == RAIN_SOURCE_FORECAST)
            ):
                why = rain_refusal({"rain_mm": archived.rain_mm})
                unbooked = why is not None  # that day's row still has the forecast
        lacks_water = start is not None and (
            unbooked
            if anchor is None
            else why is not None and _balance_lacks_water(why, unbooked, day_before, previous_start)
        )
        fixed = None
        if rebuildable and (rain_fix or start_changed or why or lacks_water or current is not row):
            fixed = rebuild_ledger_row(
                current,
                start_depletion_mm=start,
                rain_mm=incoming.rain_mm if rain_fix else float(row["rain_mm"]),
                rain_source=incoming.rain_source if rain_fix else row["rain_source"],
                rain_provenance=incoming.provenance if rain_fix else stored_rain_provenance(row),
                taw_mm=float(row["taw_mm"]),
                raw_mm=float(row["raw_mm"]),
                day_before=day_before,
                anchor_withdrawn=why,
                water_missing=lacks_water,
            )
            if fixed is None and why:
                fixed = _withdraw_without_rebuild(row, anchor, why)
        if fixed is None:
            carry = None
        else:
            updates.append(
                {
                    **fixed,
                    "ledger_date": day,
                    "expected_rain_source": row["rain_source"],
                    "expected_depletion_mm": row["depletion_mm"],
                    "expected_rain_provenance": stored_rain_provenance(row),
                }
            )
            carry = fixed["depletion_mm"]
        previous = row if fixed is None else {**dict(row), **fixed}
        previous_start = start
    return updates, carry


@dataclass(frozen=True)
class DailyKc:
    crop_id: str
    kc: float
    stage: str
    days_since_sowing: int
    phenology_progress: float


#: أسماء مراحل ``water_ledger.stage`` باصطلاح المنصّة (كما في ``v226`` ``phenology_stage``)
#: لا أسماء ``GrowthStage`` الداخليّة.
_LEDGER_STAGE = {"mid_season": "mid", "late_season": "late"}


def daily_kc(crop: str | None, sowing_date: date | None, today: date) -> DailyKc | None:
    """Kc الطوريّ لليوم من بطاقة المحصول (منحنى FAO-56 الرباعيّ) — أو ``None`` إن جُهِل.

    لا احتياطَ إلى محصولٍ آخر ولا إلى Kc منتصف الموسم: محصولٌ بلا بطاقة، أو بلا تاريخ
    زراعة، أو تاريخٌ في المستقبل ⇒ ``None``.
    """
    crop_id = resolve_crop_id(crop)
    profile = crop_kc_profile(crop_id)
    if profile is None or not isinstance(sowing_date, date):
        return None
    days = (today - sowing_date).days
    if days < 0:
        return None
    kc, stage = kc_for_age(profile, days)
    stage_label = _LEDGER_STAGE.get(stage.value, stage.value)
    season_days = max(1.0, float(sum(profile.stage_days)))
    return DailyKc(
        crop_id=str(crop_id),
        kc=round(float(kc), 3),
        stage=stage_label,
        days_since_sowing=days,
        phenology_progress=min(1.0, days / season_days),
    )


#: FAO-56 Table 22 — نسبة الاستنزاف المسموح ``p`` عند ETc ≈ 5 مم/يوم. القيمُ مُدخَلةٌ من
#: الجدول للمحاصيل التي تحمل بطاقةً هنا؛ ما ليس فيها يبقى على 0.5 **بعلَم** لا بصمت.
DEPLETION_FRACTION_TABLE22: dict[str, float] = {
    "maize": 0.55,
    "wheat": 0.55,
    "barley": 0.55,
    "sorghum": 0.55,
    "millet": 0.55,
    "alfalfa": 0.55,
    "cotton": 0.65,
    "sunflower": 0.45,
    "peanut": 0.50,
    "chickpea": 0.50,
    "lentil": 0.50,
    "faba_bean": 0.45,
    "pea": 0.35,
    "tomato": 0.40,
    "pepper": 0.30,
    "eggplant": 0.45,
    "potato": 0.35,
    "onion": 0.30,
    "garlic": 0.30,
    "cucumber": 0.50,
    "melon": 0.40,
    "watermelon": 0.40,
    "citrus": 0.50,
    "date_palm": 0.50,
}
DEPLETION_FRACTION_DEFAULT = 0.5


def depletion_fraction(crop: str | None, etc_mm_day: float | None) -> tuple[float, bool]:
    """``p`` للمحصول مُعدَّلاً بـETc: ``p = p_table + 0.04·(5 − ETc)`` محصوراً في [0.1, 0.8].

    (FAO-56، الحاشية على Table 22.) تُرجِع ``(p, is_default)``؛ محصولٌ بلا قيمة جدول ⇒
    ``(0.5 مُعدَّلة, True)`` — والمستدعي يعلن العلَم.
    """
    crop_id = resolve_crop_id(crop)
    base = DEPLETION_FRACTION_TABLE22.get(str(crop_id)) if crop_id else None
    is_default = base is None
    p = DEPLETION_FRACTION_DEFAULT if base is None else base
    etc = _finite(etc_mm_day)
    if etc is not None and etc >= 0:
        p = p + 0.04 * (5.0 - etc)
    return round(min(0.8, max(0.1, p)), 3), is_default


async def ledger_root_zone(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str | None,
    crop_kc: DailyKc,
    variety: str | None,
    texture: str | None,
    etc_mm_day: float,
) -> dict:
    """TAW/RAW لقيد اليوم: منطقة الجذور القانونيّة أوّلاً، واحتياطُ القوام **بعلَم**.

    ``p`` من FAO-56 Table 22 مُعدَّلاً بـETc اليوم (لا 0.5 ثابتة). المسار القانونيّ يتطلّب
    طبقات تربة مقيسة وسياسة جذور مُعتمَدة للمحصول؛ حجبُه (سببٌ معلن) ⇒ جدول القوام بعمقٍ
    افتراضيّ، و``root_zone_texture_fallback=True`` يُخفّض ثقة القيد. لا يُختلَق عمق.

    An expert's activated RAW fraction, while it is in force, replaces the table's ``p``.
    """
    from api.calibration_ingest import active_raw_activation
    from api.canonical_root_zone_profile import resolve_canonical_root_zone_profile
    from api.soil_water import soil_water_params

    p, p_default = depletion_fraction(crop_kc.crop_id, etc_mm_day)
    activation, expert_unread = None, False
    try:
        async with conn.transaction():
            activation = await active_raw_activation(
                conn,
                tenant_id=tenant_id,
                field_id=field_id,
                season_id=season_id,
                crop_id=crop_kc.crop_id,
            )
    except Exception as exc:  # noqa: BLE001 — an optional input must not cost the day its row
        _log.warning("expert fraction read failed for %s: %s", field_id, type(exc).__name__)
        expert_unread = True
    if activation is not None:
        p, p_default = float(activation["raw_fraction"]), False
    p_expert = activation["version"] if activation is not None else None
    blocked_reason = "season_unknown"
    if season_id:
        profile = await resolve_canonical_root_zone_profile(
            conn,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            crop=crop_kc.crop_id,
            variety=variety,
            phenology_progress=crop_kc.phenology_progress,
            raw_fraction=p,
        )
        if not isinstance(profile, dict):
            return {
                "taw_mm": float(profile.taw_mm),
                "raw_mm": float(profile.raw_mm),
                "root_depth_m": float(profile.root_depth_m),
                # What a calibrated sensor reading needs to become depletion. TAW above rests on the
                # same two values: a missing infiltration test or an old profile (``operational_
                # eligible``) says nothing against them, and without them the day starts unmeasured.
                "field_capacity": float(profile.field_capacity_weighted),
                "wilting_point": float(profile.wilting_point_weighted),
                "source": "canonical_root_zone",
                "root_zone_texture_fallback": False,
                "depletion_fraction": p,
                "depletion_fraction_default": p_default,
                "depletion_fraction_expert": p_expert,
                "depletion_fraction_expert_unread": expert_unread,
            }
        blocked_reason = str(profile.get("reason") or "canonical_root_zone_blocked")
    sw = soil_water_params(texture=texture, root_depth_m=None, raw_fraction=p)
    return {
        "taw_mm": float(sw["taw_mm"]),
        "raw_mm": float(sw["raw_mm"]),
        "root_depth_m": None,
        "field_capacity": None,
        "wilting_point": None,
        "source": f"texture_table_fallback:{blocked_reason}",
        "root_zone_texture_fallback": True,
        "depletion_fraction": p,
        "depletion_fraction_default": p_default,
        "depletion_fraction_expert": p_expert,
        "depletion_fraction_expert_unread": expert_unread,
    }


# ═══ Calibrated soil moisture → water balance (SM-01..SM-09) ═══════════════════════════════
#
# Calibrated soil moisture → water balance (SM-01..SM-09).
#
# Sensor soil moisture used to stop at the soil evidence store: the daily water balance (FAO-56)
# carried depletion forward from the previous day and never read a sensor, so no calibration,
# approved or not, could change an irrigation decision.
#
# This module is pure (no I/O). It takes:
#
# * a raw reading from ``soil_observations`` (v155; property ``soil_moisture``, volumetric %);
# * the approved sensor calibrations stored in ``soil_regional_calibrations`` (v165) under
#   ``product_type = 'soil_moisture_sensor_linear'``, payload::
#
#       {"slope": a, "intercept": b,            # theta_corrected = a * theta_raw + b, vol %
#        "unit": "vwc_pct",                     # volumetric; gravimetric is refused
#        "rmse_vwc_pct": r,                     # against oven-dry reference samples
#        "sample_count": n, "reference_method": "gravimetric_105C",
#        "source_ids": [...], "depth_from_cm": d0, "depth_to_cm": d1,
#        "valid_from": iso, "valid_until": iso, "approved_by": who}
#
# * the canonical root-zone profile's weighted field capacity and wilting point.
#
# and returns the corrected reading and the depletion it implies, with its uncertainty, or a stated
# reason why no calibrated value exists. The raw reading is never replaced; nothing is adjusted
# automatically: only a calibration a specialist approved is applied.
#
# (Folded in from api/soil_moisture_calibration.py: it is one more input of the daily ledger, and
# the sahool-platform module budget does not grow for it.)

PRODUCT_TYPE = "soil_moisture_sensor_linear"
APPROVED = "approved"
MIN_REFERENCE_SAMPLES = 3
# The gateway firmware's "soil_moisture_pct" is a two-point dry/wet index of the raw ADC
# (esp32_mesh_gateway.ino), not volumetric water content: the field calibration against oven-dry
# samples maps that index to theta, so its slope is often well below 1 (index 0-100 -> theta
# 5-40 % is about 0.35). Outside this range it is not a calibration of the same quantity.
SLOPE_RANGE = (0.1, 2.0)


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _depth_interval(record: dict) -> tuple[float, float] | None:
    """A probe's declared interval must have a finite, nonnegative, nonzero thickness."""
    start, end = _num(record.get("depth_from_cm")), _num(record.get("depth_to_cm"))
    return (start, end) if start is not None and end is not None and 0 <= start < end else None


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def calibration_problem(record: dict) -> str | None:
    """Why a stored calibration cannot be applied at all, or None when it is usable."""
    if record.get("product_type") != PRODUCT_TYPE:
        return "not_a_sensor_calibration"
    if record.get("status") != APPROVED:
        return "calibration_not_approved"
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return "calibration_payload_invalid"
    if payload.get("unit") != "vwc_pct":
        return "calibration_unit_not_volumetric"
    slope, intercept = _num(payload.get("slope")), _num(payload.get("intercept"))
    if slope is None or intercept is None:
        return "calibration_coefficients_missing"
    if not SLOPE_RANGE[0] <= slope <= SLOPE_RANGE[1]:
        return "calibration_slope_out_of_range"
    rmse = _num(payload.get("rmse_vwc_pct"))
    if rmse is None or rmse < 0:
        return "calibration_rmse_missing"
    if rmse > 100:  # both sides of the error lie in 0..100 %, so no real error is larger
        return "calibration_rmse_out_of_range"
    count = payload.get("sample_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < MIN_REFERENCE_SAMPLES:
        return "calibration_reference_samples_insufficient"
    if not isinstance(payload.get("approved_by"), str) or not payload["approved_by"].strip():
        return "calibration_approver_missing"
    # The payload's own contract above. ``source_ids`` as one text would pass for every probe
    # whose id is part of it.
    if payload.get("reference_method") != "gravimetric_105C":
        return "calibration_reference_method_invalid"
    sources = payload.get("source_ids")
    if (
        not isinstance(sources, list)
        or not sources
        or any(not isinstance(source, str) or not source.strip() for source in sources)
    ):
        return "calibration_source_ids_invalid"
    if _depth_interval(payload) is None:
        return "calibration_depth_invalid"
    start, end = _when(payload.get("valid_from")), _when(payload.get("valid_until"))
    if start is None or end is None:
        return "calibration_validity_missing"
    if start.tzinfo is None or end.tzinfo is None:
        # A naive time cannot be placed against a reading's instant: comparing them raised and
        # skipped the whole field every day. Refused here, with its reason, the field goes on.
        return "calibration_validity_needs_timezone"
    return None


def _calibration_rank(record: dict) -> tuple:
    """Order of preference among covering calibrations: valid_from, approved_at, then id."""
    payload = record["payload"]
    approved_at = _when(payload.get("approved_at"))
    if approved_at is not None and approved_at.tzinfo is None:
        approved_at = None  # an unplaceable approval time does not rank
    return (
        _when(payload["valid_from"]),
        approved_at is not None,
        approved_at.timestamp() if approved_at is not None else 0.0,
        str(record.get("calibration_id") or ""),
    )


def select_calibration(reading: dict, records: list[dict]) -> tuple[dict | None, str]:
    """The approved calibration that covers this reading (source, depth, time), or a reason.

    Among several that cover it, the one valid from the latest date wins, so a new approved
    version applies from its own date and an earlier reading keeps the version of its time. A tie
    goes to the latest approval, then to the greater calibration id, so the choice never depends
    on the order the rows were read in.
    """
    observed = _when(reading.get("observed_at"))
    if observed is None or observed.tzinfo is None:
        return None, "reading_time_unknown"
    reading_depth = _depth_interval(reading)
    if reading_depth is None:
        return None, "reading_depth_invalid"
    if not isinstance(reading.get("source_id"), str) or not reading["source_id"].strip():
        return None, "reading_source_unknown"
    covering = []
    reasons = set()
    for record in records:
        problem = calibration_problem(record)
        if problem:
            reasons.add(problem)
            continue
        payload = record["payload"]
        if reading.get("source_id") not in (payload.get("source_ids") or []):
            reasons.add("calibration_other_sensor")
            continue
        if reading_depth != _depth_interval(payload):
            reasons.add("calibration_other_depth")
            continue
        if not _when(payload["valid_from"]) <= observed <= _when(payload["valid_until"]):
            reasons.add("calibration_expired_or_not_yet_valid")
            continue
        covering.append(record)
    if not covering:
        if not records:
            return None, "no_calibration"
        # The most specific refusal: a covering record that lapsed beats one for another sensor.
        for reason in (
            "calibration_expired_or_not_yet_valid",
            "calibration_other_depth",
            "calibration_other_sensor",
        ):
            if reason in reasons:
                return None, reason
        return None, sorted(reasons)[0]
    best = max(covering, key=_calibration_rank)
    return best, "approved_calibration_applied"


def apply_calibration(raw_vwc_pct, record: dict) -> dict:
    """theta_corrected = slope * theta_raw + intercept, with the raw value kept beside it."""
    raw = _num(raw_vwc_pct)
    payload = record["payload"]
    if raw is None or not 0 <= raw <= 100:
        return {"available": False, "reason": "raw_reading_invalid", "raw_vwc_pct": raw}
    corrected = payload["slope"] * raw + payload["intercept"]
    if not 0 <= corrected <= 100:
        return {"available": False, "reason": "corrected_reading_out_of_range", "raw_vwc_pct": raw}
    return {
        "available": True,
        "raw_vwc_pct": raw,
        "corrected_vwc_pct": round(corrected, 3),
        "uncertainty_vwc_pct": float(payload["rmse_vwc_pct"]),
        "calibration_id": record.get("calibration_id"),
        "calibration_valid_from": str(payload["valid_from"]),
    }


def depletion_from_vwc(corrected_vwc_pct, *, field_capacity, wilting_point, taw_mm, rmse_vwc_pct):
    """Root-zone depletion implied by a corrected reading: Dr = TAW * (FC - theta) / (FC - WP).

    ``field_capacity`` and ``wilting_point`` are volumetric fractions (the canonical root-zone
    profile's weighted values). The point reading is taken as representative of the root zone,
    which is stated in the notes. Its uncertainty is the calibration RMSE carried through.
    """
    fc, wp, taw = _num(field_capacity), _num(wilting_point), _num(taw_mm)
    theta, rmse = _num(corrected_vwc_pct), _num(rmse_vwc_pct)
    if None in (fc, wp, taw, theta, rmse) or not 0 <= wp < fc <= 1 or taw <= 0:
        return {"available": False, "reason": "root_zone_hydraulics_unknown"}
    if not 0 <= theta <= 100 or rmse < 0:
        return {"available": False, "reason": "calibrated_reading_invalid"}
    span = fc - wp
    raw_dr = taw * (fc - theta / 100.0) / span
    sigma = taw * (rmse / 100.0) / span
    if not (math.isfinite(raw_dr) and math.isfinite(sigma)):
        # An endless uncertainty would agree with every balance and never be read back.
        return {"available": False, "reason": "calibrated_depletion_nonfinite"}
    notes = ["sensor_point_taken_as_root_zone_mean"]
    if raw_dr < 0:
        notes.append("reading_above_field_capacity")
    if raw_dr > taw:
        notes.append("reading_below_wilting_point")
    return {
        "available": True,
        "depletion_mm": depth_within(raw_dr, taw),
        "uncertainty_mm": round(sigma, 2),
        "notes": notes,
    }


#: Below this many mm the two estimates are taken to agree whatever the sensor's sigma.
DRIFT_FLOOR_MM = 5.0


def balance_disagreement(chain_mm, sensor_mm, sensor_uncertainty_mm, *, taw_mm) -> dict:
    """SM-08: does the carried balance disagree with the calibrated sensor beyond 2 sigma?

    A disagreement flags the probe (drift, salt, contact, displacement) or the balance (missed
    irrigation, rain) for a field check. It never changes the calibration: that needs new
    reference samples and a specialist's approval.

    Both figures lie between 0 and ``taw_mm``. A limit that wide would call every pair of them
    equal, so the probe is too coarse to say anything of the balance: nothing was compared.
    """
    chain, sensor, sigma = _num(chain_mm), _num(sensor_mm), _num(sensor_uncertainty_mm)
    taw = _num(taw_mm)
    if None in (chain, sensor, sigma, taw) or min(chain, sensor, sigma) < 0:
        return {"compared": False}
    limit = max(2.0 * sigma, DRIFT_FLOOR_MM)
    if not limit < taw:
        return {"compared": False}
    gap, limit = round(chain - sensor, 2), round(limit, 2)
    return {"compared": True, "gap_mm": gap, "limit_mm": limit, "disagrees": abs(gap) > limit}


def irrigation_response(applied_mm, disagreement: dict) -> dict:
    """SM-07: after an irrigated day, did the calibrated probe see the water the balance booked?

    ``disagreement`` is :func:`balance_disagreement` of the balance's end-of-day depletion (which
    already subtracts the applied water) against the probe's reading the next morning. Within the
    limit the soil responded as expected. A probe drier than the balance by more than the limit
    means less water reached the root zone than was booked (runoff, a leak, a blocked emitter, deep
    percolation, or the probe); wetter means more than booked. Each is a named finding for a field
    check, not a correction of the balance or of the calibration.
    """
    applied = _num(applied_mm)
    if applied is None or applied <= 0 or not disagreement.get("compared"):
        return {"checked": False}
    gap = disagreement["gap_mm"]  # balance minus probe: negative = probe drier than booked
    if abs(gap) <= disagreement["limit_mm"]:
        verdict = "irrigation_response_as_expected"
    elif gap < 0:
        verdict = "irrigation_response_less_than_booked"
    else:
        verdict = "irrigation_response_more_than_booked"
    return {"checked": True, "applied_mm": applied, "gap_mm": gap, "verdict": verdict}


def calibrated_prior_depletion(
    reading: dict | None, records: list[dict], zone: dict
) -> tuple[float | None, dict]:
    """The prior day's depletion from a calibrated reading, or (None, why not).

    The water balance keeps its own chain whenever this returns None: a missing, unapproved,
    expired or out-of-scope calibration, a reading out of range, or a texture-fallback zone
    without measured field capacity and wilting point.
    """
    if reading is None:
        return None, {"used": False, "reason": "no_sensor_reading"}
    record, why = select_calibration(reading, records)
    if record is None:
        return None, {"used": False, "reason": why}
    corrected = apply_calibration(reading.get("value"), record)
    if not corrected["available"]:
        return None, {"used": False, "reason": corrected["reason"]}
    dr = depletion_from_vwc(
        corrected["corrected_vwc_pct"],
        field_capacity=zone.get("field_capacity"),
        wilting_point=zone.get("wilting_point"),
        taw_mm=zone.get("taw_mm"),
        rmse_vwc_pct=corrected["uncertainty_vwc_pct"],
    )
    if not dr["available"]:
        return None, {"used": False, "reason": dr["reason"]}
    # A probe reaching below the roots measures soil the crop does not draw from: wetter as a rule,
    # so the field would look less depleted than it is.
    root_depth = _num(zone.get("root_depth_m"))
    if root_depth is None or root_depth <= 0:
        return None, {"used": False, "reason": "root_zone_depth_unknown"}
    if _depth_interval(reading)[1] / 100.0 > root_depth:
        return None, {"used": False, "reason": "reading_outside_root_zone"}
    return dr["depletion_mm"], {
        "used": True,
        "reason": why,
        "observation_id": reading.get("observation_id"),
        **corrected,
        "depletion_mm": dr["depletion_mm"],
        "uncertainty_mm": dr["uncertainty_mm"],
        "notes": dr["notes"],
    }


# ─── I/O for the water-balance worker (the only impure part) ────────────────────────────────

#: The probe's own unit: the gateway sends a two-point dry/wet index stored as a bare ``%``
#: (``soil-service/routers/readings.py``), and a calibration is fitted on that index. A reading in
#: any other unit (``m3/m3``, ``vwc_pct``, ``available_pct``) is another quantity: 0.25 m3/m3 read
#: as index 0.25 would be near-total depletion. It does not anchor.
PROBE_INDEX_UNIT = "%"

#: Quality that may anchor the balance (``shared/contracts/soil/moisture_policy.py``): a rejected
#: reading is excluded, and so is a suspect one; ``uncalibrated`` is what a calibration exists to
#: correct, ``accepted`` is accepted. A superseded observation (v159) is excluded.
ANCHOR_QUALITY_STATUSES = ("accepted", "uncalibrated")

#: A calibration is for a source and a depth, not for one of its channels: when two of them read
#: different values there at one instant, nothing says which one it was fitted on.
_OTHER_CHANNEL_SQL = (
    "EXISTS (SELECT 1 FROM soil_observations c WHERE c.tenant_id = o.tenant_id"
    " AND c.field_id = o.field_id AND c.property = o.property AND c.source_type = o.source_type"
    " AND c.source_id = o.source_id AND c.observed_at = o.observed_at AND c.unit = o.unit"
    " AND c.depth_from_cm IS NOT DISTINCT FROM o.depth_from_cm"
    " AND c.depth_to_cm IS NOT DISTINCT FROM o.depth_to_cm"
    " AND c.quality_status = ANY($7::text[]) AND c.value_json <> o.value_json"
    " AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions s"
    " WHERE s.tenant_id = c.tenant_id AND s.superseded_observation_id = c.observation_id)"
)
#: Unless the farm accepts that much between two sensors (ADR-0064; NULL: it did not say).
_FURTHER_APART_SQL = (
    " AND NOT COALESCE(CASE WHEN jsonb_typeof(c.value_json) = 'number'"
    " AND jsonb_typeof(o.value_json) = 'number'"
    " THEN abs((c.value_json #>> '{}')::numeric - (o.value_json #>> '{}')::numeric)"
    " <= $9::numeric END, FALSE)"
)

#: The newest sensor reading of the local day before the ledger date that may anchor. When none
#: may, the newest refused one with its reason (``refusal``), so the day can say why. ``$5`` is
#: the end of that day's last irrigation (NULL when it had none); ``$8`` asks about that one
#: observation only: another of the same instant does not answer for it. A reading dated after
#: the server received it has a wrong clock: its time cannot be placed against the water.
SENSOR_READING_SQL = (
    "SELECT * FROM (SELECT o.observation_id, o.source_id, o.unit, o.depth_from_cm,"
    " o.depth_to_cm, o.observed_at, o.quality_status,"
    " CASE WHEN jsonb_typeof(o.value_json) = 'number'"
    " THEN (o.value_json #>> '{}')::numeric END AS value,"
    " CASE WHEN o.observed_at > o.received_at THEN 'reading_dated_after_its_receipt'"
    " WHEN NOT (o.quality_status = ANY($7::text[])) THEN 'reading_quality_not_eligible'"
    " WHEN o.unit IS DISTINCT FROM $6 THEN 'reading_not_in_probe_unit'"
    " WHEN jsonb_typeof(o.value_json) IS DISTINCT FROM 'number' THEN 'reading_not_a_number'"
    " WHEN EXISTS (SELECT 1 FROM soil_observation_supersessions s"
    " WHERE s.tenant_id = o.tenant_id AND s.superseded_observation_id = o.observation_id)"
    " THEN 'reading_superseded'"
    f" WHEN {_OTHER_CHANNEL_SQL}{_FURTHER_APART_SQL}) THEN 'reading_channels_disagree'"
    " WHEN o.observed_at <= $5::timestamptz THEN 'reading_not_after_irrigation_stop'"
    f" END AS refusal, {_OTHER_CHANNEL_SQL}) AS another_differs"
    " FROM soil_observations o"
    " WHERE o.tenant_id = $1::uuid AND o.field_id = $2 AND o.property = 'soil_moisture'"
    " AND o.source_type = 'sensor'"
    " AND o.observed_at >= (($3::date - 1)::timestamp AT TIME ZONE $4)"
    " AND o.observed_at < ($3::date::timestamp AT TIME ZONE $4)"
    " AND ($8::text IS NULL OR o.observation_id = $8::text)) q"
    # Of two channels that the farm accepts as one, the lower: the more limiting, and not a matter
    # of ids. (Without that setting those of a named source only stand here with one value, and the
    # id decides; one without a name is refused further on.) The raw indexes of two sources, each
    # with a calibration of its own, do not compare.
    " ORDER BY (q.refusal IS NOT NULL), q.observed_at DESC,"
    " max(q.observation_id) OVER (PARTITION BY q.refusal IS NULL, q.observed_at, q.source_id,"
    " q.depth_from_cm, q.depth_to_cm) DESC,"
    " CASE WHEN q.refusal IS NULL THEN q.value END, q.observation_id DESC LIMIT 1"
)

#: Yesterday's valve runs: how many have no stop time, the last stop, the volume they recorded. A
#: run that started yesterday, or that was still running into it, counts. A run with no stop time
#: that started before the end of yesterday counts however long ago it started: its water may
#: still have been going in when the probe read, so its end is unknown (an orphan run that was
#: never closed blocks the anchor until its valve is known to have closed; it is named, not
#: guessed: ``run_closed_sql``).
YESTERDAY_IRRIGATION_SQL = (
    "SELECT COUNT(*) FILTER (WHERE stopped_at IS NULL) AS open_runs,"
    " MAX(stopped_at) AS last_stop,"
    " 'valve_run:' || (ARRAY_AGG(id ORDER BY started_at DESC, id)"
    " FILTER (WHERE stopped_at IS NULL))[1] AS open_run,"
    " 'valve_run:' || (ARRAY_AGG(id ORDER BY stopped_at DESC, id)"
    " FILTER (WHERE stopped_at IS NOT NULL))[1] AS last_run,"
    # Dated by local start, as the worker books them. It books completed runs only: the volume
    # of any other run is water the ledger lacks, and the amounts then do not match.
    " COALESCE(SUM(volume_mm) FILTER ("
    "WHERE (started_at AT TIME ZONE $4)::date = $3::date - 1), 0) AS runs_mm,"
    " COUNT(*) FILTER (WHERE volume_mm IS NULL"
    " AND (started_at AT TIME ZONE $4)::date = $3::date - 1) AS no_volume_runs,"
    # A run that started on an earlier day is that day's: the worker books it only while its
    # start day is today and it is already completed, so one that crosses midnight is normally
    # in no row. It is known to be booked when the worker's own figure of its day ($5, reported
    # by nobody) covers all of that day's runs; a reported figure is not made of them.
    " COUNT(*) FILTER (WHERE (started_at AT TIME ZONE $4)::date < $3::date - 1"
    " AND NOT EXISTS (SELECT 1 FROM water_ledger w"
    " WHERE w.tenant_id = r.tenant_id AND w.field_id = r.field_id"
    " AND w.ledger_date = (r.started_at AT TIME ZONE $4)::date AND r.volume_mm IS NOT NULL"
    " AND w.created_by = $5 AND w.irrigation_reported_by IS NULL"
    " AND w.irrigation_mm + 1e-6 >= (SELECT SUM(x.volume_mm) FROM irrigation_runs x"
    " WHERE x.tenant_id = r.tenant_id AND x.field_id = r.field_id"
    " AND (x.started_at AT TIME ZONE $4)::date = w.ledger_date)))"
    " AS unbooked_earlier_runs"
    " FROM (SELECT i.id, i.tenant_id, i.field_id, i.started_at, i.volume_mm,"
    f" COALESCE(i.stopped_at, {run_closed_sql('i')}) AS stopped_at FROM irrigation_runs i"
    " WHERE i.tenant_id = $1::uuid AND i.field_id = $2) r"
    " WHERE started_at < ($3::date::timestamp AT TIME ZONE $4)"
    " AND (stopped_at IS NULL OR stopped_at >= (($3::date - 1)::timestamp AT TIME ZONE $4))"
)

#: Yesterday's MEASURED runs, one row each: the automatic as-applied runs (v178/v184) and the
#: manual executions (v187/v188). A run is here when its reconciliation is dated yesterday, or
#: when its water may have been going in yesterday (the overlap rule above).
#:
#: * ``stopped_at``: the last terminal receipt. A start receipt at or after it, or no terminal
#:   receipt, is an open run (NULL). A plan with no receipt at all is held to its planned end:
#:   nothing shows it ran, nothing shows it did not.
#: * ``booked``: a ``reconciled`` row on a verified truth. ``persisted`` is verified water that
#:   did not enter the ledger; no row is a provisional run.
#: * ``booked_mm``: what that run added to yesterday's figure (the infiltrated depth), read from
#:   its reconciliation. NULL when the reconciliation does not say.
#: * ``reporter``: the exact ``irrigation_reported_by`` the booking wrote, by its digest.
#: * ``run``: the run, named for the day's notes.
#: * ``corrected``: evidence the booked truth did not read (a receipt or an observation missing
#:   from its snapshot), or a later truth of the same run. The booked water is then disputed.
#:
#: Only columns this schema already has are read, so a later profile or producer changes nothing.
YESTERDAY_MEASURED_RUNS_SQL = """
WITH day AS (
    SELECT $3::date - 1 AS d, (($3::date - 1)::timestamp AT TIME ZONE $4) AS starts,
           ($3::date::timestamp AT TIME ZONE $4) AS ends
), automatic AS (
    SELECT 'as_applied_run:' || r.id AS run,
           'as_applied:' || w.as_applied_digest AS reporter, w.ledger_date, w.payload,
           COALESCE(w.status = 'reconciled' AND t.status = 'verified', FALSE) AS booked,
           COALESCE(c.opened, c.closed, r.planned_start_at, r.created_at) AS started_at,
           CASE WHEN c.opened IS NULL AND c.closed IS NULL THEN r.planned_end_at
                WHEN c.opened IS NULL OR c.closed > c.reopened THEN c.closed END AS stopped_at,
           EXISTS (SELECT 1 FROM canonical_as_applied_irrigation_truths x
                    WHERE x.tenant_id = r.tenant_id AND x.run_id = r.id
                      AND x.created_at > t.created_at)
           OR EXISTS (SELECT 1 FROM as_applied_irrigation_receipts x
                       WHERE x.tenant_id = r.tenant_id AND x.run_id = r.id
                         AND NOT COALESCE((t.snapshot -> 'source_receipt_digests')
                                          ? x.receipt_digest::text, FALSE))
           OR EXISTS (SELECT 1 FROM as_applied_irrigation_observations x
                       WHERE x.tenant_id = r.tenant_id AND x.run_id = r.id
                         AND NOT COALESCE((t.snapshot -> 'source_observation_digests')
                                          ? x.observation_digest::text, FALSE)) AS corrected
      FROM as_applied_irrigation_runs r
      LEFT JOIN irrigation_water_ledger_reconciliations w
             ON w.tenant_id = r.tenant_id AND w.run_id = r.id
      LEFT JOIN canonical_as_applied_irrigation_truths t
             ON t.tenant_id = r.tenant_id AND t.run_id = r.id
            AND t.as_applied_digest = w.as_applied_digest
     CROSS JOIN LATERAL (
           SELECT MIN(x.observed_at) FILTER (WHERE x.state IN ('accepted', 'running')) AS opened,
                  MAX(x.observed_at) FILTER (WHERE x.state IN ('accepted', 'running')) AS reopened,
                  MAX(x.observed_at) FILTER (WHERE x.state NOT IN ('accepted', 'running'))
                      AS closed
             FROM as_applied_irrigation_receipts x
            WHERE x.tenant_id = r.tenant_id AND x.run_id = r.id) c
     WHERE r.tenant_id = $1::uuid AND r.field_id = $2
), manual AS (
    SELECT 'manual_execution:' || e.execution_id AS run,
           'manual_as_applied:' || m.ledger_event_digest AS reporter, m.ledger_date, m.payload,
           m.execution_id IS NOT NULL AS booked, e.started_at, e.stopped_at, FALSE AS corrected
      FROM irrigation_manual_executions e
      LEFT JOIN irrigation_manual_ledger_reconciliations m
             ON m.tenant_id = e.tenant_id AND m.execution_id = e.execution_id
     WHERE e.tenant_id = $1::uuid AND e.field_id = $2
)
SELECT u.run, u.reporter, u.booked, u.corrected, u.stopped_at,
       CASE WHEN u.ledger_date IS DISTINCT FROM day.d THEN 0
            WHEN jsonb_typeof(u.payload -> 'infiltrated_depth_mm') = 'number'
            THEN (u.payload ->> 'infiltrated_depth_mm')::float8 END AS booked_mm
  FROM (SELECT * FROM automatic UNION ALL SELECT * FROM manual) u CROSS JOIN day
 WHERE u.ledger_date = day.d
    OR (u.started_at < day.ends AND (u.stopped_at IS NULL OR u.stopped_at >= day.starts))
"""

#: What verified irrigations booked on one day of the field (mm into the soil): the automatic runs and
#: the manual executions. ``0`` when there are none.
BOOKED_WATER_OF_DAY_SQL = """
SELECT COALESCE(sum((b.payload ->> 'infiltrated_depth_mm')::float8), 0)
  FROM (SELECT w.payload FROM irrigation_water_ledger_reconciliations w
         WHERE w.tenant_id = $1::uuid AND w.field_id = $2 AND w.ledger_date = $3::date
           AND w.status = 'reconciled'
        UNION ALL
        SELECT m.payload FROM irrigation_manual_ledger_reconciliations m
         WHERE m.tenant_id = $1::uuid AND m.field_id = $2 AND m.ledger_date = $3::date) b
 WHERE jsonb_typeof(b.payload -> 'infiltrated_depth_mm') = 'number'
"""

#: Yesterday's ledger row: the water it booked, who owns it, who reported it and where the figure
#: came from, its rain.
YESTERDAY_BOOKED_WATER_SQL = (
    "SELECT irrigation_mm, irrigation_reported_by, irrigation_source, created_by, rain_mm,"
    " decision"
    " FROM water_ledger"
    " WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date = $3::date - 1"
)

#: A completed irrigation in the farm operations ledger (v100) yesterday. It is dated by day
#: only, so its water has no time of day, whether or not its volume is known and whether or not
#: it reached ``water_ledger``. A record of a measured zero is no water.
YESTERDAY_FARM_IRRIGATION_SQL = (
    "SELECT 'farm_operation:' || o.operation_id FROM farm_operation_ledger o"
    " LEFT JOIN farm_water_records w"
    " ON w.operation_id = o.operation_id AND w.tenant_id = o.tenant_id"
    " WHERE o.tenant_id = $1::uuid AND COALESCE(w.field_id, o.field_id) = $2"
    " AND COALESCE(w.record_date, o.operation_date) = $3::date - 1 AND o.status = 'completed'"
    " AND (w.water_record_id IS NOT NULL OR o.operation_type = 'irrigation')"
    " AND w.water_volume_m3 IS DISTINCT FROM 0"
    " ORDER BY o.operation_id LIMIT 1"
)

#: Two sums of the same stored depths, added in another order, differ by rounding only (mm).
BOOKED_WATER_TOLERANCE_MM = 1e-6

#: Approved sensor calibrations stored by the soil service for this field (v165).
SENSOR_CALIBRATIONS_SQL = (
    "SELECT calibration_id, product_type, status, payload FROM soil_regional_calibrations"
    " WHERE tenant_id = $1 AND field_id = $2 AND product_type = $3"
    " ORDER BY created_at, calibration_id"
)


@dataclass(frozen=True)
class AnchorWindow:
    """What yesterday's water leaves to the probe: readings after ``not_before``, or none."""

    not_before: datetime | None = None
    why_not: str | None = None  # no reading of the day may anchor, for this reason
    run: str | None = None  # the run behind the reason, or the one that stopped last
    unbooked: bool = False  # yesterday's balance lacks some of its water, or may
    unread: bool = False  # some of yesterday's evidence could not be read

    @property
    def refusal(self) -> str:
        return _reason(self.why_not, self.run) if self.why_not else ""


#: The counts of a day without valve runs.
_NO_VALVE_RUNS = {
    "open_runs": 0,
    "last_stop": None,
    "open_run": None,
    "last_run": None,
    "runs_mm": 0.0,
    "no_volume_runs": 0,
    "unbooked_earlier_runs": 0,
}


def anchor_not_before(*, water, valve_runs, measured_runs, farm_irrigation=None) -> AnchorWindow:
    """F2: the reading that anchors must come after yesterday's last water went in.

    The anchor replaces yesterday's end-of-day depletion, which already subtracted the water
    booked for yesterday. A reading taken before that water went in would erase it. So the
    reading must follow the last stop, and that stop is known only when the runs account for
    ALL the booked water:

    * a run with no stop time (still open, or never closed) ⇒ the end is unknown: no anchor;
    * a measured run whose water is not in the ledger yet (provisional, unverified, not booked),
      or whose booked truth was followed by other evidence ⇒ no anchor;
    * an irrigation in the farm operations ledger ⇒ it has a day and no time: no anchor;
    * booked water on a row a person wrote, under a reporter that is not the booking of one of
      these runs, or of another amount than these runs booked ⇒ some of it has an unknown time
      of day: no anchor. The reporter is matched to a stored booking by its digest, and the
      amount to the sum over every run, never to the reporter's prefix or to the last run;
    * any effective rain ⇒ its hour is unknown: no anchor (:func:`rain_refusal`);
    * otherwise only a reading after the last stop (any reading of the day when there was no run).

    ``valve_runs`` or ``measured_runs`` is ``None`` when that table could not be read. Its runs are
    then unknown, not absent: booked water the other runs do not explain may be theirs, so only
    what no further run could change still refuses.
    """
    all_read = valve_runs is not None and measured_runs is not None
    bookings = None if measured_runs is None else {None, *(r["reporter"] for r in measured_runs)}
    valve_runs = _NO_VALVE_RUNS if valve_runs is None else valve_runs
    measured_runs = measured_runs or ()

    # Known whatever the verdict below: water no figure holds.
    lacking = valve_runs["no_volume_runs"] > 0 or valve_runs["unbooked_earlier_runs"] > 0

    def first(test):
        return next((run["run"] for run in measured_runs if test(run)), None)

    if valve_runs["open_runs"]:
        return AnchorWindow(None, "irrigation_end_unknown", valve_runs["open_run"], True)
    if run := first(lambda r: r["stopped_at"] is None):
        return AnchorWindow(None, "irrigation_end_unknown", run, True)
    if run := first(lambda r: not r["booked"]):
        return AnchorWindow(None, "irrigation_not_booked", run, True)
    if run := first(lambda r: r["corrected"]):
        return AnchorWindow(None, "irrigation_corrected_after_booking", run, True)
    if farm_irrigation:
        # The farm ledger's own figure is the sum of that day's records, all with a volume.
        projected = water is not None and water["irrigation_source"] == "farm_ledger"
        return AnchorWindow(
            None, "irrigation_time_unknown", farm_irrigation, lacking or not projected
        )
    if run := first(lambda r: r["booked_mm"] is None):
        return AnchorWindow(None, "irrigation_time_unknown", run, True)
    booked = float(water["irrigation_mm"] or 0.0) if water else 0.0
    explained = float(valve_runs["runs_mm"]) + sum(run["booked_mm"] for run in measured_runs)
    off = abs(booked - explained) if all_read else explained - booked
    if not off <= BOOKED_WATER_TOLERANCE_MM:  # a NaN figure is refused too
        return AnchorWindow(
            None, "irrigation_time_unknown", None, lacking or not booked > explained
        )
    if booked > 0 and (
        water["created_by"] != AUTO_CREATED_BY
        or not (bookings is None or water["irrigation_reported_by"] in bookings)
    ):
        return AnchorWindow(None, "irrigation_time_unknown", None, lacking)
    if why := rain_refusal(water):
        return AnchorWindow(None, why, None, lacking)
    stops = [(run["stopped_at"], run["run"]) for run in measured_runs]
    if valve_runs["last_stop"] is not None:
        stops.append((valve_runs["last_stop"], valve_runs["last_run"]))
    stop, run = max(stops, key=lambda s: s[0], default=(None, None))
    return AnchorWindow(stop, None, run, lacking)


#: What a failed read returns: not "there is none".
_UNREAD = object()


async def _read(conn, method: str, *query):
    return await getattr(conn, method)(*query)


async def _read_or(conn, method: str, *query):
    """``_UNREAD`` when the read fails, in a savepoint of its own so the next read can run."""
    try:
        async with conn.transaction():
            return await _read(conn, method, *query)
    except Exception as exc:  # noqa: BLE001 — one unreadable table does not hide the others
        _log.warning("calibrated sensor evidence not read: %s", type(exc).__name__)
        return _UNREAD


async def _anchor_window(conn, day, read=_read) -> tuple[AnchorWindow, object]:
    water = await conn.fetchrow(YESTERDAY_BOOKED_WATER_SQL, *day[:3])
    evidence = {
        "valve_runs": await read(conn, "fetchrow", YESTERDAY_IRRIGATION_SQL, *day, AUTO_CREATED_BY),
        "measured_runs": await read(conn, "fetch", YESTERDAY_MEASURED_RUNS_SQL, *day),
        "farm_irrigation": await read(conn, "fetchval", YESTERDAY_FARM_IRRIGATION_SQL, *day[:3]),
    }
    known = {name: found for name, found in evidence.items() if found is not _UNREAD}
    window = anchor_not_before(water=water, **{**dict.fromkeys(evidence), **known})
    return replace(window, unread=len(known) < len(evidence)), water


async def accepted_sensor_difference(
    conn, tenant_id, field_id
) -> tuple[float | None, Exception | None]:
    """How far apart two sensors of one depth may read, as the farm set it (ADR-0064), and what
    kept it from being read. Unset is ``(None, None)``: any difference is a disagreement."""
    try:
        found = await read_settings(conn, tenant_id, field_id, [SENSOR_DIFFERENCE])
    except Exception as exc:  # noqa: BLE001 — ``_sensor_reading`` decides what that stops
        _log.warning("accepted sensor difference not read: %s", type(exc).__name__)
        return None, exc
    return found.get(SENSOR_DIFFERENCE), None


async def _sensor_reading(
    conn, day, window: AnchorWindow, start: MeasuredStart | None = None, read=_read, unread=None
):
    """The reading that anchors, or ``(None, why)`` naming what kept the newest one out.

    With ``start``, of its own reading only. It holds under the difference it was made with, also
    when the farm sets a smaller one later or none. A setting that could not be read is no evidence
    either way: where it could change the answer the reading counts as not read.
    """

    async def ask(difference):
        return await read(
            conn,
            "fetchrow",
            SENSOR_READING_SQL,
            *day,
            window.not_before,
            PROBE_INDEX_UNIT,
            list(ANCHOR_QUALITY_STATUSES),
            start.observation_id if start else None,
            None if difference is None else Decimal(str(difference)),
        )

    accepted, failed = await accepted_sensor_difference(conn, *day[:2])
    if start is not None and start.accepted_difference is not None:
        accepted = max(accepted or 0.0, start.accepted_difference)
    reading = await ask(accepted)
    if failed is not None and reading is not None and reading is not _UNREAD:
        widest = await ask(AGRONOMIC_SETTINGS[SENSOR_DIFFERENCE].maximum)
        same = ("observation_id", "refusal")
        if widest is _UNREAD or [widest[k] for k in same] != [reading[k] for k in same]:
            if start is None:
                raise failed
            reading = _UNREAD
    if reading is _UNREAD:
        reading = unread
    if reading is None:
        return None, "no_sensor_reading"
    if reading["refusal"] is None:
        apart = float(accepted) if accepted is not None and reading["another_differs"] else None
        return {**dict(reading), "accepted_difference": apart}, None
    after_run = window.run if reading["refusal"] == "reading_not_after_irrigation_stop" else None
    return None, _reason("no_sensor_reading", reading["refusal"], after_run)


def _not_used(refusal: str, *, stated: bool = True, gone: Sequence[str] = ()) -> tuple[None, dict]:
    """No calibrated start; ``day_notes`` is what the day's row says about it, after ``gone``."""
    return None, {
        "used": False,
        "reason": refusal.partition(":")[0],
        "refusal": refusal,
        "day_notes": [*gone, *([_reason(CALIBRATED_NOT_USED_NOTE, refusal)] if stated else [])],
    }


def _calibration_gone(start: MeasuredStart, reading: dict | None, records: list) -> str | None:
    """Why the calibration behind ``start`` no longer serves it, or ``None``.

    It is asked of the calibration alone when the reading is not stored or was not read.
    """
    if start.calibration_id:
        records = [r for r in records if r["calibration_id"] == start.calibration_id]
    if reading is not None and "source_id" in reading:
        record, refused = select_calibration(_numbers(reading), records)
        return None if record else refused
    if not start.calibration_id:
        return None
    return calibration_problem(records[0]) if records else "no_calibration"


async def _start_refusal(conn, day, start: MeasuredStart, read=_read) -> Withdrawal:
    """Does the evidence stored now still let ``start`` begin the day?

    Refused now (superseded, a later stop, its calibration not approved any more) is withdrawn.
    Another calibration that covers the reading does not answer for the one the start was made
    with: it gives another start. A start that does not name its calibration asks for any.
    A reading no longer stored at all is not evidence against it. One that cannot be read is still
    compared with the last stop.
    A reason found holds whatever was not read; without one, ``unread`` says none can be ruled out.
    """
    window, _water = await _anchor_window(conn, day, read)
    why, not_read = window.refusal, window.unread
    if not why:
        late = window.not_before is not None and start.observed_at <= window.not_before
        unread = {"refusal": "reading_not_after_irrigation_stop" if late else None, "unread": True}
        reading, refused = await _sensor_reading(conn, day, window, start, read, unread)
        why = refused if refused != "no_sensor_reading" else None
        not_read = not_read or (reading or {}).get("unread", False)
        if not why:
            rows = await read(conn, "fetch", SENSOR_CALIBRATIONS_SQL, *day[:2], PRODUCT_TYPE)
            if rows is _UNREAD:
                not_read = True
            else:
                records = _calibrations(rows)
                why = _calibration_gone(start, reading, records)
                if not why:
                    revision_why, revision_unread = _revision_refusal(start, reading, records)
                    why = revision_why
                    not_read = not_read or revision_unread
    return Withdrawal(why, window.unbooked, not_read)


TODAYS_NOTES_SQL = (
    "SELECT decision FROM water_ledger"
    " WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date = $3"
)


def _gone(row, why: str | None = None) -> list[str]:
    """What today's row keeps saying of a start it had: withdrawn now (``why``), or earlier."""
    if row is None:
        return []
    if why and (start := measured_start(row)) is not None:
        return [_reason(CALIBRATED_WITHDRAWN_NOTE, start.depletion_mm, why)]
    notes = ledger_notes_from_decision(row["decision"]) or []
    return [n for n in notes if n.partition(":")[0] == CALIBRATED_WITHDRAWN_NOTE]


async def calibrated_sensor_prior(conn, *, tenant_id, field_id, ledger_date, ledger_tz, zone):
    """Yesterday's end-of-day depletion from a calibrated reading, or ``None`` and why.

    Every read runs inside a savepoint: a missing table or a failed read gives "no anchor", and
    the caller's transaction, with the day's balance row, goes on. The start is then the one an
    earlier pass of the day measured, or the chain's.
    """
    day = (tenant_id, field_id, ledger_date, ledger_tz)
    try:
        async with conn.transaction():
            return await _calibrated_sensor_prior(conn, day, zone)
    except Exception as exc:  # noqa: BLE001 — an optional input must not cost the day its row
        _log.warning("calibrated sensor read failed for %s: %s", field_id, type(exc).__name__)
        failure = _reason("sensor_read_failed", type(exc).__name__)
        return await _start_kept(conn, day, failure)


async def _start_kept(conn, day, failure: str) -> tuple[float | None, dict]:
    """The start today's stored row already has, unless what can be read still refuses it.

    A failed read is no evidence against the start. The other reads are: this pass may have just
    stored rain or water for the day before. They are asked again one by one; the start is kept
    as not checked, or withdrawn with the reason the evidence gives. A start withdrawn here is not
    measured again once the day is over, so only a reason that was read withdraws it.
    """
    row = start = why = water = None
    try:
        async with conn.transaction():
            row = await conn.fetchrow(TODAYS_NOTES_SQL, *day[:3])
            start = measured_start(row) if row is not None else None
            if start is not None:
                water = await conn.fetchrow(YESTERDAY_BOOKED_WATER_SQL, *day[:3])
                why = (await _start_refusal(conn, day, start, _read_or)).why
    except Exception as exc:  # noqa: BLE001 — as above: an optional input
        _log.warning("today's row not checked for %s: %s", day[1], type(exc).__name__)
    if start is None:
        return _not_used(failure, gone=_gone(row))
    if why:
        return _not_used(failure, gone=_gone(row, why))
    notes = [*start.evidence_notes(), _reason(CALIBRATED_NOT_CHECKED_NOTE, failure)]
    if _rain_unknown(water):
        notes.append(CALIBRATED_RAIN_UNKNOWN_NOTE)
    return start.depletion_mm, {
        "used": True,
        "reason": "stored_start_kept",
        "observation_id": start.observation_id,
        "uncertainty_mm": start.uncertainty_mm,
        "day_notes": notes,
    }


def _calibrations(rows) -> list[dict]:
    return [
        {
            **dict(r),
            "payload": json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"],
        }
        for r in rows
    ]


def _numbers(reading: dict) -> dict:
    """The stored reading with its numeric columns as floats."""
    return reading | {
        key: float(reading[key]) if reading[key] is not None else None
        for key in ("value", "depth_from_cm", "depth_to_cm")
    }


def _revision(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


def _calibration_revision(record: dict) -> str:
    return _revision(
        {key: record[key] for key in ("calibration_id", "product_type", "status", "payload")}
    )


def _observation_revision(reading: dict) -> str:
    at = _when(reading["observed_at"])
    values = {
        key: reading[key]
        for key in (
            "observation_id",
            "source_id",
            "unit",
            "quality_status",
            "value",
            "depth_from_cm",
            "depth_to_cm",
        )
    }
    return _revision({**values, "observed_at": at.astimezone(UTC).isoformat()})


def _revision_refusal(start, reading, records) -> tuple[str | None, bool]:
    """Never infer historical revision identity from a current row alone."""
    if not start.calibration_revision or not start.observation_revision:
        return None, True
    record = next((r for r in records if r["calibration_id"] == start.calibration_id), None)
    if record is None:
        return "calibration_revision_missing", False
    if _calibration_revision(record) != start.calibration_revision:
        return "calibration_revision_changed", False
    if not reading or reading.get("unread"):
        return None, True
    if _observation_revision(_numbers(reading)) != start.observation_revision:
        return "observation_revision_changed", False
    return None, False


async def _calibrated_sensor_prior(conn, day, zone):
    rows = await conn.fetch(SENSOR_CALIBRATIONS_SQL, *day[:2], PRODUCT_TYPE)
    if not rows:
        # A field without a sensor calibration never anchors; its rows say nothing about it. One
        # whose calibration was deleted today says so for as long as today is recomputed.
        row = await conn.fetchrow(TODAYS_NOTES_SQL, *day[:3])
        return _not_used("no_calibration", stated=False, gone=_gone(row, "no_calibration"))
    window, water = await _anchor_window(conn, day)
    if window.why_not:
        return _not_used(window.refusal)
    reading, why_not = await _sensor_reading(conn, day, window)
    if reading is None:
        return _not_used(why_not)
    normalized = _numbers(reading)
    records = _calibrations(rows)
    prior, trace = calibrated_prior_depletion(normalized, records, zone)
    if prior is None:
        return _not_used(trace["reason"])
    record = next(r for r in records if r["calibration_id"] == trace["calibration_id"])
    start = MeasuredStart(
        prior,
        trace["uncertainty_mm"],
        reading["observed_at"],
        reading["observation_id"],
        trace["calibration_id"],
        _calibration_revision(record),
        _observation_revision(normalized),
        reading["accepted_difference"],
    )
    trace["day_notes"] = start.evidence_notes()
    if _rain_unknown(water):
        trace["day_notes"].append(CALIBRATED_RAIN_UNKNOWN_NOTE)
    return prior, trace


async def withdrawn_anchors(
    conn, *, tenant_id, field_id, ledger_tz, rows
) -> dict[date, Withdrawal]:
    """What the evidence says now of each stored day with a measured start: day ⇒ found.

    The day was anchored on the evidence of its own pass. A run booked, recorded or corrected
    later, a farm record, a correction of the reading: each may show that the reading does not
    follow the water of its day. Every pass asks the same question again of each anchored day in
    ``rows``, so no start outlives its evidence, whatever order that came in. When a read fails,
    the tables are asked one by one: a failed read withdraws nothing, and does not hide what the
    others say. The question is about the observation the day was anchored on: another reading of
    that instant, a correction included, does not answer for it.

    A day whose start already went is asked one thing more, until it says so: does the balance it
    fell back to lack water that arrived since? Two late events then leave the same row in
    either order.
    """
    out: dict[date, Withdrawal] = {}
    asked = [
        (row["ledger_date"], start)
        for row in rows
        if (start := measured_start(row))
        or (_gone(row) and _STALE_CHAIN_NOTE not in row["decision"].split(";"))
    ]
    for ledger_date, start in asked:
        # A failed owner read is not a successful historical check. Isolate each day
        # so a missing table or malformed revision cannot hide the later anchors.
        out[ledger_date] = Withdrawal(None, unread=True)
        day = (tenant_id, field_id, ledger_date, ledger_tz)
        for read in (_read, _read_or):
            try:
                async with conn.transaction():
                    if start is not None:
                        result = await _start_refusal(conn, day, start, read)
                    else:
                        window, _water = await _anchor_window(conn, day, read)
                        result = Withdrawal(None, window.unbooked, window.unread)
                out[ledger_date] = result
                break
            except Exception as exc:  # noqa: BLE001 — keep unread, not verified
                _log.warning(
                    "calibrated anchor not checked for %s on %s: %s",
                    field_id,
                    ledger_date,
                    type(exc).__name__,
                )
    return out


def booked_water_refusal(row, water_at: datetime | None, water_ref: str | None) -> str | None:
    """Why water booked late for the day before ``row`` ends its anchor, or ``None``.

    Water that ended before the reading is already in the measured start; water that ended at or
    after it, or at an unknown time, is not.
    """
    start = measured_start(row)
    if start is None:
        return None
    if water_at is None:
        return _reason("irrigation_time_unknown", water_ref)
    if water_at.tzinfo is None:
        water_at = water_at.replace(tzinfo=UTC)  # as ledger_date_for dates it
    return _reason("irrigation_after_reading", water_ref) if water_at >= start.observed_at else None


# Keep the entire last sample, including refusals. Selecting the latest observation per
# depth independently would silently stitch together a profile across irrigation events.
_ROOT_SAMPLE_SQL = """
WITH latest AS (
    SELECT observation_id, tenant_id, source_id, observed_at, received_at,
           quality_status, unit, depth_from_cm, depth_to_cm, calibration_id,
           provenance->>'channel_id' AS channel_id,
           provenance->>'observed_at_source' AS observed_at_source,
           (provenance->'depth_declared') = 'true'::jsonb AS depth_declared,
           provenance->>'telemetry_received_at' AS telemetry_received_at,
           CASE WHEN jsonb_typeof(value_json) = 'number'
                THEN (value_json #>> '{}')::numeric END AS value
    FROM soil_observations
    WHERE tenant_id = $1::uuid AND field_id = $2 AND zone_id IS NULL
      AND property = 'soil_moisture' AND source_type = 'sensor'
      AND depth_from_cm < $3::double precision
    ORDER BY observed_at DESC FETCH FIRST ROW WITH TIES
)
SELECT l.* FROM latest l
WHERE NOT EXISTS (
    SELECT 1 FROM soil_observation_supersessions s
    WHERE s.tenant_id = l.tenant_id AND s.superseded_observation_id = l.observation_id
)
ORDER BY l.depth_from_cm, l.observation_id
"""


async def measured_root_storage(conn, *, tenant_id, field_id, root_depth_cm, now):
    """Gross water in the current rooted column. Advisory evidence only.

    TAW is a capacity, and Dr includes bookings since a prior observation. Neither
    can be replaced by this instantaneous integral of calibrated volumetric content.
    """
    from shared.contracts.soil.moisture_policy import SOIL_MOISTURE_SENSOR_TTL_S

    def missing(reason):
        return {"available": False, "reason": reason, "storage_mm": None}

    rows = await conn.fetch(_ROOT_SAMPLE_SQL, tenant_id, field_id, root_depth_cm)
    if not rows:
        return missing("no_current_root_sample")
    observed = rows[0]["observed_at"]
    age = (now - observed).total_seconds()
    if not 0 <= age <= SOIL_MOISTURE_SENSOR_TTL_S:
        return missing("root_sample_outside_freshness_window")

    records = _calibrations(
        await conn.fetch(SENSOR_CALIBRATIONS_SQL, tenant_id, field_id, PRODUCT_TYPE)
    )
    covered = total = 0.0
    layers = []
    for row in rows:
        if row["source_id"] != rows[0]["source_id"] or row["observed_at"] != observed:
            return missing("mixed_root_sample")
        try:
            receipt = datetime.fromisoformat(row["telemetry_received_at"])
        except (TypeError, ValueError):
            return missing("missing_telemetry_receipt")
        if (
            row["depth_declared"] is not True
            or receipt.tzinfo is None
            or not observed <= receipt <= row["received_at"]
            or row["observed_at_source"] == "server_receipt"
            or row["unit"] != PROBE_INDEX_UNIT
            or row["quality_status"] not in ANCHOR_QUALITY_STATUSES
            or not observed <= row["received_at"] <= now
        ):
            return missing("untrusted_root_sample")
        reading = _numbers(dict(row))
        record, reason = select_calibration(reading, records)
        if record is None:
            return missing(reason)
        if row["calibration_id"] is not None and row["calibration_id"] != record["calibration_id"]:
            return missing("calibration_mismatch")
        corrected = apply_calibration(reading["value"], record)
        if not corrected["available"]:
            return missing(corrected["reason"])
        if not math.isclose(reading["depth_from_cm"], covered, abs_tol=1e-6):
            return missing("root_sample_gap_or_overlap")
        end = min(reading["depth_to_cm"], root_depth_cm)
        # 1 cm of soil × VWC percent × 10 mm/cm ÷ 100.
        water = (end - covered) * corrected["corrected_vwc_pct"] / 10
        layers.append(
            {
                "observation_id": reading["observation_id"],
                "channel_id": row["channel_id"],
                "observation_revision": _observation_revision(reading),
                "calibration_id": record["calibration_id"],
                "calibration_revision": _calibration_revision(record),
                "depth_from_cm": covered,
                "depth_to_cm": end,
                "vwc_pct": corrected["corrected_vwc_pct"],
                "rmse_vwc_pct": corrected["uncertainty_vwc_pct"],
                "storage_mm": round(water, 4),
            }
        )
        total += water
        covered = end
    if not math.isclose(covered, root_depth_cm, abs_tol=1e-6):
        return missing("root_sample_incomplete")
    return {
        "available": True,
        "operational_eligible": False,
        "observed_at": observed.isoformat(),
        "source_id": rows[0]["source_id"],
        "storage_mm": round(total, 4),
        "layers": layers,
    }
