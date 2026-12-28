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
