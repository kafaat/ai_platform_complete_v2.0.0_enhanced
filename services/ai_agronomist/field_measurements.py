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
from typing import Any

from shared.ai.structured_advisory import AdvisoryRejected, fact_catalog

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
    "precipitation_mm": ("الهطول", "مم"),
}
_INDICES = ("ndvi", "ndre", "ndmi", "msi")
_EC_UNITS = {"dS/m": "dS/m"}
#: The soil properties whose acceptance the profile proves by itself: a dynamic one that is stale
#: or not accepted is named in the gate's reasons, an EC that is not accepted carries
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
_MAX_SOIL = 12


def acquisition_day(value: Any) -> str | None:
    """Use the calendar day recorded by the owner; reject malformed timestamps."""
    if isinstance(value, dict):
        for key in ("date", "acquisition_date", "acquisition_datetime"):
            if day := acquisition_day(value.get(key)):
                return day
        return None
    if not isinstance(value, str) or value[10:11] not in {"", "T", " "}:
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
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if at.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _number(value: float) -> str:
    """The owner's number to four decimals; a smaller one is never written as zero."""
    short = round(value, 4)
    if not short and value:
        return format(Decimal(f"{value:.3g}"), "f")
    return str(int(short)) if short == int(short) else str(short)


def _weather(product: Mapping[str, Any], facts: Mapping[str, dict]) -> str:
    current = product["products"]["current"]
    at = _instant(current.get("valid_time")) or _instant(current.get("observed_at"))
    shown = [
        f"{name} {_number(fact['value'])} {unit}"
        for key, (name, unit) in _WEATHER.items()
        if (fact := facts.get(f"/weather/products/current/{key}"))
    ]
    if not at or not shown:
        return ""
    return f" الطقس من خدمة الطقس لا من محطة في الحقل ({at}): {'، '.join(shown)}."


def _spectral(product: Mapping[str, Any], facts: Mapping[str, dict], days: Mapping) -> str:
    shown = [
        f"{index.upper()} {_number(facts[path]['value'])} (تاريخ الالتقاط {days[index]})"
        for index in _INDICES
        if days.get(index) and (path := f"/spectral/indices/{index}") in facts
    ]
    return f" متوسط الحقل من مؤشرات الصور: {'، '.join(shown)}." if shown else ""


def _soil_reading(name: str, item: Mapping[str, Any], depth: tuple, conflicts: Any) -> str | None:
    label, units = _SOIL[name]
    value, at = item.get("value"), _instant(item.get("observed_at"))
    source = _SOIL_SOURCES.get(item.get("selected_source"))
    unit = units.get(item.get("unit"))
    if (
        type(value) not in (int, float)
        or not (at and source and unit)
        or item.get("evidence_class") != "measured"
        or item.get("verification_required") is not False
    ):
        return None
    place = f"عمق {_number(depth[0])}–{_number(depth[1])} سم"
    if (item.get("uncertainty") or {}).get("depth_declared") is False:
        place += " مفترض"  # the device named no depth
    disputed = any(
        isinstance(one, dict)
        and one.get("property") == name
        and (one.get("depth_from_cm"), one.get("depth_to_cm")) == depth
        and one.get("simultaneous") is not False
        for one in conflicts or ()
    )
    note = "، توجد قراءة أخرى مختلفة" if disputed else ""
    return f"{label} {_number(value)} {unit} ({place}، {at}، {source}{note})"


def _soil(product: Mapping[str, Any]) -> str:
    shown, unproved = [], set()
    withheld = 0
    layers = sorted(product["layers"], key=lambda one: (one["depth_from_cm"], one["depth_to_cm"]))
    for layer in layers:
        depth = (layer["depth_from_cm"], layer["depth_to_cm"])
        for name in sorted(layer["properties"]):
            if name not in _SOIL:
                unproved.add(_SOIL_UNPROVED.get(name, "خصائص أخرى"))
            elif told := _soil_reading(
                name, layer["properties"][name], depth, product.get("conflicts")
            ):
                shown.append(told)
            else:
                withheld += 1
    if not shown:
        return ""
    withheld += len(shown[_MAX_SOIL:])
    text = f" التربة: {'، '.join(shown[:_MAX_SOIL])}."
    if withheld:
        text += f" ولم تُعرض {withheld} قراءات تربة أخرى."
    if unproved:
        names = sorted(unproved - {"خصائص أخرى"}) + sorted(unproved & {"خصائص أخرى"})
        text += f" خصائص تربة أخرى لا يثبت الملف قبول جودتها، فلم تُعرض: {'، '.join(names)}."
    return text


def measurements_ar(
    state: Any, *, field_id: str, day: str | None = None, scene_indices: Iterable[str] = ()
) -> str:
    """Sentences to append to an evidence answer. ``state`` is the owner's own snapshot only.

    With ``day``: the indices of ``scene_indices`` acquired on that day, and nothing of another.
    """
    try:
        facts = fact_catalog(state, field_id=field_id)
    except AdvisoryRejected:
        return " تعذّر التحقّق من سلامة قياسات الحقل، فلم تُعرض."
    vouched = {path.split("/")[1] for path in facts}
    spectral = state.get("spectral") if "spectral" in vouched else None
    if day:
        days = {ix: day for ix in scene_indices if spectral and index_day(spectral, ix) == day}
        return _spectral(spectral or {}, facts, days) or " لا يتوفر مؤشر مؤهّل بهذا التاريخ."
    told = {}
    for name in vouched & {"weather", "soil", "spectral"}:
        try:
            if name == "weather":
                told[name] = _weather(state[name], facts)
            elif name == "soil":
                told[name] = _soil(state[name])
            else:
                days = {index: index_day(spectral, index) for index in _INDICES}
                told[name] = _spectral(spectral, facts, days)
        except (AttributeError, KeyError, TypeError):
            continue  # not the shape its owner publishes: named below, without a value
    answer = "".join(told.get(name, "") for name in _PRODUCTS) or " لا يتوفر للحقل قياس موثّق."
    held = [
        label
        for name, label in _PRODUCTS.items()
        if isinstance(state.get(name), dict) and not told.get(name)
    ]
    absent = [label for name, label in _PRODUCTS.items() if not isinstance(state.get(name), dict)]
    if held:
        answer += (
            f" بيانات موجودة لم تُعرض قيمها، لأن مالكها قيّد استعمالها أو لم يذكر وحدتها أو وقتها:"
            f" {'، '.join(held)}."
        )
    if absent:
        answer += f" غير متوفر: {'، '.join(absent)}."
    return answer
