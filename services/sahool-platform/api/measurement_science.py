"""Read-only calculations from the same selected facts as the recommendations.

No output enriches the decision inputs, dispatches an action or books water.
A missing prerequisite belongs only to the calculation that consumes it.
"""

from core.canonical_field_state import DecisionScopeMismatch
from core.crop_cards.loader import load_crop_card
from core.engines import fao56
from core.measurement_catalog import normalize_values
from core.season_phenology import resolve_crop_id, stage_kc

from api.station_reference import station_reference
from api.water_ledger_compute import irrigation_mm_from_volume
from shared.soil_texture import usda_texture_class

_LABELS = {
    "station_et0": "البخر والنتح المرجعي للمحطة · FAO-56",
    "crop_etc": "البخر والنتح القياسي للمحصول",
    "soil_water_capacity": "السعة المائية التقديرية حسب قوام التربة",
    "irrigation_depth": "عمق الري المكافئ لعملية واحدة",
}


def _analysis(engine, status, inputs, note, outputs=(), *, missing=()):
    return {
        "engine": engine,
        "label_ar": _LABELS[engine],
        "status": status,
        "inputs": list(inputs),
        "missing": list(missing),
        "note_ar": note,
        "outputs": list(outputs),
    }


def _output(key, label_ar, value, unit):
    return {"key": key, "label_ar": label_ar, "value": value, "unit": unit}


def _measurement(observed, code, unit):
    fact = observed.get(code)
    if not fact or fact.get("unit") != unit or fact.get("source") not in {"manual", "auto"}:
        return None
    try:
        return normalize_values(code, fact["values"])["value"]
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None


def _owner(observed, code, unit):
    fact = observed.get(code, {})
    if fact.get("source") == "owner" and fact.get("unit") == unit:
        return fact.get("values") or {}
    return {}


def _weather(status, pm, observed):
    inputs = ["C1", "C4"]
    if not pm:
        notes = {
            "missing": "يلزم تقرير يومي موقّع يجمع الحرارة والإشعاع ومتوسطي الرطوبة والرياح عند مترين، مع موقع وارتفاع وربط C4 معتمد.",
            "invalid": "تعذّرت مطابقة اليوم أو المحطة أو القياسات أو شهادة المعايرة مع التقرير المعتمد.",
            "disabled": "يتطلب حساب المحطة تفعيل الوضع الآلي لقنوات الطقس C1 إلى C4.",
            "unavailable": "تعذّر الوصول إلى مصدر قياسات المحطة.",
        }
        return _analysis(
            "station_et0",
            status,
            inputs,
            notes[status],
            missing=[code for code in inputs if code not in observed],
        )
    return _analysis(
        "station_et0",
        "available",
        inputs,
        "بِنمان–مونتيث لآخر يوم UTC مكتمل. المتوسطات اليومية من التقرير الموقّع، ولا تمثّل الطقس الحالي.",
        [
            _output("obs_date", "يوم الرصد", pm["obs_date"].isoformat(), "UTC"),
            _output("rh_mean_pct", "متوسط الرطوبة النسبيّة", pm["rh_mean_pct"], "%"),
            _output("wind_2m_ms", "متوسط الرياح عند مترين", pm["wind_2m_ms"], "m/s"),
            _output("et0_mm", "البخر والنتح المرجعي ET₀", pm["et0_mm"], "mm/day"),
        ],
    )


def _coefficient(crop, age):
    crop_id = resolve_crop_id(crop)
    profile = (load_crop_card(crop_id) or {}).get("kc") if crop_id else None
    # Do not inherit generic Kc defaults or clip a pre-season or post-harvest day.
    if not isinstance(profile, dict) or not all(
        type(profile.get(k)) in (float, int) and 0 <= profile[k] <= 3
        for k in ("initial", "mid", "end")
    ):
        return None
    lengths = profile.get("stage_days")
    if (
        not isinstance(lengths, list)
        or len(lengths) != 4
        or not all(type(n) is int and n > 0 for n in lengths)
        or not 0 <= age < sum(lengths)
    ):
        return None
    return stage_kc(crop_id, age)


def _crop(inputs, observed, status, pm):
    codes = ["C1", "C4", "O2"]
    sown = inputs.sowing_date
    if (
        not pm
        or not inputs.scope.season_id
        or not sown
        or (_owner(observed, "O2", "date").get("value") != sown.isoformat())
    ):
        return _analysis(
            "crop_etc",
            status if not pm else "missing",
            codes,
            "يلزم يوم مرجعي مؤهّل وتاريخ زراعة موثّق للموسم النشط.",
            missing=[c for c in codes if c not in observed],
        )
    age = (pm["obs_date"] - sown).days
    kc = _coefficient(inputs.crop, age)
    if kc is None:
        return _analysis(
            "crop_etc",
            "missing",
            codes,
            "تعذّر مطابقة يوم الرصد مع منحنى معامل المحصول في بطاقة الموسم.",
        )
    return _analysis(
        "crop_etc",
        "available",
        codes,
        "تقدير ليوم المحطة نفسه من معامل المحصول وET₀ في الظروف القياسية، دون إجهاد أو خصم أمطار. لا يحدّد جرعة الري.",
        [
            _output("age_days", "العمر يوم الرصد", age, "day"),
            _output("kc", "معامل المحصول Kc", kc, "1"),
            _output("etc_mm", "البخر والنتح القياسي ETc", round(kc * pm["et0_mm"], 3), "mm/day"),
        ],
    )


def _soil(observed):
    soil = _owner(observed, "S8", "%")
    codes = ["S8"]
    fractions = [soil.get(k) for k in ("clay_pct", "sand_pct", "silt_pct")]
    if (
        not all(type(v) in (int, float) and 0 <= v <= 100 for v in fractions)
        or abs(sum(fractions) - 100) > 1
    ):
        return _analysis(
            "soil_water_capacity",
            "invalid" if "S8" in observed else "missing",
            codes,
            "يلزم تحليل معتمد لنسب الطين والرمل والغرين في العينة نفسها.",
            missing=codes,
        )
    texture = usda_texture_class(*fractions)
    outputs = [_output("texture", "قوام التربة", texture["label_ar"], "USDA")]
    key = fao56.canonical_texture(texture["key"])
    if not key:
        return _analysis(
            "soil_water_capacity",
            "unavailable",
            codes,
            "لا تتوافر قيم جدولية لهذا القوام. يلزم قياس السعة الحقلية ونقطة الذبول.",
            outputs,
        )
    fc, wp = fao56.theta_fc_wp_for_texture(key)
    per_m, _ = fao56.taw_mm_per_m_for_texture(key)
    outputs.extend(
        [
            _output("fc_pct", "السعة الحقلية", round(fc * 100, 2), "%VWC"),
            _output("wp_pct", "نقطة الذبول", round(wp * 100, 2), "%VWC"),
            _output("capacity_per_m", "الماء المتاح لكل متر", round(per_m, 2), "mm/m"),
        ]
    )
    note = "تقديرات من جدول FAO-56 رقم 19 تحتاج معايرة محلية."
    depth_cm = _measurement(observed, "S9", "cm")
    if depth_cm is not None:
        codes.append("S9")
        capacity = fao56.taw_from_root_depth(depth_cm / 100, key)
        outputs.append(
            _output("profile_capacity_mm", "سعة عمق التربة الفعّال", round(capacity, 2), "mm")
        )
        note += " تفترض سعة المقطع تجانس القوام، وقد لا تصل الجذور لكامل العمق."
    vwc = _measurement(observed, "S1", "%VWC")
    if vwc is not None:
        codes.append("S1")
        outputs.append(
            _output(
                "vwc_minus_fc",
                "فرق رطوبة النقطة عن السعة الجدولية",
                round(vwc - fc * 100, 2),
                "نقطة مئوية",
            )
        )
        note += " مقارنة نقطة الرصد لا تقيس عجز منطقة الجذور."
    return _analysis("soil_water_capacity", "available", codes, note, outputs)


def _irrigation(observed):
    volume = _measurement(observed, "I1", "m3")
    area = _owner(observed, "O5", "ha").get("value")
    depth = irrigation_mm_from_volume(volume, area) if type(area) in (int, float) else None
    codes = ["I1", "O5"]
    if depth is None:
        return _analysis(
            "irrigation_depth",
            "missing",
            codes,
            "يلزم حجم عملية ري واحدة ومساحة الحقل.",
            missing=[c for c in codes if c not in observed],
        )
    return _analysis(
        "irrigation_depth",
        "available",
        codes,
        "حجم العملية موزّع على كامل الحقل قبل خصم الفواقد. لا يُضاف إلى دفتر المياه.",
        [_output("gross_depth_mm", "العمق المكافئ", round(depth, 3), "mm")],
    )


async def scientific_assessment(conn, inputs, facts, readings, now, limitations):
    if facts["field_id"] != inputs.scope.field_id or facts["season_id"] != inputs.scope.season_id:
        raise DecisionScopeMismatch("decision_scope_mismatch")
    observed = facts["observed"]
    if inputs.enabled_ids is not None and "irrigation" not in inputs.enabled_ids:
        analyses = [
            _analysis(key, "disabled", [], "محرك الري معطّل في الإعدادات.") for key in _LABELS
        ]
    else:
        status, pm = await station_reference(conn, inputs.scope, readings, now, limitations)
        analyses = [
            _weather(status, pm, observed),
            _crop(inputs, observed, status, pm),
            _soil(observed),
            _irrigation(observed),
        ]
    return {
        "schema": "measurement_science.v1",
        "facts_id": facts["facts_id"],
        "decision_authority": "none",
        "calibrated": False,
        "analyses": analyses,
    }
