"""Synthetic smoke tests for the offline student, with no Farm180 inputs."""

import hashlib
import importlib
import json
import os
import subprocess
import sys

import pytest

mandatory = os.getenv("FIELD_GEOMETRY_CERTIFICATION_REQUIRED") == "1"
np = importlib.import_module("numpy") if mandatory else pytest.importorskip("numpy")
Image = importlib.import_module("PIL.Image") if mandatory else pytest.importorskip("PIL.Image")
training = importlib.import_module("tools.vis_qualification.training")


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
@pytest.mark.unit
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


@pytest.mark.unit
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
@pytest.mark.unit
def test_review_and_split_guards(dataset, tmp_path, changes, match):
    dataset["samples"][-1].update(changes)
    with pytest.raises(ValueError, match=match):
        training.train(_write(tmp_path, dataset))


@pytest.mark.unit
def test_duplicate_pixels_across_sites(dataset, tmp_path):
    first, _, last = dataset["samples"]
    for key in ("image", "image_sha256"):
        last[key] = first[key]
    with pytest.raises(ValueError, match="duplicate image"):
        training.train(_write(tmp_path, dataset))


@pytest.mark.parametrize("key", ["mask", "teacher"])
@pytest.mark.unit
def test_misaligned_labels(dataset, tmp_path, key):
    _save(tmp_path, dataset["samples"][0], key, np.zeros((16, 16)))
    with pytest.raises(ValueError, match="aligned|dimensions"):
        training.train(_write(tmp_path, dataset))


@pytest.mark.unit
def test_validation_and_test_never_fit_weights(dataset, tmp_path):
    model = training.train(_write(tmp_path, dataset))
    row = dataset["samples"][-1]
    with Image.open(tmp_path / row["mask"]) as labels:
        _save(tmp_path, row, "mask", 255 - np.asarray(labels))
    changed = training.train(_write(tmp_path, dataset))
    assert changed["weights"] == model["weights"]
    assert changed["threshold"] == model["threshold"]
    assert changed["test_foreground_iou"] < model["test_foreground_iou"]


@pytest.mark.integration
def test_vis_postgis_mask_raster_and_vector():
    """Compare every pixel centre with a polygon containing an off-centre hole."""
    import io

    from tools.vis_qualification import evidence

    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        if mandatory:
            pytest.fail("missing TEST_DATABASE_URL in integration-general")
        pytest.skip("requires local sahool_test with PostGIS and raster extension files")

    import psycopg

    params = psycopg.conninfo.conninfo_to_dict(dsn)
    if (
        params.get("hostaddr") not in (None, "127.0.0.1", "::1")
        or params.get("dbname") != "sahool_test"
        or params.get("host")
        not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
    ):
        if mandatory:
            pytest.fail("unexpected database target")
        pytest.skip("only the local disposable sahool_test database is supported")

    mask = np.ones((4, 5), dtype=bool)
    mask[1, 1] = False
    bbox = [44, 14, 44.01, 14.01]
    buf = io.BytesIO()
    Image.new("RGB", (5, 4), (30, 70, 20)).save(buf, format="PNG")
    raw = buf.getvalue()
    valid = np.ones_like(mask)
    valid[3, 4] = False
    bits = evidence.pack_bits
    meta = {
        "field": "A",
        "season": "2026",
        "tenant": "lab",
        "source": "sentinel2",
        "sha256": evidence.digest(raw),
        "accepted": True,
        "crs": "EPSG:4326",
        "scene": "s1",
        "day": "2026-01-01",
        "bbox": bbox,
        "field_bits": bits(np.ones_like(mask)),
        "valid_bits": bits(valid),
    }
    report, png, geo = evidence.observe(
        raw, meta, ("lab", "A", "2026"), [mask], model="student", revision="fixture", prompt="field"
    )
    tiff = evidence._geotiff(report, png)
    (polygon,) = geo["features"]
    geometry = json.dumps(polygon["geometry"])

    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL statement_timeout = '30s'")
        conn.execute("CREATE EXTENSION IF NOT EXISTS postgis")
        conn.execute("CREATE EXTENSION IF NOT EXISTS postgis_raster")
        conn.execute("SELECT postgis_raster_lib_version()")
        conn.execute("SET LOCAL postgis.gdal_enabled_drivers = 'GTiff'")
        result = conn.execute(
            """
            WITH exports AS (
                SELECT ST_FromGDALRaster(%s::bytea) AS rast,
                       ST_GeomFromGeoJSON(%s::text) AS geom
            )
            SELECT ST_SRID(rast), ST_Width(rast), ST_Height(rast),
                   ST_IsValid(geom), ST_NumInteriorRings(geom),
                   ST_BandNoDataValue(rast, 1),
                   ARRAY(SELECT p.val FROM ST_PixelAsCentroids(rast, 1, false) p
                         ORDER BY p.y, p.x),
                   ARRAY(SELECT ST_Covers(exports.geom, p.geom)
                         FROM ST_PixelAsCentroids(rast, 1, false) p ORDER BY p.y, p.x)
            FROM exports
            """,
            (tiff, geometry),
        ).fetchone()
        assert result[:6] == (4326, 5, 4, True, 1, 127)
        assert result[6] == np.where(valid, mask * 255, 127).ravel().tolist()
        assert result[7] == (mask & valid).ravel().tolist()


@pytest.mark.unit
def test_black_fill_cannot_train_student(tmp_path, dataset):
    _save(tmp_path, dataset["samples"][0], "image", np.zeros((32, 32, 3)))
    with pytest.raises(ValueError, match="black fill"):
        training.train(_write(tmp_path, dataset))
