"""Preserve historical dispatch names and track the active execution outbox owner."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from api import event_catalog  # noqa: E402
from api.event_bus import EventType  # noqa: E402

_DISPATCH_SRC = _PLATFORM / "api" / "routers" / "decision_dispatch.py"


def test_dispatch_event_members_exist():
    assert EventType["DISPATCH_DECISION_RECORDED"].value == "dispatch.decision.recorded"
    assert EventType["DISPATCH_EXECUTION_RECORDED"].value == "dispatch.execution.recorded"


def test_dispatch_events_are_historical_only():
    assert not event_catalog.is_registered("DISPATCH_DECISION_RECORDED")
    assert not event_catalog.is_registered("DISPATCH_EXECUTION_RECORDED")


def test_retired_handlers_can_only_check_flags_audit_and_refuse():
    tree = ast.parse(_DISPATCH_SRC.read_text(encoding="utf-8"))
    expected = {
        "execute_dispatch_endpoint": {404, 409, 410},
        "consume_dispatch_queue": {410},
        "record_execution_outcome": {410},
    }
    for handler, statuses in expected.items():
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == handler)
        found = set()
        audited = set()
        for statement in fn.body:
            for node in ast.walk(statement):
                assert not isinstance(node, (ast.Await, ast.Return, ast.Yield))
                if not isinstance(node, ast.Call):
                    continue
                assert isinstance(node.func, ast.Name)
                if node.func.id == "HTTPException":
                    code = next(kw.value for kw in node.keywords if kw.arg == "status_code")
                    found.add(ast.literal_eval(code))
                elif node.func.id == "_audit_retirement":
                    audited.add(ast.literal_eval(node.args[2]))
                else:
                    assert node.func.id in {"_dispatch_enabled", "get_platform_decision_sor_mode"}
        assert found == audited == statuses


def test_decision_service_emits_each_execution_transition_on_its_write_connection():
    owner = _PLATFORM.parent / "decision-service" / "persistence.py"
    tree = ast.parse(owner.read_text(encoding="utf-8"))
    expected = {
        "create_execution_request": "EXECUTION_REQUEST_CREATED",
        "claim_execution_request": "EXECUTION_REQUEST_CLAIMED",
        "record_execution_receipt": "EXECUTION_RECEIPT_RECORDED",
        "verify_execution_outcome": "EXECUTION_OUTCOME_VERIFIED",
    }
    for handler, event in expected.items():
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == handler)
        writes = [
            node.value
            for node in ast.walk(fn)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "emit_outbox_event"
        ]
        assert any(
            call.args
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == "conn"
            and any(
                kw.arg == "event_type"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == event
                for kw in call.keywords
            )
            for call in writes
        ), handler
