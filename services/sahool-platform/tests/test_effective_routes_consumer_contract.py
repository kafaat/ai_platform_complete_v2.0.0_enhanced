"""Delta contract for the mounted Platform app, collected by Platform Unit Tests."""

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parents[1]), str(HERE.parents[3])]

from scripts.ci import endpoint_ui_coverage_gate as gate  # noqa: E402

pytestmark = pytest.mark.unit


def test_platform_http_mounts_match_the_reviewed_operation_set():
    from api.main import app

    expected, _ = gate.platform_inventory()
    assert gate.operation_drift(gate.mounted_http(app.routes), expected) == []


@pytest.mark.parametrize(
    "wrong", ["POST /api/v1/devices/fleet-health", "GET /devices/fleet-health"]
)
def test_verb_and_prefix_mutations_are_detected(wrong):
    key = "GET /api/v1/devices/fleet-health"
    assert sorted([key, wrong]) == gate.operation_drift({wrong: "f.py"}, {key: "f.py"})


def test_multiple_methods_keep_independent_screen_decisions():
    _, review = gate.platform_inventory()
    path = "/api/v1/irrigation/engineering/manual-executions"
    assert review[f"GET {path}"]["call_chain"][1] == "listManualExecutions"
    assert review[f"POST {path}"]["call_chain"][1] == "createManualExecutionFromPlan"
    assert "GET /api/v1/devices/fleet-health" in review
    assert "/health" in gate.PROBE_PATHS
    assert "/api/v1/devices/fleet-health" not in gate.PROBE_PATHS


def test_pending_operations_cannot_disappear_from_review(monkeypatch, tmp_path):
    import json

    file = tmp_path / "operations.json"
    document = json.loads(gate.PLATFORM_OPERATIONS.read_text())
    key = next(k for k, row in document["review"].items() if row["consumer"] == "pending")
    del document["review"][key]
    file.write_text(json.dumps(document))
    monkeypatch.setattr(gate, "PLATFORM_OPERATIONS", file)
    with pytest.raises(ValueError, match="missing consumer decision"):
        gate.platform_inventory()


def test_same_app_duplicate_rejected_and_websocket_excluded():
    from fastapi import APIRouter

    router = APIRouter()

    @router.api_route("/sample", methods=["GET", "POST"])
    def handler():
        return None

    @router.websocket("/sample")
    async def websocket():
        pass

    assert set(gate.mounted_http(router.routes)) == {"GET /sample", "POST /sample"}
    with pytest.raises(ValueError, match="duplicate registration"):
        gate.mounted_http(router.routes * 2)


def test_test_and_mock_clients_never_count_as_production():
    for name in [
        "__tests__/real.ts",
        "api.test.tsx",
        "a.spec.js",
        "source_test.dart",
        "mocks/a.ts",
    ]:
        assert not gate.production_client(Path(name))
    assert gate.production_client(Path("frontend/src/services/api.ts"))
