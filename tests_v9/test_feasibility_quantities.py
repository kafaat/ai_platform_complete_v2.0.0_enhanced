"""Feasibility costs traced to design/simulation quantities.

The gap this measures: a lifecycle ``SupplyOption`` took ``annual_delivered_m3`` and
``annual_energy_kwh`` only as typed numbers, so a cost could not be traced to the hourly
schedule or design that produced them, and design quantities (earthworks cut/fill) had no
way into the bill of quantities.

Here the sources are the REAL solver outputs (the hourly energy-aware MPC and the
reservoir/booster hourly plan), built with the same fixtures their own tests use. The
expected values are recomputed in this file from the result's own rows, and the digests
are recomputed with ``hashlib`` independently of the module under test.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytestmark = pytest.mark.unit

from api.feasibility_models import FeasibilityRequest  # noqa: E402
from test_farmland_p1_network import request_for, run  # noqa: E402
from test_hourly_energy_aware_irrigation_mpc import forecast, gate, solve, water  # noqa: E402
from test_rtk_survey import (  # noqa: E402
    _csv,
    _import,
    _lattice_result,
    _row,
    _rtk_earthworks_design,
)

YEAR_HOURS = 8760
EARTHWORKS_DIGEST = "9" * 64


def _sha(payload) -> str:
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _schedule(**kwargs) -> dict:
    return solve(**kwargs).to_dict()


def _network_result() -> dict:
    return run(request_for("north", "summer")).model_dump(mode="json")


def _net_window(schedule: dict) -> tuple[float, float]:
    """Storage-corrected net demand of one window, from the schedule's own published fields.

    net mm = scheduled mm + (final − initial depletion), converted with the schedule's own
    m³/mm and kWh/m³ ratios — recomputed here independently of the module under test.
    """
    scheduled_mm = schedule["scheduled_irrigation_mm"]
    net_mm = scheduled_mm + schedule["final_depletion_mm"] - schedule["initial_depletion_mm"]
    water_m3 = net_mm * schedule["scheduled_volume_m3"] / scheduled_mm
    energy = (
        water_m3 * schedule["objectives"]["j2_total_energy_kwh"] / schedule["scheduled_volume_m3"]
    )
    return water_m3, energy


def _mpc_period(schedule: dict, hours: int = 2160, ref: str = "summer peak week") -> dict:
    return {
        "source_kind": "hourly_energy_aware_mpc",
        "source_digest": schedule["schedule_digest"],
        "source_ref": ref,
        "represented_hours_per_year": hours,
        "result": schedule,
    }


def _derivation(*periods) -> dict:
    return {"method": "representative_period_scaling.v1", "periods": list(periods)}


def _option(kind: str, capital: float, price: float, **quantities) -> dict:
    option = {
        "source": kind,
        "source_ref": "synthetic quote",
        "boq": [
            {
                "item": "equipment",
                "unit": "set",
                "quantity": 1,
                "unit_price": capital,
                "service_life_years": 10,
            }
        ],
        "annual_maintenance": 10,
        "energy_price_per_kwh": price,
    }
    option.update(quantities)
    return option


def _scenario(grid: dict | None = None, **extra_grid) -> dict:
    grid = grid or _option("grid", 100, 2, annual_delivered_m3=1000, annual_energy_kwh=100)
    grid.update(extra_grid)
    return {
        "currency": "YER",
        "horizon_years": 2,
        "discount_rate": 0,
        "baseline": "grid",
        "options": [
            grid,
            _option("diesel", 200, 3, annual_delivered_m3=1000, annual_energy_kwh=100),
            _option("solar", 400, 0, annual_delivered_m3=1000, annual_energy_kwh=100),
        ],
    }


def _evaluate(scenario: dict) -> dict:
    request = FeasibilityRequest(
        area_ha=1, yield_t_per_ha=1, price_per_t=1, lifecycle_scenario=scenario
    )
    return request.lifecycle_scenario.evaluate()


def _derived_grid(*periods) -> dict:
    return _option("grid", 100, 2, derived_from=_derivation(*periods))


# ─── derivation math ────────────────────────────────────────────────────────


def test_mpc_schedule_scales_to_a_year_by_represented_hours():
    schedule = _schedule()
    assert schedule["horizon_hours"] == 24 and schedule["actions"]
    report = _evaluate(_scenario(_derived_grid(_mpc_period(schedule, hours=2160))))
    grid = report["options"][0]

    # 24 h of ETc 0.2 mm/h = 4.8 mm of demand: the schedule irrigates 4.32 mm and lets the
    # root zone deplete by 0.48 mm, so the window's net demand is the full 4.8 mm.
    assert schedule["scheduled_irrigation_mm"] == pytest.approx(4.32)
    water_m3, energy_kwh = _net_window(schedule)
    assert water_m3 == pytest.approx(4.8 * 500)  # 50 ha → 500 m³/mm
    expected_water = water_m3 * 2160 / 24
    expected_energy = energy_kwh * 2160 / 24
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(expected_water)
    assert grid["assumptions"]["annual_energy_kwh"] == pytest.approx(expected_energy)
    # The derived energy is what the opex is computed from: 10 + E × 2/kWh.
    assert grid["annual_opex"] == pytest.approx(10 + expected_energy * 2)

    record = grid["quantity_provenance"]["derivation"]
    assert record["method"] == "representative_period_scaling.v1"
    assert record["hours_per_year"] == YEAR_HOURS
    assert record["represented_hours_per_year"] == 2160
    assert record["unrepresented_hours_per_year"] == YEAR_HOURS - 2160
    assert "unrepresented_hours_assumed_zero_irrigation" in record["limitations"]
    period = record["periods"][0]
    assert period["simulated_hours"] == 24
    assert period["scale_factor"] == pytest.approx(90)
    assert period["simulated_water_m3"] == pytest.approx(schedule["scheduled_volume_m3"])
    assert period["simulated_energy_kwh"] == pytest.approx(
        schedule["objectives"]["j2_total_energy_kwh"]
    )
    storage = period["soil_storage_correction"]
    assert storage["initial_depletion_mm"] == schedule["initial_depletion_mm"]
    assert storage["final_depletion_mm"] == schedule["final_depletion_mm"]
    assert storage["net_demand_mm"] == pytest.approx(4.8)
    assert storage["implied_area_ha"] == pytest.approx(50)
    assert storage["kwh_per_m3"] == pytest.approx(0.3)
    assert period["annualisable_water_m3"] == pytest.approx(water_m3)
    assert "window_soil_storage_change_corrected" in record["limitations"]


def test_two_seasonal_windows_add_and_the_rest_of_the_year_is_zero():
    peak = _schedule()
    shoulder = _schedule(canonical_water_state=water(dr=62.0))
    assert peak["schedule_digest"] != shoulder["schedule_digest"]
    report = _evaluate(
        _scenario(
            _derived_grid(
                _mpc_period(peak, hours=2208, ref="Jun-Aug"),
                _mpc_period(shoulder, hours=1464, ref="Apr-May"),
            )
        )
    )
    grid = report["options"][0]
    expected = _net_window(peak)[0] * 2208 / 24 + _net_window(shoulder)[0] * 1464 / 24
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(expected)
    record = grid["quantity_provenance"]["derivation"]
    assert record["unrepresented_hours_per_year"] == YEAR_HOURS - 2208 - 1464
    assert record["source_digests"] == [peak["schedule_digest"], shoulder["schedule_digest"]]


def test_reservoir_booster_hourly_plan_is_a_second_governed_source():
    network = _network_result()
    plan = network["reservoir_balance"]["hourly_scenario"]
    period = {
        "source_kind": "reservoir_booster_hourly_plan",
        "source_digest": network["content_digest"],
        "source_ref": "pond booster design",
        "represented_hours_per_year": 4380,
        "result": network,
    }
    grid = _evaluate(_scenario(_derived_grid(period)))["options"][0]
    delivered = sum(h["delivered_m3"] for h in plan["hours"])
    energy = sum(h["energy_used_kwh"] for h in plan["hours"])
    assert delivered == pytest.approx(200)
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(delivered * 4380 / 2)
    assert grid["assumptions"]["annual_energy_kwh"] == pytest.approx(energy * 4380 / 2)
    record = grid["quantity_provenance"]["derivation"]
    assert record["periods"][0]["energy_scope"] == "booster_pump_only"
    assert "booster_energy_only_excludes_well_pumping" in record["limitations"]
    assert "source_plan_unmet_demand" in record["limitations"]
    assert record["periods"][0]["source_digest_verified"] is None
    assert "source_digest_not_recomputable" in record["limitations"]


# ─── traceability digests ───────────────────────────────────────────────────


def test_derived_inputs_carry_source_and_derivation_digests():
    schedule = _schedule()
    grid = _evaluate(_scenario(_derived_grid(_mpc_period(schedule))))["options"][0]
    provenance = grid["quantity_provenance"]
    record = provenance["derivation"]
    for name in ("annual_delivered_m3", "annual_energy_kwh"):
        assert provenance[name]["basis"] == "derived"
        assert provenance[name]["derivation_digest"] == record["derivation_digest"]
        assert provenance[name]["source_digests"] == [schedule["schedule_digest"]]
    period = record["periods"][0]
    assert period["source_digest"] == schedule["schedule_digest"]
    assert period["received_content_digest"] == _sha(schedule)
    assert period["source_custody"] == "caller_supplied"
    assert period["upstream_source_digests"] == schedule["source_digests"]
    assert period["subject"]["field_id"] == "field-1"
    body = {k: v for k, v in record.items() if k != "derivation_digest"}
    assert record["derivation_digest"] == _sha(body)
    assert grid["traceability_digest"] == _sha(
        {
            "source": "grid",
            "assumptions": grid["assumptions"],
            "quantity_provenance": provenance,
            "boq_lines": grid["boq_lines"],
        }
    )
    # The simulation payload is referenced by digest, not echoed into the assumptions.
    assert "derived_from" not in grid["assumptions"]


def test_a_different_schedule_changes_the_traceability_digest():
    first = _evaluate(_scenario(_derived_grid(_mpc_period(_schedule()))))["options"][0]
    other = _schedule(canonical_water_state=water(dr=62.0))
    second = _evaluate(_scenario(_derived_grid(_mpc_period(other))))["options"][0]
    assert first["traceability_digest"] != second["traceability_digest"]
    assert (
        first["quantity_provenance"]["derivation"]["derivation_digest"]
        != second["quantity_provenance"]["derivation"]["derivation_digest"]
    )


def test_a_genuine_schedule_recomputes_to_its_digest():
    schedule = _schedule()
    grid = _evaluate(_scenario(_derived_grid(_mpc_period(schedule))))["options"][0]
    record = grid["quantity_provenance"]["derivation"]
    assert record["periods"][0]["source_digest_verified"] is True
    assert record["unverified_source_digests"] == []
    assert "inline_source_digest_unverified" not in record["limitations"]
    # Inline custody is never presented as platform-verified, even when the digest holds.
    assert "inline_result_not_platform_verified" in record["limitations"]
    provenance = grid["quantity_provenance"]["annual_energy_kwh"]
    assert "inline_result_not_platform_verified" in provenance["limitations"]


def test_tampered_content_under_the_original_digest_is_flagged_unverified():
    """Actions ×100 (totals kept consistent) under the real digest: costed, but flagged."""
    schedule = copy.deepcopy(_schedule())
    for action in schedule["actions"]:
        action["irrigation_volume_m3"] *= 100
        action["expected_energy_kwh"] *= 100
    schedule["scheduled_volume_m3"] = sum(a["irrigation_volume_m3"] for a in schedule["actions"])
    schedule["objectives"]["j2_total_energy_kwh"] = sum(
        a["expected_energy_kwh"] for a in schedule["actions"]
    )
    digest = schedule["schedule_digest"]
    grid = _evaluate(_scenario(_derived_grid(_mpc_period(schedule))))["options"][0]
    record = grid["quantity_provenance"]["derivation"]
    assert record["periods"][0]["source_digest_verified"] is False
    assert record["unverified_source_digests"] == [digest]
    for name in ("annual_delivered_m3", "annual_energy_kwh"):
        provenance = grid["quantity_provenance"][name]
        assert provenance["unverified_source_digests"] == [digest]
        assert "inline_source_digest_unverified" in provenance["limitations"]


# The schedule digest (the producer's key subset) covers neither ``horizon_hours`` nor
# ``final_depletion_mm``, yet both drive the annual quantity (scale factor; net demand).
_OUTSIDE_DIGEST = ["final_depletion_mm", "horizon_hours"]


def _inline_grid(schedule: dict) -> dict:
    return _evaluate(_scenario(_derived_grid(_mpc_period(schedule))))["options"][0]


def _assert_reported_as_caller_supplied(grid: dict, digest: str) -> None:
    record = grid["quantity_provenance"]["derivation"]
    period = record["periods"][0]
    assert period["source_digest_verified"] is True  # what the digest covers does hash
    assert period["source_content_verified"] is False  # ...but not everything costed
    assert period["costed_fields_outside_source_digest"] == _OUTSIDE_DIGEST
    assert "final_depletion_mm" not in period["source_digest_covers"]
    assert record["caller_supplied_unverified_fields"] == {digest: _OUTSIDE_DIGEST}
    for name in ("annual_delivered_m3", "annual_energy_kwh"):
        provenance = grid["quantity_provenance"][name]
        assert (
            "inline_horizon_and_final_depletion_not_covered_by_digest"
            in (provenance["limitations"])
        )
        assert provenance["caller_supplied_unverified_fields"] == {digest: _OUTSIDE_DIGEST}


def test_a_genuine_inline_schedule_is_not_reported_as_fully_verified():
    schedule = _schedule()
    _assert_reported_as_caller_supplied(_inline_grid(schedule), schedule["schedule_digest"])


def test_final_depletion_raised_40_mm_multiplies_water_9x_and_is_not_verified():
    """Reviewer's measurement: +40 mm final depletion → 9.3× annual water, digest still true."""
    schedule = _schedule()
    honest = _inline_grid(schedule)["assumptions"]["annual_delivered_m3"]
    edited = copy.deepcopy(schedule)
    edited["final_depletion_mm"] += 40.0
    grid = _inline_grid(edited)
    assert grid["assumptions"]["annual_delivered_m3"] / honest == pytest.approx(44.8 / 4.8)
    _assert_reported_as_caller_supplied(grid, schedule["schedule_digest"])


def test_horizon_edited_24_to_48_is_not_reported_as_fully_verified():
    """Every action still lies in the first 24 h, so no check can refuse it: it is labelled."""
    schedule = _schedule()
    assert schedule["horizon_hours"] == 24
    edited = copy.deepcopy(schedule)
    edited["horizon_hours"] = 48
    grid = _inline_grid(edited)
    period = grid["quantity_provenance"]["derivation"]["periods"][0]
    assert period["scale_factor"] == 2160 / 48  # half the annual quantity, from one edit
    _assert_reported_as_caller_supplied(grid, schedule["schedule_digest"])


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        # The last action (04:00) falls outside a 22 h horizon from 06:00.
        (lambda s: s.update(horizon_hours=22), "outside the horizon"),
        # 23 h makes 04:00 the final hour: final depletion must be that action's
        # depletion_after (70.28), not the published 70.48.
        (lambda s: s.update(horizon_hours=23), "last action's depletion_after"),
        (lambda s: s.update(final_depletion_mm=s["taw_mm"] + 1), "exceeds taw_mm"),
        (lambda s: s.update(horizon_start="2026-07-13T07:00:00Z"), "outside the horizon"),
        (lambda s: s.update(horizon_start=None), "horizon_start"),
    ],
)
def test_an_inline_horizon_or_final_depletion_inconsistent_with_its_actions_is_refused(
    mutate, message
):
    schedule = copy.deepcopy(_schedule())
    mutate(schedule)
    with pytest.raises(ValidationError, match=message):
        _inline_grid(schedule)


def test_final_depletion_must_match_an_action_in_the_final_hour():
    """A schedule whose last action is in its final hour pins final depletion exactly."""
    schedule = copy.deepcopy(_schedule())
    last = schedule["actions"][-1]
    schedule["horizon_hours"] = 23
    schedule["final_depletion_mm"] = last["depletion_after_mm"]
    grid = _inline_grid(schedule)  # consistent: accepted (and still labelled)
    _assert_reported_as_caller_supplied(grid, schedule["schedule_digest"])


def test_a_stored_record_is_not_labelled_caller_supplied():
    """Stored custody: the platform's own persisted record; the inline label does not apply."""
    schedule = _schedule()
    period = _mpc_period(schedule)
    del period["result"]
    request = FeasibilityRequest(
        area_ha=1,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_scenario(_derived_grid(period)),
    )
    request.lifecycle_scenario.attach_stored_schedules({schedule["schedule_digest"]: schedule})
    grid = request.lifecycle_scenario.evaluate()["options"][0]
    record = grid["quantity_provenance"]["derivation"]
    assert record["periods"][0]["source_content_verified"] is True
    assert record["caller_supplied_unverified_fields"] == {}
    assert "inline_horizon_and_final_depletion_not_covered_by_digest" not in record["limitations"]
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(
        _net_window(schedule)[0] * 2160 / 24
    )


def test_another_tenants_schedule_is_refused_for_the_caller():
    request = FeasibilityRequest(
        area_ha=1,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_scenario(_derived_grid(_mpc_period(_schedule()))),
    )
    scenario = request.lifecycle_scenario
    scenario.require_caller_tenant("tenant-1")  # the schedule's own tenant
    with pytest.raises(ValueError, match="belongs to another tenant"):
        scenario.require_caller_tenant("someone-else")


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda p: p.update(source_digest="0" * 64), "schedule_digest"),
        (lambda p: p["result"]["actions"][0].update(irrigation_volume_m3=1e6), "scheduled_volume"),
        (
            lambda p: p["result"]["actions"][0].update(expected_energy_kwh=1e6),
            "j2_total_energy_kwh",
        ),
        (lambda p: p["result"].update(schema_version="other.v0"), "schedule"),
        (lambda p: p.update(represented_hours_per_year=12), "cover at least"),
        (lambda p: p["result"]["actions"].append("not-an-action"), r"actions\[\]"),
        (lambda p: p["result"].update(objectives=[]), "objectives"),
        (lambda p: p["result"].update(limitations="text"), "limitations"),
        # Not an object: it must not be read as "the volumes are net".
        (lambda p: p["result"].update(application="net"), "application: must be an object"),
        (lambda p: p["result"].update(application=[]), "application: must be an object"),
        # Unhashable subjects were a TypeError (HTTP 500), not a validation error.
        (lambda p: p["result"].update(field_id={"x": 1}), "field_id: text or null"),
        (lambda p: p["result"].update(tenant_id=["t"]), "tenant_id: text or null"),
    ],
)
def test_mismatched_or_inconsistent_sources_are_refused(mutate, message):
    period = _mpc_period(copy.deepcopy(_schedule()))
    mutate(period)
    with pytest.raises(ValidationError, match=message):
        _evaluate(_scenario(_derived_grid(period)))


def test_stored_reference_must_be_resolved_before_costing():
    schedule = _schedule()
    period = _mpc_period(schedule)
    del period["result"]
    request = FeasibilityRequest(
        area_ha=1,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_scenario(_derived_grid(period)),
    )
    scenario = request.lifecycle_scenario
    assert scenario.stored_schedule_digests() == [schedule["schedule_digest"]]
    with pytest.raises(ValueError, match="not resolved"):
        scenario.evaluate()
    with pytest.raises(ValueError, match="no stored schedule"):
        scenario.attach_stored_schedules({})
    scenario.attach_stored_schedules({schedule["schedule_digest"]: schedule})
    grid = scenario.evaluate()["options"][0]
    record = grid["quantity_provenance"]["derivation"]
    assert record["periods"][0]["source_custody"] == "stored_tenant_record"
    assert record["periods"][0]["source_digest_verified"] is True
    assert "inline_result_not_platform_verified" not in record["limitations"]
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(
        _net_window(schedule)[0] * 2160 / 24
    )


def test_a_stored_record_with_an_unhashable_subject_is_a_value_error():
    """The route maps ValueError from attach_stored_schedules to 422; TypeError was a 500."""
    schedule = copy.deepcopy(_schedule())
    period = _mpc_period(schedule)
    del period["result"]
    request = FeasibilityRequest(
        area_ha=1,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_scenario(_derived_grid(period)),
    )
    schedule["field_id"] = ["x"]
    with pytest.raises(ValueError, match="field_id: text or null"):
        request.lifecycle_scenario.attach_stored_schedules({schedule["schedule_digest"]: schedule})


def test_blocked_schedule_has_no_quantities():
    blocked = _schedule(commissioning_gate=gate(executable=False))
    assert blocked["status"] == "blocked"
    with pytest.raises(ValidationError, match="blocked schedule"):
        _evaluate(_scenario(_derived_grid(_mpc_period(blocked))))


@pytest.mark.parametrize("start_mm", [31.0, 90.0])
def test_starting_depletion_does_not_change_the_annual_quantity(start_mm):
    """Same weather and capability, different start state → the same annual quantity.

    The refill controller schedules 1 mm from 31 mm depletion and 4.32 mm from 70 or 90 mm;
    scaling the scheduled volume alone would make the cost depend on the start state.
    """
    reference = _schedule(canonical_water_state=water(dr=70.0))
    other = _schedule(canonical_water_state=water(dr=start_mm))
    assert other["schedule_digest"] != reference["schedule_digest"]
    annual = [
        _evaluate(_scenario(_derived_grid(_mpc_period(s))))["options"][0]["assumptions"]
        for s in (reference, other)
    ]
    assert annual[1]["annual_delivered_m3"] == pytest.approx(annual[0]["annual_delivered_m3"])
    assert annual[1]["annual_energy_kwh"] == pytest.approx(annual[0]["annual_energy_kwh"])
    assert annual[0]["annual_delivered_m3"] == pytest.approx(4.8 * 500 * 2160 / 24)


def test_a_window_that_irrigates_nothing_while_depleting_is_refused():
    """From 30 mm the solver holds while the root zone depletes 4.8 mm: no ratio to convert."""
    hold = _schedule(canonical_water_state=water(dr=30.0))
    assert hold["decision"] == "hold" and hold["scheduled_volume_m3"] == 0
    assert hold["final_depletion_mm"] > hold["initial_depletion_mm"]
    with pytest.raises(ValidationError, match="window_soil_storage_change_not_annualisable"):
        _evaluate(_scenario(_derived_grid(_mpc_period(hold))))


def test_hold_schedule_cannot_size_a_supply_option():
    rows = forecast()
    for row in rows:
        row["etc_mm"] = 0.0  # no demand and a full root zone: the solver holds
    hold = _schedule(canonical_water_state=water(dr=0.0), hourly_forecast=rows)
    assert hold["decision"] == "hold" and hold["scheduled_volume_m3"] == 0
    with pytest.raises(ValidationError, match="must be positive"):
        _evaluate(_scenario(_derived_grid(_mpc_period(hold))))


def test_double_counting_and_overfull_year_are_refused():
    schedule = _schedule()
    with pytest.raises(ValidationError, match="only one period"):
        _evaluate(_scenario(_derived_grid(_mpc_period(schedule), _mpc_period(schedule))))
    other = _schedule(canonical_water_state=water(dr=62.0))
    with pytest.raises(ValidationError, match="more than a 8760 h year"):
        _evaluate(_scenario(_derived_grid(_mpc_period(schedule, 6000), _mpc_period(other, 3000))))


def test_mpc_periods_from_two_fields_are_refused():
    schedule = _schedule()
    elsewhere = _schedule(field_id="field-2")
    with pytest.raises(ValidationError, match="one field"):
        _evaluate(_scenario(_derived_grid(_mpc_period(schedule), _mpc_period(elsewhere))))


def _two_mpc_alternatives(first: dict, second: dict, baseline: str = "grid") -> dict:
    scenario = _scenario(_derived_grid(first))
    scenario["options"][1] = _option("diesel", 200, 3, derived_from=_derivation(second))
    scenario["baseline"] = baseline
    return scenario


@pytest.mark.parametrize("baseline", ["grid", "solar"])
def test_lifecycle_rejects_different_50ha_pivots_even_at_equal_volume(baseline):
    """Two distinct synthetic pivots are not interchangeable power alternatives."""
    north = _schedule(field_id="north")
    south = _schedule(field_id="south")
    assert _net_window(north)[0] == pytest.approx(_net_window(south)[0])
    scenario = _two_mpc_alternatives(_mpc_period(north), _mpc_period(south), baseline)
    with pytest.raises(ValidationError, match="one tenant and one field across lifecycle options"):
        _evaluate(scenario)


def test_lifecycle_rejects_mpc_alternatives_from_different_tenants():
    first = _schedule()
    other = _schedule(tenant_id="tenant-2")
    scenario = _two_mpc_alternatives(_mpc_period(first), _mpc_period(other))
    with pytest.raises(ValidationError, match="one tenant and one field across lifecycle options"):
        _evaluate(scenario)


@pytest.mark.parametrize("inline_first", [False, True])
def test_lifecycle_rechecks_common_field_after_stored_schedule_resolution(inline_first):
    north = _schedule(field_id="north")
    south = _schedule(field_id="south")
    first = _mpc_period(north)
    second = _mpc_period(south)
    if not inline_first:
        first.pop("result")
    second.pop("result")
    scenario = FeasibilityRequest(
        area_ha=50,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_two_mpc_alternatives(first, second),
    ).lifecycle_scenario
    with pytest.raises(ValueError, match="one tenant and one field across lifecycle options"):
        scenario.attach_stored_schedules(
            {north["schedule_digest"]: north, south["schedule_digest"]: south}
        )


@pytest.mark.parametrize("inline_first", [False, True])
def test_lifecycle_allows_same_field_alternatives_from_different_seasons(inline_first):
    winter = _schedule(season_id="winter")
    summer = _schedule(season_id="summer")
    first = _mpc_period(winter)
    second = _mpc_period(summer)
    if not inline_first:
        first.pop("result")
    second.pop("result")
    scenario = FeasibilityRequest(
        area_ha=50,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_two_mpc_alternatives(first, second),
    ).lifecycle_scenario
    scenario.attach_stored_schedules(
        {winter["schedule_digest"]: winter, summer["schedule_digest"]: summer}
    )
    scenario.require_caller_tenant("tenant-1")
    grid, diesel, _ = scenario.evaluate()["options"]
    assert grid["comparable_water_service"] and diesel["comparable_water_service"]
    assert diesel["incremental_roi_pct"] is not None


# ─── conflict refusal and backwards compatibility ───────────────────────────


@pytest.mark.parametrize("manual", ["annual_delivered_m3", "annual_energy_kwh"])
def test_manual_value_and_derivation_together_are_refused(manual):
    grid = _derived_grid(_mpc_period(_schedule()))
    grid[manual] = 123.0
    with pytest.raises(ValidationError, match="conflicts with derived_from"):
        _evaluate(_scenario(grid))


def test_neither_manual_nor_derived_quantities_is_refused():
    with pytest.raises(ValidationError, match="required unless derived_from"):
        _evaluate(_scenario(_option("grid", 100, 2, annual_delivered_m3=1000)))


def test_manual_inputs_are_recorded_as_manual():
    report = _evaluate(_scenario())
    for row in report["options"]:
        provenance = row["quantity_provenance"]
        assert provenance["annual_delivered_m3"] == {"basis": "manual", "value": 1000}
        assert provenance["annual_energy_kwh"] == {"basis": "manual", "value": 100}
        assert provenance["derivation"] is None
        assert [line["basis"] for line in row["boq_lines"]] == ["quoted"]


def test_legacy_manual_scenario_is_unchanged():
    """Regression guard (passes before and after): legacy payloads cost exactly as before."""
    grid, diesel, solar = _evaluate(_scenario())["options"]
    assert (grid["discounted_cost"], diesel["discounted_cost"], solar["discounted_cost"]) == (
        520,
        820,
        420,
    )
    assert solar["incremental_roi_pct"] == pytest.approx(100 / 300 * 100)
    assert solar["energy_scope_comparison"] == "manual_scope_unverified"
    assert set(grid["assumptions"]) == {
        "source",
        "source_ref",
        "boq",
        "annual_maintenance",
        "annual_delivered_m3",
        "annual_energy_kwh",
        "energy_price_per_kwh",
    }


def test_derived_and_manual_options_compare_on_the_same_water_service():
    schedule = _schedule()
    derived = _mpc_period(schedule, hours=2160)
    scenario = _scenario(_derived_grid(derived))
    for option in scenario["options"][1:]:
        option.pop("annual_delivered_m3")
        option.pop("annual_energy_kwh")
        option["derived_from"] = _derivation(copy.deepcopy(derived))
    report = _evaluate(scenario)
    assert all(row["comparable_water_service"] for row in report["options"])
    assert report["options"][2]["incremental_roi_pct"] is not None
    assert report["options"][2]["energy_scope_comparison"] == "same_declared_scope"


def _manual_and_derived(derived_grid: dict, manual_m3: float) -> dict:
    """Grid derived from a schedule; diesel and solar typed with ``manual_m3``."""
    scenario = _scenario(derived_grid)
    for option in scenario["options"][1:]:
        option["annual_delivered_m3"] = manual_m3
    return scenario


def test_a_derived_volume_with_float_noise_compares_with_the_equal_manual_volume():
    """4.8 mm × 500 m³/mm × 2160/24 h = 216000 m³, derived as 216000.00000000015."""
    schedule = _schedule(canonical_water_state=water(dr=70.0))
    report = _evaluate(_manual_and_derived(_derived_grid(_mpc_period(schedule)), 216000))
    grid, diesel, solar = report["options"]
    assert grid["assumptions"]["annual_delivered_m3"] != 216000  # the noise is real
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(216000, abs=1e-6)
    assert all(row["comparable_water_service"] for row in report["options"])
    assert solar["incremental_roi_pct"] is not None
    assert report["water_service_comparison"]["rel_tol"] == 1e-6


def test_equal_demand_from_different_starting_depletion_is_comparable():
    """dr 70 → 216000.00000000015 m³, dr 31 → 215999.99999999988 m³: one water service."""
    scenario = _scenario(
        _derived_grid(_mpc_period(_schedule(canonical_water_state=water(dr=70.0))))
    )
    other = _schedule(canonical_water_state=water(dr=31.0))
    for option in scenario["options"][1:]:
        option.pop("annual_delivered_m3")
        option.pop("annual_energy_kwh")
        option["derived_from"] = _derivation(_mpc_period(copy.deepcopy(other)))
    report = _evaluate(scenario)
    volumes = [row["assumptions"]["annual_delivered_m3"] for row in report["options"]]
    assert volumes[0] != volumes[1]
    assert all(row["comparable_water_service"] for row in report["options"])
    assert report["options"][2]["incremental_roi_pct"] is not None


@pytest.mark.parametrize("manual_m3", [216001.0, 216000 * (1 + 2e-6), 215999.0])
def test_a_volume_beyond_the_stated_tolerance_stays_incomparable(manual_m3):
    """One part per million is the resolution; 1 m³ (4.6 ppm) or 2 ppm is another service."""
    schedule = _schedule(canonical_water_state=water(dr=70.0))
    report = _evaluate(_manual_and_derived(_derived_grid(_mpc_period(schedule)), manual_m3))
    grid, diesel, solar = report["options"]
    assert grid["comparable_water_service"] is True  # the baseline compares with itself
    assert diesel["comparable_water_service"] is False
    assert solar["comparable_water_service"] is False
    assert solar["incremental_roi_pct"] is None


# ─── bill-of-quantities hook ────────────────────────────────────────────────


def _cut_fill_items() -> list[dict]:
    return [
        {
            "item_code": "EW-CUT",
            "unit": "m3",
            "quantity": 1200.0,
            "source_digest": EARTHWORKS_DIGEST,
            "source_ref": "levelling design v1",
        },
        {
            "item_code": "EW-FILL",
            "unit": "m3",
            "quantity": 800.0,
            "source_digest": EARTHWORKS_DIGEST,
        },
    ]


def _rates() -> list[dict]:
    return [
        {
            "item_code": "EW-CUT",
            "unit": "m3",
            "unit_price": 2.0,
            "service_life_years": 50,
            "source_ref": "contractor rate card 2026",
        },
        {
            "item_code": "EW-FILL",
            "unit": "m3",
            "unit_price": 1.5,
            "service_life_years": 50,
            "source_ref": "contractor rate card 2026",
        },
    ]


def test_quantity_items_are_priced_into_capex_with_their_digests():
    plain = _evaluate(_scenario())["options"][0]
    grid = _evaluate(_scenario(quantity_items=_cut_fill_items(), unit_rates=_rates()))["options"][0]
    assert grid["capex"] == pytest.approx(plain["capex"] + 1200 * 2 + 800 * 1.5)
    assert grid["discounted_cost"] == pytest.approx(plain["discounted_cost"] + 3600)
    priced = [line for line in grid["boq_lines"] if line["basis"] == "quantity_item"]
    assert [(line["item_code"], line["amount"]) for line in priced] == [
        ("EW-CUT", 2400.0),
        ("EW-FILL", 1200.0),
    ]
    assert {line["quantity_source_digest"] for line in priced} == {EARTHWORKS_DIGEST}
    assert priced[0]["rate_source_ref"] == "contractor rate card 2026"
    assert grid["assumptions"]["quantity_items"][0]["source_digest"] == EARTHWORKS_DIGEST


def test_quantity_items_alone_form_the_boq_and_renew_at_service_life():
    rates = _rates()
    for rate in rates:
        rate["service_life_years"] = 1
    grid = _option("grid", 100, 2, annual_delivered_m3=1000, annual_energy_kwh=100)
    grid.update(boq=[], quantity_items=_cut_fill_items(), unit_rates=rates)
    row = _evaluate(_scenario(grid))["options"][0]
    assert row["capex"] == pytest.approx(3600)
    assert row["replacement_total"] == pytest.approx(3600)  # renewed once in a 2-year horizon


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda items, rates: rates.pop(), "no unit rate for EW-FILL"),
        (lambda items, rates: rates[0].update(unit="m2"), "no unit conversion"),
        (lambda items, rates: items.pop(), "price no quantity item"),
        (lambda items, rates: rates.append(dict(rates[0])), "duplicate rate"),
        (lambda items, rates: items.append(dict(items[0])), "repeated for one source digest"),
        (lambda items, rates: items[0].update(source_digest="not-a-digest"), "source_digest"),
    ],
)
def test_quantity_item_contract_fails_closed(mutate, message):
    items, rates = _cut_fill_items(), _rates()
    mutate(items, rates)
    with pytest.raises(ValidationError, match=message):
        _evaluate(_scenario(quantity_items=items, unit_rates=rates))


def test_shared_quantity_items_are_priced_once_into_every_option():
    """Earthworks cut/fill does not depend on the energy option: one list, three options."""
    scenario = _scenario()
    scenario.update(shared_quantity_items=_cut_fill_items(), shared_unit_rates=_rates())
    plain = _evaluate(_scenario())
    report = _evaluate(scenario)
    for before, after in zip(plain["options"], report["options"], strict=True):
        assert after["capex"] == pytest.approx(before["capex"] + 3600)
        shared = [line for line in after["boq_lines"] if line.get("scope") == "scenario"]
        assert [line["quantity_source_digest"] for line in shared] == [EARTHWORKS_DIGEST] * 2
        assert after["traceability_digest"] != before["traceability_digest"]
    # A cost common to every option cancels out of the incremental comparison.
    assert report["options"][2]["incremental_roi_pct"] == pytest.approx(
        plain["options"][2]["incremental_roi_pct"]
    )
    assert [line["item_code"] for line in report["shared_boq_lines"]] == ["EW-CUT", "EW-FILL"]


def test_a_quantity_both_shared_and_per_option_is_refused():
    scenario = _scenario(quantity_items=_cut_fill_items()[:1], unit_rates=_rates()[:1])
    scenario.update(shared_quantity_items=_cut_fill_items(), shared_unit_rates=_rates())
    with pytest.raises(ValidationError, match="priced once"):
        _evaluate(scenario)


def test_an_option_without_any_capital_line_is_refused():
    grid = _option("grid", 100, 2, annual_delivered_m3=1000, annual_energy_kwh=100)
    grid["boq"] = []
    with pytest.raises(ValidationError, match="at least one capital line"):
        _evaluate(_scenario(grid))


def test_the_stored_schedule_reader_has_no_tenant_only_mode():
    """The route's reader always applies the caller-visible field predicate (review on #1684).

    A tenant-only switch on the production reader would let one call site re-open the farm-scope
    gap; the tenant-only predicate stays a SQL constant that only certification tests read. The
    live behaviour is measured by tests_v9/test_feasibility_stored_schedule_live_pg.py.
    """
    import inspect

    import api.main  # noqa: F401 — main first: it registers the routers it imports last
    from api.routers import economics

    reader = economics.load_stored_mpc_schedules
    assert set(inspect.signature(reader).parameters) == {"conn", "tenant_id", "digests"}
    body = inspect.getsource(reader)
    assert "_VISIBLE_MPC_SCHEDULES_SQL" in body and "_STORED_MPC_SCHEDULES_SQL" not in body
    visible = economics._VISIBLE_MPC_SCHEDULES_SQL
    assert visible.startswith(economics._STORED_MPC_SCHEDULES_SQL) and "FROM fields f" in visible
    # One scope per request (the review's N+1): the route opens exactly one tenant connection
    # and no longer asks irrigation_mpc's per-field helper, which opened one scope per field.
    # Pinned statically so the live certification needs no patched tenant_connection.
    attach = inspect.getsource(economics._attach_stored_schedules)
    assert attach.count("tenant_connection(") == 1
    module = inspect.getsource(economics)
    assert "_field_belongs_to_tenant" not in module, (
        "per-field visibility helper opens one tenant connection per field (the N+1 #1684 removed)"
    )
    assert "routers.irrigation_mpc import" not in module, (
        "economics must not borrow a private router helper; the field predicate lives in its SQL"
    )


def test_rtk_design_quantities_feed_existing_shared_lifecycle_costs():
    """Use real survey, gridding, earthworks and costing, not a hand-written BoQ."""
    from api.earthworks import compute_earthworks_from_rtk

    boundary, plane = _rtk_earthworks_design()
    plane = replace(plane, reference_elevation_m=1500.01, main_slope_pct=0.0, cross_slope_pct=0.0)
    result = compute_earthworks_from_rtk(
        _lattice_result(), boundary, plane, cell_size_m=1.0, search_radius_m=1.0
    )
    assert result["status"] == "complete"
    # Independent analytic control: 100 one-square-metre cells on the known plane.
    depths = [0.004 * (c + 0.5) - 0.002 * (r + 0.5) - 0.01 for r in range(10) for c in range(10)]
    cut = round(sum(max(d, 0.0) for d in depths), 3)
    fill = round(sum(max(-d, 0.0) for d in depths), 3)
    assert cut > 0 and fill > 0
    items = result["costing_quantity_items"]
    assert {item["item_code"]: item["quantity"] for item in items} == pytest.approx(
        {"EW-CUT": cut, "EW-FILL": fill}
    )
    assert {item["source_digest"] for item in items} == {result["source_digest"]}
    assert all("not verified" in item["source_ref"] for item in items)
    # The richer evidence output is intentionally not a strict QuantityItem.
    with pytest.raises(ValidationError):
        _evaluate(
            dict(
                _scenario(), shared_quantity_items=result["quantities"], shared_unit_rates=_rates()
            )
        )
    report = _evaluate(dict(_scenario(), shared_quantity_items=items, shared_unit_rates=_rates()))
    plain = _evaluate(_scenario())
    for before, after in zip(plain["options"], report["options"], strict=True):
        assert after["capex"] == pytest.approx(before["capex"] + cut * 2 + fill * 1.5)
        priced = [line for line in after["boq_lines"] if line.get("scope") == "scenario"]
        assert {line["quantity_source_digest"] for line in priced} == {result["source_digest"]}

    partial = compute_earthworks_from_rtk(
        _lattice_result(n=4), boundary, plane, cell_size_m=1.0, search_radius_m=1.0
    )
    assert partial["status"] == "partial_coverage"
    assert "costing_quantity_items" not in partial


def test_farm180_rtk_network_lifecycle():
    """Synthetic design and two 50-ha pivots across two seasons, not field evidence."""
    from api.earthworks import (
        FieldBoundary,
        TargetPlane,
        compute_earthworks_from_rtk,
    )

    ox, oy = 500000.0, 1700000.0
    crs = "EPSG:32638"
    cell = 100.0
    farm = FieldBoundary([(ox, oy), (ox + 1800, oy), (ox + 1800, oy + 1000), (ox, oy + 1000)], crs)
    assert farm.area_m2 == pytest.approx(1800000)
    survey = _import(
        _csv(
            [
                _row(
                    pid=f"S{c}_{r}",
                    x=ox + (c + 0.5) * cell,
                    y=oy + (r + 0.5) * cell,
                    z=1500 + 0.001 * (c + 0.5) * cell,
                )
                for r in range(10)
                for c in range(18)
            ]
        )
    )
    assert survey.ok and survey.summary.accepted_count == 180

    # Equal-area polygon approximation; hydraulic radius is calculated independently.
    vertices = 32
    radius = math.sqrt(1000000 / (vertices * math.sin(2 * math.pi / vertices)))
    reports = {}
    areas = []
    digests = set()
    for field, x in (("north", ox + 450), ("south", ox + 1350)):
        y = oy + 500
        boundary = FieldBoundary(
            [
                (
                    x + radius * math.cos(2 * math.pi * i / vertices),
                    y + radius * math.sin(2 * math.pi * i / vertices),
                )
                for i in range(vertices)
            ],
            crs,
        )
        assert all(ox < px < ox + 1800 and oy < py < oy + 1000 for px, py in boundary.outer)
        areas.append(boundary.area_m2)
        plane = TargetPlane(
            reference_x=x,
            reference_y=y,
            reference_elevation_m=1500 + 0.001 * (x - ox),
            main_slope_pct=0.0,
            cross_slope_pct=0.0,
            main_axis_azimuth_deg=0.0,
            crs=crs,
            vertical_datum="EGM2008",
        )
        design = compute_earthworks_from_rtk(
            survey, boundary, plane, cell_size_m=cell, search_radius_m=1.0
        )
        assert design["status"] == "complete"
        assert design["surface_accuracy_m"] is None
        assert design["rtk_grid_provenance"]["points_digest"] == survey.digest
        items = design["costing_quantity_items"]
        assert {item["item_code"] for item in items} == {"EW-CUT", "EW-FILL"}
        digests.add(design["source_digest"])
        for season in ("winter", "summer"):
            network = run(request_for(field, season))
            assert network.selected_pivots[0]["area_ha"] == pytest.approx(50)
            payload = network.model_dump(mode="json")
            plan = payload["reservoir_balance"]["hourly_scenario"]
            period = {
                "source_kind": "reservoir_booster_hourly_plan",
                "source_digest": payload["content_digest"],
                "source_ref": f"synthetic {field} {season} booster window",
                "represented_hours_per_year": 2,
                "result": payload,
            }
            scenario = _scenario(_derived_grid(period))
            for option in scenario["options"][1:]:
                option.pop("annual_delivered_m3")
                option.pop("annual_energy_kwh")
                option["derived_from"] = _derivation(copy.deepcopy(period))
            rates = _rates()
            for rate in rates:
                rate["source_ref"] = "synthetic unit rate, not market evidence"
            scenario.update(shared_quantity_items=items, shared_unit_rates=rates)
            request = FeasibilityRequest(
                area_ha=50, yield_t_per_ha=1, price_per_t=1, lifecycle_scenario=scenario
            )
            report = request.lifecycle_scenario.evaluate()
            delivered = sum(hour["delivered_m3"] for hour in plan["hours"])
            energy = sum(hour["energy_used_kwh"] for hour in plan["hours"])
            assert delivered == pytest.approx(200)
            assert plan["unmet_m3"] == pytest.approx(200)
            for option in report["options"]:
                assert option["assumptions"]["annual_delivered_m3"] == pytest.approx(delivered)
                assert option["assumptions"]["annual_energy_kwh"] == pytest.approx(energy)
                provenance = option["quantity_provenance"]["derivation"]
                assert "booster_energy_only_excludes_well_pumping" in provenance["limitations"]
                assert "source_plan_unmet_demand" in provenance["limitations"]
                assert provenance["unrepresented_hours_per_year"] == 8758
                shared = [line for line in option["boq_lines"] if line.get("scope") == "scenario"]
                assert len(shared) == 2
                assert {line["quantity_source_digest"] for line in shared} == {
                    design["source_digest"]
                }
            reports[field, season] = report["options"][0]["traceability_digest"]

    assert sum(areas) == pytest.approx(1000000)
    assert farm.area_m2 - sum(areas) == pytest.approx(800000)
    assert len(digests) == 2
    assert len(set(reports.values())) == 4


def test_lifecycle_explicit_field_binding_checks_inline_mpc_subject():
    schedule = _schedule()
    scenario = _scenario(_derived_grid(_mpc_period(schedule)))
    scenario["expected_mpc_field_id"] = schedule["field_id"]
    result = _evaluate(scenario)
    assert (
        result["options"][0]["quantity_provenance"]["derivation"]["periods"][0]["subject"][
            "field_id"
        ]
        == schedule["field_id"]
    )
    scenario["expected_mpc_field_id"] = "different-pivot"
    with pytest.raises(ValidationError, match="MPC periods do not belong to expected_mpc_field_id"):
        _evaluate(scenario)


def test_lifecycle_explicit_mpc_field_binding_cannot_be_satisfied_by_manual_quantities():
    scenario = _scenario()
    scenario["expected_mpc_field_id"] = "field-1"
    with pytest.raises(ValidationError, match="expected_mpc_field_id requires an MPC period"):
        _evaluate(scenario)


@pytest.mark.parametrize("booster_baseline", [False, True])
def test_equal_water_does_not_make_mpc_and_booster_energy_comparable(booster_baseline):
    schedule = _schedule(field_id="north")
    network = _network_result()
    mpc = _mpc_period(schedule, hours=24)
    booster = {
        "source_kind": "reservoir_booster_hourly_plan",
        "source_digest": network["content_digest"],
        "source_ref": "synthetic booster-only window",
        "represented_hours_per_year": 24,
        "result": network,
    }
    first, second = (booster, mpc) if booster_baseline else (mpc, booster)
    scenario = _scenario(_derived_grid(first))
    scenario["options"][2] = _option("solar", 400, 0, derived_from=_derivation(second))
    grid, _, solar = _evaluate(scenario)["options"]
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(
        solar["assumptions"]["annual_delivered_m3"]
    )
    assert solar["comparable_water_service"] is True
    assert solar["energy_scope_comparison"] == "different_or_mixed_scope"
    assert solar["incremental_roi_pct"] is None
    assert solar["discounted_cost"] > 0


def test_mixed_energy_boundary_cannot_be_compared_as_one_scope():
    schedule = _schedule(field_id="north")
    network = _network_result()
    booster = {
        "source_kind": "reservoir_booster_hourly_plan",
        "source_digest": network["content_digest"],
        "source_ref": "synthetic booster-only window",
        "represented_hours_per_year": 24,
        "result": network,
    }
    scenario = _scenario(_derived_grid(_mpc_period(schedule, hours=48)))
    scenario["options"][2] = _option(
        "solar", 400, 0, derived_from=_derivation(_mpc_period(schedule, hours=24), booster)
    )
    grid, _, solar = _evaluate(scenario)["options"]
    assert grid["assumptions"]["annual_delivered_m3"] == pytest.approx(
        solar["assumptions"]["annual_delivered_m3"]
    )
    assert solar["comparable_water_service"] is True
    assert solar["energy_scope_comparison"] == "different_or_mixed_scope"
    assert solar["incremental_roi_pct"] is None


def _booster_period(field: str, season: str) -> dict:
    network = run(request_for(field, season)).model_dump(mode="json")
    return {
        "source_kind": "reservoir_booster_hourly_plan",
        "source_digest": network["content_digest"],
        "source_ref": f"synthetic:{field}:{season}",
        "represented_hours_per_year": 24,
        "result": network,
    }


def test_booster_periods_refuse_mixing_two_50ha_pivots_in_one_option():
    north = _booster_period("north", "winter")
    south = _booster_period("south", "summer")
    with pytest.raises(ValidationError, match="one declared field"):
        _evaluate(_scenario(_derived_grid(north, south)))


def test_booster_lifecycle_refuses_different_pivots_with_equal_delivery():
    north = _booster_period("north", "winter")
    south = _booster_period("south", "winter")
    assert (
        north["result"]["reservoir_balance"]["hourly_scenario"]["hours"][1]["delivered_m3"]
        == south["result"]["reservoir_balance"]["hourly_scenario"]["hours"][1]["delivered_m3"]
    )
    scenario = _two_mpc_alternatives(north, south)
    with pytest.raises(ValidationError, match="one declared field across lifecycle options"):
        _evaluate(scenario)


def test_booster_and_mpc_cannot_mix_fields_even_before_energy_scope_comparison():
    booster = _booster_period("north", "winter")
    mpc = _mpc_period(_schedule(field_id="south"), hours=24)
    with pytest.raises(ValidationError, match="one declared field"):
        _evaluate(_scenario(_derived_grid(booster, mpc)))
    with pytest.raises(ValidationError, match="one declared field across lifecycle options"):
        _evaluate(_two_mpc_alternatives(booster, mpc))


def test_booster_subject_checked_again_when_stored_mpc_is_resolved():
    booster = _booster_period("north", "winter")
    mpc = _mpc_period(_schedule(field_id="south"), hours=24)
    schedule = mpc.pop("result")
    request = FeasibilityRequest(
        area_ha=50,
        yield_t_per_ha=1,
        price_per_t=1,
        lifecycle_scenario=_two_mpc_alternatives(booster, mpc),
    )
    with pytest.raises(ValueError, match="one declared field across lifecycle options"):
        request.lifecycle_scenario.attach_stored_schedules({schedule["schedule_digest"]: schedule})


def test_booster_same_pivot_two_seasons_retains_declared_identity_not_authority():
    periods = [_booster_period("north", season) for season in ("winter", "summer")]
    result = _evaluate(_scenario(_derived_grid(*periods)))["options"][0]
    derivation = result["quantity_provenance"]["derivation"]
    assert [row["subject"]["field_id"] for row in derivation["periods"]] == ["north", "north"]
    assert all(row["source_custody"] == "caller_supplied" for row in derivation["periods"])
    assert all(row["source_content_verified"] is None for row in derivation["periods"])
    assert "source_digest_not_recomputable" in derivation["limitations"]


def test_booster_conflicting_legacy_pivot_identity_refused():
    period = _booster_period("north", "winter")
    period["result"]["selected_pivots"][0]["field_id"] = "south"
    with pytest.raises(ValidationError, match="one declared field"):
        _evaluate(_scenario(_derived_grid(period)))


def test_booster_legacy_pivot_only_and_unbound_results_remain_diagnostic():
    period = _booster_period("north", "winter")
    del period["result"]["selected_machines"]
    record = _evaluate(_scenario(_derived_grid(period)))["options"][0]["quantity_provenance"][
        "derivation"
    ]
    assert record["periods"][0]["subject"]["field_id"] == "north"
    period["result"]["selected_pivots"] = []
    record = _evaluate(_scenario(_derived_grid(period)))["options"][0]["quantity_provenance"][
        "derivation"
    ]
    assert record["periods"][0]["subject"]["field_id"] is None
    assert "network_field_identity_unavailable" in record["limitations"]
