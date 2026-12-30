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
    assert ev.change(a, b) == {"status": "REVIEW_ONLY", "gain_px": 1, "loss_px": 1}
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
        ev.observe(*tile(), scope, [], model="m", revision="r", prompt="field")[0][
            "status"
        ]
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
    metadata.write_text(json.dumps(meta))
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
