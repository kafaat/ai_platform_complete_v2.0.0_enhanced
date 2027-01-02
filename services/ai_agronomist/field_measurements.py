"""The verified readings of a field, as a sentence for the person who asked for them.

ADVISOR-ANSWER-SHOWS-NO-MEASUREMENT-01. The evidence answer named its sources and never a value,
so «ما القياسات؟» got the same general text whatever the owners had measured.

Nothing is judged here. ``fact_catalog`` says which product its owner vouches for (and checks the
digests of the snapshot); a product it leaves out is named without its numbers. A value is shown
only with its unit and the time it was taken, and a soil value also with its depth and source.
A list of readings: no threshold, no verdict, no advice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from math import isfinite
from typing import Any

from shared.ai.structured_advisory import (
    AdvisoryRejected,
    _measurement_withheld,
    fact_catalog,
    verified_soil_layers,
    water_stress_unconfirmed,
)
from shared.contracts.soil.moisture_policy import (
    DYNAMIC_PROPERTY_TTL_S,
    FRESH,
    STALE,
    classify_freshness,
    reading_age_s,
)
from shared.contracts.soil.salinity_evidence import MIN_CONFIDENCE, is_current_salinity_date

from .evidence_contract import MAX_SCENE_AGE_DAYS, _scene_age_days, _scene_day

_PRODUCTS = {
    "weather": "الطقس",
    "water": "الميزان المائي",
    "soil": "التربة",
    "spectral": "مؤشرات الصور",
}
_WEATHER = {
    "temperature_c": ("الحرارة", "°م"),
    "humidity_pct": ("الرطوبة النسبية", "%"),
    "wind_speed_ms": ("سرعة الريح", "م/ث"),
    # The provider's own short interval before that time. It says nothing of the night or the day.
    "precipitation_mm": ("الهطول في آخر فترة رصد قصيرة لا في اليوم كله", "مم"),
}
_INDICES = ("ndvi", "ndre", "ndmi", "msi")
_EC_UNITS = {"dS/m": "dS/m"}
#: The soil properties whose acceptance the profile proves by itself: a dynamic one that was stale
#: or not accepted when the profile was composed is named in the gate's reasons (its age is asked
#: again below, the stored profile being served as it is), an EC that is not accepted carries
#: ``verification_required`` (soil-service, profile_composer._MARKED_EC). Another accepted
#: property can pass the gate for any other one, so the rest are named without their values.
_SOIL = {
    "soil_moisture": (
        "رطوبة التربة",
        {
            "vwc_pct": "% حجميًا",
            "available_pct": "% من الماء المتاح",
            "m3/m3": "م³/م³",
            "m³/m³": "م³/م³",
            "%": "% (أساس النسبة غير معلن)",
        },
    ),
    "soil_temperature": ("حرارة التربة", {"degC": "°م"}),
    "ec": ("ملوحة مستخلص العجينة المشبعة ECe", _EC_UNITS),
    "bulk_ec": ("التوصيل الكهربائي الظاهري للتربة (ليس ECe)", _EC_UNITS),
    "pore_water_ec": ("توصيل ماء المسام (ليس ECe)", _EC_UNITS),
}
_SOIL_UNPROVED = {
    "ph": "الحموضة",
    "nitrogen": "النيتروجين",
    "phosphorus": "الفوسفور",
    "potassium": "البوتاسيوم",
    "organic_matter": "المادة العضوية",
    "texture": "القوام",
}
_SOIL_SOURCES = {"laboratory": "مختبر", "sensor": "حسّاس", "field": "قياس حقلي"}
#: soil-service, profile_composer._DYNAMIC_PROPERTIES: they change within hours.
_DYNAMIC = {"soil_moisture", "soil_temperature", "pore_water_ec"}
_MAX_SOIL = 12
#: What a snapshot of another shape than its owner publishes raises when it is read.
_MISSHAPEN = (AttributeError, KeyError, TypeError, ValueError, OverflowError)


class _Held(Exception):
    """Not a proved reading."""


class _Stale(Exception):
    """A proved reading of what changes within hours, taken too long ago."""


def acquisition_day(value: Any) -> str | None:
    """Use the calendar day recorded by the owner; reject malformed timestamps."""
    if isinstance(value, dict):
        for key in ("date", "acquisition_date", "acquisition_datetime"):
            if day := acquisition_day(value.get(key)):
                return day
        return None
    if not isinstance(value, str) or value[10:11] not in {"", "T", " "}:
        return None
    # Validate the offset before Python can normalize e.g. +00:75.
    # Retain the owner's calendar date for matching the selected acquisition.
    if _scene_day(value) is None:
        return None
    try:
        day = datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        return None
    return day if day == value[:10] else None


def index_day(spectral: Mapping[str, Any], index: str) -> str | None:
    """The day this index itself was acquired. A scene date alone does not date a value."""
    provenance = spectral.get("index_provenance") or {}
    record = provenance.get(index) if isinstance(provenance, dict) else None
    if not isinstance(record, dict):
        # The legacy top-level acquisition date belongs to NDVI alone.
        record = spectral if index == "ndvi" else {}
    return acquisition_day(record.get("acquisition_date"))


def _instant(value: Any) -> str | None:
    """A time that names an instant, in UTC. A wall clock without its offset names none."""
    if not isinstance(value, str) or _scene_day(value) is None:
        return None
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if at.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _number(value: float) -> str:
    """The owner's number to four decimals; a smaller one is never written as zero."""
    short = round(value, 4)
    if abs(value) >= 1e6 or (value and abs(value) < 1e-6):
        return f"{value:.3g}"  # no reading of a field: not hundreds of digits either
    if not short and value:
        return format(Decimal(f"{value:.3g}"), "f")
    return str(int(short)) if short == int(short) else str(short)


# Each of the three below returns its readings, and what it leaves out by name.
def _weather_stamp(current: Mapping[str, Any]) -> Any:
    """A malformed primary instant must not inherit another observation's time."""
    stamp = current.get("valid_time")
    return current.get("observed_at") if stamp is None else stamp


def _weather(
    product: Mapping[str, Any], facts: Mapping[str, dict], now: datetime
) -> tuple[str, str]:
    current = product["products"]["current"]
    stamp = _weather_stamp(current)
    at = _instant(stamp)
    if not at or datetime.fromisoformat(stamp) > now:
        return "", ""
    shown, gone = [], []
    for key, (name, unit) in _WEATHER.items():
        if fact := facts.get(f"/weather/products/current/{key}"):
            shown.append(f"{name} {_number(fact['value'])} {unit}")
        else:
            gone.append(name)
    if not shown:
        return "", ""
    text = f" الطقس من خدمة الطقس لا من محطة في الحقل ({at}): {'، '.join(shown)}."
    return text, f" لا قيمة صالحة من الطقس لـ: {'، '.join(gone)}." if gone else ""


def scene_warning(day: str, now: datetime | None) -> str:
    """Apply the existing scene-age policy only to the reading being displayed."""
    age = _scene_age_days(day, now)
    if age is None or age <= MAX_SCENE_AGE_DAYS:
        return ""
    return f" (الصورة قديمة، عمرها {age} يومًا. هذه قراءة تاريخية ولا تصف حالة الحقل اليوم)"


def _spectral(
    product: Mapping[str, Any], facts: Mapping[str, dict], days: Mapping, now: datetime | None
) -> tuple[str, str]:
    known = [ix for ix in _INDICES if f"/spectral/indices/{ix}" in facts]
    future = {ix for ix in known if (_scene_age_days(days.get(ix), now) or 0) < 0}
    shown = [
        f"{ix.upper()} {_number(facts[f'/spectral/indices/{ix}']['value'])}"
        f" (تاريخ الالتقاط {days[ix]}){scene_warning(days[ix], now)}"
        for ix in known
        if days.get(ix) and ix not in future
    ]
    if not shown:
        return "", ""
    undated = "، ".join(ix.upper() for ix in known if not days.get(ix))
    note = f" مؤشرات بلا تاريخ التقاط لم تُعرض: {undated}." if undated else ""
    text = f" متوسط الحقل من مؤشرات الصور: {'، '.join(shown)}."
    if water_stress_unconfirmed(product):
        text += " لا يكفي ذلك لتأكيد إجهاد مائي أو نفيه."
    return text, note


def _soil_withheld(record: Mapping[str, Any], field_id: str) -> bool:
    """A verified profile cannot override a veto on a layer, sample or alternative."""
    return _measurement_withheld(record, "soil", field_id)


def _highest_laboratory(item: Mapping[str, Any], now: datetime, field_id: str) -> str:
    """A higher accepted laboratory ECe that the selected one stands before. The owner lists every
    one of the layer: of another zone or day, it is not told by "another differs"."""
    higher = [
        one
        for one in item.get("alternatives") or ()
        if one.get("source_type") == "laboratory"
        and one.get("accepted") is True
        and not _soil_withheld(one, field_id)
        and one.get("unit") in _EC_UNITS
        and type(one.get("value")) in (int, float)
        and isfinite(one["value"])
        and one["value"] > item["value"]
        and _instant(one.get("observed_at"))
        and type(one.get("confidence")) in (float, int)
        and MIN_CONFIDENCE <= one["confidence"] <= 1
        and datetime.fromisoformat(one["observed_at"]) <= now
        and is_current_salinity_date(
            datetime.fromisoformat(one["observed_at"]).astimezone(UTC).date(), now.date()
        )
    ]
    if not higher:
        return ""
    top = max(higher, key=lambda one: one["value"])
    day = _instant(top["observed_at"])[:10]
    return f"، وأعلى نتيجة مختبر مقبولة لهذا العمق {_number(top['value'])} dS/m بتاريخ {day}"


def _soil_reading(
    name: str,
    item: Mapping[str, Any],
    depth: tuple,
    conflicts: Any,
    now: datetime,
    *,
    field_id: str,
) -> str:
    """The reading in words. ``_Held`` when it is not proved, ``_Stale`` when it was and is old."""
    label, units = _SOIL[name]
    value, at = item.get("value"), _instant(item.get("observed_at"))
    source = item.get("selected_source")
    unit = units.get(item.get("unit"))
    if (
        type(value) not in (int, float)
        or not all(type(d) in (float, int) for d in depth)
        or not all(map(isfinite, (value, *depth)))
        or not 0 <= depth[0] < depth[1]
        or not (at and source in _SOIL_SOURCES and unit)
        or _soil_withheld(item, field_id)
        or item.get("evidence_class") != "measured"
        or item.get("verification_required") is not False
    ):
        raise _Held
    if name == "soil_moisture":
        # Check the owner's scale before rounding. A volumetric fraction is not a percent.
        upper = 1 if item["unit"] in {"m3/m3", "m³/m³"} else 100
        if not 0 <= value <= upper:
            raise _Held
    if name in {"ec", "bulk_ec", "pore_water_ec"} and value < 0:
        raise _Held
    laboratory = source == "laboratory"
    stamp = datetime.fromisoformat(item["observed_at"])
    if stamp > now:
        raise _Held
    if name == "soil_moisture" and not 0 <= value <= 100:
        raise _Held
    if name == "ec" and laboratory:
        score = item.get("confidence")
        if type(score) not in (int, float) or not MIN_CONFIDENCE <= score <= 1:
            raise _Held
        if not is_current_salinity_date(stamp.astimezone(UTC).date(), now.date()):
            raise _Held
    if name in _DYNAMIC:
        # The profile was accepted when it was composed, and is stored: its reading ages since.
        age = reading_age_s(datetime.fromisoformat(item["observed_at"]), now)
        freshness = classify_freshness(age, DYNAMIC_PROPERTY_TTL_S)
        if freshness != FRESH:  # of a time to come, it is not old
            raise _Stale if freshness == STALE else _Held
    if name == "ec" and not laboratory:
        label = "توصيل كهربائي لم يُقس في مختبر (ليس ECe)"
    if laboratory and at.endswith(" 00:00 UTC"):
        at = at[:10]  # a sample known by its day alone
    place = f"عمق {_number(depth[0])}–{_number(depth[1])} سم"
    if (item.get("uncertainty") or {}).get("depth_declared") is False:
        place += " مفترض"  # the device named no depth
    note = _highest_laboratory(item, now, field_id) if name == "ec" and laboratory else ""
    if not note and any(
        isinstance(one, dict)
        and one.get("property") == name
        and (one.get("depth_from_cm"), one.get("depth_to_cm")) == depth
        and one.get("simultaneous") is not False
        for one in conflicts or ()
    ):
        note = "، توجد قراءة أخرى مختلفة"
    return f"{label} {_number(value)} {unit} ({place}، {at}، {_SOIL_SOURCES[source]}{note})"


def _soil(
    product: Mapping[str, Any], now: datetime, *, field_id: str, advisor_inventory: bool
) -> tuple[str, str]:
    readings, unproved = [], set()
    moisture_depths = set()
    moisture_gap = ""
    held = stale = 0
    layers = sorted(product["layers"], key=lambda one: (one["depth_from_cm"], one["depth_to_cm"]))
    for layer in layers:
        depth = (layer["depth_from_cm"], layer["depth_to_cm"])
        for name in sorted(layer["properties"]):
            if name not in _SOIL:
                unproved.add(_SOIL_UNPROVED.get(name, "خصائص أخرى"))
                continue
            try:
                if _soil_withheld(layer, field_id):
                    raise _Held
                item = layer["properties"][name]
                if advisor_inventory and name == "soil_moisture":
                    if (item.get("uncertainty") or {}).get("depth_declared") is False:
                        raise _Held
                    if depth in moisture_depths:
                        moisture_gap = "عمق مكرر"
                    moisture_depths.add(depth)
                text = _soil_reading(
                    name, item, depth, product.get("conflicts"), now, field_id=field_id
                )
                readings.append((name, text))
            except _Stale:
                if advisor_inventory and name == "soil_moisture":
                    moisture_gap = "طبقة قديمة"
                stale += 1
            except (_Held, *_MISSHAPEN):
                held += 1
    # As in the directed answer, do not report a partial moisture profile as current.
    shown = [t for name, t in readings if name != "soil_moisture" or not moisture_gap]
    more = len(shown[_MAX_SOIL:])
    text = f" التربة: {'، '.join(shown[:_MAX_SOIL])}." if shown else ""
    note = f" وللتربة قراءات أخرى لم تُعرض لكثرتها، عددها {more}." if more else ""
    if moisture_gap:
        note += f" حُجبت رطوبة التربة لوجود {moisture_gap}."
    if stale:
        hours = DYNAMIC_PROPERTY_TTL_S // 3600
        note += (
            f" قراءات تربة تتغير خلال ساعات ومضى عليها أكثر من {hours} ساعات فلم تُعرض،"
            f" عددها {stale}."
        )
    if held:
        note += (
            " قراءات تربة لم تُعرض لأن جودتها لم تُقبل أو لأنها بلا عمق معلن أو وحدة معروفة أو وقت"
            f" أو مصدر قياس، عددها {held}."
        )
    if unproved:
        names = sorted(unproved - {"خصائص أخرى"}) + sorted(unproved & {"خصائص أخرى"})
        note += f" خصائص تربة لا يثبت الملف قبول جودتها، فلم تُعرض: {'، '.join(names)}."
    return text, note if shown or not note else f" التربة:{note}"


def measurements_ar(
    state: Any,
    *,
    field_id: str,
    day: str | None = None,
    scene_indices: Iterable[str] = (),
    permitted: set[str] | None = None,
    now: datetime | None = None,
) -> str:
    """Text-only compatibility wrapper; receipts use the sources returned by the renderer."""
    return render_measurements(
        state, field_id=field_id, day=day, scene_indices=scene_indices, permitted=permitted, now=now
    )[0]


def render_measurements(
    state: Any,
    *,
    field_id: str,
    day: str | None = None,
    scene_indices: Iterable[str] = (),
    permitted: set[str] | None = None,
    permitted_indices: set[str] | None = None,
    now: datetime | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Sentences to append to an evidence answer. ``state`` is the owner's own snapshot only.

    With ``day``: the indices of ``scene_indices`` acquired on that day, and nothing of another.
    """
    try:
        facts = fact_catalog(state, field_id=field_id)
    except (AdvisoryRejected, *_MISSHAPEN):
        return " تعذّر التحقّق من سلامة قياسات الحقل، فلم تُعرض.", ()
    if permitted_indices is not None:
        facts = {
            path: fact
            for path, fact in facts.items()
            if not path.startswith("/spectral/indices/")
            or path.rsplit("/", 1)[-1] in permitted_indices
        }
    now = now or datetime.now(UTC)
    vouched = {path.split("/")[1] for path in facts} - {"soil"}
    if verified_soil_layers(state, field_id=field_id):
        vouched.add("soil")
    if permitted is not None:
        vouched &= permitted
    spectral = state.get("spectral") if "spectral" in vouched else None
    if day:
        days = {
            ix: day
            for ix in _INDICES
            if ix in scene_indices and spectral and index_day(spectral, ix) == day
        }
        shown = _spectral(spectral or {}, facts, days, now)[0]
        if shown:
            return shown, ("spectral",)
        return " لا يتوفر مؤشر مؤهّل بهذا التاريخ.", ()
    told: dict[str, tuple[str, str]] = {}
    for name in vouched & {"weather", "soil", "spectral"}:
        try:
            if name == "weather":
                told[name] = _weather(state[name], facts, now)
            elif name == "soil":
                # The advisor passes an explicit list of permitted products. A standalone
                # inventory can label an assumed depth but cannot use it to answer chat.
                told[name] = _soil(
                    state[name],
                    now or datetime.now(UTC),
                    field_id=field_id,
                    advisor_inventory=permitted is not None,
                )
            else:
                days = {index: index_day(spectral, index) for index in _INDICES}
                told[name] = _spectral(spectral, facts, days, now)
        except _MISSHAPEN:
            continue  # not the shape its owner publishes: named below, without a value
    answer = "" if any(shown for shown, _ in told.values()) else " لا يتوفر للحقل قياس موثّق."
    answer += "".join("".join(told[name]) for name in _PRODUCTS if name in told)
    held = [
        label
        for name, label in _PRODUCTS.items()
        if isinstance(state.get(name), dict) and not any(told.get(name, ()))
    ]
    absent = [label for name, label in _PRODUCTS.items() if not isinstance(state.get(name), dict)]
    if held:
        answer += (
            " بيانات موجودة لم تُعرض قيمها، لأن مالكها قيّد استعمالها، أو لم يثبت قبولها، أو لم"
            f" يذكر وحدتها أو وقتها، أو لا قراءة مقيسة فيها: {'، '.join(held)}."
        )
    if absent:
        answer += f" غير متوفر: {'، '.join(absent)}."
    return answer, tuple(sorted(name for name, (shown, _) in told.items() if shown))
