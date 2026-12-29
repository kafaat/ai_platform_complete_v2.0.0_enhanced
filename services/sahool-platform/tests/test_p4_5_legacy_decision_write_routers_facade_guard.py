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

from pathlib import Path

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
    src = (ROOT / "api/routers/decision_dispatch.py").read_text(encoding="utf-8")
    assert "_emit_domain_event" not in src, (
        "The retired dispatch path must never publish, mirror or write to the owner"
    )
    assert "_mirror_dispatch_to_service" not in src, (
        "The retired dispatch path must never publish, mirror or write to the owner"
    )
    assert "record_dispatch_decision" not in src, (
        "The retired dispatch path must never publish, mirror or write to the owner"
    )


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
    # Recommendations / phase-runtime / weather mirror at their own call sites,
    # each wrapped in try/except so a mirror failure is logged, never raised.  Anchor on the
    # awaited CALL (not the import) and use a generous window around it.
    for rel, needle in [
        # S5-EXEC-01 converts this witness: recommendations now has an earlier STRICT
        # authoritative service call whose failure MUST propagate after cutover. The final
        # occurrence is the pre-cutover mirror and alone must remain fail-soft.
        ("api/routers/recommendations.py", "await _mirror_recommendation_outcome_to_service("),
        ("api/phase_runtime_store.py", "await _mirror_learning_update_to_service("),
        ("api/routers/weather.py", "await _mirror_decision_to_service("),
    ]:
        text = (ROOT / rel).read_text(encoding="utf-8")
        idx = text.rindex(needle)
        window = text[max(0, idx - 1400) : idx + 1400]
        assert "try:" in window and "except Exception" in window, rel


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
