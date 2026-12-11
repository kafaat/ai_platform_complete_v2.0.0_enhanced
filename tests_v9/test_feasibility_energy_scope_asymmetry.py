"""Energy-scope comparison when only one side of a lifecycle comparison is mixed.

The lab receipt for carrier #1788 (1788-v1) found that removing either half of
``len(base_scopes) > 1 or len(scopes) > 1`` in ``LifecycleScenario.evaluate`` failed no
test: the existing cases mix scopes on the option only against a derived single-scope
baseline, where the third clause (``base_scopes != scopes``) already decides. These cases
put the mixed boundary on one side and manual quantities (no declared scope) on the other,
so each half of the condition is the only thing that keeps the row out of
``manual_scope_unverified`` and its ROI withheld.

It also pins that a blank ``expected_mpc_field_id`` is refused by the field's own pattern,
not only by a later subject comparison.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent))

pytestmark = pytest.mark.unit

from test_feasibility_quantities import (  # noqa: E402
    _derivation,
    _derived_grid,
    _evaluate,
    _mpc_period,
    _network_result,
    _option,
    _scenario,
    _schedule,
)


def _mixed_periods() -> tuple[dict, dict]:
    schedule = _schedule(field_id="north")
    network = _network_result()
    booster = {
        "source_kind": "reservoir_booster_hourly_plan",
        "source_digest": network["content_digest"],
        "source_ref": "synthetic booster-only window",
        "represented_hours_per_year": 24,
        "result": network,
    }
    return _mpc_period(schedule, hours=48), booster


def test_mixed_baseline_against_manual_option_is_not_one_scope():
    mpc, booster = _mixed_periods()
    probe = _evaluate(_scenario(_derived_grid(mpc, booster)))
    base_m3 = probe["options"][0]["assumptions"]["annual_delivered_m3"]
    base_kwh = probe["options"][0]["assumptions"]["annual_energy_kwh"]

    scenario = _scenario(_derived_grid(mpc, booster))
    scenario["options"][2] = _option(
        "solar", 400, 0, annual_delivered_m3=base_m3, annual_energy_kwh=base_kwh
    )
    grid, _, solar = _evaluate(scenario)["options"]

    assert (
        len({p["energy_scope"] for p in grid["quantity_provenance"]["derivation"]["periods"]}) == 2
    )
    assert solar["quantity_provenance"]["derivation"] is None
    assert solar["comparable_water_service"] is True
    assert solar["energy_scope_comparison"] == "different_or_mixed_scope"
    assert solar["incremental_roi_pct"] is None


def test_manual_baseline_against_mixed_option_is_not_one_scope():
    mpc, booster = _mixed_periods()
    probe = _evaluate(_scenario(_derived_grid(mpc, booster)))
    derived_m3 = probe["options"][0]["assumptions"]["annual_delivered_m3"]
    derived_kwh = probe["options"][0]["assumptions"]["annual_energy_kwh"]

    scenario = _scenario(
        _option("grid", 100, 2, annual_delivered_m3=derived_m3, annual_energy_kwh=derived_kwh)
    )
    scenario["options"][2] = _option("solar", 400, 0, derived_from=_derivation(mpc, booster))
    grid, _, solar = _evaluate(scenario)["options"]

    assert grid["quantity_provenance"]["derivation"] is None
    assert (
        len({p["energy_scope"] for p in solar["quantity_provenance"]["derivation"]["periods"]}) == 2
    )
    assert solar["comparable_water_service"] is True
    assert solar["energy_scope_comparison"] == "different_or_mixed_scope"
    assert solar["incremental_roi_pct"] is None


@pytest.mark.parametrize("blank", [" ", "\t", "   "])
def test_blank_expected_mpc_field_id_is_refused_by_its_pattern(blank):
    scenario = _scenario(_derived_grid(_mpc_period(_schedule())))
    scenario["expected_mpc_field_id"] = blank
    with pytest.raises(ValidationError) as excinfo:
        _evaluate(scenario)
    errors = excinfo.value.errors()
    assert any(
        e["type"] == "string_pattern_mismatch" and "expected_mpc_field_id" in e["loc"]
        for e in errors
    ), errors


def test_two_field_periods_in_one_option_are_refused_by_the_derivation_itself():
    """The single-subject check in ``derive_annual_quantities`` must refuse on its own.

    Lab receipt 1788-v2 (F03a): weakening that check (``len(subjects) > 2``) failed no test,
    because ``match="one field"`` is also satisfied by the later lifecycle-wide check. This
    case keeps both periods inside one option and refuses the lifecycle-wide wording.
    """
    schedule = _schedule()
    elsewhere = _schedule(field_id="field-2")
    with pytest.raises(ValidationError, match=r"one tenant and one field(?! across)") as caught:
        _evaluate(_scenario(_derived_grid(_mpc_period(schedule), _mpc_period(elsewhere))))
    assert "across lifecycle options" not in str(caught.value)
