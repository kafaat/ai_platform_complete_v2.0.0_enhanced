"""Synthetic smoke tests for the offline student, with no Farm180 inputs."""

import hashlib
import importlib
import json
import subprocess
import sys

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
training = importlib.import_module("tools.vis_qualification.training")
pytestmark = pytest.mark.unit


def _save(root, row, key, values):
    path = root / f"{row['split']}-{key}.png"
    Image.fromarray(values.astype("uint8")).save(path)
    row[key] = path.name
    row[key + "_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def dataset(tmp_path, request):
    task = getattr(request, "param", "field")
    data = {"source": "synthetic", "task": task, "tenant": "test", "samples": []}
    y, x = np.indices((32, 32))
    for index, split in enumerate(training.SPLITS):
        row = {
            "split": split,
            "farm": f"farm-{index}",
            "reviewer": "operator",
            "approved": True,
            "bbox": [42 + index, 14, 42.1 + index, 14.1],
        }
        if task == "pivot":
            ground = (x - 16) ** 2 + (y - 16) ** 2 <= (9 + index) ** 2
        elif task == "wheat_cover":
            ground = (abs(x - 16) <= 12 + index) & (y % 8 <= 4)
        elif task == "emergence_gap":
            ground = (abs(x - 16) <= 3 + index) & (abs(y - 16) <= 8)
        else:
            ground = (abs(x - 16) <= 10 + index) & (abs(y - 16) <= 8)
        green = ~ground if task == "emergence_gap" else ground
        _save(
            tmp_path,
            row,
            "image",
            np.where(green[..., None], [10, 180, 30], [150, 80, 40]),
        )
        _save(tmp_path, row, "mask", ground * 255)
        if split == "train":
            row["teacher_id"] = "mock-v1"
            _save(tmp_path, row, "teacher", np.where(ground, 235, 5))
        data["samples"].append(row)
    return data


def _write(root, data):
    path = root / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("dataset", training.TASKS, indirect=True)
def test_student_smoke(dataset, tmp_path):
    path = _write(tmp_path, dataset)
    student = training.train(path)
    assert student["source"] == "synthetic" and student["decision"] == "HOLD"
    assert student["teacher_ids"] == ["mock-v1"]
    assert student["test_foreground_iou"] > 0.9
    with Image.open(tmp_path / "test-image.png") as tile:
        result = training.predict(json.loads(json.dumps(student)), tile)
        assert result.shape == (32, 32) and result.dtype == bool
        assert result[16, 16] and not result[0, 0]


def test_distillation_changes_weights_and_cli_replays(dataset, tmp_path):
    path = _write(tmp_path, dataset)
    model = tmp_path / "student.json"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.vis_qualification.training",
            str(path),
            str(model),
        ],
        check=True,
    )
    if sys.platform != "win32":
        assert model.stat().st_mode & 0o077 == 0
    student = json.loads(model.read_bytes())
    assert student == training.train(path)
    row = dataset["samples"][0]
    for key in ["teacher", "teacher_id", "teacher_sha256"]:
        del row[key]
    supervised = training.train(_write(tmp_path, dataset))
    assert supervised["teacher_ids"] == []
    assert student["weights"] != supervised["weights"]


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"farm": " Farm-0 "}, "farm crosses"),
        ({"bbox": [42.05, 14, 43, 15]}, "overlapping"),
        ({"bbox": [42, 15, 43, 14]}, "invalid bbox"),
        ({"bbox": [False, False, True, True]}, "invalid bbox"),
        ({"tenant": "other"}, "tenant conflicts"),
        ({"source": "field"}, "source conflicts"),
        ({"task": "pivot"}, "task conflicts"),
        ({"approved": "yes"}, "unreviewed"),
        ({"reviewer": " "}, "identity"),
        ({"teacher": "test-mask.png"}, "teacher labels"),
        ({"mask": "../escape.png"}, "invalid input"),
        ({"mask_sha256": "stale"}, "digest mismatch"),
        ({"split": "validation"}, "test required"),
    ],
)
def test_review_and_split_guards(dataset, tmp_path, changes, match):
    dataset["samples"][-1].update(changes)
    with pytest.raises(ValueError, match=match):
        training.train(_write(tmp_path, dataset))


def test_duplicate_pixels_across_sites(dataset, tmp_path):
    first, _, last = dataset["samples"]
    for key in ("image", "image_sha256"):
        last[key] = first[key]
    with pytest.raises(ValueError, match="duplicate image"):
        training.train(_write(tmp_path, dataset))


@pytest.mark.parametrize("key", ["mask", "teacher"])
def test_misaligned_labels(dataset, tmp_path, key):
    _save(tmp_path, dataset["samples"][0], key, np.zeros((16, 16)))
    with pytest.raises(ValueError, match="aligned|dimensions"):
        training.train(_write(tmp_path, dataset))


def test_validation_and_test_never_fit_weights(dataset, tmp_path):
    model = training.train(_write(tmp_path, dataset))
    row = dataset["samples"][-1]
    with Image.open(tmp_path / row["mask"]) as labels:
        _save(tmp_path, row, "mask", 255 - np.asarray(labels))
    changed = training.train(_write(tmp_path, dataset))
    assert changed["weights"] == model["weights"]
    assert changed["threshold"] == model["threshold"]
    assert changed["test_foreground_iou"] < model["test_foreground_iou"]
