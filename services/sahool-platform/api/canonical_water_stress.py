"""api/canonical_water_stress.py — قارئ الإجهاد المائيّ الكنسيّ (Bundle D / D2a+D2b) — اشتقاق صرف.

الغرض:
   يطبّع استنزاف منطقة الجذور المخزَّن (`water_ledger.depletion_mm` + الثقة) مع TAW
   (من `soil_water.soil_water_params`) إلى **كتلة `water_stress` كنسيّة واحدة** على
   نموذج الحالة القانونيّة، بمستويات FAO-56 صريحة — فتقرؤها الحالة والمستهلكون من
   **مصدر واحد**. القرار المُقَرّ (المستخدم 2026-06-23،
   [`decisions/water-stress-d2.md`](../../../sahool-brain/decisions/water-stress-d2.md)):

       NORMAL  : AWF > 1−p              (Dr < RAW)            تشغيل طبيعيّ
       WATCH   : 0.2 < AWF ≤ 1−p        (Dr ≥ RAW)            تنبيه/أولويّة ريّ
       CRITICAL: AWF ≤ 0.2              (Dr ≥ 0.8·TAW)        توصية عاجلة

   حيث AWF = 1 − Dr/TAW (جزء الماء المتاح المتبقّي؛ 1=سعة حقليّة، 0=ذبول).

صدق صريح — ما هذا وما ليس هو:
   - **اشتقاق + أهليّة، لا تصعيد هنا:** القارئ يحسب الكتلة المعلوماتيّة + الأهليّة
     (`escalation_eligible` بالمسند المُقَرّ) لكنّه **لا يطبّق العلم ولا يغيّر
     `execution_mode`** — ذلك للإسقاط (`field_state_projection`) خلف
     `FEATURE_WATER_STRESS_ESCALATION` (default off). D2b: الأهليّة = إجهاد ضارّ
     (critical) + ثقة استنزاف ≥ 0.8 + تأكيد طيفيّ (NDMI+MSI) — «فيزياء + رصد».
   - **غير معايَر يمنيّاً:** TAW من FAO-56 Table 19 وp افتراضيّ 0.5 — الكتلة موسومة
     `calibrated=False` صدقاً (تحتاج معايرة ميدانيّة قبل الاعتماد الكمّيّ).
   - **fail-safe:** غياب Dr أو TAW غير صالح / مدخل غير قاموس ⇒ `None` (لا كتلة
     مُلفّقة، لا قرار على غياب). لا يَرمي أبداً.
"""

from __future__ import annotations

import math
from datetime import date, datetime

from core.engines.spectral_stress_bridge import fuse_water_stress, spectral_confirmation_eligible

from api.soil_water import available_water_fraction

# عتبة الإجهاد الضارّ (المُقَرّة): استنزاف ≥ 80% من TAW ⇒ AWF ≤ 0.2.
WATER_STRESS_CRITICAL_AWF = 0.2

# أدنى ثقة استنزاف لأهليّة التصعيد (قرار المستخدم 2026-06-23): فيزياء موثوقة.
ESCALATION_CONFIDENCE_MIN = 0.8

# إشارات الجسر الطيفيّ التي تُعدّ «إجهاداً مؤكَّداً» (moderate/severe).
_SPECTRAL_STRESS_SIGNALS = frozenset({"moderate", "severe"})

# نافذة التوافق الزمنيّ لدمج NDMI+MSI (≈ دورة إعادة زيارة Sentinel-2). قرار المستخدم:
# لا يُدمَج مؤشّران من تاريخَي اكتساب متباعدَين (مثلاً NDMI 5 يوليو + MSI 20 يونيو).
SPECTRAL_MAX_DATE_GAP_DAYS = 12

# Operational consumer policy; not a crop-calibrated scientific threshold.
SPECTRAL_MAX_AGE_DAYS = 12


def _to_date(value) -> date | None:
    """تحويل آمن لتاريخ (ISO str/date/datetime) ⇒ date، أو None عند التعذّر (لا رمي)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except (ValueError, TypeError, OverflowError):
        return None


def _date_gap_days(d1, d2) -> int | None:
    """|فرق الأيّام| بين تاريخَي اكتساب، أو None إن غاب/تعذّر أحدهما."""
    p1, p2 = _to_date(d1), _to_date(d2)
    if p1 is None or p2 is None:
        return None
    return abs((p1 - p2).days)


def _coerce_float(value) -> float | None:
    """تحويل آمن إلى float — None عند الفشل بدل الرمي."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _spectral_freshness(ndmi_date, msi_date, as_of, max_age) -> dict:
    """Require an explicit, replayable age policy before spectral confirmation."""
    result = {
        "policy_applied": False,
        "verified": False,
        "eligible": False,
        "as_of": None,
        "max_age_days": None,
        "reason": "freshness_policy_not_configured",
    }
    if as_of is None and max_age is None:
        return result
    ref = _to_date(as_of)
    if ref is None or type(max_age) is not int or not 0 <= max_age <= 3660:
        return {
            **result,
            "policy_applied": True,
            "eligible": False,
            "reason": "invalid_freshness_policy",
        }
    result.update(policy_applied=True, as_of=ref.isoformat(), max_age_days=max_age)
    dates = [_to_date(ndmi_date), _to_date(msi_date)]
    if any(day is None for day in dates):
        return {**result, "eligible": False, "reason": "acquisition_date_missing"}
    ages = [(ref - day).days for day in dates]
    if min(ages) < 0:
        return {**result, "eligible": False, "reason": "future_acquisition"}
    if max(ages) > max_age:
        return {**result, "eligible": False, "reason": "stale_acquisition"}
    return {**result, "verified": True, "eligible": True, "reason": "within_explicit_age_policy"}


def water_stress_spectral_inputs(product: dict | None) -> dict:
    """Adapt the existing server spectral product; never upgrade legacy means to QA.

    Each index must carry its own quality and acquisition date. Product IDs are
    retained for audit; this adapter does not independently authenticate metadata.
    The water consumer checks the dates and its explicit age policy separately.

    A quality that rests on raster's gate alone (``quality_basis``) shows an index and confirms no
    water stress: whether it may is a decision nobody has taken (ADR-0069).
    """
    empty = {
        "ndmi": None,
        "msi": None,
        "ndmi_date": None,
        "msi_date": None,
        "quality_status": "unknown",
        "spectral_evidence_ids": [],
    }
    if not isinstance(product, dict) or product.get("schema") != "canonical_spectral_state.v1":
        return empty
    if product.get("source_authority") != "raster-service":
        return empty
    indices = product.get("indices")
    records = product.get("index_provenance")
    if not isinstance(indices, dict) or not isinstance(records, dict):
        return empty
    result = dict(empty)
    eligible = product.get("quality_status") == "validated"
    evidence = []
    for index in ("ndmi", "msi"):
        record = records.get(index)
        if not isinstance(record, dict):
            eligible = False
            continue
        value = _coerce_float(indices.get(index))
        source_value = _coerce_float(record.get("value"))
        if value is None or value != source_value:
            eligible = False
            continue
        result[index] = value
        result[index + "_date"] = record.get("acquisition_date")
        eligible = (
            eligible
            and record.get("quality_status") == "validated"
            and record.get("quality_basis") is None
        )
        for key in ("product_id", "scene_id", "asset_id"):
            item = record.get(key)
            if isinstance(item, str) and item and len(item) <= 4096 and item not in evidence:
                evidence.append(item)
    result["quality_status"] = "validated" if eligible else "unknown"
    result["spectral_evidence_ids"] = evidence
    return result


def canonical_water_stress(
    row: dict | None,
    *,
    as_of: date | datetime | str | None = None,
    max_spectral_age_days: int | None = None,
) -> dict | None:
    """يطبّع استنزاف/TAW إلى كتلة إجهاد مائيّ كنسيّة، أو ``None`` عند غياب الأساس.

    المُدخل ``row`` — dict (أو None):
        ``depletion_mm`` (Dr، إلزاميّ) · ``taw_mm`` (إلزاميّ > 0) · ``raw_fraction``
        (p، افتراضيّ 0.5) · ``depletion_confidence`` (اختياريّ) · ``soil_moisture_pct``
        (اختياريّ، معلوماتيّ).

    المُدخل (D2b، اختياريّ): ``ndmi`` · ``msi`` (للتأكيد الطيفيّ) · ``ndmi_date`` ·
        ``msi_date`` (تاريخا الاكتساب — التأكيد يحتاج توافقاً زمنيّاً صريحاً).

    المُخرَج — dict أو None:
        ``water_stress_awf`` · ``water_stress_class`` (normal|watch|critical) ·
        ``depletion_mm`` · ``taw_mm`` · ``raw_fraction`` · ``depletion_confidence`` ·
        ``soil_moisture_pct`` · ``calibrated`` (=False) · ``source`` · **(D2b)** ``ndmi`` ·
        ``msi`` · ``spectral_confirmation_available`` · ``spectral_stress_detected``
        (bool|None) · ``spectral_confidence`` (high|moderate|None) · ``escalation_eligible``.

    صدق: غياب Dr أو TAW≤0 أو مدخل غير صالح ⇒ ``None``.
    """
    if not isinstance(row, dict):
        return None
    dr = _coerce_float(row.get("depletion_mm"))
    taw = _coerce_float(row.get("taw_mm"))
    if dr is None or taw is None or dr < 0 or taw <= 0:
        return None

    p = _coerce_float(row.get("raw_fraction"))
    if row.get("raw_fraction") is None:
        p = 0.5
    elif p is None or not 0.0 <= p <= 1.0:
        return None  # An invalid supplied parameter is not a default or a clamp.

    awf = available_water_fraction(dr, taw)
    if awf <= WATER_STRESS_CRITICAL_AWF:
        cls = "critical"
    elif awf <= (1.0 - p):  # Dr ≥ RAW — بدء الإجهاد الفسيولوجيّ (تنبيه لا تصعيد)
        cls = "watch"
    else:
        cls = "normal"

    dep_conf = _coerce_float(row.get("depletion_confidence"))
    if dep_conf is not None and not 0.0 <= dep_conf <= 1.0:
        dep_conf = None  # Never clamp invalid confidence into authorization.

    # D2b: تأكيد طيفيّ (NDMI + MSI) — قرار المستخدم: كلا المؤشّرين مطلوبان للتأكيد؛
    # غياب أيّهما ⇒ confirmation_available=False و detected=None ⇒ لا تصعيد (صدق:
    # «فيزياء + رصد»، لا تصعيد بلا رصد). الجسر fuse_water_stress جاهز (None ⇒ unknown).
    #
    # سياسة التوافق الزمنيّ الصريحة (قرار المستخدم): لا يُدمَج NDMI وMSI إلّا إذا كانا
    # من نافذة اكتساب متوافقة (فجوة ≤ SPECTRAL_MAX_DATE_GAP_DAYS). غياب أحد التاريخين
    # أو فجوة أكبر ⇒ لا تأكيد طيفيّ (fail-closed، لا تصعيد على دمج زمنيّ غير متحقَّق).
    ndmi = _coerce_float(row.get("ndmi"))
    msi = _coerce_float(row.get("msi"))
    if ndmi is not None and not -1.0 <= ndmi <= 1.0:
        ndmi = None
    if msi is not None and msi < 0.0:
        msi = None
    both_present = ndmi is not None and msi is not None
    spectral_date_gap_days = _date_gap_days(row.get("ndmi_date"), row.get("msi_date"))
    spectral_temporal_ok = (
        spectral_date_gap_days is not None and spectral_date_gap_days <= SPECTRAL_MAX_DATE_GAP_DAYS
    )
    # Age policy is explicit and replayable: never read the wall clock here.
    # Both policy inputs are required. Matching acquisition dates alone do not prove freshness.
    freshness = _spectral_freshness(
        row.get("ndmi_date"), row.get("msi_date"), as_of, max_spectral_age_days
    )
    spectral_available = (
        spectral_confirmation_eligible(
            ndmi,
            msi,
            quality_status=row.get("quality_status"),
            temporal_compatible=spectral_temporal_ok,
        )
        and freshness["eligible"]
    )
    spectral_detected: bool | None = None
    spectral_confidence: str | None = None
    if spectral_available:
        fused = fuse_water_stress(ndmi, msi)
        spectral_detected = fused["fused_signal"] in _SPECTRAL_STRESS_SIGNALS
        spectral_confidence = fused["confidence"]

    # الأهليّة (المسند المُقَرّ، بلا العلم — العلم يطبّقه الإسقاط): إجهاد ضارّ مؤكَّد
    # بفيزياء موثوقة + رصد طيفيّ.
    escalation_eligible = bool(
        cls == "critical"
        and dep_conf is not None
        and dep_conf >= ESCALATION_CONFIDENCE_MIN
        and spectral_available
        and spectral_detected
    )

    return {
        "water_stress_awf": round(awf, 3),
        "water_stress_class": cls,
        "depletion_mm": round(dr, 2),
        "taw_mm": round(taw, 2),
        "raw_fraction": round(p, 3),
        "depletion_confidence": dep_conf,
        "soil_moisture_pct": _coerce_float(row.get("soil_moisture_pct")),
        "ndmi": ndmi,
        "msi": msi,
        "spectral_confirmation_available": spectral_available,
        "spectral_quality_status": (
            row.get("quality_status") if isinstance(row.get("quality_status"), str) else "unknown"
        ),
        "spectral_stress_detected": spectral_detected,
        "spectral_confidence": spectral_confidence,
        # سياسة التوافق الزمنيّ (شفافيّة): الفجوة بين تاريخَي NDMI/MSI + هل هي مقبولة.
        "spectral_date_gap_days": spectral_date_gap_days,
        "spectral_freshness": freshness,
        "spectral_evidence_ids": [
            item
            for item in (
                row.get("spectral_evidence_ids")
                if isinstance(row.get("spectral_evidence_ids"), list)
                else []
            )
            if isinstance(item, str)
        ][:64],
        "spectral_temporal_compatible": (spectral_temporal_ok if both_present else None),
        "escalation_eligible": escalation_eligible,
        "calibrated": False,  # TAW/p غير معايَرين يمنيّاً (صدق)
        "source": "field_state.canonical",
    }


def stale_ledger_water_stress(freshness: dict) -> dict:
    """كتلة ``water_stress`` غير متاحة لأنّ صفّ الدفتر ليس حاضراً — نقيّة.

    ``freshness`` مخرَج ``irrigation_state_guard.water_ledger_row_freshness``. استنزافٌ
    أقدم من عتبة الدفتر (72 س) لا يُصنَّف حالةً جارية: لا AWF ولا صنف ولا أهليّة تصعيد،
    والقيد مُعلَن (لا صمت ولا قرار على قديم).
    """
    limitation = freshness.get("limitation") or "stale_water_ledger"
    return {
        "available": False,
        "water_stress_awf": None,
        "water_stress_class": None,
        "limitations": [limitation],
        "ledger_age_hours": freshness.get("age_hours"),
        "max_ledger_age_hours": freshness.get("max_age_hours"),
        "escalation_eligible": False,
        "escalation_triggered": False,
        "disabled_reason": limitation,
        "calibrated": False,
        "source": "field_state.canonical",
    }
