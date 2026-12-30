import importlib
import io
import json
from zipfile import ZipFile

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
ev = importlib.import_module("tools.vis_qualification.evidence")
runner = importlib.import_module("tools.vis_qualification.run")
pytestmark = pytest.mark.unit
scope = ("lab", "A", "2026")


def tile(day=1):
    buf = io.BytesIO()
    Image.new("RGB", (5, 4), (day, 2, 3)).save(buf, format="PNG")
    raw = buf.getvalue()
    meta = {
        "tenant": "lab",
        "field": "A",
        "season": "2026",
        "day": f"2026-01-0{day}",
        "scene": str(day),
        "field_bits": ev.pack_bits(np.ones((4, 5), bool)),
        "valid_bits": ev.pack_bits(np.ones((4, 5), bool)),
        "source": "drone",
        "accepted": True,
        "sha256": ev.digest(raw),
        "crs": "EPSG:4326",
        "bbox": [44, 14, 44.01, 14.01],
        "drone_quality": {"accepted": True, "record_id": f"qc-{day}"},
    }
    return raw, meta


def packet(day=1, **kwargs):
    mask = np.ones((4, 5), bool)
    mask[1, day] = False
    return ev.observe(
        *tile(day),
        scope,
        [mask, mask],
        model="student",
        revision="r",
        prompt="field",
        **kwargs,
    )


def test_gain_loss_and_hole():
    a, b = packet(), packet(2)
    assert a[0]["foreground_px"] == 19
    assert len(a[2]["features"][0]["geometry"]["coordinates"]) == 2
    assert ev.change(a, b) == {
        "status": "REVIEW_ONLY",
        "common_valid_px": 20,
        "gain_px": 1,
        "loss_px": 1,
    }
    with pytest.raises(ValueError):
        ev.change(b, a)
    b[0]["scope"][0] = "another"
    with pytest.raises(ValueError):
        ev.change(a, b)


@pytest.mark.parametrize(
    "bad",
    [
        {"field": "B"},
        {"accepted": 1},
        {"drone_quality": {}},
        {"sha256": "wrong"},
        {"bbox": [44, 14, 43, 15]},
        {"source": "phone"},
        {"crs": "EPSG:3857"},
    ],
)
def test_refuse(bad):
    raw, meta = tile()
    with pytest.raises(ValueError):
        ev.validate(raw, meta | bad, scope)


def test_abstain():
    a = packet(reference=np.zeros((4, 5), bool))
    assert a[0]["status"] == "CONFLICT"
    assert ev.change(a, packet(2)) == {"status": "UNKNOWN"}
    assert (
        ev.observe(*tile(), scope, [], model="m", revision="r", prompt="field")[0]["status"]
        == "UNKNOWN"
    )


def test_student_packet(tmp_path):
    raw, meta = tile()
    meta["source"] = "sentinel2"
    meta.pop("drone_quality")
    data = json.dumps(
        {
            "tenant": "lab",
            "task": "field",
            "algorithm": runner.training.ALGORITHM,
            "weights": [0] * 11,
            "threshold": 0.4,
            "source": "synthetic",
        }
    ).encode()
    image, metadata, student, target = [
        tmp_path / p for p in ("image", "meta", "student", "output")
    ]
    image.write_bytes(raw)
    metadata.write_text(json.dumps(meta), encoding="utf-8")
    student.write_bytes(data)
    args = (
        scope,
        image,
        metadata,
        "student",
        student,
        ev.digest(data),
        "field",
        target,
    )
    runner.run(*args)
    with ZipFile(target) as z:
        report = json.loads(z.read("review.json"))
        assert report["decision"] == "HOLD" and report["training_source"] == "synthetic"
        assert ev.digest(z.read("mask.png")) == report["mask_sha256"]
    with pytest.raises(FileExistsError):
        runner.run(*args)
    student.write_bytes(data + b" ")
    with pytest.raises(ValueError, match="revision"):
        runner.run(*args)


def test_reencoded_image_and_reused_inspection():
    a, b = packet(), packet(2)
    b[0]["qc_id"] = a[0]["qc_id"]
    with pytest.raises(ValueError):
        ev.change(a, b)
    raw, meta = tile(2)
    meta["drone_quality"]["record_id"] = "  "
    with pytest.raises(ValueError):
        ev.validate(raw, meta, scope)
    buf = io.BytesIO()
    Image.new("RGB", (5, 4), (1, 2, 3)).save(buf, format="PNG", compress_level=0)
    raw = buf.getvalue()
    meta["sha256"] = ev.digest(raw)
    meta["drone_quality"]["record_id"] = "distinct"
    b = ev.observe(
        raw,
        meta,
        scope,
        [np.ones((4, 5), bool)],
        model="student",
        revision="r",
        prompt="field",
    )
    assert a[0]["image_sha256"] != b[0]["image_sha256"]
    with pytest.raises(ValueError):
        ev.change(a, b)


def test_transparent_rgb():
    _, meta = tile()
    buf = io.BytesIO()
    Image.new("RGB", (5, 4), (1, 2, 3)).save(buf, format="PNG", transparency=(1, 2, 3))
    raw = buf.getvalue()
    meta["sha256"] = ev.digest(raw)
    with pytest.raises(ValueError):
        ev.validate(raw, meta, scope)


def test_correct_without_approval():
    raw, _ = tile()
    a = packet()
    add = np.zeros((4, 5), bool)
    add[1, 1] = True
    remove = np.zeros_like(add)
    remove[0, 0] = True
    overlay, label = ev.correct(raw, a, scope=scope, include=add, exclude=remove)
    assert overlay.size == (5, 4) and label.mode == "L"
    assert label.getpixel((1, 1)) == 255 and label.getpixel((0, 0)) == 0
    assert a[0]["decision"] == "HOLD"
    with pytest.raises(ValueError):
        ev.correct(raw, a, scope=scope, include=add, exclude=add)


def test_geotiff(tmp_path):
    p = packet()
    target = tmp_path / "review.zip"
    ev.save(p, target)
    with ZipFile(target) as z:
        raw = z.read("mask.tif")
        assert ev.digest(raw) == json.loads(z.read("review.json"))["geotiff_sha256"]
    with Image.open(io.BytesIO(raw)) as im:
        assert im.tag_v2[34735][-1] == 4326
        assert im.tag_v2[33550] == pytest.approx((0.002, 0.0025, 0))
        assert im.tag_v2[33922][3:5] == (44, 14.01)
        assert np.count_nonzero(np.array(im)) == 19


def test_owner_context():
    from datetime import date

    from shared.ai.structured_advisory import digest

    p = packet()
    product = {
        "schema_version": "canonical_spectral_state.v1",
        "field_id": "A",
        "season_id": "2026",
        "tenant_id": "lab",
        "acquisition_date": "2026-01-01",
        "quality_status": "validated",
        "operational_eligible": True,
        "indices": {"ndvi": 0.55, "ndmi": 0.4},
        "index_provenance": {
            "ndvi": {
                "acquisition_date": "2026-01-01",
                "quality_status": "validated",
                "value": 0.55,
            },
            "ndmi": {"acquisition_date": "2025-12-25", "quality_status": "validated", "value": 0.4},
        },
    }

    as_of = "2026-01-02T00:00:00Z"

    def owner(*keys):
        assert keys == scope
        state = {
            "schema_version": "canonical_field_state.v1",
            "field_id": "A",
            "season_id": "2026",
            "as_of_time": as_of,
            "availability": {"spectral": True},
            "limitations": [],
            "spectral": product,
            "evidence_digests": {"spectral": digest(product)},
            "weather": None,
            "water": None,
            "soil": None,
        }
        return {
            **state,
            "state_digest": digest(state),
            "ai_context_pack": {"tenant_id": "lab", "field_id": "A"},
        }

    def review():
        return ev.review_context(p, scope=scope, load_owner=owner, today=date(2026, 1, 2))

    assert [i["value"] for i in review()["same_day_facts"]] == [0.55]
    for key, bad in (
        ("tenant_id", "B"),
        ("season_id", "2025"),
        ("acquisition_date", "2026-01-02"),
        ("quality_gate_passed", False),
        ("real_data", False),
        ("quality_status", "verified"),
        ("estimated", True),
        ("operational_eligible", False),
    ):
        old = product.get(key, key in ("quality_gate_passed", "real_data"))
        product[key] = bad
        assert review()["status"] == "UNKNOWN"
        product[key] = old
    for stamp in ("2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z", "2026-01-02", "invalid"):
        as_of = stamp
        assert review()["status"] == "UNKNOWN"


def test_reject_modified_geometry_or_date(tmp_path):
    p = packet()
    p[2]["features"].clear()
    with pytest.raises(ValueError):
        ev.save(p, tmp_path / "bad.zip")
    p = packet()
    p[0]["day"] = "2025-12-01"
    with pytest.raises(ValueError):
        ev.change(p, packet(2))


def coverage_packet(day, valid, *, field=None, black=0, predicted=400):
    _, meta = tile(day)
    rgb = np.full((20, 20, 3), day + 30, dtype=np.uint8)
    rgb.reshape(-1, 3)[:black] = 0
    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, format="PNG")
    raw = buf.getvalue()
    meta.update(
        sha256=ev.digest(raw),
        field_bits=ev.pack_bits(np.ones(400, bool) if field is None else field),
        valid_bits=ev.pack_bits(valid),
    )
    return ev.observe(
        raw,
        meta,
        scope,
        [np.arange(400).reshape(20, 20) < predicted],
        model="student",
        revision="r",
        prompt="field",
    )


@pytest.mark.parametrize("black", [161, 340, 400])
def test_black_cannot_report_340_lost(black):
    with pytest.raises(ValueError, match="coverage"):
        coverage_packet(2, np.ones(400, bool), black=black, predicted=60)


def test_field_and_common_coverage():
    i = np.arange(400)
    a = coverage_packet(1, i < 320)
    b = coverage_packet(2, i >= 80)
    assert ev.change(a, b) == {
        "status": "REVIEW_ONLY",
        "common_valid_px": 240,
        "gain_px": 0,
        "loss_px": 0,
    }
    assert ev.change(a, coverage_packet(2, i >= 81)) == {"status": "UNKNOWN"}
    assert coverage_packet(1, i < 240)[0]["foreground_px"] == 240
    assert coverage_packet(1, i < 60, field=i < 100)[0]["valid_field_fraction"] == 0.6
    with pytest.raises(ValueError):
        coverage_packet(1, i < 239)
    with pytest.raises(ValueError):
        coverage_packet(1, i >= 41, field=i < 100)
    with pytest.raises(ValueError):
        coverage_packet(1, i >= 0, field=i < 0)
    with pytest.raises(ValueError):
        ev.change(a, coverage_packet(2, i >= 0, field=i < 399))
    with Image.open(io.BytesIO(ev._geotiff(a[0], a[1]))) as im:
        assert im.tag_v2[42113] == "127" and im.getpixel((19, 19)) == 127


@pytest.mark.parametrize("key", ["valid_bits", "field_bits"])
def test_missing_or_invalid_plane(key):
    raw, meta = tile()
    del meta[key]
    with pytest.raises(ValueError):
        ev.validate(raw, meta, scope)
    for value in ("!!!!", "AAAAAA==", "////"):
        with pytest.raises(ValueError):
            ev.validate(raw, {**meta, key: value}, scope)


def test_prevent_owner_read_before_date_or_from_synthetic():
    from datetime import date

    def forbidden(*args):
        pytest.fail("unexpected owner read")

    p = packet()
    assert (
        ev.review_context(p, scope=scope, load_owner=forbidden, today=date(2025, 12, 31))["status"]
        == "UNKNOWN"
    )
    p[0]["training_source"] = "synthetic"
    p[0]["observation_sha256"] = ev._binding(p[0])
    assert (
        ev.review_context(p, scope=scope, load_owner=forbidden, today=date(2026, 1, 2))["status"]
        == "UNKNOWN"
    )


def test_gain_and_loss_are_not_exchanged():
    i = np.arange(400).reshape(20, 20)
    every = np.ones(400, bool)
    more, less = coverage_packet(1, every, predicted=300), coverage_packet(2, every, predicted=250)
    assert (i < 300).sum() - (i < 250).sum() == 50
    assert ev.change(more, less) == {
        "status": "REVIEW_ONLY",
        "common_valid_px": 400,
        "gain_px": 0,
        "loss_px": 50,
    }
    fewer, further = (
        coverage_packet(1, every, predicted=250),
        coverage_packet(2, every, predicted=320),
    )
    assert ev.change(fewer, further)["gain_px"] == 70
    assert ev.change(fewer, further)["loss_px"] == 0


def test_agreement_is_judged_on_seen_pixels_only():
    raw, meta = tile()
    seen = np.ones((4, 5), bool)
    seen[0] = False
    meta["valid_bits"] = ev.pack_bits(seen)
    # The reference also covers the five pixels nobody saw: 15 of 20 would read as a conflict.
    report = ev.observe(
        raw,
        meta,
        scope,
        [np.ones((4, 5), bool)],
        model="student",
        revision="r",
        prompt="field",
        reference=np.ones((4, 5), bool),
    )[0]
    assert report["iou"] == 1 and report["status"] == "REVIEW_ONLY"


def test_an_image_with_unseen_pixels_is_no_training_label():
    raw, meta = tile()
    seen = np.ones((4, 5), bool)
    seen[0, 0] = False
    meta["valid_bits"] = ev.pack_bits(seen)
    kept = ev.observe(raw, meta, scope, [seen], model="student", revision="r", prompt="field")
    none = np.zeros((4, 5), bool)
    with pytest.raises(ValueError, match="fully observed"):
        ev.correct(raw, kept, scope=scope, include=none, exclude=none)


def _reviewed(spectral=None, record=None, state=None):
    """The answer for a sound day of one figure, beside a sound water figure, with one thing changed.

    The water figure keeps the platform's own reader content, so that only the tool can refuse.
    """
    from datetime import date

    from shared.ai.structured_advisory import digest

    day = "2026-01-01"
    reading = {"acquisition_date": day, "quality_status": "validated", "value": 0.55}
    product = {
        "schema_version": "canonical_spectral_state.v1",
        "field_id": "A",
        "season_id": "2026",
        "tenant_id": "lab",
        "acquisition_date": day,
        "quality_status": "validated",
        "operational_eligible": True,
        "indices": {"ndvi": 0.55},
        "index_provenance": {"ndvi": reading | (record or {})},
    } | (spectral or {})
    water = {"quality_status": "validated", "depletion_mm": 12.0}
    body = {
        "schema_version": "canonical_field_state.v1",
        "field_id": "A",
        "season_id": "2026",
        "as_of_time": "2026-01-02T00:00:00Z",
        "availability": {"spectral": True, "water": True},
        "limitations": [],
        "spectral": product,
        "evidence_digests": {"spectral": digest(product), "water": digest(water)},
        "weather": None,
        "water": water,
        "soil": None,
    }
    whole = {
        **body,
        "state_digest": digest(body),
        "ai_context_pack": {"tenant_id": "lab", "field_id": "A"},
    } | (state or {})
    return ev.review_context(
        packet(), scope=scope, load_owner=lambda *_: whole, today=date(2026, 1, 2)
    )


def test_a_sound_day_beside_a_sound_water_figure_is_compared():
    assert [fact["value"] for fact in _reviewed()["same_day_facts"]] == [0.55]


@pytest.mark.parametrize(
    "changed",
    [
        {"spectral": {"schema_version": "canonical_spectral_state.v0"}},
        {"spectral": {"tenant_id": "B"}},
        {"spectral": {"field_id": "B"}},
        {"spectral": {"season_id": "2025"}},
        {"spectral": {"acquisition_date": "2025-12-31"}},
        {"spectral": {"quality_status": "verified"}},
        {"spectral": {"operational_eligible": None}},
        {"spectral": {"estimated": True}},
        {"spectral": {"quality_gate_passed": False}},
        {"spectral": {"real_data": False}},
        {"record": {"acquisition_date": "2025-12-31"}},
        {"record": {"quality_status": "estimated"}},
        {"record": {"value": 0.54}},
        {"record": {"estimated": True}},
        {"state": {"ai_context_pack": {"tenant_id": "B", "field_id": "A"}}},
        {"state": {"tenant_id": "B"}},
    ],
    ids=lambda changed: "-".join(f"{k}-{next(iter(v))}" for k, v in changed.items()),
)
def test_one_unsound_condition_is_enough_to_abstain(changed):
    answer = _reviewed(**changed)
    assert answer["status"] == "UNKNOWN" and answer["same_day_facts"] == []
