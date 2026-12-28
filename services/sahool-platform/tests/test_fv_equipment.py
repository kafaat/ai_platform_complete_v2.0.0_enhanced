"""Projected synthetic samples, deliberately no transport or field claims."""

import json
from copy import deepcopy

import pytest

from scripts.ops.fv_equipment import analyse_equipment, preview_vri


def ring(a, b):
    return [
        [500000 + a, 1000],
        [500000 + b, 1000],
        [500000 + b, 1010],
        [500000 + a, 1010],
        [500000 + a, 1000],
    ]


@pytest.fixture
def request_data():
    scope = dict(
        tenant_id="t",
        field_id="f",
        season_id="s",
        machine_id="m",
        operation_id="o",
        boundary_version="v",
        crs="EPSG:32638",
    )
    samples = [
        dict(
            sample_id=str(i),
            xy=[500000 + x, 1005],
            observed_at=f"2026-01-02T00:00:0{i}Z",
            active=True,
            accuracy_m=0.1,
            measured_rate=200 + i * 50,
            fuel_l=i + 1,
        )
        for i, x in enumerate([0, 5, 10])
    ]
    p = dict(scope=scope.copy(), pass_id="p", unit="seeds/ha", width_m=4, samples=samples)
    return dict(
        scope=scope,
        field_ring=ring(0, 10),
        as_of="2026-01-02T00:00:05Z",
        max_gap_s=2,
        max_age_s=10,
        max_accuracy_m=1,
        crop="wheat",
        operation="seed",
        unit=p["unit"],
        passes=[p],
        targets=[dict(zone_id="z", rate=210, ring=ring(0, 10))],
        yield_points={"left": [500001, 1005], "right": [500009, 1005]},
    )


def test_clip_and_rate(request_data):
    request_data["passes"][0]["clip_m"] = [2, 10]
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 32
    assert result["uncovered_m2"] == 68
    assert result["zones"]["z"]["mean_rate_over_traversals"] == 231.25
    assert result["yield_assignments"]["left"]["status"] == "uncovered"
    assert result["yield_assignments"]["right"]["pass_id"] == "p"
    assert result["passes"]["p"]["segments"][0]["source_interval_fuel_l"] == 1
    assert result["passes"]["p"]["position"] == "ambiguous"


def test_repeated_traversal(request_data):
    p = deepcopy(request_data["passes"][0])
    p["pass_id"] = "q"
    for s in p["samples"]:
        s["sample_id"] += "b"
        s["xy"][1] += 1
    request_data["passes"].append(p)
    result = analyse_equipment(request_data)
    assert result["repeated_traversal_m2"] == 30
    assert result["covered_m2"] == 50
    assert result["yield_assignments"]["left"]["status"] == "ambiguous"


@pytest.mark.parametrize(
    "change",
    [
        {"unit": "kg/ha"},
        {"width_m": True},
        {"clip_m": [9, 3]},
        {"width_m": float("inf")},
        {"clip_m": [0, 11]},
        {"width_m": -1},
    ],
)
def test_invalid_pass(request_data, change):
    request_data["passes"][0].update(change)
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


@pytest.mark.parametrize(
    "key",
    ["tenant_id", "field_id", "season_id", "operation_id", "boundary_version", "machine_id", "crs"],
)
def test_scoping(request_data, key):
    request_data["passes"][0]["scope"][key] = "EPSG:32637"
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


@pytest.mark.parametrize(
    "change",
    [
        {"sample_id": "0"},
        {"observed_at": "2026-01-01T11:00:00Z"},
        {"observed_at": "2026-02-01T01:00:00Z"},
        {"measured_rate": float("nan")},
        {"xy": [43, 12]},
    ],
)
def test_invalid_sample(request_data, change):
    request_data["passes"][0]["samples"][1].update(change)
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


def test_gaps_and_freshness(request_data):
    request_data["max_age_s"] = 1
    request_data["passes"][0]["samples"][0].update(accuracy_m=5, fault="fix")
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 20
    assert result["passes"]["p"]["faults"] == ["fix"]
    assert result["passes"]["p"]["has_gaps"]
    assert result["passes"]["p"]["position"] == "unknown"


def test_sections_missing_and_overlap(request_data):
    p = request_data["passes"][0]
    p["samples"][0]["active"] = False
    p["samples"][1]["measured_rate"] = None
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 20 and result["zones"]["z"]["difference"] is None
    request_data["targets"].append(dict(zone_id="y", rate=11, ring=ring(2, 7)))
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


@pytest.mark.parametrize(
    ("vendor", "state"), [("john_deere", "declared_match_only"), ("unknown", "unconfirmed_vendor")]
)
def test_profile(request_data, vendor, state):
    request_data["profile"] = dict(
        machine_id="m",
        vendor=vendor,
        controller="cc",
        task_controller_version="4",
        supports_isoxml=True,
        supported_units=["seeds/ha"],
        crops=["wheat"],
        operations=["seed"],
    )
    assert analyse_equipment(request_data)["compatibility"] == state


def test_reconciliation(request_data):
    hashes = dict(package_sha256="a" * 64, prescription_digest="b" * 64, device_id="d")
    receipt = dict(
        scope=request_data["scope"], receipt_id="r", observed_at=request_data["as_of"], **hashes
    )
    request_data["comparison"] = dict(artifact_id="a", tolerance_pct=5, receipt=receipt, **hashes)
    result = analyse_equipment(request_data)
    assert result["comparison"]["sampled_rates_within_tolerance"] == {"z": False}
    assert not result["comparison"]["outcome_eligible"]
    assert not result["execution_allowed"]
    request_data["targets"][0]["rate"] = 0
    json.dumps(analyse_equipment(request_data), allow_nan=False)
    receipt["package_sha256"] = "c" * 64
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


def test_vri_no_scope():
    with pytest.raises(ValueError):
        preview_vri({})


def test_wheat_draft_independent(request_data):
    request_data["targets"][0]["wheat_seed_class"] = "low"
    z = analyse_equipment(request_data)["zones"]["z"]
    assert z["wheat_scenario"]["total_seeds"] == 35000
    assert z["wheat_scenario"]["rate"] == 3500000
    assert z["wheat_scenario"]["requires_agronomist_review"]
    assert z["target_rate"] == 210


def test_fertilizer_keeps_lab_provenance_unverified(request_data):
    request_data["operation"] = "fertilizer"
    request_data["unit"] = request_data["passes"][0]["unit"] = "kg/ha"
    request_data["targets"][0]["lab_result_id"] = "sample"
    z = analyse_equipment(request_data)["zones"]["z"]
    assert z["lab_result_id"] == "sample" and not z["lab_reference_verified"]


def test_clipped_to_hole(request_data):
    request_data["targets"] = []
    request_data["holes"] = [
        [[500002, 1004], [500004, 1004], [500004, 1006], [500002, 1006], [500002, 1004]]
    ]
    result = analyse_equipment(request_data)
    assert result["field_m2"] == 96 and result["covered_m2"] == 36


def test_cli(request_data, monkeypatch, capsys):
    import io
    import sys

    from scripts.ops.fv_equipment_preview import main

    monkeypatch.setattr(sys, "argv", ["fv_equipment_preview.py", "passes"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request_data)))
    main()
    assert json.loads(capsys.readouterr().out)["covered_m2"] == 40
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"x":true,"x":false}'))
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def sectional(data):
    track = data["passes"][0]
    track["sections"] = [
        {"section_id": "right", "width_m": 1},
        {"section_id": "left", "width_m": 3},
    ]
    for sample in track["samples"][:-1]:
        del sample["measured_rate"]
        sample["section_states"] = {
            "left": {"active": True, "measured_rate": 300},
            "right": {"active": True, "measured_rate": 100},
        }
    return track


def test_section_clip_and_rate_weight_by_actual_traversal(request_data):
    track = sectional(request_data)
    track["samples"][0]["energy_kwh"] = 4
    track["samples"][1]["energy_kwh"] = 0
    track["clip_m"] = [2, 9]
    track["samples"][1]["section_states"]["left"] = {"active": False}
    request_data["yield_points"] = {"on": [500007, 1003.5], "off": [500007, 1006]}
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 16
    assert result["repeated_traversal_m2"] == 0
    assert result["zones"]["z"]["mean_rate_over_traversals"] == 212.5
    assert result["yield_assignments"]["on"]["status"] == "unique"
    assert result["yield_assignments"]["off"]["status"] == "uncovered"
    rows = result["passes"]["p"]["segments"]
    assert len(rows) == 2 and sum(row["source_interval_fuel_l"] for row in rows) == 3
    assert [row["source_interval_energy_kwh"] for row in rows] == [4, 0]
    assert [s["section_id"] for s in rows[1]["sections"]] == ["right"]
    assert not result["execution_allowed"]


def test_sections_follow_heading_and_keep_unknown_rates(request_data):
    track = sectional(request_data)
    track["samples"][2]["xy"] = track["samples"][0]["xy"]
    for s in track["samples"][:-1]:
        s["section_states"]["left"] = {"active": False}
    track["samples"][1]["section_states"]["right"]["measured_rate"] = None
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 10 and result["repeated_traversal_m2"] == 0
    assert result["zones"]["z"]["missing_rate_m2_traversed"] == 5
    assert result["zones"]["z"]["mean_rate_over_traversals"] is None


@pytest.mark.parametrize(
    "bad",
    ["sum", "duplicate", "missing", "master", "aggregate", "inactive_rate", "no_layout", "unknown"],
)
def test_section_telemetry_rejected(request_data, bad):
    track = sectional(request_data)
    sample = track["samples"][0]
    if bad == "sum":
        track["sections"][0]["width_m"] = 2
    elif bad == "duplicate":
        track["sections"][0]["section_id"] = "left"
    elif bad == "missing":
        del sample["section_states"]
    elif bad == "master":
        sample["active"] = False
    elif bad == "aggregate":
        sample["measured_rate"] = 200
    elif bad == "inactive_rate":
        sample["section_states"]["left"]["active"] = False
    elif bad == "no_layout":
        del track["sections"]
    else:
        sample["section_states"]["unknown"] = {"active": True}
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


def test_stationary_and_gapped_samples_never_cover(request_data):
    samples = sectional(request_data)["samples"]
    samples[1]["xy"] = samples[0]["xy"]
    samples[2]["observed_at"] = request_data["as_of"]
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 0 and result["passes"]["p"]["has_gaps"]
    assert [s["status"] for s in result["passes"]["p"]["segments"]] == [
        "stationary",
        "gap_or_inaccurate",
    ]
    assert result["zones"]["z"]["mean_rate_over_traversals"] is None
    samples[2]["xy"] = samples[0]["xy"]
    samples[2]["observed_at"] = "2026-01-02T00:00:02Z"
    result = analyse_equipment(request_data)
    assert result["covered_m2"] == 0 and not result["passes"]["p"]["has_gaps"]


def test_offline_diagnostics_separate_faults_from_signal_loss(request_data):
    track = request_data["passes"][0]
    track["clip_m"] = [5, 10]
    samples = track["samples"]
    samples[0].update(active=False, accuracy_m=4, fault="old")
    samples[1]["observed_at"] = "2026-01-02T00:00:04Z"
    samples[2].update(observed_at=request_data["as_of"], fault="engine")
    row = analyse_equipment(request_data)["passes"]["p"]
    assert row["has_gaps"]
    diag = row["diagnostics"]
    assert diag["time_gap_after"] == ["0"]
    assert diag["poor_accuracy"] == ["0"]
    assert diag["latest_fault_report"] == "engine"
    assert diag["maintenance_ref"] is None
    assert diag["connection"] == "unknown"
    track["maintenance_ref"] = "service-1"
    request_data["as_of"] = "2026-01-02T00:01:00Z"
    row = analyse_equipment(request_data)["passes"]["p"]
    assert row["stale"] and row["diagnostics"]["latest_fault_report"] is None
    assert row["faults"] == ["engine", "old"]
    assert row["diagnostics"]["maintenance_ref"] == "service-1"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "declared_match_only"),
        ({"task_controller_version": "4.1"}, "incompatible"),
        ({"controller": "other"}, "incompatible"),
        ({"function": "section_control"}, "incompatible"),
        ({"operation": "spray"}, "incompatible"),
        ({"crop": "barley"}, "incompatible"),
        ({"unit": "seeds/m2"}, "incompatible"),
    ],
)
def test_exact_function_row(request_data, change, expected):
    cap = dict(
        controller="cc",
        task_controller_version="4",
        crop="wheat",
        operation="seed",
        unit="seeds/ha",
        function="variable_rate",
    )
    request_data["required_function"] = cap["function"]
    request_data["profile"] = dict(
        machine_id="m",
        vendor="john_deere",
        controller="cc",
        task_controller_version="4",
        supports_isoxml=True,
        supported_units=["seeds/ha"],
        crops=["wheat"],
        operations=["seed"],
        capabilities=[cap | change, cap | {"controller": "other", "function": "section_control"}],
    )
    result = analyse_equipment(request_data)
    assert result["compatibility"] == expected
    assert not result["execution_allowed"]
    request_data["profile"]["vendor"] = "generic_isobus"
    assert analyse_equipment(request_data)["compatibility"] == "unconfirmed_vendor"
    request_data["profile"]["vendor"] = "john_deere"
    del request_data["profile"]["capabilities"]
    assert analyse_equipment(request_data)["compatibility"] == "missing_capabilities"


def metered_pass(data):
    track = data["passes"][0]
    track["clip_m"] = [2, 4]
    track["samples"][0]["energy_kwh"] = 0.1
    track["samples"][1].update(energy_kwh=0.2, active=False)
    track["meters"] = dict(
        fuel_l=dict(meter_id="F", first_sample_id="0", last_sample_id="2", start=10, end=13),
        energy_kwh=dict(meter_id="E", first_sample_id="0", last_sample_id="2", start=10, end=10.3),
    )
    return track


def test_meter_reconciles_source_intervals_once_even_when_clipped(request_data):
    track = metered_pass(request_data)
    usage = analyse_equipment(request_data)["passes"]["p"]["consumption"]
    assert not usage["meter_identity_verified"]
    assert usage["fuel_l"]["status"] == usage["energy_kwh"]["status"] == "match"
    assert usage["fuel_l"]["interval_total"] == 3
    assert usage["energy_kwh"]["interval_total"] == 0.3
    first, second = usage["intervals"]
    assert first["geometry"]["coordinates"] == tuple(
        map(tuple, [s["xy"] for s in track["samples"][:2]])
    )
    assert first["fuel_l"] == 1
    assert not second["active"] and second["fuel_l"] == 2
    track["meters"]["fuel_l"]["end"] = 14
    track["samples"][1]["energy_kwh"] = None
    track["samples"][1]["accuracy_m"] = 2
    usage = analyse_equipment(request_data)["passes"]["p"]["consumption"]
    assert usage["fuel_l"]["status"] == "mismatch"
    assert usage["energy_kwh"]["status"] == "incomplete"
    assert usage["energy_kwh"]["interval_total"] is None
    assert all(r["geometry"] is None for r in usage["intervals"])


@pytest.mark.parametrize(
    "change", [{"first_sample_id": "1"}, {"last_sample_id": "x"}, {"end": 9}, {"start": True}]
)
def test_meter_must_span_one_pass_without_reset(request_data, change):
    metered_pass(request_data)["meters"]["fuel_l"].update(change)
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


def test_device_reference_binds_every_pass_and_receipt(request_data):
    track = request_data["passes"][0]
    track["source_device_id"] = "machine-display"
    result = analyse_equipment(request_data)
    assert result["source_device_id"] == "machine-display"
    assert not result["device_identity_verified"]
    hashes = dict(package_sha256="a" * 64, prescription_digest="b" * 64, device_id="other")
    receipt = dict(
        scope=request_data["scope"], receipt_id="r", observed_at=request_data["as_of"], **hashes
    )
    request_data["comparison"] = dict(artifact_id="a", tolerance_pct=5, receipt=receipt, **hashes)
    with pytest.raises(ValueError, match="device"):
        analyse_equipment(request_data)
    del request_data["comparison"]
    other = deepcopy(track)
    other["pass_id"] = "q"
    for sample in other["samples"]:
        sample["sample_id"] += "-q"
    request_data["passes"].append(other)
    del other["source_device_id"]
    with pytest.raises(ValueError, match="device"):
        analyse_equipment(request_data)
    other["source_device_id"] = "other"
    with pytest.raises(ValueError, match="device"):
        analyse_equipment(request_data)


def test_stationary_measurement_and_gap_keep_distinct_locations(request_data):
    samples = request_data["passes"][0]["samples"]
    samples[1]["xy"] = samples[0]["xy"]
    samples[2]["observed_at"] = request_data["as_of"]
    result = analyse_equipment(request_data)["passes"]["p"]["consumption"]
    idle, gap = result["intervals"]
    assert idle["geometry"]["type"] == "Point"
    assert gap["geometry"] is None
    assert result["fuel_l"] == {"interval_total": 3, "status": "missing_meter"}
    assert result["energy_kwh"]["interval_total"] is None


@pytest.mark.parametrize("unit", ["seeds/m2", "seeds/ha"])
def test_wheat_json_draft_round_trip(request_data, unit):
    request_data["targets"][0]["wheat_seed_class"] = "low"
    request_data["unit"] = request_data["passes"][0]["unit"] = unit
    row = json.loads(json.dumps(analyse_equipment(request_data)))["zones"]["z"]
    draft = row["wheat_scenario"]["draft"]
    assert draft["field_id"] == "f" and draft["season_id"] == "s"
    assert draft["zones"][0]["zone_id"] == "z" and draft["zones"][0]["unit"] == "seeds/m²"
    assert draft["total_amount"] == row["target_m2"] * draft["zones"][0]["rate"] == 35000
    assert row["wheat_scenario"]["scope"] == request_data["scope"]
    assert not draft["authoritative"] and draft["requires_agronomist_review"]


def _lab_case(data):
    data["operation"] = "fertilizer"
    data["unit"] = data["passes"][0]["unit"] = "kg/ha"
    row = dict(
        scope=data["scope"].copy(),
        zone_id="z",
        sample_id="s1",
        result_id="r1",
        sampled_on="2026-01-01",
        quality_status="approved",
        analyte="phosphorus_mg_kg",
        unit="mg/kg",
        method_code="olsen",
        value_json=0.0,
    )
    data["targets"][0].update(lab_result_id="r1", phosphorus_sample=row)
    return row


def test_retain_possible_zero_phosphorus_without_authorizing_dose(request_data):
    _lab_case(request_data)
    z = analyse_equipment(request_data)["zones"]["z"]
    assert z["sample_review"]["sample_id"] == "s1"
    assert z["sample_review"]["evidence_ids"] == {"p_ppm": "r1"}
    assert z["sample_review"]["method_code"] == "olsen"
    assert not z["lab_reference_verified"] and not z["sample_review"]["dose_authorized"]


@pytest.mark.parametrize(
    "change",
    [
        dict(quality_status="pending"),
        dict(result_id="other"),
        dict(zone_id="other"),
        dict(method_code="bray_1"),
        dict(sampled_on="2026-01-03"),
        dict(sampled_on="2010-01-01"),
        dict(analyte="potassium_mg_kg"),
        dict(unit="kg/ha"),
        dict(value_json=True),
    ],
)
def test_unusable_phosphorus_sample(request_data, change):
    _lab_case(request_data).update(change)
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


def test_other_phosphorus_scope(request_data):
    _lab_case(request_data)["scope"]["boundary_version"] = "other"
    with pytest.raises(ValueError):
        analyse_equipment(request_data)
