import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime

import pytest

from scripts.ops import fv_scout_review as scout
from scripts.ops.fv_scout_review import (
    Boundary,
    Capture,
    Signal,
    Visit,
    offline_visit,
    review,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def case():
    scope = dict(tenant_id="t", field_id="f", season_id="s", revision="r")
    b = Boundary(
        **scope,
        geometry={
            "type": "Polygon",
            "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
        },
    )
    s = Signal(
        **scope,
        crop="wheat",
        calibration="c",
        scene="scene",
        observed="2025-01-01T10:00:00Z",
        longitude=44.001,
        latitude=15.001,
        ndvi=0.4,
        field_median=0.7,
        reference_floor=0.3,
        reference_id="ref",
        minimum_drop=0.30,
    )
    photo = b"offline-test"
    v = Visit(
        task_id=review(b, s)["task_id"],
        recorded="2025-01-02T10:00:00Z",
        photo_sha256=hashlib.sha256(photo).hexdigest(),
        note="wheat",
        after={
            **s.model_dump(),
            "scene": "later",
            "observed": "2025-01-03T10:00:00Z",
            "ndvi": 0.55,
        },
    )
    return b, s, photo, v


def test_separate_relative_and_absolute(case):
    b, s, photo, v = case
    r = review(b, s, visit=v, photo=photo)
    assert r["below_field"] and not r["below_reference"]
    assert r["ndvi_change"] == pytest.approx(0.15) and not r["verified"]
    assert r["state"] == "human_review_required"
    assert review(b, s.model_copy(update={"ndvi": 0.7}))["state"] == "no_trigger"


@pytest.mark.parametrize(
    "k", ["field_id", "revision", "season_id", "calibration", "reference_id", "tenant_id"]
)
def test_foreign(case, k):
    b, s, photo, v = case
    with pytest.raises(ValueError):
        review(
            b,
            s,
            photo=photo,
            visit=v.model_copy(update={"after": v.after.model_copy(update={k: "changed"})}),
        )


def test_changed_photo(case):
    b, s, _, v = case
    with pytest.raises(ValueError, match="attachment"):
        review(b, s, photo=b"changed", visit=v)


def _capture(v, **change):
    reading = dict(
        quantity="soil_water",
        unit="%VWC",
        value=0,
        depth_cm=30,
        instrument="probe",
        calibration="cal1",
    )
    return Capture(**v.model_dump(exclude={"after"}), observations=[{**reading, **change}])


@pytest.mark.parametrize(
    "bad",
    [
        dict(unit="dS/m"),
        dict(value=101),
        dict(value=-1),
        dict(value=True),
        dict(depth_cm=0),
        dict(calibration=" "),
        dict(value=float("nan")),
    ],
)
def test_bad_observation(case, bad):
    with pytest.raises(ValueError):
        _capture(case[-1], **bad)


def test_reopen_visit(tmp_path, case):
    b, s, image, v = case
    c = _capture(v)
    path = tmp_path / "visits.db"
    with closing(sqlite3.connect(path)) as db:
        out = offline_visit(db, b, s, capture=c, photo=image)
        assert out["state"] == "awaiting_follow_up" and not out["uploaded"]
    with closing(sqlite3.connect(path)) as db:
        assert offline_visit(db, b, s, capture=c, photo=image) == out
        with pytest.raises(ValueError, match="conflicting"):
            offline_visit(db, b, s, capture=_capture(v, value=23), photo=image)
        assert db.execute("select count(*) from fv_scout_capture").fetchone() == (1,)
        completed = offline_visit(db, b, s, after=v.after)
        assert completed["state"] == "human_review_required" and not completed["verified"]
        assert completed["capture"]["observations"][0]["value"] == 0
        assert completed["capture_sha256"] == out["capture_sha256"]
        assert (
            completed["comparison_sha256"]
            != offline_visit(db, b, s, after=v.after.model_copy(update={"ndvi": 0.65}))[
                "comparison_sha256"
            ]
        )
        with pytest.raises(ValueError, match="no local"):
            offline_visit(db, b, s.model_copy(update={"scene": "another"}))
        with db:
            db.execute("update fv_scout_capture set image=?", (b"tamper",))
        with pytest.raises(ValueError, match="changed attachment"):
            offline_visit(db, b, s)


def test_failed_follow_up_rolls_back(case):
    b, s, image, v = case
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(ValueError, match="scope"):
            offline_visit(
                db,
                b,
                s,
                capture=_capture(v),
                photo=image,
                after=v.after.model_copy(update={"field_id": "other"}),
            )
        with pytest.raises(ValueError, match="no local"):
            offline_visit(db, b, s)


@pytest.mark.parametrize(
    "change",
    [
        {"task_id": "another"},
        {"recorded": datetime(2025, 1, 1, 9, tzinfo=UTC)},  # before the scene that asked for it
        {"recorded": datetime(2099, 1, 1, tzinfo=UTC)},
    ],
)
def test_a_capture_of_another_task_or_time_is_not_saved(case, change):
    b, s, image, v = case
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(ValueError, match="wrong task or capture time"):
            offline_visit(db, b, s, capture=_capture(v).model_copy(update=change), photo=image)
        with pytest.raises(ValueError, match="no local"):
            offline_visit(db, b, s)


def test_one_instrument_reads_a_depth_once_and_no_negative_salinity(case):
    capture = _capture(case[-1])
    reading = capture.observations[0].model_dump()
    whole = capture.model_dump()
    Capture(**whole | {"observations": [reading, reading | {"depth_cm": 60}]})
    with pytest.raises(ValueError, match="duplicate observation"):
        Capture(**whole | {"observations": [reading, reading | {"value": 7}]})
    salinity = {"quantity": "soil_ec", "unit": "dS/m"}
    assert _capture(case[-1], **salinity, value=0)
    with pytest.raises(ValueError, match="invalid measurement"):
        _capture(case[-1], **salinity, value=-0.1)


@pytest.mark.parametrize(
    ("reading", "sound", "impossible"),
    [
        (dict(quantity="soil_temperature", unit="degC"), (-60, 80), (-500, -60.5, 80.5)),
        (dict(quantity="soil_ec", unit="dS/m"), (0, 300), (300.5, 900)),
        (dict(quantity="soil_water", unit="%VWC"), (0, 100), (100.5,)),
    ],
)
def test_what_no_soil_can_be_is_not_recorded(case, reading, sound, impossible):
    for value in sound:
        assert _capture(case[-1], **reading, value=float(value), depth_cm=1000.0)
    for value in impossible:
        with pytest.raises(ValueError, match="invalid measurement"):
            _capture(case[-1], **reading, value=float(value))
    with pytest.raises(ValueError, match="1000"):
        _capture(case[-1], **reading, value=float(sound[0]), depth_cm=90000.0)


def test_changed_storage_is_not_read_as_the_visit(case):
    b, s, image, v = case
    with closing(sqlite3.connect(":memory:")) as db:
        offline_visit(db, b, s, capture=_capture(v), photo=image)
        # Another photo under the same words would need another digest in the words themselves.
        payload = _capture(v, value=30).model_dump(mode="json")
        with db:
            db.execute(
                "UPDATE fv_scout_capture SET payload=?",
                (json.dumps(payload, sort_keys=True, ensure_ascii=False),),
            )
        with pytest.raises(ValueError, match="corrupt capture"):
            offline_visit(db, b, s)


def test_the_journal_command_saves_reopens_and_follows_up(case, tmp_path, monkeypatch, capsys):
    b, s, image, v = case
    files = {}
    for name, content in (
        ("boundary", b.model_dump_json()),
        ("signal", s.model_dump_json()),
        ("capture", _capture(v).model_dump_json()),
        ("after", v.after.model_dump_json()),
    ):
        files[name] = tmp_path / name
        files[name].write_text(content, encoding="utf-8")
    files["photo"] = tmp_path / "photo"
    files["photo"].write_bytes(image)
    monkeypatch.setattr(scout.os, "umask", lambda mask: 0)

    def call(*names, journal=True):
        words = ["scout"] + (["--journal", str(tmp_path / "visits.db")] if journal else [])
        for name in ("boundary", "signal", *names):
            words += ["--" + name, str(files[name])]
        monkeypatch.setattr(sys, "argv", words)
        scout.main()
        return json.loads(capsys.readouterr().out)

    saved = call("capture", "photo")
    assert saved["state"] == "awaiting_follow_up" and saved["local_capture_saved"]
    assert call() == saved
    assert call("after")["state"] == "human_review_required"
    for names, journal in ((("capture",), True), (("photo",), True), (("after",), False)):
        with pytest.raises(SystemExit):
            call(*names, journal=journal)
    assert "--" in capsys.readouterr().err


@pytest.mark.parametrize("value,below", [(0.19, True), (0.20, True), (0.30, False)])
def test_uniform_field_reports_both_scales_without_a_health_claim(case, value, below):
    b, s, _, _ = case
    result = review(b, s.model_copy(update={"ndvi": value, "field_median": 0.19}))
    assert result["below_reference"] is below and not result["below_field"]
    scale = result["comparison_basis"]
    assert scale["metric"] == "NDVI" and scale["unit"] == "1"
    assert scale["ndvi"] == value and scale["reference_id"] == "ref"
    assert scale["reference_floor"] == 0.30 and scale["field_median"] == 0.19
    assert scale["minimum_drop"] == 0.30 and scale["boundary_revision"] == "r"
    assert scale["calibration"] == "c" and scale["scene"] == "scene"
    assert scale["diagnosis"] is None


def test_after_comparison_is_evaluated_against_its_own_median(case):
    b, s, photo, v = case
    after = v.after.model_copy(update={"field_median": 0.9})
    result = review(b, s, photo=photo, visit=v.model_copy(update={"after": after}))
    assert result["follow_up_basis"]["field_median"] == 0.9
    assert result["follow_up_basis"]["below_field"]
    assert result["follow_up_basis"]["scene"] == "later"
    assert result["comparison_basis"]["scene"] == "scene"


def test_visit_refuses_unmanaged_transactions(case):
    import sqlite3
    from contextlib import closing

    from scripts.ops.fv_scout_review import offline_visit

    if not hasattr(sqlite3.Connection, "autocommit"):
        pytest.skip("Python 3.12+")
    b, s, image, v = case
    with closing(sqlite3.connect(":memory:", autocommit=True)) as db:
        with pytest.raises(ValueError, match="dedicated"):
            offline_visit(db, b, s, capture=_capture(v), photo=image)
        assert not db.in_transaction


def test_private_journal_permissions(tmp_path):
    from contextlib import closing

    from scripts.ops.fv_scout_review import _private_journal

    path = tmp_path / "journal.db"
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match="private directory"):
        _private_journal(path)
    assert not path.exists()
    tmp_path.chmod(0o700)
    with closing(_private_journal(path)) as db:
        assert db.execute("SELECT 1").fetchone() == (1,)
    assert path.stat().st_mode & 0o077 == 0
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private journal"):
        _private_journal(path)
    path.chmod(0o600)
    with closing(_private_journal(path)) as db:
        assert db.execute("SELECT 1").fetchone() == (1,)
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(ValueError, match="private journal"):
        _private_journal(alias)
