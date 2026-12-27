"""
services/sahool-platform/api/prescriptions.py — Variable Rate Prescriptions

المرجع:
  FieldView Quick Start Guide:
    - Seed Scripting
    - Fertility Scripts (N/P/K + lime)
    - Crop Protection Plans
    - Enhanced Scripting
    - Easy Export (Shapefile/CSV)

كيف يختلف منهجنا عن FieldView:
  FieldView يبني على "أكثر من مليون قطعة تجريبيّة" — لا يوجد في اليمن.
  بدلاً منه: zone-based recipes من:
    ١. تحاليل التربة المختبريّة (lab samples حقيقيّة)
    ٢. NDVI zones (high/med/low من الأقمار)
    ٣. Soil texture + depth (من SoilFormScreen)
    ٤. Crop water/nutrient requirements (موسوعة كتب زراعيّة)

النتيجة: 5 zones × 3 inputs (seed/N/P/K) = prescription map.

ملاحظة منهجيّة (صادقة):
  هذا ليس "AI prescriptions". هذه قواعد agronomic + lab data + remote sensing.
  لا نحتاج ML model لتقول "المنطقة الأفقر تحتاج نيتروجين أكثر" — هذه قاعدة
  زراعيّة مُؤسَّسة منذ ١٠٠ سنة. الـAI زيادة لاحقة، ليست الأساس.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC
from enum import Enum

from shared.agronomy.crop_salinity import ECE_METHODS

logger = logging.getLogger(__name__)


# ─── Types ──────────────────────────────────────────────────────


class PrescriptionType(str, Enum):
    SEED = "seed"
    NITROGEN = "nitrogen"
    PHOSPHORUS = "phosphorus"
    POTASSIUM = "potassium"
    LIME = "lime"
    HERBICIDE = "herbicide"
    FUNGICIDE = "fungicide"
    INSECTICIDE = "insecticide"


class ZoneClass(str, Enum):
    """Zone classification based on NDVI + soil indicators."""

    LOW = "low"  # NDVI < 0.4، تربة فقيرة
    MEDIUM = "medium"  # NDVI 0.4-0.6، متوسّط
    HIGH = "high"  # NDVI > 0.6، خصب
    PROBLEM = "problem"  # ملوحة عالية أو pH متطرّف


@dataclass
class ZoneCharacteristics:
    """ما نعرفه عن zone واحدة."""

    zone_id: str
    zone_class: ZoneClass
    area_ha: float
    ndvi_mean: float | None = None
    soil_ph: float | None = None
    soil_ec: float | None = None  # ملوحة dS/m
    soil_om: float | None = None  # عضويّة %
    soil_n_ppm: float | None = None
    # What ``soil_n_ppm`` measured: nitrate_n | mineral_n | total_n | None.
    soil_n_form: str | None = None
    # How ``soil_ec`` was measured: saturated_paste (ECe) | soil_water_1_5 | … | None.
    soil_ec_method: str | None = None
    soil_p_ppm: float | None = None
    soil_k_ppm: float | None = None
    soil_texture: str | None = None  # "sandy", "loamy", "clayey"
    soil_depth_cm: int | None = None


@dataclass
class ZonePrescription:
    """التطبيق الموصى به لكل zone."""

    zone_id: str
    rate: float  # kg/ha أو seeds/m²
    unit: str  # "kg/ha", "seeds/m2", "L/ha"
    confidence: float | None  # 0-1 — None حين لا مرجعَ مُتحقَّقاً تُقاس عليه الثقة
    rationale_ar: str  # لماذا هذه القيمة بالعربيّة
    rationale_en: str
    warnings: list[str] = field(default_factory=list)


@dataclass
class Prescription:
    """الوصفة الكاملة لحقل."""

    field_id: str
    prescription_type: PrescriptionType
    crop: str  # "wheat", "tomato", إلخ
    season_id: str
    zones: list[ZonePrescription]
    total_amount: float  # إجمالي كل الـzones
    total_amount_unit: str
    average_rate: float
    created_at: str
    notes_ar: str = ""
    # صدق الجرعة: أساسُ المعدّل، وهل هي سلطةٌ للتنفيذ، وهل تلزمها مراجعة مهندس زراعيّ.
    rate_basis: str | None = None
    authoritative: bool | None = None
    requires_agronomist_review: bool | None = None


# ─── Knowledge Base (agronomic rules) ───────────────────────────

# مرجع: FAO + الكتب الزراعيّة اليمنيّة + EUROSTAT
# الجرعات: kg/ha من النيتروجين الفعّال (N)
# ⚠ UNVALIDATED DEFAULT — needs agronomist review (جلسة التصحيح الذاتي)
# القيم أدناه تقديريّة ومنطقيّة لكنّها لم تُتحقَّق من مصدر علمي/ميداني موثَّق.
# يجب مراجعتها مع مهندس زراعي يمني قبل الاعتماد عليها في قرارات حقيقيّة.
# Soil-N forms that are plant-available and may be deducted from an N rate.
AVAILABLE_SOIL_N_FORMS = frozenset({"nitrate_n", "mineral_n"})
# EC extraction methods the salinity thresholds here are written for (ECe).
SOIL_ECE_METHODS = ECE_METHODS

CROP_BASE_NITROGEN = {
    "wheat": {"low": 80, "medium": 120, "high": 150},
    "barley": {"low": 60, "medium": 90, "high": 110},
    "corn": {"low": 120, "medium": 180, "high": 220},
    "tomato": {"low": 150, "medium": 200, "high": 250},
    "potato": {"low": 120, "medium": 160, "high": 200},
    "onion": {"low": 100, "medium": 130, "high": 160},
    "cotton": {"low": 100, "medium": 140, "high": 180},
    "alfalfa": {"low": 30, "medium": 50, "high": 60},
    "sorghum": {"low": 60, "medium": 90, "high": 120},
}

# Phosphorus (P2O5 kg/ha)
CROP_BASE_PHOSPHORUS = {
    "wheat": {"low": 60, "medium": 80, "high": 100},
    "tomato": {"low": 100, "medium": 140, "high": 180},
    "corn": {"low": 70, "medium": 100, "high": 130},
    "alfalfa": {"low": 80, "medium": 120, "high": 150},
}

# Potassium (K2O kg/ha)
CROP_BASE_POTASSIUM = {
    "wheat": {"low": 40, "medium": 60, "high": 80},
    "tomato": {"low": 150, "medium": 200, "high": 280},
    "corn": {"low": 60, "medium": 90, "high": 120},
}

# Seeding rates (seeds/m² لمعظم الحبوب، plants/m² للخضار)
CROP_BASE_SEEDING = {
    "wheat": {"low": 350, "medium": 450, "high": 550},  # seeds/m²
    "barley": {"low": 300, "medium": 400, "high": 500},
    "corn": {"low": 5, "medium": 7, "high": 9},  # plants/m²
    "tomato": {"low": 2.5, "medium": 3, "high": 3.5},
    "sorghum": {"low": 12, "medium": 18, "high": 24},
}


# ─── Generators ─────────────────────────────────────────────────


class PrescriptionGenerator:
    """يولّد prescriptions zone-based."""

    def __init__(self):
        pass

    def generate_nitrogen(
        self,
        field_id: str,
        season_id: str,
        crop: str,
        zones: list[ZoneCharacteristics],
    ) -> Prescription:
        """N prescription حسب الزون + tests."""
        crop = crop.lower()
        base_rates = CROP_BASE_NITROGEN.get(crop)
        if not base_rates:
            raise ValueError(f"crop '{crop}' not in knowledge base for nitrogen")

        zone_rxs: list[ZonePrescription] = []
        total_n = 0.0

        for zone in zones:
            # NDVI مؤشّرٌ تشخيصيّ لا يحدّد جرعة: صنفُ الجرعة هو الصنف المُعلَن للزون فقط.
            # كان ``_zone_to_class`` يُحوّل NDVI < 0.4 / > 0.65 مباشرةً إلى معدّل N أدنى/أعلى،
            # أي أنّ مؤشّر الأقمار وحده كان يختار الجرعة (وNDVI من مسار Element84 محجوبٌ
            # لعيوب NoData والمحاذاة). يبقى اقتراحُه ظاهراً تحذيراً لا معدّلاً.
            zclass = zone.zone_class
            ndvi_class = self._zone_to_class(zone)
            # PROBLEM zone: تبدأ من "low" rate ثمّ تتعدّل
            base_key = zclass.value if zclass.value in base_rates else "low"
            base = base_rates[base_key]
            rate = float(base)
            warnings: list[str] = []
            adjustments: list[str] = []
            if ndvi_class != zclass:
                warnings.append(
                    f"NDVI ({zone.ndvi_mean}) يقترح صنف «{ndvi_class.value}» — تشخيصيّ: لم يُغيّر "
                    "الجرعة. ثبّت صنف الزون بتحليل تربة أو معاينة قبل تعديل المعدّل."
                )
            # لا ثقةَ رقميّة: جدولُ المعدّلات الأساسيّ غير مُتحقَّق (UNVALIDATED DEFAULT)،
            # فرقمُ 0.75/0.90 كان ثقةً مختلَقة فوق أساسٍ لم يُراجَع.
            confidence = None

            # تعديل ١: لو لدينا N test (لاب) — يُخصَم فقط إن كان N متاحاً مُعلَناً.
            # 900 mg/kg N كلّيّ (٠٫٠٩٪) كان يُقرأ «متاحاً» ٣٦٠٠ kg/ha فتهبط الجرعة إلى ٢٠.
            if zone.soil_n_ppm is not None and zone.soil_n_form in AVAILABLE_SOIL_N_FORMS:
                # Rule of thumb: 1 ppm N ≈ 4 kg/ha في top 30cm
                existing_n_kg = zone.soil_n_ppm * 4.0
                required_total = base + 30  # crop need + buffer
                rate = max(20, required_total - existing_n_kg)
                adjustments.append(f"خُصِم ٤×{zone.soil_n_ppm}={existing_n_kg:.0f} kg/ha من الفحص")
            elif zone.soil_n_ppm is not None:
                warnings.append(
                    f"فحص N ({zone.soil_n_ppm} mg/kg) شكله "
                    f"«{zone.soil_n_form or 'غير مُعلَن'}»: لم يُخصَم من الجرعة. يُخصَم فقط "
                    "N النتراتيّ أو المعدنيّ المُعلَن (soil_n_form=nitrate_n|mineral_n)؛ "
                    "N الكلّيّ ليس متاحاً للنبات."
                )

            # تعديل ٢: لو منطقة "problem" (ملوحة)، خفّض — فقط بـECe مُعلَن.
            if zone.zone_class == ZoneClass.PROBLEM and zone.soil_ec and zone.soil_ec > 4.0:
                if zone.soil_ec_method in SOIL_ECE_METHODS:
                    rate *= 0.7
                    warnings.append(f"خُفّض ٣٠٪ بسبب ملوحة عالية ({zone.soil_ec} dS/m)")
                else:
                    warnings.append(
                        f"EC {zone.soil_ec} dS/m بطريقة «{zone.soil_ec_method or 'غير مُعلَنة'}»: "
                        "لم تُخفَّض الجرعة. عتبة ٤ dS/m تخصّ ECe (عجينة مشبعة، "
                        "soil_ec_method=saturated_paste)."
                    )

            # تعديل ٣: لو OM عالٍ، خفّض
            if zone.soil_om and zone.soil_om > 3.0:
                rate *= 0.85
                adjustments.append(f"خُفّض ١٥٪ بسبب مادّة عضويّة عالية ({zone.soil_om}%)")

            # تعديل ٤: تربة رمليّة → split application warning
            if zone.soil_texture == "sandy":
                warnings.append("تربة رمليّة: قسّم الجرعة على ٢-٣ مرّات لتجنّب الـleaching")

            rate = round(rate, 1)
            total_n += rate * zone.area_ha

            rationale_parts = [f"محصول {crop} في منطقة {zclass.value}: أساس {base} kg/ha"]
            rationale_parts.extend(adjustments)

            zone_rxs.append(
                ZonePrescription(
                    zone_id=zone.zone_id,
                    rate=rate,
                    unit="kg/ha (N)",
                    confidence=confidence,
                    rationale_ar=" · ".join(rationale_parts),
                    rationale_en=f"crop:{crop} zone:{zclass.value}",
                    warnings=warnings,
                )
            )

        return Prescription(
            field_id=field_id,
            prescription_type=PrescriptionType.NITROGEN,
            crop=crop,
            season_id=season_id,
            zones=zone_rxs,
            total_amount=round(total_n, 1),
            total_amount_unit="kg N",
            # M1 FIX: احرس المساحة الكليّة لا مجرّد وجود zones — مناطق بمساحة 0 تقسم على صفر.
            average_rate=round(total_n / _total_area, 1)
            if (_total_area := sum(z.area_ha for z in zones)) > 0
            else 0,
            created_at=_now_iso(),
            notes_ar=(
                "مسوّدة غير مُتحقَّقة: المعدّلات من جدول افتراضيّ لم يُراجعه مهندس زراعيّ "
                "(UNVALIDATED DEFAULT) — ليست جرعةً للتنفيذ. NDVI تشخيصيّ لا يحدّد الجرعة. "
                "راجع الـzones وتحاليل التربة الحديثة قبل أيّ تطبيق."
            ),
            rate_basis="unvalidated_default_table",
            authoritative=False,
            requires_agronomist_review=True,
        )

    def generate_seeding(
        self,
        field_id: str,
        season_id: str,
        crop: str,
        zones: list[ZoneCharacteristics],
    ) -> Prescription:
        """Seeding rate (variable seeding) — أعلى في الـzones الخصبة."""
        crop = crop.lower()
        base_rates = CROP_BASE_SEEDING.get(crop)
        if not base_rates:
            raise ValueError(f"crop '{crop}' not in knowledge base for seeding")

        zone_rxs: list[ZonePrescription] = []
        total = 0.0

        for zone in zones:
            zclass = self._zone_to_class(zone)
            base_key = zclass.value if zclass.value in base_rates else "low"
            base = base_rates[base_key]
            rate = float(base)
            warnings: list[str] = []

            # تعديل: shallow soil → خفّض
            if zone.soil_depth_cm and zone.soil_depth_cm < 30:
                rate *= 0.8
                warnings.append("تربة ضحلة: خُفّضت الكثافة ٢٠٪")

            # تعديل: تربة طينيّة ثقيلة → خفّض قليلاً
            if zone.soil_texture == "clayey":
                rate *= 0.92

            rate = round(rate, 2)
            zone_rxs.append(
                ZonePrescription(
                    zone_id=zone.zone_id,
                    rate=rate,
                    unit="seeds/m²" if crop in {"wheat", "barley"} else "plants/m²",
                    confidence=0.78,
                    rationale_ar=f"محصول {crop}، منطقة {zclass.value}",
                    rationale_en=f"{crop}/{zclass.value}",
                    warnings=warnings,
                )
            )
            total += rate * zone.area_ha * 10000  # m² → ha

        return Prescription(
            field_id=field_id,
            prescription_type=PrescriptionType.SEED,
            crop=crop,
            season_id=season_id,
            zones=zone_rxs,
            total_amount=round(total, 0),
            total_amount_unit="seeds",
            # M1 FIX: احرس المساحة الكليّة (مناطق بمساحة 0 ⇒ قسمة على صفر).
            average_rate=round(total / (_area_m2), 2)
            if (_area_m2 := sum(z.area_ha for z in zones) * 10000) > 0
            else 0,
            created_at=_now_iso(),
            notes_ar="كثافة بذر متغيّرة. الـzones الخصبة تستوعب كثافة أعلى.",
        )

    def _zone_to_class(self, zone: ZoneCharacteristics) -> ZoneClass:
        """Decision: ما تصنيف هذه الـzone؟"""
        # explicit override
        if zone.zone_class != ZoneClass.MEDIUM:
            return zone.zone_class

        # infer من NDVI لو متوفّر
        if zone.ndvi_mean is not None:
            if zone.ndvi_mean < 0.4:
                return ZoneClass.LOW
            elif zone.ndvi_mean > 0.65:
                return ZoneClass.HIGH

        # problem detection (EC only as a declared ECe: the 4 dS/m threshold is ECe)
        if zone.soil_ec and zone.soil_ec > 4.0 and zone.soil_ec_method in SOIL_ECE_METHODS:
            return ZoneClass.PROBLEM
        if zone.soil_ph and (zone.soil_ph < 5.5 or zone.soil_ph > 8.5):
            return ZoneClass.PROBLEM

        return ZoneClass.MEDIUM


def _now_iso() -> str:
    from datetime import datetime

    return datetime.now(UTC).isoformat()


# ─── Export to CSV / Shapefile (FieldView "Easy Export") ────────


def prescription_to_csv(prescription: Prescription) -> str:
    """تحويل لـCSV قابل للتحميل لمعدّات الـapplicator."""
    lines = [
        f"# SAHOOL Prescription · {prescription.prescription_type.value}",
        f"# Field: {prescription.field_id}",
        f"# Crop: {prescription.crop}",
        f"# Season: {prescription.season_id}",
        f"# Generated: {prescription.created_at}",
        f"# Total: {prescription.total_amount} {prescription.total_amount_unit}",
        "",
        "zone_id,rate,unit,confidence,rationale_en",
    ]
    for z in prescription.zones:
        # CSV-safe (no commas in rationale)
        rationale = z.rationale_en.replace(",", ";")
        conf = "" if z.confidence is None else z.confidence
        lines.append(f"{z.zone_id},{z.rate},{z.unit},{conf},{rationale}")
    return "\n".join(lines)


def prescription_to_dict(prescription: Prescription) -> dict:
    """JSON-friendly dict (للـAPI response)."""
    return {
        "field_id": prescription.field_id,
        "prescription_type": prescription.prescription_type.value,
        "crop": prescription.crop,
        "season_id": prescription.season_id,
        "total_amount": prescription.total_amount,
        "total_amount_unit": prescription.total_amount_unit,
        "average_rate": prescription.average_rate,
        "created_at": prescription.created_at,
        "notes_ar": prescription.notes_ar,
        "rate_basis": prescription.rate_basis,
        "authoritative": prescription.authoritative,
        "requires_agronomist_review": prescription.requires_agronomist_review,
        "zones": [
            {
                "zone_id": z.zone_id,
                "rate": z.rate,
                "unit": z.unit,
                "confidence": z.confidence,
                "rationale_ar": z.rationale_ar,
                "warnings": z.warnings,
            }
            for z in prescription.zones
        ],
    }
