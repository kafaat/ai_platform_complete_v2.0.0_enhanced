"""Read the smallest owner-verified answer to a field question. No tools or model authority."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from shared.ai.structured_advisory import AdvisoryRejected, fact_catalog

from . import field_measurements as readings
from .advisor_water import water_evidence
from .evidence_answer import _normalize
from .field_evidence_view import _COMPLETED

# These are display labels for the restricted completion taxonomy, never user notes.
_OPERATION_LABEL = {
    "irrigation": "ري",
    "planting": "زراعة",
    "harvest": "حصاد",
    "pesticide": "تطبيق مبيد",
    "fertilizer": "تسميد",
}
_TOPICS = {
    "irrigation_assessment_required": "water",
    "surface_sample_verification_required": "ec",
    "soil_moisture_verification_required": "soil_moisture",
    "soil_temperature_verification_required": "soil_temperature",
}
_LABEL = {
    "ec": "ملوحة السطح",
    "soil_moisture": "رطوبة التربة",
    "soil_temperature": "حرارة التربة",
    "temperature_c": "حرارة الهواء",
    "humidity_pct": "رطوبة الهواء",
    "wind_speed_ms": "سرعة الرياح",
    "precipitation_mm": "هطول المطر",
    **{ix: ix.upper() for ix in readings._INDICES},
}
_ASK = {
    "ec": "هل لديك تحليل مختبري يحدد عمق العينة السطحية وتاريخها؟",
    "soil_moisture": "ما آخر قراءة لمجسّ التربة مع عمقه ووقت الرصد؟",
    "soil_temperature": "ما آخر قراءة لحرارة التربة مع عمق المجسّ ووقت الرصد؟",
}


@dataclass(frozen=True)
class FieldAnswer:
    text: str
    gap: str | None
    # Stable source types only. Do not mix a snapshot's changing read time into receipt identity.
    sources: tuple[str, ...] = ()


def _missing(topic, gap, reason="missing"):
    label = _LABEL[topic]
    prompt = _ASK.get(topic, "هل تتوفر صورة أحدث موثقة التاريخ؟" if topic in readings._INDICES
                      else "هل لديك قراءة حديثة محددة الوقت والمصدر؟")
    detail = {
        "conflict": f"يوجد تعارض في بيانات {label}، فحجبت القيمة.",
        "stale": f"سجل {label} قديم، فلا أستعمله للحالة الراهنة.",
        "missing": f"لم أتحقق من وجود قياس يخص {label}.",
    }
    return FieldAnswer(f"{detail[reason]} {prompt}", gap)


def _same_scope(obj, field_id, tenant_id, season):
    return (
        isinstance(obj, dict)
        and obj.get("field_id", field_id) == field_id
        and obj.get("tenant_id", tenant_id) == tenant_id
        and obj.get("season_id", season) == season
    )


def _status(product):
    if not product:
        return "missing"
    limits = product.get("limitations") or []
    if not isinstance(limits, list):
        return "missing"
    if product.get("conflict") or any("conflict" in str(item) for item in limits):
        return "conflict"
    if product.get("stale") or any("stale" in str(item) for item in limits):
        return "stale"
    if limits or product.get("operational_eligible") is False:
        return "missing"
    return None


def _soil_answer(product, topic, gap, now):
    if any(c.get("property") == topic and c.get("simultaneous") is not False
           for c in product.get("conflicts") or ()):
        return _missing(topic, gap, "conflict")
    rows = {}
    stale = False
    for layer in product["layers"]:
        depth = layer["depth_from_cm"], layer["depth_to_cm"]
        item = layer["properties"].get(topic)
        if not item or (item.get("uncertainty") or {}).get("depth_declared") is False:
            continue
        if topic == "ec" and (depth[0] != 0 or item.get("selected_source") != "laboratory"):
            continue
        if depth in rows:
            return _missing(topic, gap, "conflict")
        try:
            if datetime.fromisoformat(item["observed_at"]) > now:
                continue
            rows[depth] = readings._soil_reading(topic, item, depth, (), now)
        except readings._Stale:
            stale = True
        except (readings._Held, *readings._MISSHAPEN):
            continue
    if not rows:
        return _missing(topic, gap, "stale" if stale else "missing")
    if len(rows) > readings._MAX_SOIL or stale:
        return _missing(topic, gap, "stale" if stale else "missing")
    return FieldAnswer("سجل التربة. " + "، ".join(rows[d] for d in sorted(rows)) + ".", None, ("soil",))


def _valid_index(product, ix, now):
    day = readings.index_day(product, ix)
    if not day or day > now.date().isoformat():
        return False
    record = (product.get("index_provenance") or {}).get(ix)
    value = product["indices"].get(ix)
    if type(value) not in (int, float) or not (value >= 0 if ix == "msi" else -1 <= value <= 1):
        return False
    if record is None:
        return ix == "ndvi"
    return (record.get("quality_status") in {"verified", "validated"}
            and type(record.get("value")) in (float, int)
            and record["value"] == value and not _status(record))


def _weather_answer(product, facts, topic, gap, now):
    current = product["products"]["current"]
    fact = facts.get(f"/weather/products/current/{topic}")
    stamp = current.get("valid_time") or current.get("observed_at")
    at = readings._instant(stamp)
    if not at or not fact or _status(current):
        return _missing(topic, gap, _status(current) or "missing")
    age = (now - datetime.fromisoformat(stamp)).total_seconds()
    if age < 0:
        return _missing(topic, gap, "conflict")
    # Match the one-hour current-weather cache. No use as a daily rainfall total.
    if age > 3600:
        return _missing(topic, gap, "stale")
    label = _LABEL[topic]
    unit = readings._WEATHER[topic][1]
    if topic == "precipitation_mm":
        label = "هطول المطر في آخر فترة رصد قصيرة فقط"
    value = fact["value"]
    if (topic == "humidity_pct" and not 0 <= value <= 100) or (
        topic in {"wind_speed_ms", "precipitation_mm"} and value < 0
    ):
        return _missing(topic, gap, "conflict")
    return FieldAnswer(f"{label} {readings._number(value)} {unit} بحسب خدمة الطقس ({at}).",
                       None, ("weather",))


def _history(q, pack, evidence_ids, harvest, now):
    field_id = pack["field_id"]
    if re.search(r"غلة|غله|انتاجية|انتاجيه|\byield\b", q) and harvest:
        day, amount, fingerprint = harvest
        item = pack["last_verified_harvest"]
        asks_wheat = re.search(r"قمح|\bالبر\b|wheat", q)
        if (day <= now.date().isoformat()
            and _same_scope(item, field_id, pack["tenant_id"], item.get("season_id"))
            and (not asks_wheat or item.get("crop") in ("wheat", "قمح", "القمح"))
            and f"field-memory:{field_id}:harvest:{fingerprint}" in evidence_ids):
            return FieldAnswer(
                f"الغلة المسجّلة في آخر حصاد موثّق بتاريخ {day} هي {amount} كغ/هكتار."
                " لا تثبت هذه القراءة إنتاجية الموسم الجاري.", None, ("last_verified_harvest",))
    if not re.search(r"عملية زراعية|اخر عملية|اخر شغل|\boperations?\b", q):
        return None
    ops = pack.get("operations_timeline")
    if not isinstance(ops, dict) or ops.get("available") is not True:
        return None
    events, total = ops.get("events"), ops.get("total")
    if (type(total) is not int or not isinstance(events, list) or not 0 < len(events) <= total
        or f"field-memory:{field_id}:events:{total}" not in evidence_ids):
        return None
    completed = {}
    for item in events[:300]:
        if not _same_scope(item, field_id, pack["tenant_id"], item.get("season_id")):
            return None
        kind = _COMPLETED.get(item.get("event_type"))
        if not kind or not item.get("event_id"):
            continue
        when = datetime.fromisoformat(item["occurred_at"])
        if when > now or (when in completed and completed[when] != kind):
            return None
        completed[when] = kind
    if not completed:
        return None
    stamp = max(completed)
    label = _OPERATION_LABEL[completed[stamp]]
    return FieldAnswer(f"آخر عملية مكتملة ظاهرة في سجل الحقل هي {label}"
                       f" ({readings._instant(stamp.isoformat())}).", None, ("operations_timeline",))


def _topic(q, gap):
    if gap in _TOPICS:
        return _TOPICS[gap]
    if gap == "precipitation_amount_unverified":
        return "precipitation_mm"
    if gap != "measurement_value_unverified":
        return None
    for ix in readings._INDICES:
        if ix in q:
            return ix
    for pattern, key in (("حرار|temperature", "temperature_c"), ("رطوب|humidity", "humidity_pct"),
                         ("رياح|wind", "wind_speed_ms")):
        if re.search(pattern, q):
            return key
    if re.search(r"قياس|قراء|measure|reading|طقس|weather", q):
        return "inventory"
    return None


def field_answer(question, gap, *, state, field_id, tenant_id, day, scene_indices,
                 evidence_ids, harvest, now=None):
    """Call for fresh owner reads only. A refusal must survive any selected date."""
    if not field_id or not isinstance(state, dict):
        return None
    now = now or datetime.now(UTC)
    q = _normalize(question)
    pack = state.get("ai_context_pack")
    season = state.get("season_id")
    if (not isinstance(pack, dict) or pack.get("field_id") != field_id
        or pack.get("tenant_id") != tenant_id
        or not _same_scope(state, field_id, tenant_id, season)
        or not _same_scope(pack, field_id, tenant_id, season)):
        return None
    if day and (gap or not scene_indices):
        return None
    # No confirmation of a supplied amount, alternative date or forecast by a current reading.
    if re.search(r"\d|غدا|امس|توقع|البارح|الاسبوع|yesterday|tomorrow|forecast|last week", q):
        return None
    topic = _topic(q, gap)
    try:
        facts = fact_catalog(state, field_id=field_id)
        if gap == "question_needs_context" and not day:
            return _history(q, pack, evidence_ids, harvest, now)
        if not day and not topic:
            return None
        products = {}
        for name in ("weather", "soil", "water", "spectral"):
            data = state.get(name)
            if (state["availability"].get(name) is True
                and _same_scope(data, field_id, tenant_id, season)):
                products[name] = data
        if topic == "water":
            text, status = water_evidence(state, facts, now)
            return FieldAnswer(text, gap, ("water",) if status == "verified" else ())
        permitted = {key for key, product in products.items()
                     if not _status(product) and any(p.startswith(f"/{key}/") for p in facts)}
        if day or topic == "inventory":
            if "spectral" in permitted:
                image = products["spectral"]
                if any(not _valid_index(image, ix, now) for ix in readings._INDICES
                       if f"/spectral/indices/{ix}" in facts):
                    permitted.discard("spectral")
            if "soil" in permitted and any(
                c.get("simultaneous") is not False for c in products["soil"].get("conflicts") or ()
            ):
                permitted.discard("soil")
            if "weather" in permitted:
                current = products["weather"].get("products", {}).get("current", {})
                if (_status(current) or not _same_scope(current, field_id, tenant_id, season)
                    or not readings._instant(current.get("valid_time") or current.get("observed_at"))):
                    permitted.discard("weather")
            permitted.discard("water")
            if day:
                permitted &= {"spectral"}
            if not permitted and not day:
                return None
            answer = readings.measurements_ar(state, field_id=field_id, permitted=permitted,
                                              day=day, scene_indices=scene_indices, now=now)
            if day and not any(readings.index_day(products.get("spectral", {}), ix) == day
                               and f"/spectral/indices/{ix}" in facts for ix in scene_indices):
                permitted.clear()
            return FieldAnswer(answer.strip(), None, tuple(sorted(permitted)))
        name = "soil" if topic in readings._SOIL else (
            "spectral" if topic in readings._INDICES else "weather")
        product = products.get(name)
        if reason := _status(product):
            return _missing(topic, gap, reason)
        if name not in permitted:
            return _missing(topic, gap)
        if name == "soil":
            return _soil_answer(product, topic, gap, now)
        if name == "weather":
            if not _same_scope(product["products"]["current"], field_id, tenant_id, season):
                return _missing(topic, gap)
            return _weather_answer(product, facts, topic, gap, now)
        fact = facts.get(f"/spectral/indices/{topic}")
        if not fact:
            return _missing(topic, gap)
        if not _valid_index(product, topic, now):
            return _missing(topic, gap, "conflict")
        at = readings.index_day(product, topic)
        return FieldAnswer(
            f"متوسط الحقل {topic.upper()} {readings._number(fact['value'])} دون وحدة"
            f" بحسب صورة الحقل بتاريخ {at}. لا يثبت المؤشر وحده سبب التغيّر.", None, ("spectral",))
    except (AdvisoryRejected, *readings._MISSHAPEN):
        return None
