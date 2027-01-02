"""Projected synthetic samples, deliberately no transport or field claims."""

import json
import random
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from math import cos, pi, sin

import pytest
from shapely.geometry import LineString, Polygon

from scripts.ops import fv_equipment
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
            out = radius + beside
            return 500100 + out * sin(turn), 1100 + out * cos(turn) - radius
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
                        accuracy_m=max(0.02, noise),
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
@pytest.mark.parametrize("shape", [{}, {"tilt": 0.6}, {"radius": 900}])
def test_a_field_driven_properly_is_not_uneven_for_its_positions(
    request_data, width, spacing, noise, shape
):
    tracks = _driven(request_data, width, spacing, noise, **shape)
    result, verdicts = _compared(request_data, tracks)
    zone = result["zones"]["z"]
    assert verdicts == (True,), zone
    assert zone["off_target_m2"] < 0.02 * zone["target_m2"]
    assert zone["repeated_m2"] < 0.02 * zone["target_m2"]


def _corner(width, angle, **sample):
    """Forty metres in, a sharp turn to the left and forty metres out, a position each metre."""
    xy = [(500200.0 + s, 1100.0) for s in range(-40, 1)]
    xy += [(500200 + s * cos(angle), 1100 + s * sin(angle)) for s in range(1, 41)]
    start = datetime(2026, 1, 2, tzinfo=UTC)
    return dict(
        pass_id="p",
        unit="seeds/ha",
        width_m=width,
        samples=[
            dict(
                sample_id=str(i),
                xy=at,
                observed_at=(start + timedelta(seconds=i * 0.5)).isoformat(),
                active=True,
                accuracy_m=0.02,
                measured_rate=210,
            )
            | sample
            for i, at in enumerate(xy)
        ],
    )


def _off_in_a_turn(width, radius, into, step, *, left=1, back=False, noise=0.0, accuracy=0.02):
    """Thirty-five metres in, and the work ends ``into`` metres after a turn began."""
    rng = random.Random(3)
    xy = []
    for i in range(int((35 + into) / step), -1, -1):
        s = into - i * step
        turn = max(s, 0) / radius
        x = radius * sin(turn) if s > 0 else s
        xy.append((x, left * radius * (1 - cos(turn))))
    at = [(500200 + x + rng.gauss(0, noise), 1100 + y + rng.gauss(0, noise)) for x, y in xy]
    pass_ = _corner(width, 0)
    pass_["samples"] = [
        sample | dict(xy=place, accuracy_m=accuracy)
        for sample, place in zip(pass_["samples"], at[::-1] if back else at, strict=False)
    ]
    assert len(pass_["samples"]) == len(at)
    return pass_


def _box(x0, x1, y0, y1):
    around = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    return [[500200 + x, 1100 + y] for x, y in around]


@pytest.mark.parametrize(
    ("width", "degrees", "inside"),
    [
        (24, 45, (-6, 4, 1, 11)),
        (24, 50, (-10, 10, -10, 10)),
        (36, 40, (-8, 8, 0, 16)),
        (12, 30, (-3, 2, 0.5, 5.5)),
        (24, 20, (-2, 1, 6, 11)),
    ],
)
def test_no_zone_in_a_corner_is_called_even(request_data, width, degrees, inside):
    """The inner end of the boom went over it twice; the straight ground beside it is judged."""
    _driven(request_data, 12, 1, 0)
    request_data["targets"] = [
        dict(zone_id="inside", rate=210, ring=_box(*inside)),
        dict(zone_id="before", rate=210, ring=_box(-38, -22, -3, 3)),
        dict(zone_id="missed", rate=210, ring=_box(-38, -22, width / 2 - 2, width / 2 + 2)),
    ]
    result, verdicts = _compared(
        request_data, [_corner(width, pi * degrees / 180)], ("inside", "before", "missed")
    )
    assert verdicts == (None, True, False)
    zones = result["zones"]
    assert zones["inside"]["mean_rate_over_zone"] is None and zones["inside"]["turned_m2"] > 0
    assert zones["before"]["turned_m2"] == 0
    told = result["comparison"]["limitations"]
    assert [x for x in told if "_in_a_turn" in x] == ["zone_treated_in_a_turn:inside"]


@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize("left", [1, -1])
@pytest.mark.parametrize(
    ("width", "radius", "into", "step", "inside", "noise"),
    [
        (24, 6, 2, 1, (-9, 1.8, 3, 11.9), 0),
        (24, 6, 2, 1, (-9, 1.8, 3, 11.9), 0.02),
        (24, 6, 2, 1, (-3.6, 1.2, 6, 10.8), 0.02),
        (36, 9, 3, 1, (-13.5, 2.7, 4.5, 17.9), 0.02),
        (24, 6, 3, 1, (-2, 0.4, 4, 6.4), 0.02),
        (12, 4, 2, 0.5, (-2.4, 0.4, 2, 5.8), 0.02),
        # After one metre the end lies eight centimetres aside: only quiet positions show it.
        (24, 6, 1, 0.5, (-3, 1, 6, 11.9), 0),
    ],
)
def test_work_that_ends_or_begins_inside_a_turn_is_not_called_even(
    request_data, width, radius, into, step, inside, noise, left, back
):
    """There is no way beyond the end to see the turn by, and the boom has swung already."""
    _driven(request_data, 12, 1, 0)
    pass_ = _off_in_a_turn(width, radius, into, step, left=left, back=back, noise=noise)
    x0, x1, y0, y1 = inside
    y0, y1 = sorted((left * y0, left * y1))
    straight = _box(-33, -20, -4, 4)
    request_data["targets"] = [
        dict(zone_id="turn", rate=210, ring=_box(x0, x1, y0, y1)),
        dict(zone_id="straight", rate=210, ring=straight),
    ]
    result, verdicts = _compared(request_data, [pass_], ("turn", "straight"))
    assert verdicts[0] in (None, False) and verdicts[1] is True
    assert result["zones"]["turn"]["turned_m2"] > 0
    assert result["zones"]["straight"]["turned_m2"] == 0


@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize(("poor", "accuracy"), [(0, 0.9), (2, 0.3), (18, 0.9), (30, 0.9)])
@pytest.mark.parametrize(
    ("width", "radius", "into", "inside"),
    [(24, 6, 2, (-9, 1.8, 3, 11.9)), (36, 9, 3, (-13.5, 2.7, 4.5, 17.9))],
)
def test_one_poor_position_hides_no_turn_at_the_end(
    request_data, width, radius, into, inside, poor, accuracy, back
):
    _driven(request_data, 12, 1, 0)
    pass_ = _off_in_a_turn(width, radius, into, 1, back=back)
    pass_["samples"][-1 - poor if back else poor]["accuracy_m"] = accuracy
    request_data["targets"] = [dict(zone_id="inside", rate=210, ring=_box(*inside))]
    result, verdicts = _compared(request_data, [pass_], ("inside",))
    assert verdicts == (None,)
    assert result["zones"]["inside"]["record_complete"] is True


@pytest.mark.parametrize(
    ("poor", "accuracy"), [(0, 5.0), (0, 0.9), (20, 0.9), (42, 0.9), (45, 0.3)]
)
def test_one_poor_position_hides_no_corner(request_data, poor, accuracy):
    """Not even one so poor that it is no record: it was taken before the work began."""
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, pi / 4)
    pass_["samples"][poor] |= dict(accuracy_m=accuracy, active=poor > 0)
    request_data["targets"] = [dict(zone_id="inside", rate=210, ring=_box(-6, 4, 1, 11))]
    result, verdicts = _compared(request_data, [pass_], ("inside",))
    assert verdicts == (None,)
    assert result["zones"]["inside"]["record_complete"] is True


def test_a_poor_position_on_straight_ground_is_no_turn(request_data):
    """It lies beside the line by no more than it says itself."""
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, 0)
    x, y = pass_["samples"][20]["xy"]
    pass_["samples"][20] |= dict(xy=(x, y + 0.5), accuracy_m=0.5)
    request_data["targets"] = [dict(zone_id="inside", rate=210, ring=_box(-38, 30, -11, 11))]
    result, _ = _compared(request_data, [pass_], ("inside",))
    assert result["zones"]["inside"]["turned_m2"] == 0


def test_work_that_ends_turning_on_the_spot_is_not_called_even(request_data):
    """The boom of a machine turning on the spot swings back far over what it did."""
    _driven(request_data, 12, 1, 0)
    pass_ = _off_in_a_turn(24, 0.6, 0.6, 0.5)
    request_data["targets"] = [dict(zone_id="inside", rate=210, ring=_box(-8.5, -6.5, 8, 10))]
    _, verdicts = _compared(request_data, [pass_], ("inside",))
    assert verdicts == (None,)


def _unseen(result):
    told = result["comparison"]["limitations"]
    return [x.split(":")[1] for x in told if x.startswith("turn_at_an_end_not_visible:")]


@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize(
    ("accuracy", "verdict", "unseen"),
    [(0.02, None, []), (0.2, True, ["end"]), (0.9, True, ["end"])],
)
def test_an_end_whose_positions_hide_a_turn_says_so(request_data, accuracy, verdict, unseen, back):
    """Two metres into the turn a fifth of the zone is wrong, and the end lies 0.33 m aside."""
    _driven(request_data, 12, 1, 0)
    pass_ = _off_in_a_turn(24, 6, 2, 1, back=back, accuracy=accuracy)
    request_data["targets"] = [
        dict(zone_id="end", rate=210, ring=_box(-9, 1.8, 3, 11.9)),
        dict(zone_id="way", rate=210, ring=_box(-20, -14, -9, 9)),
    ]
    result, verdicts = _compared(request_data, [pass_], ("end", "way"))
    assert verdicts == (verdict, True)
    assert _unseen(result) == unseen
    assert result["zones"]["way"]["turn_unseen_m2"] == 0


def test_a_run_of_two_positions_says_that_a_turn_would_not_show(request_data):
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, 0)
    pass_["samples"] = pass_["samples"][:2]
    request_data["targets"] = [dict(zone_id="z", rate=210, ring=_box(-39.9, -39.1, -9, 9))]
    result, verdicts = _compared(request_data, [pass_])
    assert verdicts == (True,) and _unseen(result) == ["z"]


@pytest.mark.parametrize(
    ("accuracy", "metres"),
    [(0.02, 2), (0.2, 5), (0.9, 11), (3, 12)],  # never beyond the half width that swings
)
def test_the_less_sure_the_positions_the_more_of_the_end_is_unseen(accuracy, metres):
    """How far a 24 m boom goes on before a turn about its inner end leaves three times the doubt
    of a line through positions a metre apart."""
    path = LineString([(x, 0) for x in range(41)])
    turned, unseen = fv_equipment._turns(path, [accuracy] * 41, 24, 0.05)
    assert turned == []
    assert [ground for _, ground in unseen] == [pytest.approx(metres * 12)] * 2


def test_three_positions_are_enough_to_see_a_turn():
    path = LineString([(-15, 0), (0, 0), (0, 15)])
    [ground], _ = fv_equipment._turns(path, [0.02] * 3, 12, 0.05)
    assert ground.contains(path.interpolate(15)) and ground.area > 100


def test_the_bend_that_counts_is_the_tolerance_itself(request_data, monkeypatch):
    limits, turns = [], fv_equipment._turns
    monkeypatch.setattr(
        fv_equipment, "_turns", lambda *a: limits.append(a[-1]) or turns(*a), raising=True
    )
    passes = [_pass("p", 0, 10, 10, 210)]
    _compared(request_data, passes)
    for tolerance in (2, 20):  # and never more than 5 %, however loose the tolerance
        request_data["comparison"]["tolerance_pct"] = tolerance
        analyse_equipment(request_data)
    assert limits == [0.05, 0.02, 0.05]


def test_the_zones_with_an_unseen_turn_are_told_in_order(request_data):
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, 0)
    pass_["samples"] = pass_["samples"][:2]
    names = [f"z{i:02}" for i in range(11)]
    request_data["targets"] = [
        dict(zone_id=name, rate=210, ring=_box(-39.9, -39.1, 2 * i - 11, 2 * i - 9))
        for i, name in enumerate(names)
    ]
    result, _ = _compared(request_data, [pass_], names)
    assert _unseen(result) == names


def test_both_ends_of_a_run_of_two_positions_may_hide_a_turn(request_data):
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, 0)
    pass_["samples"] = pass_["samples"][:2]
    (x0, _), (x1, _) = (sample["xy"] for sample in pass_["samples"])
    middle, reach = (x0 + x1) / 2 - 500200, 14
    request_data["targets"] = [
        dict(zone_id="first", rate=210, ring=_box(middle - reach, middle, -12, 12)),
        dict(zone_id="last", rate=210, ring=_box(middle, middle + reach, -12, 12)),
    ]
    zones = _compared(request_data, [pass_], ("first", "last"))[0]["zones"]
    unseen = [zones[zid]["turn_unseen_m2"] for zid in ("first", "last")]
    assert unseen == [pytest.approx(144, rel=0.01)] * 2


def test_what_may_be_unseen_is_added_to_what_is_seen_to_be_off_target(request_data):
    """Neither the ground left out nor the ends of the runs reach the tolerance alone."""
    passes = _driven(request_data, 24, 1, 0.02, passes=8)
    whole = request_data["targets"][0]["ring"]
    x1 = max(x for x, _ in whole)

    def judged(more):
        ring = [[x + more if x == x1 else x, y] for x, y in whole]
        request_data["targets"] = [dict(zone_id="z", rate=210, ring=ring)]
        result, verdicts = _compared(request_data, passes)
        zone = result["zones"]["z"]
        shares = [zone[k] / zone["target_m2"] for k in ("off_target_m2", "turn_unseen_m2")]
        return verdicts, _unseen(result), shares

    length = x1 - min(x for x, _ in whole)
    assert judged(0)[:2] == ((True,), [])
    verdicts, unseen, (off, hidden) = judged(length * 0.065)
    assert verdicts == (True,) and unseen == ["z"], (off, hidden)
    assert off < 0.05 and hidden < 0.05 < off + hidden


@pytest.mark.parametrize(("width", "noise"), [(3, 0.02), (6, 0.1), (12, 0.05), (24, 0.02)])
def test_a_whole_field_is_not_warned_of_the_ends_of_its_runs(request_data, width, noise):
    result, verdicts = _compared(request_data, _driven(request_data, width, 1, noise, passes=8))
    assert verdicts == (True,) and _unseen(result) == []
    assert result["zones"]["z"]["turn_unseen_m2"] > 0


def test_an_end_is_judged_by_all_its_positions_and_not_by_the_last_alone(request_data):
    """The last one lies on the line of the way before the turn, by a poor fix that says so."""
    _driven(request_data, 12, 1, 0)
    pass_ = _off_in_a_turn(24, 6, 3, 0.5)
    last = pass_["samples"][-1]
    last |= dict(xy=(last["xy"][0], 1100.0), accuracy_m=0.9)
    request_data["targets"] = [dict(zone_id="end", rate=210, ring=_box(-9, 1.8, 3, 11.9))]
    result, verdicts = _compared(request_data, [pass_], ("end",))
    assert verdicts == (None,) and result["zones"]["end"]["turned_m2"] > 50


@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize("place", [0, 2])
def test_a_poor_position_on_the_way_is_no_turn_at_the_end(request_data, back, place):
    """Each position keeps its own accuracy when the run is looked at from its other end."""
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, 0)
    end = pass_["samples"][-1 - place if back else place]
    end |= dict(xy=(end["xy"][0], end["xy"][1] + 0.9), accuracy_m=0.9)
    request_data["targets"] = [dict(zone_id="inside", rate=210, ring=_box(-38, 38, -11, 11))]
    result, _ = _compared(request_data, [pass_], ("inside",))
    assert result["zones"]["inside"]["turned_m2"] == 0


@pytest.mark.parametrize(
    ("width", "spacing", "noise"),
    [
        (3, 1.5, 0.02),
        (4, 1.5, 0.03),
        (4.5, 1.5, 0.05),
        (6, 1.5, 0.05),
        (8, 1.5, 0.05),
        (12, 1, 0.1),
    ],
)
def test_a_narrow_machine_on_straight_ground_does_not_turn_by_its_positions(
    request_data, width, spacing, noise
):
    """A few centimetres beside the line swing a short way more than a wide machine's."""
    tracks = _driven(request_data, width, spacing, noise, passes=6)
    for track in tracks:
        track["samples"][0]["accuracy_m"] = 0.0  # one sure position does not make the others so
    result, verdicts = _compared(request_data, tracks)
    assert verdicts == (True,)
    assert result["zones"]["z"]["turned_m2"] == 0


def test_a_narrow_machine_on_a_curve_is_seen_over_a_longer_way(request_data):
    """Within its own width the noise hides the bend; over a few widths nothing does."""
    tracks = _driven(request_data, 6, 1, 0.05, passes=1, radius=40)
    zone = _compared(request_data, tracks)[0]["zones"]["z"]
    assert zone["turned_m2"] > 0.8 * zone["target_m2"]


def test_a_bend_too_slight_for_a_narrow_machine_is_none_over_a_longer_way(request_data):
    """On 200 m the ends of a 6 m boom differ by 3 %, however long the way it is looked at."""
    tracks = _driven(request_data, 6, 1, 0.05, radius=200)
    result, verdicts = _compared(request_data, tracks)
    assert verdicts == (True,) and result["zones"]["z"]["turned_m2"] == 0


def test_a_tolerance_stricter_than_the_bend_is_kept(request_data):
    """On 260 m a 24 m boom lays 4.6 % less at its outer end: even within 5 %, not within 2 %."""
    tracks = _driven(request_data, 24, 1, 0, passes=1, radius=260)
    result, verdicts = _compared(request_data, tracks)
    assert verdicts == (True,) and result["zones"]["z"]["turned_m2"] == 0
    request_data["comparison"]["tolerance_pct"] = 2
    result = analyse_equipment(request_data)
    assert result["comparison"]["zone_rates_within_tolerance"]["z"] is None


def test_a_curve_leaves_no_verdict_but_a_missing_pass_on_it_does(request_data):
    """The outer end of a 24 m boom on a curve of 60 m lays far less than the inner one."""
    tracks = _driven(deepcopy(request_data), 24, 1, 0.02, radius=60)
    _driven(request_data, 24, 1, 0.02, radius=60)
    result, verdicts = _compared(deepcopy(request_data), tracks)
    assert verdicts == (None,)
    assert result["zones"]["z"]["turned_m2"] > 0.5 * result["zones"]["z"]["target_m2"]
    straight = _driven(request_data, 12, 1, 0.02, passes=4)
    del straight[1]
    assert _compared(request_data, straight)[1] == (False,)


def test_a_corner_too_sharp_for_one_heading_is_no_judged_unevenness(request_data):
    """Its drawn strips cross each other: that shows a turn, not what the ground received."""
    _driven(request_data, 12, 1, 0)
    request_data["targets"] = [dict(zone_id="z", rate=210, ring=_box(-5, -1, 2, 6))]
    result, verdicts = _compared(request_data, [_corner(24, pi * 75 / 180)])
    assert verdicts == (None,)
    zone = result["zones"]["z"]
    assert zone["off_target_m2"] == 0 and zone["turned_m2"] == pytest.approx(16)


def test_the_whole_of_a_gentle_curve_is_a_turn(request_data):
    """Two metres between positions on a curve of 120 m leave no ground between its turns."""
    tracks = _driven(request_data, 24, 2, 0, passes=1, radius=120)
    result = _compared(request_data, tracks)[0]
    assert result["zones"]["z"]["turned_m2"] == pytest.approx(
        result["zones"]["z"]["target_m2"], rel=0.01
    )


def test_a_little_turned_ground_counts_with_what_is_off_its_target(request_data):
    """Neither alone exceeds the tolerance; together they leave no room for a verdict."""
    _driven(request_data, 12, 1, 0)
    pass_ = _corner(24, pi / 4)
    corner = analyse_equipment(
        request_data
        | {
            "passes": [pass_ | {"scope": request_data["scope"]}],
            "targets": [dict(zone_id="z", rate=210, ring=_box(-38, 0, -10, 10))],
        }
    )["zones"]["z"]
    assert 0 < corner["turned_m2"]
    x = -corner["turned_m2"] / 20  # where the turned ground begins
    for beyond, verdict in ((0, True), (0.7, None)):
        ring = _box(x - 19.4, x + 0.6, -10, 12 + beyond)
        request_data["targets"] = [dict(zone_id="z", rate=210, ring=ring)]
        assert _compared(deepcopy(request_data), [pass_])[1] == (verdict,)


@pytest.mark.parametrize("noise", [0.0, 0.01])
def test_a_machine_that_only_seems_to_move_is_standing(request_data, noise):
    """A receiver at rest wanders by a centimetre: no metre of ground is covered by that."""
    _driven(request_data, 12, 1, 0)
    rng = random.Random(3)
    track = _corner(12, 0)
    away = datetime(2026, 1, 2, tzinfo=UTC)
    here = track["samples"][40]["xy"]
    rest = [
        track["samples"][40]
        | dict(sample_id=f"r{i}", xy=(here[0] + rng.gauss(0, noise), here[1] + rng.gauss(0, noise)))
        for i in range(8)
    ]
    track["samples"] = track["samples"][:41] + rest + track["samples"][41:]
    for i, sample in enumerate(track["samples"]):
        sample["observed_at"] = (away + timedelta(seconds=i * 0.5)).isoformat()
        sample["accuracy_m"] = 0.05
    request_data["targets"] = [
        dict(zone_id="z", rate=210, ring=_box(-3, 3, -5, 5)),
        dict(zone_id="far", rate=210, ring=_box(-30, -20, -5, 5)),
    ]
    result, verdicts = _compared(deepcopy(request_data), [track], ("z", "far"))
    assert verdicts == (None, True) and result["passes"]["p"]["has_gaps"]
    # Switched off while it stood, it applied nothing there, also when switched on just before
    # it leaves.
    for sample in track["samples"][40:47]:
        sample["active"] = False
    assert _compared(request_data, [track], ("z", "far"))[1] == (True, True)


def test_a_machine_that_creeps_within_its_accuracy_is_standing_all_along(request_data):
    """A centimetre a second for ten seconds: at no moment is it known to have moved in time."""
    _driven(request_data, 12, 1, 0)
    track = _corner(12, 0)
    track["samples"] = [
        s | dict(xy=(500200 + i * 0.005, 1100), accuracy_m=0.05)
        for i, s in enumerate(track["samples"][:21])
    ]
    request_data["passes"] = [track | {"scope": request_data["scope"]}]
    rows = analyse_equipment(request_data)["passes"]["p"]["segments"]
    standing = [row.get("status") == "stationary" for row in rows]
    assert not any(standing[:4]) and all(standing[4:]) and len(rows) == 20


def test_a_line_that_shifts_in_a_gap_keeps_its_own_heading(request_data):
    """Neither side of the gap takes its heading from the ground nobody recorded."""
    _driven(request_data, 12, 1, 0)
    way = [(500100 + i, 1100) for i in range(21)] + [(500130 + i, 1105) for i in range(21)]
    pass_ = _corner(12, 0)
    start = datetime(2026, 1, 2, tzinfo=UTC)
    pass_["samples"] = [
        s
        | dict(xy=xy, observed_at=(start + timedelta(seconds=i * 0.5 + 60 * (i > 20))).isoformat())
        for i, (s, xy) in enumerate(zip(pass_["samples"], way, strict=False))
    ]
    request_data["passes"] = [pass_ | {"scope": request_data["scope"]}]
    result = analyse_equipment(request_data)["passes"]["p"]
    assert result["has_gaps"] and result["covered_m2"] == pytest.approx(2 * 20 * 12)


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
    [
        "sum",
        "duplicate",
        "missing",
        "master",
        "aggregate",
        "inactive_rate",
        "no_layout",
        "unknown",
        "part",
    ],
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
    elif bad == "part":
        del sample["section_states"]["left"]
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


def test_sections_are_judged_with_the_same_record_as_a_whole_boom(request_data):
    """Comparison, clip, gaps and noise of the positions, with the parts of the boom apart."""

    def boom(name, left, right, **rest):
        track = _pass(name, 0, 10, 10, 210) | rest
        track["sections"] = [
            {"section_id": "right", "width_m": 4},
            {"section_id": "left", "width_m": 6},
        ]
        states = {
            side: {"active": rate is not None, "measured_rate": rate}
            for side, rate in (("left", left), ("right", right))
        }
        del track["samples"][0]["measured_rate"]
        track["samples"][0]["section_states"] = states
        return track

    def told(*passes):
        result, verdicts = _compared(deepcopy(request_data), list(passes))
        return result["zones"]["z"], verdicts[0]

    zone, verdict = told(boom("p", 210, 210))
    assert verdict and zone["repeated_m2"] == pytest.approx(0)
    # Both parts of a boom are over the zone: its mean is right and neither half is.
    zone, verdict = told(boom("p", 140, 315))
    assert zone["mean_rate_over_zone"] == pytest.approx(210) and verdict is False
    assert zone["off_target_m2"] == pytest.approx(100)
    # One part switched off leaves its strip untreated; another pass of that part completes it.
    zone, verdict = told(boom("p", 210, None))
    assert verdict is False and zone["uncovered_m2"] == pytest.approx(40)
    zone, verdict = told(boom("p", 210, None), boom("q", None, 210))
    assert verdict and zone["repeated_m2"] == pytest.approx(0)
    # A clip leaves out what the working part did; the part switched off did nothing there.
    beside = [dict(zone_id="z", rate=210, ring=[[500000 + x, 1000 + y] for x, y in RIGHT])]
    request_data["targets"] = beside
    whole = _pass("p", 0, 10, 10, 210)
    assert told(whole, boom("q", 210, None, clip_m=(0, 1e-3)))[1] is True
    assert told(whole, boom("q", None, 210, clip_m=(0, 1e-3)))[1] is None


RIGHT = [(0, 0), (10, 0), (10, 4), (0, 4), (0, 0)]


def test_parts_of_a_boom_meet_between_noisy_positions(request_data):
    request_data["yield_points"] = {}
    track = _pass("p", 0, 10, 10, *[210] * 5, scope=request_data["scope"])
    for i, sample in enumerate(track["samples"]):
        sample["xy"][1] += 0.05 * (-1) ** i
    track["sections"] = [{"section_id": str(i), "width_m": 2.5} for i in range(4)]
    for sample in track["samples"][:-1]:
        del sample["measured_rate"]
        sample["section_states"] = {
            str(i): {"active": True, "measured_rate": 210} for i in range(4)
        }
    result = analyse_equipment(request_data | {"passes": [track]})
    assert result["repeated_traversal_m2"] < 1e-6
    apart = {k: v for k, v in track.items() if k != "sections"}
    apart["samples"] = [
        {k: v for k, v in s.items() if k != "section_states"} | {"measured_rate": 210}
        for s in track["samples"]
    ]
    whole = analyse_equipment(request_data | {"passes": [apart]})
    assert result["covered_m2"] == pytest.approx(whole["covered_m2"])


def test_ground_outside_the_field_is_that_of_every_part(request_data):
    track = sectional(request_data)
    for sample in track["samples"]:
        sample["xy"] = [sample["xy"][0], 1000]
    track["sections"] = [
        {"section_id": "right", "width_m": 1},
        {"section_id": "left", "width_m": 3},
    ]
    rows = analyse_equipment(request_data)["passes"]["p"]["segments"]
    # The right metre lies outside, and one of the three on the left.
    assert [r["outside_m2"] for r in rows] == [pytest.approx(5 * 2)] * 2
    assert [s["covered_m2"] for s in rows[0]["sections"]] == [0, pytest.approx(10)]


@pytest.mark.parametrize("heading", [0.0, 0.9, 2.5, 4.0])
def test_a_clipped_step_of_a_tight_turn_keeps_its_place(request_data, heading):
    """Where no heading spans the boom, the strip is square to its own step and starts at the clip."""
    _driven(request_data, 12, 1, 0)
    track = _pass("p", 0, 10, 4, 210, 210, scope=request_data["scope"], clip_m=(1.0, 9.0))
    x, y = cos(heading), sin(heading)
    way = [(0, 0), (5 * x, 5 * y), (5 * x - 5 * y, 5 * y + 5 * x)]
    for sample, (east, north) in zip(track["samples"], way, strict=True):
        sample["xy"] = [500200 + east, 1100 + north]
    row = analyse_equipment(request_data | {"passes": [track]})["passes"]["p"]["segments"][0]
    strip = Polygon(row["geometry"]["coordinates"][0])
    middle = Polygon(
        [
            (500200 + a * x - b * y, 1100 + a * y + b * x)
            for a, b in ((1, -2), (5, -2), (5, 2), (1, 2))
        ]
    )
    assert strip.symmetric_difference(middle).area < 0.5


def test_a_moment_of_standing_is_listed_with_its_fuel(request_data):
    samples = request_data["passes"][0]["samples"]
    samples[1]["xy"] = samples[0]["xy"]
    result = analyse_equipment(request_data)["passes"]["p"]
    assert [s["status"] for s in result["segments"]] == ["stationary", "observed"]
    assert result["segments"][0]["source_interval_fuel_l"] == samples[0]["fuel_l"]
    assert result["has_gaps"] is False


def test_a_part_of_a_boom_too_narrow_to_measure_is_refused(request_data):
    track = sectional(request_data)
    track["sections"] = [
        {"section_id": "right", "width_m": 1e-6},
        {"section_id": "left", "width_m": 4 - 1e-6},
    ]
    with pytest.raises(ValueError, match="unresolvable section width"):
        analyse_equipment(request_data)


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


def _second_pass(first, start, end, *, meter_id="F", seconds=3):
    second = deepcopy(first)
    second["pass_id"] = "q"
    for i, sample in enumerate(second["samples"]):
        sample["sample_id"] += "-q"
        sample["observed_at"] = f"2026-01-02T00:00:0{i + seconds}Z"
    second["meters"] = {
        "fuel_l": dict(
            meter_id=meter_id, first_sample_id="0-q", last_sample_id="2-q", start=start, end=end
        )
    }
    return second


@pytest.mark.parametrize("turned_round", [False, True])
@pytest.mark.parametrize(
    ("start", "end", "other", "refused"),
    [
        (13, 16, {}, False),
        (20, 23, {}, False),
        (12.9, 15.9, {}, True),
        (9, 12, {}, True),
        (9, 12, {"meter_id": "G"}, False),
        # The last fix of one pass is the first of the next: one moment has one reading.
        (13, 16, {"seconds": 2}, False),
        (14, 17, {"seconds": 2}, True),
    ],
)
def test_one_meter_never_runs_back_between_passes(
    request_data, start, end, other, refused, turned_round
):
    first = metered_pass(request_data)
    passes = [first, _second_pass(first, start, end, **other)]
    request_data["passes"] = passes[::-1] if turned_round else passes
    if refused:
        with pytest.raises(ValueError, match="meter readings run back or differ between passes"):
            analyse_equipment(request_data)
        return
    result = analyse_equipment(request_data)["passes"]
    assert {row["consumption"]["fuel_l"]["status"] for row in result.values()} == {"match"}


def test_fuel_and_energy_of_one_meter_name_are_two_meters(request_data):
    first = metered_pass(request_data)
    first["meters"]["energy_kwh"].update(meter_id="F", start=1, end=1.3)
    request_data["passes"].append(_second_pass(first, 13, 16))
    assert analyse_equipment(request_data)["passes"]["q"]["consumption"]["fuel_l"]["status"] == (
        "match"
    )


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


def test_geometry_and_interrupted_task_are_bound_to_dose(request_data):
    passes = [_pass("p", 0, 10, 5, 210, y=1002.5), _pass("q", 0, 10, 5, 210, y=1007.5)]
    before, _ = _compared(request_data, passes)
    passes[1] = _pass("q", 0, 10, 5, 210, y=1006.5)
    after, _ = _compared(request_data, passes)
    assert before["comparison"]["as_applied_digest"] != after["comparison"]["as_applied_digest"]
    assert before["comparison"]["pass_coverage"]["uncovered_m2"] == 0
    assert after["comparison"]["pass_coverage"]["uncovered_m2"] == 10
    assert after["comparison"]["pass_coverage"]["repeated_traversal_m2"] == 10
    events = [
        dict(task_id="o", state=s, observed_at=f"2026-01-02T00:00:0{i}Z")
        for i, s in enumerate(("started", "interrupted", "resumed", "completed"))
    ]
    request_data["comparison"]["receipt"]["task_events"] = events
    completed = analyse_equipment(request_data)["comparison"]
    assert completed["task"]["state"] == "completed"
    assert completed["as_applied_digest"] != after["comparison"]["as_applied_digest"]
    assert not completed["outcome_eligible"]
    events[2]["task_id"] = "other"
    with pytest.raises(ValueError, match="task"):
        analyse_equipment(request_data)
    events[2]["task_id"] = "o"
    events.pop(2)
    with pytest.raises(ValueError, match="task"):
        analyse_equipment(request_data)
    events.pop()
    assert (
        "machine_task_not_completed" in analyse_equipment(request_data)["comparison"]["limitations"]
    )


def test_interrupted_work_is_never_counted_as_active(request_data):
    track = _pass("p", 0, 10, 5, 210)
    _compared(request_data, [track])
    receipt = request_data["comparison"]["receipt"]
    receipt["task_events"] = [
        dict(task_id="o", state=s, observed_at=f"2026-01-02T00:00:0{stamp}Z")
        for s, stamp in (
            ("started", "0"),
            ("interrupted", "0.5"),
            ("resumed", "0.9"),
            ("completed", "1"),
        )
    ]
    with pytest.raises(ValueError, match="running task"):
        analyse_equipment(request_data)


def test_separate_depth_and_speed_measurements(request_data):
    track = _pass("p", 0, 10, 5, 210, 210)
    _compared(request_data, [track])
    request_data.update(depth_cm=dict(minimum=3, maximum=5), speed_m_s=dict(minimum=1, maximum=2))
    track["samples"][0].update(depth_cm=3, speed_m_s=2)
    result = analyse_equipment(request_data)["comparison"]
    assert result["operating_quality"]["depth_cm"]["within_limits"] is None
    assert result["operating_quality"]["speed_m_s"]["missing_intervals"] == 1
    track["samples"][1].update(depth_cm=5, speed_m_s=2.1)
    complete = analyse_equipment(request_data)["comparison"]
    assert complete["as_applied_digest"] != result["as_applied_digest"]
    assert complete["operating_quality"]["depth_cm"]["within_limits"] is True
    assert complete["operating_quality"]["speed_m_s"]["within_limits"] is False
    request_data["speed_m_s"]["maximum"] = 0.3
    with pytest.raises(ValueError, match="range"):
        analyse_equipment(request_data)
