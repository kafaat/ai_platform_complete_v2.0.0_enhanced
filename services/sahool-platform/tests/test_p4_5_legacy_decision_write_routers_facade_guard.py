"""INTERIM decision-loop write-path guard (rescoped from the P4.5 facade-only contract).

Chosen interim architecture (temporary bridge, NOT the final state): sahool-platform is
the temporary Source of Record for the decision loop tables.  Each converted write path
therefore has a DUAL shape:

  1. it performs the AUTHORITATIVE platform DB write (``tenant_connection`` +
     ``INSERT INTO <loop_table>`` [+ ``_emit_domain_event`` where the pre-extraction code
     emitted one]) — this must succeed before the request returns success; and
  2. it BEST-EFFORT mirrors to decision-service via the ``decision_service_client`` facade,
     through a wrapper that never raises into the request path.

decision-service is explicitly NOT yet the system-of-record.  This guard replaces the old
"must not touch tenant_connection / must not INSERT" assertions, which are intentionally
false during the bridge, with the honest interim dual-path invariant.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, call

ROOT = Path(__file__).resolve().parents[1]


def _body(path: str, marker: str, next_marker: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    start = text.index(marker)
    end = text.index(next_marker, start)
    return text[start:end]


def test_decision_record_write_path_is_authoritative_then_mirrors() -> None:
    body = _body(
        "api/routers/decision_record.py",
        '@router.post("/api/v1/decision/record")',
        "\n\nclass OutcomePlannedIn",
    )
    # Authoritative platform write (temporary SoR).
    assert "tenant_connection" in body
    assert "INSERT INTO decision_record" in body
    assert "_emit_domain_event" in body
    # Best-effort, non-authoritative mirror.
    assert "_mirror_to_decision_service" in body
    assert "_mirror_decision_to_service" in body


def test_outcome_record_write_path_is_authoritative_then_mirrors() -> None:
    body = _body(
        "api/routers/decision_record.py",
        '@router.post("/api/v1/outcome/record")',
        '\n\n@router.get("/api/v1/decision/{decision_id}/lineage")',
    )
    assert "tenant_connection" in body
    assert "INSERT INTO outcome_record" in body
    assert "_emit_domain_event" in body
    assert "_mirror_to_decision_service" in body
    assert "_mirror_outcome_to_service" in body


def test_retired_dispatch_execute_cannot_persist_or_mirror() -> None:
    body = _body(
        "api/routers/decision_dispatch.py",
        '@router.post("/api/v1/decision/dispatch/execute")',
        '\n\n@router.post("/api/v1/decision/dispatch/consume")',
    )
    assert "status_code=410" in body
    assert "tenant_connection" not in body
    assert "INSERT INTO dispatch_decisions" not in body
    assert "_emit_domain_event" not in body
    assert "_mirror_dispatch_to_service" not in body


def test_recommendation_outcomes_write_path_is_authoritative_then_mirrors() -> None:
    body = _body(
        "api/routers/recommendations.py",
        '@router.post("/api/v1/recommendations/outcomes", status_code=201)',
        "\n\n# مُسجَّل أخيراً عمداً:",
    )
    assert "tenant_connection" in body
    assert "INSERT INTO recommendation_outcomes" in body
    assert "_mirror_recommendation_outcome_to_service" in body


def test_mirror_failure_can_never_raise_into_the_request_path() -> None:
    """Every mirror call site swallows exceptions (best-effort); no request fails on mirror."""
    # Shared helper in decision_record.py wraps the facade call in try/except + logger.warning.
    dr = (ROOT / "api/routers/decision_record.py").read_text(encoding="utf-8")
    start = dr.index("async def _mirror_to_decision_service")
    helper = dr[start : start + 900]
    assert "try:" in helper
    assert "except Exception" in helper
    assert "logger.warning" in helper
    # Dispatch is retired. Weather now relays committed rows in a dedicated helper.
    # Both remaining paths have an earlier strict owner call and a final best-effort
    # mirror. Only the latter belongs inside the logging exception handler.
    for rel, mirror in [
        ("api/routers/recommendations.py", "_mirror_recommendation_outcome_to_service"),
        ("api/phase_runtime_store.py", "_mirror_learning_update_to_service"),
    ]:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        calls = sorted(
            (
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Await)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == mirror
            ),
            key=lambda node: node.lineno,
        )
        assert len(calls) == 2, rel
        strict, best_effort = calls
        (guard,) = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Try)
            and any(isinstance(stmt, ast.Expr) and stmt.value is best_effort for stmt in node.body)
        ]
        assert strict.lineno < guard.lineno, rel
        (handler,) = guard.handlers
        assert isinstance(handler.type, ast.Name) and handler.type.id == "Exception", rel
        assert "logger.warning(" in ast.unparse(handler), rel
        assert not any(isinstance(node, ast.Raise) for node in ast.walk(handler)), rel


def test_weather_mirror_runs_after_commit_and_isolates_each_failure(monkeypatch, caplog):
    from api import decision_service_client as client

    # The authoritative cutover call inside the transaction must still propagate errors.
    # Only the queued, post-commit relay is best effort.
    tree = ast.parse((ROOT / "api/routers/weather.py").read_text(encoding="utf-8"))
    for route_name in (
        "weather_create_task_from_operation_plan",
        "weather_recommendation_from_operation_plan",
    ):
        route = next(
            fn for fn in tree.body if isinstance(fn, ast.AsyncFunctionDef) and fn.name == route_name
        )
        (transaction,) = [node for node in ast.walk(route) if isinstance(node, ast.AsyncWith)]
        (relay,) = [
            node
            for node in ast.walk(route)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "mirror_committed_weather_decisions"
        ]
        assert relay.lineno > transaction.end_lineno
        assert ast.unparse(relay.value.args[1]) == "after_commit"

    payloads = [{"decision_id": "first"}, {}, {"decision_id": "last"}]
    send = AsyncMock(side_effect=[TimeoutError("sensitive detail"), ValueError(), {}])
    monkeypatch.setattr(client, "record_decision", send)
    asyncio.run(client.mirror_committed_weather_decisions("tenant-1", payloads))
    assert send.await_args_list == [call(p, tenant_id="tenant-1") for p in payloads]
    assert "first (TimeoutError)" in caplog.text
    assert "unknown (ValueError)" in caplog.text
    assert "sensitive detail" not in caplog.text


def test_recommendation_cutover_service_failure_is_not_swallowed() -> None:
    """End-state witness: authoritative decision-service failure must fail the request."""
    text = (ROOT / "api/routers/recommendations.py").read_text(encoding="utf-8")
    start = text.index("if mode.strict_decision_service_required:")
    end = text.index("# Pre-cutover bridge:", start)
    branch = text[start:end]
    assert "await _mirror_recommendation_outcome_to_service(" in branch
    assert "try:" not in branch
    assert "except Exception" not in branch
    assert 'service_result.get("authoritative")' in branch
    assert 'service_result.get("persisted")' in branch


def test_decision_service_client_exposes_mirror_facade_functions(monkeypatch) -> None:
    from api.decision_service_client import decision_service_headers

    text = (ROOT / "api/decision_service_client.py").read_text(encoding="utf-8")
    for name in [
        "record_decision",
        "record_dispatch_decision",
        "record_outcome",
        "record_recommendation_outcome",
        "record_learning_update",
    ]:
        assert f"async def {name}" in text
    assert "DEFAULT_DECISION_SERVICE_URL" in text
    assert "X-Tenant-Id" in text
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "mirror-service-credential")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "unrelated-agent-credential")
    headers = decision_service_headers(
        tenant_id="tenant-1", authorization="Bearer user-session", recorded_by="user-1"
    )
    assert headers["Authorization"] == "Bearer mirror-service-credential"
    assert headers["X-Tenant-Id"] == "tenant-1"
    assert headers["X-Recorded-By"] == "user-1"
    assert "X-Agent-Token" not in headers


def test_decision_http_clients_reuse_only_the_verified_tls_context(monkeypatch):
    import ssl

    import httpx
    from api import decision_service_client as client

    clients = []
    requests = []
    original = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True}, headers={"Set-Cookie": "session=a; Path=/"})

    def make_client(**options):
        clients.append(options)
        return original(transport=httpx.MockTransport(respond), **options)

    monkeypatch.setenv("DECISION_SERVICE_URL", "https://decision.invalid")
    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    monkeypatch.setattr(client, "decision_service_auth_headers", lambda: {})
    asyncio.run(client.decision_get_json("/read", tenant_id="a"))
    asyncio.run(client.decision_post_json("/write", {}, tenant_id="b"))

    assert len(clients) == 2 and all(c["trust_env"] is False for c in clients)
    context = clients[0]["verify"]
    assert context is clients[1]["verify"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert [r.headers["X-Tenant-Id"] for r in requests] == ["a", "b"]
    assert "cookie" not in requests[1].headers
