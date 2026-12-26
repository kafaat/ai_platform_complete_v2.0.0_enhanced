"""اختبارات نقيّة لرصد حلقة التنفيذ (api.execution_feedback).

تصنيف حالة الحلقة من سجلّات مُدامة فقط: لا قيد تنفيذ ⇒ unknown، لا نتيجة ⇒ unmeasured
(لا افتراض نجاح)، فشل ⇒ failed — رصد قراءة فقط، لا تلفيق.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

CORE = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

from api.execution_feedback import classify_loop, shape_execution_feedback  # noqa: E402


def test_classify_all_paths():
    assert (
        classify_loop(
            has_ledger=False, execution_outcome=None, has_outcome=False, outcome_success=None
        )
        == "execution_unknown"
    )
    assert (
        classify_loop(
            has_ledger=True, execution_outcome="failed", has_outcome=False, outcome_success=None
        )
        == "execution_failed"
    )
    assert (
        classify_loop(
            has_ledger=True, execution_outcome="executed", has_outcome=False, outcome_success=None
        )
        == "executed_unmeasured"
    )
    assert (
        classify_loop(
            has_ledger=True, execution_outcome="executed", has_outcome=True, outcome_success=None
        )
        == "executed_unmeasured"
    )
    assert (
        classify_loop(
            has_ledger=True, execution_outcome="executed", has_outcome=True, outcome_success=True
        )
        == "closed_ok"
    )
    assert (
        classify_loop(
            has_ledger=True, execution_outcome="executed", has_outcome=True, outcome_success=False
        )
        == "executed_off_plan"
    )


def test_no_ledger_is_unknown_not_assumed_executed():
    out = shape_execution_feedback([{"decision_id": "d1", "decision_type": "irrigation_plan"}])
    d = out["decisions"][0]
    assert d["loop_status"] == "execution_unknown"
    assert d["color"] == "gray"
    assert "لا يُفترَض تنفيذه" in d["note_ar"]
    assert out["totals"]["executed"] == 0


def test_executed_unmeasured_not_assumed_success():
    out = shape_execution_feedback(
        [{"decision_id": "d1", "execution_outcome": "executed", "has_outcome": False}]
    )
    d = out["decisions"][0]
    assert d["loop_status"] == "executed_unmeasured"
    assert d["outcome_measured"] is False
    assert "needs_data" in d["note_ar"]


def test_closed_ok_and_off_plan():
    out = shape_execution_feedback(
        [
            {
                "decision_id": "d1",
                "execution_outcome": "executed",
                "has_outcome": True,
                "outcome_success": True,
            },
            {
                "decision_id": "d2",
                "execution_outcome": "executed",
                "has_outcome": True,
                "outcome_success": False,
            },
        ]
    )
    statuses = {d["decision_id"]: d["loop_status"] for d in out["decisions"]}
    assert statuses["d1"] == "closed_ok"
    assert statuses["d2"] == "executed_off_plan"
    assert out["totals"]["closed_ok"] == 1
    assert out["totals"]["measured"] == 2


def test_failed_execution():
    out = shape_execution_feedback(
        [{"decision_id": "d1", "execution_outcome": "failed", "exec_note_ar": "انقطاع كهرباء"}]
    )
    d = out["decisions"][0]
    assert d["loop_status"] == "execution_failed"
    assert out["totals"]["failed"] == 1


def test_closure_rate_is_closed_over_executed():
    out = shape_execution_feedback(
        [
            {
                "decision_id": "d1",
                "execution_outcome": "executed",
                "has_outcome": True,
                "outcome_success": True,
            },
            {
                "decision_id": "d2",
                "execution_outcome": "executed",
                "has_outcome": True,
                "outcome_success": False,
            },
            {"decision_id": "d3", "execution_outcome": "executed", "has_outcome": False},
            {"decision_id": "d4", "execution_outcome": "failed"},
        ]
    )
    # المُنفَّذة = 3 (executed)؛ المغلقة بنجاح = 1 ⇒ 1/3.
    assert out["totals"]["executed"] == 3
    assert out["closure_rate"] == round(1 / 3, 3)


def test_empty_safe_closure_rate_none():
    out = shape_execution_feedback([], generated_at="2026-06-21T00:00:00+00:00")
    assert out["decision_count"] == 0
    assert out["closure_rate"] is None
    assert out["generated_at"] == "2026-06-21T00:00:00+00:00"
    assert out["provenance"]["calibrated"] == "not_applicable"


def test_outcome_without_bound_execution_is_not_counted_as_measured():
    out = shape_execution_feedback(
        [{"decision_id": "d1", "has_outcome": True, "outcome_success": True}]
    )
    assert out["decisions"][0]["loop_status"] == "execution_unknown"
    assert out["decisions"][0]["outcome_measured"] is False
    assert out["decisions"][0]["outcome_success"] is None
    assert out["totals"]["measured"] == 0


@pytest.mark.parametrize("execution_outcome", ["queued", "accepted", "running", "dispatched"])
def test_delivery_or_unknown_state_is_not_execution(execution_outcome):
    out = shape_execution_feedback(
        [
            {
                "decision_id": "d1",
                "execution_outcome": execution_outcome,
                "has_outcome": True,
                "outcome_success": True,
            }
        ]
    )
    assert out["decisions"][0]["loop_status"] == "execution_unknown"
    assert out["totals"]["closed_ok"] == 0


async def test_unavailable_source_is_not_empty_success(monkeypatch):
    """A pool of the real driver whose server refuses the connection."""
    from types import SimpleNamespace

    from api import platform_runtime
    from api.routers import execution_feedback as router
    from fastapi import HTTPException

    asyncpg = pytest.importorskip("asyncpg")
    monkeypatch.setenv("FEATURE_EXECUTION_FEEDBACK", "1")
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    pool = asyncpg.create_pool("postgresql://u:p@127.0.0.1:1/x", min_size=0, max_size=1)
    async with pool:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        with pytest.raises(HTTPException) as err:
            await router.execution_feedback_endpoint(
                user=SimpleNamespace(tenant_id="t", user_id="u", role="owner")
            )
    assert err.value.status_code == 503


async def test_slow_owner_plan_reads_are_bounded_and_unavailable(monkeypatch):
    import asyncio

    from api.routers import execution_feedback as router

    pending = peak = 0

    async def slow(row, head, tenant):
        nonlocal pending, peak
        pending += 1
        peak = max(peak, pending)
        try:
            await asyncio.sleep(10)
        finally:
            pending -= 1

    monkeypatch.setattr(router, "_bound_delivery", slow)
    monkeypatch.setattr(router, "_OWNER_PLAN_CONCURRENCY", 2)
    monkeypatch.setattr(router, "_OWNER_PLAN_TIMEOUT_S", 0.02)
    monkeypatch.setattr(router, "_OWNER_PLAN_BUDGET_S", 0.045)
    decisions = {f"d{i}": {"decision_id": f"d{i}"} for i in range(10)}
    rows = [{"run_row": d} for d in decisions.values()]
    evidence, unavailable, truncated = await asyncio.wait_for(
        router._collect_bound_deliveries(rows, decisions, "t"), timeout=0.5
    )
    assert evidence == {}
    assert unavailable == set(decisions)
    assert truncated is True
    assert peak == 2 and pending == 0


async def test_sealed_opening_cap_is_partial_without_owner_lookup(monkeypatch):
    from unittest.mock import AsyncMock

    from api.routers import execution_feedback as router

    check = AsyncMock()
    monkeypatch.setattr(router, "_MAX_OPENINGS", 2)
    monkeypatch.setattr(router, "_bound_delivery", check)
    decisions = {"d": {"decision_id": "d"}}
    evidence, unavailable, truncated = await router._collect_bound_deliveries(
        [{"run_row": decisions["d"], "openings": [{}, {}, {}]}], decisions, "t"
    )
    assert evidence == {} and unavailable == {"d"} and truncated is True
    check.assert_not_awaited()


@pytest.mark.parametrize("bad", ["stopped_event", "short_receipt", "stopped_owner", "future_end"])
def test_sealed_run_refuses_incomplete_stopped_or_future_completion(bad):
    from datetime import UTC, datetime, timedelta

    from api.execution_feedback import sealed_delivery

    state = {
        "authoritative": True,
        "bound": True,
        "tenant_id": "t",
        "execution_plan_id": "p",
        "decision_id": "d",
        "field_id": "f",
        "season_id": "s",
        "operation_type": "automatic_irrigation",
        "dispatch_authorization_id": "a",
        "constraints": {"opening_count": 1},
        "automatic_run": {
            "end_reason": "completed",
            "opening_count": 1,
            "execution_plan_id": "p",
            "decision_id": "d",
            "field_id": "f",
            "dispatch_authorization_id": "a",
            "ended_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            "openings": [{"run_opening": 1, "execution_request_id": "req"}],
        },
    }
    pointer = {
        "source": "automatic_run",
        "openings": 1,
        "signed_openings": 1,
        "ledger_event_digest": "a" * 64,
        "end_reason": "completed",
    }
    row = {
        "run_row": {"decision_id": "d", "execution_plan_id": "p"},
        "openings": [{}],
        "events": [{"source": "system", "payload": pointer}],
    }
    if bad == "stopped_event":
        pointer["end_reason"] = "field_rained_since"
    elif bad == "short_receipt":
        pointer["signed_openings"] = 2
    elif bad == "stopped_owner":
        state["automatic_run"]["end_reason"] = "closed_late"
    else:
        state["automatic_run"]["ended_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError, match="sealed execution evidence mismatch"):
        sealed_delivery(row, {"decision_id": "d", "field_id": "f"}, "t", state, max_openings=64)
