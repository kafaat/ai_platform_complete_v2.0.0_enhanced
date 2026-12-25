"""decision-service recomputes a sealed automatic run and refuses a plan that differs (ADR-0060)."""

import hashlib
import json
import math
import random
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace

import pytest
from persistence import (
    SELF_APPROVAL_EXCLUDED_VALUE_KEYS,
    _automatic_flow_violation,
    _automatic_run_expected,
    _evidence_flow_m3_h,
    _execution_request_plan_violation,
    _plan_operation_violation,
    automatic_approval_refusal,
    automatic_candidate_refusal,
    evaluate_self_approval,
)

from shared.automatic_irrigation_run import FLAG, RUNNER_FLAG

pytestmark = pytest.mark.unit
TENANT = "11111111-1111-1111-1111-111111111111"
DAY = 24 * 3600


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


def canonical_digest(value):
    text = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(text.encode()).hexdigest()


def decision_value():
    """A decision as the platform seals it, written out by hand: the worked example."""
    now = datetime.now(UTC)
    flow = {
        "kind": "metered_run",
        "run_id": "run-1",
        "valve_id": "v-1",
        "field_id": "f",
        "actuator_device_id": "act-1",
        "volume_quality": "measured_meter",
        "volume_m3": 120.0,
        "runtime_minutes": 30.0,
        "measured_at": (now - timedelta(days=2)).isoformat(),
        "as_applied_digest": "e" * 64,
    }
    water = {
        "canonical": {
            "tenant_id": TENANT,
            "field_id": "f",
            "season_id": "s",
            "operational_eligible": True,
            "valid_until": (now + timedelta(days=2)).isoformat(),
        },
        "applied_water_status": "recorded",
        "weather": {},
        "et0": {},
    }
    soak = {
        "record_id": "soak-1",
        "field_id": "f",
        "soak_sec": 300,
        "set_by": "agronomist-1",
        "set_at": (now - timedelta(days=20)).isoformat(),
    }
    source = {
        "schema_version": "automatic-irrigation-source/v1",
        "tenant_id": TENANT,
        "field_id": "f",
        "season_id": "s",
        "net_depth_mm": 51.2,
        "application_efficiency": 0.8,
        "efficiency_source": "fields.irrigation_efficiency_pct",
        "irrigated_area_ha": 4.0,
        "area_source": "fields.area_ha",
        "valve_id": "v-1",
        "actuator_device_id": "act-1",
        "proven_flow_m3_h": 240.0,
        "target_depth_mm": 64.0,
        "target_volume_m3": 2560.0,
        "opening_count": 22,
        "opening_duration_sec": 1745,
        "soak_sec": 300,
        "run_duration_sec": 44690,
        "planned_volume_m3": float(Fraction(38390 * 240, 3600)),
        "volume_shortfall_m3": float(Fraction(10 * 240, 3600)),
        "valid_from": (now + timedelta(minutes=5)).isoformat(),
        "valid_until": (now + timedelta(hours=20)).isoformat(),
        "flow_evidence": flow,
        "flow_evidence_digest": canonical_digest(flow),
        "soak_evidence": soak,
        "soak_evidence_digest": canonical_digest(soak),
        "water_truth": water,
        "water_truth_digest": canonical_digest(water),
    }
    return {
        "season_id": "s",
        "recommendation": {
            "should_irrigate": True,
            "target_refill_mm": 51.2,
            "application": {"application_efficiency": 0.8},
        },
        "automatic_execution_source": source,
    }


def redigest(source):
    source["flow_evidence_digest"] = canonical_digest(source["flow_evidence"])
    soak = source["soak_evidence"]
    source["soak_evidence_digest"] = None if soak is None else canonical_digest(soak)
    source["water_truth_digest"] = canonical_digest(source["water_truth"])


def plan_of(value, **changes):
    source = value["automatic_execution_source"]
    bodies = ("flow_evidence", "soak_evidence", "water_truth")
    data = {
        "operation_type": "automatic_irrigation",
        "constraints": {k: deepcopy(v) for k, v in source.items() if k not in bodies},
        "planned_start": datetime.fromisoformat(source["valid_from"]),
        "planned_end": datetime.fromisoformat(source["valid_until"]),
        "target_zone_ids": [],
        "required_resources": [{"device_id": source["actuator_device_id"]}],
    }
    data.update(changes)
    return SimpleNamespace(**data)


def violation(value, plan=None):
    plan = plan or plan_of(value)
    decision = {
        "tenant_id": TENANT,
        "field_id": "f",
        "decision_type": "irrigation",
        "decision_value": json.dumps(value),
        "approved_decision_value_digest": "c" * 64,
    }
    return _plan_operation_violation(decision, plan.operation_type, plan)


def recorded(value, **changes):
    data = {
        "stage": "candidate",
        "decision_type": "irrigation",
        "field_id": "f",
        "decision_value": value,
    }
    data.update(changes)
    return automatic_candidate_refusal(SimpleNamespace(**data), TENANT)


def test_the_signed_run_is_accepted_when_stored_and_when_planned():
    value = decision_value()
    assert recorded(value) is None
    assert violation(value) is None


# ── an altered plan ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", sorted(plan_of(decision_value()).constraints))
def test_no_signed_value_may_be_left_out_or_changed(key):
    value = decision_value()
    plan = plan_of(value)
    del plan.constraints[key]
    assert violation(value, plan) == "automatic_irrigation_source_incomplete"
    for changed in ("other", 1, True, None):
        plan = plan_of(value)
        plan.constraints[key] = changed
        assert violation(value, plan) == "plan_constraints_differ_from_approved_source", changed


def test_an_equal_looking_boolean_is_not_the_signed_number():
    value = decision_value()
    source = value["automatic_execution_source"]
    # A one-opening run: JSON true must not pass for the count 1.
    source.update(
        net_depth_mm=0.4,
        target_depth_mm=0.5,
        target_volume_m3=20.0,
        opening_count=1,
        opening_duration_sec=300,
        soak_sec=None,
        soak_evidence=None,
        soak_evidence_digest=None,
        run_duration_sec=300,
        planned_volume_m3=20.0,
        volume_shortfall_m3=0.0,
    )
    value["recommendation"]["target_refill_mm"] = 0.4
    assert violation(value) is None
    plan = plan_of(value)
    plan.constraints["opening_count"] = True
    assert violation(value, plan) == "plan_constraints_differ_from_approved_source"
    source["opening_count"] = True
    assert recorded(value) == "automatic_irrigation_source_amount_invalid"
    # Nothing was soaked, so no digest may claim otherwise.
    source.update(opening_count=1, soak_evidence_digest=canonical_digest(None))
    assert recorded(value) == "automatic_irrigation_source_evidence_digest_mismatch"


def test_a_plan_may_not_add_its_own_terms():
    value = decision_value()
    for extra in ({"max_irrigation_mm": 51.2}, {"max_duration_sec": 1800}, {"note": "x"}):
        plan = plan_of(value)
        plan.constraints.update(extra)
        assert violation(value, plan) == "plan_constraints_differ_from_approved_source"


def test_the_plan_window_is_the_signed_window():
    value = decision_value()
    good = plan_of(value)
    for changes in (
        {"planned_start": good.planned_start + timedelta(seconds=1)},
        {"planned_end": good.planned_end + timedelta(seconds=1)},
        {"planned_end": None},
        {"planned_start": None},
    ):
        assert (
            violation(value, plan_of(value, **changes))
            == "plan_window_differs_from_approved_source"
        )


def test_the_plan_moves_the_signed_valve_only_and_names_no_zone():
    value = decision_value()
    for resources in (
        [],
        [{"device_id": "act-2"}],
        [{"device_id": "act-1"}, {"device_id": "act-2"}],
        [{"device_id": "act-1", "target_id": "act-2"}],
        [{"device_id": "act-1", "valve_id": "v-2"}],
        [{"note": "act-1"}],
        ["act-1"],
    ):
        assert (
            violation(value, plan_of(value, required_resources=resources))
            == "automatic_irrigation_plan_valve_mismatch"
        ), resources
    ok = [{"device_id": "act-1", "target_id": "act-1", "valve_id": "v-1"}]
    assert violation(value, plan_of(value, required_resources=ok)) is None
    assert (
        violation(value, plan_of(value, target_zone_ids=["z-1"]))
        == "automatic_irrigation_zone_plan_refused"
    )


def test_operation_and_source_go_together():
    value = decision_value()
    for operation in ("irrigation", "manual_irrigation", "open_valve"):
        plan = plan_of(value, operation_type=operation)
        assert violation(value, plan) == "automatic_run_needs_automatic_irrigation_plan"
    assert violation(value, plan_of(value, operation_type="  Automatic_Irrigation ")) is None
    plan = plan_of(value)
    del value["automatic_execution_source"]
    assert violation(value, plan) == "automatic_irrigation_source_missing"


# ── a source that does not hold up, however it was sealed ────────────────────


@pytest.mark.parametrize(
    "key,bad",
    [
        ("net_depth_mm", 51.3),
        ("target_depth_mm", 51.2),  # the net depth in the gross place
        ("target_depth_mm", 64.0001),
        ("target_volume_m3", 2560.1),
        ("application_efficiency", 0.81),
        ("irrigated_area_ha", 4.1),
        ("proven_flow_m3_h", 241.0),
        ("opening_count", 21),
        ("opening_count", 22.0001),
        ("opening_duration_sec", 1746),
        ("opening_duration_sec", 1801),
        ("soak_sec", 0),
        ("run_duration_sec", 44689),
        ("planned_volume_m3", 2560.0),
        ("volume_shortfall_m3", 0.0),
    ],
)
def test_every_number_is_recomputed_here(key, bad):
    value = decision_value()
    value["automatic_execution_source"][key] = bad
    assert recorded(value) is not None
    assert violation(value) is not None


@pytest.mark.parametrize(
    "key", ["net_depth_mm", "application_efficiency", "irrigated_area_ha", "proven_flow_m3_h"]
)
@pytest.mark.parametrize("bad", [None, True, "4", 0, -1, float("nan"), float("inf")])
def test_no_amount_is_coerced(key, bad):
    value = decision_value()
    value["automatic_execution_source"][key] = bad
    assert recorded(value) == "automatic_irrigation_source_amount_invalid"


def mutate(path, new, *, again=True):
    value = decision_value()
    node = value
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = new
    if again:
        redigest(value["automatic_execution_source"])
    return value


SRC = "automatic_execution_source"


@pytest.mark.parametrize(
    "path,new,reason",
    [
        ((SRC, "schema_version"), "v2", "automatic_irrigation_source_invalid"),
        ((SRC, "tenant_id"), "other", "automatic_irrigation_source_scope_mismatch"),
        ((SRC, "field_id"), "g", "automatic_irrigation_source_scope_mismatch"),
        (("season_id",), "s2", "automatic_irrigation_source_scope_mismatch"),
        ((SRC, "valve_id"), " ", "automatic_irrigation_source_valve_missing"),
        ((SRC, "actuator_device_id"), "", "automatic_irrigation_source_valve_missing"),
        ((SRC, "valve_id"), ["v-1", "v-2"], "automatic_irrigation_source_valve_missing"),
        ((SRC, "efficiency_source"), "assumed", "automatic_irrigation_source_origin_unknown"),
        ((SRC, "area_source"), "user", "automatic_irrigation_source_origin_unknown"),
        ((SRC, "flow_evidence", "kind"), "design", "automatic_irrigation_source_flow_unproven"),
        (
            (SRC, "flow_evidence", "volume_quality"),
            "derived_flow_time",
            "automatic_irrigation_source_flow_unproven",
        ),
        (
            (SRC, "flow_evidence", "actuator_device_id"),
            "act-2",
            "automatic_irrigation_source_flow_unproven",
        ),
        ((SRC, "flow_evidence", "field_id"), "g", "automatic_irrigation_source_flow_unproven"),
        ((SRC, "flow_evidence", "volume_m3"), 121.0, "automatic_irrigation_source_flow_unproven"),
        ((SRC, "flow_evidence", "measured_at"), "x", "automatic_irrigation_source_flow_unproven"),
        ((SRC, "flow_evidence"), None, "automatic_irrigation_source_flow_unproven"),
        ((SRC, "soak_evidence"), None, "automatic_irrigation_source_soak_unproven"),
        ((SRC, "soak_evidence", "set_by"), "", "automatic_irrigation_source_soak_unproven"),
        ((SRC, "soak_evidence", "field_id"), "g", "automatic_irrigation_source_soak_unproven"),
        ((SRC, "soak_evidence", "soak_sec"), 60, "automatic_irrigation_source_soak_unproven"),
        ((SRC, "soak_evidence", "record_id"), " ", "automatic_irrigation_source_soak_unproven"),
        (
            (SRC, "water_truth", "canonical", "operational_eligible"),
            False,
            "automatic_irrigation_source_water_not_operational",
        ),
        (
            (SRC, "water_truth", "applied_water_status"),
            None,
            "automatic_irrigation_source_water_not_operational",
        ),
        (
            (SRC, "water_truth", "canonical", "tenant_id"),
            "other",
            "automatic_irrigation_source_scope_mismatch",
        ),
        (("recommendation", "should_irrigate"), None, "decision_does_not_recommend_irrigation"),
        (("requires_expert_review",), True, "decision_does_not_recommend_irrigation"),
        (("recommendation", "target_refill_mm"), 50, "automatic_irrigation_source_net_mismatch"),
        (
            ("recommendation", "application", "application_efficiency"),
            0.7,
            "automatic_irrigation_source_efficiency_mismatch",
        ),
    ],
)
def test_the_evidence_behind_the_numbers_is_checked(path, new, reason):
    assert recorded(mutate(path, new)) == reason


UNKNOWN = "automatic_irrigation_source_unknown_key"
INVISIBLE = "\u200b\u2060\ufeff"


def with_flow_test(**changes):
    """The same run proven by an approved commissioning test of the valve: 60 m3 in 15 minutes."""
    value = decision_value()
    value[SRC]["flow_evidence"] = {
        "kind": "commissioning_test",
        "test_id": "test-1",
        "valve_id": "v-1",
        "field_id": "f",
        "actuator_device_id": "act-1",
        "instrument": "portable ultrasonic meter",
        "volume_m3": 60.0,
        "duration_sec": 900,
        "measured_at": (datetime.now(UTC) - timedelta(days=60)).isoformat(),
        "recorded_by": "technician-1",
        "approved_by": "agronomist-1",
        "test_digest": "d" * 64,
        **changes,
    }
    redigest(value[SRC])
    return value


def test_an_approved_commissioning_test_proves_the_flow_and_nothing_less_does():
    assert recorded(with_flow_test()) is None
    assert violation(with_flow_test()) is None
    for changes in (
        {"valve_id": "v-2"},
        {"valve_id": None},
        {"field_id": "g"},
        {"actuator_device_id": "act-2"},
        {"test_id": " "},
        {"approved_by": None},
        {"recorded_by": ""},
        {"approved_by": " Technician-1"},
        {"volume_m3": 61.0},
        {"volume_m3": True},
        {"duration_sec": 901},
        {"duration_sec": 900.0},
        {"duration_sec": 0},
        {"kind": "design"},
        {"kind": ["commissioning_test"]},
        {"kind": " commissioning_test"},
        {"approved_by": INVISIBLE},
        {"recorded_by": INVISIBLE},
        # Dated after the decision was sealed for.
        {"measured_at": (datetime.now(UTC) + timedelta(days=2)).isoformat()},
    ):
        assert recorded(with_flow_test(**changes)) == "automatic_irrigation_source_flow_unproven", (
            changes
        )
    # The terms of one kind do not travel with the other, nor any term of neither.
    for changes in (
        {"kind": "metered_run"},
        {"runtime_minutes": 15.0, "volume_quality": "measured_meter"},
        {"max_irrigation_mm": 640.0},
    ):
        assert recorded(with_flow_test(**changes)) == UNKNOWN, changes
    old = (datetime.now(UTC) - timedelta(days=179, hours=23)).isoformat()
    assert recorded(with_flow_test(measured_at=old)) == "automatic_valve_flow_evidence_stale"


def test_an_implausible_flow_test_is_refused_even_when_it_adds_up():
    for volume, seconds in ((300.0, 900), (0.02, 900), (4.0, 59), (5760.0, 86401)):
        value = with_flow_test(volume_m3=volume, duration_sec=seconds)
        value[SRC]["proven_flow_m3_h"] = float(Fraction(str(volume)) * 3600 / seconds)
        assert recorded(value) == "automatic_irrigation_source_flow_unproven"


def test_evidence_changed_after_sealing_is_caught_by_its_digest():
    for path in (
        (SRC, "flow_evidence", "run_id"),
        (SRC, "soak_evidence", "reason"),
        (SRC, "water_truth", "canonical", "valid_until"),
    ):
        later = (datetime.now(UTC) + timedelta(days=3)).isoformat()
        value = mutate(path, later, again=False)
        assert recorded(value) == "automatic_irrigation_source_evidence_digest_mismatch"


@pytest.mark.parametrize(
    "path",
    [
        (),
        ("flow_evidence",),
        ("soak_evidence",),
        ("water_truth",),
        ("water_truth", "canonical"),
        ("water_truth", "weather"),
        ("water_truth", "et0"),
    ],
)
def test_a_key_nobody_checks_is_refused_wherever_it_hides(path):
    """A reservation reads ``max_irrigation_mm``: ten times the dose must not travel beside it."""
    value = decision_value()
    node = value[SRC]
    for step in path:
        node = node[step]
    node["max_irrigation_mm"] = 640.0
    redigest(value[SRC])
    assert recorded(value) == UNKNOWN
    assert violation(value) == UNKNOWN


@pytest.mark.parametrize("limit", ["max_irrigation_mm", "max_amount_mm", "max_duration_minutes"])
@pytest.mark.parametrize("where", [(), ("constraints",), ("recommendation", "limits", 0)])
def test_no_second_limit_stands_beside_the_signed_run(limit, where):
    """The reservation and the request read these names as the limit of a plan: the one number the
    person signed is the run's own."""
    value = decision_value()
    body = {limit: 640.0}
    for step in reversed(where):
        body = [body] if step == 0 else {step: body}
    assert violation({**value, "note": "no limit"}) is None
    assert violation({**value, **body}) == "automatic_run_has_another_limit"
    assert recorded({**value, **body}) == "automatic_run_has_another_limit"


def test_evidence_that_is_no_mapping_is_refused_by_name():
    for path, new, reason in (
        ((SRC, "water_truth", "weather"), "text", UNKNOWN),
        ((SRC, "water_truth", "et0"), [1], UNKNOWN),
        (
            (SRC, "water_truth", "canonical"),
            "x",
            "automatic_irrigation_source_water_not_operational",
        ),
        ((SRC, "water_truth"), "x", "automatic_irrigation_source_water_not_operational"),
        (("recommendation",), "irrigate", "decision_does_not_recommend_irrigation"),
        (("recommendation",), [True], "decision_does_not_recommend_irrigation"),
        (
            ("recommendation", "application"),
            "0.8",
            "automatic_irrigation_source_efficiency_mismatch",
        ),
        (("recommendation", "application"), 0.8, "automatic_irrigation_source_efficiency_mismatch"),
    ):
        value = mutate(path, new, again=path[0] == SRC and len(path) > 1)
        assert recorded(value) == reason, path
        assert violation(value) == reason, path


@pytest.mark.parametrize("bad", ["\ud800", "a\x00b", float("nan"), float("inf")])
def test_what_postgres_cannot_store_is_refused_by_name(bad):
    source, mismatch = "automatic_irrigation_source_", "evidence_digest_mismatch"
    for path, reason in (
        ((SRC, "flow_evidence", "run_id"), source + mismatch),
        ((SRC, "water_truth", "weather", "source"), source + mismatch),
        ((SRC, "season_id"), source + "scope_mismatch"),
        (("note",), "automatic_irrigation_decision_unstorable"),
        (("recommendation", "note"), "automatic_irrigation_decision_unstorable"),
    ):
        assert recorded(mutate(path, bad, again=False)) == reason
    value = decision_value()
    value["list"] = [{bad: 1}]
    assert recorded(value) == "automatic_irrigation_decision_unstorable"


@pytest.mark.parametrize("number", [-0.0, 1e16, -2.5e17])
def test_a_number_postgres_gives_back_differently_is_refused_before_anyone_signs(number):
    """jsonb returns 0.0 for -0.0 and an integer for 1e16: the digest would no longer match."""
    path = (SRC, "water_truth", "weather", "rain_recent_mm")
    assert recorded(mutate(path, number)) == "automatic_irrigation_source_number_unstable"
    assert recorded(mutate(path, 1e-7)) is None
    assert recorded(mutate(path, 0.0)) is None


def test_a_name_has_to_be_visible():
    for path, reason in (
        ((SRC, "soak_evidence", "set_by"), "automatic_irrigation_source_soak_unproven"),
        ((SRC, "valve_id"), "automatic_irrigation_source_valve_missing"),
        ((SRC, "actuator_device_id"), "automatic_irrigation_source_valve_missing"),
    ):
        for blank in (INVISIBLE, "\u3164", "\u2800", " \t", ""):
            assert recorded(mutate(path, blank)) == reason, (path, blank)


def test_the_soak_is_whole_seconds_that_fit_a_window_and_was_set_in_the_past():
    unproven = "automatic_irrigation_source_soak_unproven"
    for soak in (-1, 24 * 3600 + 1, 10**18):
        value = decision_value()
        value[SRC]["soak_sec"] = value[SRC]["soak_evidence"]["soak_sec"] = soak
        value[SRC]["run_duration_sec"] = 22 * 1745 + 21 * soak
        redigest(value[SRC])
        assert recorded(value) == unproven, soak
    for set_at in (
        None,
        "",
        "2026-12-01T00:00:00",
        (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    ):
        assert recorded(mutate((SRC, "soak_evidence", "set_at"), set_at)) == unproven, set_at


def test_a_flow_measured_in_the_future_is_refused_when_stored_and_when_planned():
    ahead = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    value = mutate((SRC, "flow_evidence", "measured_at"), ahead)
    assert recorded(value) == "automatic_irrigation_source_flow_unproven"
    assert violation(value) == "automatic_irrigation_source_flow_unproven"


def test_the_metered_run_is_of_this_valve_and_long_enough_to_mean_something():
    for changes in (
        {"valve_id": "v-2"},
        {"valve_id": None},
        # The same 240 m3/h, over 1.5 ms, over just under ten minutes, or under one cubic metre.
        {"runtime_minutes": 0.000025, "volume_m3": 0.0001},
        {"runtime_minutes": 9.99, "volume_m3": 39.96},
    ):
        value = decision_value()
        value[SRC]["flow_evidence"].update(changes)
        redigest(value[SRC])
        assert recorded(value) == "automatic_irrigation_source_flow_unproven", changes
    value = decision_value()
    value[SRC]["flow_evidence"].update(runtime_minutes=10.0, volume_m3=40.0)
    redigest(value[SRC])
    assert recorded(value) is None
    value[SRC]["flow_evidence"].update(runtime_minutes=30.0, volume_m3=0.9)
    value[SRC]["proven_flow_m3_h"] = 1.8
    redigest(value[SRC])
    assert recorded(value) == "automatic_irrigation_source_flow_unproven"


def test_the_exact_limits_of_a_metered_run():
    """10 minutes, 1 m3 and 30 days are inside; the next smaller or later is not."""

    def flow(minutes, volume):
        evidence = {"kind": "metered_run", "volume_quality": "measured_meter"}
        return _evidence_flow_m3_h({**evidence, "runtime_minutes": minutes, "volume_m3": volume})

    assert (flow(10, 1), flow(10.0, 1.0), flow(30.0, 1.0)) == (6, 6, 2)
    assert flow(9.999999, 1.0) is flow(10.0, 0.999999) is None
    source = decision_value()[SRC]
    measured = datetime.fromisoformat(source["flow_evidence"]["measured_at"])
    edge = measured + timedelta(days=30)
    assert _automatic_flow_violation(source, edge) is None
    late = _automatic_flow_violation(source, edge + timedelta(microseconds=1))
    assert late == "automatic_valve_flow_evidence_stale"


def test_an_implausible_efficiency_is_refused_even_when_it_adds_up():
    value = decision_value()
    source = value[SRC]
    source["application_efficiency"] = 0.1
    value["recommendation"]["application"]["application_efficiency"] = 0.1
    assert recorded(value) == "automatic_irrigation_source_efficiency_invalid"


def test_window_limits_are_checked_here_too():
    now = datetime.now(UTC)
    flow_age = (now - timedelta(days=29, hours=23)).isoformat()
    for path, new, reason in (
        (
            (SRC, "valid_until"),
            (now + timedelta(hours=25)).isoformat(),
            "automatic_window_too_long",
        ),
        (
            (SRC, "water_truth", "canonical", "valid_until"),
            (now + timedelta(hours=1)).isoformat(),
            "automatic_irrigation_source_water_validity_exceeded",
        ),
        (
            (SRC, "flow_evidence", "measured_at"),
            flow_age,
            "automatic_valve_flow_evidence_stale",
        ),
        ((SRC, "valid_until"), "2026-12-25T00:00:00", "automatic_irrigation_source_window_invalid"),
        (
            (SRC, "valid_until"),
            (now + timedelta(hours=12)).isoformat(),
            "RUN_DOES_NOT_FIT_WINDOW",
        ),
    ):
        assert recorded(mutate(path, new)) == reason


def test_a_late_plan_must_still_fit_what_is_left_of_the_window():
    now = datetime.now(UTC)
    value = decision_value()
    source = value[SRC]
    source["valid_from"] = (now - timedelta(hours=10)).isoformat()
    source["valid_until"] = (now + timedelta(hours=12)).isoformat()
    assert recorded(value) is None  # 22 h hold the 12.4 h run when it was signed
    assert violation(value) == "RUN_DOES_NOT_FIT_WINDOW"
    source["valid_from"] = (now - timedelta(hours=20)).isoformat()
    source["valid_until"] = (now - timedelta(seconds=1)).isoformat()
    assert violation(value) == "automatic_irrigation_source_expired"


# ── storing, approving, dispatching ──────────────────────────────────────────


def test_a_candidate_with_a_source_is_an_irrigation_candidate_with_one_source():
    value = decision_value()
    assert recorded(value, stage="final") == "automatic_run_must_be_a_candidate"
    assert (
        recorded(value, decision_type="irrigation_deficit")
        == "automatic_run_requires_irrigation_decision"
    )
    assert recorded(value, field_id=None) == "automatic_irrigation_source_scope_mismatch"
    value["manual_execution_source"] = {"schema_version": "manual-irrigation-source/v1"}
    assert recorded(value) == "automatic_run_and_manual_source_together"
    for empty in (None, {}, []):
        assert recorded({SRC: empty}) == "automatic_irrigation_source_invalid"


def test_switched_off_nothing_new_is_stored_planned_or_approved(monkeypatch):
    value = decision_value()
    monkeypatch.delenv(FLAG)
    assert recorded(value) == "automatic_irrigation_run_disabled"
    assert violation(value) == "automatic_irrigation_run_disabled"
    assert (
        automatic_approval_refusal(value, creator="a", reviewer="b", signed=True)
        == "automatic_irrigation_run_disabled"
    )


@pytest.mark.parametrize("flag", ["", "0", "false", "off", "maybe"])
def test_switched_off_decisions_without_a_source_are_untouched(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    value = {"recommendation": {"should_irrigate": True}, "recommended_irrigation_mm": 20}
    for kind in ("irrigation", "irrigation_deficit", "fertilization"):
        assert recorded(value, decision_type=kind, stage="final", field_id=None) is None
    assert automatic_approval_refusal(value, creator=None, reviewer="p", signed=False) is None
    plan = plan_of(
        decision_value(), operation_type="irrigation", constraints={"max_irrigation_mm": 20}
    )
    assert violation(value, plan) is None


def test_only_a_signed_other_person_approves():
    value = decision_value()

    def approve(creator="grower-1", reviewer="agronomist-1", signed=True):
        return automatic_approval_refusal(value, creator=creator, reviewer=reviewer, signed=signed)

    assert approve() is None
    assert approve(signed=False) == "automatic_run_needs_a_signed_person"
    assert approve(creator=None) == "automatic_run_creator_unknown"
    assert approve(creator=" ") == "automatic_run_creator_unknown"
    assert approve(reviewer="Grower-1 ") == "automatic_run_needs_another_approver"


def test_the_single_operator_exception_never_covers_it():
    assert SRC in SELF_APPROVAL_EXCLUDED_VALUE_KEYS
    policy = {
        "enabled": True,
        "tenants": frozenset({TENANT}),
        "decision_types": frozenset({"scouting"}),
        "max_risk_level": "CRITICAL",
    }
    ask = dict(
        tenant_id=TENANT,
        action="approve",
        decision_type="scouting",  # "irrigation" is excluded by its type; this proves the key
        proposer="a",
        approver="a",
        acknowledged=True,
        acknowledgement_reason="alone on the farm",
        policy=policy,
    )
    value = {"risk_level": "LOW"}
    assert evaluate_self_approval(decision_value=value, **ask)["allowed"] is True
    verdict = evaluate_self_approval(decision_value={**value, SRC: {"x": 1}}, **ask)
    assert verdict["refusal"] == "self_approval_excluded_operation"


def request_against_plan(command, target_type="equipment"):
    now = datetime.now(UTC)
    plan = {
        "decision_id": "d",
        "decision_field_id": "f",
        "plan_operation_type": "automatic_irrigation",
        "planned_start": now - timedelta(minutes=1),
        "planned_end": now + timedelta(hours=2),
        "required_resources": [{"device_id": "act-1"}],
        "target_zone_ids": [],
        "constraints": {"opening_duration_sec": 600},
    }
    payload = SimpleNamespace(
        execution_plan_id="p",
        operation_type="automatic_irrigation",
        target_type=target_type,
        target_id="act-1",
        command_payload={
            "command": command,
            "payload": {"device_id": "act-1", "field_id": "f", "duration_sec": 600},
        },
    )
    return _execution_request_plan_violation(plan, payload, now=now)


def test_nothing_opens_from_an_automatic_plan_while_the_runner_is_switched_off(monkeypatch):
    """What a numbered opening needs once it is on: test_automatic_irrigation_runner_pg16.py."""
    monkeypatch.delenv(RUNNER_FLAG, raising=False)
    for command in ("open", "open_valve", "start", None):
        assert request_against_plan(command) == "automatic_run_has_no_runner"
        assert request_against_plan(command, "task") == "automatic_run_has_no_runner"
    # A close is the safe direction and is never held back by this rule.
    assert request_against_plan("close") is None


@pytest.mark.parametrize("on", [{RUNNER_FLAG: "1"}, {FLAG: "1", RUNNER_FLAG: "no"}])
def test_the_runner_needs_both_switches(monkeypatch, on):
    monkeypatch.delenv(FLAG, raising=False)
    for name, value in on.items():
        monkeypatch.setenv(name, value)
    assert request_against_plan("open") == "automatic_run_has_no_runner"


def test_a_task_never_opens_a_sealed_run(monkeypatch):
    monkeypatch.setenv(RUNNER_FLAG, "1")
    assert request_against_plan("open", "task") == "automatic_run_opens_equipment_only"


# ── arithmetic: this service's own, against an exact outside calculation ─────


def test_arithmetic_against_an_independent_exact_calculation():
    rng = random.Random(61)
    for _ in range(20_000):
        net = round(10 ** rng.uniform(-3, 2.5), 3) or 0.001
        efficiency = rng.choice([1.0, 0.2, rng.randint(2000, 10000) / 10000])
        area = round(10 ** rng.uniform(-2, 5), 2) or 0.01
        flow = 10 ** rng.uniform(-2, 5)
        soak = rng.choice([0, 1, 300])
        run = _automatic_run_expected(net, efficiency, area, flow, soak)
        exact = [Fraction(Decimal(repr(x))) for x in (net, efficiency, area, flow)]
        volume = exact[0] * 10 * exact[2] / exact[1]
        seconds = math.floor(volume * 3600 / exact[3])
        if seconds == 0:
            assert run is None
            continue
        count = -(-seconds // 1800)
        assert run["opening_count"] == count
        assert run["opening_duration_sec"] == seconds // count <= 1800
        poured = count * run["opening_duration_sec"] * exact[3] / 3600
        assert poured <= volume
        assert run["planned_volume_m3"] == float(poured)
        assert run["volume_shortfall_m3"] == float(volume - poured)
        assert run["target_volume_m3"] == float(volume)
        assert run["target_depth_mm"] == float(exact[0] / exact[1])
