"""دورة حياة النشاط الحقليّ — أجزاء صرفة (بلا قاعدة).

يغطّي: آلة انتقالات الحالة على الصفّ نفسه (v319: planned→in_progress→done،
planned|in_progress→cancelled، planned→skipped؛ الحالة نفسها idempotent، غيرها 409)، وجسم
المسار (إنشاء أو أمر دورة حياة)، وخطّة الأمر (إنجاز/إلغاء/تصحيح/نسخة متقادمة)، دمج القيم الفعليّة في details بمفاتيح دفتر المدخلات، حمولة أحداث النشاط
(تاريخا الخطّة والتنفيذ)، وأنّ المُخطَّط لا يُصدِر *_STARTED، وأنّ الإعادة تُفضّل
performed_on على occurred_at، وتجميع الكمّيّة الفعليّة في دفتر المدخلات.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from api import idempotency
from api.api_models import ActivityCreateRequest
from api.event_bus import EventType
from api.event_replay import FieldStateReconstructor
from api.field_aggregate import (
    FieldInvariantError,
    activity_event_for,
    activity_event_payload,
    check_activity_transition,
    correction_stock_delta,
    journal_totals,
    lifecycle_event_payload,
    merge_activity_actuals,
    plan_activity_lifecycle,
)
from api.field_models import ActivityWriteRequest
from core.engines.input_traceability import InputApplication, build_input_ledger
from fastapi import HTTPException
from pydantic import ValidationError

pytestmark = pytest.mark.unit


# ─── آلة الانتقالات (v319: على الصفّ نفسه) ─────────────────────────────────


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("planned", "in_progress"),
        ("planned", "done"),
        ("planned", "skipped"),
        ("planned", "cancelled"),
        ("in_progress", "done"),
        ("in_progress", "cancelled"),
    ],
)
def test_lifecycle_transitions_apply(current, target):
    assert check_activity_transition(current, target) is True


@pytest.mark.parametrize("state", ["done", "skipped", "cancelled", "in_progress"])
def test_same_target_state_is_idempotent_noop(state):
    assert check_activity_transition(state, state) is False


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("done", "planned"),
        ("done", "in_progress"),
        ("done", "cancelled"),
        ("skipped", "done"),
        ("done", "skipped"),
        ("skipped", "planned"),
        ("cancelled", "done"),
        ("cancelled", "planned"),
        ("in_progress", "planned"),
        ("in_progress", "skipped"),
    ],
)
def test_other_transitions_refused_with_409(current, target):
    with pytest.raises(FieldInvariantError) as exc:
        check_activity_transition(current, target)
    assert exc.value.http_status == 409
    assert exc.value.code == "activity_transition_refused"


# ─── جسم المسار: إنشاء أو أمر دورة حياة ─────────────────────────────────────


def test_create_body_keeps_the_old_request_and_digest():
    body = ActivityWriteRequest(activity_type="spraying", performed_on="2026-03-01")
    assert not body.is_lifecycle
    old = ActivityCreateRequest(activity_type="spraying", performed_on="2026-03-01")
    assert body.create_request() == old
    assert idempotency.model_digest(body.create_request(), "f1") == idempotency.model_digest(
        old, "f1"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # لا نوع ولا معرّف
        {"transition": "complete", "activity_type": "spraying"},  # أمر بلا معرّف
        {"activity_id": "act_1"},  # معرّف بلا أمر
        {"activity_id": "act_1", "transition": "complete"},  # بلا نسخة متوقَّعة
        {
            "activity_id": "act_1",
            "transition": "complete",
            "expected_version": 1,
            "activity_type": "spraying",
        },  # حقول إنشاء في أمر
        {
            "activity_id": "act_1",
            "transition": "complete",
            "expected_version": 1,
            "details": {"quantity": 9},
        },  # الفعليّات حقول صريحة لا details
        {
            "activity_id": "act_1",
            "transition": "complete",
            "expected_version": 1,
            "actual_quantity": -1,
        },
        {"activity_id": "act_1", "transition": "finish", "expected_version": 1},
        {
            "activity_id": "act_1",
            "transition": "complete",
            "expected_version": 1,
            "details": {"notes": "x"},
        },  # ملاحظة لا تُحفَظ تُرفَض
        {
            "activity_id": "act_1",
            "transition": "cancel",
            "expected_version": 1,
            "details": {"phi_override": True},
        },
    ],
)
def test_malformed_bodies_are_422(kwargs):
    with pytest.raises(ValidationError):
        ActivityWriteRequest(**kwargs)


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "1e999", "-1", '"NaN"'])
def test_an_actual_that_is_not_a_finite_non_negative_number_is_a_422_response(raw):
    """NaN/Infinity in the raw body: the refusal itself used to fail to encode (500)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.post("/x")
    def _x(body: ActivityWriteRequest):
        return "accepted"

    client = TestClient(app, raise_server_exceptions=False)

    def status(key, value):
        body = '{"activity_id": "a", "transition": "complete", "expected_version": 1, "%s": %s}'
        headers = {"content-type": "application/json"}
        return client.post("/x", content=body % (key, value), headers=headers).status_code

    for key in ("actual_quantity", "actual_cost"):
        assert status(key, raw) == 422
        assert status(key, "0") == 200


def _cmd(transition, version=1, **kw):
    return ActivityWriteRequest(
        activity_id="act_1", transition=transition, expected_version=version, **kw
    )


def test_complete_defaults_to_today_and_refuses_the_future():
    today = datetime.now(UTC).date()
    assert _cmd("complete").execution_date() == today
    assert _cmd("complete", performed_on="2026-03-01").execution_date() == date(2026, 3, 1)
    stamp = datetime(2026, 3, 2, 6, 30, tzinfo=UTC)
    assert _cmd("complete", executed_at=stamp).execution_date() == date(2026, 3, 2)
    with pytest.raises(HTTPException) as exc:
        _cmd("complete", performed_on=(today + timedelta(days=3)).isoformat()).execution_date()
    assert exc.value.detail["code"] == "performed_on_in_future"
    with pytest.raises(HTTPException) as exc:
        _cmd("complete", performed_on="2026-03-01", executed_at=stamp).execution_date()
    assert exc.value.detail["code"] == "performed_on_mismatch"


# ─── خطّة دورة الحياة (نقيّة) ────────────────────────────────────────────────

_NOW = datetime(2026, 3, 4, 8, 0, tzinfo=UTC)


def _row(status="planned", version=1, **details):
    return {
        "activity_id": "act_1",
        "activity_type": "fertilization",
        "status": status,
        "version": version,
        "details": {"product_name": "يوريا", "quantity": 50, "unit": "kg", **details},
        "actuals": None,
        "performed_on": date(2026, 3, 1) if status == "done" else None,
    }


def _plan(row, cmd, performed=None):
    return plan_activity_lifecycle(row, cmd, actor_id="u-1", now=_NOW, performed=performed)


def test_complete_updates_the_same_row_with_actuals_who_and_when():
    plan = _plan(_row(), _cmd("complete", actual_quantity=42.5), date(2026, 3, 4))
    assert plan.status == "done" and not plan.noop
    c = plan.changes
    assert c["status"] == "done" and c["performed_on"] == date(2026, 3, 4)
    assert c["completed_at"] == _NOW and c["completed_by"] == "u-1"
    assert c["details"]["quantity"] == 42.5 and c["details"]["planned_quantity"] == 50
    assert c["actuals"] == {"actual_quantity": 42.5}
    entry = plan.journal_entry
    assert entry["kind"] == "completion" and entry["revision"] == 2
    assert entry["quantity_delta"] == 42.5 and entry["unit"] == "kg"
    assert plan.event == "FERTILIZER_APPLIED"
    assert plan.stock_delta is None  # لا دفعة مسمّاة ⇒ لا حركة مخزون


def test_complete_moves_the_named_batch_by_the_actual_quantity():
    plan = _plan(
        _row(inventory_batch_id="b1"), _cmd("complete", actual_quantity=40), date(2026, 3, 4)
    )
    assert plan.stock_delta == 40


def test_in_progress_completes():
    plan = _plan(_row("in_progress", 2), _cmd("complete", 2), date(2026, 3, 4))
    assert plan.status == "done" and plan.journal_entry["kind"] == "completion"


def test_replayed_complete_on_the_done_row_is_a_noop_without_a_second_completion():
    plan = _plan(_row("done", 2), _cmd("complete", 2), date(2026, 3, 4))
    assert plan.noop and plan.journal_entry is None and plan.stock_delta is None


def test_a_stale_version_is_a_409_conflict_not_a_second_completion():
    with pytest.raises(FieldInvariantError) as exc:
        _plan(_row("done", 2), _cmd("complete", 1), date(2026, 3, 4))
    assert exc.value.http_status == 409 and exc.value.code == "activity_version_conflict"
    assert exc.value.extra["current_status"] == "done"


def test_done_cannot_go_back_to_planned_or_be_cancelled():
    for transition in ("start", "cancel", "skip"):
        with pytest.raises(FieldInvariantError) as exc:
            _plan(_row("done", 2), _cmd(transition, 2))
        assert exc.value.http_status == 409


def test_cancel_consumes_nothing_and_records_who():
    plan = _plan(_row("in_progress", 2), _cmd("cancel", 2, reason="مطر"))
    assert plan.status == "cancelled" and plan.journal_entry is None
    assert plan.stock_delta is None and "details" not in plan.changes
    assert plan.changes["cancelled_by"] == "u-1" and plan.changes["status_reason"] == "مطر"


def test_cancel_or_start_with_execution_values_is_422():
    for transition in ("cancel", "start"):
        with pytest.raises(FieldInvariantError) as exc:
            _plan(_row(), _cmd(transition, actual_quantity=3))
        assert exc.value.code == "transition_has_no_execution"


def test_start_records_who_and_when_and_consumes_nothing():
    plan = _plan(_row(), _cmd("start"))
    assert plan.changes == {"status": "in_progress", "started_at": _NOW, "started_by": "u-1"}
    assert plan.journal_entry is None and plan.event == "ACTIVITY_RECORDED"


def test_correction_records_the_delta_with_a_reason():
    row = _row("done", 2, inventory_batch_id="b1")
    row["details"]["quantity"] = 42
    row["input_journal"] = [
        {"kind": "completion", "quantity_delta": 42, "stock_moved": True, "stock_quantity": 42}
    ]
    plan = _plan(row, _cmd("correct", 2, actual_quantity=45, reason="قراءة العدّاد"))
    entry = plan.journal_entry
    assert entry["kind"] == "correction" and entry["quantity_delta"] == 3
    assert entry["reason"] == "قراءة العدّاد" and plan.stock_delta == 3
    assert plan.changes["details"]["quantity"] == 45
    assert plan.event == "ACTIVITY_RECORDED"  # التصحيح لا يُعيد إصدار operation.*
    lower = _plan(row, _cmd("correct", 2, actual_quantity=40, reason="x"))
    assert lower.journal_entry["quantity_delta"] == -2 and lower.stock_delta == -2


def test_a_completion_that_moved_no_stock_is_never_corrected_into_stock():
    """F-D11 rollout: completed with the flag off, corrected with it on ⇒ no return of stock
    that was never deducted (live: 100 → 130 before the fix)."""
    row = _row("done", 2, inventory_batch_id="b1")
    row["input_journal"] = [{"kind": "completion", "quantity_delta": 50, "stock_moved": False}]
    plan = _plan(row, _cmd("correct", 2, actual_quantity=20, reason="x"))
    assert plan.journal_entry["quantity_delta"] == -30
    assert plan.stock_delta is None
    row["input_journal"] = []  # legacy done row: no completion entry at all
    assert _plan(row, _cmd("correct", 2, actual_quantity=20, reason="x")).stock_delta is None


def test_a_correction_moves_stock_from_what_was_actually_deducted():
    journal = [
        {"kind": "completion", "quantity_delta": 50, "stock_moved": True, "stock_quantity": 50},
        # a correction recorded while the flag was off: quantity moved to 40, stock did not
        {"kind": "correction", "quantity_delta": -10, "stock_moved": False},
    ]
    assert correction_stock_delta(journal, 45) == -5  # 50 deducted, 45 now applied
    assert correction_stock_delta(journal, 50) == 0
    assert correction_stock_delta([], 45) is None


def test_a_completion_recorded_with_nothing_to_deduct_is_corrected_into_stock():
    counted = {"kind": "completion", "stock_moved": False, "stock_quantity": 0.0}
    assert correction_stock_delta([counted], 40) == 40
    assert correction_stock_delta([{"kind": "completion", "stock_moved": False}], 40) is None


def test_a_moved_date_keeps_both_dates_in_the_entry():
    row = _row("done", 2)
    plan = _plan(row, _cmd("correct", 2, reason="x"), date(2026, 2, 1))
    entry = plan.journal_entry
    assert entry["performed_on_from"] == "2026-03-01" and entry["performed_on_to"] == "2026-02-01"
    kept = _plan(row, _cmd("correct", 2, actual_quantity=1, reason="x"), date(2026, 3, 1))
    assert "performed_on_from" not in kept.journal_entry and "performed_on" not in kept.changes


def test_v319_waits_a_bounded_time_for_its_lock():
    sql = (
        Path(__file__).resolve().parents[3] / "migrations/v319_activity_lifecycle.sql"
    ).read_text(encoding="utf-8")
    assert "SET LOCAL lock_timeout = '15s';" in sql.split("BEGIN;", 1)[1].split("ALTER TABLE")[0]


def test_lifecycle_events_carry_version_transition_and_delta():
    row = {
        "season_id": None,
        "activity_type": "fertilization",
        "status": "done",
        "scheduled_for": None,
        "performed_on": date(2026, 3, 4),
        "version": 3,
    }
    first = lifecycle_event_payload("f1", row, "correct", {"quantity_delta": 3, "cost_delta": None})
    second = lifecycle_event_payload(
        "f1", {**row, "version": 4}, "correct", {"quantity_delta": -4, "cost_delta": None}
    )
    assert first["version"] == 3 and first["transition"] == "correct"
    assert first["quantity_delta"] == 3
    assert first != second  # two same-day corrections are two distinct events


@pytest.mark.parametrize(
    ("row", "cmd", "code"),
    [
        (
            _row("planned"),
            _cmd("correct", actual_quantity=1, reason="x"),
            "activity_correction_requires_done",
        ),
        (_row("done"), _cmd("correct", actual_quantity=1), "correction_requires_reason"),
        (
            _row("done"),
            _cmd("correct", actual_unit="L", actual_quantity=1, reason="x"),
            "correction_changes_input_identity",
        ),
        (
            _row("done"),
            _cmd("correct", actual_quantity=50, reason="x"),
            "correction_changes_nothing",
        ),
        (
            {**_row("done"), "details": {"product": "يوريا"}},
            _cmd("correct", actual_product="مبيد", actual_quantity=1, reason="x"),
            "correction_changes_input_identity",
        ),
        (
            _row("done", quantity=-5),
            _cmd("correct", actual_cost=1, reason="x"),
            "activity_amount_invalid",
        ),
    ],
)
def test_correction_refusals(row, cmd, code):
    with pytest.raises(FieldInvariantError) as exc:
        _plan(row, cmd)
    assert exc.value.code == code


def test_journal_totals_sum_completion_and_corrections():
    journal = [
        {"kind": "completion", "quantity_delta": 42, "cost_delta": 900},
        {"kind": "correction", "quantity_delta": 3, "cost_delta": None},
    ]
    assert journal_totals(journal) == (45.0, 900.0)
    assert journal_totals([]) == (None, None)


# ─── دمج القيم الفعليّة ────────────────────────────────────────────────────


def test_merge_actuals_uses_ledger_keys_and_keeps_plan():
    planned = {"product_name": "يوريا", "quantity": 50, "unit": "kg", "note": "x"}
    merged = merge_activity_actuals(
        planned, {"actual_quantity": 42.5, "actual_unit": "kg", "actual_cost": 9000}
    )
    assert merged["quantity"] == 42.5
    assert merged["planned_quantity"] == 50  # الخطّة محفوظة لا ممحوّة
    assert merged["unit"] == "kg" and "planned_unit" not in merged  # لا تغيير
    assert merged["cost"] == 9000 and "planned_cost" not in merged  # لا خطّة سابقة
    assert merged["product_name"] == "يوريا" and merged["note"] == "x"
    assert planned["quantity"] == 50  # لا تعديل على المُدخَل


def test_merge_actuals_handles_none_details():
    assert merge_activity_actuals(None, {"actual_product": "NPK"}) == {"product_name": "NPK"}


# ─── أحداث النشاط ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("atype", ["planting", "irrigation", "harvest"])
def test_planned_never_emits_started(atype):
    assert activity_event_for(atype, "planned") == EventType.ACTIVITY_RECORDED
    assert activity_event_for(atype, "skipped") == EventType.ACTIVITY_RECORDED
    assert "STARTED" not in activity_event_for(atype, "done").name


def test_event_payload_carries_schedule_and_execution_dates():
    payload = activity_event_payload(
        "fld_1", None, "planting", "done", date(2026, 3, 1), date(2026, 3, 4)
    )
    assert payload == {
        "field_id": "fld_1",
        "season_id": None,
        "activity_type": "planting",
        "status": "done",
        "scheduled_for": "2026-03-01",
        "performed_on": "2026-03-04",
    }
    planned = activity_event_payload("fld_1", "s1", "harvest", "planned", "2026-06-01")
    assert planned["scheduled_for"] == "2026-06-01" and planned["performed_on"] is None


def _ev(event_type, occurred_at, payload):
    return {
        "event_type": event_type,
        "occurred_at": occurred_at,
        "event_id": "e1",
        "payload": payload,
    }


def test_replay_prefers_payload_performed_on_over_occurred_at():
    state = FieldStateReconstructor.reconstruct(
        "field",
        "F1",
        [
            _ev(
                "operation.planting.completed",
                "2026-03-20T10:00:00",  # مزامنة متأخّرة من الموبايل
                {"field_id": "F1", "performed_on": "2026-03-04"},
            ),
            _ev(
                "operation.harvest.completed",
                "2026-07-10T10:00:00",
                {"field_id": "F1", "performed_on": "2026-07-01"},
            ),
        ],
    )
    assert state.planting_date == "2026-03-04"
    assert state.harvest_date == "2026-07-01"


def test_replay_falls_back_to_occurred_at_for_legacy_events():
    state = FieldStateReconstructor.reconstruct(
        "field", "F1", [_ev("operation.planting.completed", "2026-03-20T10:00:00", {})]
    )
    assert state.planting_date == "2026-03-20T10:00:00"


# ─── دفتر المدخلات: الكمّيّة الفعليّة per منتج+وحدة ─────────────────────────


def test_input_ledger_aggregates_quantity_per_product_and_unit():
    apps = [
        InputApplication("fertilization", product_name="يوريا", quantity=40, unit="kg"),
        InputApplication("fertilization", product_name="يوريا", quantity=10.5, unit="kg"),
        InputApplication("fertilization", product_name="يوريا", quantity=2, unit="L"),
        InputApplication("fertilization", product_name="يوريا", quantity=None, unit="kg"),
        InputApplication("planting", product_name="بذور قمح", quantity=120, unit="kg", cost=5),
    ]
    out = build_input_ledger(apps, field_id="f1")
    # المفاتيح القائمة باقية.
    assert out["by_input_type"]["fertilizer"]["count"] == 4
    assert out["total_cost"] == 5
    rows = {(q["input_type"], q["product_name"], q["unit"]): q for q in out["quantities"]}
    kg = rows[("fertilizer", "يوريا", "kg")]
    assert kg["quantity"] == 50.5
    assert kg["n_applications"] == 3 and kg["n_without_quantity"] == 1
    assert rows[("fertilizer", "يوريا", "L")]["quantity"] == 2  # لا جمع عبر الوحدات
    assert rows[("seed", "بذور قمح", "kg")]["quantity"] == 120
    # ترتيب النَسَب: البذرة أوّلاً.
    assert out["quantities"][0]["input_type"] == "seed"


def test_input_ledger_quantity_absent_is_declared_not_zero():
    out = build_input_ledger([InputApplication("spraying", product_name="مبيد")], field_id="f1")
    (row,) = out["quantities"]
    assert row["quantity"] is None and row["n_without_quantity"] == 1


def test_empty_input_ledger_has_empty_quantities():
    assert build_input_ledger([], field_id="f1")["quantities"] == []
