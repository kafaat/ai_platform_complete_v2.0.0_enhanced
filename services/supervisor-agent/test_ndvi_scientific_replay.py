"""Offline regression matrix for the supervisor's actual NDVI skill.

Run pytest here, or run this file with --baseline pointing to a trusted
remote_sensing_skill.py from the base revision. Set PYTHONPATH to the repo
root and supervisor-agent directory. Only the MCP transport is replayed.
These are 25 synthetic scenarios x 10 boundary values, not independent
farm observations or a test of a generative model. The reserved partition
is public for reproduction and does not constitute a blinded field trial.
"""

import argparse
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from skills.remote_sensing_skill import RemoteSensingSkill

pytestmark = pytest.mark.unit

# Name, input variation, expected response class, expected cloud percentage.
SCENARIOS = (
    ("base", {}, "cover", None),
    ("clear", {"cloud_coverage": 0}, "cover", 0.0),
    ("fraction", {"cloud_coverage": 0.125}, "cover", 12.5),
    ("percent", {"cloud_coverage_pct": 12.5}, "cover", 12.5),
    ("cloud-negative", {"cloud_coverage": -0.01}, "cover", None),
    ("cloud-too-large", {"cloud_coverage": 1.01}, "cover", None),
    ("percent-too-large", {"cloud_coverage_pct": 101}, "cover", None),
    ("boolean-cloud", {"cloud_coverage_pct": True}, "cover", None),
    ("quality-block", {"quality_gate_passed": False}, "reject", None),
    ("wrong-index", {"index": "ndmi"}, "reject", None),
    ("simulation", {"source": "simulation"}, "reject", None),
    ("fake-data", {"real_data": False}, "reject", None),
    ("wrong-field", {"field_id": "other"}, "reject", None),
    ("wrong-tenant", {"tenant_id": "other"}, "reject", None),
    ("quality-fail", {"quality": {"gate": "fail"}}, "reject", None),
    ("missing-gate", {"quality_gate_passed": None}, "reading", None),
    ("ambiguous-gate", {"quality_gate_passed": 1}, "reject", None),
    ("rounded-percent", {"cloud_coverage_pct": 3.14}, "cover", 3.1),
    ("unknown-source", {"source": "unknown"}, "reject", None),
    ("integer-real", {"real_data": 1}, "reject", None),
    ("bad-percent", {"cloud_coverage_pct": -1, "cloud_coverage": 0}, "cover", None),
    ("string-gate", {"quality_gate_passed": "true"}, "reject", None),
    ("rejected", {"quality": "rejected"}, "reject", None),
    ("bool-gate", {"quality": {"gate": False}}, "reject", None),
    ("wrong-product", {"index": "lst"}, "reject", None),
)
# Match the five cover bands at either side of each classification boundary.
BOUNDARIES = (
    (-1, "منخفض جداً"),
    (0.199, "منخفض جداً"),
    (0.2, "منخفض إلى متوسط"),
    (0.399, "منخفض إلى متوسط"),
    (0.4, "متوسط إلى جيد"),
    (0.599, "متوسط إلى جيد"),
    (0.6, "كثيف"),
    (0.799, "كثيف"),
    (0.8, "كثيف جداً"),
    (1, "كثيف جداً"),
)


class Replay:
    def __init__(self, value):
        self.value = value

    async def call_tool(self, server, tool, args):
        assert (server, tool) == ("sentinel-hub", "read_indicator_observation")
        assert args == {
            "field_id": "f",
            "tenant_id": "t",
            "index": "ndvi",
            "date": "latest",
        }
        return {"content": [{"text": json.dumps(self.value)}]}


async def run(skill, value):
    return await skill(Replay(value)).execute("ndvi", field_id="f", tenant_id="t")


async def evaluate(skill, scenario, boundary):
    _, variation, expected, cloud = scenario
    mean, label = boundary
    payload = {
        "field_id": "f",
        "tenant_id": "t",
        "index": "ndvi",
        "mean": mean,
        "real_data": True,
        "source": "raster-service",
        "quality_gate_passed": True,
        "date": "2026-06-01",
        **variation,
    }
    result = await run(skill, payload)
    if result.get("recommendation") is not None:
        return "unsupported_action"
    if expected == "reject":
        return (
            None if result.get("type") == "error" and "ndvi_mean" not in result else "false_accept"
        )
    if result.get("type") != "ndvi_report" or result.get("ndvi_mean") != mean:
        return "lost_reading"
    if result.get("requires_field_verification") is not True:
        return "missing_caution"
    status = result.get("health_status", "")
    if expected == "reading" and "غطاء نباتي" in status:
        return "ungated_classification"
    if expected == "cover" and (label not in status or (label == "كثيف" and "جداً" in status)):
        return "wrong_band"
    if result.get("cloud_coverage_pct") != cloud:
        return "invalid_cloud"
    if result.get("sources") != ["raster-service"]:
        return "unsupported_sensor"
    return None


def cases():
    for i, scenario in enumerate(SCENARIOS):
        for j, boundary in enumerate(BOUNDARIES):
            split = "reserved" if i >= 18 or (i == 17 and j >= 5) else "development"
            yield split, scenario, boundary


@pytest.mark.parametrize("split,scenario,boundary", list(cases()))
def test_scientific_response(split, scenario, boundary):
    assert asyncio.run(evaluate(RemoteSensingSkill, scenario, boundary)) is None


@pytest.mark.parametrize("payload", [[], None, {"mean": 1.01}, {"mean": -1.01}, {"mean": 10**400}])
def test_bad_observation(payload):
    assert asyncio.run(run(RemoteSensingSkill, payload))["type"] == "error"


@pytest.mark.parametrize(
    "missing", ["date", "field_id", "tenant_id", "index", "real_data", "source"]
)
def test_legacy_observation_without_provenance_is_read_only(missing):
    payload = {
        "field_id": "f",
        "tenant_id": "t",
        "index": "ndvi",
        "date": "2026-06-01",
        "mean": 0.7,
        "real_data": True,
        "source": "raster-service",
        "quality_gate_passed": True,
    }
    del payload[missing]
    result = asyncio.run(run(RemoteSensingSkill, payload))
    assert result["type"] == "ndvi_report"
    assert result["ndvi_mean"] == 0.7
    assert result["health_status"].startswith("قراءة فقط")
    if missing not in ("real_data", "source"):
        assert "لا تُنسب إلى الحقل" in str(result)
    assert result["recommendation"] is None
    assert result["requires_field_verification"] is True


def test_a_reading_for_no_tenant_is_read_only():
    class Reader:
        async def call_tool(self, *_):
            answer = {"field_id": "f", "tenant_id": "", "index": "ndvi", "date": "2026-06-01"}
            answer |= {"mean": 0.7, "real_data": True, "source": "raster-service"}
            answer["quality_gate_passed"] = True
            return {"content": [{"text": json.dumps(answer)}]}

    skill = RemoteSensingSkill(Reader())
    result = asyncio.run(skill.execute(intent="ndvi", field_id="f", tenant_id=""))
    assert result["ndvi_mean"] == 0.7
    assert result["health_status"].startswith("قراءة فقط")


async def compare(baseline):
    rows = []
    for split, scenario, boundary in cases():
        rows.append(
            {
                "split": split,
                "case": scenario[0],
                "mean": boundary[0],
                "baseline_failure": await evaluate(baseline, scenario, boundary),
                "candidate_failure": await evaluate(RemoteSensingSkill, scenario, boundary),
            }
        )
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    path = parser.parse_args().baseline
    spec = importlib.util.spec_from_file_location("baseline_skill", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = asyncio.run(compare(module.RemoteSensingSkill))
    files = [
        path,
        Path(__file__).parent / "skills/remote_sensing_skill.py",
        Path(__file__),
    ]
    print(
        json.dumps(
            {
                "sha256": [hashlib.sha256(p.read_bytes()).hexdigest() for p in files],
                "rows": rows,
            }
        )
    )
    raise SystemExit(int(any(row["candidate_failure"] for row in rows)))
