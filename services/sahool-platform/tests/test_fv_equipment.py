"""Projected synthetic samples, deliberately no transport or field claims."""

import json
import random
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from math import cos, sin

import pytest
from shapely.geometry import Polygon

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


def _driven(data, width, spacing, noise, *, passes=4, radius=None, tilt=0.0, rate=210):
    """A field driven in touching passes, its positions a little beside the line."""
    rng = random.Random(7)
    start = datetime(2026, 1, 2, tzinfo=UTC)
    length, tracks = 40, []

    def ground(along, beside):
        if radius:
            turn = along / radius
            return 500100 + (radius + beside) * sin(turn), 1100 + (radius + beside) * cos(turn)
        x, y = along, beside
        return 500100 + x * cos(tilt) - y * sin(tilt), 1100 + x * sin(tilt) + y * cos(tilt)

    for number in range(passes):
        middle = (number + 0.5) * width
        tracks.append(
            dict(
                pass_id=f"p{number}",
                unit="seeds/ha",
                width_m=width,
                samples=[
                    dict(
                        sample_id=f"{number}-{i}",
                        xy=ground(i * spacing, middle + rng.gauss(0, noise)),
                        observed_at=(start + timedelta(seconds=i * 0.2)).isoformat(),
                        active=True,
                        accuracy_m=0.02,
                        measured_rate=rate,
                    )
                    for i in range(int(length / spacing) + 1)
                ],
            )
        )
    corners = [(a, 0.5) for a in range(1, 40)]
    corners += [(a, passes * width - 0.5) for a in range(39, 0, -1)]
    zone = [ground(*c) for c in [*corners, corners[0]]]
    data["targets"] = [dict(zone_id="z", rate=210, ring=zone)]
    data["field_ring"] = [
        [500000, 1000],
        [500300, 1000],
        [500300, 1300],
        [500000, 1300],
        [500000, 1000],
    ]
    data["yield_points"] = {}
    data["as_of"] = (start + timedelta(minutes=5)).isoformat()
    data["max_age_s"] = 600
    return tracks


@pytest.mark.parametrize(
    ("width", "spacing", "noise"),
    [(12, 1, 0.02), (24, 1, 0.02), (24, 2, 0.02), (24, 0.5, 0.01), (6, 0.3, 0.02), (24, 3, 0.1)],
)
@pytest.mark.parametrize("shape", [{}, {"tilt": 0.6}, {"radius": 60}])
def test_a_field_driven_properly_is_not_uneven_for_its_positions(
    request_data, width, spacing, noise, shape
):
    tracks = _driven(request_data, width, spacing, noise, **shape)
    result, verdicts = _compared(request_data, tracks)
    zone = result["zones"]["z"]
    assert verdicts == (True,), zone
    assert zone["off_target_m2"] < 0.02 * zone["target_m2"]
    assert zone["repeated_m2"] < 0.02 * zone["target_m2"]


def test_a_pass_left_out_of_a_noisy_field_is_still_found(request_data):
    tracks = _driven(request_data, 6, 0.3, 0.02, passes=10)
    del tracks[4]
    result, verdicts = _compared(request_data, tracks)
    zone = result["zones"]["z"]
    assert verdicts == (False,)
    assert zone["off_target_m2"] == pytest.approx(6 * 38, rel=0.05)


@pytest.mark.parametrize("part", [1.5, 0.6])
def test_a_part_left_untreated_under_a_right_mean_is_named(request_data, part):
    """Less than all of it was given a little more: the mean stays inside the tolerance."""
    given = _pass("p", 0, 10 - part, 10, 210 * 10 / (10 - part))
    zone = _compared(deepcopy(request_data), [given])[0]["zones"]["z"]
    assert zone["mean_rate_over_zone"] == pytest.approx(210)
    even = _pass("p", 0, 10 - part, 10, 219)
    result, verdicts = _compared(request_data, [even])
    assert result["zones"]["z"]["off_target_m2"] == pytest.approx(10 * part)
    assert "zone_unevenly_treated:z" in result["comparison"]["limitations"]
    assert verdicts == (False,)


def test_a_turn_too_tight_for_one_heading_keeps_flat_ends(request_data):
    corner = _pass("p", 0, 10, 4, 210, 210)
    corner["samples"][2]["xy"] = [500005, 1010]
    result = analyse_equipment(
        request_data | {"passes": [corner | {"scope": request_data["scope"]}]}
    )
    # 5 by 4 along, then 4 by 5 up; the upper left quarter of the joint is covered twice.
    assert result["passes"]["p"]["covered_m2"] == pytest.approx(36)


@pytest.mark.parametrize("between", ["off", "gap"])
def test_a_line_and_the_way_back_are_two_runs_of_one_pass(request_data, between):
    """The heading of a line's end is not taken from the next line, nor across a gap."""
    _driven(request_data, 12, 1, 0)
    pass_ = _pass("p", 0, 10, 12, 210)
    turn = [(x, 1100) for x in range(500100, 500141, 4)] + [
        (x, 1112) for x in range(500140, 500099, -4)
    ]
    start = datetime(2026, 1, 2, tzinfo=UTC)
    pass_["samples"] = [
        dict(
            sample_id=str(i),
            xy=xy,
            observed_at=(
                start + timedelta(seconds=i + (between == "gap" and i > 10) * 60)
            ).isoformat(),
            active=between == "gap" or i != 10,
            accuracy_m=0.02,
            measured_rate=210,
        )
        for i, xy in enumerate(turn)
    ]
    request_data["passes"] = [pass_ | {"scope": request_data["scope"]}]
    result = analyse_equipment(request_data)
    assert result["passes"]["p"]["covered_m2"] == pytest.approx(2 * 40 * 12)
    assert result["repeated_traversal_m2"] == pytest.approx(0, abs=1e-6)
    assert result["passes"]["p"]["has_gaps"] is (between == "gap")


def test_the_heading_is_that_of_the_run_and_not_of_the_way_there(request_data):
    """The same noisy field, reached over a long way with the machine switched off."""
    tracks = _driven(request_data, 24, 0.5, 0.02)
    for track in tracks:
        first = track["samples"][0]
        way = dict(first, sample_id=f"{track['pass_id']}-way", active=False)
        way["xy"] = (first["xy"][0] - 90, first["xy"][1])
        way["observed_at"] = "2026-01-01T23:59:59Z"
        track["samples"].insert(0, way)
    assert _compared(request_data, tracks)[1] == (True,)


def test_a_short_run_in_a_tight_turn_keeps_its_ground(request_data):
    """The turn is tighter than half the boom, whose inner end hardly moves."""
    _driven(request_data, 12, 1, 0)
    pass_ = _pass("p", 0, 10, 5, *[210] * 6)
    for i, sample in enumerate(pass_["samples"]):
        sample["xy"] = [500100 + 2 * sin(i / 4), 1100 + 2 * cos(i / 4)]
    request_data["passes"] = [pass_ | {"scope": request_data["scope"]}]
    segments = analyse_equipment(request_data)["passes"]["p"]["segments"]
    assert len(segments) == 6
    # Half a metre by five each, less at the ends, where the heading is known from one side.
    strips = [Polygon(s["geometry"]["coordinates"][0]) for s in segments]
    assert all(s.is_valid and 2 < s.area < 2.5 for s in strips)


def test_standing_still_while_working_is_no_record_of_a_rate(request_data):
    def track(seconds):
        made = _pass("p", 0, 10, 10, *[210] * (len(seconds) - 1))
        for sample, x, at in zip(
            made["samples"], [0, 5, *[5] * (len(seconds) - 3), 10], seconds, strict=True
        ):
            sample["xy"] = [500000 + x, 1005]
            sample["observed_at"] = f"2026-01-02T00:00:{at:02d}Z"
        return made

    request_data["as_of"] = "2026-01-02T00:00:59Z"
    request_data["max_age_s"] = 60
    # A receiver that repeats its last position is standing nowhere.
    assert _compared(deepcopy(request_data), [track([0, 1, 2, 3])])[1] == (True,)
    for seconds, status in (
        ([0, 1, 31, 32], "gap_or_inaccurate"),
        ([0, 1, 3, 5, 7, 8], "stationary"),
    ):
        result, verdicts = _compared(deepcopy(request_data), [track(seconds)])
        assert verdicts == (None,)
        assert result["passes"]["p"]["has_gaps"] is True
        assert status in {s["status"] for s in result["passes"]["p"]["segments"]}
    clipped = track([0, 1, 31, 32]) | {"clip_m": (6.0, 10.0)}
    assert _compared(deepcopy(request_data), [clipped, _pass("q", 0, 6, 10, 210)])[1] == (None,)
    # Its boom reached beyond the place where it stood, into ground that the clip keeps.
    request_data["targets"] = [dict(zone_id="z", rate=210, ring=ring(7, 10))]
    assert _compared(deepcopy(request_data), [clipped])[1] == (None,)
    moving = track([0, 1, 2, 3]) | {"clip_m": (6.0, 10.0)}
    assert _compared(request_data, [moving])[1] == (True,)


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
