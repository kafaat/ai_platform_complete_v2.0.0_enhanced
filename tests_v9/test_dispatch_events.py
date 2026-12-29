"""Legacy dispatch event identities remain readable after the platform queue retired."""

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


@pytest.mark.parametrize(
    "name,keys",
    [
        ("DISPATCH_DECISION_RECORDED", ["state", "action_type", "field_id", "exec_status"]),
        ("DISPATCH_EXECUTION_RECORDED", ["outcome", "decision_id", "field_id"]),
    ],
)
def test_legacy_event_schema_is_readable_without_advertising_a_live_producer(name, keys):
    event = event_catalog.get_event(name)
    assert event["historical_only"] is True
    assert event["payload_keys"] == keys
    assert name not in event_catalog.known_event_names(), "legacy queue cannot emit new events"
    assert not event_catalog.is_registered(name), "no active platform producer after E03"


def test_history_only_router_cannot_publish_events_or_mirror_dispatches():
    tree = ast.parse(_DISPATCH_SRC.read_text(encoding="utf-8"))
    calls = {
        ast.unparse(node.func).split(".")[-1]
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    assert {"fetch", "_shape_dispatch_row", "_shape_ledger_row"} <= calls
    forbidden = {
        "_emit_domain_event",
        "emit",
        "publish",
        "_mirror_dispatch_to_service",
        "record_dispatch_decision",
        "execute_dispatch",
    }
    assert calls.isdisjoint(forbidden), "legacy dispatch history must not send or publish anything"
