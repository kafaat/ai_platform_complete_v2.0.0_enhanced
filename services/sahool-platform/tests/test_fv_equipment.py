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
    assert result["comparison"]["zone_rates_within_tolerance"] == {"z": False}
    assert not result["comparison"]["outcome_eligible"]
    assert not result["execution_allowed"]
    request_data["targets"][0]["rate"] = 0
    json.dumps(analyse_equipment(request_data), allow_nan=False)
    receipt["package_sha256"] = "c" * 64
    with pytest.raises(ValueError):
        analyse_equipment(request_data)


@pytest.mark.parametrize(
    "widths, rate, within",
    [
        ([10], 210, True),
        ([10, 10], 420, False),  # the whole zone twice
        ([0.5], 10.5, False),  # a strip of one part in twenty
        ([10, None], None, None),  # a pass whose rate is not known
    ],
)
def test_a_zone_is_compared_by_what_it_received(request_data, widths, rate, within):
    single = request_data["passes"][0]
    request_data["passes"] = []
    for at, width in enumerate(widths):
        track = deepcopy(single) | {"pass_id": f"p{at}", "width_m": width or 10}
        for s in track["samples"]:
            s["sample_id"] += f"-{at}"
            s["measured_rate"] = 210 if width else None
        request_data["passes"].append(track)
    hashes = dict(package_sha256="a" * 64, prescription_digest="b" * 64, device_id="d")
    receipt = dict(
        scope=request_data["scope"], receipt_id="r", observed_at=request_data["as_of"], **hashes
    )
    request_data["comparison"] = dict(artifact_id="a", tolerance_pct=5, receipt=receipt, **hashes)
    result = analyse_equipment(request_data)
    zone = result["zones"]["z"]
    assert zone["mean_rate_over_zone"] == (rate if rate is None else pytest.approx(rate))
    assert zone["difference"] == (rate if rate is None else pytest.approx(rate - 210))
    assert zone["uncovered_m2"] == pytest.approx(100 - 10 * (widths[0]))
    assert zone["repeated_m2"] == pytest.approx(100 * (len(widths) - 1))
    assert result["comparison"]["zone_rates_within_tolerance"] == {"z": within}


def _pass(name, x0, x1, width, *rates, y=1005, **more):
    """One pass in as many straight intervals as rates."""
    step = (x1 - x0) / len(rates)
    samples = [
        dict(
            sample_id=f"{name}-{i}",
            xy=[500000 + x0 + i * step, y],
            observed_at=f"2026-01-02T00:00:0{i}Z",
            active=True,
            accuracy_m=0.1,
            measured_rate=rate,
        )
        for i, rate in enumerate([*rates, 0])
    ]
    return dict(pass_id=name, unit="seeds/ha", width_m=width, samples=samples) | more


def _compared(data, passes, zones=("z",)):
    data["passes"] = [p | {"scope": data["scope"]} for p in passes]
    hashes = dict(package_sha256="a" * 64, prescription_digest="b" * 64, device_id="d")
    receipt = dict(scope=data["scope"], receipt_id="r", observed_at=data["as_of"], **hashes)
    data["comparison"] = dict(artifact_id="a", tolerance_pct=5, receipt=receipt, **hashes)
    result = analyse_equipment(data)
    verdicts = result["comparison"]["zone_rates_within_tolerance"]
    return result, tuple(verdicts[z] for z in zones)


@pytest.mark.parametrize(
    "passes",
    [
        [_pass("p", 0, 5, 10, 420)],  # one half double, the other untouched
        [_pass("p", 0, 5, 10, 210), _pass("q", 0, 5, 10, 210)],  # one half twice, the other never
        [_pass("p", 0, 10, 10, 0, 420)],  # one pass, none and then double
        [_pass("p", 0, 10, 10, 189, 231)],  # a tenth too little and a tenth too much
    ],
)
def test_a_right_mean_does_not_hide_an_uneven_zone(request_data, passes):
    result, verdicts = _compared(request_data, passes)
    assert result["zones"]["z"]["mean_rate_over_zone"] == pytest.approx(210)
    assert verdicts == (False,)
    assert "zone_unevenly_treated:z" in result["comparison"]["limitations"]


def test_rates_and_joins_inside_the_tolerance_are_no_unevenness(request_data):
    passes = [
        _pass("p", 0, 10, 5.05, 205, 215, y=1002.5),
        _pass("q", 0, 10, 5, 210, y=1007.5),
    ]
    result, verdicts = _compared(request_data, passes)
    assert verdicts == (True,)
    assert result["comparison"]["limitations"] == [
        x for x in result["comparison"]["limitations"] if "uneven" not in x
    ]
    assert 0 < result["zones"]["z"]["off_target_m2"] < 5


def test_what_was_applied_without_a_record_leaves_the_zone_unknown(request_data):
    whole = _pass("p", 0, 10, 10, 210)
    # A second pass whose positions are apart by more than the permitted gap, one of an
    # inaccurate position, and one worked outside its clip: all were active over the zone.
    late = _pass("q", 0, 10, 10, 210)
    late["samples"][1]["observed_at"] = "2026-01-02T00:00:05Z"
    unsure = _pass("q", 0, 10, 10, 210)
    unsure["samples"][0]["accuracy_m"] = 3
    clipped = _pass("q", 0, 10, 10, 210, clip_m=(0, 1e-3))
    for second in (late, unsure, clipped):
        result, verdicts = _compared(deepcopy(request_data), [whole, second])
        zone = result["zones"]["z"]
        assert verdicts == (None,)
        assert zone["record_complete"] is False
        assert zone["mean_rate_over_zone"] is None and zone["off_target_m2"] is None
    late_clip = _pass("q", 0, 10, 10, 210, clip_m=(9.999, 10.0))
    assert _compared(deepcopy(request_data), [whole, late_clip])[1] == (None,)
    # What a clip leaves out while the machine was switched off applied nothing.
    off = _pass("q", 0, 20, 10, 210, 210, clip_m=(10.0, 20.0))
    off["samples"][0]["active"] = False
    off["samples"][1]["active"] = False
    assert _compared(deepcopy(request_data), [whole, off])[1] == (True,)
    # A swath beside the zone may have been over it by as much as its position is unsure.
    beside = _pass("q", 0, 10, 2, 210, y=1012)
    beside["samples"][1]["observed_at"] = "2026-01-02T00:00:05Z"
    request_data["max_accuracy_m"] = 3
    assert _compared(deepcopy(request_data), [whole, beside])[1] == (True,)
    beside["samples"][0]["accuracy_m"] = 2
    assert _compared(deepcopy(request_data), [whole, beside])[1] == (None,)
    two = [
        _pass("p", 0, 10, 10, 210, clip_m=(0, 5.0)),
        _pass("q", 0, 10, 10, 210, clip_m=(5.0, 10.0)),
    ]
    assert _compared(request_data, two)[1] == (None,)


def test_each_zone_is_judged_by_its_own_ground(request_data):
    request_data["targets"] = [
        dict(zone_id="a", rate=210, ring=ring(0, 4)),
        dict(zone_id="b", rate=210, ring=ring(4, 10)),
    ]
    twice = [_pass("p", 0, 10, 10, 210), _pass("q", 0, 4, 10, 210)]
    result, verdicts = _compared(deepcopy(request_data), twice, ("a", "b"))
    assert verdicts == (False, True)
    a, b = (result["zones"][z] for z in "ab")
    assert (a["repeated_m2"], b["repeated_m2"]) == (pytest.approx(40), pytest.approx(0))
    result, verdicts = _compared(deepcopy(request_data), [_pass("p", 0, 4, 10, 210)], ("a", "b"))
    a, b = (result["zones"][z] for z in "ab")
    # No pass of this file reached the other zone: another machine may have. That is no verdict.
    assert verdicts == (True, None) and not b["record_complete"]
    assert (a["uncovered_m2"], b["uncovered_m2"]) == (pytest.approx(0), pytest.approx(60))
    # A gap over one zone says nothing of the other.
    gap = _pass("q", 0, 3, 10, 210)
    gap["samples"][0]["accuracy_m"] = 0.9
    gap["samples"][1]["observed_at"] = "2026-01-02T00:00:05Z"
    assert _compared(request_data, [_pass("p", 0, 10, 10, 210), gap], ("a", "b"))[1] == (None, True)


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
