"""Numerical and abstention checks for the offline field survey CLI."""

import io
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from soil_spatial_diagnostics import Site, Survey, analyze, global_moran


def point(x, y=0):
    return {"x_m": 500000 + x, "y_m": 1700000 + y}


def survey(**updates):
    return {
        "field_id": "f",
        "campaign_id": "c",
        "property_name": "EC",
        "unit": "dS/m",
        "depth_cm": 20,
        "epsg": 32638,
        "radius_m": 200,
        "samples": [
            {**point(x, y), "value": v}
            for x, y, v in [(0, 0, 1), (100, 0, 3), (100, 100, 5), (0, 100, 7)]
        ],
        "targets": [point(50, 50), point(0), point(120, 50)],
        **updates,
    }


def test_idw_and_hull():
    out = analyze(Survey(**survey()))
    center, known, outside = out["predictions"]
    assert center["value"] == pytest.approx(4)
    assert center["weighted_sd"] == pytest.approx(5**0.5)
    assert known["value"] == 1 and known["weighted_sd"] is None
    assert outside["value"] is None and outside["status"] == "insufficient_spatial_support"
    assert out["leave_one_site_out"]["mae"] is None
    assert out["sampling_plan"] == [{**point(50, 50), "separation_m": pytest.approx(5000**0.5)}]


def test_sampling_recomputes_spacing_and_excludes_existing_sites():
    data = survey(targets=[point(50, 50), point(50, 49), point(0), point(10, 0)], budget=10)
    plan = analyze(Survey(**data))["sampling_plan"]
    assert [row["separation_m"] for row in plan] == pytest.approx([5000**0.5, 10, 1])


def test_support_radius_and_collinearity():
    assert analyze(Survey(**survey(radius_m=50)))["predictions"][0]["value"] is None
    line = [{**point(i), "value": i} for i in range(5)]
    out = analyze(Survey(**survey(samples=line, targets=[point(2.5)])))
    assert out["predictions"][0]["value"] is None


@pytest.mark.parametrize(
    "updates",
    [
        {"epsg": 4326},
        {"radius_m": 0},
        {"budget": -1},
        {"targets": [point(1), point(1)]},
        {"samples": survey()["samples"] * 2},
        {"targets": [point(float("inf"))]},
        {"samples": [{**point(i), "value": float("nan")} for i in range(3)]},
        {"targets": [{"x_m": 44, "y_m": 15}]},
    ],
)
def test_bad_input(updates):
    with pytest.raises(ValidationError):
        Survey(**survey(**updates))


def test_moran_binary_path_known_value_and_degenerate_cases():
    sites = [Site(**point(i)) for i in range(4)]
    values = [1, 1, -1, -1]
    result = global_moran(sites, values, 1, 1)
    assert result["i"] == pytest.approx(1 / 3)
    assert result["expected"] == pytest.approx(-1 / 3)
    assert 0 < result["p_two_sided"] <= 1
    assert result == global_moran(sites, values, 1, 1)
    assert global_moran(sites, values, 4, 1)["reason"] == "complete_graph"
    assert global_moran(sites, values, 0.5, 1)["reason"] == "isolated_sites"
    assert global_moran(sites, [2] * 4, 1, 1)["reason"] == "constant_residuals"


def test_held_out_estimates_do_not_copy_own_measurements():
    samples = [{**point(x, y), "value": int(x == y == 2) * 8} for x in range(5) for y in range(5)]
    data = survey(samples=samples, radius_m=1, targets=[point(2, 2)])
    out = analyze(Survey(**data))["leave_one_site_out"]
    # Only the four corners are outside the remaining convex hull.
    assert out["eligible_n"] == 21 and out["total_n"] == 25
    assert out["mae"] == pytest.approx(16 / 21)
    assert out["moran"]["status"] == "exploratory"
    assert out == analyze(Survey(**{**data, "samples": samples[::-1]}))["leave_one_site_out"]


@pytest.mark.parametrize("residuals", [[0, 0, 0], [0, 0, 0, float("nan")]])
def test_moran_requires_one_finite_residual_per_site(residuals):
    sites = [Site(**point(i)) for i in range(4)]
    with pytest.raises(ValueError, match="one finite residual per site"):
        global_moran(sites, residuals, 1, 0)


@pytest.mark.parametrize("mode", ["survey", "schema", "invalid"])
def test_cli_contract(mode, monkeypatch, capsys):
    script = Path(__file__).with_name("soil_spatial_diagnostics.py")
    args = [str(script), "--schema"] if mode == "schema" else [str(script)]
    data = survey(epsg=4326) if mode == "invalid" else survey()
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(data).encode())))

    if mode == "invalid":
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(script), run_name="__main__")
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert not captured.out
        assert "WGS84 UTM EPSG required" in captured.err
    else:
        runpy.run_path(str(script), run_name="__main__")
        result = json.loads(capsys.readouterr().out)
        if mode == "schema":
            assert result == Survey.model_json_schema()
        else:
            assert result == analyze(Survey(**data))


def test_cli():
    script = Path(__file__).with_name("soil_spatial_diagnostics.py")
    run = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(survey()),
        text=True,
        check=True,
        capture_output=True,
        timeout=10,
    )
    assert json.loads(run.stdout) == analyze(Survey(**survey()))
