"""
SAHOOL v9.0 — wofost_real.py
══════════════════════════════════════════════════
WOFOST-RUE حقيقي مع Open-Meteo (لا random.gauss):
  ✅ Hargreaves-Samani ET0 من بيانات حقيقية
  ✅ FAO-56 Kc curves بمراحل النمو الفعلية
  ✅ GDD تراكمي من درجات الحرارة الحقيقية
  ✅ Water stress factor فعلي
  ✅ RUE + LAI model من WOFOST-Classic
"""

from __future__ import annotations

import logging
import math
import os
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from shared import open_meteo_policy

logger = logging.getLogger("wofost-real")

# ══════════════════════════════════════════════════════════════
# معاملات المحاصيل الحقيقية (مشتقة من WOFOST crop database + FAO-56 Table 11)
# ══════════════════════════════════════════════════════════════
CROP_PARAMS = {
    "قمح صلب": {
        "tbase": 5.0,  # درجة أساسية للنمو
        "topt": 18.0,  # درجة مثلى
        "tmax_dev": 35.0,  # حد حراري أعلى
        "tsum1": 800,  # GDD للإنبات → الإزهار
        "tsum2": 1200,  # GDD الإزهار → النضج
        "rue": 2.8,  # g DM / MJ PAR (Radiation Use Efficiency)
        "k": 0.52,  # معامل امتصاص الإشعاع
        "hi": 0.40,  # Harvest Index
        "kc_ini": 0.40,
        "kc_mid": 1.15,
        "kc_end": 0.40,
        "l_ini": 20,
        "l_dev": 30,
        "l_mid": 60,
        "l_late": 30,
        "rdmax": 1.2,  # عمق الجذر الأقصى (m)
    },
    "شعير": {
        "tbase": 3.0,
        "topt": 16.0,
        "tmax_dev": 32.0,
        "tsum1": 750,
        "tsum2": 1100,
        "rue": 2.6,
        "k": 0.50,
        "hi": 0.38,
        "kc_ini": 0.30,
        "kc_mid": 1.10,
        "kc_end": 0.35,
        "l_ini": 20,
        "l_dev": 25,
        "l_mid": 55,
        "l_late": 25,
        "rdmax": 1.0,
    },
    "ذرة صفراء": {
        "tbase": 10.0,
        "topt": 28.0,
        "tmax_dev": 40.0,
        "tsum1": 900,
        "tsum2": 1500,
        "rue": 3.5,
        "k": 0.65,
        "hi": 0.45,
        "kc_ini": 0.40,
        "kc_mid": 1.20,
        "kc_end": 0.60,
        "l_ini": 20,
        "l_dev": 35,
        "l_mid": 45,
        "l_late": 30,
        "rdmax": 1.5,
    },
    "طماطم": {
        "tbase": 8.0,
        "topt": 23.0,
        "tmax_dev": 36.0,
        "tsum1": 600,
        "tsum2": 1000,
        "rue": 2.4,
        "k": 0.58,
        "hi": 0.70,
        "kc_ini": 0.60,
        "kc_mid": 1.15,
        "kc_end": 0.80,
        "l_ini": 30,
        "l_dev": 40,
        "l_mid": 45,
        "l_late": 30,
        "rdmax": 1.0,
    },
    "بطاطس": {
        "tbase": 2.0,
        "topt": 17.0,
        "tmax_dev": 30.0,
        "tsum1": 500,
        "tsum2": 900,
        "rue": 3.0,
        "k": 0.55,
        "hi": 0.75,
        "kc_ini": 0.50,
        "kc_mid": 1.10,
        "kc_end": 0.75,
        "l_ini": 25,
        "l_dev": 30,
        "l_mid": 45,
        "l_late": 30,
        "rdmax": 0.8,
    },
    "خضروات": {
        "tbase": 7.0,
        "topt": 20.0,
        "tmax_dev": 35.0,
        "tsum1": 400,
        "tsum2": 700,
        "rue": 2.5,
        "k": 0.60,
        "hi": 0.65,
        "kc_ini": 0.60,
        "kc_mid": 1.05,
        "kc_end": 0.90,
        "l_ini": 20,
        "l_dev": 30,
        "l_mid": 40,
        "l_late": 20,
        "rdmax": 0.7,
    },
}
# The pickers now offer wheat as «قمح». Same table row: this model never told wheats apart.
CROP_PARAMS["قمح"] = CROP_PARAMS["قمح صلب"]

SOIL_PARAMS = {
    "loam": {"fc": 0.30, "wp": 0.12, "ksat": 25},
    "clay_loam": {"fc": 0.36, "wp": 0.20, "ksat": 12},
    "sandy_loam": {"fc": 0.22, "wp": 0.08, "ksat": 55},
    "silt_loam": {"fc": 0.32, "wp": 0.13, "ksat": 18},
}


# ══════════════════════════════════════════════════════════════
# G5: نَسَب الطقس — لا يُسمّى المُستكمَل «مرصوداً»
# ══════════════════════════════════════════════════════════════
# كانت القيم المفقودة تُملأ بثوابت (Tmax 30 · Tmin 15 · إشعاع 15 · ET0 4) والمخرَج
# يقول «حقيقي». الآن: الأيّام الأخيرة الناقصة (تأخّر أرشيف ERA5 ~5 أيّام) تُقَصّ لا
# تُختلَق؛ الفجوات الداخليّة الصغيرة تُستوفى خطّيّاً بين الجارين المرصودين ويُوسَم اليوم
# ``gap_filled``؛ والفجوة الكبيرة رفضٌ مُنمَّط ``WeatherGapError``.
# الحدّان: ≤٣ أيّام متتالية — نظام طقس إجماليّ (موجة حرّ/منخفض) يدوم ٣–٥ أيّام، فاستيفاء
# أطول يُخفي حدثاً كاملاً (أيّام إجهاد حراريّ)؛ و≤١٠٪ من الأيّام — يُبقي المساهمة
# المُستكمَلة في GDD/الكتلة الحيويّة التراكميّة هامشيّة (يوم واحد على الأقلّ للسلاسل القصيرة).
WEATHER_FIELDS = ("tmax", "tmin", "rain_mm", "rad_mj", "et0_mm")
MAX_CONSECUTIVE_GAP_DAYS = 3
MAX_GAP_FILLED_FRACTION = 0.10
GAP_FILL_METHOD = "linear_interpolation"


class WeatherGapError(ValueError):
    """فجوات الطقس المرصود تتجاوز حدّ الاستكمال — لا محاكاة على بيانات مُختلَقة."""

    error_code = "WEATHER_GAPS_EXCEEDED"

    def __init__(self, *, total_days: int, gap_days: int, max_consecutive: int) -> None:
        self.total_days = total_days
        self.gap_days = gap_days
        self.max_consecutive = max_consecutive
        super().__init__(
            f"weather gaps exceed threshold: {gap_days}/{total_days} days missing, "
            f"longest run {max_consecutive} (limits: {MAX_GAP_FILLED_FRACTION:.0%}, "
            f"{MAX_CONSECUTIVE_GAP_DAYS} consecutive)"
        )

    def as_dict(self) -> dict:
        return {
            "source": "insufficient",
            "total_days": self.total_days,
            "gap_days": self.gap_days,
            "max_consecutive_gap_days": self.max_consecutive,
            "thresholds": _gap_thresholds(),
        }


def _gap_thresholds() -> dict:
    return {
        "max_gap_fraction": MAX_GAP_FILLED_FRACTION,
        "max_consecutive_gap_days": MAX_CONSECUTIVE_GAP_DAYS,
    }


def _is_missing(value) -> bool:
    return not isinstance(value, (int, float)) or isinstance(value, bool) or math.isnan(value)


def fill_weather_gaps(records: list[dict]) -> list[dict]:
    """يستوفي الفجوات الصغيرة خطّيّاً ويَسِم كلّ يوم بمصدره؛ يرفض الفجوات الكبيرة.

    يُرجِع نسخاً جديدة، لكلّ يوم ``weather_source`` (``observed`` | ``gap_filled``)
    و``filled_fields``. مُتساوي القوّة (idempotent): يومٌ موسوم ``gap_filled`` يبقى كذلك.
    """
    days = [dict(r) for r in records]
    missing = [{f for f in WEATHER_FIELDS if _is_missing(d.get(f))} for d in days]
    # الذيل الناقص = بيانات لم تصدر بعد (تأخّر الأرشيف) لا فجوة: يُقَصّ ولا يُختلَق.
    while days and missing[-1]:
        days.pop()
        missing.pop()
    if not days:
        return []

    for f in WEATHER_FIELDS:
        observed = [i for i, d in enumerate(days) if f not in missing[i]]
        for i, d in enumerate(days):
            if f not in missing[i]:
                continue
            prev = max((j for j in observed if j < i), default=None)
            nxt = min((j for j in observed if j > i), default=None)
            if prev is None:  # فجوة في الرأس: أقرب جار مرصود (لا جار سابق للاستيفاء)
                d[f] = days[nxt][f]
            else:
                frac = (i - prev) / (nxt - prev)
                d[f] = round(days[prev][f] + frac * (days[nxt][f] - days[prev][f]), 2)

    run = longest = gap_days = 0
    for d, miss in zip(days, missing, strict=True):
        already = d.get("weather_source") == "gap_filled"
        filled = sorted(miss | set(d.get("filled_fields") or ()))
        d["filled_fields"] = filled
        d["weather_source"] = "gap_filled" if (miss or already) else "observed"
        if d["weather_source"] == "gap_filled":
            gap_days += 1
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    allowed = max(1, int(MAX_GAP_FILLED_FRACTION * len(days)))
    if gap_days > allowed or longest > MAX_CONSECUTIVE_GAP_DAYS:
        raise WeatherGapError(total_days=len(days), gap_days=gap_days, max_consecutive=longest)
    return days


# One policy for every Open-Meteo caller (key scope, commercial refusal, log redaction):
# shared/open_meteo_policy.py. This engine reads the environment.
open_meteo_policy.install_log_redaction()


# ══════════════════════════════════════════════════════════════
# OPEN-METEO: جلب بيانات طقس يومية حقيقية
# ══════════════════════════════════════════════════════════════
async def fetch_weather_real(lat: float, lon: float, start: date, end: date) -> list[dict]:
    """Open-Meteo ERA5 + Forecast — الواجهة المجانية بلا مفتاح، لغير التجاري فقط.

    القيم المفقودة لا تُملأ بثوابت (G5): تمرّ على ``fill_weather_gaps`` فتُوسَم أو
    تُرفَض بـ``WeatherGapError``.

    الاستخدام التجاري يحتاج اشتراكاً بمفتاح أو نسخة مستضافة ذاتياً؛ القرار معلق لدى المالك:
    docs/architecture/decisions_pending/OPEN-METEO-COMMERCIAL-TERMS-01.md
    """
    archive_url = open_meteo_policy.env_url(
        "OPEN_METEO_ARCHIVE_URL", "https://archive-api.open-meteo.com/v1/archive"
    ).rstrip("/")
    params: dict[str, Any] = {
        "latitude": lat,
        "longitude": lon,
        "start_date": str(start),
        "end_date": str(end),
        "daily": (
            "temperature_2m_max,temperature_2m_min,precipitation_sum,"
            "shortwave_radiation_sum,et0_fao_evapotranspiration"
        ),
        "timezone": "Asia/Aden",
    }
    params = open_meteo_policy.prepare_params(
        archive_url,
        params,
        api_key=os.getenv("OPEN_METEO_API_KEY", "").strip(),
        commercial_mode=open_meteo_policy.commercial_mode_enabled(
            os.getenv("OPEN_METEO_COMMERCIAL_MODE")
        ),
    )
    url = f"{archive_url}?{urlencode(params)}"
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(url)
            r.raise_for_status()
    except httpx.HTTPError as exc:
        open_meteo_policy.sanitize_httpx_error(exc)
        raise
    d = r.json().get("daily", {})
    result = []

    def _at(key, i):
        # H6 FIX: Open-Meteo قد يُرجع مصفوفات مُسنّنة/null (أرشيف ERA5 متأخّر
        # ~5 أيام). الوصول المباشر d[key][i] كان يرمي KeyError/IndexError.
        # G5: المفقود None لا ثابتاً — يُستوفى ويُوسَم في fill_weather_gaps.
        lst = d.get(key)
        if not isinstance(lst, list) or i >= len(lst):
            return None
        return lst[i]

    for i, dt in enumerate(d.get("time", [])):
        result.append(
            {
                "date": dt,
                "tmax": _at("temperature_2m_max", i),
                "tmin": _at("temperature_2m_min", i),
                "rain_mm": _at("precipitation_sum", i),
                "rad_mj": _at("shortwave_radiation_sum", i),
                "et0_mm": _at("et0_fao_evapotranspiration", i),
            }
        )
    return fill_weather_gaps(result)


# ══════════════════════════════════════════════════════════════
# Hargreaves-Samani ET0 (للأيام التي لا يوفر Open-Meteo قيمة)
# ══════════════════════════════════════════════════════════════
def hargreaves_et0(tmax: float, tmin: float, lat_deg: float, doy: int) -> float:
    """
    ET0 = 0.0023 × (Tmean + 17.8) × √Trange × Ra × 0.408
    من: Allen et al. 1998 (FAO-56), Equation 52

    مصدر الحقيقة الكنسيّ لـET0/Hargreaves (FAO-56) بعد Zero-Legacy:
        services/weather-service/et0.py + services/weather-service/vapor_pressure.py
        (hargreaves_et0_mm, penman_monteith_et0_mm, extraterrestrial_radiation_mj/mm،
         مُختبَرة مقابل FAO-56 في services/weather-service/tests/test_et0.py).
        (كانت سابقاً في core/engines/et0.py في المنصّة — حُذفت بعد ترحيل كلّ
         مستهلكيها لاستهلاك منتج المحرّك؛ Zero-Legacy allowlist=0.)
    هذه نسخة حرفيّة مُتطابقة عمداً، وليست تباعداً. سبب عدم الاستيراد من
    المصدر الكنسيّ: إعادة إنتاج المحاكاة محلياً دون HTTP. هذا الكود داخل shared
    وتصل إليه المنصّة عبر api/routers/simulate.py؛ ليس خارج نطاق تشغيل المنصّة.
    الحارس weather_engine_formula_guard يشمل shared ويثبت AST هذه الدالة وحدها،
    واختبارات test_wofost_hargreaves_matches_canonical تقيس تماثلها مع المالك.
    تبقى النتيجة fallback خاصاً بالمحاكاة، وليست قياساً مرصوداً أو منتج طقس ثانياً.
    ⚠ أيّ تعديل على صيغة Ra أو Hargreaves أدناه يجب أن يُزامَن مع المصدر
      الكنسيّ في محرّك الطقس للحفاظ على تطابق الناتج.
    """
    tmean = (tmax + tmin) / 2
    trange = max(0, tmax - tmin)
    lat = math.radians(lat_deg)

    # الإشعاع الفضائي Ra (Equation 21)
    dr = 1 + 0.033 * math.cos(2 * math.pi / 365 * doy)
    delta = 0.409 * math.sin(2 * math.pi / 365 * doy - 1.39)
    # قصّ وسيط acos إلى [-1, 1] كما في المصدر الكنسيّ (خطوط العرض القطبيّة لا ترمي).
    ws = math.acos(max(-1.0, min(1.0, -math.tan(lat) * math.tan(delta))))
    Ra = (
        (24 * 60 / math.pi)
        * 0.082
        * dr
        * (ws * math.sin(lat) * math.sin(delta) + math.cos(lat) * math.cos(delta) * math.sin(ws))
    )
    et0 = 0.0023 * (tmean + 17.8) * math.sqrt(trange) * Ra * 0.408
    # أرضيّة 0.0 كالمصدر الكنسيّ (hargreaves_et0_mm) — كانت 0.5 فتباعد الناتج عن «النسخة الحرفيّة».
    return max(0.0, round(et0, 2))


# ══════════════════════════════════════════════════════════════
# FAO-56 Kc: معامل المحصول بناءً على يوم الموسم
# ══════════════════════════════════════════════════════════════
def get_kc(day: int, p: dict) -> float:
    """
    Kc curve: ini → dev → mid → late
    من: FAO-56 Table 11 + Figure 25
    """
    l1 = p["l_ini"]
    l2 = p["l_ini"] + p["l_dev"]
    l3 = p["l_ini"] + p["l_dev"] + p["l_mid"]
    total = l3 + p["l_late"]

    if day <= 0:
        return p["kc_ini"]
    elif day <= l1:
        return p["kc_ini"]
    elif day <= l2:
        # Linear interpolation ini → mid
        frac = (day - l1) / (l2 - l1)
        return p["kc_ini"] + frac * (p["kc_mid"] - p["kc_ini"])
    elif day <= l3:
        return p["kc_mid"]
    elif day <= total:
        # Linear interpolation mid → end
        frac = (day - l3) / (p["l_late"])
        return p["kc_mid"] + frac * (p["kc_end"] - p["kc_mid"])
    else:
        return p["kc_end"]


# ══════════════════════════════════════════════════════════════
# بارامترات محقونة من المصدر القانونيّ (بطاقة المحصول + FAO-56)
# ══════════════════════════════════════════════════════════════
WOFOST_BUILTIN_SOURCE = "wofost_builtin"
CROP_CARD_SOURCE = "crop_card"
FAO56_SOURCE = "fao56"


def _apply_injected_parameters(
    cp: dict,
    sp: dict,
    *,
    kc: tuple[float | None, float | None, float | None],
    tbase: float | None,
    theta: tuple[float | None, float | None],
) -> tuple[dict, dict, dict]:
    """يطبّق البارامترات المحقونة على نسختَي الجدولين ويُرجِع مصدر كلّ مجموعة.

    المجموعة إمّا كاملة أو غائبة (لا خلط Kc بطاقةٍ بـKc مدمج داخل المنحنى الواحد)،
    والقيم تُتحقَّق فيزيائيّاً — المحقون غير الصالح ``ValueError`` لا قيمة مُسكَتة.
    """
    source = {
        "kc": WOFOST_BUILTIN_SOURCE,
        "tbase": WOFOST_BUILTIN_SOURCE,
        "soil_water": WOFOST_BUILTIN_SOURCE,
    }
    given_kc = [v is not None for v in kc]
    if any(given_kc):
        if not all(given_kc):
            raise ValueError("kc_ini/kc_mid/kc_end تُحقَن معاً أو لا تُحقَن")
        values = [float(v) for v in kc]  # type: ignore[arg-type]
        if not all(0.0 < v <= 2.0 for v in values):
            raise ValueError(f"Kc محقون خارج المدى الفيزيائيّ (0, 2]: {values}")
        cp["kc_ini"], cp["kc_mid"], cp["kc_end"] = values
        source["kc"] = CROP_CARD_SOURCE
    if tbase is not None:
        t = float(tbase)
        if not -10.0 <= t < cp["topt"]:
            raise ValueError(f"tbase محقون خارج المدى [-10, topt={cp['topt']}): {t}")
        cp["tbase"] = t
        source["tbase"] = CROP_CARD_SOURCE
    fc, wp = theta
    if fc is not None or wp is not None:
        if fc is None or wp is None:
            raise ValueError("theta_fc/theta_wp تُحقَن معاً أو لا تُحقَن")
        fc, wp = float(fc), float(wp)
        if not 0.0 < wp < fc < 1.0:
            raise ValueError(f"θ محقونة غير صالحة (يلزم 0 < θWP < θFC < 1): {fc}, {wp}")
        sp["fc"], sp["wp"] = fc, wp
        source["soil_water"] = FAO56_SOURCE
    return cp, sp, source


# ══════════════════════════════════════════════════════════════
# WOFOST-RUE Core Simulation
# ══════════════════════════════════════════════════════════════
async def simulate_wofost(
    field_id: str,
    crop: str,
    soil_type: str,
    lat: float,
    lon: float,
    planting_date: date,
    area_ha: float = 1.0,
    irrigation: bool = True,
    cfet: float = 1.15,
    irrigation_fraction: float | None = None,
    *,
    kc_ini: float | None = None,
    kc_mid: float | None = None,
    kc_end: float | None = None,
    tbase: float | None = None,
    theta_fc: float | None = None,
    theta_wp: float | None = None,
) -> dict:
    """
    محاكاة WOFOST-RUE كاملة بطقس حقيقي من Open-Meteo.

    cfet: معامل تصحيح التبخّر المحتمل (Correction Factor for ET). WOFOST يقلّل
    التبخّر منهجيّاً في المناطق الجافّة؛ الأبحاث (شبه جافّة مماثلة للجوف) تُوصي
    برفعه إلى 1.15-1.2 (الحدّ الأقصى) لتصحيح هذا التحيّز. الافتراض 1.15 مناسب
    للجوف الجافّ؛ 1.0 للمناخ المعتدل. يُطبَّق: ETc = ET0 · Kc · CFET.

    بارامترات محقونة (اختياريّة، بالاسم فقط): ``kc_ini``/``kc_mid``/``kc_end`` (ثلاثتها
    معاً) و``tbase`` و``theta_fc``/``theta_wp`` (معاً). يحقنها مستدعٍ يملك المصدر القانونيّ
    (المنصّة: بطاقة المحصول + جدول FAO-56) دون أن يستورد ``shared`` شيئاً من المنصّة
    (اتّجاه التبعيّة shared→platform محفوظ). المحقون يحلّ محلّ نسخة ``CROP_PARAMS``/
    ``SOIL_PARAMS`` المدمجة، والمخرَج يُعلن مصدر كلّ مجموعة في ``parameter_source``
    (``crop_card``/``fao56`` حين يُحقَن، ``wofost_builtin`` حين لا يُحقَن).

    المخرجات:
      - GDD التراكمي، LAI، biomass، yield، ETc
      - سلسلة زمنية يومية
      - مؤشرات إجهاد الحرارة والجفاف
    """
    # WOFOST-SCENARIO-IS-DECORATIVE-01: `irrigation` منطقيّة، فـ«تقليل الريّ» لا
    # يمكن التعبير عنه — وكان الموجِّه يُعيد اسم السيناريو صدىً بينما يُشغّل الحالتين
    # نفسيهما. النسبة تجعل الفرق **قابلاً للتنفيذ والقياس**: 1.0 ملء كامل عند
    # الإجهاد (السلوك القائم)، 0.0 بلا ريّ، وما بينهما تقليل حقيقيّ.
    fraction = (
        irrigation_fraction if irrigation_fraction is not None else (1.0 if irrigation else 0.0)
    )
    fraction = min(1.0, max(0.0, float(fraction)))

    # WOFOST-SILENT-PARAM-FALLBACK-01: محصول أو تربة مجهولان كانا يُحسبان كقمح صلب
    # وloam بينما تعيد الاستجابة اسم المستخدم — فتدّعي أنّها تخصّ ما لا تخصّه.
    # الاحتياط باقٍ (لا يكسر مستهلكاً)، لكنّه صار **مُفصَحاً عنه** في المخرَج.
    crop_known = crop in CROP_PARAMS
    soil_known = soil_type in SOIL_PARAMS
    resolved_crop = crop if crop_known else "قمح صلب"
    resolved_soil = soil_type if soil_known else "loam"
    cp = dict(CROP_PARAMS[resolved_crop])
    sp = dict(SOIL_PARAMS[resolved_soil])
    cp, sp, parameter_source = _apply_injected_parameters(
        cp,
        sp,
        kc=(kc_ini, kc_mid, kc_end),
        tbase=tbase,
        theta=(theta_fc, theta_wp),
    )
    if parameter_source["soil_water"] != "wofost_builtin":
        # θFC/θWP محقونان من مصدر يعرف هذا القوام ⇒ الماء الأرضيّ يخصّ المُدخَل لا loam.
        soil_known = True
        resolved_soil = soil_type

    tsum_needed = cp["tsum1"] + cp["tsum2"]
    total_season_days = int(tsum_needed / 8) + 30  # تقدير أولي

    end_date = planting_date + timedelta(days=min(total_season_days, 180))
    end_date = min(end_date, date.today())

    # جلب الطقس الحقيقي — ثمّ نَسَبه (G5). الاستيفاء مُتساوي القوّة، فيُعاد هنا ليغطّي
    # أيّ مصدر طقس (محقون/مُستبدَل) لا يمرّ بـfetch_weather_real.
    try:
        weather = fill_weather_gaps(await fetch_weather_real(lat, lon, planting_date, end_date))
    except WeatherGapError as e:
        logger.warning("WOFOST weather gaps exceed threshold for %s: %s", field_id, e)
        return {
            "error": "فجوات بيانات الطقس المرصود تتجاوز حدّ الاستكمال — لا محاكاة",
            "error_code": WeatherGapError.error_code,
            "weather_provenance": e.as_dict(),
        }
    except Exception as e:
        logger.warning(f"Open-Meteo failed: {e}")
        weather = []

    if not weather:
        return {"error": "فشل جلب بيانات الطقس من Open-Meteo"}

    # ── Simulation Loop ──────────────────────────────────────
    gdd_acc = 0.0
    applied_mm = 0.0
    lai = 0.0
    biomass = 0.0  # g DM / m²
    w_soil = sp["fc"] * cp["rdmax"] * 1000  # mm (initial = field capacity)
    w_fc = sp["fc"] * cp["rdmax"] * 1000
    w_wp = sp["wp"] * cp["rdmax"] * 1000

    stage = "إنبات"
    heat_stress_days = 0
    water_stress_days = 0
    daily_series = []

    for i, day in enumerate(weather):
        doy = planting_date.timetuple().tm_yday + i
        tmax, tmin = day["tmax"], day["tmin"]
        rain = day["rain_mm"]
        rad = day["rad_mj"]
        # SIM-01 (تدقيق 2026-12-05): ET0 مرصود = 0.0 قيمةٌ حقيقيّة لا غياب؛ `or` كان يستبدلها
        # بتقدير Hargreaves مع بقاء weather_source="observed". الغياب وحده (None/NaN) يُستوفى،
        # وfill_weather_gaps يملؤه قبل هنا أصلاً — فالاحتياط يُوسَم صراحةً إن بلغه شيء.
        et0_present = not _is_missing(day.get("et0_mm"))
        et0 = day["et0_mm"] if et0_present else hargreaves_et0(tmax, tmin, lat, doy % 365)
        # Devin on #1773: a present number is not necessarily an observed one.
        # fill_weather_gaps interpolates a missing ET0 and records "et0_mm" in filled_fields,
        # so the label comes from that record; an observed 0.0 stays "observed" (SIM-01).
        if not et0_present:
            et0_method = "hargreaves_fallback"
        elif "et0_mm" in (day.get("filled_fields") or ()):
            et0_method = GAP_FILL_METHOD
        else:
            et0_method = "observed"

        # GDD (Efficiency function — WOFOST)
        tmean = (tmax + tmin) / 2
        gdd = max(0, min(cp["topt"], tmean) - cp["tbase"])
        gdd_acc += gdd

        # مرحلة النمو
        if gdd_acc < cp["tsum1"]:
            stage = "نمو خضري"
        elif gdd_acc < cp["tsum1"] + cp["tsum2"]:
            stage = "إزهار وحبوب"
        else:
            stage = "نضج"
            break  # انتهى الموسم

        # Kc + ETc (FAO-56) + تصحيح المناطق الجافّة (CFET)
        # WOFOST يقلّل التبخّر منهجيّاً في الجافّ؛ CFET يصحّح ذلك (مبرهَن للجوف).
        kc = get_kc(i, cp)
        etc = et0 * kc * cfet

        # إجهاد حراري
        heat_factor = 1.0
        if tmax > cp["tmax_dev"]:
            heat_factor = max(0, 1 - (tmax - cp["tmax_dev"]) / 10)
            heat_stress_days += 1

        # توازن المياه (H7 FIX): المطر يضيف، والمحصول يستهلك ETc **دائماً**،
        # ثمّ الريّ يعيد الملء نحو السعة الحقليّة عند بلوغ عتبة الإجهاد. السابق
        # لم يطرح ETc تحت الريّ إطلاقاً (max(w_wp, w_soil) فقط) ⇒ الاستنزاف
        # لا يُنمذَج وwater_factor يبقى 1.0 ولا يُحسب احتياج ريّ حقيقي.
        w_soil = min(w_fc, w_soil + rain)
        w_soil = w_soil - etc
        if fraction > 0 and w_soil < w_wp * 1.5:
            target = w_soil + fraction * (w_fc - w_soil)
            applied_mm += max(0.0, target - w_soil)  # ما طُبِّق فعلاً، لا ما لزم
            w_soil = target
        w_soil = max(w_wp * 0.5, w_soil)

        # إجهاد مائي
        water_factor = 1.0
        if w_soil < w_wp * 1.5:
            water_factor = max(0.3, (w_soil - w_wp) / (w_wp * 0.5))
            water_stress_days += 1

        # LAI (Beer-Lambert)
        if gdd_acc < cp["tsum1"]:
            lai = min(8.0, gdd_acc / cp["tsum1"] * 5.0 * heat_factor * water_factor)
        else:
            progress_m2 = (gdd_acc - cp["tsum1"]) / cp["tsum2"]
            lai = max(0.5, 5.0 * (1 - progress_m2**0.5) * heat_factor)

        # PAR (Photosynthetically Active Radiation = 0.5 × Rs)
        par = rad * 0.5
        # فاصل الضوء (فريتشمان)
        f_int = 1 - math.exp(-cp["k"] * lai)
        # Biomass اليومي (g DM / m²)
        delta_b = cp["rue"] * par * f_int * heat_factor * water_factor
        biomass += delta_b

        daily_series.append(
            {
                "date": day["date"],
                "gdd": round(gdd, 1),
                "gdd_acc": round(gdd_acc, 1),
                "lai": round(lai, 3),
                "biomass_g_m2": round(biomass, 1),
                "etc_mm": round(etc, 2),
                "et0_mm": round(et0, 2),
                "et0_method": et0_method,
                "kc": round(kc, 3),
                "rain_mm": round(rain, 1),
                "tmax": tmax,
                "tmin": tmin,
                "heat_stress": tmax > cp["tmax_dev"],
                "stage": stage,
                "weather_source": day.get("weather_source", "observed"),
            }
        )

    # ── النتائج النهائية ──────────────────────────────────────
    total_season = len(daily_series)
    progress_pct = round(min(100, gdd_acc / tsum_needed * 100), 1)
    # الموسم يُقصّ عند اليوم (end_date=min(...,today)): محاكاةٌ لم تبلغ النضج لا «حصاد» لها،
    # و«المحصول» عندها كتلةٌ حيويّة جزئيّة × HI لا غلّة موسم. كان harvest_date = الزراعة +
    # الأيّام المُحاكاة فيُعلَن قمحٌ عمره ٤١ يوماً «محصوداً» غداً.
    season_complete = progress_pct >= 100
    simulation_end = planting_date + timedelta(days=total_season)
    harvest_date = simulation_end if season_complete else None

    biomass_kg_ha = biomass * 10  # g/m² → kg/ha
    yield_kg_ha = biomass_kg_ha * cp["hi"]
    yield_t_ha = yield_kg_ha / 1000

    total_etc = sum(d["etc_mm"] for d in daily_series)
    total_rain = sum(d["rain_mm"] for d in daily_series)
    total_irrigation = (
        max(0, total_etc - total_rain) if not irrigation else max(0, total_etc - total_rain) * 1.1
    )

    # An evapotranspiration depth of 1 mm over 1 ha is 10 m³.
    water_productivity = yield_kg_ha / (total_etc * 10) if total_etc > 0 else 0.0

    # G5: نَسَب الأيّام المُحاكاة فعلاً — المُستكمَل يُعدّ ويُسمّى، لا يُدمَج في «حقيقي».
    gap_dates = [d["date"] for d in daily_series if d["weather_source"] == "gap_filled"]
    weather_provenance = {
        "source": "observed+gap_filled" if gap_dates else "observed",
        "observed_days": total_season - len(gap_dates),
        "gap_filled_days": len(gap_dates),
        "gap_filled_dates": gap_dates,
        "fill_method": GAP_FILL_METHOD if gap_dates else None,
        "last_weather_date": daily_series[-1]["date"] if daily_series else None,
        "thresholds": _gap_thresholds(),
    }
    data_source = "Open-Meteo (حقيقي — الواجهة المجانية لغير التجاري فقط)"
    if gap_dates:
        data_source = (
            f"Open-Meteo (مرصود + {len(gap_dates)} يوماً مُستكمَلاً بالاستيفاء الخطّيّ — "
            "الواجهة المجانية لغير التجاري فقط)"
        )

    return {
        "field_id": field_id,
        "crop": crop,
        "soil_type": soil_type,
        "resolved_crop": resolved_crop,
        "resolved_soil_type": resolved_soil,
        "parameter_resolution": {
            "crop_known": crop_known,
            "soil_type_known": soil_known,
            "degraded": not (crop_known and soil_known),
        },
        # مصدر كلّ مجموعة بارامترات زراعيّة: محقون من المصدر القانونيّ أم نسخة WOFOST المدمجة.
        "parameter_source": parameter_source,
        "parameters_used": {
            "kc_ini": cp["kc_ini"],
            "kc_mid": cp["kc_mid"],
            "kc_end": cp["kc_end"],
            "tbase": cp["tbase"],
            "theta_fc": sp["fc"],
            "theta_wp": sp["wp"],
        },
        "planting_date": planting_date.isoformat(),
        "harvest_date": harvest_date.isoformat() if harvest_date else None,
        "simulation_end_date": simulation_end.isoformat(),
        "season_days": total_season,
        # تسمية دور النموذج: RUE مبسّط غير معايَر على تجارب محليّة — للفرز لا للتنبّؤ بالغلّة.
        "simulated": True,
        "calibrated": False,
        "model_role": "screening_only",
        "season_complete": season_complete,
        "simulation": {
            "gdd_accumulated": round(gdd_acc, 1),
            "gdd_total_needed": tsum_needed,
            "progress_pct": progress_pct,
            "season_complete": season_complete,
            # yield_t_ha قبل النضج = كتلةٌ حيويّة جزئيّة × HI، لا غلّة موسم.
            "yield_basis": "maturity" if season_complete else "partial_biomass_x_hi",
            "lai_max": round(max((d["lai"] for d in daily_series), default=0), 3),
            "biomass_kg_ha": round(biomass_kg_ha, 1),
            "yield_kg_ha": round(yield_kg_ha, 1),
            "yield_t_ha": round(yield_t_ha, 3),
            "total_yield_t": round(yield_t_ha * area_ha, 1),
        },
        "water_balance": {
            "total_etc_mm": round(total_etc, 1),
            "cfet_applied": cfet,
            "total_rain_mm": round(total_rain, 1),
            "irrigation_needed_mm": round(total_irrigation, 1),
            # الماء **المُطبَّق فعلاً** — مُراكَم في الحلقة بلا أيّ معامل. وهو المقدار
            # الوحيد القابل للطرح بين سيناريوهين؛ `irrigation_needed_mm` يخلط ماءً
            # مطبَّقاً بعجزٍ لم يُسدَّ بحسب فرع `irrigation`، فطرحه بلا معنى.
            "irrigation_applied_mm": round(applied_mm, 1),
            "irrigation_fraction": fraction,
            "water_productivity_kg_m3": round(water_productivity, 2),
        },
        "stress": {
            "heat_stress_days": heat_stress_days,
            "water_stress_days": water_stress_days,
            "heat_stress_index": round(heat_stress_days / max(1, total_season), 3),
        },
        "phenology": {
            "vegetative_days": cp["l_ini"] + cp["l_dev"],
            "flowering_days": cp["l_mid"],
            "maturity_days": cp["l_late"],
            "total_days": cp["l_ini"] + cp["l_dev"] + cp["l_mid"] + cp["l_late"],
        },
        "daily_series": daily_series,
        "model": "WOFOST-RUE + FAO-56 + Open-Meteo ERA5",
        # الواجهة المجانية لغير التجاري فقط — OPEN-METEO-COMMERCIAL-TERMS-01.
        "data_source": data_source,
        "weather_provenance": weather_provenance,
    }
