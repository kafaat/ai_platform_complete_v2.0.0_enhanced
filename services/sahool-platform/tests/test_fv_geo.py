"""Synthetic owner-authorised snapshots. No external farm authority assumed."""

import sqlite3

import pytest

from scripts.ops.fv_geo import HarvestReview

pytestmark = pytest.mark.unit


def box(x, y, d):
    return [[x, y], [x + d, y], [x + d, y + d], [x, y + d], [x, y]]


@pytest.fixture
def scope():
    return dict(
        tenant_id="t",
        original_field="a",
        registry=[
            dict(
                tenant_id="t",
                field_id=key,
                season_id=key + "-26",
                revision="v1",
                geometry={"type": "Polygon", "coordinates": [box(x, 15, 0.01)]},
            )
            for key, x in [("a", 44), ("b", 44.01)]
        ],
        request=dict(
            source_name="monitor",
            season_id="a-26",
            source_format="csv",
            idempotency_key="r1",
            payload="longitude,latitude,yield_kg_ha\n44.002,15.004,2000\n44.012,15.006,1200",
        ),
    )


def test_review_and_replay(scope, tmp_path):
    job = HarvestReview(**scope)
    preview = job.preview()
    assert [r["status"] for r in preview["assignments"]] == ["retain", "move"]
    assert preview["fields"]["b"]["season_id"] == "b-26"
    args = dict(
        expected=preview["preview_sha256"], operator="operator", reason="wrong active field"
    )
    path = tmp_path / "reviews.sqlite"
    db = sqlite3.connect(path)
    first = job.review(db, **args)
    assert not first["replayed"] and not first["audit"]["production_applied"]
    db.close()
    with sqlite3.connect(path) as db:
        assert job.review(db, **args) == {**first, "replayed": True}
        with pytest.raises(ValueError, match="already reviewed"):
            job.review(db, **{**args, "reason": "other"})
        scope["registry"][1]["revision"] = "v2"
        with pytest.raises(ValueError, match="stale"):
            HarvestReview(**scope).review(db, **args)
        assert db.execute("SELECT COUNT(*) FROM fv_reviews").fetchone()[0] == 1
    db.close()


@pytest.mark.parametrize("x,expected", [(44.01, "ambiguous"), (45, "outside")])
def test_unresolved_rejects_complete_batch(scope, x, expected):
    scope["request"]["payload"] += f"\n{x},15.003,1000"
    job = HarvestReview(**scope)
    plan = job.preview()
    assert plan["blocked"] and plan["assignments"][-1]["status"] == expected
    with pytest.raises(ValueError, match="unresolved"):
        job.review(None, expected=plan["preview_sha256"], operator="user", reason="move")


def test_foreign_registry_or_season(scope):
    scope["registry"][0]["tenant_id"] = "other"
    with pytest.raises(ValueError, match="foreign"):
        HarvestReview(**scope)
    scope["registry"][0]["tenant_id"] = "t"
    scope["request"]["season_id"] = "b-26"
    with pytest.raises(ValueError, match="season"):
        HarvestReview(**scope)


def test_clip_hole_and_point_mean(scope):
    job = HarvestReview(**scope)
    poly = {"type": "Polygon", "coordinates": [box(43.99, 14.99, 0.04)]}
    result = job.report("a", region=poly)
    assert result["point_mean_kg_ha"] == 2000 and result["measured_area_ha"] is None
    poly["coordinates"].append(box(44.001, 15.003, 0.002))
    cut = job.report("a", region=poly)
    assert cut["approx_area_ha"] < result["approx_area_ha"]
    assert cut["point_mean_kg_ha"] is None


def test_pivot_and_sector(scope):
    job = HarvestReview(**scope)
    pivot = dict(center_lon=44.005, center_lat=15.005, radius_m=400)
    full = job.report("a", pivot=pivot)
    sector = job.report("a", pivot={**pivot, "start_angle_deg": 0, "end_angle_deg": 90})
    assert full["approx_area_ha"] == pytest.approx(50.27, rel=0.01)
    assert sector["approx_area_ha"] == pytest.approx(12.57, rel=0.01)
    assert full["measured_points"] == 1 and not sector["measured_points"]


def test_zero_pending_is_not_yield(scope):
    scope["request"]["payload"] = (
        "longitude,latitude,yield_kg_ha,zero_yield_observed,zero_yield_evidence_id\n"
        "44.002,15.004,0,true,e1"
    )
    result = HarvestReview(**scope).report("a", region=scope["registry"][0]["geometry"])
    assert result["point_mean_kg_ha"] is None and result["pending_zero"] == 1


def test_no_overlapping_or_mutable_shape(scope):
    job = HarvestReview(**scope)
    with pytest.raises(ValueError, match="no field overlap"):
        job.report("a", region=scope["registry"][1]["geometry"])
    with pytest.raises(ValueError, match="open boundary"):
        job.report("a", region={"type": "Polygon", "coordinates": [box(44, 15, 0.01)[:-1]]})


def test_scouting_draft_retained_only(scope):
    job = HarvestReview(**scope)
    report = job.report("a", region=scope["registry"][0]["geometry"], scout_below=2300)
    draft = report["scout_draft"]
    assert not draft["persisted"] and draft["pin"]["lng"] == 44.002
    assert draft["pin"]["issue_category"] == "other"
    assert (
        job.report("b", region=scope["registry"][1]["geometry"], scout_below=2300)["scout_draft"]
        is None
    )
    with pytest.raises(ValueError, match="threshold"):
        job.report("a", region=scope["registry"][0]["geometry"], scout_below=float("nan"))


@pytest.mark.parametrize("column", ["tenant_id", "field_id", "season_id"])
def test_foreign_source_not_reassigned(scope, column):
    scope["request"]["payload"] = (
        f"longitude,latitude,yield_kg_ha,{column}\n44.012,15.006,1200,other"
    )
    with pytest.raises(ValueError, match="scope"):
        HarvestReview(**scope)


@pytest.mark.parametrize("level", [0, 1, 2])
def test_foreign_crs_not_reassigned(scope, level):
    geometry = dict(type="Point", coordinates=[44.012, 15.006])
    feature = dict(type="Feature", geometry=geometry, properties=dict(yield_kg_ha=1200))
    doc = dict(type="FeatureCollection", features=[feature])
    [doc, feature, geometry][level]["crs"] = {"type": "name", "properties": {"name": "EPSG:3857"}}
    scope["request"].update(source_format="geojson", payload=doc)
    with pytest.raises(ValueError, match="EPSG:4326"):
        HarvestReview(**scope)


def test_recalculate_and_withdraw_overlay(scope, tmp_path):
    job = HarvestReview(**scope)
    original = job.batch.model_dump()
    plan = job.preview()
    assert plan["before"]["a"]["point_mean_kg_ha"] == 1600
    assert plan["proposed"]["b"]["point_mean_kg_ha"] == 1200
    assert plan["proposed"]["a"]["measured_points"] == 1
    args = dict(expected=plan["preview_sha256"], operator="u", reason="fix")
    path = tmp_path / "audit.sqlite"
    with sqlite3.connect(path) as db:
        with pytest.raises(ValueError, match="no matching"):
            job.withdraw(db, **args)
        job.review(db, **args)
        undo = job.withdraw(db, **args)
        assert not undo["replayed"]
        assert undo["audit"]["restored"] == plan["before"]
        assert not undo["audit"]["production_applied"]
    db.close()
    with sqlite3.connect(path) as db:
        assert job.withdraw(db, **args) == {**undo, "replayed": True}
        with pytest.raises(ValueError, match="differently"):
            job.withdraw(db, **{**args, "operator": "v"})
        with pytest.raises(ValueError, match="withdrawn"):
            job.review(db, **args)
        assert db.execute("SELECT COUNT(*) FROM fv_reviews").fetchone()[0] == 1
    db.close()
    assert original == job.batch.model_dump()


def test_accuracy_and_overlap_block_moves(scope):
    scope["request"]["payload"] = (
        "longitude,latitude,yield_kg_ha,accuracy_m\n44.010001,15.003,1200,1"
    )
    plan = HarvestReview(**scope).preview()
    assert plan["blocked"] and plan["proposed"] is None
    assert plan["assignments"][0]["destination"] is None
    scope["registry"][0]["geometry"]["coordinates"] = [box(44, 15, 0.015)]
    scope["request"]["payload"] = "longitude,latitude,yield_kg_ha\n44.012,15.003,1200"
    assert HarvestReview(**scope).preview()["blocked"]


@pytest.fixture
def track():
    sc = dict(
        tenant_id="t",
        field_id="a",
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
            accuracy_m=0.5,
        )
        for i, x in enumerate([5, 9.9, 10.1, 11, 9, 12, 13, 14])
    ]
    registry = [
        dict(scope={**sc, "field_id": k}, field_ring=box(x, 1000, 10))
        for k, x in [("a", 500000), ("b", 500010)]
    ]
    request = dict(
        scope=sc.copy(),
        field_ring=box(500000, 1000, 10),
        as_of="2026-01-02T00:00:08Z",
        max_gap_s=2,
        max_age_s=10,
        max_accuracy_m=1,
        crop="wheat",
        operation="seed",
        unit="seeds/ha",
        passes=[dict(scope=sc.copy(), pass_id="p", unit="seeds/ha", width_m=2, samples=samples)],
    )
    return dict(scope=sc, registry=registry, request=request)


def test_track_jitter_and_seed_crossing(track):
    from scripts.ops.fv_geo_track import preview_track

    plan = preview_track(**track)
    assert plan["status"] == "preview_only"
    p = plan["passes"]["p"]
    assert [r["status"] for r in p["positions"][1:3]] == ["ambiguous"] * 2
    assert p["suggested_field"] == "b"
    assert p["intervals"][4]["destination"] is None
    assert p["intervals"][-1]["destination"] == "b"
    assert track["request"]["scope"]["field_id"] == "a"
    assert plan == preview_track(**track)


@pytest.mark.parametrize("case", ["overlap", "stale", "inaccurate", "gap", "omitted", "duplicate"])
def test_track_no_switch(track, case):
    from scripts.ops.fv_geo_track import preview_track

    req = track["request"]
    samples = req["passes"][0]["samples"]
    if case == "overlap":
        track["registry"][0]["field_ring"] = req["field_ring"] = box(500000, 1000, 15)
    elif case == "stale":
        req["max_age_s"] = 0.5
    elif case == "inaccurate":
        samples[-2]["accuracy_m"] = 2
    elif case == "gap":
        req["max_gap_s"] = 0.75
    elif case == "omitted":
        track["registry"].pop()
    else:
        samples[-2]["sample_id"] = samples[0]["sample_id"]
        with pytest.raises(ValueError, match="duplicate"):
            preview_track(**track)
        return
    assert preview_track(**track)["passes"]["p"]["suggested_field"] is None


@pytest.mark.parametrize(
    "key", ["tenant_id", "crs", "machine_id", "operation_id", "boundary_version", "season_id"]
)
def test_track_scope(track, key):
    from scripts.ops.fv_geo_track import preview_track

    track["registry"][0]["scope"][key] = "EPSG:32639" if key == "crs" else "other"
    with pytest.raises(ValueError, match="scope"):
        preview_track(**track)


def test_track_stationary_noise(track):
    from scripts.ops.fv_geo_track import preview_track

    for sample, x in zip(
        track["request"]["passes"][0]["samples"][-3:], [12, 12.1, 11.9], strict=True
    ):
        sample["xy"][0] = 500000 + x
    assert preview_track(**track)["passes"]["p"]["suggested_field"] is None


def _track_of(track, places, width=2, sections=None, off=()):
    """The same request with other positions; the first field is the original one."""
    data = track["request"]["passes"][0]
    data["width_m"] = width
    base = data["samples"][0]
    data["samples"] = [
        {**base, "sample_id": str(i), "xy": list(xy), "observed_at": f"2026-01-02T00:00:0{i}Z"}
        for i, xy in enumerate(places)
    ]
    if sections:
        data["sections"] = [{"section_id": k, "width_m": w} for k, w in sections]
        for sample in data["samples"][:-1]:
            sample["section_states"] = {k: {"active": k not in off} for k, _ in sections}
    return track


@pytest.mark.parametrize(
    ("off", "status"), [((), "ambiguous"), (("right",), "retain"), (("left",), "ambiguous")]
)
def test_track_judges_the_working_part_of_the_boom_alone(track, off, status):
    """Going north 2 m inside the edge, the right half of a 6 m boom reaches the next field."""
    from scripts.ops.fv_geo_track import preview_track

    _track_of(
        track,
        [(500008, 1002), (500008, 1004), (500008, 1006)],
        width=6,
        sections=[("right", 3), ("left", 3)],
        off=off,
    )
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows] == [status] * 2


@pytest.mark.parametrize(("x", "status"), [(500006.4, "retain"), (500006.6, "ambiguous")])
def test_track_uses_the_whole_width(track, x, status):
    """Half of 6 m and the accuracy of 0.5 m together reach the edge at 500010 from 500006.5."""
    from scripts.ops.fv_geo_track import preview_track

    _track_of(track, [(x, 1002), (x, 1004), (x, 1006)], width=6)
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows] == [status] * 2


@pytest.mark.parametrize("x", [500003.4, 500006.4])
def test_track_looks_at_the_whole_length_of_an_interval(track, x):
    """Both fixes lie inside the original field; another is crossed early or late on the way."""
    from scripts.ops.fv_geo_track import preview_track

    track["registry"][1]["field_ring"] = box(x, 1005, 0.2)
    _track_of(track, [(500002, 1005.1), (500008, 1005.1), (500009, 1005.1)], width=0.2)
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    assert rows[0]["status"] == "ambiguous"


def test_track_looks_at_the_ground_outside_a_turn(track):
    """On a corner the outer end of the boom swings over ground beside neither straight way."""
    from scripts.ops.fv_geo_track import preview_track

    # East, then north: the corner is at (500005, 1003); the ground outside it lies south-east.
    way = [(500001, 1003), (500003, 1003), (500005, 1003), (500005, 1005), (500005, 1007)]
    track["registry"][1]["field_ring"] = box(500006.7, 1001.1, 0.2)
    rows = preview_track(**_track_of(track, way, width=4))["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows] == [
        "retain",
        "ambiguous",
        "ambiguous",
        "retain",
    ]
    track["registry"][1]["field_ring"] = box(500030, 1000, 5)
    rows = preview_track(**_track_of(track, way, width=1))["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows] == ["retain"] * 4


def _corner(before, after):
    """East, then north at (500005, 1003), by the given steps."""
    way = [(500005, 1003)]
    for step in reversed(before):
        way.insert(0, (way[0][0] - step, 1003))
    for step in after:
        way.append((500005, way[-1][1] + step))
    return way


@pytest.mark.parametrize(
    ("before", "after", "near"),
    [
        ([1] * 4, [1] * 4, slice(2, 6)),
        ([1] * 3, [4, 4], slice(1, 4)),
        ([4, 4], [1] * 3, slice(1, 4)),
    ],
    ids=["short steps", "longer after", "longer before"],
)
def test_track_finds_the_turn_whatever_the_steps(track, before, after, near):
    """The ground of a turn begins and ends within the two steps that meet there, and an interval
    that shares less than a metre of its way with it is in the turn all the same."""
    from scripts.ops.fv_geo_track import preview_track

    track["registry"][0]["field_ring"] = track["request"]["field_ring"] = box(499980, 980, 50)
    track["registry"][1]["field_ring"] = box(500006.2, 1001.6, 0.2)
    _track_of(track, _corner(before, after), width=4)
    for sample in track["request"]["passes"][0]["samples"]:
        sample["accuracy_m"] = 0.02
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    expected = ["retain"] * len(rows)
    expected[near] = ["ambiguous"] * len(expected[near])
    assert [row["status"] for row in rows] == expected


@pytest.mark.parametrize("before", [False, True], ids=["turn after", "turn before"])
def test_track_looks_at_the_turns_on_both_sides_of_an_interruption(track, before):
    from scripts.ops.fv_geo_track import preview_track

    track["registry"][0]["field_ring"] = track["request"]["field_ring"] = box(499980, 980, 50)
    track["registry"][1]["field_ring"] = box(500006.2, 1001.6, 0.2)
    turn, straight = _corner([2, 2], [2, 2]), [(499985, 1003), (499987, 1003)]
    way, resumed = (turn + straight, 5) if before else (straight + turn, 2)
    _track_of(track, way, width=4)
    for i, sample in enumerate(track["request"]["passes"][0]["samples"]):
        seconds = i + (2 if i >= resumed else 0)
        sample.update(accuracy_m=0.02, observed_at=f"2026-01-02T00:00:0{seconds}Z")
    track["request"]["as_of"] = "2026-01-02T00:00:09Z"
    track["request"]["max_gap_s"] = 1
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    turned = ["retain", "ambiguous", "ambiguous", "retain"]
    around = ["gap_or_inaccurate", "retain"] if before else ["retain", "gap_or_inaccurate"]
    assert [row["status"] for row in rows] == (turned + around if before else around + turned)


@pytest.mark.parametrize("poor", [0, 2])
def test_track_weighs_each_position_by_its_own_accuracy(track, poor):
    """One position half a metre aside, and sure to a metre only, is no turn: the field behind the
    boom there was not swept."""
    from scripts.ops.fv_geo_track import preview_track

    track["registry"][0]["field_ring"] = track["request"]["field_ring"] = box(499980, 980, 50)
    track["registry"][1]["field_ring"] = box([500002, 0, 500000][poor], 1000.2, 0.2)
    way = [(499999 + 2 * i, 1003 + (0.5 if i == poor else 0)) for i in range(7)]
    _track_of(track, way, width=4)
    for i, sample in enumerate(track["request"]["passes"][0]["samples"]):
        sample["accuracy_m"] = 1 if i == poor else 0.02
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows] == ["retain"] * 6


def test_track_hides_no_turn_behind_a_poor_position_elsewhere(track):
    from scripts.ops.fv_geo_track import preview_track

    track["registry"][0]["field_ring"] = track["request"]["field_ring"] = box(499980, 980, 50)
    track["registry"][1]["field_ring"] = box(500006.2, 1001.6, 0.2)
    _track_of(track, _corner([2] * 4, [2, 2]), width=4)
    for i, sample in enumerate(track["request"]["passes"][0]["samples"]):
        sample["accuracy_m"] = 1 if i == 0 else 0.02
    rows = preview_track(**track)["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows[2:]] == ["retain", "ambiguous", "ambiguous", "retain"]


def test_track_takes_no_noise_for_a_turn(track):
    """Positions sure to half a metre that waver by twenty centimetres go straight on: the boom
    did not swing over the ground behind the first of them, where another field ends 1.3 m off."""
    from scripts.ops.fv_geo_track import preview_track

    way = [(500005 + (0.2 if i % 2 else -0.2), 1001 + i) for i in range(6)]
    track["registry"][0]["field_ring"] = track["request"]["field_ring"] = box(499980, 980, 50)
    track["registry"][1]["field_ring"] = box(500002.5, 994.7, 5)
    rows = preview_track(**_track_of(track, way, width=4))["passes"]["p"]["intervals"]
    assert [row["status"] for row in rows] == ["retain"] * 5


def test_track_looks_at_the_turns_near_an_interval_alone(track, monkeypatch):
    """A pass may hold fifty thousand positions: every interval against every turn is too many."""
    from shapely.geometry import LineString, Polygon

    from scripts.ops import fv_geo_track

    count = 120
    data = track["request"]["passes"][0]
    data["samples"] = [
        {
            **data["samples"][0],
            "sample_id": str(i),
            "xy": [500005 + 3 * (-1) ** (i // 2), 1001 + 4 * i],
            "observed_at": f"2026-01-02T00:{i // 60:02}:{i % 60:02}Z",
        }
        for i in range(count)
    ]
    track["request"].update(as_of="2026-01-02T00:03:00Z", max_age_s=600)
    turns, looked_at = [], []
    find, meet = fv_geo_track._turned, Polygon.intersection

    def found(*args):
        turns.extend(find(*args))
        return turns

    def counted(ground, other, *args, **kwargs):
        looked_at.append(isinstance(other, LineString))
        return meet(ground, other, *args, **kwargs)

    monkeypatch.setattr(fv_geo_track, "_turned", found)
    monkeypatch.setattr(Polygon, "intersection", counted)
    fv_geo_track.preview_track(**track)
    assert len(turns) >= count / 3
    assert 0 < sum(looked_at) < 8 * count


def test_track_cli(track, tmp_path, monkeypatch, capsys):
    import json

    from scripts.ops.fv_geo_review import main

    request = tmp_path / "request.json"
    scope = tmp_path / "scope.json"
    request.write_text(json.dumps(track.pop("request")), encoding="utf-8")
    scope.write_text(json.dumps(track), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["fv_geo_review", "--scope", str(scope), "--request", str(request), "track"]
    )
    main()
    assert json.loads(capsys.readouterr().out)["passes"]["p"]["suggested_field"] == "b"


def test_accuracy_cannot_be_mapped_away(scope):
    scope["request"]["column_mapping"] = {"yield_kg_ha": "accuracy_m"}
    scope["request"]["payload"] = "longitude,latitude,accuracy_m\n44.010001,15.003,1200"
    with pytest.raises(ValueError, match="reserved"):
        HarvestReview(**scope)


@pytest.mark.parametrize("batch,point", [(100, 0.01), (0.01, 100)])
def test_accuracy_uses_widest_reported_uncertainty(scope, batch, point):
    scope["request"]["metadata"] = {"accuracy_m": batch}
    scope["request"]["payload"] = (
        f"longitude,latitude,yield_kg_ha,accuracy_m\n44.010001,15.003,1200,{point}"
    )
    plan = HarvestReview(**scope).preview()
    assert plan["blocked"] and plan["assignments"][0]["status"] == "ambiguous"


@pytest.mark.parametrize("accuracy", [-1, False, "NaN", None])
def test_bad_batch_accuracy_is_not_ignored(scope, accuracy):
    scope["request"]["metadata"] = {"accuracy_m": accuracy}
    with pytest.raises(ValueError):
        HarvestReview(**scope).preview()


def test_track_cannot_mix_source_devices(track):
    from copy import deepcopy

    from scripts.ops.fv_geo_track import preview_track

    first = track["request"]["passes"][0]
    first["source_device_id"] = "A"
    second = deepcopy(first)
    second.update(pass_id="q", source_device_id="B")
    for row in second["samples"]:
        row["sample_id"] = "other-" + row["sample_id"]
    track["request"]["passes"].append(second)
    with pytest.raises(ValueError, match="source device"):
        preview_track(**track)
