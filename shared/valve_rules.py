"""The schedule of a valve rule as a person reads and edits it (ADR-0063, ADR-0068). Pure, no I/O.

actuator-service decides when a rule opens (``_rule_day``). Here is the same schedule on the other
clock, what an old rule becomes when it is converted, what may be changed from the settings, and
what its owner must look at. A close is never limited: no hours, no days, no daily limit, no cooldown.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, NamedTuple

from shared.actuation_killswitch import is_safe_direction
from shared.agronomy.agronomic_settings import SettingRefused
from shared.farm_clock import farm_zone

FARM, OLD = "farm_local", "utc"
#: The table's default, which a rule without a limit has.
NO_LIMIT = 999
MAX_COOLDOWN_SEC = 7 * 86_400
_HOURS = ("time_window_start", "time_window_end")
EDITABLE = (*_HOURS, "days_of_week", "max_daily_runs", "cooldown_sec")
CLOSE_IS_NEVER_LIMITED = (
    "close_rule_is_never_limited",
    "هذه قاعدة إغلاق: لا تقيّدها ساعات ولا أيّام ولا حدّ يوميّ ولا مهلة، ولا تُحوَّل. تُغلق متى تحقّق شرطها.",
)
#: What a rule does and to what: not edited here, and part of what the person decided on.
_SHOWN = (
    "enabled",
    "action_command",
    "action_device",
    "field_id",
    "trigger_sensor",
    "trigger_operator",
    "trigger_threshold",
)
_CLOCK = re.compile(r"\d\d:\d\d(:\d\d(\.\d{1,6})?)?")


class Schedule(NamedTuple):
    """Hours and days on one clock. No hours is the whole day, no days is every day; days count from
    0, Monday, and are the day the hours begin on."""

    start: time | None = None
    end: time | None = None
    days: tuple[int, ...] | None = None

    def shown(self) -> dict[str, Any]:
        return {
            "start": self.start and self.start.isoformat(),
            "end": self.end and self.end.isoformat(),
            "days": None if self.days is None else list(self.days),
        }


def schedule_of(rule: Mapping[str, Any]) -> Schedule:
    """The stored schedule as the actuator reads it: half a window is none, no days is all seven, and
    a number that is no day matches none."""
    start, end = (rule[name] for name in _HOURS)
    whole = start is None or end is None
    written = rule["days_of_week"]
    days = tuple(day for day in range(7) if day in (written or ()))
    return Schedule(
        None if whole else start,
        None if whole else end,
        None if not written or len(days) == 7 else days,
    )


def shifted(schedule: Schedule, by: timedelta) -> Schedule:
    """The same instants on a clock that shows ``by`` more. A start that passes midnight on the way
    takes the days with it."""
    start, end, days = schedule
    if start is None or end is None:
        if days is None or not by:
            return schedule
        start, end = time.min, time.max
    first = date(2001, 1, 1)
    begins = datetime.combine(first, start) + by
    ends = (datetime.combine(first, end) + by).time()
    if days is not None:
        days = tuple(sorted((day + (begins.date() - first).days) % 7 for day in days))
    if (begins.time(), ends) == (time.min, time.max):
        return Schedule(None, None, days)
    return Schedule(begins.time(), ends, days)


def offset_of(zone: tzinfo, now: datetime) -> timedelta:
    return now.astimezone(zone).utcoffset() or timedelta(0)


def moves_its_clocks(zone: tzinfo, now: datetime) -> bool:
    """Whether the zone's clocks move in the year to come."""
    return len({offset_of(zone, now + timedelta(days=15 * step)) for step in range(25)}) > 1


def checked_zone(name: Any) -> str:
    # farms.timezone holds 40 characters.
    if not isinstance(name, str) or len(name) > 40 or farm_zone(name) is None:
        raise SettingRefused(
            "farm_timezone_invalid",
            "اختر المنطقة الزمنيّة باسم مكانها في القائمة، مثل Asia/Aden. لا تُقبل UTC ولا فرقٌ بالساعات.",
        )
    return name


def _digest(seen: Any) -> str:
    return hashlib.sha256(json.dumps(seen, default=str).encode()).hexdigest()[:16]


def version_of(rule: Mapping[str, Any], zone_name: Any, now: datetime) -> str:
    """What the person saw: the stored values and the clock they were shown on. The runs of a rule
    are not in it, so a rule that opens meanwhile can still be saved."""
    zone = farm_zone(zone_name)
    seen = [rule.get("time_basis"), *(rule[name] for name in (*_SHOWN, *EDITABLE))]
    return _digest([*seen, zone_name, zone and offset_of(zone, now)])


def rules_version_of(rules: list[Mapping[str, Any]], zone_name: Any, now: datetime) -> str:
    """The opening rules that move with the farm's clock, as the person saw them."""
    return _digest(
        sorted(
            [str(rule["rule_id"]), version_of(rule, zone_name, now)]
            for rule in rules
            if rule.get("time_basis") == FARM and not is_safe_direction(rule["action_command"])
        )
    )


def conversions(rule: Mapping[str, Any], zone: tzinfo, now: datetime) -> dict[str, Schedule]:
    """The two things the hours of an old rule can have meant, on the farm's clock: the same instants
    as until now, or the same figures, which then stand for other instants."""
    stored = schedule_of(rule)
    return {"same_time": shifted(stored, offset_of(zone, now)), "same_hours": stored}


def known_days(rule: Mapping[str, Any]) -> bool:
    return all(day in range(7) for day in rule["days_of_week"] or ())


def _refuse(code: str, message_ar: str):
    raise SettingRefused(code, message_ar)


def _hour(value: Any) -> time | None:
    if value is None:
        return None
    if isinstance(value, str) and _CLOCK.fullmatch(value) and value.isascii():
        try:
            return time.fromisoformat(value)
        except ValueError:  # 25:00
            pass
    return _refuse("rule_hours_invalid", "اكتب الساعة هكذا: 06:30، من 00:00 إلى 23:59.")


def _whole(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def checked_edit(rule: Mapping[str, Any], asked: Mapping[str, Any]) -> dict[str, Any]:
    """The columns ``asked`` changes, or ``SettingRefused`` with the reason."""
    if other := sorted(set(asked) - set(EDITABLE)):
        _refuse(
            "rule_value_is_not_a_setting",
            f"لا يُعدَّل هذا من الإعدادات: {str(other[0])[:60]}. مدّة الفتح القصوى والإيقاف الطارئ والإغلاق"
            " ليست إعدادات.",
        )
    if not asked:
        _refuse("rule_change_empty", "لم تحدّد ما تريد تعديله.")
    if is_safe_direction(rule["action_command"]):
        _refuse(*CLOSE_IS_NEVER_LIMITED)
    values = dict(asked)
    if set(values) & {*_HOURS, "days_of_week"} and rule.get("time_basis") != FARM:
        _refuse(
            "rule_is_on_utc", "ساعات هذه القاعدة بتوقيت UTC. حوّلها أوّلًا إلى توقيت المزرعة ثم عدّلها."
        )
    if set(values) & set(_HOURS):
        start, end = (_hour(values.get(name)) for name in _HOURS)
        # One of the two alone is refused, also a null: it would clear the other unseen.
        if not set(_HOURS) <= set(values) or (start is None) != (end is None):
            _refuse(
                "rule_hours_incomplete", "حدّد بداية الساعات ونهايتها معًا، أو اتركهما لليوم كلّه."
            )
        if start is not None and start == end:
            _refuse("rule_hours_empty", "البداية والنهاية ساعة واحدة، فلن تفتح القاعدة أبدًا.")
        values |= dict(zip(_HOURS, (start, end), strict=True))
    if "days_of_week" in values and (days := values["days_of_week"]) is not None:
        if not (isinstance(days, list) and days and all(_whole(day, 0, 6) for day in days)):
            # The actuator takes an empty list for every day.
            _refuse("rule_days_invalid", "اختر يومًا واحدًا على الأقلّ من أيّام الأسبوع.")
        values["days_of_week"] = sorted(set(days)) if len(set(days)) < 7 else None
    if "max_daily_runs" in values and not _whole(values["max_daily_runs"], 1, NO_LIMIT):
        # The actuator takes 0 for no limit.
        _refuse(
            "rule_daily_limit_invalid",
            f"الحدّ اليوميّ عدد صحيح من 1 إلى {NO_LIMIT}. لإيقاف القاعدة لا يُكتب صفر.",
        )
    if "cooldown_sec" in values and not _whole(values["cooldown_sec"], 0, MAX_COOLDOWN_SEC):
        _refuse("rule_cooldown_invalid", "المهلة بين فتحتين من صفر إلى سبعة أيّام.")
    return values


def _day_of(schedule: Schedule, moment: datetime, zone: tzinfo) -> date:
    """The day the actuator counts ``moment`` in (``_rule_day``): after midnight, that of the evening
    the hours began on. Outside the hours, the day on the calendar."""
    local, (start, end, _days) = moment.astimezone(zone), schedule
    night = start is not None and end is not None and local.time() <= end < start
    return local.date() - timedelta(days=1 if night else 0)


def checked_conversion(
    rule: Mapping[str, Any], how: Any, zone: tzinfo | None, now: datetime
) -> dict[str, Any]:
    """The columns an old rule gets when it is put on the farm's clock, or ``SettingRefused``."""
    if is_safe_direction(rule["action_command"]):
        _refuse(*CLOSE_IS_NEVER_LIMITED)
    if rule.get("time_basis") == FARM:
        _refuse("rule_is_on_farm_time", "هذه القاعدة على توقيت المزرعة من قبل.")
    if rule.get("time_basis") is None:
        _refuse(
            "rule_clock_not_supported",
            "قاعدة البيانات لا تحفظ بعدُ توقيت القاعدة (الترحيل v338). لا يمكن التحويل قبله.",
        )
    if zone is None:
        _refuse("farm_timezone_missing", "حدّد المنطقة الزمنيّة للمزرعة أوّلًا.")
    if not known_days(rule):
        _refuse("rule_days_invalid", "في أيّام هذه القاعدة رقم لا يدلّ على يوم. تُصحَّح قبل تحويلها.")
    if how not in ("same_time", "same_hours"):
        _refuse(
            "rule_conversion_unknown", "اختر: إبقاء وقت التشغيل الفعليّ، أو إبقاء الأرقام المكتوبة."
        )
    new = conversions(rule, zone, now)[how]
    ran = rule["last_triggered"] and _day_of(new, rule["last_triggered"], zone)
    limit = rule["max_daily_runs"]
    if ran and 1 < limit < NO_LIMIT:
        # Its count was made for the day in UTC, so what is left of today's limit is not known.
        if ran >= _day_of(new, now, zone):
            _refuse(
                "rule_ran_today",
                "فتحت هذه القاعدة اليوم ولها حدّ يوميّ محسوب بتوقيت UTC. حوّلها في يوم لم تفتح فيه بعد.",
            )
    return {
        "time_window_start": new.start,
        "time_window_end": new.end,
        "days_of_week": new.days and list(new.days),
        "last_reset_date": ran or None,
    }


def _span(rule: Mapping[str, Any]) -> tuple[float, float]:
    """The readings that meet the condition of the rule."""
    limit = float(rule["trigger_threshold"])
    return {">": (limit, math.inf), "<": (-math.inf, limit)}.get(
        rule["trigger_operator"][0], (limit, limit)
    )


def without_a_band(opening: Mapping[str, Any], closing: Mapping[str, Any]) -> bool:
    """No reading lies between "open" and "close": the two conditions touch or overlap."""
    (low, high), (from_, to) = _span(opening), _span(closing)
    return max(low, from_) <= min(high, to)


def _same_valve(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    return all(one[k] == other[k] for k in ("action_device", "trigger_sensor", "field_id"))


def notes_of(
    rule: Mapping[str, Any], rules: list[Mapping[str, Any]], zone: tzinfo | None, now: datetime
) -> list[dict[str, str]]:
    """What the owner of the rule must look at. None of it stops a save."""
    said = []

    def note(code: str, message_ar: str) -> None:
        said.append({"code": code, "message_ar": message_ar})

    closes, stored = is_safe_direction(rule["action_command"]), schedule_of(rule)
    if closes:
        if (
            any(stored)
            or (rule["max_daily_runs"] or NO_LIMIT) < NO_LIMIT
            or (rule["cooldown_sec"] or 0) > 0
        ):
            note(
                "close_carries_limits",
                "كُتبت لقاعدة الإغلاق هذه ساعات أو أيّام أو حدّ أو مهلة، ولا يُعمل بها: تُغلق متى تحقّق"
                " شرطها، ولو في أثناء ريّ مقصود. راجعها قبل النشر.",
            )
    else:
        old = rule.get("time_basis") != FARM
        if zone is None and not old:
            note("no_farm_clock", "لا تفتح هذه القاعدة حتى تُحدَّد المنطقة الزمنيّة للمزرعة.")
        if old:
            note(
                "rule_is_on_utc",
                "هذه قاعدة قديمة على توقيت UTC. تبقى عليه حتى تراجعها وتحوّلها.",
            )
        here = conversions(rule, zone, now)["same_time"] if zone and old else stored
        if any(s.start and s.start > s.end for s in (stored, here)):
            note(
                "crosses_midnight",
                "ساعات هذه القاعدة تعبر منتصف الليل. ما بعد منتصف الليل يُحسب لليوم الذي بدأت فيه، في"
                " أيّام الأسبوع وفي الحدّ اليوميّ. راجعها قبل النشر.",
            )
        if not known_days(rule):
            note("days_unknown", "في أيّام هذه القاعدة رقم لا يدلّ على يوم، ولا تفتح فيه.")
    for other in rules:
        pair = (other, rule) if closes else (rule, other)
        if (
            is_safe_direction(other["action_command"]) != closes
            and rule["enabled"]
            and other["enabled"]
            and _same_valve(rule, other)
            and without_a_band(*pair)
        ):
            note(
                "no_band",
                f"لا مجال بين حدّ الفتح وحدّ الإغلاق مع القاعدة «{other['name'] or other['rule_id']}»: قراءة"
                " تتأرجح حول الحدّ قد تفتح الصمّام وتغلقه مرارًا.",
            )
    return said


def shown_rule(
    rule: Mapping[str, Any],
    rules: list[Mapping[str, Any]],
    zone_name: Any,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One rule for the screen: its schedule on both clocks, and what a conversion would make of it.
    ``None`` for a clock that is not known."""
    now = now or datetime.now(UTC)
    zone, stored = farm_zone(zone_name), schedule_of(rule)
    closes, on_farm = is_safe_direction(rule["action_command"]), rule.get("time_basis") == FARM
    by, threshold = zone and offset_of(zone, now), float(rule["trigger_threshold"])

    def both(local: Schedule) -> dict[str, Any]:
        return {"farm": local.shown(), "utc": shifted(local, -by).shown()}

    schedule = {"farm": None, "utc": None}
    if by is not None:
        schedule = both(stored if on_farm else shifted(stored, by))
    if by is None or not on_farm:
        schedule["farm" if on_farm else "utc"] = stored.shown()
    convertible = not closes and rule.get("time_basis") == OLD and zone and known_days(rule)
    return {
        "rule_id": str(rule["rule_id"]),
        "name": rule["name"],
        "enabled": rule["enabled"],
        "closes": closes,
        "field_id": rule["field_id"],
        "field_name": rule["field_name"],
        "device": rule["device_name"] or rule["action_device"],
        "sensor": rule["trigger_sensor"],
        "operator": rule["trigger_operator"],
        "threshold": threshold if math.isfinite(threshold) else None,
        "time_basis": rule.get("time_basis") or OLD,
        "schedule": schedule,
        "max_daily_runs": rule["max_daily_runs"],
        "cooldown_sec": rule["cooldown_sec"],
        "last_triggered": rule["last_triggered"],
        "version": version_of(rule, zone_name, now),
        "notes": notes_of(rule, rules, zone, now),
        "conversions": {how: both(new) for how, new in conversions(rule, zone, now).items()}
        if convertible
        else None,
    }
