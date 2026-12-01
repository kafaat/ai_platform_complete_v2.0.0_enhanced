"""Offline SQLite harvest experiment and isolated review-artifact tests."""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
import learn_from_harvest as lfh


class TestBaseModelPredict:
    def test_constant_placeholder_baseline(self):
        assert lfh.base_model_predict({"crop": "wheat", "tenant_id": "t1"}) == 5.0

    def test_uncalibrated_not_field_specific(self):
        # transparent uncalibrated baseline — calibration differentiates, not the base
        v1 = lfh.base_model_predict({"crop": "wheat", "tenant_id": "t1"})
        v2 = lfh.base_model_predict({"crop": "barley", "tenant_id": "t2"})
        assert v1 == v2


class TestCalibrationArithmetic:
    def test_ratio_logic_baseline(self):
        actual, pred = [5.5, 4.5, 5.0], [5.0, 5.0, 5.0]
        zf = round(sum(a / p for a, p in zip(actual, pred, strict=True)) / len(actual), 3)
        assert zf == 1.0

    def test_ratio_above_one_when_exceeds_baseline(self):
        actual, pred = [6.0, 6.0], [5.0, 5.0]
        zf = round(sum(a / p for a, p in zip(actual, pred, strict=True)) / len(actual), 3)
        assert zf == 1.2

    def test_zero_prediction_excluded(self):
        actual, pred = [5.0, 6.0], [0.0, 5.0]
        ratios = [a / p for a, p in zip(actual, pred, strict=True) if p > 0]
        assert len(ratios) == 1


class TestLearnGate:
    def test_missing_district_no_fabrication(self):
        assert lfh.learn("nonexistent_district_xyz_12345", "wheat") == {
            "error": "region nonexistent_district_xyz_12345 not found"
        }


def _isolated_harvest(tmp_path, monkeypatch):
    from functools import partial

    from storage import lite_store

    db = tmp_path / "fixture.db"
    lite_store.init_db(db)
    district = tmp_path / "districts" / "al_jawf"
    district.mkdir(parents=True)
    (district / "climate.yaml").write_text(
        yaml.safe_dump({"calibration": {"farms_required": 5}}), encoding="utf-8"
    )
    monkeypatch.setattr(lfh, "PLATFORM", tmp_path)
    monkeypatch.setattr(lfh, "DEFAULT_DB", db)
    return partial(lite_store.add_yield, district_id="al_jawf", crop="wheat", db_path=db)


def _tenant_calibration(tmp_path, tenant):
    return yaml.safe_load(
        (
            tmp_path
            / "tenants"
            / tenant
            / "districts"
            / "al_jawf"
            / "crops"
            / "wheat"
            / "zone_factors.yaml"
        ).read_text(encoding="utf-8")
    )


def test_two_tenants_keep_separate_factors_and_basis(tmp_path, monkeypatch):
    add = _isolated_harvest(tmp_path, monkeypatch)
    add(tenant_id="b", season_year=2026, yield_t_ha=8)
    add(tenant_id="a", season_year=2025, yield_t_ha=3)
    add(tenant_id="a", season_year=2026, yield_t_ha=5)
    add(tenant_id="b", season_year=2024, yield_t_ha=50, verified=False)
    district = tmp_path / "districts" / "al_jawf" / "climate.yaml"
    before = district.read_bytes()
    result = lfh.learn("al_jawf", "wheat", output_dir=tmp_path)
    assert "indicative_zone_factor" not in result
    assert district.read_bytes() == before
    a = _tenant_calibration(tmp_path, "a")
    b = _tenant_calibration(tmp_path, "b")
    assert (a["indicative_zone_factor"], a["basis"]) == (
        0.8,
        {"records": 2, "farms": 1, "seasons": 2},
    )
    assert (b["indicative_zone_factor"], b["basis"]) == (
        1.6,
        {"records": 1, "farms": 1, "seasons": 1},
    )


def test_adding_another_tenant_does_not_change_existing_factor(tmp_path, monkeypatch):
    add = _isolated_harvest(tmp_path, monkeypatch)
    add(tenant_id="a", season_year=2026, yield_t_ha=5)
    dry_run = lfh.learn("al_jawf", "wheat")
    assert dry_run["zone_factor"] is None
    assert dry_run["indicative_zone_factor"] == 1.0
    assert not (tmp_path / "tenants").exists()
    lfh.learn("al_jawf", "wheat", output_dir=tmp_path)
    before = _tenant_calibration(tmp_path, "a")
    add(tenant_id="b", season_year=2025, yield_t_ha=10)
    result = lfh.learn("al_jawf", "wheat", output_dir=tmp_path)
    assert _tenant_calibration(tmp_path, "a") == before
    assert _tenant_calibration(tmp_path, "b")["indicative_zone_factor"] == 2.0
    assert result["status"] == "pending_districts" and result["farms"] == 2


def test_district_experiment_reports_candidate_without_modifying_input_yaml(tmp_path, monkeypatch):
    add = _isolated_harvest(tmp_path, monkeypatch)
    for i in range(5):
        add(tenant_id=f"farm{i}", season_year=2026, yield_t_ha=6.0)
    district = tmp_path / "districts" / "al_jawf" / "climate.yaml"
    before = district.read_bytes()

    answer = lfh.learn("al_jawf", "wheat")

    assert district.read_bytes() == before
    assert answer["status"] == "offline_candidate"
    assert answer["prediction_basis"] == "constant_placeholder_5_t_ha"
    assert answer["zone_factor"] == 1.2
    assert answer["basis"] == {"records": 5, "farms": 5, "seasons": 1}
    assert answer["review_required"] is True
    assert not (tmp_path / "tenants").exists()


def test_offline_candidate_output_replaces_artifact_without_following_symlink(
    tmp_path, monkeypatch
):
    add = _isolated_harvest(tmp_path, monkeypatch)
    for i in range(5):
        add(tenant_id=f"farm{i}", season_year=2026, yield_t_ha=6.0)
    district = tmp_path / "districts" / "al_jawf"
    climate = district / "climate.yaml"
    before = climate.read_bytes()
    artifact = district / "crops" / "wheat" / "calibration_candidate.yaml"
    artifact.parent.mkdir(parents=True)
    artifact.symlink_to(climate)

    result = lfh.learn("al_jawf", "wheat", output_dir=tmp_path)

    assert yaml.safe_load(artifact.read_text(encoding="utf-8")) == result
    assert not artifact.is_symlink()
    assert climate.read_bytes() == before


def test_cli_reads_local_fixture_and_only_writes_with_output_dir(tmp_path, monkeypatch):
    import json
    import subprocess

    add = _isolated_harvest(tmp_path, monkeypatch)
    for i in range(5):
        add(tenant_id=f"farm{i}", season_year=2026, yield_t_ha=6.0)
    district = tmp_path / "districts" / "al_jawf"
    before = (district / "climate.yaml").read_bytes()
    command = [
        sys.executable,
        lfh.__file__,
        "al_jawf",
        "wheat",
        "--db",
        str(tmp_path / "fixture.db"),
        "--districts-dir",
        str(district.parent),
    ]
    database = tmp_path / "fixture.db"
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
    db_before = database.read_bytes()
    database.chmod(0o444)
    result = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8")
    assert database.read_bytes() == db_before
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert json.loads(result.stdout)["status"] == "offline_candidate"
    assert sorted(p.name for p in district.iterdir()) == ["climate.yaml"]

    output = tmp_path / "review"
    result = subprocess.run(
        [*command, "--output-dir", str(output)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert json.loads(result.stdout)["zone_factor"] == 1.2
    assert (
        output / "districts" / "al_jawf" / "crops" / "wheat" / "calibration_candidate.yaml"
    ).is_file()
    assert (district / "climate.yaml").read_bytes() == before


def test_learn_does_not_create_a_missing_input(tmp_path, monkeypatch):
    _isolated_harvest(tmp_path, monkeypatch)
    missing = tmp_path / "absent.db"
    with pytest.raises(sqlite3.OperationalError):
        lfh.learn("al_jawf", db_path=missing)
    assert not missing.exists()


def test_crop_and_district_scopes_survive_successive_exports(tmp_path, monkeypatch):
    add = _isolated_harvest(tmp_path, monkeypatch)
    out = tmp_path / "review"
    for crop, actual in [("wheat", 2), ("barley", 7)]:
        for index in range(5):
            add(tenant_id=f"farm-{index}", crop=crop, yield_t_ha=actual, season_year=2025)
        lfh.learn("al_jawf", crop, output_dir=out)
    lfh.learn("al_jawf", output_dir=out)
    payloads = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in out.rglob("*.yaml")]
    assert {(p["crop"], p["zone_factor"]) for p in payloads} == {
        ("wheat", 0.4),
        ("barley", 1.4),
        (None, 0.9),
    }

    for district_id in ("d-one", "d-two"):
        climate = tmp_path / "districts" / district_id / "climate.yaml"
        climate.parent.mkdir()
        climate.write_text("calibration: {farms_required: 5}", encoding="utf-8")
        add(tenant_id="shared", district_id=district_id, yield_t_ha=3, season_year=2025)
        lfh.learn(district_id, "wheat", output_dir=out)
    artifacts = list((out / "tenants" / "shared").rglob("*.yaml"))
    assert {yaml.safe_load(p.read_text(encoding="utf-8"))["district_id"] for p in artifacts} == {
        "d-one",
        "d-two",
    }


def test_export_rejects_a_linked_tenant_directory(tmp_path, monkeypatch):
    add = _isolated_harvest(tmp_path, monkeypatch)
    add(tenant_id="first", yield_t_ha=2, season_year=2025)
    out = tmp_path / "review"
    second = out / "tenants" / "second"
    second.mkdir(parents=True)
    (second.parent / "first").symlink_to(second, target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        lfh.learn("al_jawf", "wheat", output_dir=out)
    assert list(second.iterdir()) == []
