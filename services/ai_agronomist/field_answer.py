"""Read the smallest owner-verified answer to a field question. No tools or model authority."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

from shared.ai.structured_advisory import (
    AdvisoryRejected,
    fact_catalog,
    verified_soil_layers,
    water_stress_unconfirmed,
    withholding_limits,
)
from shared.contracts.soil.salinity_evidence import (
    _lab_ec_readings,
    is_surface_reading,
    salinity_by_depth,
)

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
    "pruning": "تقليم",
    "scouting": "تفقّد",
    "weeding": "إزالة الأعشاب",
    "tillage": "حراثة",
    "seeding": "بذر",
    "observation": "رصد",
    "other": "نشاط آخر",
}
#: The platform's default farm zone. The field state does not carry the farm's own: east of this one
#: a day already begun is shown some hours later, and no day to come is ever shown as finished.
_FARM_DAY = timezone(timedelta(hours=3))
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
    prompt = _ASK.get(
        topic,
        "هل تتوفر صورة أحدث موثقة التاريخ؟"
        if topic in readings._INDICES
        else "هل لديك قراءة حديثة محددة الوقت والمصدر؟",
    )
    detail = {
        "conflict": f"يوجد تعارض في بيانات {label}، فحجبت القيمة.",
        "stale": f"سجل {label} قديم، فلا أستعمله للحالة الراهنة.",
        "missing": f"لم أتحقق من وجود قياس يخص {label}.",
    }
    return FieldAnswer(f"{detail[reason]} {prompt}", gap)


_ANY_SEASON = object()
_SCOPE = ("field_id", "tenant_id", "season_id")


def _same_scope(obj, field_id, tenant_id, season):
    return (
        isinstance(obj, dict)
        and obj.get("field_id", field_id) == field_id
        and obj.get("tenant_id", tenant_id) == tenant_id
        and (season is _ANY_SEASON or obj.get("season_id", season) == season)
    )


def scoped_tree(value, field_id, tenant_id, season=_ANY_SEASON):
    """History may span seasons, but never fields or tenants. Products bind the season too.

    A null names nothing in the history: an activity saved without a season carries
    ``season_id: null``. In a product it stays a disagreement.
    """
    if isinstance(value, dict):
        history = season is _ANY_SEASON
        named = {k: value[k] for k in _SCOPE if k in value and not (history and value[k] is None)}
        if not _same_scope(named, field_id, tenant_id, season):
            return False
        return all(scoped_tree(x, field_id, tenant_id, season) for x in value.values())
    if isinstance(value, list):
        return all(scoped_tree(x, field_id, tenant_id, season) for x in value)
    return True


def product_scope_matches(state, field_id, tenant_id):
    season = state.get("season_id")
    pack = state.get("ai_context_pack")
    if not scoped_tree(state, field_id, tenant_id):
        return False
    if isinstance(pack, dict) and not _same_scope(pack, field_id, tenant_id, season):
        return False
    active = pack.get("active_season") if isinstance(pack, dict) else None
    if isinstance(active, dict) and not _same_scope(active, field_id, tenant_id, season):
        return False
    return all(
        scoped_tree(state.get(key), field_id, tenant_id, state.get("season_id"))
        for key in ("soil", "weather", "spectral", "water")
    )


def dated_indices(question, state, indices, field_id, tenant_id):
    """A date constrains the observation. It never requests unrelated measurements."""
    q = _normalize(question)
    if re.search(
        r"حرار|رياح|هطول|مطر|طقس|رطوبة (?:ال)?(?:هواء|ترب)|temperature|weather|humidity|rain|wind|soil moisture",
        q,
    ):
        return set()
    requested = {ix for ix in readings._INDICES if ix in q}
    image = state.get("spectral")
    if (
        not isinstance(image, dict)
        or not scoped_tree(image, field_id, tenant_id, state.get("season_id"))
        or (state.get("availability") or {}).get("spectral") is not True
        or _status(image, "spectral")
    ):
        return set()
    now = datetime.now(UTC)
    try:
        return {
            ix
            for ix in indices
            if ix in (requested or readings._INDICES) and _valid_index(image, ix, now)
        }
    except readings._MISSHAPEN:
        return set()


def _status(product, name=None):
    if not product:
        return "missing"
    limits = withholding_limits(name, product) or []
    if not isinstance(limits, list):
        return "missing"
    if product.get("conflict") or any("conflict" in str(item) for item in limits):
        return "conflict"
    if product.get("stale") or any(
        "stale" in str(item) or "not_fresh" in str(item) for item in limits
    ):
        return "stale"
    if limits or product.get("operational_eligible") is False:
        return "missing"
    return None


def _unresolved(product, conflict, now):
    """The profile flags EC changes across days too. Only clear proven history."""
    if "simultaneous" in conflict or conflict.get("property") != "ec":
        return conflict.get("simultaneous") is not False
    depth = conflict.get("depth_from_cm"), conflict.get("depth_to_cm")
    matches = [
        layer
        for layer in product["layers"]
        if (layer.get("depth_from_cm"), layer.get("depth_to_cm")) == depth
    ]
    if len(matches) != 1:
        return True
    ec = matches[0]["properties"].get("ec") or {}
    samples = _lab_ec_readings([{**matches[0], "properties": {"ec": ec}}], now)
    if (
        len(samples) < 2
        or len(samples) != conflict.get("candidate_count")
        or len(samples) != len(ec.get("alternatives") or ())
        or not all(s["accepted"] and s["sampled_on"] for s in samples)
        or len({s["zone_id"] for s in samples}) != 1
        or len({s["sampled_on"] for s in samples}) != len(samples)
    ):
        return True
    latest = max(samples, key=lambda s: s["sampled_on"])
    observed = datetime.fromisoformat(ec["observed_at"])
    return (
        ec.get("selected_source") != "laboratory"
        or ec.get("value") != latest["value"]
        or observed != datetime.fromisoformat(latest["sampled_at"])
    )


def _display_ec_layers(layers, field_id):
    """For ordinary comparisons only, after critical review of the untouched profile."""
    for layer in layers:
        properties = layer["properties"]
        ec = properties.get("ec")
        if not isinstance(ec, dict) or not isinstance(ec.get("alternatives"), list):
            yield layer
            continue
        # Retain rejected rows as such: deleting them could re-enable the legacy
        # selected-only fallback when every laboratory record was withheld.
        alternatives = [
            {**row, "accepted": False}
            if isinstance(row, dict) and readings._soil_withheld(row, field_id)
            else row
            for row in ec["alternatives"]
        ]
        yield {**layer, "properties": {**properties, "ec": {**ec, "alternatives": alternatives}}}


def _soil_answer(product, topic, gap, now, field_id):
    if any(
        c.get("property") == topic and _unresolved(product, c, now)
        for c in product.get("conflicts") or ()
    ):
        return _missing(topic, gap, "conflict")
    if topic == "ec":
        display = list(_display_ec_layers(product["layers"], field_id))
        candidate = salinity_by_depth(_lab_ec_readings(display, now), now.date())
        status = candidate["status"]
        if status == "unverified" and candidate.get("surface"):
            return FieldAnswer(
                "توجد قراءة سطحية أعلى لم يُحسم قبولها. راجع نتيجة المختبر قبل اعتماد الملوحة.",
                gap,
            )
        if status != "complete":
            return _missing(
                topic, gap, {"old": "stale", "conflicting": "conflict"}.get(status, "missing")
            )
        surface = candidate["surface"]
        if any(
            other["current"]
            and is_surface_reading(other)
            and other.get("zone_id") != surface.get("zone_id")
            and other["value"] != surface["value"]
            for other in candidate["layers"]
        ):
            return FieldAnswer(
                "تختلف ملوحة السطح في منطقة أخرى. لا أعرض قيمة واحدة للحقل. ما المنطقة المقصودة؟",
                gap,
            )
        if not surface.get("sampled_at"):
            return _missing(topic, gap)
    rows = {}
    seen_depths = set()
    stale = False
    for layer in product["layers"]:
        depth = layer["depth_from_cm"], layer["depth_to_cm"]
        item = layer["properties"].get(topic)
        if not item or (item.get("uncertainty") or {}).get("depth_declared") is False:
            continue
        if readings._soil_withheld(layer, field_id):
            return _missing(topic, gap)
        if topic == "ec":
            if (
                depth != (surface["depth_from_cm"], surface["depth_to_cm"])
                or item.get("selected_source") != "laboratory"
                or item.get("unit") != "dS/m"
            ):
                continue
            # The owner serializes one instant as Z in the selected value
            # and +00:00 in alternatives. Compare the full instants.
            if item.get("value") != surface["value"] or datetime.fromisoformat(
                item["observed_at"]
            ) != datetime.fromisoformat(surface["sampled_at"]):
                return _missing(topic, gap, "conflict")  # another sample of this depth is higher
            item = {**item, "alternatives": []}
        if depth in seen_depths:
            return _missing(topic, gap, "conflict")
        seen_depths.add(depth)
        try:
            if datetime.fromisoformat(item["observed_at"]) > now:
                continue
            rows[depth] = readings._soil_reading(topic, item, depth, (), now, field_id=field_id)
        except readings._Stale:
            stale = True
        except (readings._Held, *readings._MISSHAPEN):
            continue
    if not rows:
        return _missing(topic, gap, "stale" if stale else "missing")
    if len(rows) > readings._MAX_SOIL or stale:
        return _missing(topic, gap, "stale" if stale else "missing")
    return FieldAnswer(
        "سجل التربة. " + "، ".join(rows[d] for d in sorted(rows)) + ".", None, ("soil",)
    )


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
    return (
        record.get("quality_status", product.get("quality_status")) in {"verified", "validated"}
        and type(record.get("value", value)) in (float, int)
        and record.get("value", value) == value
        and record.get("real_data") is not False
        and record.get("estimated") is not True
        and not _status(record, "spectral")
    )


def _weather_answer(product, facts, topic, gap, now):
    current = product["products"]["current"]
    fact = facts.get(f"/weather/products/current/{topic}")
    stamp = readings._weather_stamp(current)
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
    return FieldAnswer(
        f"{label} {readings._number(value)} {unit} بحسب خدمة الطقس ({at}).", None, ("weather",)
    )


_LAST_IRRIGATION = (
    r"(?:(?:متي|ايش|ما|وش|ما هو|ما هي) )?(?:(?:كانت?|تمت?|تاريخ|موعد) )?"
    r"(?:اخر|احدث) (?:مر[هة] |عملي[هة] )?(?:ال)?(?:ري[هة]?|سقي[هة]?|روينا|سقينا|رويت|سقيت)"
    r"(?: (?:في الحقل|للحقل|الحقل))?"
    r"|متي (?:روينا|سقينا|رويت|سقيت|(?:كان|تم) (?:ال)?(?:ري|سقي))(?: الحقل)?"
    r"|(?:(?:when|what) was (?:the )?)?(?:last|latest|most recent) (?:field )?(?:irrigation|watering)"
    r"(?: (?:event|operation))?|when did (?:i|we|you) last (?:irrigate|water)(?: the field)?"
    r"|when was the field last (?:irrigated|watered)"
)


def operation_query(q):
    """Match only supported scopes of a last-operation question, after normalization."""
    q = " ".join(q.split()).strip(" ؟?.!")
    if re.fullmatch(_LAST_IRRIGATION, q):
        return "irrigation"
    if re.fullmatch(
        r"(?:(?:متي|ايش|ما|وش|ما هي) )?(?:(?:كانت?|تمت?) )?(?:اخر|احدث) "
        r"(?:عملية|شغل|نشاط)(?: (?:زراعية|زراعي|مكتملة|مكتمل))?(?: في الحقل)?"
        r"|(?:(?:when|what) was (?:the )?)?(?:last|latest|most recent) "
        r"(?:completed )?(?:field |farm |agricultural )?(?:operation|activity)",
        q,
    ):
        return "any"
    return None


def _last_operation(events, requested, now, season):
    dated = {}
    earlier_season = None
    undated = []
    seen = set()
    for item in events:
        event = item.get("event_type")
        kind = _COMPLETED.get(event)
        if not kind and event not in {"activity.recorded", "ACTIVITY_RECORDED"}:
            continue
        payload = item.get("payload", {})
        if not isinstance(payload, dict):
            return None
        # Older work of a season gone by says nothing against this season's. The latest day must be ours.
        another = payload.get("season_id") not in (None, season)
        raw = payload.get("activity_type")
        activity = {"fertilization": "fertilizer", "spraying": "pesticide"}.get(raw, raw)
        # A correction cannot be paired safely. The timeline omits activity_id.
        if payload.get("transition") in {"correct", "corrected", "correction"}:
            if another:
                continue
            if (
                requested == "irrigation"
                and not kind
                and activity in _OPERATION_LABEL
                and activity != "irrigation"
            ):
                continue
            return None
        if not kind and payload.get("status") != "done":
            continue
        if kind and (payload.get("status", "done") != "done" or activity not in (None, kind)):
            return None
        kind = kind or activity
        key = item.get("event_id")
        if kind not in _OPERATION_LABEL or not isinstance(key, str) or not key or key in seen:
            return None
        seen.add(key)
        if requested != "any" and requested != kind:
            continue
        logged = datetime.fromisoformat(item["occurred_at"])
        if logged.tzinfo is None or logged > now:
            return None
        performed = payload.get("performed_on")
        if performed is None:
            if another:
                continue
            if event not in _COMPLETED:
                return None
            undated.append(kind)
            continue
        day = date.fromisoformat(performed)
        if day.isoformat() != performed or day > now.astimezone(_FARM_DAY).date():
            return None
        if another:
            earlier_season = max(earlier_season or day, day)
            continue
        dated.setdefault(day, set()).add(kind)
    if earlier_season and earlier_season >= max(dated, default=date.min):
        return None
    # Do not order execution by entry time, even if only one date is missing.
    if undated:
        if dated or len(undated) != 1:
            return None
        label = _OPERATION_LABEL[undated[0]]
        text = f"تظهر عملية مكتملة واحدة في السجل هي {label}. تاريخ التنفيذ غير موثّق."
    elif dated and len(dated[latest := max(dated)]) == 1:
        label = _OPERATION_LABEL[next(iter(dated[latest]))]
        if requested == "irrigation":
            text = f"آخر ري مكتمل ظاهر في سجل الحقل بتاريخ {latest}."
        else:
            text = f"آخر عملية مكتملة ظاهرة في سجل الحقل هي {label} بتاريخ {latest}."
    else:
        return None
    return FieldAnswer(text, None, ("operations_timeline",))


def _history(q, pack, evidence_ids, harvest, now, season):
    field_id = pack["field_id"]
    if re.search(r"غلة|غله|انتاجية|انتاجيه|\byield\b", q) and harvest:
        day, amount, fingerprint = harvest
        item = pack["last_verified_harvest"]
        asks_wheat = re.search(r"قمح|\bالبر\b|wheat", q)
        explicit_last = re.search(r"اخر حصاد|last harvest", q)
        # Match only known crop names or an unqualified request for the last sealed harvest.
        generic = re.fullmatch(
            r"[ ؟?.]*(?:ما غلة اخر حصاد|what was the last harvest yield)[ ؟?.]*", q
        )
        if (
            (asks_wheat or generic)
            and not re.search(r"ذرة|maize|corn|tomato|طماطم|شعير|barley|rice|الارز", q)
            and day <= now.date().isoformat()
            and _same_scope(
                item,
                field_id,
                pack["tenant_id"],
                item.get("season_id") if explicit_last else season,
            )
            and (not asks_wheat or item.get("crop") in ("wheat", "قمح", "القمح"))
            and f"field-memory:{field_id}:harvest:{fingerprint}" in evidence_ids
        ):
            return FieldAnswer(
                f"الغلة المسجّلة في آخر حصاد موثّق بتاريخ {day} هي {amount} كغ/هكتار."
                " لا تثبت هذه القراءة إنتاجية الموسم الجاري.",
                None,
                ("last_verified_harvest",),
            )
    requested = operation_query(q)
    if not requested:
        return None
    ops = pack.get("operations_timeline")
    if not isinstance(ops, dict) or ops.get("available") is not True:
        return None
    events, total = ops.get("events"), ops.get("total")
    if (
        type(total) is not int
        or not isinstance(events, list)
        or not 0 < len(events) == total < 120  # owner's CONTEXT_MAX_ITEMS["events"] read cap
        or ops.get("omitted_by_budget")
        or not scoped_tree(ops, field_id, pack["tenant_id"])
        or f"field-memory:{field_id}:events:{total}" not in evidence_ids
    ):
        return None
    return _last_operation(events, requested, now, season)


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
    for pattern, key in (
        ("حرار|temperature", "temperature_c"),
        ("رطوب|humidity", "humidity_pct"),
        ("رياح|wind", "wind_speed_ms"),
    ):
        if re.search(pattern, q):
            return key
    if re.search(r"قياس|قراء|measure|reading|طقس|weather", q):
        return "inventory"
    return None


def field_answer(
    question,
    gap,
    *,
    state,
    field_id,
    tenant_id,
    day,
    scene_indices,
    evidence_ids,
    harvest,
    now=None,
):
    """Call for fresh owner reads only. A refusal must survive any selected date."""
    if not field_id or not isinstance(state, dict) or gap == "measurement_scope_unverified":
        return None
    now = now or datetime.now(UTC)
    q = _normalize(question)
    pack = state.get("ai_context_pack")
    season = state.get("season_id")
    if (
        not isinstance(pack, dict)
        or pack.get("field_id") != field_id
        or pack.get("tenant_id") != tenant_id
        or not _same_scope(state, field_id, tenant_id, season)
        or not _same_scope(pack, field_id, tenant_id, season)
    ):
        return None
    topic = _topic(q, gap)
    # No confirmation of a supplied amount, alternative date or forecast by a current reading.
    supplied = re.search(r"\d|غدا|امس|توقع|البارح|الاسبوع|yesterday|tomorrow|forecast|last week", q)
    if gap == "precipitation_amount_unverified" and re.search(
        r"اليوم|ليلة|البارح|يومي|today|daily|last night", q
    ):
        return None
    try:
        facts = fact_catalog(state, field_id=field_id)
        if gap == "question_needs_context" and not day and not supplied:
            return _history(q, pack, evidence_ids, harvest, now, season)
        if not day and not topic:
            return None
        products = {}
        for name in ("weather", "soil", "water", "spectral"):
            data = state.get(name)
            if state["availability"].get(name) is True and scoped_tree(
                data, field_id, tenant_id, season
            ):
                products[name] = data
        # ADR-0062: a critical laboratory observation remains a review signal at
        # any depth. It precedes ordinary conflicts, even when the owner cannot
        # authorize a numerical claim. It never sets an irrigation quantity.
        if topic in {"ec", "water", "inventory"} and products.get("soil"):
            layers = products["soil"].get("layers") or []
            candidate = salinity_by_depth(_lab_ec_readings(layers, now), now.date())
            if candidate["critical"]:
                return FieldAnswer(
                    "يحتاج سجل ملوحة التربة إلى مراجعة مختص بسبب قراءة حرجة لم تُحسم."
                    " لا تمثّل قراءة العمق ملوحة السطح ولا أحدّد كمية الري من هذه القراءة."
                    " هل تتوفر عينة أحدث من الموضع والعمق نفسيهما؟",
                    "surface_sample_verification_required",
                )
        if (day and gap) or (not day and supplied):
            return None
        if topic == "water":
            water = products.get("water", {})
            if water.get("stale") or water.get("conflict"):
                text = (
                    "بيان الميزان المائي قديم."
                    if water.get("stale")
                    else "يوجد تعارض في الميزان المائي."
                )
                return FieldAnswer(text + " هل لديك قراءة أحدث من عداد التدفق؟", gap)
            text, status = water_evidence(state if water else {}, facts, now)
            return FieldAnswer(text, gap, ("water",) if status == "verified" else ())
        permitted = {
            key
            for key, product in products.items()
            if key != "soil"
            and not _status(product, key)
            and any(p.startswith(f"/{key}/") for p in facts)
        }
        if "soil" in products and verified_soil_layers(state, field_id=field_id):
            permitted.add("soil")
        if day or topic == "inventory":
            # Dated requests already carry only the validated indices for that scene.
            permitted_indices = None
            if not day and "spectral" in permitted:
                image = products["spectral"]
                permitted_indices = {
                    ix
                    for ix in readings._INDICES
                    if f"/spectral/indices/{ix}" in facts and _valid_index(image, ix, now)
                }
                if not permitted_indices:
                    permitted.discard("spectral")
            if "soil" in permitted and any(
                _unresolved(products["soil"], c, now)
                for c in products["soil"].get("conflicts") or ()
            ):
                permitted.discard("soil")
            if "weather" in permitted:
                current = products["weather"].get("products", {}).get("current", {})
                keys = [k for k in readings._WEATHER if current.get(k) is not None]
                if not keys or not all(
                    _weather_answer(products["weather"], facts, k, gap, now).sources for k in keys
                ):
                    permitted.discard("weather")
            permitted.discard("water")
            if day:
                permitted &= {"spectral"}
            if not permitted and not day:
                if any(
                    data.get("products") or data.get("layers") or data.get("indices")
                    for data in products.values()
                ):
                    return FieldAnswer(
                        "لم أجد قياسًا صالحًا ومؤرخًا للعرض. هل لديك سجل أحدث من المصدر؟",
                        "measurement_missing",
                    )
                return None
            answer, displayed = readings.render_measurements(
                state,
                field_id=field_id,
                permitted=permitted,
                permitted_indices=permitted_indices,
                day=day,
                scene_indices=scene_indices,
                now=now,
            )
            return FieldAnswer(
                answer.strip(), None if displayed else "measurement_missing", displayed
            )
        name = (
            "soil"
            if topic in readings._SOIL
            else ("spectral" if topic in readings._INDICES else "weather")
        )
        product = products.get(name)
        if reason := _status(product, name):
            return _missing(topic, gap, reason)
        if name not in permitted:
            return _missing(topic, gap)
        if name == "soil":
            return _soil_answer(product, topic, gap, now, field_id)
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
        stress = (
            " ولا يكفي لتأكيد إجهاد مائي أو نفيه"
            if water_stress_unconfirmed(product, topic)
            else ""
        )
        return FieldAnswer(
            f"متوسط الحقل {topic.upper()} {readings._number(fact['value'])} دون وحدة"
            f" بحسب صورة الحقل بتاريخ {at}{readings.scene_warning(at, now)}. لا يثبت المؤشر وحده سبب التغيّر{stress}.",
            None,
            ("spectral",),
        )
    except (AdvisoryRejected, *readings._MISSHAPEN):
        return None


# Projection of the owner crop cards, covered by a cross-service contract test.
# Only establishment limits. No yield, ranking or substitution of a missing limit.
GERMINATION_SCREEN = {"wheat": ("القمح", 4.5), "barley": ("الشعير", 5.0)}


_CROPS = r"(?:ال)?(?:محاصيل|اشجار|محصول|شجرة)\b"
_BEST = r"(?:افضل|انسب)(?: \d+)?"
_WHAT_TO_PLANT = re.compile(
    r"\b(?:ماذا|ما ذا|ويش|ايش|اش|وش|شو|شنو|ايه)(?: ت?(?:نصح|قترح)(?:ني|نا|وني)?)?(?: ان)?"
    r" (?:[ان]زرع|[ان]غرس)\b"
    r"|\bما الذي [ان]زرعه?\b"
    r"|\b(?:what|which)(?: (?:crops?|trees?|fruit|vegetables?|and|or|else|kinds?|types?|of))*"
    # «What should I plant wheat after» already names the crop.
    r" (?:should|can|could) (?:i|we) (?:grow|plant)"
    r"(?= *(?:[?!.,;؟]|$)| (?:in|on|here|this|next|now|for|after|with|if|instead)\b)"
)
_WHICH_CROP = re.compile(
    # The crop itself is asked for: the noun follows the question word or the superlative.
    # «أفضل وقت لري محصول الذرة» asks for a time, «كيف أحصل على أفضل محصول» for a yield.
    rf"\b(?:ما|ماهي|ماهو|اي|ايش|وش)(?: هي| هو)? {_CROPS}"
    r".{0,55}(?:مناسب|تناسب|يناسب|اصلح|تصلح|يصلح|ازرع|تنفع|ينفع)"
    rf"|(?:^|\b(?:ما|ماهي|ماهو|ايش|وش|رتب|اقترح|اختر)(?: هي| هو| لي| لنا| علي)? ){_BEST} {_CROPS}"
    r"|\bانصح(?:ني|نا|وني)? ب(?:محصول|زراعة|شجرة)\b"
    r"|\b(?:suggest|recommend)(?: me| us)?(?: an?| some| the best)? (?:crops?|trees?)\b"
    rf"|\b(?:اقترح|اختر)(?: لي| لنا| علي)? {_CROPS}"
    r"|\b(?:اصلح|تصلح|يصلح|ينفع|يناسب|تناسب|مناسبة?)(?: \S+){0,2} لزراعة\b"
    r"|\b(?:what|which) (?:crops?|trees?)\b.{0,20}\b(?:best|suitable|suits?)\b"
)
_ANOTHER_SUBJECT = re.compile(
    r"سماد|اسمدة|تسميد|مبيد|رش|علاج|مرض|امراض|افة|افات|اصفرار|بذور|تقاوي|مسافة|عمق|كمية"
    r"|موعد|وقت|متي|كيف|طريقة|حصاد|سعر|تكلفة|fertili|pesticide|spray|disease|spacing|depth"
    # Work on what stands already, its water, and what past seasons gave.
    r"|تقليم|تطعيم|تلقيح|ريه|بريه|سقي|عطش|سجلت|حقق|حصلت|كان|الماضي|ظل|(?:تصلح|يصلح) (?:مياه|ماء)"
    r"|harvest|prun|graft|irrigat|yield|water first"
)


def planting_question(question: str) -> bool:
    """Which crop to plant, and nothing else: this answer replaces the ordinary one."""
    q = " ".join(_normalize(question).split())
    if _WHAT_TO_PLANT.search(q):
        return True
    return bool(_WHICH_CROP.search(q)) and not _ANOTHER_SUBJECT.search(q)


def planting_answer(
    question: str, *, owner: bool, ordinary: FieldAnswer | None = None, lead: str = "", **context
) -> FieldAnswer:
    """Adds what choosing a crop needs. It never takes away what the ordinary answer said.

    ``ordinary`` and ``lead`` hold the reading, the critical or conflict wording and the
    receipt of a question that also asks for a value. Surface EC is never a root-zone average.
    """
    q = _normalize(question)
    trees = re.search(r"اشجار|شجرة|بستان|عنب|مانجو|لوز|تفاح|نخيل|زيتون|trees?|orchard", q)
    # Free text can refer to a neighbour, another place or a past season.
    # Only an unqualified request or an explicit current field can show owner data.
    current = re.fullmatch(
        r"(?:(?:ماذا|ما ذا|ويش|ايش|اش|وش|شو|شنو|ايه) (?:[ان]زرع|[ان]غرس)"
        r"(?: في (?:حقلي|الحقل|هذا الحقل|هذه الارض|ارضي))?"
        r"|what (?:should|can) (?:i|we) (?:grow|plant)(?: (?:on|in) (?:this|my) field)?)"
        r"[؟?!.]*",
        " ".join(q.split()),
    )
    lines, sources = [], ()
    if ordinary or lead:
        lines.append(ordinary.text if ordinary else lead)
        sources = ordinary.sources if ordinary else ()
    lines.append("لاختيار المحصول، حدّد الحقل والموسم والمساحة وهدفك من الزراعة.")
    surface = None
    if owner and current and not lines[1:]:
        # Same receipt, date, depth, scope and conflict checks as a question for the reading.
        surface = field_answer(
            "كم ملوحة التربة السطحية؟", "surface_sample_verification_required", **context
        )
    if surface:
        lines.append(surface.text)
        sources = surface.sources
        if not sources:
            lines.append("يلزم تحليل سطحي معتمد بعمق وتاريخ واضحين.")
        elif context["state"].get("season_id"):
            now = datetime.now(UTC)
            soil = context["state"]["soil"]
            measured = salinity_by_depth(_lab_ec_readings(soil["layers"], now), now.date())
            if measured.get("status") == "complete" and not measured["critical"]:
                value = measured["surface"]["value"]
                lines.append("فرز أولي للإنبات فقط بحسب بطاقات الحبوب، دون تقدير الغلة.")
                for label, limit in GERMINATION_SCREEN.values():
                    label = "القمح الطري" if label == "القمح" else label
                    verb = "يتجاوز" if value > limit else "ضمن"
                    lines.append(f"القياس {verb} حد إنبات {label} البالغ {limit:g} dS/m.")
                lines.append("تحتاج الذرة الرفيعة إلى حد إنبات موثّق.")
    elif not (ordinary or lead):
        # Nothing was looked up here, so nothing is said to be missing.
        lines.append("لعرض قراءة ملوحة الحقل المسجّلة اختر الحقل واسأل: كم ملوحة التربة السطحية؟")
    lines.append(
        "أحتاج ملوحة منطقة الجذور ECe ودرجة حموضة التربة ومناخ الموسم."
        " للريّ أحتاج تحليل الماء ECw وتصريف المصدر وساعات التشغيل للتحقق من كفاية الموسم والذروة."
        " للبعل أحتاج توزيع المطر الفعّال."
    )
    if trees:
        lines.append("للبستان حدّد الصنف والأصل والتلقيح واحتياج البرودة وتاريخ الصقيع عند الإزهار.")
    lines.append("الترتيب معلّق حتى تكتمل الأدلة. ما الموسم ونظام الري؟")
    return FieldAnswer(" ".join(lines), "planting_inputs_required", sources)
