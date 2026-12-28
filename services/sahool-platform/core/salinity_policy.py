"""core/salinity_policy.py — سياسة قرار تفعيل الملوحة تلقائيّاً (دالّة نقيّة).

تُكمل حلّ **H5** (`sahool-brain/gaps/registry.md`): الملوحة (`apply_salinity` في
`water_balance`) **مُطفأة افتراضيّاً**، لكنّها تُفعَّل **تلقائيّاً من جودة
البيانات** لا يدويّاً. القرار يُشتقّ من توفّر تحليل مخبريّ موثوق وحديث — لا من تبديل بشريّ.

المنطق (قرار المستخدم — مُنفَّذ حرفيّاً):
  - **تُفعَّل (enabled=True)** عند: وجود تحليل مخبريّ حديث للتربة (ECe) أو الماء (ECw) **و**
    عمره < ٣٦٥ يوماً **و** الثقة ≥ ٠.٨.
  - **إشارات قويّة تُفعِّل** (مع شرط الحداثة/الثقة): ``ECe > 2.0 dS/m`` · ``ECw > 1.5 dS/m`` ·
    محصول حسّاس جدّاً (حمضيّات/عنب/فستق) مع وجود أيّ قياس EC.
  - **تُعطَّل (enabled=False)** عند: لا تحليل · بيانات قديمة (العمر ≥ ٣٦٥) · ثقة < ٠.٨ ·
    قيم تقديريّة من خرائط عالميّة (لا تُمرَّر كتحليل موثوق).
  - **تنبيه (warn=True بلا تفعيل)** عند: منطقة معروفة بالملوحة (الجوف/تهامة…) + تحليل قديم/
    منخفض الثقة ⇒ يُنصح المستخدم بإعادة التحليل المخبريّ.

صدق منهجيّ صارم (نمط ``api/water_twin_seed.py`` و``decision_record``):
  - **لا تفعيل على افتراض.** البيانات الناقصة ⇒ off + سبب «لا بيانات».
  - **لا تفعيل على بيانات غير موثوقة.** القديمة/منخفضة الثقة ⇒ off (+ warn إن منطقة مالحة).
  - **مصدر كلّ قرار مُعلَن** في ``reason_ar`` و``signals`` (تفصيل: «ECe=3.1>2.0»،
    «تحليل عمره 540يوم≥365»…) — لا تخمين، لا صندوق أسود.

نقيّ بالكامل: بلا I/O / قاعدة / شبكة ⇒ يُختبَر بـ``unit``. المستدعي (راوتر/خدمة) يجلب القيم
المخبريّة ويستدعي ``salinity_decision`` فقط.

⚠️ ملاحظة العتبات: الثوابت أدناه **تقديريّة قابلة للمعايرة** محلّيّاً (ليست قياساً مُعايَراً)؛
مُعلَنة هنا صراحةً لا مدفونة في المنطق.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from core.thresholds import SALINITY_CRITICAL_ECE

# ── العتبات (⚠️ تقديريّة قابلة للمعايرة المحلّيّة — مُعلَنة لا مدفونة) ──────────────
# ECe القويّة: فوقها يُعَدّ ملح التربة مؤثّراً فيستحقّ تفعيل مسار الملوحة (FAO-56 Ch.8،
# عتبة إرشاديّة عامّة؛ المحاصيل تختلف). dS/m.
ECE_STRONG = 2.0
# ECw القويّة: ملوحة ماء الريّ المؤثّرة (إرشاديّة عامّة). dS/m.
ECW_STRONG = 1.5
# أقصى عمر للتحليل ليُعَدّ «حديثاً» (يوم). ≥ هذا العمر ⇒ غير موثوق زمنيّاً.
MAX_AGE_DAYS = 365
# أدنى ثقة (٠..١) في التحليل ليُعتمَد. < هذا ⇒ غير موثوق.
MIN_CONFIDENCE = 0.8
# The surface layer: a sample taken from 0 cm and no deeper than this (FAO GSASmap maps 0-30 cm
# apart from 30-100). For the agronomist to confirm.
SURFACE_BOTTOM_CM = 30.0


def _finite(value: Any) -> float | None:
    try:
        number = None if isinstance(value, (bool, str)) or value is None else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number is not None and math.isfinite(number) and number >= 0 else None


def _interval(reading: dict) -> tuple[float, float] | None:
    top, bottom = _finite(reading.get("depth_from_cm")), _finite(reading.get("depth_to_cm"))
    return (top, bottom) if top is not None and bottom is not None and top < bottom else None


def is_surface_reading(reading: dict) -> bool:
    """A sample of the surface layer alone; one of unknown depth is not."""
    depth = _interval(reading)
    return depth is not None and depth[0] == 0 and depth[1] <= SURFACE_BOTTOM_CM


def _is_answered(critical: dict, later: list[dict]) -> bool:
    """Whether later readings of the same place measured the whole depth of a critical one.

    A sample mixed over a thicker layer answers for a part of it only if that part could not
    hide a critical value in its mean. A depth nobody recorded may be the surface or the layer
    under it: it is answered once each of the two was measured."""
    depth = _interval(critical)
    if depth is None:
        layers = ((0.0, SURFACE_BOTTOM_CM), (SURFACE_BOTTOM_CM, 2 * SURFACE_BOTTOM_CM))
        return all(
            _is_answered(critical | {"depth_from_cm": top, "depth_to_cm": bottom}, later)
            for top, bottom in layers
        )
    parts = []
    for reading in later:
        measured = _interval(reading)
        if measured is None:
            continue
        top, bottom = max(depth[0], measured[0]), min(depth[1], measured[1])
        if top >= bottom:
            continue
        mixed = (measured[1] - measured[0]) / (bottom - top)
        if mixed <= 1 or reading["value"] * mixed < SALINITY_CRITICAL_ECE:
            parts.append((top, bottom))
    reached = depth[0]
    for top, bottom in sorted(parts):
        if top > reached:
            break
        reached = max(reached, bottom)
    return reached >= depth[1]


def is_current_salinity_date(day: date | None, today: date) -> bool:
    """A dated analysis is current from the sampling day until the 365-day cutoff."""
    return day is not None and 0 <= (today - day).days < MAX_AGE_DAYS


def salinity_by_depth(readings: list[dict], today: date) -> dict[str, Any]:
    """The field's soil salinity from every EC reading it has: one rule for the stored state,
    field intelligence, the ETc page, the advice and the alerts (owner, 2026-12-26).

    A reading: ``value`` (dS/m), ``ece`` (saturated paste), ``accepted``, ``sampled_on`` (a day),
    ``depth_from_cm``/``depth_to_cm`` and ``zone_id`` (None: not known, of the whole field); other
    keys are passed through. A future day and a value that is no measurement are left out.
    ``doubted``: its laboratory accepted it and is unsure of it (``accepted`` is False).

    - ``surface``: the newest accepted ECe of the surface layer, within its age. A deeper layer,
      or a sample of unknown depth, never stands in for it.
    - ``status`` says why it is missing (``old``, ``other_extract``, ``unverified``,
      ``unknown_depth``, ``missing``), or ``complete``, or ``conflicting`` when two samples of one
      place and day disagree on a critical value (the higher one is taken), or ``unverified``
      beside a surface when a higher reading of it still waits for its review.
    - ``last_surface``: the newest accepted ECe of the surface when it is not the current one.
    - ``critical``: the highest accepted critical ECe of ANY depth and place that no later one of
      its own depth and place answers; ``current`` is False once it is past its age: a warning
      that asks for a new measurement, never today's salinity. A doubted one asks for a person
      too, after the sure ones, and answers for none.
    - ``layers``: the newest accepted ECe of each depth and place, shallowest first.

    Nothing here opens a valve or sets a leaching depth."""
    known = [
        r | {"value": value}
        for r in readings
        if (value := _finite(r.get("value"))) is not None
        and (r.get("sampled_on") is None or r["sampled_on"] <= today)
    ]
    dated = [r for r in known if r.get("sampled_on") is not None]

    def in_time(reading: dict) -> bool:
        return is_current_salinity_date(reading["sampled_on"], today)

    accepted = [r for r in dated if r.get("accepted")]
    eces = [r for r in accepted if r.get("ece")]
    at_surface = [r for r in accepted if is_surface_reading(r)]

    surface = last = None
    if at_surface:
        day = max(r["sampled_on"] for r in at_surface)
        newest = [r for r in at_surface if r["sampled_on"] == day]
        found = max((r for r in newest if r.get("ece")), key=lambda r: r["value"], default=None)
        if found is None:
            status = "other_extract"
        elif not in_time(found):
            status = "old"
        else:
            surface = found
            here = [
                r["value"]
                for r in newest
                if r.get("ece") and r.get("zone_id") == found.get("zone_id")
            ]
            if min(here) < SALINITY_CRITICAL_ECE <= found["value"]:
                status = "conflicting"
            elif any(
                r["value"] > found["value"] and r["sampled_on"] >= day
                for r in dated
                if not r.get("accepted") and r.get("ece") and is_surface_reading(r)
            ):
                status = "unverified"  # the accepted one governs; a higher one waits for review
            else:
                status = "complete"
        if surface is None:
            last = max(
                (r for r in at_surface if r.get("ece")),
                key=lambda r: (r["sampled_on"], r["value"]),
                default=None,
            )
    elif any(is_surface_reading(r) for r in known):
        status = "unverified"
    elif any(_interval(r) is None and in_time(r) for r in eces):
        status = "unknown_depth"
    else:
        status = "missing"

    def answered(reading: dict) -> bool:
        later = [
            r
            for r in eces
            if r["sampled_on"] > reading["sampled_on"]
            and r.get("zone_id") == reading.get("zone_id")
        ]
        return _is_answered(reading, later)

    doubted = [r for r in dated if r.get("doubted") and r.get("ece")]
    critical = max(
        (r for r in eces + doubted if r["value"] >= SALINITY_CRITICAL_ECE and not answered(r)),
        key=lambda r: (in_time(r), not r.get("doubted"), r["value"], r["sampled_on"]),
        default=None,
    )
    layers: dict[tuple, dict] = {}
    for reading in sorted(eces, key=lambda r: (r["sampled_on"], r["value"])):
        layers[(_interval(reading), reading.get("zone_id"))] = reading
    return {
        "surface": surface,
        "status": status,
        "last_surface": last,
        "critical": critical and critical | {"current": in_time(critical)},
        "layers": sorted(
            (r | {"current": in_time(r)} for r in layers.values()),
            key=lambda r: (_interval(r) or (math.inf, math.inf), str(r.get("zone_id") or "")),
        ),
    }


def root_zone_ece(layers: list[dict], root_depth_cm: float) -> dict[str, Any]:
    """The depth-weighted mean of the current ``layers`` over the rooting depth: ``ece``, None
    while a part of that depth is not measured, and ``covered_share`` of it. Where two samples
    describe one depth the higher counts."""
    current = [
        (depth, r) for r in layers if r.get("current") and (depth := _interval(r)) is not None
    ]
    edges = {0.0, root_depth_cm, *(e for depth, _ in current for e in depth)}
    cuts = sorted(e for e in edges if e <= root_depth_cm)
    covered = total = 0.0
    refs: list[str] = []
    for top, bottom in zip(cuts, cuts[1:], strict=False):
        here = [r for depth, r in current if depth[0] <= top and depth[1] >= bottom]
        if here:
            highest = max(here, key=lambda r: r["value"])
            covered += bottom - top
            total += highest["value"] * (bottom - top)
            refs.append(str(highest.get("evidence_ref")))
    share = covered / root_depth_cm if root_depth_cm > 0 else 0.0
    return {
        "ece": round(total / covered, 4) if share > 1 - 1e-9 else None,
        "covered_share": round(share, 4),
        "evidence_refs": list(dict.fromkeys(refs)),
    }


def critical_beside(surface_ece: float | None, critical: dict | None) -> dict | None:
    """The standing critical ECe, when the surface's own class does not already say critical."""
    shown = surface_ece is not None and float(surface_ece) >= SALINITY_CRITICAL_ECE
    return None if shown else critical


def ece_label(reading: dict | None) -> dict | None:
    """One ECe with its own depth, place, day and source, as the state shows it."""
    if not reading:
        return None
    depth = _interval(reading) or (None, None)
    return {
        "value_dsm": float(reading["value"]),
        "depth_from_cm": depth[0],
        "depth_to_cm": depth[1],
        "zone_id": reading.get("zone_id"),
        "sampled_on": reading["sampled_on"].isoformat(),
        "current": reading["current"],
        "source": reading.get("source"),
        "evidence_ref": reading.get("evidence_ref"),
        **({"doubted": True} if reading.get("doubted") else {}),
    }


def surface_evidence_ar(status: str | None, layers: list | None) -> str | None:
    """What to ask for when the surface's salinity is not settled; nothing for a field that has
    no salinity reading at all (that is a missing input, not a contradiction)."""
    if status == "missing" and not layers:
        return None
    return SURFACE_EVIDENCE_AR.get(status or "")


def _depth_ar(reading: dict) -> str:
    depth = _interval(reading)
    return f"في العمق {depth[0]:g}–{depth[1]:g} سم" if depth else "في عمقٍ غير مسجَّل"


def critical_ece_ar(critical: dict) -> str:
    """What is told of a critical ECe (a reading, or its ``ece_label``). It asks a person;
    leaching needs the drainage, the water table and the sodium checked first."""
    value = critical["value_dsm"] if "value_dsm" in critical else critical["value"]
    where = f"ملوحة حرجة ({value:g} dS/m) {_depth_ar(critical)}"
    if critical.get("doubted"):
        where += "، وثقةُ المختبر فيها دون الحدّ فأعِد القياس"
    if critical.get("current"):
        return (
            f"{where}: تلزم مراجعةٌ بشريّة قبل زيادة الريّ أو الغسيل؛ الغسيل يحتاج التحقّق من الصرف ومنسوب "
            "الماء الأرضيّ والصوديوم."
        )
    return (
        f"آخر قياسٍ معتمَد: {where}، ومضى عليه أكثر من حدّ العمر بلا قياسٍ بعده لعمقه: تلزم مراجعةٌ بشريّة "
        "وعيّنةٌ جديدة بالعجينة المشبعة؛ حتى ذلك عامِل الملوحة كحرجة."
    )


#: What a person is asked to do when the surface has no current salinity but the field has some.
SURFACE_EVIDENCE_AR = {
    "missing": "لا قياسَ لملوحة سطح التربة (0–30 سم)؛ الطبقات الأعمق لا تعوّضه: اطلب تحليل السطح.",
    "old": "قياس ملوحة سطح التربة تجاوز حدّ العمر: أعِد القياس.",
    "unknown_depth": "تحليل ملوحةٍ بلا عمقٍ مسجَّل: تحقّق من عمق العيّنة أو أعِد القياس من السطح.",
    "other_extract": "أحدث قياسٍ للسطح ليس بالعجينة المشبعة فلا يُقارَن بعتبات ECe: أعِد القياس بها.",
    "unverified": "قياس ملوحة سطح التربة ينتظر المراجعة والاعتماد.",
    "conflicting": "عيّنتان للسطح في اليوم نفسه مختلفتان في الملوحة الحرجة: أعِد القياس للحسم.",
}


@dataclass
class SalinityDecision:
    """قرار تفعيل الملوحة — شفّاف بالكامل (كلّ تفعيل/تعطيل بسبب + إشارات مُفصَّلة).

    الحقول:
      enabled    هل يُفعَّل مسار الملوحة (``apply_salinity=True``) في حساب الريّ؟
      reason_ar  السبب الموجز بالعربيّة (مصدر القرار).
      warn       تنبيه للمستخدم (منطقة مالحة ببيانات غير موثوقة ⇒ يُنصح بإعادة التحليل) —
                 مستقلّ عن ``enabled``.
      signals    تفصيل الإشارات الداعمة للقرار («ECe=3.1>2.0»، «تحليل عمره 540يوم≥365»…).
    """

    enabled: bool
    reason_ar: str
    warn: bool = False
    signals: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """تمثيل قابل للتسلسل (JSON/تدقيق) — شفّاف."""
        return {
            "enabled": self.enabled,
            "reason_ar": self.reason_ar,
            "warn": self.warn,
            "signals": list(self.signals),
        }


def salinity_decision(
    *,
    soil_ece: float | None,
    water_ecw: float | None,
    analysis_age_days: int | None,
    confidence: float | None,
    crop_sensitive: bool = False,
    saline_region: bool = False,
) -> SalinityDecision:
    """يقرّر تفعيل الملوحة تلقائيّاً من **جودة البيانات** (نقيّ — لا I/O).

    المُدخلات:
      soil_ece          ECe التربة (dS/m) من تحليل مخبريّ، أو None إن لا قياس.
      water_ecw         ECw ماء الريّ (dS/m) من تحليل مخبريّ، أو None إن لا قياس.
      analysis_age_days عمر أحدث تحليل بالأيّام (None إن لا تحليل).
      confidence        الثقة في التحليل (٠..١؛ None إن لا تحليل).
      crop_sensitive    محصول حسّاس جدّاً للملوحة (حمضيّات/عنب/فستق…).
      saline_region     منطقة معروفة بالملوحة (الجوف/تهامة…) — للتنبيه فقط، لا للتفعيل.

    القاعدة (تُطبَّق بالترتيب، الحدود مُعرَّفة صراحةً):
      1. لا قياس EC إطلاقاً ⇒ off + «لا بيانات» (warn=False — لا داعي لتنبيه بلا أيّ إشارة).
      2. وجود قياس لكن بلا بيانات حداثة/ثقة موثوقة، أو قديم (العمر ≥ MAX_AGE_DAYS)، أو
         ثقة < MIN_CONFIDENCE ⇒ off + (warn=True إن ``saline_region``).
      3. تحليل موثوق (عمر < MAX_AGE_DAYS و ثقة ≥ MIN_CONFIDENCE):
           - ECe > ECE_STRONG أو ECw > ECW_STRONG  ⇒ on (إشارة قويّة).
           - محصول حسّاس + وجود أيّ قياس EC        ⇒ on.
           - وإلّا (قياس موثوق لكن دون العتبات وغير حسّاس) ⇒ on (تحليل موثوق يُفعِّل
             المسار حتى تُحسَب Ks الفعليّة — حتى عند EC منخفض، فالقياس الموثوق يحسم).

    الحدود (مُعرَّفة واختُبرت):
      - ECe = ECE_STRONG **بالضبط** ⇒ ليست «قويّة» (الشرط ``>`` لا ``>=``)، لكنّها تبقى
        تفعيلاً عبر مسار «تحليل موثوق».
      - العمر = MAX_AGE_DAYS **بالضبط** ⇒ **قديم** (الشرط ``< MAX_AGE_DAYS`` للحداثة، فـ
        ``age >= MAX_AGE_DAYS`` ⇒ off).
      - الثقة = MIN_CONFIDENCE **بالضبط** ⇒ **مقبولة** (الشرط ``>= MIN_CONFIDENCE``).
    """
    signals: list[str] = []

    has_ece = soil_ece is not None
    has_ecw = water_ecw is not None
    has_any_ec = has_ece or has_ecw

    # (1) لا قياس EC إطلاقاً ⇒ لا بيانات (لا تفعيل، لا تنبيه — لا إشارة أصلاً).
    if not has_any_ec:
        return SalinityDecision(
            enabled=False,
            reason_ar="لا تحليل ملوحة متوفّر — لا تفعيل (الافتراض: مُطفأة).",
            warn=False,
            signals=["لا قياس ECe/ECw"],
        )

    # نُسجّل القياسات المتوفّرة (شفافيّة) قبل تقييم الموثوقيّة.
    if has_ece:
        signals.append(f"ECe={_fmt(soil_ece)} dS/m")
    if has_ecw:
        signals.append(f"ECw={_fmt(water_ecw)} dS/m")

    # تقييم الموثوقيّة الزمنيّة والثقة (صدق صارم: الناقص = غير موثوق).
    fresh = analysis_age_days is not None and analysis_age_days < MAX_AGE_DAYS
    confident = confidence is not None and confidence >= MIN_CONFIDENCE

    # (2) قياس موجود لكن غير موثوق (ناقص الحداثة/الثقة، أو قديم، أو ثقة منخفضة).
    if not (fresh and confident):
        reasons: list[str] = []
        if analysis_age_days is None:
            reasons.append("عمر التحليل غير معروف")
            signals.append("عمر التحليل: غير معروف")
        elif analysis_age_days >= MAX_AGE_DAYS:
            reasons.append("تحليل قديم")
            signals.append(f"تحليل عمره {analysis_age_days}يوم≥{MAX_AGE_DAYS}")
        else:
            signals.append(f"تحليل عمره {analysis_age_days}يوم<{MAX_AGE_DAYS}")

        if confidence is None:
            reasons.append("الثقة غير معروفة")
            signals.append("الثقة: غير معروفة")
        elif confidence < MIN_CONFIDENCE:
            reasons.append("ثقة منخفضة")
            signals.append(f"ثقة={_fmt(confidence)}<{MIN_CONFIDENCE}")
        else:
            signals.append(f"ثقة={_fmt(confidence)}≥{MIN_CONFIDENCE}")

        warn = saline_region
        if warn:
            signals.append("منطقة معروفة بالملوحة")
        detail = "؛ ".join(reasons) if reasons else "بيانات غير موثوقة"
        reason = f"بيانات ملوحة غير موثوقة ({detail}) — لا تفعيل."
        if warn:
            reason += " ⚠️ منطقة مالحة: يُنصح بإعادة التحليل المخبريّ."
        return SalinityDecision(enabled=False, reason_ar=reason, warn=warn, signals=signals)

    # وصلنا هنا ⇒ التحليل موثوق (حديث + ثقة كافية). نُعلن ذلك.
    signals.append(f"تحليل عمره {analysis_age_days}يوم<{MAX_AGE_DAYS}")
    signals.append(f"ثقة={_fmt(confidence)}≥{MIN_CONFIDENCE}")

    strong: list[str] = []
    if has_ece and soil_ece > ECE_STRONG:
        strong.append(f"ECe={_fmt(soil_ece)}>{ECE_STRONG}")
    if has_ecw and water_ecw > ECW_STRONG:
        strong.append(f"ECw={_fmt(water_ecw)}>{ECW_STRONG}")

    # (3أ) إشارة قويّة فوق العتبة.
    if strong:
        signals.extend(strong)
        return SalinityDecision(
            enabled=True,
            reason_ar="تحليل موثوق + إشارة ملوحة قويّة (" + "، ".join(strong) + ") — تفعيل.",
            warn=False,
            signals=signals,
        )

    # (3ب) محصول حسّاس جدّاً + وجود أيّ قياس EC موثوق.
    if crop_sensitive:
        signals.append("محصول حسّاس جدّاً للملوحة")
        return SalinityDecision(
            enabled=True,
            reason_ar="تحليل موثوق + محصول حسّاس جدّاً مع قياس EC — تفعيل احترازيّ.",
            warn=False,
            signals=signals,
        )

    # (3ج) قياس موثوق دون العتبات وغير حسّاس ⇒ تفعيل (القياس الموثوق يحسم؛ Ks الفعليّة
    # ستُحسَب — وقد تكون ≈١ عند EC منخفض، فلا ضرر، والشفافيّة مَصونة).
    return SalinityDecision(
        enabled=True,
        reason_ar="تحليل ملوحة موثوق متوفّر (دون العتبات القويّة) — تفعيل لحساب Ks الفعليّة.",
        warn=False,
        signals=signals,
    )


def _fmt(x: float | None) -> str:
    """تنسيق رقم مقروء في الإشارات (يحذف الصفر العشريّ الزائد)."""
    if x is None:
        return "—"
    f = float(x)
    return str(int(f)) if f == int(f) else f"{f:g}"
