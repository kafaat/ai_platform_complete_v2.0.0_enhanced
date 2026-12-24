"""The platform's sealed automatic run: exact numbers, and a name for everything unknown (ADR-0060).

Pure: no database. The recorded evidence behind it is read in
tests_v9/test_automatic_run_source_live_pg.py.
"""

from __future__ import annotations

import json
import math
import random
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from api.irrigation_engineering_workspace import (
    AutomaticIrrigationIntent,
    _proven_flow_m3_h,
    automatic_run_numbers,
    build_automatic_source,
    digest,
)
from pydantic import ValidationError
from test_manual_irrigation_source_boundary import source as manual_source

from shared.automatic_irrigation_run import FLOW_EVIDENCE_MAX_AGE_DAYS, MAX_OPEN_DURATION_SEC

pytestmark = pytest.mark.unit
TENANT = "11111111-1111-1111-1111-111111111111"
DAY = 24 * 3600
SOAK = {
    "record_id": "soak-1",
    "field_id": "fld_1",
    "soak_sec": 300,
    "set_by": "agronomist-1",
    "set_at": "2026-12-01T00:00:00+00:00",
}


def numbers(net=51.2, efficiency=0.8, area=4.0, flow=240.0, soak=300, window=DAY):
    return automatic_run_numbers(
        net_depth_mm=net,
        application_efficiency=efficiency,
        irrigated_area_ha=area,
        flow_m3_h=flow,
        soak_sec=soak,
        window_sec=window,
    )


def flow_evidence(**changes):
    data = {
        "kind": "metered_run",
        "run_id": "run-1",
        "valve_id": "v-1",
        "field_id": "fld_1",
        "actuator_device_id": "act-1",
        "volume_quality": "measured_meter",
        "volume_m3": 120.0,
        "runtime_minutes": 30.0,
        "measured_at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
        "as_applied_digest": "e" * 64,
    }
    data.update(changes)
    return data


def flow_test(**changes):
    """An approved commissioning test of valve v-1: 60 m3 in 15 minutes."""
    data = {
        "kind": "commissioning_test",
        "test_id": "test-1",
        "valve_id": "v-1",
        "field_id": "fld_1",
        "actuator_device_id": "act-1",
        "instrument": "portable ultrasonic meter",
        "volume_m3": 60.0,
        "duration_sec": 900,
        "measured_at": (datetime.now(UTC) - timedelta(days=60)).isoformat(),
        "recorded_by": "technician-1",
        "approved_by": "agronomist-1",
        "test_digest": "d" * 64,
    }
    data.update(changes)
    return data


def equipment(**changes):
    data = {
        "application_efficiency": 0.8,
        "irrigated_area_ha": 4.0,
        "valves": [{"valve_id": "v-1", "device_id": "act-1", "valves_on_device": 1}],
        "flow_evidence": flow_evidence(),
        "soak_evidence": dict(SOAK),
    }
    data.update(changes)
    return data


def canonical(**changes):
    data = {
        "tenant_id": TENANT,
        "field_id": "fld_1",
        "season_id": "s-1",
        "operational_eligible": True,
        "valid_until": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    }
    data.update(changes)
    return data


def intent(**changes):
    now = datetime.now(UTC)
    data = {
        "season_id": "s-1",
        "valid_from": now + timedelta(minutes=5),
        "valid_until": now + timedelta(hours=20),
    }
    data.update(changes)
    return AutomaticIrrigationIntent(**data)


def recommendation(**changes):
    data = {
        "should_irrigate": True,
        "target_refill_mm": 51.2,
        "application": {"application_efficiency": 0.8},
    }
    data.update(changes)
    return data


def source(**changes):
    data = {
        "intent": intent(),
        "tenant_id": TENANT,
        "field_id": "fld_1",
        "season_id": "s-1",
        "canonical": canonical(),
        "applied_status": "recorded",
        "recommendation": recommendation(),
        "weather": {"rain_recent_mm": 0},
        "et0": {"et0_mm": 5},
        "equipment": equipment(),
    }
    data.update(changes)
    return build_automatic_source(**data)


# ── the worked example ───────────────────────────────────────────────────────


def test_the_worked_example_is_22_openings_of_at_most_30_minutes():
    run = numbers()
    assert run["target_depth_mm"] == 64.0
    assert run["target_volume_m3"] == 2560.0
    assert run["opening_count"] == 22
    # 2560 m3 at 240 m3/h is 38,400 s: 21 full openings and a third, shared equally by 22.
    assert run["opening_duration_sec"] == 1745
    assert run["run_duration_sec"] == 22 * 1745 + 21 * 300
    # Whole equal seconds never go over the approved volume, and the shortfall is written down.
    assert run["planned_volume_m3"] == pytest.approx(22 * 1745 * 240 / 3600)
    assert run["planned_volume_m3"] <= run["target_volume_m3"]
    assert run["volume_shortfall_m3"] == pytest.approx(10 * 240 / 3600)


def test_a_field_that_needs_107_hours_is_refused():
    # 64 mm gross on 40 ha is 25,600 m3; at 240 m3/h that is 106.7 h.
    with pytest.raises(ValueError, match="^RUN_DOES_NOT_FIT_WINDOW$"):
        numbers(area=40.0)
    # ... whatever is known about its soak: the openings alone do not fit.
    with pytest.raises(ValueError, match="^RUN_DOES_NOT_FIT_WINDOW$"):
        numbers(area=40.0, soak=None)


def test_the_soaks_count_against_the_window():
    fits = numbers()["run_duration_sec"]
    assert numbers(window=fits)["opening_count"] == 22
    with pytest.raises(ValueError, match="^RUN_DOES_NOT_FIT_WINDOW$"):
        numbers(window=fits - 1)


def test_no_soak_is_refused_for_several_openings_and_not_needed_for_one():
    with pytest.raises(ValueError, match="^automatic_soak_missing$"):
        numbers(soak=None)
    # 0.5 mm gross on 4 ha is 20 m3: 300 s, one opening.
    run = numbers(net=0.4, soak=None)
    assert (run["opening_count"], run["opening_duration_sec"], run["soak_sec"]) == (1, 300, None)
    # A field's soak that a single opening does not use is not sealed as if it were used.
    assert numbers(net=0.4, soak=300)["soak_sec"] is None


def test_the_opening_ceiling_is_exact():
    # Exactly 1800 s is one opening; one second more is two.
    assert numbers(net=1.0, efficiency=1.0, area=12.0, flow=240.0)["opening_count"] == 1
    two = automatic_run_numbers(
        net_depth_mm=1801.0,
        application_efficiency=1.0,
        irrigated_area_ha=0.1,
        flow_m3_h=3600.0,
        soak_sec=60,
        window_sec=DAY,
    )
    assert (two["opening_count"], two["opening_duration_sec"]) == (2, 900)


def test_a_run_shorter_than_a_second_is_refused_not_rounded_up():
    with pytest.raises(ValueError, match="^automatic_run_too_short$"):
        numbers(net=0.001, efficiency=1.0, area=0.01, flow=3600.0)


@pytest.mark.parametrize("name", ["net", "efficiency", "area", "flow"])
@pytest.mark.parametrize(
    "bad", [None, True, "4", 0, -1.0, float("nan"), float("inf"), Decimal("1"), 10**400]
)
def test_no_number_is_guessed_or_coerced(name, bad):
    with pytest.raises(ValueError, match="^automatic_run_number_invalid$"):
        numbers(**{name: bad})


@pytest.mark.parametrize("bad", [True, "300", -1, 1.5, float("nan"), float("inf")])
def test_a_soak_is_whole_seconds(bad):
    with pytest.raises(ValueError, match="^automatic_soak_invalid$"):
        numbers(soak=bad)


def test_an_overflowing_volume_is_refused():
    with pytest.raises(ValueError, match="^automatic_run_number_invalid$"):
        numbers(net=1e308, area=1e308, flow=1e308)


def test_arithmetic_against_an_independent_exact_calculation():
    rng = random.Random(60)
    sealed = refused = 0
    for _ in range(20_000):
        net = round(10 ** rng.uniform(-3, 2.5), 3) or 0.001
        efficiency = rng.choice([1.0, 0.2, rng.randint(2000, 10000) / 10000])
        area = round(10 ** rng.uniform(-2, 5), 2) or 0.01
        flow = 10 ** rng.uniform(-2, 5)
        soak = rng.choice([0, 1, 300, 7200])
        window = rng.randint(1, DAY)
        exact = lambda x: Fraction(Decimal(repr(x)))  # noqa: E731
        volume = exact(net) * 10 * exact(area) / exact(efficiency)
        seconds = volume * 3600 / exact(flow)
        count = math.ceil(Fraction(math.floor(seconds), MAX_OPEN_DURATION_SEC))
        try:
            run = numbers(net, efficiency, area, flow, soak, window)
        except ValueError as exc:
            refused += 1
            if str(exc) == "automatic_run_too_short":
                assert seconds < 1
            else:
                assert str(exc) == "RUN_DOES_NOT_FIT_WINDOW"
                each = math.floor(Fraction(math.floor(seconds), count))
                assert count * each + (count - 1) * soak > window
            continue
        sealed += 1
        n, each = run["opening_count"], run["opening_duration_sec"]
        assert type(n) is int and type(each) is int
        assert 1 <= each <= MAX_OPEN_DURATION_SEC and n == count
        poured = Fraction(n * each) * exact(flow) / 3600
        assert poured <= volume, "the run may never exceed the approved volume"
        # Equal whole seconds lose less than one second per opening.
        assert volume - poured < Fraction(n + 1) * exact(flow) / 3600
        assert run["target_volume_m3"] == float(volume)
        assert run["planned_volume_m3"] == float(poured)
        assert run["volume_shortfall_m3"] == float(volume - poured)
        assert run["run_duration_sec"] == n * each + (n - 1) * soak <= window
    assert sealed > 2000 and refused > 2000


# ── the sealed source ────────────────────────────────────────────────────────


def test_the_source_states_every_number_and_where_it_came_from():
    value = source()
    assert value["schema_version"] == "automatic-irrigation-source/v1"
    assert (value["net_depth_mm"], value["target_depth_mm"]) == (51.2, 64.0)
    assert (value["application_efficiency"], value["efficiency_source"]) == (
        0.8,
        "fields.irrigation_efficiency_pct",
    )
    assert (value["irrigated_area_ha"], value["area_source"]) == (4.0, "fields.area_ha")
    assert (value["valve_id"], value["actuator_device_id"]) == ("v-1", "act-1")
    assert value["proven_flow_m3_h"] == 240.0
    assert value["flow_evidence_digest"] == digest(value["flow_evidence"])
    assert value["water_truth_digest"] == digest(value["water_truth"])
    assert value["soak_evidence"]["set_by"] == "agronomist-1"
    assert value["soak_evidence_digest"] == digest(value["soak_evidence"])
    assert (value["opening_count"], value["opening_duration_sec"], value["soak_sec"]) == (
        22,
        1745,
        300,
    )
    json.dumps(value, allow_nan=False)


def test_only_named_evidence_is_sealed_and_only_numbers_postgres_gives_back():
    """decision-service refuses a key it does not know, and a digest that jsonb would break."""
    extra = {"max_irrigation_mm": 640.0}
    value = source(
        canonical=canonical(**extra, depletion_mm=-0.0, forecast=[{"rain_mm": -0.0, "x": 1e16}]),
        weather={"rain_recent_mm": -0.0, **extra},
        et0={"et0_mm": 5, "snapshot_source": "s", "added_by_weather_service": 1},
        equipment=equipment(flow_evidence=flow_evidence(**extra), soak_evidence={**SOAK, **extra}),
    )
    assert "max_irrigation_mm" not in json.dumps(value)
    water = value["water_truth"]
    assert water["et0"] == {"et0_mm": 5, "snapshot_source": "s"}
    assert "-0.0" not in json.dumps(value) and "e+" not in json.dumps(value)
    assert water["canonical"]["forecast"] == [{"rain_mm": 0.0, "x": 10**16}]
    assert type(water["canonical"]["forecast"][0]["x"]) is int
    assert value["water_truth_digest"] == digest(water)
    assert value["flow_evidence_digest"] == digest(value["flow_evidence"])


def test_a_manual_source_seals_no_negative_zero_either():
    """Arithmetic only. What the database does to such a number, and that the digest holds after it,
    is proven on a live one: tests_v9/test_automatic_run_source_live_pg.py,
    ``test_a_manual_sources_water_digest_holds_after_the_database_gave_it_back``."""
    plain = manual_source(weather={"rain_recent_mm": 0.0})
    value = manual_source(weather={"rain_recent_mm": -0.0})
    assert "-0.0" not in json.dumps(value["water_truth"])
    assert value["water_truth_digest"] == digest(value["water_truth"])
    assert value["water_truth"]["weather"] == plain["water_truth"]["weather"]


def refused(name, **changes):
    with pytest.raises(ValueError, match=f"^{name}$"):
        source(**changes)


def test_unknown_or_implausible_efficiency_is_refused():
    refused(
        "automatic_application_efficiency_unknown", equipment=equipment(application_efficiency=None)
    )
    for low in (0.0001, 0.1999):
        refused(
            "automatic_application_efficiency_implausible",
            equipment=equipment(application_efficiency=low),
        )
    for bad in (float("nan"), 1.0001, True, "0.8", 0.0):
        refused(
            "automatic_application_efficiency_unknown",
            equipment=equipment(application_efficiency=bad),
        )
    assert (
        source(
            equipment=equipment(application_efficiency=1.0),
            recommendation=recommendation(application={"application_efficiency": 1.0}),
        )["target_depth_mm"]
        == 51.2
    )


def test_an_efficiency_that_changed_since_the_advice_is_refused():
    refused(
        "automatic_application_efficiency_changed",
        equipment=equipment(application_efficiency=0.75),
    )
    refused(
        "automatic_application_efficiency_changed", recommendation=recommendation(application={})
    )


@pytest.mark.parametrize("bad", [None, 0.0, -1.0, float("nan"), True, "4"])
def test_unknown_area_is_refused(bad):
    refused("automatic_field_area_unknown", equipment=equipment(irrigated_area_ha=bad))


def test_exactly_one_valve_with_its_own_actuator():
    one = {"valve_id": "v-1", "device_id": "act-1", "valves_on_device": 1}
    refused("automatic_valve_unknown", equipment=equipment(valves=[]))
    refused(
        "automatic_valve_not_single",
        equipment=equipment(valves=[one, {**one, "valve_id": "v-2", "device_id": "act-2"}]),
    )
    for missing in (None, "", "  "):
        refused(
            "automatic_valve_has_no_actuator",
            equipment=equipment(valves=[{**one, "device_id": missing}]),
        )
    refused(
        "automatic_actuator_moves_other_valves",
        equipment=equipment(valves=[{**one, "valves_on_device": 2}]),
    )


def test_an_unproven_flow_is_refused():
    refused("automatic_valve_flow_unproven", equipment=equipment(flow_evidence=None))
    for changes in (
        {"kind": "design"},
        {"kind": "declared"},
        {"valve_id": "v-2"},
        {"valve_id": None},
        {"runtime_minutes": 0.000025, "volume_m3": 0.0001},  # 240 m3/h over 1.5 ms
        {"runtime_minutes": 9.99, "volume_m3": 39.96},
        {"runtime_minutes": 30.0, "volume_m3": 0.99},
        {"volume_quality": "derived_flow_time"},
        {"actuator_device_id": "act-2"},
        {"field_id": "fld_2"},
        {"volume_m3": 0.0},
        {"volume_m3": float("nan")},
        {"volume_m3": True},
        {"runtime_minutes": 0.0},
        {"runtime_minutes": None},
        {"measured_at": None},
        {"measured_at": "2026-12-20T00:00:00"},
        {"measured_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
    ):
        refused(
            "automatic_valve_flow_unproven",
            equipment=equipment(flow_evidence=flow_evidence(**changes)),
        )


def test_stale_flow_evidence_is_refused_when_it_expires_before_the_window_ends():
    window = intent()
    for evidence in (flow_evidence, flow_test):
        days = FLOW_EVIDENCE_MAX_AGE_DAYS[evidence()["kind"]]
        edge = window.valid_until - timedelta(days=days)
        ok = equipment(flow_evidence=evidence(measured_at=edge.isoformat()))
        assert source(intent=window, equipment=ok)["proven_flow_m3_h"] == 240.0
        stale = (edge - timedelta(seconds=1)).isoformat()
        refused(
            "automatic_valve_flow_evidence_stale",
            intent=window,
            equipment=equipment(flow_evidence=evidence(measured_at=stale)),
        )


def test_the_exact_limits_of_a_metered_run():
    """10 minutes, 1 m3 and 30 days are inside; the next smaller or later is not."""
    now = datetime.now(UTC)
    place = ("fld_1", "v-1", "act-1", now)

    def proven(until=now, **changes):
        return _proven_flow_m3_h(flow_evidence(**changes), *place, until)

    assert proven(runtime_minutes=10, volume_m3=1) == 6.0
    assert proven(runtime_minutes=30.0, volume_m3=1.0) == 2.0
    for less in ({"runtime_minutes": 9.999999, "volume_m3": 1.0}, {"volume_m3": 0.999999}):
        with pytest.raises(ValueError, match="automatic_valve_flow_unproven"):
            proven(**less)
    ended = now - timedelta(days=2)
    edge = ended + timedelta(days=30)
    assert proven(edge, measured_at=ended.isoformat()) == 240.0
    with pytest.raises(ValueError, match="automatic_valve_flow_evidence_stale"):
        proven(edge + timedelta(microseconds=1), measured_at=ended.isoformat())


def test_an_approved_commissioning_test_of_this_valve_proves_its_flow():
    value = source(equipment=equipment(flow_evidence=flow_test()))
    assert value["proven_flow_m3_h"] == 240.0
    assert value["flow_evidence"] == flow_test(measured_at=value["flow_evidence"]["measured_at"])
    assert value["flow_evidence_digest"] == digest(value["flow_evidence"])
    for changes in (
        {"valve_id": "v-2"},
        {"valve_id": None},
        {"field_id": "fld_2"},
        {"actuator_device_id": "act-2"},
        {"approved_by": None},
        {"approved_by": "  "},
        {"recorded_by": None},
        {"approved_by": "Technician-1 "},  # the recorder, spelled differently
        {"test_id": ""},
        {"volume_m3": 0.0},
        {"volume_m3": float("inf")},
        {"volume_m3": 300.0},  # 1200 m3/h
        {"volume_m3": 0.01},  # 0.04 m3/h
        {"duration_sec": 59, "volume_m3": 1.0},
        {"duration_sec": 86401},
        {"duration_sec": 900.0},
        {"duration_sec": True},
        {"duration_sec": None},
        {"measured_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()},
        # The other kind's fields do not stand in for this one's.
        {"kind": "metered_run"},
        {"duration_sec": None, "runtime_minutes": 15.0, "volume_quality": "measured_meter"},
    ):
        refused(
            "automatic_valve_flow_unproven",
            equipment=equipment(flow_evidence=flow_test(**changes)),
        )


def test_a_soak_names_the_person_who_set_it_for_this_field():
    refused("automatic_soak_missing", equipment=equipment(soak_evidence=None))
    for changes in (
        {"set_by": " "},
        {"set_by": None},
        {"set_at": "2026-12-01"},
        {"set_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
        {"field_id": "fld_2"},
        {"record_id": None},
        {"soak_sec": True},
        {"soak_sec": -1},
        {"soak_sec": 86401},
    ):
        refused("automatic_soak_invalid", equipment=equipment(soak_evidence={**SOAK, **changes}))


def test_the_window_is_bounded_by_policy_water_evidence_and_the_clock():
    now = datetime.now(UTC)
    long = intent(
        valid_from=now + timedelta(hours=1), valid_until=now + timedelta(hours=25, seconds=1)
    )
    refused("automatic_window_too_long", intent=long)
    refused(
        "automatic_window_exceeds_water_evidence_validity",
        canonical=canonical(valid_until=(now + timedelta(hours=19)).isoformat()),
    )
    refused(
        "automatic_window_exceeds_water_evidence_validity", canonical=canonical(valid_until=None)
    )
    expired = intent()
    object.__setattr__(expired, "valid_until", now - timedelta(seconds=1))
    object.__setattr__(expired, "valid_from", now - timedelta(hours=1))
    refused("automatic_window_expired", intent=expired)
    # Only what is left of a window that has opened can hold the run (12.4 h of openings here).
    opened = intent(valid_from=now - timedelta(hours=10), valid_until=now + timedelta(hours=12))
    refused("RUN_DOES_NOT_FIT_WINDOW", intent=opened)


def test_water_and_recommendation_must_support_a_run():
    refused("automatic_season_changed", intent=intent(season_id="s-2"))
    for key in ("tenant_id", "field_id", "season_id"):
        refused("automatic_water_scope_mismatch", canonical=canonical(**{key: "other"}))
    refused(
        "automatic_water_not_operational_or_applied_unknown",
        canonical=canonical(operational_eligible=False),
    )
    refused("automatic_water_not_operational_or_applied_unknown", applied_status=None)
    refused(
        "automatic_recommendation_not_eligible", recommendation=recommendation(should_irrigate=None)
    )
    refused(
        "automatic_recommendation_not_eligible",
        recommendation=recommendation(requires_expert_review=True),
    )
    for bad in (None, True, 0, float("nan"), "51.2"):
        refused(
            "automatic_net_depth_unresolved", recommendation=recommendation(target_refill_mm=bad)
        )


def test_the_builder_does_not_change_its_inputs():
    given = equipment()
    before = deepcopy(given)
    source(equipment=given)
    assert given == before


def test_the_intent_is_explicit_and_time_zoned():
    now = datetime.now(UTC)
    for changes in (
        {"season_id": " "},
        {"valid_from": datetime(2026, 12, 24)},
        {"valid_until": now - timedelta(minutes=1)},
        {"valid_from": now + timedelta(hours=21)},
        {"flow_m3_h": 240},  # a caller may not supply any of the run's numbers
        {"soak_sec": 0},
    ):
        with pytest.raises(ValidationError):
            intent(**changes)
