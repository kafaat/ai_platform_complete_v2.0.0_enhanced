"""The farm's agronomic settings without a database (ADR-0064): what may be saved, and what a value
changes where it is used. What is stored and read back is in test_agronomic_settings_live_pg.py."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from api.setting_models import checked_setting  # noqa: E402

from shared.agronomy import agronomic_settings as settings  # noqa: E402
from shared.ai import advice_farm_age  # noqa: E402

pytestmark = pytest.mark.unit

WHO = "Dr A., soil report 12"
FARM = "farm-1"
DIFFERENCE = settings.AGRONOMIC_SETTINGS[settings.SENSOR_DIFFERENCE]
SWITCH_ERRORS = {
    settings.ADVICE_CLAIM: "invalid_claim_mode",
    **{f"links.{name}": "invalid_link" for name in settings.FARM_LINKS},
}


def _refused(scope, key, value):
    with pytest.raises(settings.SettingRefused) as caught:
        checked_setting(scope, key, value)
    return caught.value.code


def _wrong(setting, value):
    with pytest.raises(settings.SettingRefused) as caught:
        settings.checked_value(setting, value)
    return caught.value.code


def _row(value, **more):
    return json.dumps({"farm_id": FARM, "version": 1, "value": value} | more)


@pytest.mark.parametrize("name", sorted(settings.AGRONOMIC_SETTINGS))
def test_every_setting_takes_its_limits_and_nothing_beyond_them(name):
    setting = settings.AGRONOMIC_SETTINGS[name]
    assert setting.unit_ar and setting.label_ar and setting.used_by_ar
    for number in (setting.minimum, setting.maximum):
        saved = settings.checked_value(setting, {"value": number, "decided_by": f" {WHO} "})
        assert saved == {"value": number, "decided_by": WHO}
        assert settings.stored_value(setting, FARM, _row(saved)) == saved
    code = SWITCH_ERRORS.get(name, "setting_out_of_range")
    for number in (setting.minimum - 0.001, setting.maximum + 0.001, -1, 10**400, "5", True, None):
        assert _wrong(setting, {"value": number, "decided_by": WHO}) == code
    for number in (float("nan"), float("inf")):
        assert _wrong(setting, {"value": number, "decided_by": WHO}) == code


@pytest.mark.parametrize("name", sorted(SWITCH_ERRORS))
def test_farm_switches_require_numeric_zero_or_one(name):
    setting = settings.AGRONOMIC_SETTINGS[name]
    assert (setting.minimum, setting.maximum) == (0, 1)
    for invalid in (0.001, 0.5, 0.999, False, True, "0", "1"):
        value = {"value": invalid, "decided_by": WHO}
        assert _wrong(setting, value) == SWITCH_ERRORS[name]
        with pytest.raises(settings.SettingRefused) as caught:
            settings.stored_value(setting, FARM, _row(value))
        assert caught.value.code == SWITCH_ERRORS[name]


def test_the_owners_maxima_cannot_be_passed():
    """ADR-0055: 24 h of irrigation, 48 h of soil and protection, 72 h of anything else."""
    kinds = settings.advice_age_keys()
    assert {kind: settings.AGRONOMIC_SETTINGS[name].maximum for kind, name in kinds.items()} == {
        "irrigation": 24,
        "fertigation": 24,
        "soil": 48,
        "pesticides": 48,
        "other": 72,
    }


@pytest.mark.parametrize("empty", [None, {}])
def test_unset_is_stored_as_nothing_and_read_as_unset(empty):
    assert settings.checked_value(DIFFERENCE, empty) == {}
    assert settings.stored_value(DIFFERENCE, FARM, _row({})) == {}


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ({"value": 2}, "setting_shape_invalid"),
        ({"value": 2, "decided_by": WHO, "extra": 1}, "setting_shape_invalid"),
        ({"value": 2, "decided_by": "  a "}, "setting_source_missing"),
        ({"value": 2, "decided_by": None}, "setting_source_missing"),
        ({"value": 2, "decided_by": "x" * 301}, "setting_source_missing"),
        ({"value": 2, "decided_by": "\u200b" * 3}, "setting_source_missing"),
        ({"value": 2, "decided_by": "Dr A.\ud800"}, "setting_source_missing"),
    ],
)
def test_a_value_without_who_decided_it_is_refused(value, code):
    assert _wrong(DIFFERENCE, value) == code


@pytest.mark.parametrize("name", ["علي", "Ali", "x" * 300])
def test_a_name_of_three_letters_is_a_name(name):
    said = {"value": 2, "decided_by": name}
    assert settings.checked_value(DIFFERENCE, said) == said


@pytest.mark.parametrize(
    "stored",
    [
        _row({"value": 900}),
        _row({"value": 900, "decided_by": WHO}),
        _row(None),
        _row({"value": 2, "decided_by": WHO}, farm_id="farm-2"),  # another farm's
        json.dumps({"value": 2, "decided_by": WHO}),
        "5",
        "null",
        "{",
    ],
)
def test_a_stored_value_the_writer_would_refuse_is_no_value_and_not_unset(stored):
    with pytest.raises(ValueError):
        settings.stored_value(DIFFERENCE, FARM, stored)


def test_every_stored_key_fits_its_column_and_names_one_farm_and_setting():
    """v28: 80 characters, of which v19 lets a farm id take 50; a change adds its version."""
    keys = set()
    for farm in ("f" * 50, "f", "f:sensor", "r:f"):
        for setting in settings.AGRONOMIC_SETTINGS.values():
            assert ":" not in setting.code
            keys.add(key := settings.stored_key(farm, setting))
            assert key.startswith(settings.STORED) and len(key) + len("r:9999999") <= 80
    assert len(keys) == 4 * len(settings.AGRONOMIC_SETTINGS)


@pytest.mark.parametrize(
    ("scope", "key", "value", "code"),
    [
        ("platform", "ndvi_change_from", {"value": 0.05}, "setting_unknown"),
        ("irrigation", "advice_max_age_hours.irrigation", {}, "setting_unknown"),
        ("farm", "fs1:farm-1:sensor", {}, "setting_is_written_by_the_system"),
        ("farm", "fs1r:farm-1:sensor:1", {}, "setting_is_written_by_the_system"),
        ("irrigation", "minimum_application_efficiency_pct.driip", {}, "setting_unknown"),
        ("farm", "NDVI_change_from", {}, "setting_unknown"),
        ("farm", "ndvi_change_from ", {}, "setting_unknown"),
        ("farm", "ndvi_change_from\u200b", {}, "setting_unknown"),
        ("farm", "note\ud800", {}, "setting_unknown"),
        ("farm", "note\x00", {}, "setting_unknown"),
        ("farm", "note", {"a": "م" * 140_000}, "setting_too_large"),  # two bytes each
        ("farm", "note", {"a": "\\\x00"}, "setting_not_json"),
        ("irrigation", " Advice_max_age_hours.irrigation", {}, "setting_unknown"),
        ("irrigation", "water_report_times_since", {}, "setting_is_written_by_the_system"),
        ("farm", "note", {"a": "\ud800"}, "setting_not_json"),
        ("farm", "note", {"a": float("inf")}, "setting_not_json"),
        ("farm", "note", {"a": "x" * 270_000}, "setting_too_large"),
        ("farm", "note", {"a": "\x00"}, "setting_not_json"),
        (
            "platform",
            "alert_thresholds",
            {"NDVI_DROP_WARN": float("inf")},
            "alert_threshold_invalid",
        ),
        ("platform", "alert_thresholds", {"NDVI_DROP_WARN": -0.1}, "alert_threshold_invalid"),
        ("platform", "alert_thresholds", {"NDVI_DROP": 0.1}, "alert_threshold_invalid"),
        ("platform", "alert_thresholds", {"HEAVY_RAIN_MM": "much"}, "alert_threshold_invalid"),
        ("platform", "alert_thresholds", {"HEAVY_RAIN_MM": "nan"}, "alert_threshold_invalid"),
        ("platform", "alert_thresholds", {"HEAVY_RAIN_MM": True}, "alert_threshold_invalid"),
    ],
)
def test_what_nobody_could_use_is_not_saved(scope, key, value, code):
    assert _refused(scope, key, value) == code


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("alert_thresholds", {"NDVI_DROP_WARN": 0.05, "FROST_RISK_TMIN_C": -2}),
        ("alert_thresholds", {}),
        ("alert_thresholds", {"HEAVY_RAIN_MM": "20"}),
        ("note", {"a": "written as \\u0000"}),
        ("tenant_config", {"crops": ["wheat"], "logo": "x" * 100_000, "name": "مزرعة"}),
        ("recommendation_engines", {"disabled": ["x"]}),
    ],
)
def test_the_settings_there_were_are_saved_as_before(key, value):
    assert json.loads(checked_setting("platform", key, value)) == value


def test_every_alert_threshold_has_a_limit_that_its_default_meets():
    from api import alert_rules

    defaults = alert_rules.AlertThresholds()
    named = {name: getattr(defaults, name) for name in defaults.__dataclass_fields__}
    assert set(alert_rules._THRESHOLD_LIMITS) == set(named)
    assert alert_rules.refused_threshold(named) is None


def test_an_infinite_threshold_stored_earlier_does_not_silence_its_alert():
    from api.alert_rules import AlertThresholds, thresholds_from_policy

    policy = {"NDVI_DROP_WARN": "inf", "HEAVY_RAIN_MM": float("nan"), "FROST_RISK_TMIN_C": 1}
    found = thresholds_from_policy(policy)
    assert found.NDVI_DROP_WARN == AlertThresholds().NDVI_DROP_WARN
    assert found.HEAVY_RAIN_MM == AlertThresholds().HEAVY_RAIN_MM
    assert found.FROST_RISK_TMIN_C == 1


# ── how old advice may be ──
def _too_old(limits, hours, *operations):
    given = datetime.now(UTC) - timedelta(hours=hours)
    return advice_farm_age.farm_age_refusal(limits, list(operations), given) is not None


IRRIGATION, SOIL = {"operation_type": "irrigation"}, {"decision_type": "soil"}


def test_the_age_is_the_one_of_what_is_being_done():
    limits = {"irrigation": 6, "soil": 12}
    assert _too_old(limits, 7, IRRIGATION) and not _too_old(limits, 5, IRRIGATION)
    assert _too_old(limits, 13, SOIL) and not _too_old(limits, 7, SOIL)
    assert _too_old(limits, 7, SOIL, IRRIGATION), "the shortest of them holds"


def test_what_nobody_named_is_held_to_the_shortest():
    limits = {"irrigation": 6, "soil": 12}
    given = datetime.now(UTC) - timedelta(hours=7)
    for nothing in (None, [], "irrigation"):
        assert advice_farm_age.farm_age_refusal(limits, nothing, given)
    assert _too_old(limits, 7, {"operation_type": "a new word"})


def test_a_limit_for_one_kind_says_nothing_about_another():
    assert not _too_old({"irrigation": 6}, 500, SOIL)
    assert not _too_old({"other": 6}, 500, IRRIGATION)
    assert not _too_old({}, 500, IRRIGATION)
    # Nor when its date is ahead of the clock: there is no limit of the farm to name.
    assert not _too_old({"irrigation": 6}, -1, SOIL)


def test_the_end_of_the_age_is_the_moment_after_which_it_is_refused():
    limits, now = {"irrigation": 6, "soil": 12}, datetime.now(UTC)
    for hours, operations in ((6, [IRRIGATION]), (12, [SOIL]), (6, [SOIL, IRRIGATION]), (6, None)):
        for given in (now - timedelta(hours=hours, minutes=1), now - timedelta(hours=hours - 1)):
            end = advice_farm_age.farm_age_end(limits, operations, given)
            assert end == given + timedelta(hours=hours)
            refused = advice_farm_age.farm_age_refusal(limits, operations, given)
            assert (refused is not None) is (now > end)
    for unlimited in ({}, {"soil": 12}):
        assert advice_farm_age.farm_age_end(unlimited, [IRRIGATION], now) is None


def test_the_limit_is_said_as_a_person_wrote_it():
    given = datetime.now(UTC) - timedelta(hours=9)
    said = advice_farm_age.farm_age_refusal({"irrigation": 4 / 3}, [IRRIGATION], given)
    assert said == f"{advice_farm_age.FARM_AGE_REFUSED}:1.333"


def test_fertigation_is_an_irrigation_and_a_work_on_the_soil():
    said = {"operation_type": "fertigation"}
    assert _too_old({"soil": 6}, 7, said) and _too_old({"irrigation": 6}, 7, said)
    assert _too_old({"fertigation": 6}, 7, said) and not _too_old({"fertigation": 6}, 7, IRRIGATION)


def test_advice_from_the_future_is_not_fresh():
    assert _too_old({"irrigation": 6}, -1, IRRIGATION)


def test_the_operations_are_found_where_a_record_names_them():
    record = {"decision_type": "irrigation", "action_type": None, "sent": {"category": "x"}}
    assert advice_farm_age.named_operations(record, None, {"operation_type": ""}, record) == [
        {"decision_type": "irrigation"},
        {"category": "x"},
    ]


# ── the lowest efficiency a farm accepts ──
def _stated(efficiency, minimum, *, irrigate=True):
    from api.irrigation_state_guard import state_depth_to_pump

    rec = {"should_irrigate": irrigate, "target_refill_mm": 10.0}
    supply = {"application_efficiency": efficiency, "source_blocker": None}
    state_depth_to_pump(rec, supply | {"efficiency_minimum": minimum})
    return rec


FLOOD_60 = {"minimum": 0.60, "method": "flood"}


def test_advice_under_the_farms_minimum_says_so_and_keeps_its_depth():
    rec = _stated(0.55, FLOOD_60)
    assert rec["application"]["gross_refill_mm"] == 18.182
    assert rec["application"]["farm_minimum_efficiency"] == 0.60
    (note,) = rec["limitations"]
    assert note.startswith("application_efficiency_below_farm_minimum (recorded: 55.00%")


@pytest.mark.parametrize("efficiency", [0.60, 0.9])
def test_advice_at_or_over_the_minimum_shows_the_minimum_only(efficiency):
    rec = _stated(efficiency, FLOOD_60)
    assert rec["limitations"] == [] and rec["application"]["farm_minimum_efficiency"] == 0.60


def test_without_a_minimum_nothing_is_added():
    rec = _stated(0.21, None)
    assert rec["limitations"] == [] and "farm_minimum_efficiency" not in rec["application"]


def test_a_minimum_nobody_could_compare_is_named():
    (note,) = _stated(0.55, {"problem": "farm_efficiency_minimum_unread"})["limitations"]
    assert note.startswith("farm_efficiency_minimum_unread — ")


def test_an_efficiency_nobody_recorded_is_below_any_minimum():
    from api.irrigation_state_guard import below_farm_minimum

    assert below_farm_minimum(None, FLOOD_60) == "application_efficiency_below_farm_minimum"
    assert below_farm_minimum(None, None) is None


def test_no_irrigation_no_note_and_an_unknown_efficiency_has_its_own():
    assert _stated(0.55, FLOOD_60, irrigate=False)["limitations"] == []
    (note,) = _stated(None, FLOOD_60)["limitations"]
    assert note.startswith("application_efficiency_unknown")
