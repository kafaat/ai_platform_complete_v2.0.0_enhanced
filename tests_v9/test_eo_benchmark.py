"""Synthetic examples exercise the benchmark only. No accuracy claim."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from random_forest import eo_benchmark as eo


def sample(task="crop"):
    rows = []
    for i in range(8):
        year = 2024 if i < 4 else 2025
        features = {}
        for key in ("baseline", *eo.EMBEDDINGS):
            features[key] = {
                "source": "synthetic",
                "revision": "fixture-v1",
                "available_on": f"{year}-03-01",
                "values": dict.fromkeys(eo.BASELINE, i % 2) if key == "baseline" else [i % 2] * 64,
            }
        features["alphaearth"]["year"] = year - 1
        rows.append(
            {
                "tenant_id": "t",
                "farm_id": f"farm{i}",
                "field_id": f"field{i}",
                "season_id": str(year),
                "prediction_on": f"{year}-04-01",
                "measured_on": f"{year}-06-01",
                "label_available_on": f"{year}-06-02",
                "source": "synthetic",
                "evidence_id": f"record{i}",
                "features": features,
                task: ("wheat" if i % 2 else "maize") if task == "crop" else i % 2 + 1,
            }
        )
    return {"tenant_id": "t", "task": task, "holdout_from": "2025-01-01", "rows": rows}


def test_cli(tmp_path):
    pytest.importorskip("sklearn")
    path = tmp_path / "input.json"
    path.write_text(json.dumps(sample()), encoding="utf-8")
    result = json.loads(
        subprocess.check_output([sys.executable, str(Path(eo.__file__)), str(path), "--fixture"])
    )
    assert result["data_source"] == "synthetic_fixture"
    assert result["production_accepted"] is False
    assert result["train_rows"] == result["test_rows"] == 4
    assert set(result["metrics"]) == {"baseline", "presto", "alphaearth", "agrifm"}
    assert all(0 <= score["macro_f1"] <= 1 for score in result["metrics"].values())


@pytest.mark.parametrize("task", ["agb_t_ha", "yield_t_ha"])
def test_holdout_only(task):
    pytest.importorskip("sklearn")
    data = sample(task)
    first = eo.evaluate(data, fixture=True)
    for row in data["rows"][4:]:
        row[task] += 10
    second = eo.evaluate(data, fixture=True)
    assert second["metrics"]["baseline"]["bias"] == pytest.approx(
        first["metrics"]["baseline"]["bias"] - 10
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("farm_id", "farm4"),
        ("field_id", "field4"),
        ("season_id", "2025"),
        ("tenant_id", "other"),
        ("label_available_on", "2025-01-01"),
        ("evidence_id", ""),
    ],
)
def test_bad_row(key, value):
    data = sample()
    data["rows"][0][key] = value
    with pytest.raises(ValueError):
        eo._split(data, True)


@pytest.mark.parametrize(
    "key,value",
    [
        ("year", 2024),
        ("values", [0]),
        ("values", [float("nan")] * 64),
        ("revision", "other"),
        ("available_on", "2024-05-01"),
    ],
)
def test_bad_embedding(key, value):
    data = sample()
    data["rows"][0]["features"]["alphaearth"][key] = value
    with pytest.raises(ValueError):
        eo._split(data, True)


def test_refuse_synthetic_as_observed():
    data = sample()
    with pytest.raises(ValueError, match="provenance"):
        eo._split(data, False)
    data["rows"][0]["source"] = "field_verified"
    with pytest.raises(ValueError, match="feature provenance"):
        eo._split(data, False)


def test_repeated_evidence():
    data = sample()
    data["rows"][-1]["evidence_id"] = data["rows"][0]["evidence_id"]
    with pytest.raises(ValueError, match="duplicate label evidence"):
        eo._split(data, True)


def test_late_regression_cutoff():
    data = sample("agb_t_ha")
    data["rows"][0]["prediction_on"] = "2024-07-01"
    with pytest.raises(ValueError, match="post-outcome"):
        eo._split(data, True)
