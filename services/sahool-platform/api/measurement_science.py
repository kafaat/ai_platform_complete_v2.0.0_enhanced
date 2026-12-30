"""Read-only calculations from the same selected facts as the recommendations.

No output enriches the decision inputs, dispatches an action or books water.
A missing prerequisite belongs only to the calculation that consumes it.
"""

import math

from core.canonical_field_state import DecisionScopeMismatch
from core.crop_cards.loader import kc_calendar_days, load_crop_card
from core.engines import fao56
from core.irrigation_water_analysis import classify_ec
from core.measurement_catalog import normalize_values
from core.season_phenology import resolve_crop_id, stage_kc

from api.station_reference import station_reference
from api.water_ledger_compute import irrigation_mm_from_volume
from shared.soil_texture import usda_texture_class

_LABELS = {
    "water_ec": "ملوحة مياه الري وفق FAO-29",
    "water_ph": "نطاق حموضة مياه الري وفق FAO-29",
    "pressure_head": "ارتفاع عمود الماء المكافئ للضغط",
    "sample_balance": "ميزان كتلة عيّنة الحصاد",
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
    card = load_crop_card(crop_id) if crop_id else None
    days = kc_calendar_days(card)
    # Do not inherit generic Kc defaults or clip a pre-season or post-harvest day.
    if days is None or not 0 <= age < days:
        return None, days
    profile = card["kc"]
    if not all(
        type(profile.get(k)) in (float, int) and 0 <= profile[k] <= 3
        for k in ("initial", "mid", "end")
    ):
        return None, days
    return stage_kc(crop_id, age), days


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
    kc, days = _coefficient(inputs.crop, age)
    if days is not None and age >= days:
        return _analysis(
            "crop_etc",
            "missing",
            codes,
            f"مرّ {age} يومًا من الزراعة. تغطّي بطاقة معامل المحصول {days} يومًا. راجع طور النمو وبيانات الموسم قبل تقدير استهلاك الماء بعد هذه المدة.",
        )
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


def _water_sources(observed, code):
    """FAO Irrigation and Drainage Paper 29 Rev.1 table 1, never a blend."""
    ec = code == "I3"
    unit = "dS/m" if ec else "-"
    sources = _owner(observed, code, unit).get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("no_water_samples")
    values = [s["value"] for s in sources]
    if not all(
        type(v) in (float, int) and math.isfinite(v) and v >= 0 and (ec or v <= 14) for v in values
    ):
        raise ValueError("invalid_water_sample")
    low, high = min(values), max(values)
    if ec:
        label = {"low": "منخفضة", "moderate": "طفيفة إلى متوسطة", "severe": "شديدة"}
        verdict = label[classify_ec(high)["class"]]
        note = "أشد قيود الملوحة بين المصادر المفحوصة حسب ECw فقط. لا يمثل ملوحة خليط أو نفاذية التربة أو صلاحية الري."
    else:
        verdict = "ضمن المجال المعتاد" if 6.5 <= low <= high <= 8.4 else "مراجعة مصدر خارج المجال"
        note = "المجال المعتاد 6.5 إلى 8.4. لا يُحسب متوسط pH للمصادر ولا يُقترح تعديل كيميائي."
    return _analysis(
        "water_ec" if ec else "water_ph",
        "available",
        [code],
        note,
        [
            _output("sources", "عدد المصادر", len(values), ""),
            _output("minimum", "أدنى قيمة", low, unit if ec else "pH"),
            _output("maximum", "أعلى قيمة", high, unit if ec else "pH"),
            _output("screening", "أشد القيود" if ec else "مراجعة المجال", verdict, ""),
        ],
    )


def _pressure(observed):
    pressure = _measurement(observed, "I2", "bar")
    if pressure is None:
        raise ValueError("pressure_missing")
    # h=p/(rho*g); one bar is 100000 Pa. Head at one location is not total dynamic head.
    head = pressure * 100 / 9.80665
    return _analysis(
        "pressure_head",
        "available",
        ["I2"],
        "ارتفاع مكافئ عند نقطة القياس بكثافة مرجعية 1000 كغ/م³ وتسارع 9.80665 م/ث². لا يحدد رفع المضخة الكلي أو كفاءتها.",
        [_output("pressure_head_m", "ارتفاع عمود الماء", round(head, 3), "m")],
    )


def _harvest(observed):
    fact = observed["G2"]
    if fact["unit"] != "kg" or fact["source"] != "manual":
        raise ValueError("sample_identity")
    sample = normalize_values("G2", fact["values"])
    moisture = sample["moisture_pct"]
    return _analysis(
        "sample_balance",
        "available",
        ["G2"],
        "يفترض ثبات الوزن بعد التجفيف وأن الفاقد ماء. لا تُدمج مساحة عيّنة أخرى أو تُعمّم النتيجة على الحقل.",
        [
            _output("lost_kg", "فاقد التجفيف", round(sample["wet_kg"] - sample["dry_kg"], 6), "kg"),
            _output("water_pct", "الرطوبة على أساس رطب", round(moisture, 3), "%"),
            _output("dry_pct", "نسبة المادة الجافة", round(100 - moisture, 3), "%"),
        ],
    )


def _evaluate(engine, codes, calculate):
    # Only data errors in a pure calculation are local. Never mask a scope
    # mismatch or catch an authorization / transaction failure from an owner.
    try:
        result = calculate()
        if any(
            type(o["value"]) is float and not math.isfinite(o["value"]) for o in result["outputs"]
        ):
            raise ValueError("nonfinite_output")
        return result
    except DecisionScopeMismatch:
        raise
    except (ArithmeticError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        return _analysis(
            engine, "invalid", codes, "تعذّر التحقق من وحدة المدخلات أو قيمها. راجع سجل القياس."
        )


async def scientific_assessment(conn, inputs, facts, readings, now, limitations):
    if facts["field_id"] != inputs.scope.field_id or facts["season_id"] != inputs.scope.season_id:
        raise DecisionScopeMismatch("decision_scope_mismatch")
    observed = facts["observed"]
    enabled = inputs.enabled_ids

    def permits(name):
        return enabled is None or name in enabled

    status, pm = "disabled", None
    if permits("irrigation"):
        # A missing row for one weather channel cannot suppress the volume or soil result.
        if all(
            isinstance(readings.get(k), dict) and "status" in readings[k]
            for k in ("C1", "C2", "C3", "C4")
        ):
            status, pm = await station_reference(conn, inputs.scope, readings, now, limitations)
        else:
            status = "missing"
    branches = [
        ("irrigation", "station_et0", ["C1", "C4"], lambda: _weather(status, pm, observed)),
        ("irrigation", "crop_etc", ["C1", "C4", "O2"], lambda: _crop(inputs, observed, status, pm)),
        ("irrigation", "soil_water_capacity", ["S8"], lambda: _soil(observed)),
        ("irrigation", "irrigation_depth", ["I1", "O5"], lambda: _irrigation(observed)),
    ]
    # Supplemental results use only the named fact. No cross-sample joins.
    for policy, engine, code, calculate in (
        ("irrigation", "pressure_head", "I2", lambda: _pressure(observed)),
        ("salinity_caution", "water_ec", "I3", lambda: _water_sources(observed, "I3")),
        ("irrigation", "water_ph", "I4", lambda: _water_sources(observed, "I4")),
        ("yield", "sample_balance", "G2", lambda: _harvest(observed)),
    ):
        if code in observed:
            branches.append((policy, engine, [code], calculate))
    analyses = [
        _evaluate(engine, codes, calculate)
        if permits(policy)
        else _analysis(engine, "disabled", [], "المحرك المختص معطّل في الإعدادات.")
        for policy, engine, codes, calculate in branches
    ]
    return {
        "schema": "measurement_science.v1",
        "facts_id": facts["facts_id"],
        "decision_authority": "none",
        "calibrated": False,
        "analyses": analyses,
    }
