import asyncio
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

pytestmark = pytest.mark.unit

P = Path(__file__).parents[1] / "services/sahool-platform/api/irrigation_manual_execution.py"
spec = importlib.util.spec_from_file_location("manual_execution", P)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


def recommendation(mode="manual_measured", nominal=100.0):
    now = datetime.now(UTC)
    return m.ManualRecommendationInput(
        execution_id="11111111-1111-1111-1111-111111111111",
        tenant_id="t",
        field_id="f",
        season_id="s",
        system_id="sys",
        recommendation_id="r",
        recommendation_digest="a" * 64,
        mode=mode,
        target_depth_mm=20,
        target_volume_m3=1000,
        nominal_flow_m3_h=nominal,
        valid_from=now,
        valid_until=now + timedelta(days=1),
        created_by="u",
    )


def confirmation(**kw):
    now = datetime.now(UTC)
    base = dict(
        started_at=now,
        stopped_at=now + timedelta(hours=10),
        completion_ratio=1,
        meter_start_m3=100,
        meter_end_m3=1100,
    )
    base.update(kw)
    return m.ManualExecutionConfirmation(**base)


def test_measured_meter_is_ledger_eligible():
    result = m.derive_manual_as_applied(recommendation(), confirmation())
    assert result.actual_volume_m3 == 1000
    assert result.actual_depth_mm == 20
    assert result.ledger_eligible is True


def test_estimated_is_not_ledger_eligible():
    c = confirmation(
        meter_start_m3=None, meter_end_m3=None, measured_flow_m3_h=None, estimated_flow_m3_h=100
    )
    result = m.derive_manual_as_applied(recommendation("manual_estimated"), c)
    assert result.quality == "estimated"
    assert result.ledger_eligible is False


def test_measured_mode_fails_closed_without_measurement():
    c = confirmation(
        meter_start_m3=None, meter_end_m3=None, measured_flow_m3_h=None, estimated_flow_m3_h=100
    )
    result = m.derive_manual_as_applied(recommendation(), c)
    assert "MEASURED_MODE_REQUIRES_MEASURED_EVIDENCE" in result.blocking_reasons
    assert result.ledger_eligible is False


def test_transition_chain_and_illegal_skip():
    assert m.transition_manual_execution(
        m.ManualExecutionState.RECOMMENDED, m.ManualExecutionState.APPROVED
    )
    with pytest.raises(ValueError):
        m.transition_manual_execution(
            m.ManualExecutionState.RECOMMENDED, m.ManualExecutionState.CONFIRMED
        )


def test_meter_regression_rejected():
    with pytest.raises(ValidationError):
        confirmation(meter_start_m3=1000, meter_end_m3=900)


def test_operator_declared_volume_is_accepted_but_not_ledger_eligible():
    c = confirmation(
        deviation_reason="partial run (test)",
        meter_start_m3=None,
        meter_end_m3=None,
        measured_flow_m3_h=None,
        manual_volume_m3=750,
        estimated_flow_m3_h=None,
    )
    result = m.derive_manual_as_applied(recommendation("manual_estimated"), c)
    assert result.actual_volume_m3 == 750
    assert result.quality == "operator_declared"
    assert result.ledger_eligible is False
    assert "OPERATOR_DECLARED_VOLUME_REQUIRES_INDEPENDENT_MEASUREMENT" in result.blocking_reasons


def test_operator_declared_volume_does_not_satisfy_measured_mode():
    c = confirmation(
        deviation_reason="partial run (test)",
        meter_start_m3=None,
        meter_end_m3=None,
        measured_flow_m3_h=None,
        manual_volume_m3=750,
        estimated_flow_m3_h=None,
    )
    result = m.derive_manual_as_applied(recommendation("manual_measured"), c)
    assert "MEASURED_MODE_REQUIRES_MEASURED_EVIDENCE" in result.blocking_reasons
    assert result.ledger_eligible is False


def test_incomplete_meter_pair_is_rejected():
    with pytest.raises(ValidationError):
        confirmation(meter_start_m3=100, meter_end_m3=None)


# MANUAL-COMPLETION-RATIO-SCALES-MEASURED-VOLUME-01: النسبةُ تقديرُ المشغِّل؛ لا تمسّ حجماً مقيساً أو مُعلَناً.
@pytest.mark.parametrize(
    ("kw", "quality", "volume"),
    [
        ({}, "measured_meter", 1000),  # العدّاد: 1100 − 100
        (
            {"meter_start_m3": None, "meter_end_m3": None, "measured_flow_m3_h": 100},
            "measured_flow",
            1000,  # 100 م³/س × 10 س صافية
        ),
        (
            {"meter_start_m3": None, "meter_end_m3": None, "manual_volume_m3": 700},
            "operator_declared",
            700,
        ),
    ],
)
def test_completion_ratio_never_rescales_an_observed_volume(kw, quality, volume):
    result = m.derive_manual_as_applied(
        recommendation(),
        confirmation(completion_ratio=0.5, deviation_reason="partial run (test)", **kw),
    )
    assert result.quality == quality
    assert result.actual_volume_m3 == volume
    assert result.completion_ratio_applied is False
    assert result.completion_ratio == 0.5  # يُحفَظ مُدخَلاً كما أُدخل، لا يُخفى


def test_measured_flow_volume_already_nets_out_interruptions_once():
    c = confirmation(
        meter_start_m3=None,
        meter_end_m3=None,
        measured_flow_m3_h=100,
        interruptions_minutes=120,
        completion_ratio=0.5,
        deviation_reason="two-hour interruption (test)",
    )
    result = m.derive_manual_as_applied(recommendation(), c)
    assert result.actual_runtime_h == 8
    assert result.actual_volume_m3 == 800  # لا 400: الانقطاع لا يُطرح مرّتين
    assert result.ledger_eligible is True


@pytest.mark.parametrize(
    ("kw", "rec_kw", "quality"),
    [
        ({"estimated_flow_m3_h": 100}, {}, "estimated"),
        ({}, {"nominal": 100.0}, "estimated_nominal"),
    ],
)
def test_completion_ratio_scales_only_an_estimate(kw, rec_kw, quality):
    c = confirmation(
        meter_start_m3=None,
        meter_end_m3=None,
        completion_ratio=0.5,
        deviation_reason="half run (test)",
        **kw,
    )
    result = m.derive_manual_as_applied(recommendation("manual_estimated", **rec_kw), c)
    assert result.quality == quality
    assert result.actual_volume_m3 == 500  # 100 × 10 س × 0.5
    assert result.completion_ratio_applied is True
    assert result.ledger_eligible is False  # التقدير لا يدخل الدفتر بالنسبة أو بدونها


def test_no_volume_evidence_is_not_reported_as_a_scaled_estimate():
    """مراجعة Copilot على #1142: لا تقديرَ يُحجَّم حين لا دليلَ حجمٍ أصلاً."""
    # zero volume is a −100% deviation, which the slice requires a reason for
    c = confirmation(
        meter_start_m3=None,
        meter_end_m3=None,
        completion_ratio=0.5,
        deviation_reason="no meter, no flow (test)",
    )
    result = m.derive_manual_as_applied(recommendation(nominal=None), c)
    assert "NO_VOLUME_EVIDENCE" in result.blocking_reasons
    assert result.completion_ratio_applied is False


# IRRIGATION-MANUAL-DEVIATION-UNEXPLAINED-01 — owner decision: beyond ±15% a reason is required.
@pytest.mark.parametrize("meter_end", [1100 - 151, 1100 + 151])  # 849 / 1151 m³ vs 1000 target
def test_a_deviation_beyond_fifteen_percent_without_a_reason_is_refused(meter_end):
    with pytest.raises(m.DeviationReasonRequired, match="DEVIATION_REASON_REQUIRED"):
        m.derive_manual_as_applied(recommendation(), confirmation(meter_end_m3=meter_end))


@pytest.mark.parametrize("meter_end", [1100 - 150, 1100 + 150])  # exactly ±15%
def test_a_deviation_within_fifteen_percent_needs_no_reason(meter_end):
    result = m.derive_manual_as_applied(recommendation(), confirmation(meter_end_m3=meter_end))
    assert result.deviation_reason is None
    assert abs(result.deviation_pct) == pytest.approx(0.15)


def test_the_stated_reason_is_kept_in_the_digested_as_applied_record():
    c = confirmation(meter_end_m3=700, deviation_reason="  pump tripped after 6h  ")
    result = m.derive_manual_as_applied(recommendation(), c)
    assert result.deviation_pct == pytest.approx(-0.4)
    assert result.deviation_reason == "pump tripped after 6h"
    assert result.target_depth_mm == 20


# IRRIGATION-MANUAL-EXECUTION-NOT-RECHECKED-AT-ACTION-01 — the live re-check (pure verdict).
_PLAN_NOW = datetime.now(UTC)


def _row(**kw):
    now = _PLAN_NOW
    base = {
        "execution_plan_id": "xplan_1",
        "decision_id": "dec_1",
        "plan_digest": "p" * 64,
        "valid_from": now - timedelta(hours=1),
        "valid_until": now + timedelta(hours=5),
    }
    base.update(kw)
    return base


def _state(**kw):
    base = {
        "status": "ok",
        "authoritative": True,
        "execution_plan_id": "xplan_1",
        "decision_id": "dec_1",
        "plan_digest": "p" * 64,
        "review_state": "approved",
        "decision_value_digest": "d" * 64,
        "current_decision_value_digest": "d" * 64,
        "bound": True,
        "operation_type": "manual_irrigation",
        "plan_state": "planned",
        "planned_start": (_PLAN_NOW - timedelta(hours=1)).isoformat(),
        "planned_end": (_PLAN_NOW + timedelta(hours=5)).isoformat(),
    }
    base.update(kw)
    return base


@pytest.mark.parametrize("target", ["RECOMMENDED", "APPROVED", "STARTED"])
def test_a_run_is_made_and_approved_before_its_window_opens_and_started_in_it(target):
    asked = []

    async def fetch(plan_id, *, tenant_id):
        asked.append((plan_id, tenant_id))
        return _state(advice_check={"refusal": None, "question": None})

    def recheck():
        return asyncio.run(
            m.live_plan_recheck(
                _row(valid_from=datetime.now(UTC) + timedelta(hours=1)),
                "t",
                fetch_state=fetch,
                conn=None,  # nothing is asked of the field
                target=m.ManualExecutionState[target],
            )
        )

    if target == "STARTED":
        with pytest.raises(m.ApprovedPlanRefused, match="EXECUTION_WINDOW_NOT_OPEN"):
            recheck()
    else:
        assert recheck() == {}
    assert asked == [("xplan_1", "t")]


def test_a_decision_service_too_old_to_say_is_asked_for_all_it_lists(monkeypatch):
    """It lists fifty decisions unless more are asked for, and the plan's may be an older one."""
    monkeypatch.syspath_prepend(str(P.parents[1]))
    from api import decision_service_client

    from shared.ai.advice_audit_receipt import CHECK_UNAVAILABLE, RECEIPT_KEY

    listed = [{"decision_id": f"dec_{n}", "decision_value": {}} for n in range(200, 1, -1)]
    listed.append({"decision_id": "dec_1", "decision_value": {RECEIPT_KEY: {"receipt_id": "r"}}})

    async def decisions(path, *, tenant_id, params):
        assert (path, tenant_id, params["field_id"]) == ("/v1/decisions", "t", "f")
        return {"decisions": listed[: params.get("limit", 50)]}

    monkeypatch.setattr(decision_service_client, "decision_get_json", decisions)

    async def old(plan_id, *, tenant_id):
        return _state(field_id="f")

    def recheck():
        return asyncio.run(
            m.live_plan_recheck(
                _row(), "t", fetch_state=old, conn=None, target=m.ManualExecutionState.APPROVED
            )
        )

    with pytest.raises(m.ApprovedPlanRefused, match=CHECK_UNAVAILABLE):
        recheck()
    listed[-1]["decision_value"] = {}  # the same decision, resting on no advice
    assert recheck() == {}


def test_an_unchanged_approved_plan_inside_its_window_may_start():
    assert m.approved_plan_violation(_row(), _state(), now=datetime.now(UTC)) is None


@pytest.mark.parametrize(
    ("state_kw", "row_kw", "reason"),
    [
        ({"authoritative": False}, {}, "APPROVED_PLAN_STATE_NOT_AUTHORITATIVE"),
        ({"plan_digest": "q" * 64}, {}, "APPROVED_PLAN_DIGEST_CHANGED"),
        ({"review_state": "rejected"}, {}, "APPROVAL_WITHDRAWN"),
        ({"current_decision_value_digest": "e" * 64}, {}, "APPROVED_DECISION_VERSION_CHANGED"),
        ({"decision_value_digest": None}, {}, "APPROVED_DECISION_VERSION_CHANGED"),
        ({"bound": False}, {}, "APPROVED_PLAN_NOT_BOUND"),
        ({"decision_id": "dec_other"}, {}, "APPROVED_DECISION_IDENTITY_MISMATCH"),
        ({}, {"valid_until": datetime.now(UTC) - timedelta(minutes=1)}, "EXECUTION_WINDOW_EXPIRED"),
        ({}, {"valid_from": datetime.now(UTC) + timedelta(hours=1)}, "EXECUTION_WINDOW_NOT_OPEN"),
    ],
)
def test_any_change_since_approval_fails_closed_at_start(state_kw, row_kw, reason):
    verdict = m.approved_plan_violation(_row(**row_kw), _state(**state_kw), now=datetime.now(UTC))
    assert verdict == reason


def test_at_confirm_the_executed_times_must_lie_inside_the_approved_window():
    row = _row()
    inside = m.approved_plan_violation(
        row,
        _state(),
        now=row["valid_until"] + timedelta(hours=3),  # confirmed late: not lost
        executed_from=row["valid_from"] + timedelta(minutes=10),
        executed_until=row["valid_until"] - timedelta(minutes=10),
    )
    assert inside is None
    outside = m.approved_plan_violation(
        row,
        _state(),
        now=datetime.now(UTC),
        executed_from=row["valid_from"] + timedelta(minutes=10),
        executed_until=row["valid_until"] + timedelta(minutes=1),
    )
    assert outside == "EXECUTED_OUTSIDE_APPROVED_WINDOW"


@pytest.mark.parametrize(
    ("state_kw", "reason"),
    [
        ({"operation_type": "fertilize"}, "APPROVED_PLAN_OPERATION_MISMATCH"),
        ({"operation_type": None}, "APPROVED_PLAN_OPERATION_MISMATCH"),
        ({"plan_state": None}, "APPROVED_PLAN_STATE_MISMATCH"),
        ({"plan_state": "executed"}, "APPROVED_PLAN_STATE_MISMATCH"),
        ({"planned_start": None}, "APPROVED_PLAN_WINDOW_UNVERIFIED"),
        ({"planned_end": "invalid"}, "APPROVED_PLAN_WINDOW_UNVERIFIED"),
        (
            {"planned_start": _PLAN_NOW.replace(tzinfo=None).isoformat()},
            "APPROVED_PLAN_WINDOW_UNVERIFIED",
        ),
        (
            {"planned_end": (_PLAN_NOW + timedelta(hours=5)).replace(tzinfo=None).isoformat()},
            "APPROVED_PLAN_WINDOW_UNVERIFIED",
        ),
        (
            {"planned_end": (_PLAN_NOW - timedelta(hours=1)).isoformat()},
            "APPROVED_PLAN_WINDOW_UNVERIFIED",
        ),
        (
            {"planned_start": (_PLAN_NOW + timedelta(minutes=5)).isoformat()},
            "APPROVED_PLAN_WINDOW_MISMATCH",
        ),
        (
            {"planned_end": (_PLAN_NOW - timedelta(minutes=5)).isoformat()},
            "APPROVED_PLAN_WINDOW_MISMATCH",
        ),
        # The local window lies inside the owner's wider one: still not the approved window.
        (
            {"planned_start": (_PLAN_NOW - timedelta(hours=2)).isoformat()},
            "APPROVED_PLAN_WINDOW_MISMATCH",
        ),
        (
            {"planned_end": (_PLAN_NOW + timedelta(hours=6)).isoformat()},
            "APPROVED_PLAN_WINDOW_MISMATCH",
        ),
    ],
)
def test_owner_window_and_operation_are_rechecked_at_both_actions(state_kw, reason):
    row = _row()
    state = _state(**state_kw)
    assert m.approved_plan_violation(row, state, now=_PLAN_NOW) == reason
    assert (
        m.approved_plan_violation(
            row,
            state,
            now=row["valid_until"] + timedelta(hours=1),
            executed_from=row["valid_from"],
            executed_until=row["valid_until"],
        )
        == reason
    )


@pytest.mark.parametrize("missing", ["planned_start", "planned_end"])
def test_a_plan_state_without_a_window_is_a_named_refusal(missing):
    state = _state()
    del state[missing]
    assert (
        m.approved_plan_violation(_row(), state, now=_PLAN_NOW) == "APPROVED_PLAN_WINDOW_UNVERIFIED"
    )


def test_owner_window_matches_instants_not_timestamp_spelling():
    row = _row(
        valid_from=datetime(2026, 12, 14, 19, tzinfo=UTC),
        valid_until=datetime(2026, 12, 14, 21, tzinfo=UTC),
    )
    state = _state(
        planned_start="2026-12-14T22:00:00+03:00",
        planned_end="2026-12-15T00:00:00+03:00",
    )
    assert m.approved_plan_violation(row, state, now=datetime(2026, 12, 14, 20, tzinfo=UTC)) is None
