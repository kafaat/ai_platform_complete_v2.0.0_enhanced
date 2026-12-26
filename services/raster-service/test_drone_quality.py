"""ADR-0061 without a database: what the shared rule does with an inspection, and the digest."""

import hashlib
import io
import os

import drone_quality
import object_store
import pytest
from raster_indices_evidence import refusal_reasons
from raster_quality import pixel_quality

MEASURED = {"index": "ndvi", "valid_pixel_ratio": 0.9, "field_coverage": {"valid_pixel_ratio": 0.9}}


def _rule(share=0.9, **inspection):
    coverage = {"valid_pixel_ratio": share} if share is not None else None
    payload = MEASURED | {"field_coverage": coverage, "cloud_pct": None}
    return refusal_reasons(payload | ({"drone_quality": inspection} if inspection else {}), None)


def test_an_inspection_replaces_the_mask_and_not_the_share():
    assert _rule() == ["cloud_not_accounted_for"]
    assert _rule(accepted=True, reasons=[]) == []
    assert _rule(share=0.6, accepted=True) == []
    assert _rule(share=0.59, accepted=True) == ["valid_pixel_share_below_minimum"]
    assert _rule(share=None, accepted=True) == ["valid_pixel_share_not_measured"]


@pytest.mark.parametrize("mask", [None, "sentinel2_scl/2", "noop_unavailable/1"])
@pytest.mark.parametrize("known_by", ["drone_image", "source_format", "source", "drone_quality"])
def test_no_reported_share_and_no_mask_stands_in_for_the_inspection(known_by, mask):
    marks = {"drone_image": True, "drone_quality": {"accepted": False, "reasons": ["why"]}}
    drone = MEASURED | {"cloud_pct": 0, known_by: marks.get(known_by, "drone_orthomosaic")}
    assert refusal_reasons(drone, mask)[0] == "cloud_not_accounted_for"
    accepted = {"accepted": True, "reasons": []}
    assert refusal_reasons(drone | {"drone_quality": accepted}, mask) == []
    # Satellite and radar images keep their own rule.
    assert refusal_reasons(MEASURED | {"cloud_pct": 0, "source": "sentinel2_l2a"}, mask) == []
    assert refusal_reasons(MEASURED | {"index": "rvi", "source": "sentinel1"}, mask) == []


@pytest.mark.parametrize("accepted", [None, False, 1, "true"])
def test_only_a_plain_yes_is_a_yes(accepted):
    assert _rule(accepted=accepted, reasons=["why"]) == ["cloud_not_accounted_for", "why"]


def test_only_a_drone_layer_carries_a_verdict_or_a_proof():
    accepted = {"accepted": True, "reasons": [], "record_id": "r"}
    satellite = {"source_format": "sentinel2_l2a", "drone_quality": accepted}
    assert drone_quality.carried(satellite) == {}
    assert drone_quality.proof(satellite) is None
    drone = {"drone_image": True, "drone_quality": accepted}
    assert drone_quality.proof(drone) == "drone-quality-record/r"
    unread = drone_quality.carried({"source_format": "drone_orthomosaic"})["drone_quality"]
    assert unread == {"accepted": False, "reasons": ["drone_quality_record_not_read"]}


class _Bucket:
    """The two S3 calls the digest makes, over bytes held here."""

    def __init__(self, body):
        self.body, self.reads = body, 0

    def head_object(self, Bucket, Key):  # noqa: N803 - boto3's own names
        assert (Bucket, Key) == ("cogs", "tenant/ndvi.tif")
        return {"ETag": hashlib.md5(self.body, usedforsecurity=False).hexdigest()}

    def get_object(self, Bucket, Key, IfMatch):  # noqa: N803
        assert IfMatch == self.head_object(Bucket, Key)["ETag"]
        self.reads += 1
        return {"Body": io.BytesIO(self.body)}


def test_a_remote_image_is_read_again_when_the_store_names_another_version(monkeypatch):
    bucket = _Bucket(b"first" * 500_000)
    monkeypatch.setattr(object_store, "_client", lambda: bucket)
    monkeypatch.setattr(drone_quality, "_digests", type(drone_quality._digests)())
    uri = "s3://cogs/tenant/ndvi.tif"
    for _ in range(2):
        assert drone_quality._hashed(uri)[0] == hashlib.sha256(bucket.body).hexdigest()
    assert bucket.reads == 1
    bucket.body = b"second"
    assert drone_quality._hashed(uri)[0] == hashlib.sha256(b"second").hexdigest()


def test_an_image_replaced_while_it_is_read_has_no_digest(monkeypatch, tmp_path):
    image = tmp_path / "ndvi.tif"
    image.write_bytes(b"one")
    versions = iter([("a",), ("b",)])
    monkeypatch.setattr(drone_quality, "_version", lambda _uri: next(versions))
    with pytest.raises(OSError, match="replaced"):
        drone_quality._hashed(image.as_uri())
    with pytest.raises(OSError):
        object_store.sha256((tmp_path / "gone.tif").as_uri(), ("a",))


def test_an_accepted_layer_is_asked_for_its_version_after_its_pixels_were_read(monkeypatch):
    accepted = {"accepted": True, "reasons": [], "record_id": "r"}
    layer = {
        "drone_image": True,
        "cog_url": "s3://cogs/tenant/ndvi.tif",
        "drone_quality": accepted,
        "_drone_version": ("etag", "a"),
    }

    def after(version):
        monkeypatch.setattr(object_store, "version", version)
        return drone_quality.after_read(layer)["drone_quality"]

    def gone(_uri):
        raise OSError("store unreachable")

    assert after(lambda _uri: ("etag", "a")) == accepted
    replaced = {"accepted": False, "reasons": ["drone_quality_image_bytes_differ"]}
    assert after(lambda _uri: ("etag", "b")) == replaced | {"record_id": "r"}
    assert after(gone)["reasons"] == ["drone_quality_image_unreadable"]
    # Nothing to ask of an image that is refused, or that is no drone image.
    refused = layer | {"drone_quality": {"accepted": False, "reasons": ["why"]}}
    assert drone_quality.after_read(refused) == refused
    satellite = {"source_format": "sentinel2_l2a", "cog_url": "s3://cogs/a.tif"}
    assert drone_quality.after_read(satellite) == satellite


def test_a_local_file_changed_behind_its_size_and_date_is_another_version(tmp_path):
    image = tmp_path / "ndvi.tif"
    image.write_bytes(b"one")
    kept = image.stat()

    def changed():
        os.utime(image, ns=(kept.st_atime_ns, kept.st_mtime_ns))
        assert (image.stat().st_size, image.stat().st_mtime_ns) == (3, kept.st_mtime_ns)
        return object_store.version(image.as_uri())

    seen = [object_store.version(image.as_uri())]
    image.write_bytes(b"two")
    seen.append(changed())
    (tmp_path / "other").write_bytes(b"six")
    os.replace(tmp_path / "other", image)
    seen.append(changed())
    assert len(set(seen)) == 3


def test_a_stored_cloud_share_is_no_quality_of_a_drone_pixel():
    satellite = {"cloud_pct": 0.0, "cloud_mask_applied": True, "source_format": "sentinel2_l2a"}
    assert pixel_quality(satellite, 0.5)["quality"] == "high"
    for mark in ({"source_format": "drone_orthomosaic"}, {"drone_image": True}):
        told = pixel_quality(satellite | mark, 0.5)
        assert told["quality"] == "unknown" and "cloud_pct" not in told


def test_a_remote_source_is_never_called_an_upload(tmp_path):
    for url in (
        "s3://usgs-landsat/collection02/a.tif",
        "https://eo.example/drone_0123456789ab.tif",
    ):
        assert drone_quality.was_uploaded(url, str(tmp_path), None) is False
    with pytest.raises(OSError):  # not being able to look is not "it was not one"
        (tmp_path / "drone_uploads").write_text("not a folder")
        drone_quality.was_uploaded(__file__, str(tmp_path), None)
