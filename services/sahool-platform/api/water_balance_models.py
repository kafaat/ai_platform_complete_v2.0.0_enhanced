"""api/water_balance_models.py — نموذج طلب «ميزان الماء» (FAO-56 Water Balance)
==============================================================================
شريحة من تفكيك ``api/main.py`` (البند B1): استُخرج ``WaterBalanceRequest`` حرفيّاً
من ``main.py`` إلى وحدته الخاصّة ليستورده الموجِّه ``api/routers/water_balance.py``
مباشرةً (لا عبر ``api.main``)، تقليلاً لحجم ``main.py`` ولفكّ الارتباط الدائريّ.

يعتمد على pydantic والأنواع المعياريّة وحدود NDVI في ``api.evidence_policy`` فقط.
"""

from __future__ import annotations

from pydantic import StrictFloat, StrictInt, field_validator

from api.evidence_policy import RequestNdvi
from shared.agronomy.numeric_validation import FiniteInteger, FiniteNumber, FiniteNumericInput
from shared.weather_input_contract import Et0WeatherInput


class WaterBalanceRequest(FiniteNumericInput, Et0WeatherInput):
    crop: str
    stage: str = "mid"  # initial|development|mid|late
    t_min_c: StrictFloat
    t_max_c: StrictFloat
    # Absent ⇒ None ⇒ 503 WEATHER_PRECIPITATION_INCOMPLETE (as the irrigation recommendation):
    # an omitted rain is not a measured zero that raises the irrigation need.
    rain_mm: FiniteNumber | None = None
    ndvi: RequestNdvi | None = None  # إن توفّر ⇒ Kc ديناميكيّ من الغطاء (وإلّا ثابت بالمرحلة)
    forecast_rain_mm: FiniteNumber | None = None  # مطر متوقّع خلال النافذة ⇒ تأجيل (لا خصم كمّيّة)
    forecast_window_days: FiniteInteger = 3
    forecast_confidence: FiniteNumber = 1.0  # احتماليّة التنبّؤ [0,1] — تُضرب في المطر المتوقّع
    forecast_infiltration: FiniteNumber = 0.7  # عامل ترشّح المطر للجذور [0,1]
    # Keep the caller's type boundary: bool/string must not become a numeric
    # weather observation before the strict weather-service contract sees it.
    solar_rad_mj_m2: StrictFloat | None = None
    rh_mean_pct: StrictFloat | None = None
    wind_2m_ms: StrictFloat | None = None
    # Absent ⇒ None: elevation is declared missing by the engine (degraded); latitude is a
    # declared, degraded regional assumption (``resolve_latitude``), never silent defaults.
    latitude_deg: StrictFloat | None = None
    elevation_m: StrictFloat | None = None
    # لا يوم سنة ثابتاً (كان 100 = أوائل أبريل لكلّ طلب): الغياب ⇒ ``resolve_day_of_year`` من
    # التاريخ الفعليّ ويُعلَن ``day_of_year_source`` في المخرَج (G15).
    day_of_year: StrictInt | None = None
    # ── تحليل الملوحة (اختياريّ) — يُفعّل مسار الملوحة تلقائيّاً عند توفّر تحليل موثوق ──
    # صدق: غيابها ⇒ حساب بلا ملوحة (السلوك القائم تماماً). توفّرها ⇒ يقرّر salinity_policy
    # تلقائيّاً (ECe/ECw حديثة <365 يوم + ثقة ≥0.8، أو ECe>2/ECw>1.5/محصول حسّاس).
    soil_ece: FiniteNumber | None = None  # ملوحة مستخلَص عجينة الإشباع (dS/m) — من تحليل تربة مخبريّ
    water_ecw: FiniteNumber | None = None  # توصيل كهربائيّ لمياه الريّ (dS/m) — من تحليل ماء مخبريّ
    analysis_age_days: FiniteInteger | None = None  # عمر أحدث تحليل (يوم) — الحداثة شرط للتفعيل
    analysis_confidence: FiniteNumber | None = None  # ثقة التحليل [0,1] — ≥0.8 شرط للتفعيل
    crop_sensitive: bool = False  # محصول حسّاس جدّاً للملوحة (حمضيّات/عنب/فستق)
    saline_region: bool = False  # حقل في منطقة معروفة بالملوحة (للتنبيه عند البيانات القديمة)
    # Leaching is planned only on a draining field with a known efficiency (as the irrigation
    # recommendation): absent ⇒ no leaching fraction, and the response names why.
    drainage: str | None = None  # fast|medium|slow
    irrigation_efficiency: FiniteNumber | None = None  # fraction in (0, 1], never a percentage

    @field_validator("irrigation_efficiency", mode="before")
    @classmethod
    def _efficiency_is_a_fraction(cls, value):
        from api.irrigation_recommendation_policy import validate_irrigation_efficiency

        return validate_irrigation_efficiency(value)
