"""اختبارات نقطة معاينة قرار التوزيع (routers/decision_dispatch) — استدعاء مباشر.

نختبر المعالِج مباشرةً (دالّة نقيّة: علم → check_guardrails → evaluate_dispatch)،
متفادين TestClient/المصادقة: العلم المُطفأ ⇒ 404؛ المُفعَّل ⇒ قرار صحيح (HALT يحجب،
الموافقة تُخلّص)، مع أثر dry_run/evaluated_by. لا تنفيذ، لا قاعدة.
"""

import api.main  # noqa: F401 — تهيئة api.main كاملةً قبل استيراد الموجِّه (تفادي دورة استيراد)
import pytest
from api.routers.decision_dispatch import (
    DispatchEvaluateRequest,
    evaluate_dispatch_endpoint,
)
from core.canonical_schemas import UserRole, UserSchema
from fastapi import HTTPException

pytestmark = pytest.mark.unit

_USER = UserSchema(
    user_id="u-eval",
    tenant_id="00000000-0000-0000-0000-000000000002",
    role=UserRole.OWNER,
    name_ar="مُعايِن",
)


def _req(**kw):
    base = dict(recommendation_id="rec1", action_type="irrigation", risk_level="LOW")
    base.update(kw)
    return DispatchEvaluateRequest(**base)


def test_flag_off_returns_404(monkeypatch):
    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    with pytest.raises(HTTPException) as e:
        evaluate_dispatch_endpoint(req=_req(), user=_USER)
    assert e.value.status_code == 404


def test_flag_on_low_risk_ready(monkeypatch):
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    out = evaluate_dispatch_endpoint(req=_req(risk_level="LOW"), user=_USER)
    assert out["state"] == "ready"
    assert out["executable"] is True
    assert out["dry_run"] is True
    assert out["evaluated_by"] == "u-eval"


def test_flag_on_pesticide_phi_blocks(monkeypatch):
    # PHI غير مُستوفى ⇒ خرق HALT ⇒ BLOCKED مهما كانت الموافقات.
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
    out = evaluate_dispatch_endpoint(
        req=_req(risk_level="LOW", pesticide_phi_satisfied=False, approvals_collected=99),
        user=_USER,
    )
    assert out["state"] == "blocked"
    assert out["executable"] is False
    assert "pesticide_phi" in out["halt_breaches"]


def test_flag_on_medium_pending_then_ready(monkeypatch):
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "yes")
    pending = evaluate_dispatch_endpoint(
        req=_req(action_type="fertilize", risk_level="MEDIUM", approvals_collected=0), user=_USER
    )
    assert pending["state"] == "pending_approval"
    ready = evaluate_dispatch_endpoint(
        req=_req(action_type="fertilize", risk_level="MEDIUM", approvals_collected=1), user=_USER
    )
    assert ready["state"] == "ready"


def test_flag_on_salinity_halt_via_guardrails(monkeypatch):
    # ملوحة تتجاوز عتبة المحصول بشدّة ⇒ HALT من check_guardrails ⇒ BLOCKED.
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "on")
    out = evaluate_dispatch_endpoint(
        req=_req(risk_level="HIGH", soil_ec_ds_m=12.0, crop_salinity_threshold_ds_m=4.0),
        user=_USER,
    )
    assert out["state"] == "blocked"
    assert any("salinity" in b for b in out["halt_breaches"])


async def test_execute_flag_off_returns_404(monkeypatch):
    # نقطة التنفيذ محروسة بنفس العلم — مُطفأة ⇒ 404 قبل أيّ قاعدة.
    from api.routers.decision_dispatch import DispatchExecuteRequest, execute_dispatch_endpoint

    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    req = DispatchExecuteRequest(recommendation_id="r", action_type="irrigation", risk_level="LOW")
    with pytest.raises(HTTPException) as e:
        await execute_dispatch_endpoint(req=req, user=_USER)
    assert e.value.status_code == 404


def test_shape_dispatch_row_decodes_jsonb_and_time():
    from datetime import UTC, datetime

    from api.routers.decision_dispatch import _shape_dispatch_row

    row = {
        "decision_id": "disp_1",
        "recommendation_id": "rec-9",
        "action_type": "irrigation",
        "field_id": "fld_1",
        "state": "ready",
        "risk_level": "LOW",
        "required_approvals": 0,
        "approvals_collected": 0,
        "halt_breaches": "[]",  # JSONB كنصّ خام من asyncpg
        "warn_breaches": '["salinity_high"]',
        "reason_ar": "محروس",
        "command": '{"device_id": "d1", "command": "open_valve"}',
        "exec_status": "queued",
        "created_by": "u1",
        "created_at": datetime(2026, 6, 16, 12, 0, tzinfo=UTC),
    }
    out = _shape_dispatch_row(row)
    assert out["warn_breaches"] == ["salinity_high"]
    assert out["halt_breaches"] == []
    assert out["command"]["command"] == "open_valve"
    assert out["created_at"].startswith("2026-06-16T12:00")
    # قيمة list أصلاً (لا نصّ) تمرّ كما هي
    row2 = dict(row, warn_breaches=["x"], command=None)
    out2 = _shape_dispatch_row(row2)
    assert out2["warn_breaches"] == ["x"]
    assert out2["command"] is None


async def test_unified_flag_off_returns_404(monkeypatch):
    from api.routers.decision_dispatch import (
        UnifiedDecisionRequest,
        unified_decision_endpoint,
    )

    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    req = UnifiedDecisionRequest(field_id="f1", signals=[])
    with pytest.raises(HTTPException) as e:
        await unified_decision_endpoint(req=req, user=_USER)
    assert e.value.status_code == 404


async def test_unified_reconciles_irrigation_vs_spray(monkeypatch):
    from api.routers.decision_dispatch import (
        DomainSignalIn,
        UnifiedDecisionRequest,
        unified_decision_endpoint,
    )

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    req = UnifiedDecisionRequest(
        field_id="f1",
        signals=[
            DomainSignalIn(
                domain="irrigation", action="irrigate", urgency="high", params={"water_mm": 20.0}
            ),
            DomainSignalIn(
                domain="pest",
                action="spray",
                urgency="medium",
                params={"needs_dry": True, "window_days": 3},
            ),
            DomainSignalIn(
                domain="economics", action="reduce_water", params={"water_budget_pct": 80.0}
            ),
        ],
    )
    out = await unified_decision_endpoint(req=req, user=_USER)
    assert out["state"] == "ready"
    assert out["dry_run"] is True
    assert out["reconciled_by"] == "u-eval"
    irr = next(a for a in out["action_plan"] if "irrig" in a["action"])
    assert irr["action"] == "defer_irrigation"
    assert irr["params"]["defer_hours"] == 24
    assert irr["params"]["water_mm"] == 16.0  # 20 * 0.80
    assert len(out["reconciliations_ar"]) == 2


async def test_unified_applies_water_optimization(monkeypatch):
    from api.routers.decision_dispatch import (
        DomainSignalIn,
        UnifiedDecisionRequest,
        unified_decision_endpoint,
    )

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    req = UnifiedDecisionRequest(
        field_id="f1",
        signals=[
            DomainSignalIn(
                domain="irrigation", action="irrigate", urgency="high", params={"water_mm": 20.0}
            ),
        ],
        min_mm_for_yield=12.0,  # يفعّل أمثَلة الماء (الشريحة 7)
    )
    out = await unified_decision_endpoint(req=req, user=_USER)
    irr = next(a for a in out["action_plan"] if "irrig" in a["action"])
    # أُمثِلت الكمّيّة إلى حدّ الغلّة تقريباً (خفضٌ مُخطَّط) مع إرفاق المفاضلة.
    assert irr["params"]["water_mm"] <= 20.0
    assert "optimization" in irr
    assert irr["optimization"]["requested_water_mm"] == 20.0
    assert irr["optimization"]["planned_reduction_mm"] >= 0


async def test_optimization_names_a_planned_reduction_not_water_saved(monkeypatch):
    """PLANNED-REDUCTION-NAMED-WATER-SAVED-IN-CROSS-DOMAIN-01: الخفضُ المُخطَّط ليس وفراً.

    كان ``optimization.water_saved_mm`` يعرض «المطلوب − المُخطَّط» ماءً موفَّراً قبل أيّ تطبيقٍ
    أو قياس. يُسمّى الآن خفضاً مُخطَّطاً ويحمل ``savings_claim`` غيرَ مُثبَت بعقد #1142.
    """
    from api.routers.decision_dispatch import (
        DomainSignalIn,
        UnifiedDecisionRequest,
        unified_decision_endpoint,
    )

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    req = UnifiedDecisionRequest(
        field_id="f1",
        signals=[
            DomainSignalIn(
                domain="irrigation", action="irrigate", urgency="high", params={"water_mm": 20.0}
            ),
        ],
        min_mm_for_yield=12.0,
    )
    out = await unified_decision_endpoint(req=req, user=_USER)
    irr = next(a for a in out["action_plan"] if "irrig" in a["action"])
    opt = irr["optimization"]
    assert "water_saved_mm" not in opt
    assert opt["planned_reduction_mm"] == round(
        opt["requested_water_mm"] - opt["applied_water_mm"], 2
    )
    assert opt["planned_reduction_mm"] > 0  # الحالة تُنتِج خفضاً فعلاً، فالشاهدُ ليس فارغاً
    claim = opt["savings_claim"]
    assert claim["status"] == "not_established"
    assert claim["basis"] == "requested_minus_planned"
    assert set(claim["evidence_required"]) == {
        "withdrawal_reduction",
        "consumption_reduction",
        "attribution",
        "economic_impact",
    }
    assert not any("وُفِّر" in t for t in opt["tradeoffs_ar"])


async def test_unified_halt_blocks(monkeypatch):
    from api.routers.decision_dispatch import (
        DomainSignalIn,
        UnifiedDecisionRequest,
        unified_decision_endpoint,
    )

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
    req = UnifiedDecisionRequest(
        field_id="f1",
        signals=[
            DomainSignalIn(domain="pest", action="spray", urgency="high"),
            DomainSignalIn(domain="governance", action="none", halt=True, reason_ar="PHI"),
        ],
    )
    out = await unified_decision_endpoint(req=req, user=_USER)
    assert out["state"] == "blocked"
    assert out["action_plan"] == []
    assert "PHI" in out["halt_reasons"]


async def test_read_endpoints_flag_off_404(monkeypatch):
    from api.routers.decision_dispatch import list_dispatch_decisions, list_dispatch_queue

    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    with pytest.raises(HTTPException) as e1:
        await list_dispatch_decisions(field_id=None, limit=50, user=_USER)
    assert e1.value.status_code == 404
    with pytest.raises(HTTPException) as e2:
        await list_dispatch_queue(limit=50, user=_USER)
    assert e2.value.status_code == 404


@pytest.mark.parametrize("flag", ["false", "true"])
async def test_legacy_consumer_cannot_drain_the_queue(monkeypatch, flag):
    from api.routers.decision_dispatch import consume_dispatch_queue

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", flag)
    with pytest.raises(HTTPException) as exc:
        await consume_dispatch_queue(channel="sms", limit=20, user=_USER)
    assert exc.value.status_code == 410
    assert exc.value.detail == {"code": "legacy_consumer_retired"}


async def test_ledger_history_flag_off_404(monkeypatch):
    from api.routers.decision_dispatch import list_execution_ledger

    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    with pytest.raises(HTTPException) as exc:
        await list_execution_ledger(field_id=None, decision_id=None, limit=50, user=_USER)
    assert exc.value.status_code == 404


@pytest.mark.parametrize("flag", ["false", "true"])
@pytest.mark.parametrize("outcome", ["executed", "failed", "maybe"])
async def test_legacy_ledger_cannot_record_an_outcome(monkeypatch, flag, outcome):
    from api.routers.decision_dispatch import LedgerRecordRequest, record_execution_outcome

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", flag)
    req = LedgerRecordRequest(decision_id="disp_1", outcome=outcome)
    with pytest.raises(HTTPException) as exc:
        await record_execution_outcome(req=req, user=_USER)
    assert exc.value.status_code == 410
    assert exc.value.detail == {"code": "legacy_ledger_retired"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"approvals_collected": 2},
        {"approvals_collected": 2, "params": {"field_id": "east", "recommendation_id": "other"}},
        {"risk_level": "LOW"},
    ],
)
async def test_execute_refuses_client_claimed_approval_without_dispatching(monkeypatch, overrides):
    # Even client-asserted approval or a ready evaluation cannot queue a valve command.
    from api import main
    from api.routers import decision_dispatch as route

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    # Any DB access would fail with 503 before the handler could return its retirement code.
    monkeypatch.setattr(main, "_DB_POOL", None)
    base = dict(
        recommendation_id="r",
        action_type="irrigation",
        risk_level="HIGH",
        field_id="pivot",
        device_id="dummy",
        command="open_valve",
    )
    req = route.DispatchExecuteRequest(**{**base, **overrides})
    with pytest.raises(HTTPException) as e:
        await route.execute_dispatch_endpoint(req=req, user=_USER)
    assert e.value.status_code == 410
    assert e.value.detail == {"code": "legacy_dispatch_retired"}


@pytest.mark.parametrize(
    "params",
    [
        {"water_budget_pct": "unavailable"},
        {"water_budget_pct": True},
        {"water_budget_pct": 150},
        {"water_mm": -1},
        {"water_mm": float("nan")},
    ],
)
def test_unified_rejects_corrupt_budget_inputs_as_validation_errors(params):
    from api.routers.decision_dispatch import DomainSignalIn
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        DomainSignalIn(domain="economics", action="reduce_water", params=params)


@pytest.mark.parametrize("params", [{"duration_sec": 60}, {"field_id": "east"}])
async def test_cutover_requires_the_governed_chain_without_previewing_a_command(
    monkeypatch, params
):
    from types import SimpleNamespace

    from api.routers import decision_dispatch as route

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    monkeypatch.setattr(
        route,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    req = route.DispatchExecuteRequest(
        recommendation_id="rec-9",
        action_type="irrigation",
        risk_level="LOW",
        field_id="pivot",
        device_id="valve-1",
        command="open_valve",
        params=params,
    )
    with pytest.raises(HTTPException) as exc:
        await route.execute_dispatch_endpoint(req=req, user=_USER)
    assert exc.value.status_code == 409
    assert exc.value.detail == {
        "code": "legacy_dispatch_writer_retired_after_decision_sor_cutover",
        "required_path": "decision-service governed execution chain",
    }


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"pesticide_phi_satisfied": False}, "blocked"),
        ({"risk_level": "HIGH"}, "pending_approval"),
        ({"risk_level": "LOW"}, "ready"),
    ],
)
async def test_retired_execute_keeps_a_redacted_tenant_denial(monkeypatch, extra, expected):
    import json
    from types import SimpleNamespace

    from api.routers import decision_dispatch as route
    from core.tenant_audit import TenantAuditLog, denial_row

    queued = []
    audit = TenantAuditLog(store=SimpleNamespace(enqueue=queued.append))
    monkeypatch.setattr(route, "AUDIT", audit)
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    body = {
        "recommendation_id": "private-recommendation",
        "action_type": "irrigation",
        "risk_level": "LOW",
        "field_id": "private-field",
        "device_id": "private-device",
        "command": "open_valve",
        "params": {"token": "private-token"},
        **extra,
    }
    req = route.DispatchExecuteRequest(**body)
    with pytest.raises(HTTPException) as exc:
        await route.execute_dispatch_endpoint(req, user=_USER)
    assert exc.value.status_code == 410
    assert audit.recent(tenant_id="other") == []
    (record,) = audit.recent(tenant_id=str(_USER.tenant_id))
    assert record["user_id"] == str(_USER.user_id)
    assert record["action"] == "execute"
    assert record["detail"]["preview_state"] == expected
    assert record["detail"]["status_code"] == 410 and record["detail"]["executed"] is False
    assert len(record["detail"]["recommendation_digest"]) == 64
    (pending,) = queued
    tenant, args = denial_row(pending)
    assert tenant == str(_USER.tenant_id) and args[0] == "denial:retired_dispatch"
    assert json.loads(args[2]) == record
    assert "private-" not in args[2] and "open_valve" not in args[2]


async def test_retirement_survives_an_audit_outage(monkeypatch):
    from api.routers import decision_dispatch as route

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(route.AUDIT, "record", unavailable)
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    req = route.DispatchExecuteRequest(**_req().model_dump())
    with pytest.raises(HTTPException) as exc:
        await route.execute_dispatch_endpoint(req, _USER)
    assert exc.value.status_code == 410
    assert exc.value.detail == {"code": "legacy_dispatch_retired"}
