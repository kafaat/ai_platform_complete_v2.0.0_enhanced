"""اختبارات نقطة معاينة قرار التوزيع (routers/decision_dispatch) — استدعاء مباشر.

نختبر المعالِج مباشرةً (دالّة نقيّة: علم → check_guardrails → evaluate_dispatch)،
متفادين TestClient/المصادقة: العلم المُطفأ ⇒ 404؛ المُفعَّل ⇒ قرار صحيح (HALT يحجب،
الموافقة تُخلّص)، مع أثر dry_run/evaluated_by. لا تنفيذ، لا قاعدة.
"""

import json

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


async def test_consume_flag_off_404(monkeypatch):
    from api.routers.decision_dispatch import consume_dispatch_queue

    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    with pytest.raises(HTTPException) as e:
        await consume_dispatch_queue(channel="sms", limit=20, user=_USER)
    assert e.value.status_code == 404


async def test_ledger_endpoints_flag_off_404(monkeypatch):
    from api.routers.decision_dispatch import (
        LedgerRecordRequest,
        list_execution_ledger,
        record_execution_outcome,
    )

    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    req = LedgerRecordRequest(decision_id="disp_1", outcome="executed")
    with pytest.raises(HTTPException) as e1:
        await record_execution_outcome(req=req, user=_USER)
    assert e1.value.status_code == 404
    with pytest.raises(HTTPException) as e2:
        await list_execution_ledger(field_id=None, decision_id=None, limit=50, user=_USER)
    assert e2.value.status_code == 404


async def test_ledger_record_bad_outcome_400(monkeypatch):
    # نتيجة مجهولة ⇒ 400 قبل أيّ قاعدة (fail-closed على مستوى المُدخل).
    from api.routers.decision_dispatch import LedgerRecordRequest, record_execution_outcome

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    req = LedgerRecordRequest(decision_id="disp_1", outcome="maybe")
    with pytest.raises(HTTPException) as e:
        await record_execution_outcome(req=req, user=_USER)
    assert e.value.status_code == 400


@pytest.mark.parametrize(
    "overrides",
    [
        {"approvals_collected": 2},
        {"approvals_collected": 2, "params": {"field_id": "east", "recommendation_id": "other"}},
        {"risk_level": "LOW"},
    ],
)
async def test_execute_refuses_client_claimed_approval_before_any_write(monkeypatch, overrides):
    # A request that claims approvals (or evaluates READY) must not queue a valve command:
    # live commands need the server-held decision → plan → authorization chain. No database
    # pool exists in this unit run, so a handler that reached tenant_connection would answer
    # get_pool's 503: the 409 below is the refusal coming before any connection or write.
    from api import main
    from api.routers import decision_dispatch as route

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    # No pool: the real tenant_connection would raise 503 on any DB access, so a 409 here is
    # a refusal before a connection is opened (and so before any write).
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
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "server_dispatch_authorization_required"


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


async def test_ready_refusal_previews_the_bound_command_or_names_its_error(monkeypatch):
    from api.routers import decision_dispatch as route

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    base = dict(
        recommendation_id="rec-9",
        action_type="irrigation",
        risk_level="LOW",
        field_id="pivot",
        device_id="valve-1",
        command="open_valve",
    )
    with pytest.raises(HTTPException) as ok:
        await route.execute_dispatch_endpoint(
            req=route.DispatchExecuteRequest(**base, params={"duration_sec": 60}), user=_USER
        )
    preview = ok.value.detail["command_preview"]
    assert ok.value.status_code == 409
    assert preview["payload"]["field_id"] == "pivot"
    assert preview["payload"]["recommendation_id"] == "rec-9"
    with pytest.raises(HTTPException) as bad:
        await route.execute_dispatch_endpoint(
            req=route.DispatchExecuteRequest(**base, params={"field_id": "east"}), user=_USER
        )
    assert bad.value.status_code == 409
    assert bad.value.detail["command_error"] == "command_field_id_mismatch"
    assert "command_preview" not in bad.value.detail


@pytest.mark.parametrize("mode", ["platform_sor", "shadow"])
async def test_retired_handlers_keep_valid_legacy_requests_read_only(monkeypatch, mode):
    from api.routers import decision_dispatch as route

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", mode)

    from api import platform_runtime

    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    # Positive control: historical reads need the real pool; retired paths must refuse first.
    with pytest.raises(HTTPException) as offline:
        await route.list_dispatch_queue(limit=1, user=_USER)
    assert offline.value.status_code == 503
    cases = [
        (route.consume_dispatch_queue, {"channel": "sms", "limit": 1}, "legacy_consumer_retired"),
        (
            route.execute_dispatch_endpoint,
            {"req": route.DispatchExecuteRequest(**_req().model_dump())},
            "legacy_dispatch_retired",
        ),
        (
            route.record_execution_outcome,
            {"req": route.LedgerRecordRequest(decision_id="disp_1", outcome="executed")},
            "legacy_ledger_retired",
        ),
    ]
    for handler, kwargs, code in cases:
        with pytest.raises(HTTPException) as refusal:
            await handler(user=_USER, **kwargs)
        assert refusal.value.status_code == 410
        assert refusal.value.detail == {"code": code}


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"pesticide_phi_satisfied": False, "action_type": "spray"}, "blocked"),
        ({"risk_level": "HIGH"}, "pending_approval"),
        ({"risk_level": "LOW"}, "ready"),
        ({"field_id": "private-field 12", "action_type": "private-action"}, "ready"),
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
        "field_id": "field-7",
        "device_id": "private-device",
        "command": "open_valve",
        "params": {"token": "private-token"},
        **extra,
    }
    req = route.DispatchExecuteRequest(**body)
    with pytest.raises(HTTPException) as exc:
        await route.execute_dispatch_endpoint(req, user=_USER)
    assert exc.value.status_code == 409
    assert audit.recent(tenant_id="other") == []
    (record,) = audit.recent(tenant_id=str(_USER.tenant_id))
    assert record["user_id"] == str(_USER.user_id)
    assert record["action"] == "execute"
    assert record["detail"]["preview_state"] == expected
    assert record["detail"]["status_code"] == 409 and record["detail"]["executed"] is False
    assert len(record["detail"]["recommendation_digest"]) == 64
    assert record["detail"]["reason_code"] == exc.value.detail["code"]
    assert record["detail"]["blocked_by"] == (["pesticide_phi"] if expected == "blocked" else [])
    readable = "field_id" not in extra
    assert record["detail"]["requested_field_id"] == ("field-7" if readable else "unreadable")
    assert record["detail"]["operation"] == (body["action_type"] if readable else "unlisted")
    (pending,) = queued
    tenant, args = denial_row(pending)
    assert tenant == str(_USER.tenant_id) and args[0] == "denial:retired_dispatch"
    assert json.loads(args[2]) == record
    assert "private-" not in args[2] and "open_valve" not in args[2]


async def test_one_recommendation_number_leaves_a_different_mark_in_each_tenant(monkeypatch):
    """Numbers repeat between tenants, and nobody may match one tenant's log with another's."""
    from api.routers import decision_dispatch as route
    from core.tenant_audit import TenantAuditLog

    audit = TenantAuditLog()
    monkeypatch.setattr(route, "AUDIT", audit)
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")

    async def mark(user, **named):
        req = route.DispatchExecuteRequest(**_req(**named).model_dump())
        with pytest.raises(HTTPException):
            await route.execute_dispatch_endpoint(req, user=user)
        kept = audit.recent(tenant_id=str(user.tenant_id))
        return [r["detail"]["recommendation_digest"] for r in kept]

    neighbour = UserSchema("u-eval", "00000000-0000-0000-0000-000000000003", UserRole.OWNER, "جار")
    (ours,), (theirs,) = await mark(_USER), await mark(neighbour)
    assert ours != theirs
    assert set(await mark(_USER)) == {ours}
    assert len(set(await mark(_USER, recommendation_id="rec2"))) == 2


async def test_each_retired_path_leaves_a_record_of_its_refusal(monkeypatch):
    from api.routers import decision_dispatch as route
    from core.tenant_audit import TenantAuditLog

    audit = TenantAuditLog()
    monkeypatch.setattr(route, "AUDIT", audit)
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
    for handler, kwargs in (
        (
            route.execute_dispatch_endpoint,
            {"req": route.DispatchExecuteRequest(**_req().model_dump())},
        ),
        (route.consume_dispatch_queue, {"channel": "sms", "limit": 1, "field_id": "field-8"}),
        (
            route.record_execution_outcome,
            {"req": route.LedgerRecordRequest(decision_id="disp_1", outcome="executed")},
        ),
    ):
        with pytest.raises(HTTPException) as refusal:
            await handler(user=_USER, **kwargs)
        assert refusal.value.status_code == 410
    kept = audit.recent(tenant_id=str(_USER.tenant_id))
    assert sorted(r["action"] for r in kept) == ["consume", "execute", "ledger"]
    assert all(r["detail"]["status_code"] == 410 for r in kept)
    assert {r["action"]: r["detail"]["reason_code"] for r in kept} == {
        "execute": "legacy_dispatch_retired",
        "consume": "legacy_consumer_retired",
        "ledger": "legacy_ledger_retired",
    }
    consumed = next(r for r in kept if r["action"] == "consume")
    assert consumed["detail"]["requested_field_id"] == "field-8"


async def test_a_refusal_while_the_feature_is_off_names_its_field_and_reason(monkeypatch):
    from api.routers import decision_dispatch as route
    from core.tenant_audit import TenantAuditLog

    audit = TenantAuditLog()
    monkeypatch.setattr(route, "AUDIT", audit)
    monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)
    req = route.DispatchExecuteRequest(**{**_req().model_dump(), "field_id": "field-9"})
    with pytest.raises(HTTPException) as refusal:
        await route.execute_dispatch_endpoint(req, _USER)
    assert refusal.value.status_code == 404
    (record,) = audit.recent(tenant_id=str(_USER.tenant_id))
    assert record["detail"]["reason_code"] == "dispatch_disabled"
    assert record["detail"]["requested_field_id"] == "field-9"
    assert record["detail"]["operation"] == req.action_type


def _denials(monkeypatch, *, on=True):
    from api.routers import decision_dispatch as route
    from core.tenant_audit import TenantAuditLog

    audit = TenantAuditLog()
    monkeypatch.setattr(route, "AUDIT", audit)
    if on:
        monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
        monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    else:
        monkeypatch.delenv("SAHOOL_DECISION_DISPATCH", raising=False)

    async def refused(handler, **kwargs):
        with pytest.raises(HTTPException) as refusal:
            await handler(user=_USER, **kwargs)
        (record,) = audit.recent(tenant_id=str(_USER.tenant_id))
        assert record["detail"]["status_code"] == refusal.value.status_code
        return refusal.value, record["detail"]

    return route, refused


async def test_the_operation_is_kept_under_whichever_word_names_it(monkeypatch):
    from core.dispatch_notification import OPERATION_OF

    for word, operation in {
        "irrigate": "irrigation",
        "irrigation": "irrigation",
        "urgent_spray": "spray",
        "fertilization": "fertilize",
        "reduce_water": "reduce_water",
        "harvest": "harvest",
        "spraying": "spray",
        "pesticide": "spray",
        "irrigation_advice": "irrigation",
        "soil_remediation": "soil_remediation",
        "open the north valve": "unlisted",
    }.items():
        route, refused = _denials(monkeypatch)
        req = route.DispatchExecuteRequest(**{**_req().model_dump(), "action_type": word})
        _, detail = await refused(route.execute_dispatch_endpoint, req=req)
        assert detail["operation"] == operation
    # The words the plan itself uses are on the list.
    from core.agronomic_decision import DomainSignal, Urgency, reconcile_decision

    wet = DomainSignal(domain="irrigation", action="irrigate", urgency=Urgency.HIGH)
    planned = reconcile_decision("field-7", [wet]).action_plan
    assert [OPERATION_OF[step.action] for step in planned] == ["irrigation"]


@pytest.mark.parametrize(
    "named,kept",
    [
        ("fld_0a1b2c3d4e5f", True),
        ("0b6f6f0e-7f3c-4a52-9d6e-0d8a3c1b2f44", True),
        ("aljawf_z1", True),
        ("field-7", True),
        ("sk_live_" + "51H8xQ2eZv", False),
        ("a" * 40, False),
        ("0551234567", False),
        ("password-2024", False),
        ("ahmed_1985", False),
        ("pump_12", False),
        ("field-482913", False),
        ("fld_0a1b2c", False),
        ("open_valve:dev-3", False),
        ("Ahmed.Saleh", False),
        ("fld_0a1b2c3d4e5f\n", False),
        ("\ud800", False),
        ("x" * 51, False),
    ],
)
async def test_only_the_shape_of_a_field_number_is_kept_as_written(monkeypatch, named, kept):
    route, refused = _denials(monkeypatch)
    _, detail = await refused(route.consume_dispatch_queue, limit=1, field_id=named)
    assert detail["requested_field_id"] == (named if kept else "unreadable")
    # Nothing derived from the text either.
    assert set(detail) == {"status_code", "reason_code", "executed", "requested_field_id"}
    assert kept or named not in json.dumps(detail, ensure_ascii=False)


async def test_the_reason_kept_is_the_code_of_the_refusal_and_no_text(monkeypatch):
    from types import SimpleNamespace

    def ledger(route, **fields):
        body = {"decision_id": "disp_1", "outcome": "executed", **fields}
        return {"req": route.LedgerRecordRequest(**body)}

    route, refused = _denials(monkeypatch, on=False)
    _, detail = await refused(route.consume_dispatch_queue, limit=1, field_id="field-3")
    assert (detail["reason_code"], detail["requested_field_id"]) == ("dispatch_disabled", "field-3")
    route, refused = _denials(monkeypatch, on=False)
    _, detail = await refused(route.record_execution_outcome, **ledger(route))
    assert detail["reason_code"] == "dispatch_disabled"

    route, refused = _denials(monkeypatch)
    _, detail = await refused(
        route.record_execution_outcome, **ledger(route, outcome="private outcome text")
    )
    assert detail == {"status_code": 400, "reason_code": "outcome_unknown", "executed": False}

    for said, code in (
        ({"code": "ADVICE_AUDIT_RECEIPT_UNVERIFIED", "why": "private"}, None),
        ("private text", "advice_refused"),
    ):
        route, refused = _denials(monkeypatch)

        async def unbound(_req, said=said):
            raise HTTPException(status_code=422, detail=said)

        monkeypatch.setattr(route, "refuse_unbound_advice", unbound)
        _, detail = await refused(route.record_execution_outcome, **ledger(route))
        assert detail["reason_code"] == (code or said["code"])
        assert "private" not in json.dumps(detail)

    route, refused = _denials(monkeypatch)
    strict = SimpleNamespace(strict_decision_service_required=True)
    monkeypatch.setattr(route, "get_platform_decision_sor_mode", lambda: strict)
    req = route.DispatchExecuteRequest(**{**_req().model_dump(), "field_id": "field-4"})
    answer, detail = await refused(route.execute_dispatch_endpoint, req=req)
    assert answer.status_code == 409 and detail["reason_code"] == answer.detail["code"]
    assert detail["requested_field_id"] == "field-4" and detail["operation"] == req.action_type


async def test_a_detail_that_cannot_be_made_leaves_the_refusal_and_its_reason(monkeypatch):
    def broken(_req):
        raise RuntimeError("private text")

    route, refused = _denials(monkeypatch)
    monkeypatch.setattr(route, "_preview_decision", broken)
    req = route.DispatchExecuteRequest(**_req().model_dump())
    answer, detail = await refused(route.execute_dispatch_endpoint, req=req)
    assert detail["status_code"] == answer.status_code and detail["reason_code"]
    assert "private" not in json.dumps(detail)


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
