import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MAIN = (ROOT / "services/decision-service/main.py").read_text()
PERSIST = (ROOT / "services/decision-service/persistence.py").read_text()
MIGRATION = (ROOT / "services/decision-service/migrations/008_learning_attribution.sql").read_text()
ROUTER = (ROOT / "services/sahool-platform/api/routers/decision_review.py").read_text()


def test_wx10_13_contract_is_attribution_only():
    assert "/v1/outcomes/{outcome_id}/learning-attribution" in MAIN
    assert "create_learning_attribution" in MAIN
    segment = MAIN[MAIN.index('@app.post("/v1/outcomes/{outcome_id}/learning-attribution")') :]
    assert "persist_learning_update(" not in segment
    assert "model.fit" not in segment
    assert "redispatch" not in segment.lower()


def test_attribution_persistence_is_traceable_and_append_only():
    for token in (
        "decision_learning_attributions",
        "outcome_id",
        "decision_id",
        "execution_request_id",
        "evidence_snapshot_id",
        "model_id",
        "learning_state",
        "LEARNING_ATTRIBUTION_CREATED",
    ):
        assert token in PERSIST
    assert "verified_success" in PERSIST and "verified_failure" in PERSIST
    assert "label_outcome_mismatch" in PERSIST
    assert "evidence_snapshot_mismatch" in PERSIST
    assert "append-only" in MIGRATION
    assert "BEFORE UPDATE OR DELETE" in MIGRATION


def test_bff_proves_authoritative_attribution():
    # The BFF now delegates the proof to the shared client guard. Inspect the
    # attribution handler itself rather than matching checks in unrelated routes.
    router = ast.parse(ROUTER)
    handler_name = "create_learning_attribution_boundary"
    handlers = [node for node in router.body if isinstance(node, ast.AsyncFunctionDef)]
    handler = next(node for node in handlers if node.name == handler_name)
    source = ast.get_source_segment(ROUTER, handler)
    assert source is not None
    assert "/api/v1/outcomes/{outcome_id}/learning-attribution" in ROUTER
    assert "Permission.DECISION_LEARNING_ATTRIBUTE" in source
    named_calls = [node for node in ast.walk(handler) if isinstance(node, ast.Call)]
    named_calls = [node for node in named_calls if isinstance(node.func, ast.Name)]
    calls = [node for node in named_calls if node.func.id == "require_authoritative_response"]
    assert len(calls) == 1
    proof = calls[0]
    return_line = next(node.lineno for node in handler.body if isinstance(node, ast.Return))
    assert proof.lineno < return_line
    args = {kw.arg: ast.unparse(kw.value) for kw in proof.keywords}
    assert args["tenant_id"] == "str(user.tenant_id)"
    assert args["outcome_id"] == "outcome_id"
    assert ast.literal_eval(args["learning_state"]) == "attributed"
    required = set(ast.literal_eval(args["required"]))
    assert {"learning_attribution_id", "attributed_by", "attributed_at"} <= required
    for key in (
        "model_id",
        "feature_set_id",
        "attribution_method",
        "label",
        "evidence_snapshot_id",
    ):
        assert args[key] == f"req.{key}"
    # A delegated proof must still check both flags and the tenant on the owner reply.
    client = (ROOT / "services/sahool-platform/api/decision_service_client.py").read_text()
    functions = [node for node in ast.parse(client).body if isinstance(node, ast.FunctionDef)]
    guard = next(node for node in functions if node.name == "require_authoritative_response")
    guard_source = ast.get_source_segment(client, guard)
    assert guard_source is not None
    assert 'result.get("authoritative") is True' in guard_source
    assert 'result.get("persisted") is True' in guard_source
    assert 'result.get("tenant_id") == tenant_id' in guard_source
    assert "result.get(key) == value" in guard_source
    assert "HTTPException(" in guard_source
