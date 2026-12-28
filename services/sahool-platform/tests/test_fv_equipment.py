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
