"""The schedule of a valve rule on two clocks, and what may be changed of it (ADR-0068).

The judge of a conversion is the function the valve is opened by: ``_rule_day`` of actuator-service.
"""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from shared.agronomy.agronomic_settings import SettingRefused
from shared.valve_rules import (
    Schedule,
    checked_conversion,
    checked_edit,
    checked_zone,
    conversions,
    moves_its_clocks,
    rules_version_of,
    schedule_of,
    shifted,
    shown_rule,
    version_of,
    without_a_band,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
ADEN = ZoneInfo("Asia/Aden")
NOW = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)  # a Thursday


def _the_actuators_rule_day():
    source = (ROOT / "services/actuator-service/actuator_runtime.py").read_text(encoding="utf-8")
    found = [n for n in ast.parse(source).body if getattr(n, "name", "") == "_rule_day"]
    assert len(found) == 1
    names = {"datetime": datetime, "date": date, "timedelta": timedelta, "tzinfo": tzinfo}
    exec(compile(ast.Module(found, []), "rule_day", "exec"), names | {"UTC": UTC}, names)  # noqa: S102
    return names["_rule_day"]


RULE_DAY = _the_actuators_rule_day()


def rule(**over):
    return {
        "rule_id": "r1",
        "name": "قاعدة",
        "enabled": True,
        "trigger_sensor": "soil_moisture",
        "trigger_operator": "<",
        "trigger_threshold": 30,
        "action_device": "valve-1",
        "action_command": "open_valve",
        "max_daily_runs": 999,
        "cooldown_sec": 0,
        "last_triggered": None,
        "time_window_start": None,
        "time_window_end": None,
        "days_of_week": None,
        "time_basis": "utc",
        "field_id": "f1",
        "field_name": "الحقل",
        "device_name": None,
    } | over


def hours(start, end, days=None, **over):
    start, end = (value and time.fromisoformat(value) for value in (start, end))
    return rule(time_window_start=start, time_window_end=end, days_of_week=days, **over)


def refused(call, *args):
    with pytest.raises(SettingRefused) as raised:
        call(*args)
    assert raised.value.message_ar
    return raised.value.code


SCHEDULES = [
    ("03:00", "05:00", None),
    ("22:00", "23:30", [0]),  # Monday in UTC, Tuesday in Aden
    ("20:00", "22:00", [6]),  # its end passes midnight, its start does not
    ("22:00", "06:00", [0, 6]),  # a night already
    ("01:00", "02:00", [0]),  # in New York the day before
    (None, None, [3]),
    (None, None, None),
]


@pytest.mark.parametrize(
    "zone", ["Asia/Aden", "Asia/Kathmandu", "America/New_York", "Pacific/Apia"]
)
@pytest.mark.parametrize("start,end,days", SCHEDULES)
def test_a_rule_kept_at_its_time_opens_at_the_same_instants_as_before(zone, start, end, days):
    opens = RULE_DAY

    def open_at(row, instant, clock):
        day = opens(row, instant, clock)
        return day is not None and day.weekday() in (row["days_of_week"] or range(7))

    old, clock = hours(start, end, days), ZoneInfo(zone)
    new = old | checked_conversion(old, "same_time", clock, NOW)
    instants = [NOW + timedelta(minutes=15 * step) for step in range(4 * 24 * 9)]
    before = [open_at(old, instant, UTC) for instant in instants]
    assert [open_at(new, instant, clock) for instant in instants] == before
    assert any(before)


def test_the_two_meanings_of_the_hours_across_the_day_of_utc():
    old = hours("22:00", "23:30", [0])
    kept = conversions(old, ADEN, NOW)
    assert kept["same_time"] == Schedule(time(1), time(2, 30), (1,))
    assert kept["same_hours"] == Schedule(time(22), time(23, 30), (0,))
    shown = shown_rule(old, [old], "Asia/Aden", NOW)
    monday = {"start": "22:00:00", "end": "23:30:00", "days": [0]}
    tuesday = {"start": "01:00:00", "end": "02:30:00", "days": [1]}
    assert shown["schedule"] == {"utc": monday, "farm": tuesday}
    assert shown["conversions"]["same_time"] == {"utc": monday, "farm": tuesday}
    assert shown["conversions"]["same_hours"] == {
        "farm": monday,
        "utc": {"start": "19:00:00", "end": "20:30:00", "days": [0]},
    }


def test_there_and_back_is_the_same_schedule():
    for start, end, days in SCHEDULES:
        stored = schedule_of(hours(start, end, days))
        for by in (timedelta(hours=3), timedelta(hours=-9, minutes=-30)):
            assert shifted(shifted(stored, by), -by) == stored


def test_half_a_window_and_all_seven_days_limit_nothing():
    assert schedule_of(hours("06:00", None, [0, 1, 2, 3, 4, 5, 6])) == Schedule()
    assert schedule_of(hours(None, None, [])) == Schedule()
    # A number that is no day matches none; it is not every day.
    shown = shown_rule(rule(days_of_week=[7]), [], "Asia/Aden", NOW)
    assert shown["schedule"]["utc"]["days"] == []
    assert "days_unknown" in {note["code"] for note in shown["notes"]}
    assert shown["conversions"] is None


def test_an_edit_is_what_the_actuator_will_read():
    farm = rule(time_basis="farm_local")
    asked = {"time_window_start": "06:30", "time_window_end": "09:00", "days_of_week": [5, 0, 5]}
    assert checked_edit(farm, asked | {"max_daily_runs": 2, "cooldown_sec": 3600}) == {
        "time_window_start": time(6, 30),
        "time_window_end": time(9),
        "days_of_week": [0, 5],
        "max_daily_runs": 2,
        "cooldown_sec": 3600,
    }
    whole = {"time_window_start": None, "time_window_end": None, "days_of_week": list(range(7))}
    assert checked_edit(farm, whole) == dict.fromkeys(whole)


@pytest.mark.parametrize(
    "asked,code",
    [
        ({"time_window_start": "25:00", "time_window_end": "09:00"}, "rule_hours_invalid"),
        ({"time_window_start": "6", "time_window_end": "09:00"}, "rule_hours_invalid"),
        ({"time_window_start": "06:00+03:00", "time_window_end": "09:00"}, "rule_hours_invalid"),
        ({"time_window_start": "٠٦:٠٠", "time_window_end": "09:00"}, "rule_hours_invalid"),
        ({"time_window_start": 600, "time_window_end": "09:00"}, "rule_hours_invalid"),
        ({"time_window_start": "06:00"}, "rule_hours_incomplete"),
        ({"time_window_start": None}, "rule_hours_incomplete"),
        ({"time_window_end": None}, "rule_hours_incomplete"),
        ({"time_window_start": None, "time_window_end": "09:00"}, "rule_hours_incomplete"),
        ({"time_window_start": "06:00", "time_window_end": None}, "rule_hours_incomplete"),
        ({"time_window_start": "06:00", "time_window_end": "06:00"}, "rule_hours_empty"),
        ({"days_of_week": []}, "rule_days_invalid"),  # read as every day
        ({"days_of_week": [7]}, "rule_days_invalid"),
        ({"days_of_week": [True]}, "rule_days_invalid"),
        ({"days_of_week": "0"}, "rule_days_invalid"),
        ({"max_daily_runs": 0}, "rule_daily_limit_invalid"),  # read as no limit
        ({"max_daily_runs": 1000}, "rule_daily_limit_invalid"),
        ({"max_daily_runs": 1.5}, "rule_daily_limit_invalid"),
        ({"max_daily_runs": None}, "rule_daily_limit_invalid"),
        ({"cooldown_sec": -1}, "rule_cooldown_invalid"),
        ({"cooldown_sec": 7 * 86_400 + 1}, "rule_cooldown_invalid"),
        ({}, "rule_change_empty"),
        ({"action_payload": {"duration_sec": 9000}}, "rule_value_is_not_a_setting"),
        ({"enabled": True, "cooldown_sec": 1}, "rule_value_is_not_a_setting"),
        ({"time_basis": "farm_local"}, "rule_value_is_not_a_setting"),
    ],
)
def test_a_refused_value_says_why(asked, code):
    assert refused(checked_edit, rule(time_basis="farm_local"), asked) == code


@pytest.mark.parametrize("command", ["close", "CLOSE_VALVE", "off", "stop", "stop_irrigation"])
@pytest.mark.parametrize(
    "asked",
    [
        {"time_window_start": "06:00", "time_window_end": "09:00"},
        {"days_of_week": [1]},
        {"max_daily_runs": 1},
        {"cooldown_sec": 60},
    ],
)
def test_a_close_can_never_be_limited(command, asked):
    for basis in ("farm_local", "utc"):
        close = rule(action_command=command, time_basis=basis)
        assert refused(checked_edit, close, asked) == "close_rule_is_never_limited"
        assert (
            refused(checked_conversion, close, "same_time", ADEN, NOW)
            == "close_rule_is_never_limited"
        )


def test_the_hours_of_an_old_rule_wait_for_its_conversion_and_its_other_limits_do_not():
    old = rule()
    whole = {"time_window_start": None, "time_window_end": None}
    assert refused(checked_edit, old, whole) == "rule_is_on_utc"
    assert refused(checked_edit, old, {"days_of_week": [1]}) == "rule_is_on_utc"
    assert checked_edit(old, {"cooldown_sec": 60, "max_daily_runs": 1})


@pytest.mark.parametrize(
    "over,how,zone,code",
    [
        ({"time_basis": "farm_local"}, "same_time", ADEN, "rule_is_on_farm_time"),
        ({"time_basis": None}, "same_time", ADEN, "rule_clock_not_supported"),
        ({}, "same_time", None, "farm_timezone_missing"),
        ({}, None, ADEN, "rule_conversion_unknown"),
        ({"days_of_week": [1, 7]}, "same_time", ADEN, "rule_days_invalid"),
        ({"max_daily_runs": 2, "last_triggered": NOW}, "same_time", ADEN, "rule_ran_today"),
    ],
)
def test_a_conversion_that_is_refused_says_why(over, how, zone, code):
    assert refused(checked_conversion, rule(**over), how, zone, NOW) == code


def test_the_day_of_the_last_run_becomes_the_farms_day():
    ran = datetime(2026, 12, 30, 22, 0, tzinfo=UTC)  # 31 December, 01:00 in Aden
    once = rule(last_triggered=ran, max_daily_runs=1)
    converted = checked_conversion(once, "same_time", ADEN, NOW)
    assert converted["last_reset_date"] == date(2026, 12, 31)
    # With a limit above one, what is left of the farm's day is not known.
    twice = once | {"max_daily_runs": 2}
    assert refused(checked_conversion, twice, "same_time", ADEN, NOW) == "rule_ran_today"
    tomorrow = NOW + timedelta(days=1)
    assert checked_conversion(twice, "same_time", ADEN, tomorrow)
    # 22:00 to 06:00 in Aden: the run of 01:00 is of the night that began the day before.
    night = once | {"time_window_start": time(19), "time_window_end": time(3)}
    assert checked_conversion(night, "same_time", ADEN, NOW)["last_reset_date"] == date(
        2026, 12, 30
    )
    # That night is not over at 05:00, and is at noon.
    night |= {"max_daily_runs": 2}
    still = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)
    assert refused(checked_conversion, night, "same_time", ADEN, still) == "rule_ran_today"
    assert checked_conversion(night, "same_time", ADEN, NOW)
    assert checked_conversion(rule(last_triggered=NOW), "same_time", ADEN, NOW)  # no limit


@pytest.mark.parametrize(
    "opening,closing,none",
    [
        (("<", 30), (">", 40), False),
        (("<", 30), (">=", 30), True),
        (("<=", 30), (">", 20), True),
        (("<", 30), (">", 0), True),  # a close that is always true
        (("<", 30), ("<", 10), True),
        ((">", 35), ("<", 30), False),  # opens on heat
        (("<", 30), ("==", 35), False),
        (("==", 30), ("==", 30), True),
    ],
)
def test_a_pair_without_a_band_is_told_on_both_rules_and_stops_nothing(opening, closing, none):
    def of(spec, **over):
        return rule(trigger_operator=spec[0], trigger_threshold=spec[1], **over)

    one = of(opening, rule_id="open", name="الفتح", time_basis="farm_local")
    other = of(closing, rule_id="close", name="الإغلاق", action_command="close")
    assert without_a_band(one, other) is none

    def told(which, *rules):
        notes = shown_rule(which, list(rules), "Asia/Aden", NOW)["notes"]
        return [note["message_ar"] for note in notes if note["code"] == "no_band"]

    for which, name in ((one, "الإغلاق"), (other, "الفتح")):
        said = told(which, one, other)
        assert len(said) == int(none) and all(name in text for text in said)
    assert checked_edit(one, {"cooldown_sec": 60})
    for apart in ("action_device", "trigger_sensor", "field_id"):
        assert told(one, one, other | {apart: "another"}) == []
    assert told(one, one, other | {"enabled": False}) == []
    assert told(one | {"enabled": False}, other) == []
    assert told(one, one, other | {"action_command": "open"}) == []


def test_what_an_owner_reviews_before_deployment_is_named():
    def codes(row, zone="Asia/Aden"):
        return {note["code"] for note in shown_rule(row, [row], zone, NOW)["notes"]}

    farm = {"time_basis": "farm_local"}
    assert codes(hours("06:00", "08:00", **farm)) == set()
    assert codes(hours("22:00", "02:00", **farm)) == {"crosses_midnight"}
    assert codes(hours("20:00", "22:00")) == {"rule_is_on_utc", "crosses_midnight"}  # 23 to 1
    assert codes(rule(**farm), None) == {"no_farm_clock"}
    assert codes(rule(), None) == {"rule_is_on_utc"}
    close = {"action_command": "close"} | farm
    assert codes(rule(**close), None) == set()
    for limit in (
        {"time_window_start": time(6), "time_window_end": time(8)},
        {"days_of_week": [1]},
        {"max_daily_runs": 3},
        {"cooldown_sec": 60},
    ):
        assert codes(rule(**close, **limit)) == {"close_carries_limits"}, limit


def test_a_clock_that_is_not_known_is_shown_as_unknown():
    for zone in (None, "", "UTC", "nowhere"):
        farm = hours("06:00", "08:00", time_basis="farm_local")
        shown = shown_rule(farm, [farm], zone, NOW)
        assert shown["schedule"]["utc"] is None and shown["schedule"]["farm"]["start"] == "06:00:00"
        old = shown_rule(hours("06:00", "08:00"), [], zone, NOW)
        assert old["schedule"]["farm"] is None and old["conversions"] is None


@pytest.mark.parametrize("stored", ["Infinity", "-Infinity", "NaN"])
def test_a_threshold_that_is_no_number_does_not_hide_the_list(stored):
    odd = rule(trigger_threshold=float(stored))
    assert shown_rule(odd, [odd], "Asia/Aden", NOW)["threshold"] is None  # no JSON for the others


def test_a_close_is_offered_no_conversion():
    for command, offered in (("open", True), ("close", False)):
        old = hours("06:00", "09:00", action_command=command)
        assert bool(shown_rule(old, [old], "Asia/Aden", NOW)["conversions"]) is offered


def test_the_version_is_what_was_shown_and_not_the_runs():
    farm = hours("06:00", "08:00", time_basis="farm_local")
    seen = version_of(farm, "Asia/Aden", NOW)
    assert version_of(farm | {"last_triggered": NOW, "name": "x"}, "Asia/Aden", NOW) == seen
    for over in (
        {"time_window_start": time(7)},
        {"time_window_end": time(7)},
        {"days_of_week": [1]},
        {"max_daily_runs": 1},
        {"cooldown_sec": 1},
        {"time_basis": "utc"},
        {"action_command": "close"},
        {"enabled": False},
        {"trigger_threshold": 31},
        {"trigger_operator": ">"},
        {"trigger_sensor": "soil_temperature"},
        {"action_device": "valve-2"},
        {"field_id": "f2"},
    ):
        assert version_of(farm | over, "Asia/Aden", NOW) != seen, over
    assert version_of(farm, "Asia/Riyadh", NOW) != seen
    # Where the clocks moved, the hours that were shown in UTC are no longer the same.
    winter, summer = (version_of(farm, "Africa/Cairo", NOW + timedelta(days=d)) for d in (0, 200))
    assert winter != summer


@pytest.mark.parametrize("how", ["same_time", "same_hours"])
@pytest.mark.parametrize("start,end", [("19:00", "03:00"), ("22:00", "02:00"), ("03:00", "05:00")])
def test_the_day_of_the_last_run_is_the_day_the_actuator_counts_it_in(start, end, how):
    for hour in range(24):
        ran = datetime(2026, 12, 29, hour, 30, tzinfo=UTC)
        new = checked_conversion(
            hours(start, end, last_triggered=ran, max_daily_runs=1), how, ADEN, NOW
        )
        # Outside the new hours the actuator has no day for it: the calendar's stands.
        expected = RULE_DAY(new, ran, ADEN) or ran.astimezone(ADEN).date()
        assert new["last_reset_date"] == expected, hour


def test_the_rules_that_move_with_the_clock_have_a_version_together():
    farm = hours("06:00", "08:00", time_basis="farm_local")
    close, old = rule(rule_id="r2", action_command="close", time_basis="farm_local"), rule()
    seen = rules_version_of([farm, close], "Asia/Aden", NOW)
    # Neither one that closes nor one still on UTC moves with it, and the order says nothing.
    assert rules_version_of([old | {"rule_id": "r3"}, farm], "Asia/Aden", NOW) == seen
    later = farm | {"rule_id": "r4"}
    both = (rules_version_of(rules, "Asia/Aden", NOW) for rules in ([farm, later], [later, farm]))
    assert len(set(both)) == 1
    for rules in ([], [farm, farm | {"rule_id": "r4"}], [farm | {"cooldown_sec": 1}]):
        assert rules_version_of(rules, "Asia/Aden", NOW) != seen


def test_only_a_place_is_a_farms_zone():
    assert checked_zone("Asia/Aden") == "Asia/Aden"
    for name in (None, "", 3, "UTC", "Etc/GMT-3", "Asia/Nowhere", "+03:00", "Asia/" + "A" * 40):
        assert refused(checked_zone, name) == "farm_timezone_invalid"
    assert not moves_its_clocks(ADEN, NOW) and moves_its_clocks(ZoneInfo("Africa/Cairo"), NOW)
