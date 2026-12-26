import importlib.util
from datetime import UTC
from pathlib import Path
from uuid import UUID

# Path-independent load (matches test_observation_runtime): avoids depending on a
# sibling test importing main.py first to side-effect the service dir onto sys.path.
MODULE = Path(__file__).resolve().parents[1] / "observation_timeline.py"
spec = importlib.util.spec_from_file_location("observation_timeline_tested", MODULE)
assert spec and spec.loader
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def test_timeline_projects_latest_and_supersession():
    items = runtime.canonicalize_timeseries(
        field_id="fld_demo",
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        season_id="sea_demo",
        indicator_code="ndvi",
        points=[
            {"datetime": "2026-07-01", "mean": 0.4},
            {"datetime": "2026-07-10", "mean": 0.6},
        ],
    )
    assert len(items) == 2
    assert items[0].publication_status.value == "superseded"
    assert items[1].publication_status.value == "published"
    assert items[1].supersedes == items[0].observation_ref
    assert items[1].acquired_at.tzinfo == UTC


def test_timeline_carries_real_quality_and_does_not_fabricate_score():
    from decimal import Decimal

    items = runtime.canonicalize_timeseries(
        field_id="fld_demo",
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        season_id="sea_demo",
        indicator_code="ndvi",
        points=[
            {
                "datetime": "2026-07-10",
                "mean": 0.6,
                "valid_pixel_ratio": 0.82,
                "coverage_ratio": 0.9,
                "cloud_pct": 12,
            }
        ],
    )
    q = items[0].observation_quality
    # Real per-observation quality is carried, not a fabricated perfect 1.0.
    assert q.valid_pixel_ratio == Decimal("0.82")
    assert q.field_coverage_ratio == Decimal("0.9")
    assert q.field_cloud_ratio == Decimal("0.12")
    assert q.score == Decimal("0.82")
    assert "per_point_quality_from_raster" in q.reason_codes


def test_timeline_flags_when_quality_not_reported():
    items = runtime.canonicalize_timeseries(
        field_id="fld_demo",
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        season_id="sea_demo",
        indicator_code="ndvi",
        points=[{"datetime": "2026-07-10", "mean": 0.6}],
    )
    q = items[0].observation_quality
    # Legacy point without quality → honest flag + no invented score.
    assert q.score is None
    assert "per_point_quality_not_reported" in q.reason_codes


def test_timeline_algorithm_ref_carries_the_product_revision():
    # RS-F05: the generic "raster-timeseries-real-only" hid algorithm/QA/geometry revisions.
    def ref(**point):
        base = {"datetime": "2026-07-01", "mean": 0.5}
        return runtime.canonicalize_timeseries(
            field_id="fld_demo",
            tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
            season_id="sea_demo",
            indicator_code="ndvi",
            points=[{**base, **point}],
        )[0].indicator.algorithm_ref

    v1 = ref(algorithm_version="sahool.band_math/1", qa_mask_version="sentinel2_scl/1")
    assert "algorithm_version=sahool.band_math/1" in v1
    assert "qa_mask_version=sentinel2_scl/1" in v1
    assert v1 == ref(algorithm_version="sahool.band_math/1", qa_mask_version="sentinel2_scl/1")
    assert v1 != ref(algorithm_version="sahool.band_math/2", qa_mask_version="sentinel2_scl/1")
    assert v1 != ref(algorithm_version="sahool.band_math/1", qa_mask_version="sentinel2_scl/2")
    assert v1 != ref(
        algorithm_version="sahool.band_math/1",
        qa_mask_version="sentinel2_scl/1",
        geometry_revision=2,
    )
    assert len(ref(algorithm_version="a" * 300, qa_mask_version="q")) <= 256
    # A legacy point reporting no revision keeps the former wire value.
    assert ref() == "raster-timeseries-real-only"


def test_an_image_raster_refused_is_never_published_as_measured():
    """Its ratios may look clear: cloud without a mask says nothing about the pixels left in."""
    clear = {"mean": 0.6, "valid_pixel_ratio": 0.9, "coverage_ratio": 0.95, "cloud_pct": 3.0}
    gates = {}
    for passed in (None, True, False):
        (item,) = runtime.canonicalize_timeseries(
            field_id="fld_demo",
            tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
            season_id="sea_demo",
            indicator_code="ndvi",
            points=[
                {"datetime": "2026-07-10", **clear}
                | ({} if passed is None else {"quality_gate_passed": passed})
            ],
        )
        gates[passed] = item.observation_quality
    assert gates[None].gate_status == gates[True].gate_status
    assert gates[None].gate_status.value == "passed"
    assert gates[False].gate_status.value == "rejected"
    assert "raster_quality_gate_refused" in gates[False].reason_codes
