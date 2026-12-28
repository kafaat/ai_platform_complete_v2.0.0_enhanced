"""منطق نقيّ لاختيار/تشكيل أحدث قراءة رطوبة تربة من الشواهد القانونيّة.

القراءات تأتي من ``soil_observations`` (v155) عبر ``field_context._latest_soil_moisture``:
كلّ صفّ يحمل ``value`` و``unit`` و``recorded_at`` (و``device_id``).

**هويّةُ الوحدة — `SOIL-MOISTURE-UNIT-IDENTITY-01`.** كانت هذه الوثيقةُ تقول «٪ من
السعة المتاحة» بينما لا يفرض ذلك أحد: الكاتبُ القانونيّ يخزّن ``"%"`` عاريةً
(`soil-service/evidence_adapters.py:23`)، والحسّاساتُ السعويّة تُخرِج **رطوبةً حجميّة**
(VWC) لا نسبةَ ماءٍ متاح. ونسبةُ VWC ونسبةُ الماء المتاح رقمان مختلفان فيزيائيّاً
(25٪ VWC في تربة طينيّة قربَ الذبول، وفي رمليّة فوق الإشباع). فالقراءةُ تحمل الآن
``unit_kind`` مُصنَّفاً من الوحدة **كما أعلنها المصدر**: ``vwc_pct`` · ``available_pct`` ·
``undeclared`` — والأخيرُ ليس خطأً بل حقيقةٌ تُعلَن لمستهلكٍ يقرّر ماذا يفعل بها.

هذا المنطق نقيّ (لا قاعدة/لا شبكة) ليُختبَر offline.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

# نطاق رطوبة تربة معقول (٪). قراءات خارجه تُعدّ خاطئة (حسّاس معطوب/وحدة مغلوطة)
# وتُتجاهَل لئلّا تُسمّم قرار الريّ — نختار أحدث قراءة *صالحة* فقط.
SOIL_MOISTURE_MIN_PCT = 0.0
SOIL_MOISTURE_MAX_PCT = 100.0

UNIT_VWC_PCT = "vwc_pct"
UNIT_AVAILABLE_PCT = "available_pct"
UNIT_UNDECLARED = "undeclared"

#: ما يُعلنه المصدرُ ⇐ نوعُ الوحدة. ``%``/``pct`` وحدَها **لا تقول أيَّ نسبة** فتبقى
#: غيرَ مُعلَنة. ``m3/m3`` نسبةٌ 0–1 تُحوَّل إلى ٪ عند القراءة.
_UNIT_ALIASES: dict[str, str] = {
    "vwc": UNIT_VWC_PCT,
    "vwc_pct": UNIT_VWC_PCT,
    "vwc%": UNIT_VWC_PCT,
    "volumetric_pct": UNIT_VWC_PCT,
    "m3/m3": UNIT_VWC_PCT,
    "m³/m³": UNIT_VWC_PCT,
    "available_pct": UNIT_AVAILABLE_PCT,
    "available_water_pct": UNIT_AVAILABLE_PCT,
    "paw_pct": UNIT_AVAILABLE_PCT,
    "taw_pct": UNIT_AVAILABLE_PCT,
    "rwc_pct": UNIT_AVAILABLE_PCT,
}
_FRACTIONAL_UNITS = frozenset({"m3/m3", "m³/m³"})


def classify_soil_moisture_unit(raw: Any) -> str:
    """يُصنّف الوحدةَ المُعلَنة؛ ``%`` العارية أو الغياب ⇒ ``undeclared`` (لا تخمين)."""
    if raw is None:
        return UNIT_UNDECLARED
    key = str(raw).strip().lower()
    return _UNIT_ALIASES.get(key, UNIT_UNDECLARED)


def _unit_is_fractional(raw: Any) -> bool:
    return raw is not None and str(raw).strip().lower() in _FRACTIONAL_UNITS


@dataclass(frozen=True)
class SoilMoistureReading:
    """قراءة رطوبة تربة مُشكّلة: القيمة (٪) + زمن القياس + الجهاز + **نوعُ الوحدة**."""

    value_pct: float
    recorded_at: datetime
    device_id: str | None = None
    unit: str | None = None
    unit_kind: str = UNIT_UNDECLARED
    #: هويّةُ المشاهدة وجودتُها — كانت تُفقَد في الإسقاط فتتساوى `accepted` و`suspect`
    #: و`uncalibrated` عند بذرة التوأم (مراجعة `b9c5aceb`، QUALITY-PROJECTION-LOSS).
    observation_id: str | None = None
    quality_status: str | None = None
    calibration_id: str | None = None
    confidence: float | None = None
    depth_from_cm: float | None = None
    depth_to_cm: float | None = None
    #: ``False``: لم يصرّح الجهاز بعمق، فالنطاق المحفوظ افتراضيّ لا مقيس. ``None``: السجلّ لا يقول.
    depth_declared: bool | None = None

    @property
    def unit_declared(self) -> bool:
        return self.unit_kind != UNIT_UNDECLARED

    def as_dict(self) -> dict[str, Any]:
        """تشكيل JSON لطبقة الـAPI (recorded_at بصيغة ISO)."""
        return {
            "soil_moisture_pct": self.value_pct,
            "recorded_at": self.recorded_at.isoformat(),
            "device_id": self.device_id,
            "unit": self.unit,
            "unit_kind": self.unit_kind,
            "unit_declared": self.unit_declared,
            "observation_id": self.observation_id,
            "quality_status": self.quality_status,
            "calibration_id": self.calibration_id,
            "confidence": self.confidence,
            "depth_from_cm": self.depth_from_cm,
            "depth_to_cm": self.depth_to_cm,
            "depth_declared": self.depth_declared,
        }


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _valid_pct(value: Any, *, fractional: bool = False) -> float | None:
    """يحوّل القيمة إلى ٪ صالحة ضمن النطاق، أو None إن تعذّر/خرج عن النطاق.

    **`true`/`false` ليستا قياسَ رطوبة.** `float(True) == 1.0` فكانت قيمةٌ منطقيّة تصير
    1٪ (أو 100٪ تحت `m3/m3`) ثمّ **بذرةَ نضوبٍ** في التوأم — مُعاد إنتاجُه في مراجعة
    `a7d64adf`. تُرفَض قبل التحويل؛ و`0.0`/`1.0` العدديّتان تبقيان مقبولتين بوحدتهما.
    """
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):  # NaN / ±inf
        return None
    if fractional:
        v *= 100.0
    if v < SOIL_MOISTURE_MIN_PCT or v > SOIL_MOISTURE_MAX_PCT:
        return None
    return v


def pick_latest_soil_moisture(rows: list[dict[str, Any]]) -> SoilMoistureReading | None:
    """يلتقط أحدث قراءة رطوبة تربة *صالحة* من دفعة صفوف.

    كلّ صفّ قاموس يحمل value و recorded_at (و device_id/unit اختياريّاً). تُتجاهَل
    الصفوف بلا recorded_at أو بقيمة خارج النطاق المعقول. يُعاد أحدثها بـrecorded_at
    (لا نعتمد ترتيب الإدخال — نرتّب صراحةً)، أو None إن لم تتبقَّ قراءة صالحة.
    نوعُ الوحدة يُصنَّف من ``unit`` كما أعلنه المصدر ولا يُخمَّن.
    """
    best: SoilMoistureReading | None = None
    for row in rows:
        recorded_at = row.get("recorded_at")
        if not isinstance(recorded_at, datetime):
            continue
        unit = row.get("unit")
        pct = _valid_pct(row.get("value"), fractional=_unit_is_fractional(unit))
        if pct is None:
            continue
        if best is None or recorded_at > best.recorded_at:
            best = SoilMoistureReading(
                value_pct=pct,
                recorded_at=recorded_at,
                device_id=row.get("device_id"),
                unit=unit,
                unit_kind=classify_soil_moisture_unit(unit),
                observation_id=_opt_str(row.get("observation_id")),
                quality_status=_opt_str(row.get("quality_status")),
                calibration_id=_opt_str(row.get("calibration_id")),
                confidence=_opt_float(row.get("confidence")),
                depth_from_cm=_opt_float(row.get("depth_from_cm")),
                depth_to_cm=_opt_float(row.get("depth_to_cm")),
                depth_declared={"true": True, "false": False}.get(row.get("depth_declared")),
            )
    return best


def pick_root_zone_soil_moisture(
    rows: list[dict[str, Any]], *, max_age_s: float | None = None
) -> SoilMoistureReading | None:
    """The most limiting current reading across the depths the field's sensors cover.

    ``pick_latest_soil_moisture`` returns the newest reading at ANY depth, so a wet 0–10 cm
    reading taken after a light irrigation hid a dry 40–60 cm layer and the irrigation advice
    read the root zone as comfortable. Here the newest valid reading of each depth band
    (``depth_from_cm``/``depth_to_cm``) is taken; bands whose newest reading is older than
    ``max_age_s`` behind the newest band are dropped (a retired sensor does not decide);
    readings are compared only within one unit kind (declared available water first); the
    driest is returned. A single band (or no depth metadata) gives exactly the latest reading.
    """
    bands: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for row in rows:
        key = (_opt_float(row.get("depth_from_cm")), _opt_float(row.get("depth_to_cm")))
        bands.setdefault(key, []).append(row)
    candidates = [r for r in (pick_latest_soil_moisture(b) for b in bands.values()) if r]
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    newest = max(candidates, key=lambda r: r.recorded_at)
    if max_age_s is not None:
        candidates = [
            r
            for r in candidates
            if (newest.recorded_at - r.recorded_at).total_seconds() <= float(max_age_s)
        ]
    kinds = {r.unit_kind for r in candidates}
    kind = UNIT_AVAILABLE_PCT if UNIT_AVAILABLE_PCT in kinds else newest.unit_kind
    same_kind = [r for r in candidates if r.unit_kind == kind] or [newest]
    return min(same_kind, key=lambda r: (r.value_pct, -r.recorded_at.timestamp()))


def irrigation_soil_input(
    reading: SoilMoistureReading | None, *, now: datetime | None = None
) -> dict[str, Any]:
    """G9 — ما يدخل توصية الريّ من قراءة التربة: **الوحدةُ والعمرُ والجودةُ تُمرَّر لا تُسقَط**.

    كان المسارُ يمرّر ``value_pct`` عارياً فتُقرأ ``25٪ VWC`` «ماءً متاحاً ٢٥٪» (حرجة ⇒
    ريٌّ عاجل) وقراءةُ أسبوعٍ مضى قراءةَ اليوم. ثمّ صار يحكم بالطزاجة والوحدة وحدَهما
    (``used = fresh and unit != vwc``) فبقيت ``%`` العاريةُ و``uncalibrated`` تبلغ المُقرِّر
    وترفع الإلحاح. **الحكمُ الآن واحدٌ مشترك** — ``shared.contracts.soil.moisture_policy``
    (SOIL-MOISTURE-ELIGIBILITY-01): ``usable_pct`` يُعطى للمُقرِّر **فقط** حين تكون القراءةُ
    ``decision_eligible`` (جودةٌ ``accepted`` · عمرٌ ضمن سقف
    ``soil_moisture_sensor.max_reading_age_s`` · وحدةٌ مُعلَنة ماءً متاحاً). وغيرُها استشاريّة:
    تبقى معروضةً بوحدتها وعمرها وجودتها وقيودها، ولا ترفع الإلحاح ولا تخفضه.
    """
    from datetime import UTC

    from api.device_registry import get_device_type
    from shared.contracts.soil.moisture_policy import POLICY_VERSION, moisture_eligibility

    if reading is None:
        return {
            "usable_pct": None,
            "soil_moisture_pct": None,
            "soil_moisture_at": None,
            "soil_moisture_unit": None,
            "soil_moisture_unit_kind": None,
            "soil_moisture_quality_status": None,
            "soil_moisture_age_s": None,
            "soil_moisture_freshness": None,
            "soil_moisture_used": False,
            "soil_moisture_limitations": [],
            "soil_moisture_policy_version": POLICY_VERSION,
        }
    observed = reading.recorded_at
    if observed.tzinfo is None:  # timestamptz يصل واعياً؛ الساذجُ يُعامَل UTC صراحةً
        observed = observed.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    age_s = (current - observed).total_seconds()
    max_age_s = (get_device_type("soil_moisture_sensor") or {}).get("max_reading_age_s")
    verdict = moisture_eligibility(
        reading.unit_kind, reading.quality_status, observed, current, max_age_s=max_age_s
    )
    return {
        # المؤهَّلةُ وحدَها تبلغ المُقرِّر؛ الاستشاريّةُ تُعرَض بقيودها ولا تحكم.
        "usable_pct": reading.value_pct if verdict.decision_eligible else None,
        "soil_moisture_pct": reading.value_pct,
        "soil_moisture_at": reading.recorded_at.isoformat(),
        "soil_moisture_unit": reading.unit,
        "soil_moisture_unit_kind": reading.unit_kind,
        "soil_moisture_quality_status": reading.quality_status,
        "soil_moisture_age_s": round(age_s, 1),
        "soil_moisture_freshness": verdict.freshness,
        "soil_moisture_used": verdict.decision_eligible,
        "soil_moisture_limitations": list(verdict.limitations),
        "soil_moisture_policy_version": verdict.policy_version,
    }


def decision_soil_moisture(
    reading: SoilMoistureReading | None, *, now: datetime | None = None
) -> tuple[float | None, str]:
    """``(pct, unit_kind)`` لمستهلكٍ يقرّر (توصية الريّ · قاعدة ``low_moisture``).

    كان مسارُ التنبيهات يمرّر ``value_pct`` بلا عمرٍ ولا جودة — قراءةُ أسبوعٍ أو حسّاسٌ
    غيرُ معايَر يُطلِق «رطوبة منخفضة». القيمةُ هنا هي ``usable_pct`` من الحكم المشترك نفسِه:
    ``None`` لكلّ قراءةٍ غير مؤهّلة، فيسقط المستهلكُ إلى مسار الاحتياج المائيّ.
    """
    soil = irrigation_soil_input(reading, now=now)
    return soil["usable_pct"], soil["soil_moisture_unit_kind"] or UNIT_AVAILABLE_PCT


#: How many readings one day's series carries; the newest are kept and the cut is told.
DAY_SERIES_LIMIT = 512


async def soil_moisture_day(
    conn: Any, tenant_id: str, field_id: str, day: date, *, now: datetime | None = None
) -> dict[str, Any]:
    """The accepted sensor readings of one UTC day that the soil record held when it ended (display
    only, never the input of a decision), and how many others were stored of it and why they are
    left out: a day of unaccepted readings is not a day without readings. A reading corrected later
    is left out as well, for it is known to be wrong; its correction came after the day."""
    now = now or datetime.now(UTC)
    start = datetime.combine(day, time.min, tzinfo=UTC)
    known = start + timedelta(days=1) if day < date.max else now
    rows = await conn.fetch(
        """SELECT * FROM (
             SELECT *, count(*) OVER (PARTITION BY withheld) AS stored,
                    row_number() OVER (PARTITION BY withheld
                                       ORDER BY recorded_at DESC, observation_id) AS place
               FROM (SELECT o.observation_id, o.source_id AS device_id, o.zone_id, o.unit,
                      o.value_json AS value, o.observed_at AS recorded_at, o.received_at,
                      o.depth_from_cm, o.depth_to_cm, o.calibration_id, o.quality_status,
                      o.provenance->>'depth_declared' AS depth_declared,
                      o.provenance->>'channel_id' AS channel_id,
                      CASE WHEN EXISTS (SELECT 1 FROM soil_observation_supersessions s
                                         WHERE s.tenant_id = o.tenant_id
                                           AND s.superseded_observation_id = o.observation_id)
                             THEN 'replaced'
                           WHEN o.received_at >= $4 THEN 'received_after_the_day'
                           WHEN o.quality_status <> 'accepted' OR o.quality_flags <> '[]'::jsonb
                             THEN 'not_accepted'
                           WHEN o.provenance->>'observed_at_source' = 'server_receipt'
                             THEN 'undated'
                      END AS withheld
                 FROM soil_observations o
                WHERE o.tenant_id = $1::uuid AND o.field_id = $2
                  AND o.property = 'soil_moisture' AND o.source_type = 'sensor'
                  AND o.observed_at >= $3 AND o.observed_at < $4 AND o.observed_at <= $5) d) r
            WHERE place <= CASE WHEN withheld IS NULL THEN $6::int ELSE 1 END
            ORDER BY recorded_at, observation_id""",
        tenant_id,
        field_id,
        start,
        known,
        now,
        DAY_SERIES_LIMIT,
    )
    samples: list[dict[str, Any]] = []
    withheld: dict[str, int] = {}
    accepted = 0
    for row in rows:
        if row["withheld"] is not None:
            withheld[row["withheld"]] = row["stored"]
            continue
        accepted = row["stored"]
        reading = pick_latest_soil_moisture([dict(row)])
        if (
            reading is None
            or not reading.unit_declared
            or not all((x or "").strip() for x in (reading.device_id, reading.calibration_id))
        ):
            withheld["incomplete"] = withheld.get("incomplete", 0) + 1
            continue
        samples.append(
            reading.as_dict()
            | {
                "zone_id": row["zone_id"],
                "channel_id": row["channel_id"],
                "received_at": row["received_at"].isoformat(),
            }
        )
    return {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "day": day.isoformat(),
        "samples": samples,
        "withheld": withheld,
        "accepted": accepted,
        "truncated": accepted > DAY_SERIES_LIMIT,
    }
