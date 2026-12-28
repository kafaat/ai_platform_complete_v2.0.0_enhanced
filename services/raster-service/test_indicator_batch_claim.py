from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import indicator_batch_claim
from indicator_batch_claim import BatchClaimStore, batch_claim_key

ADDED = {
    "sun_azimuth_deg",
    "sun_altitude_deg",
    "reflectance_scale",
    "reflectance_offset",
    "pixel_values",
    "optical_identity_revision",
}


class Bands:
    def model_dump(self, mode=None):
        return {"red": 1, "nir": 2, "blue": 3, "scl": 4}


def req(indicators=("ndvi", "ndmi")):
    return SimpleNamespace(
        tenant_id="tenant-a",
        field_id="field-a",
        scene_id="scene-a",
        capture_datetime="2026-07-12T00:00:00Z",
        raster_url="/tmp/scene.tif",
        source_format="sentinel2_l2a",
        indicators=list(indicators),
        bands=Bands(),
        clip_polygon_geojson={"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
        geometry_revision=2,
        apply_cloud_mask=True,
        raw_qa_required=True,
        min_raw_quality_score=0.5,
        sun_azimuth_deg=None,
        sun_altitude_deg=None,
        reflectance_scale=None,
        reflectance_offset=None,
        pixel_values=None,
    )


def test_key_is_order_insensitive_and_deduplicates_indicators():
    assert batch_claim_key(req(("ndvi", "ndmi", "ndvi"))) == batch_claim_key(req(("ndmi", "ndvi")))


def test_key_changes_for_geometry_revision():
    a = req()
    b = req()
    b.geometry_revision = 3
    assert batch_claim_key(a) != batch_claim_key(b)


def test_a_job_claimed_before_the_key_had_every_input_answers_for_no_new_request(monkeypatch):
    """The key that the replicas before this one give the same request: it may be of another sun."""
    key = batch_claim_key(req())
    canonical, seen = indicator_batch_claim._canonical_json, []

    def before(payload):
        seen.append(set(payload) >= ADDED)
        return canonical({name: payload[name] for name in payload if name not in ADDED})

    monkeypatch.setattr(indicator_batch_claim, "_canonical_json", before)
    assert batch_claim_key(req()) != key
    assert True in seen  # they are in the key although the request sends none of them


def test_parallel_claim_has_single_winner_and_same_job_id():
    store = BatchClaimStore(None)
    key = "k"

    def run(i):
        return store.claim(key, f"job-{i}")

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(run, range(64)))
    assert sum(r.acquired for r in results) == 1
    assert len({r.job_id for r in results}) == 1


def test_compare_and_release_does_not_remove_other_claim():
    store = BatchClaimStore(None)
    assert store.claim("k", "job-a").acquired
    assert not store.release("k", "job-b")
    assert not store.claim("k", "job-c").acquired
    assert store.release("k", "job-a")
    assert store.claim("k", "job-c").acquired
