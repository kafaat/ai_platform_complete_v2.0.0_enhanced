"""DOK-10..14: matched reports, no causal or catchment claims."""

from datetime import UTC, datetime

import pytest
from core.impact_measurement import ImpactStudy, evaluate_impact

pytestmark = pytest.mark.unit
START = datetime(2025, 1, 1, tzinfo=UTC)
CUTOFF = datetime(2025, 10, 31, tzinfo=UTC)


def _row(field, year, area, harvest, water, energy, sales, costs):
    key = f"{field}-{year}"
    return dict(
        tenant_id="t",
        field_id=field,
        season_id=key,
        period_id=f"autumn-{year}",
        crop_id="wheat",
        soil_class="loam",
        irrigation_method="pivot",
        observed_at=f"{year}-10-30T00:00:00Z",
        area_ha=area,
        evidence_id=f"record-{key}",
        yield_kg=harvest,
        metered_m3=water,
        meter_ref=f"meter-{key}",
        energy_kwh=energy,
        grid_pumping_kwh=energy,
        energy_ref=f"power-{key}",
        revenue=sales,
        total_cost=costs,
        currency="YER",
        grid_kg_co2e_per_kwh=0.25,
        factor_ref="grid-factor-v1",
    )


@pytest.fixture
def study():
    return {
        "baseline": _row("treated", 2024, 1, 4000, 1000, 500, 3000, 2500),
        "current": _row("treated", 2025, 2, 9600, 1600, 800, 7000, 5400),
        "control_baseline": _row("other", 2024, 2, 8000, 2000, 1000, 6000, 5000),
        "control": _row("other", 2025, 1, 4200, 900, 450, 3200, 2500),
    }


def _evaluate(data, **overrides):
    scope = dict(
        tenant_id="t",
        field_id="treated",
        season_id="treated-2025",
        intervention_at=START,
        as_of=CUTOFF,
    )
    return evaluate_impact(ImpactStudy.model_validate(data), **(scope | overrides))


def test_matched_comparison_normalises_area_and_removes_control_trend(study):
    result = _evaluate(study)
    assert result["current"] == {
        "yield_kg_ha": 4800,
        "withdrawal_m3_ha": 800,
        "pumping_kwh_ha": 400,
        "kg_per_m3": 6,
        "kg_per_kwh": 12,
        "kwh_per_m3": 0.5,
        "margin_per_ha": 800,
        "pumping_kg_co2e_ha": 100,
    }
    assert result["change"]["yield_kg_ha"] == 800
    assert result["control_change"]["yield_kg_ha"] == 200
    diff = result["difference_in_differences"]
    assert diff["yield_kg_ha"] == 600
    assert diff["withdrawal_m3_ha"] == -100
    assert diff["margin_per_ha"] == 100
    assert diff["pumping_kg_co2e_ha"] == -12.5
    assert result["currency"] == "YER"
    assert result["status"] == "complete"
    assert result["evidence_status"] == "reported"
    assert result["causal_claim"] is False
    assert result["savings_claim"]["status"] == "not_established"
    assert result["promotion_signal"] is False


def test_partial_is_local_and_no_invented_zero(study):
    study["control"].update(
        metered_m3=None, meter_ref=None, total_cost=None, grid_kg_co2e_per_kwh=None, factor_ref=None
    )
    result = _evaluate(study)
    assert result["status"] == "partial"
    assert result["change"]["withdrawal_m3_ha"] == -200
    for name in ("control", "control_change", "difference_in_differences"):
        for key in (
            "withdrawal_m3_ha",
            "kg_per_m3",
            "kwh_per_m3",
            "margin_per_ha",
            "pumping_kg_co2e_ha",
        ):
            assert result[name][key] is None
    assert result["difference_in_differences"]["yield_kg_ha"] == 600


def test_costs_without_an_income_give_no_margin(study):
    study["current"]["revenue"] = None
    result = _evaluate(study)
    assert result["current"]["margin_per_ha"] is None
    assert result["difference_in_differences"]["margin_per_ha"] is None


def test_zero_meter_is_real_but_not_a_denominator(study):
    study["current"].update(metered_m3=0, energy_kwh=0, grid_pumping_kwh=0, revenue=0)
    current = _evaluate(study)["current"]
    assert current["withdrawal_m3_ha"] == current["pumping_kg_co2e_ha"] == 0
    assert current["kg_per_m3"] is current["kg_per_kwh"] is current["kwh_per_m3"] is None
    assert current["margin_per_ha"] == -2700


@pytest.mark.parametrize(
    "role,changes",
    [
        ("baseline", {"field_id": "unrelated"}),
        ("baseline", {"season_id": "treated-2025"}),
        ("control", {"tenant_id": "other"}),
        ("control", {"period_id": "autumn-2027"}),
        ("control_baseline", {"field_id": "different"}),
        ("current", {"season_id": "incorrect"}),
        ("control", {"soil_class": "sand"}),
        ("control_baseline", {"crop_id": "maize"}),
        ("current", {"irrigation_method": "flood"}),
        ("current", {"observed_at": "2025-11-01T00:00:00+00:00"}),
        ("baseline", {"observed_at": "2025-01-01T03:00:00+03:00"}),
        ("control", {"observed_at": "2024-12-31T23:59:59Z"}),
        ("current", {"observed_at": "2025-07-01T14:00:00"}),
        ("control", {"currency": "USD"}),
        ("baseline", {"currency": None}),
        ("control", {"evidence_id": "record-treated-2025"}),
        ("control", {"meter_ref": "meter-treated-2024"}),
        ("baseline", {"energy_ref": "power-other-2025"}),
        ("current", {"meter_ref": None}),
        ("current", {"energy_ref": " "}),
        ("current", {"factor_ref": None}),
        ("control", {"grid_kg_co2e_per_kwh": 1}),
        ("control", {"area_ha": 0}),
        ("current", {"energy_kwh": -1}),
        ("current", {"metered_m3": True}),
        ("control", {"yield_kg": "5400"}),
        ("control", {"revenue": float("inf")}),
        ("current", {"total_cost": float("nan")}),
        ("baseline", {"metered_m3": 1e-310}),
        ("current", {"verified": True}),
    ],
)
def test_unbound_unknown_or_forged_inputs_are_not_comparisons(study, role, changes):
    study[role].update(changes)
    with pytest.raises(ValueError):
        _evaluate(study)


def test_control_must_be_an_independent_field(study):
    study["control"]["field_id"] = study["control_baseline"]["field_id"] = "treated"
    with pytest.raises(ValueError):
        _evaluate(study)


@pytest.mark.parametrize(
    "overrides",
    [
        {"tenant_id": "other"},
        {"field_id": "other"},
        {"season_id": "old"},
        {"as_of": CUTOFF.replace(tzinfo=None)},
        {"intervention_at": CUTOFF},
    ],
)
def test_authority_is_external_to_the_four_reports(study, overrides):
    with pytest.raises(ValueError):
        _evaluate(study, **overrides)


def test_unknown_soil_cannot_match_another_unknown(study):
    for row in study.values():
        row["soil_class"] = "Unknown"
    with pytest.raises(ValueError):
        _evaluate(study)


def test_empty_report_cannot_fix_the_baseline(study):
    study["baseline"].update(
        yield_kg=None,
        metered_m3=None,
        meter_ref=None,
        energy_kwh=None,
        energy_ref=None,
        grid_pumping_kwh=None,
        total_cost=None,
    )
    with pytest.raises(ValueError, match="observation_without_measures"):
        _evaluate(study)


def test_duplicate_fields_via_uuid_alias(study):
    field_id = "3a0031db-0ac8-4efb-9886-60589d3e2be8"
    study["baseline"]["field_id"] = study["current"]["field_id"] = field_id
    study["control"]["field_id"] = study["control_baseline"]["field_id"] = field_id.replace("-", "")
    with pytest.raises(ValueError):
        _evaluate(study, field_id=field_id)


def test_zero_yield_baseline_is_not_percentage_growth(study):
    for row in study.values():
        for key in ("currency", "revenue", "total_cost"):
            row.pop(key)
    study["baseline"]["yield_kg"] = 0
    result = _evaluate(study)
    assert result["yield_change_pct"] is result["currency"] is None
    assert result["control_yield_change_pct"] == 5
    assert result["difference_in_differences"]["yield_kg_ha"] == 4600


def test_grid_emissions_do_not_guess_all_pumping_is_grid(study):
    for row in study.values():
        row.pop("grid_pumping_kwh")
    result = _evaluate(study)
    assert result["current"]["pumping_kwh_ha"] == 400
    assert result["current"]["pumping_kg_co2e_ha"] is None
    assert result["status"] == "partial"


def test_mixed_source_emissions_use_only_reported_grid_share(study):
    study["current"]["grid_pumping_kwh"] = 200
    result = _evaluate(study)
    assert result["current"]["pumping_kwh_ha"] == 400
    assert result["current"]["pumping_kg_co2e_ha"] == 25
    assert result["current"]["kg_per_kwh"] == 12
    assert result["evidence_status"] == "reported"


@pytest.mark.parametrize("amount", [801, -1, True, float("nan")])
def test_grid_share_cannot_exceed_or_misrepresent_total(study, amount):
    study["current"]["grid_pumping_kwh"] = amount
    with pytest.raises(ValueError):
        _evaluate(study)


def test_grid_share_requires_reported_total(study):
    study["current"].update(energy_kwh=None, energy_ref=None)
    with pytest.raises(ValueError, match="grid_pumping_share_exceeds_or_lacks_total"):
        _evaluate(study)


@pytest.mark.parametrize("alias", ["upper", "compact", "braced"])
def test_conflicting_grid_factor_uuid_spellings_are_rejected(study, alias):
    ref = "4dd7ece1-923d-4ac0-aba3-b98e6ed34052"
    spelling = {"upper": ref.upper(), "compact": ref.replace("-", ""), "braced": "{" + ref + "}"}
    study["baseline"]["factor_ref"] = ref
    study["current"]["factor_ref"] = spelling[alias]
    expected = _evaluate(study)
    study["current"]["grid_kg_co2e_per_kwh"] = 0.5
    with pytest.raises(ValueError, match="inconsistent_emissions_factor"):
        _evaluate(study)
    study["current"]["factor_ref"] = "grid-factor-v2"
    assert _evaluate(study)["difference_in_differences"] != expected["difference_in_differences"]


def _cohort(journals, **overrides):
    from core.impact_measurement import summarize_cohort

    scope = dict(tenant_id="t", farm_id="f", group_id="g", role="owner")
    return summarize_cohort(journals, **(scope | overrides))


def _journal(index, arm):
    field, control = f"trial-{index}", f"control-{index}"
    season = f"{field}-2025"
    study = dict(
        baseline=_row(field, 2024, 1, 1000, 100, 100, 200, 50),
        current=_row(field, 2025, 1, 1300 if arm == "B" else 1600, 100, 100, 200, 50),
        control_baseline=_row(control, 2024, 1, 1000, 100, 100, 200, 50),
        control=_row(control, 2025, 1, 1100, 100, 100, 200, 50),
    )
    result = _evaluate(study, field_id=field, season_id=season)
    return dict(
        tenant_id="t",
        farm_id="f",
        field_id=field,
        season_id=season,
        impact_evidence_current=True,
        calendar=[(1, 100), (365, 465)],
        events=[
            dict(
                kind="register",
                farm_id="f",
                group_id="g",
                farmer_id=f"farmer-{index}",
                lead_farmer=index == 0,
                trial_arm=arm,
            ),
            dict(
                kind="baseline",
                baseline=study["baseline"],
                control_baseline=study["control_baseline"],
            ),
            dict(kind="recommendation"),
            dict(kind="response", decision="accepted"),
            dict(kind="verification", decision="observed"),
            dict(
                kind="impact",
                event_id=f"impact-{index}",
                current=study["current"],
                control=study["control"],
                result=result,
            ),
            dict(kind="review", verdict="reviewed", impact_event_id=f"impact-{index}"),
        ],
    )


@pytest.fixture
def cohort():
    return [_journal(i, arm) for i, arm in enumerate("BBBCCC")]


def test_cohort_reports_paired_contrasts_without_names_or_causal_claim(cohort):
    view = _cohort(cohort)
    assert "farmer-" not in str(view)
    assert view["network"] == {
        "farmer_count": 6,
        "lead_count": 1,
        "member_count": 5,
        "lead_fields": [{"field_id": "trial-0", "season_id": "trial-0-2025"}],
        "registered_fields": 6,
        "recommended_fields": 6,
        "accepted_fields": 6,
        "observed_fields": 6,
        "adoption_rate": 1,
    }
    result = view["comparison"]
    assert result["status"] == "descriptive"
    assert result["currency"] == "YER"
    assert result["matched_pairs"] == {"B": 3, "C": 3}
    assert result["metrics"]["yield_kg_ha"] == {
        "B_minus_A": 200,
        "C_minus_A": 500,
        "C_minus_B": 300,
    }
    assert result["causal_claim"] is result["promotion_signal"] is False


def test_cohort_legacy_journals_and_declined_recommendations(cohort):
    for journal in cohort:
        journal["events"][0].pop("trial_arm")
        del journal["events"][1:]
    assert _cohort(cohort)["network"]["adoption_rate"] is None
    cohort[1]["events"][0]["farmer_id"] = "farmer-0"
    for i in range(2):
        cohort[i]["events"].append(dict(kind="recommendation"))
    cohort[0]["events"].append(dict(kind="response", decision="rejected"))
    cohort[1]["events"].append(dict(kind="response", decision="accepted"))
    view = _cohort(cohort)
    assert view["network"]["member_count"] == 4
    assert view["network"]["accepted_fields"] == 1
    assert view["network"]["adoption_rate"] == 0
    assert view["comparison"]["matched_pairs"] == {"B": 0, "C": 0}


@pytest.mark.parametrize("scope", ["role", "tenant_id", "farm_id", "group_id"])
def test_cohort_refuses_scope_mismatch(cohort, scope):
    with pytest.raises(ValueError, match="cohort_scope_mismatch"):
        _cohort(cohort, **{scope: "other"})


def test_cohort_refuses_duplicate_membership_and_cross_tenant_reports(cohort):
    with pytest.raises(ValueError, match="duplicate_cohort_registration"):
        _cohort([*cohort, cohort[0]])
    registration = cohort[1]["events"][0]
    registration["trial_arm"] = "unknown"
    assert _cohort(cohort)["comparison"]["reason"] == "invalid_arm"
    registration["trial_arm"] = "B"
    cohort[1]["events"][-2]["control"]["tenant_id"] = "other"
    with pytest.raises(ValueError, match="cohort_scope_mismatch"):
        _cohort(cohort)


def test_cohort_requires_replication_and_suppresses_incomplete_metric(cohort):
    assert _cohort(cohort[:-1])["comparison"]["reason"] == "insufficient_replication"
    cohort[0]["events"][-2]["result"]["difference_in_differences"]["yield_kg_ha"] = None
    view = _cohort(cohort)["comparison"]
    assert view["status"] == "partial"
    assert view["metrics"]["yield_kg_ha"] is None
    assert view["metrics"]["withdrawal_m3_ha"]["B_minus_A"] == 0


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("stale", "current_reviewed_pairs_required"),
        ("disputed", "current_reviewed_pairs_required"),
        ("wrong_review", "current_reviewed_pairs_required"),
        ("farmer", "distinct_fields_and_farmers_required"),
        ("control", "distinct_fields_and_farmers_required"),
        ("period", "matched_periods_crop_soil_irrigation_required"),
        ("currency", "mixed_currencies"),
        ("meter", "reused_observation"),
        ("factor", "inconsistent_emissions_factor"),
    ],
)
def test_cohort_blocks_instead_of_skipping_incompatible_pair(cohort, change, reason):
    journal = cohort[-1]
    register, *_, impact, review = journal["events"]
    if change == "stale":
        journal["impact_evidence_current"] = False
    elif change == "disputed":
        review["verdict"] = "disputed"
    elif change == "wrong_review":
        review["impact_event_id"] = "impact-0"
    elif change == "farmer":
        register["farmer_id"] = "FARMER-0"
    elif change == "control":
        impact["control"]["field_id"] = "CONTROL-0"
    elif change == "period":
        impact["current"]["period_id"] = None
    elif change == "currency":
        impact["result"]["currency"] = "EUR"
    elif change == "meter":
        impact["current"]["meter_ref"] = "meter-trial-0-2025"
    elif change == "factor":
        impact["current"]["grid_kg_co2e_per_kwh"] = 0.42
    view = _cohort(cohort)["comparison"]
    assert view["status"] == "blocked"
    assert view["metrics"] == {}
    assert view["reason"] == reason


@pytest.mark.parametrize("index", [0, 1])
def test_same_period_label_cannot_override_disjoint_calendar(cohort, index):
    cohort[-1]["calendar"][index] = (500, 600)
    assert _cohort(cohort)["comparison"]["reason"] == "non_overlapping_seasons"
    del cohort[-1]["calendar"]
    assert _cohort(cohort)["comparison"]["reason"] == "season_calendar_required"


@pytest.fixture
def attested(cohort):
    for i, journal in enumerate(cohort):
        journal["exposure_current"] = True
        events = journal["events"]
        registration, baseline, recommendation, response, verification, impact, review = events
        registration["agronomist_id"] = "engineer"
        events.insert(
            2,
            dict(
                kind="sensor_coverage",
                tenant_id="t",
                field_id=journal["field_id"],
                season_id=journal["season_id"],
                covered=True,
                evidence_ref=f"sensor:{i}",
            ),
        )
        for rev, event in enumerate(events, start=1):
            event.update(actor="engineer", revision=rev)
        for event in recommendation, response, verification:
            event["task_id"] = f"task-{i}"
        response["actor"] = registration["farmer_id"]
        verification.update(executor=f"worker-{i}", reported_evidence=f"receipt-{i}")
        review.update(
            actor="reviewer", exposure_arm=registration["trial_arm"], exposure_ref=f"attest-{i}"
        )
    return cohort


def test_attested_sensitivity_of_paired_changes(attested):
    # Contrasts B = 100,200,300 and C = 300,500,700. Recompute dropping each pair.
    for journal, amount in zip(attested, [100, 200, 300, 300, 500, 700], strict=True):
        impact = journal["events"][-2]
        impact["result"]["difference_in_differences"]["yield_kg_ha"] = amount
    view = _cohort(attested)["comparison"]
    assert view["exposure_status"] == "attested"
    assert view["assignment"] == "declared"
    assert view["causal_claim"] is view["promotion_signal"] is False
    assert view["sensitivity"]["yield_kg_ha"] == {
        "B_sd": 100,
        "C_sd": 200,
        "C_minus_B_min": 200,
        "C_minus_B_max": 400,
    }
    assert "attest-" not in str(view)
    assert _cohort(attested[::-1])["comparison"] == view
    attested[-1]["events"][-2]["result"]["difference_in_differences"]["yield_kg_ha"] = None
    missing = _cohort(attested)["comparison"]
    assert missing["sensitivity"]["yield_kg_ha"] is None
    assert missing["sensitivity"]["withdrawal_m3_ha"]["B_sd"] == 0


@pytest.mark.parametrize(
    ("index", "patch"),
    [
        (-1, dict(exposure_arm="C")),
        (-1, dict(exposure_ref="ATTEST-1")),
        (-1, dict(exposure_ref="receipt-4")),
        (-1, dict(exposure_ref="record-trial-0-2025")),
        (-1, dict(actor="WORKER-0")),
        (-1, dict(actor="engineer")),
        (2, dict(covered=False)),
        (2, dict(revision=7)),
        (2, dict(field_id="other")),
        (4, dict(decision="rejected")),
        (5, dict(task_id="other")),
    ],
)
def test_attestation_binding_never_selects_only_favorable_pairs(attested, index, patch):
    attested[0]["events"][index].update(patch)
    view = _cohort(attested)["comparison"]
    assert view["exposure_status"] == "unverified"
    assert view["sensitivity"] == {}
    assert view["matched_pairs"] == {"B": 3, "C": 3}
    assert view["causal_claim"] is False


def test_stale_consent_suppresses_sensitivity(attested):
    attested[0]["exposure_current"] = False
    assert _cohort(attested)["comparison"]["sensitivity"] == {}


def test_reported_inputs_compare_per_hectare_without_a_savings_claim(study):
    for key, hours, kg in (
        ("baseline", 20, 2),
        ("current", 24, 0),
        ("control_baseline", 44, 5),
        ("control", 19, 2),
    ):
        study[key].update(
            labor_hours=hours,
            labor_ref=f"log-{key}",
            pesticide_active_ingredient_kg=kg,
            pesticide_ref=f"spray-{key}",
        )
    result = _evaluate(study)
    assert result["current"]["labor_hours_ha"] == 12
    assert result["current"]["pesticide_active_ingredient_kg_ha"] == 0
    assert result["difference_in_differences"]["labor_hours_ha"] == -5
    assert result["difference_in_differences"]["pesticide_active_ingredient_kg_ha"] == -1.5
    assert result["status"] == "complete"
    assert result["evidence_status"] == "reported"
    assert result["causal_claim"] is result["promotion_signal"] is False


def test_missing_report_keeps_legacy_shape_and_cannot_imply_zero_use(study):
    original = ImpactStudy.model_validate(study).model_dump(mode="json")
    assert "labor_hours" not in original["baseline"]
    assert "pesticide_ref" not in original["current"]
    assert "labor_hours_ha" not in _evaluate(study)["current"]
    study["current"].update(labor_hours=0, labor_ref="work-register")
    result = _evaluate(study)
    assert result["current"]["labor_hours_ha"] == 0
    assert result["difference_in_differences"]["labor_hours_ha"] is None
    assert result["status"] == "partial"


@pytest.mark.parametrize(
    "changes",
    [
        {"labor_hours": 24},
        {"pesticide_ref": "missing-amount"},
        {"labor_hours": -1, "labor_ref": "ref"},
        {"pesticide_active_ingredient_kg": True, "pesticide_ref": "ref"},
        {"pesticide_active_ingredient_kg": float("nan"), "pesticide_ref": "ref"},
        {"labor_hours": 1, "labor_ref": "record-other-2024"},
        {"pesticide_active_ingredient_kg": 0, "pesticide_ref": "power-treated-2024"},
    ],
)
def test_reported_work_and_pesticide_evidence_cannot_be_invented_or_recycled(study, changes):
    study["current"].update(changes)
    with pytest.raises(ValueError):
        _evaluate(study)


def test_cohort_cannot_hide_a_partial_metric_when_the_first_pair_has_no_report(cohort):
    cohort[-1]["events"][-2]["result"]["difference_in_differences"]["labor_hours_ha"] = 2
    result = _cohort(cohort)["comparison"]
    assert result["status"] == "partial"
    assert result["metrics"]["labor_hours_ha"] is None
    assert result["metrics"]["withdrawal_m3_ha"]["B_minus_A"] == 0


@pytest.mark.parametrize(
    "amount,reference",
    [("labor_hours", "labor_ref"), ("pesticide_active_ingredient_kg", "pesticide_ref")],
)
def test_attestation_is_not_also_evidence_for_labor_or_spray(attested, amount, reference):
    attested[-1]["events"][-2]["current"].update({amount: 0, reference: "ATTEST-0"})
    assert _cohort(attested)["comparison"]["sensitivity"] == {}
