"""Delta contract for the mounted Platform app, collected by Platform Unit Tests."""

import json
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
    file = tmp_path / "operations.json"
    document = json.loads(gate.PLATFORM_OPERATIONS.read_text(encoding="utf-8"))
    # Use a prospective route so this invariant still runs with a closed backlog.
    key = "POST /api/v1/decision/dispatch/future"
    document["mounts"][gate.PLATFORM_ROOT + "routers/decision_dispatch.py"].append(key)
    document["review"][key] = {
        "consumer": "pending",
        "owner": "decision-service",
        "tracking": "test",
    }
    file.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(gate, "PLATFORM_OPERATIONS", file)
    assert gate.platform_inventory()[1][key]["consumer"] == "pending"
    del document["review"][key]
    file.write_text(json.dumps(document), encoding="utf-8")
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


def test_dispatch_retirement_and_history_have_independent_evidence():
    _, review = gate.platform_inventory()
    assert {key for key, row in review.items() if row["consumer"] == "retired"} == {
        "POST /api/v1/decision/dispatch/execute",
        "POST /api/v1/decision/dispatch/consume",
        "POST /api/v1/decision/ledger",
    }
    assert review["GET /api/v1/decision/ledger"]["call_chain"][1] == "useDecisionLedger"
    assert all(review[key]["consumer"] == "web" for key in gate.DECISION_WEB_OPERATIONS)


@pytest.mark.parametrize(
    "change",
    ["lose_read", "lose_preview", "lose_post", "other_method", "other_owner", "wrong_router"],
)
def test_dispatch_retirement_cannot_mask_drift(change, tmp_path, monkeypatch):
    doc = json.loads(gate.PLATFORM_OPERATIONS.read_text(encoding="utf-8"))
    review = doc["review"]
    post = "POST /api/v1/decision/ledger"
    read = "GET /api/v1/decision/ledger"
    if change == "lose_read":
        del review[read]
    elif change == "lose_preview":
        del review["POST /api/v1/decision/dispatch/evaluate"]
    elif change == "lose_post":
        del review[post]
    elif change == "other_method":
        review[read] = review[post].copy()
    elif change == "other_owner":
        review[post]["owner"] = "weather"
    else:
        doc["mounts"][gate.PLATFORM_ROOT + "routers/decision_dispatch.py"].remove(post)
        doc["mounts"][gate.PLATFORM_ROOT + "routers/weather.py"].append(post)
    path = tmp_path / "operations.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(gate, "PLATFORM_OPERATIONS", path)
    with pytest.raises(ValueError, match="retired operations|decision UI|retirement evidence"):
        gate.platform_inventory()


@pytest.mark.parametrize(
    "before,after",
    [
        ('@router.post("/api/v1/decision/ledger")', '@router.get("/api/v1/decision/ledger")'),
        (
            'status_code=410, detail={"code": "legacy_ledger_retired"}',
            'status_code=200, detail={"code": "legacy_ledger_retired"}',
        ),
        ('detail={"code": "legacy_consumer_retired"}', 'detail={"code": "other"}'),
    ],
)
def test_dispatch_retirement_needs_an_actual_refusal(before, after, monkeypatch, tmp_path):
    from scripts.ci import s5_exec_01_writer_cutover_guard as cutover

    text = (gate.REPO / cutover.RETIRED_ROUTER).read_text(encoding="utf-8")
    assert text.count(before) == 1
    fake = tmp_path / cutover.RETIRED_ROUTER
    fake.parent.mkdir(parents=True)
    fake.write_text(text.replace(before, after), encoding="utf-8")
    monkeypatch.setattr(cutover, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="retired writer contract violated"):
        gate.platform_inventory()


def _with_review(change, tmp_path, monkeypatch):
    doc = json.loads(gate.PLATFORM_OPERATIONS.read_text(encoding="utf-8"))
    change(doc["review"])
    path = tmp_path / "operations.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(gate, "PLATFORM_OPERATIONS", path)


def test_no_other_operation_can_be_declared_retired(tmp_path, monkeypatch):
    _, review = gate.platform_inventory()
    other = next(
        key
        for key, row in review.items()
        if row["consumer"] != "retired" and key not in gate.DECISION_WEB_OPERATIONS
    )
    retired = review["POST /api/v1/decision/ledger"].copy()
    _with_review(lambda rows: rows.update({other: retired}), tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="retired operations must match"):
        gate.platform_inventory()


@pytest.mark.parametrize(
    "chain,accepted",
    [
        (["a", "b", "c"], True),
        (["a", "b", "c", "d", "c", "e", "f"], True),
        (["a", "b", "c", "d", "x", "e", "f"], False),
        (["a", "b", "c", "d"], False),
        (["a", " ", "c"], False),
        ([], False),
    ],
)
def test_a_client_is_named_by_a_whole_call_chain(chain, accepted, tmp_path, monkeypatch):
    key = "GET /api/v1/decision/ledger"
    _with_review(lambda rows: rows[key].update(call_chain=chain), tmp_path, monkeypatch)
    if accepted:
        assert gate.platform_inventory()[1][key]["call_chain"] == chain
    else:
        with pytest.raises(ValueError, match="invalid consumer evidence: " + key):
            gate.platform_inventory()


def test_a_path_with_only_retired_operations_is_not_counted_as_covered(tmp_path, monkeypatch):
    retired, read = "/api/v1/decision/dispatch/consume", "/api/v1/decision/ledger"
    report = tmp_path / "report.md"
    monkeypatch.setattr(gate, "collect_frontend_corpus", lambda: retired + read)
    monkeypatch.setattr(gate, "classify", lambda path, _rows: path)
    monkeypatch.setattr(gate, "collect_backend_routes", lambda: {retired: {"POST"}, read: {"GET"}})
    # The inventory needs the real classification of every route; the report needs only its result.
    inventory = (
        {},
        {
            "POST " + retired: {"consumer": "retired"},
            "POST " + read: {"consumer": "retired"},
            "GET " + read: {"consumer": "web"},
        },
    )
    monkeypatch.setattr(gate, "platform_inventory", lambda: inventory)
    monkeypatch.setattr(gate, "REPORT", report)
    monkeypatch.setattr(gate, "REPO", tmp_path)
    monkeypatch.setattr(gate, "load_config", lambda: {"core_endpoints": [], "classifications": []})
    gate.write_report()
    text = report.read_text(encoding="utf-8")
    assert f"| {retired} | 1 | 0 |" in text
    assert f"| {read} | 1 | 1 |" in text
