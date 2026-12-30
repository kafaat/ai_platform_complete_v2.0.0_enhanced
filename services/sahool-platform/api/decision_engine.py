"""
api/decision_engine.py — محرّك القرار الزراعي الموحّد (عقل الحقل)

الطبقة التي تتوّج المنظومة: تربط كلّ الوحدات في تدفّق قرار واحد. بدل أن
يستعلم المزارع عن كلّ وحدة منفصلة، يُدخل موقع حقله وبياناته الأساسيّة فيحصل
على **قرار متكامل**: ماذا يزرع، لماذا، متى، وما المخاطر والخطوات.

التدفّق المنسّق (orchestration):
  الموقع (GPS/محافظة) → الإقليم المناخي → المحاصيل الملائمة
    → فحص ملاءمة الحقل (تربة/ملوحة) → المخاطر الموسميّة
    → الدليل العالمي (للصحراء) → التوصية المرتّبة + الخطوات

هذا ليس وحدةً جديدةً بمعرفة جديدة، بل **منسّق (orchestrator)** يستدعي
الوحدات الموجودة ويجمع مخرجاتها في قرار واحد متماسك. لا يكرّر منطقاً.

⚠ القرار النهائي للمزارع. المحرّك يرتّب الخيارات بشفافيّة (لماذا) لا يفرضها.
كلّ مكوّن يحمل تنويهه. التربة والسوق المحلّي والخبرة الميدانيّة حاسمة.
"""

from __future__ import annotations

import math

from core.thresholds import HIGH_PH_THRESHOLD, SALINITY_MODERATE_ECE

from shared.agronomy.crop_salinity import EC_METHOD_UNKNOWN_AR, is_ece


def decide_for_location(
    location: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    elevation_m: float | None = None,
    soil_ph: float | None = None,
    soil_ec_dsm: float | None = None,
    area_ha: float | None = None,
    soil_ec_method: str | None = None,
) -> dict:
    """قرار زراعي متكامل لحقل من موقعه وبياناته الأساسيّة.

    يُدخل المزارع إمّا اسم محافظة/مديريّة أو إحداثيّات GPS (+ارتفاع)،
    واختياريّاً تربة (pH/EC) ومساحة. يُخرج المحرّك قراراً مرتّباً.
    """
    if area_ha is not None and (not math.isfinite(area_ha) or area_ha <= 0):
        return {"supported": False, "message_ar": "أدخل مساحة موجبة بالهكتار أو اتركها فارغة."}
    if any(
        v is not None and (isinstance(v, bool) or not math.isfinite(v) or v < 0)
        for v in (soil_ph, soil_ec_dsm)
    ) or (soil_ph is not None and soil_ph > 14):
        return {"supported": False, "message_ar": "تحقّق من ملوحة التربة وحموضتها."}
    result: dict = {
        "supported": True,
        "steps_ar": [],
        "evidence_role": "regional_screening",
        "decision": "HOLD",
        "display_only": True,
    }

    # ── الخطوة ١: تحديد الإقليم المناخي ──
    zone_key = None
    if lat is not None and lon is not None:
        from api.geo_zone_locator import locate_field

        loc = locate_field(lat, lon, elevation_m)
        if loc.get("supported"):
            zone_key = loc.get("zone")
            result["location_ar"] = {
                "method": "GPS",
                "governorate_ar": loc.get("governorate_ar"),
                "zone_name_ar": loc.get("zone_name_ar"),
                "climate_ar": loc.get("climate_ar"),
            }
            result["steps_ar"].append("① حُدّد الإقليم من إحداثيّات الحقل")
            if loc.get("multi_zone_warning_ar"):
                result["location_warning_ar"] = loc["multi_zone_warning_ar"]
        else:
            return {"supported": False, "message_ar": loc.get("message_ar")}
    elif location:
        from api.agro_climate_zones import identify_zone_v2

        idz = identify_zone_v2(location, elevation_m)
        if idz.get("supported"):
            zone_key = idz.get("zone")
            result["location_ar"] = {
                "method": "اسم",
                "input_ar": location,
                "zone_name_ar": idz.get("name_ar"),
                "climate_ar": idz.get("climate_ar"),
            }
            result["steps_ar"].append("① حُدّد الإقليم من اسم الموقع")
        else:
            # محافظة متعدّدة الأقاليم تحتاج تحديداً
            return {
                "supported": False,
                "needs_clarification_ar": idz.get("message_ar"),
                "example_districts_ar": idz.get("example_districts_ar"),
            }
    else:
        return {"supported": False, "message_ar": "أدخل موقعاً (اسم محافظة/مديريّة) أو إحداثيّات GPS."}

    if not zone_key:
        return {"supported": False, "message_ar": "تعذّر تحديد الإقليم."}

    # ── الخطوة ٢: المحاصيل الملائمة للإقليم + التنبيه المائي ──
    from api.agro_climate_zones import suited_for_zone

    suited = suited_for_zone(zone_key)
    # Do not keep a contradictory regional example in the headline or explanation.
    # This route lacks root-zone evidence, so defer for sampling rather than reject.
    if soil_ph is not None or (soil_ec_dsm is not None and is_ece(soil_ec_method)):
        from core.season_phenology import resolve_crop_id

        from api.crop_suitability import _governing_limits

        remaining, review = [], []
        for label in suited.get("suited_crops_ar") or []:
            names = label.split(" (", 1)[0].split("/")
            for name in names:
                crop = "date_palm" if name == "النخيل" else resolve_crop_id(name)
                lo, hi, maximum = _governing_limits(crop) if crop else (None, None, None)
                if (
                    soil_ph is not None
                    and lo is not None
                    and hi is not None
                    and not lo <= soil_ph <= hi
                ):
                    review.append(f"{name} بسبب الحموضة")
                elif (
                    soil_ec_dsm is not None
                    and is_ece(soil_ec_method)
                    and maximum is not None
                    and soil_ec_dsm > maximum
                ):
                    review.append(f"{name} بسبب تجاوز ECe حدّ البطاقة {maximum:g} dS/m")
                else:
                    remaining.append(label if len(names) == 1 else name)
        if review:
            suited = {**suited, "suited_crops_ar": remaining}
            result["field_review_ar"] = (
                "عُلّقت من القائمة الإقليمية "
                + "، ".join(review)
                + ". تحقّق من عمق القياس ومنطقة الجذور قبل الحكم النهائي."
            )
    result["suited_crops_ar"] = suited.get("suited_crops_ar")
    result["avoid_ar"] = suited.get("avoid_ar")
    result["water_strategy_ar"] = suited.get("water_note_ar")
    result["rainfed_possible"] = suited["rainfed_possible"]
    result["rainfed_scope"] = suited["rainfed_scope"]
    result["steps_ar"].append("② جُلبت محاصيل الإقليم الملائمة + استراتيجيّة الماء")

    # ── الخطوة ٣: الدليل العالمي (للصحراء الداخليّة فقط) ──
    from api.climate_analogs import analogs_for_zone, strategic_tiers

    analogs = analogs_for_zone(zone_key)
    if analogs.get("applicable"):
        result["global_evidence_ar"] = {
            "regions_ar": analogs.get("analog_regions_ar"),
            "evidence_ar": analogs.get("evidence_ar"),
            "strategic_crops_ar": analogs.get("proven_strategic_crops_ar"),
            "direction_ar": "أمثلة من مناطق أخرى للمقارنة، لا تثبت ملاءمة حقلك.",
            "evidence_role": "context_only",
        }
        # التصنيف الاستراتيجي (أشجار أساسيّة أوّلاً)
        tiers = strategic_tiers()
        result["strategic_tiers_ar"] = {
            t: [c["crop_ar"] for c in crops]
            for t, crops in list(tiers["tiers"].items())[:2]  # أعلى فئتين
        }
        # A regional analogy cannot approve the mix. The independent geometry
        # calculator has no cultivar, hourly chill, soil, water or market evidence.
        result["orchard_note_ar"] = (
            "لا تتوفر أدلة كافية لاقتراح بستان مختلط. تحقّق من مساحة الغرس، "
            "وساعات البرودة في الموقع واحتياج كل صنف، وملوحة التربة ومياه الري وكميتها والسوق."
        )
        result["steps_ar"].append("③ أُرفقت أمثلة من مناطق مشابهة للمقارنة فقط")
        # طبقات الفرص عالية القيمة (للصحراء — موثّقة)
        from api.high_value_crops import list_high_value_crops
        from api.niche_export_crops import list_niche_crops

        _hv = list_high_value_crops()
        result["high_value_opportunities_ar"] = {
            "top_3_ar": _hv.get("top_3_for_jawf_ar"),
            "note_ar": "أمثلة للمقارنة فقط — راجع /high-value-crops للتفصيل.",
        }
        _niche = list_niche_crops()
        result["niche_export_opportunities_ar"] = {
            "top_3_ar": _niche.get("top_opportunities_ar"),
            "yemen_edge_ar": _niche.get("yemen_heritage_edge_ar"),
            "note_ar": "منتجات تصديريّة متخصّصة — راجع /niche-crops للتفصيل.",
        }

    # ── الخطوة ٤: المخاطر الموسميّة + ساعات البرودة ──
    from api.seasonal_risk import chill_hours_estimate, zone_risk_calendar

    risk = zone_risk_calendar(zone_key)
    if risk.get("supported"):
        high_risks = [h["hazard_ar"] for h in risk["hazards"] if h["severity"] == "high"]
        result["seasonal_risks_ar"] = {
            "high_severity_ar": high_risks,
            "advice_ar": risk.get("advice_ar"),
        }
    chill = chill_hours_estimate(zone_key)
    if chill.get("supported"):
        result["chill_hours_ar"] = {
            "estimated": chill["estimated_chill_hours"],
            "threshold_set": chill["threshold_set"],
            "evidence_role": chill["evidence_role"],
            "verdict_ar": chill["verdict_ar"],
        }
    # بيانات طقس فعليّة مرجعيّة (للجوف — من 5 سنوات NASA POWER موثّقة)
    is_jawf = result["location_ar"].get("governorate_ar") == "الجوف" or (
        result["location_ar"].get("input_ar", "").strip() in {"الجوف", "محافظة الجوف"}
    )
    if zone_key == "inland_desert" and is_jawf:
        _ref = _load_jawf_climate_ref()
        if _ref:
            result["actual_climate_data_ar"] = {
                "source_ar": _ref.get("source"),
                "annual_rainfall_mm": _ref.get("annual_rainfall_mm"),
                "heat_stress_days_per_year": _ref.get("heat_stress_days_per_year"),
                "temp_record_ar": f"سُجّل من {_ref.get('temp_min_record')}° إلى "
                f"{_ref.get('temp_max_record')}°م",
                "note_ar": (
                    "مرجع مناخي للجوف (5 سنوات)، لا قياس للحقل. "
                    f"~{_ref.get('heat_stress_days_per_year')} يوم إجهاد حراري/سنة، "
                    "خطّط لتجنّب الإزهار في الذروة."
                ),
            }
    result["steps_ar"].append("④ قُيّمت المخاطر الموسميّة + ساعات البرودة")

    # ── الخطوة ٥: فحص ملاءمة الحقل المحدّد (إن توفّرت التربة) ──
    if soil_ph is not None or soil_ec_dsm is not None:
        result["field_fit_note_ar"] = (
            "بيانات حقلك ("
            + "، ".join(
                v
                for v in (
                    f"pH={soil_ph}" if soil_ph is not None else "",
                    f"EC={soil_ec_dsm} dS/m" if soil_ec_dsm is not None else "",
                )
                if v
            )
            + ") — افحص ملاءمة "
            "محصول محدّد عبر محرّك الملاءمة (crop-suitability) للحصول على "
            "نتيجة كمّيّة. "
        )
        # تنبيه ملوحة مبكّر (عتبة الملوحة المتوسّطة الموحّدة)
        if soil_ec_dsm is not None and soil_ec_dsm >= SALINITY_MODERATE_ECE:
            result["salinity_alert_ar"] = (
                f"⚠ ملوحة التربة تستدعي التحقّق (EC={soil_ec_dsm} dS/m). "
                + (
                    "راجع حدود تحمّل الصنف لملوحة ECe."
                    if is_ece(soil_ec_method)
                    else f"تنبيه احترازي فقط. {EC_METHOD_UNKNOWN_AR}."
                )
            )
        elif soil_ec_dsm is not None and not is_ece(soil_ec_method):
            result["salinity_note_ar"] = f"EC={soil_ec_dsm}: {EC_METHOD_UNKNOWN_AR}."
        if soil_ph is not None and soil_ph >= HIGH_PH_THRESHOLD:
            result["alkalinity_alert_ar"] = (
                f"⚠ قلويّة عالية (pH={soil_ph}) — تثبيت الفوسفور/الحديد/الزنك "
                "محتمل. راجع برنامج التسميد (4R)."
            )
            # إرشاد موثّق من دراسة السنيدار الحكوميّة (نفس ظروف الجوف القلويّة)
            if zone_key == "inland_desert" and is_jawf:
                result["sunaydar_guidance_ar"] = (
                    "مرجع السنيدار بشرق الحزم يصف تربة قلويّة. حدّد الاحتياج إلى العناصر "
                    "بتحليل الحقل قبل اختيار برنامج التسميد."
                )
        result["steps_ar"].append("⑤ فُحصت بيانات التربة (تنبيهات ملوحة/قلويّة)")

    # ── الخطوة ٦: اعتبار المساحة (إن توفّرت) ──
    if area_ha is not None:
        if area_ha < 2:
            scale_ar = "حقل صغير."
        elif area_ha > 50:
            scale_ar = "حقل كبير."
        else:
            scale_ar = "حقل متوسّط."
        result["area_note_ar"] = f"{area_ha} هكتار: {scale_ar}"
        result["steps_ar"].append("⑥ روعيت مساحة الحقل")

    # ── القرار المجمّع ──
    result["decision_summary_ar"] = _build_summary(zone_key, suited, analogs, chill, soil_ec_dsm)
    result["next_actions_ar"] = [
        "افحص ملاءمة محصولك المختار لحقلك (محرّك الملاءمة)",
        "قدّر الجدوى الاقتصاديّة (وحدة الاقتصاد الزراعي)",
        "حدّد موعد الزراعة الأمثل (تقويم الزراعة)",
        "خطّط الإكثار والريّ (الإكثار + ميزان الماء)",
    ]
    result["disclaimer_ar"] = (
        "قرار إرشادي يجمع تحليل المنصّة. القرار النهائي لك — التربة الدقيقة "
        "والسوق المحلّي والخبرة الميدانيّة حاسمة. استشر هيئة البحوث والإرشاد."
    )
    return result


def _build_summary(zone_key, suited, analogs, chill, ec) -> str:
    """يبني ملخّص قرار نصّي متماسك."""
    parts = []
    crops = suited.get("suited_crops_ar") or []
    if crops:
        parts.append(f"مرشّحات إقليمية تحتاج فحص الحقل: {'، '.join(crops[:4])}")
    if analogs.get("applicable"):
        parts.append("الأمثلة من مناطق صحراويّة أخرى للمقارنة فقط")
    if chill.get("supported"):
        parts.append(chill["verdict_ar"].rstrip("."))
    if suited.get("rainfed_possible") is False:
        parts.append("الريّ ضروري عادةً، تحقّق من ميزانية المياه")
    elif suited.get("rainfed_possible") is None:
        parts.append("كفاية المطر غير محسومة")
    if ec is not None and ec >= SALINITY_MODERATE_ECE:
        parts.append("تحقّق من طريقة قياس الملوحة ومقدارها قبل اختيار الصنف")
    return ". ".join(parts) + "."


def _load_jawf_climate_ref() -> dict | None:
    """يحمّل ملخّص طقس الجوف الفعلي المرجعي (5 سنوات NASA POWER)، إن وُجد."""
    import json
    import os

    path = os.path.join(
        os.path.dirname(__file__), "..", "data", "reference", "aljawf_climate_summary.json"
    )
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
