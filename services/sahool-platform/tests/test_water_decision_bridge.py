import os
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from api.water_decision_bridge import build_candidate, process_water_deficit


def test_candidate_is_deterministic():
    kw = dict(
        tenant_id="11111111-1111-1111-1111-111111111111",
        field_id="f1",
        season_id="s1",
        ledger_date=date(2026, 7, 12),
        entry={"deficit_mm": 20, "confidence": 0.9},
        policy_version="v1",
    )
    a = build_candidate(**kw)
    b = build_candidate(**kw)
    assert a == b and a[2]["stage"] == "candidate"
    assert a[2]["decision_value"]["source_type"] == "water_ledger"


async def test_below_threshold_does_nothing(monkeypatch):
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_DECISION_THRESHOLD_MM", "10")
    out = await process_water_deficit(
        tenant_id="t",
        field_id="f",
        season_id="s",
        ledger_date=date.today(),
        entry={"deficit_mm": 9},
    )
    assert out["status"] == "below_threshold"


async def test_candidate_fail_closed_when_mirror(monkeypatch):
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    with patch(
        "api.decision_service_client.record_decision",
        AsyncMock(return_value={"persisted": False, "authoritative": False}),
    ):
        out = await process_water_deficit(
            tenant_id="t",
            field_id="f",
            season_id="s",
            ledger_date=date.today(),
            entry={"deficit_mm": 20},
        )
    assert out["status"] == "candidate_not_authoritative"


@pytest.mark.unit
async def test_auto_plan_chain_stops_before_authorization(monkeypatch):
    """W2-04: policy approval and the plan run; authorisation and execution never do."""
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_AUTO_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_EXECUTION_TARGET_ID", "pivot-1")
    mods = {
        "record_decision": AsyncMock(
            return_value={
                "persisted": True,
                "authoritative": True,
                "decision_value_digest": "c" * 64,
            }
        ),
        "review_decision": AsyncMock(return_value={"review_id": "rev1"}),
        "create_execution_plan": AsyncMock(return_value={"execution_plan_id": "plan1"}),
        "authorize_dispatch": AsyncMock(return_value={"dispatch_authorization_id": "auth1"}),
        "create_execution_request": AsyncMock(return_value={"execution_request_id": "req1"}),
    }
    with patch.multiple("api.decision_service_client", **mods):
        out = await process_water_deficit(
            tenant_id="t",
            field_id="f",
            season_id="s",
            ledger_date=date.today(),
            # قيدٌ ريُّه مقيس (لا أعلام) — شرطُ الاعتماد الآليّ بعد إغلاق الريّ المجهول.
            entry={
                "deficit_mm": 20,
                "depletion_mm": 60,
                "raw_mm": 40,
                "taw_mm": 100,
                "confidence": 0.8,
                "notes": [],
            },
        )
    assert out["status"] == "awaiting_human_authorization", out
    assert out["execution_plan_id"] == "plan1", out
    assert out["review_id"] == "rev1", out
    assert "dispatch_authorization_id" not in out, "the bridge must not authorise"
    assert "execution_request_id" not in out, "the bridge must not request execution"
    mods["authorize_dispatch"].assert_not_awaited()
    mods["create_execution_request"].assert_not_awaited()
    # The policy approves the version decision-service stored and reported (035).
    review_payload = mods["review_decision"].await_args.args[1]
    assert review_payload["decision_value_digest"] == "c" * 64, review_payload


@pytest.mark.unit
def test_bridge_needs_no_authorization_or_execution_client(monkeypatch):
    """W2-04: the bridge's client contract no longer contains authorise/execute.

    A decision-service client without ``authorize_dispatch``/``create_execution_request``
    is enough for the whole bridge path; the old bridge failed to import them."""
    import asyncio
    import sys
    import types

    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_AUTO_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_EXECUTION_TARGET_ID", "pivot-17")
    monkeypatch.setenv("WATER_DEFICIT_EXECUTION_TARGET_TYPE", "equipment")

    captured = {}
    fake = types.ModuleType("api.decision_service_client")

    async def record_decision(payload, **kwargs):
        return {"persisted": True, "authoritative": True}

    async def review_decision(*args, **kwargs):
        return {"review_id": "rev-1"}

    async def create_execution_plan(*args, **kwargs):
        captured.update(args[1])
        return {"execution_plan_id": "plan-1"}

    # W2-02: the client contract includes the shared AC-1 helpers. This fake keeps the
    # staged (not enforced) behaviour: no lineage bound, the candidate recorded unchanged.
    async def governed_candidate_lineage(**kwargs):
        return None

    async def submit_governed_candidate(payload, binding, *, tenant_id, record=None):
        return {"status": "recorded", "record": await record_decision(payload)}

    fake.governed_candidate_lineage = governed_candidate_lineage
    fake.submit_governed_candidate = submit_governed_candidate
    fake.record_decision = record_decision
    fake.review_decision = review_decision
    fake.create_execution_plan = create_execution_plan
    monkeypatch.setitem(sys.modules, "api.decision_service_client", fake)

    result = asyncio.run(
        process_water_deficit(
            tenant_id="tenant-1",
            field_id="field-1",
            season_id="season-1",
            ledger_date=date(2026, 7, 12),
            entry={
                "deficit_mm": 25.0,
                "depletion_mm": 65,
                "raw_mm": 40,
                "taw_mm": 100,
                "confidence": 0.9,
                "applied_water_status": "recorded",
            },
        )
    )
    assert result["status"] == "awaiting_human_authorization", result
    assert result["execution_target"] == {"target_type": "equipment", "target_id": "pivot-17"}, (
        result
    )
    assert result["recommended_irrigation_mm"] == 25.0, result
    assert captured["constraints"]["max_irrigation_mm"] == 25.0, captured
    assert captured["required_resources"] == [{"target_id": "pivot-17"}], captured


# ── UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01 ─────────────────────────────
#
# عجزٌ بُنِي على ريٍّ **قُرِئ صفراً لأنّه مجهول** (مزرعةٌ تروي من بئرٍ ولا تسجّل) هو حدٌّ
# أعلى للحاجة لا قياسُها. كان الجسرُ يعتمده آليّاً ويُرسل أمرَ ريٍّ بمقداره إلى المُشغِّل.


def _auto_mods():
    return {
        "record_decision": AsyncMock(
            return_value={
                "persisted": True,
                "authoritative": True,
                "decision_value_digest": "d" * 64,
            }
        ),
        "review_decision": AsyncMock(return_value={"review_id": "rev1"}),
        "create_execution_plan": AsyncMock(return_value={"execution_plan_id": "plan1"}),
        "authorize_dispatch": AsyncMock(return_value={"dispatch_authorization_id": "auth1"}),
        "create_execution_request": AsyncMock(return_value={"execution_request_id": "req1"}),
    }


def _arm_auto(monkeypatch):
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_AUTO_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_EXECUTION_TARGET_ID", "pivot-1")


@pytest.mark.unit
@pytest.mark.parametrize(
    "entry",
    [
        # كما يكتبه العامل ليومٍ بلا صفِّ ريّ (`irrigation_unobserved`).
        {"deficit_mm": 40.0, "confidence": 0.4, "notes": ["irrigation_unobserved"]},
        {"deficit_mm": 40.0, "confidence": 0.4, "applied_water_status": "unrecorded"},
        # صفٌّ موجودٌ بحجمٍ غائب — الاتّجاهُ نفسُه (الماءُ المضاف أدنى تقدير).
        {"deficit_mm": 40.0, "confidence": 0.4, "notes": ["irrigation_volume_untracked"]},
        # قيدٌ لا يُعلِن حالةَ الريّ أصلاً: الغيابُ لا يُقرأ «مُسجَّلاً».
        {"deficit_mm": 40.0, "confidence": 0.9},
    ],
)
async def test_unrecorded_irrigation_is_never_auto_executed(monkeypatch, entry):
    _arm_auto(monkeypatch)
    mods = _auto_mods()
    with patch.multiple("api.decision_service_client", **mods):
        out = await process_water_deficit(
            tenant_id="t", field_id="f", season_id="s", ledger_date=date.today(), entry=entry
        )
    assert out["status"] == "held_for_review_applied_water_unknown", out
    assert out["applied_water_status"] != "recorded"
    mods["review_decision"].assert_not_awaited()
    mods["create_execution_request"].assert_not_awaited()
    value = mods["record_decision"].await_args.args[0]["decision_value"]
    assert value["requires_human_review"] is True
    assert value["applied_water_status"] in {"unrecorded", "volume_untracked", "undeclared"}


@pytest.mark.unit
def test_candidate_names_the_applied_water_status_and_flags():
    _, _, payload = build_candidate(
        tenant_id="t",
        field_id="f",
        season_id="s",
        ledger_date=date(2026, 10, 15),
        entry={
            "deficit_mm": 40.0,
            "notes": ["irrigation_unobserved", "root_zone_texture_fallback"],
        },
        policy_version="v1",
    )
    value = payload["decision_value"]
    assert value["applied_water_status"] == "unrecorded"
    assert value["data_quality_flags"] == ["irrigation_unobserved", "root_zone_texture_fallback"]
    assert value["requires_human_review"] is True


@pytest.mark.unit
async def test_recorded_irrigation_still_auto_executes(monkeypatch):
    """الاتّجاهُ الآخر: ريٌّ مسجَّلٌ مقيس يبقى قابلاً للاعتماد الآليّ والتخطيط — لا تعطيلٌ شامل.

    W2-04: ينتهي المسار عند خطّةٍ معتمدة تنتظر مفوِّضاً بشريّاً، لا عند طلب تنفيذ."""
    _arm_auto(monkeypatch)
    mods = _auto_mods()
    with patch.multiple("api.decision_service_client", **mods):
        out = await process_water_deficit(
            tenant_id="t",
            field_id="f",
            season_id="s",
            ledger_date=date.today(),
            entry={
                "deficit_mm": 40.0,
                "depletion_mm": 80,
                "raw_mm": 40,
                "taw_mm": 120,
                "confidence": 0.7,
                "notes": [],
                "applied_water_status": "recorded",
            },
        )
    assert out["status"] == "awaiting_human_authorization", out
    assert out["applied_water_status"] == "recorded", out
    mods["create_execution_plan"].assert_awaited_once()
    mods["authorize_dispatch"].assert_not_awaited()
    mods["create_execution_request"].assert_not_awaited()


# ── W2-04 (owner decision 2026-11-16): stop at an approved plan, wait for a human ─────
#
# The bridge used one actor (``WATER_DEFICIT_POLICY_ACTOR``) to review, plan, authorise and
# request execution. decision-service refuses reviewer == authoriser under separation of
# duties (``persistence.authorize_dispatch``), so in production the auto path died at
# ``authorization_failed``. The stub below applies decision-service's own rule, loaded from
# its source, at the store-function level (no network, no fake connection).


def _decision_service_sod_rule():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "decision-service" / "persistence.py"
    spec = importlib.util.spec_from_file_location("_w204_decision_persistence", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.separation_of_duties_violation


class _SodDecisionService:
    """decision-service's review/plan/authorise/execute calls with its SoD refusal."""

    def __init__(self):
        self.violation = _decision_service_sod_rule()
        self.reviews: dict[str, str] = {}
        self.plans: dict[str, str] = {}
        self.authorize_calls: list[str] = []
        self.execute_calls: list[str] = []

    async def record(self, payload, **_kw):
        return {"persisted": True, "authoritative": True, "decision_value_digest": "e" * 64}

    async def review(self, decision_id, payload, *, tenant_id, reviewed_by):
        self.reviews[decision_id] = reviewed_by
        return {"review_id": f"rev:{decision_id}"}

    async def plan(self, decision_id, payload, *, tenant_id, created_by):
        plan_id = f"plan:{decision_id}"
        self.plans[plan_id] = decision_id
        return {"execution_plan_id": plan_id}

    async def authorize(self, plan_id, payload, *, tenant_id, authorized_by):
        self.authorize_calls.append(authorized_by)
        reviewed_by = self.reviews[self.plans[plan_id]]
        if self.violation(reviewed_by, authorized_by):
            return {"status": "forbidden", "reason": "separation_of_duties_violation"}
        return {"dispatch_authorization_id": f"auth:{plan_id}"}

    async def execute(self, auth_id, payload, *, tenant_id, requested_by):
        self.execute_calls.append(requested_by)
        return {"execution_request_id": f"req:{auth_id}"}

    def mods(self):
        return {
            "record_decision": self.record,
            "review_decision": self.review,
            "create_execution_plan": self.plan,
            "authorize_dispatch": self.authorize,
            "create_execution_request": self.execute,
        }


@pytest.mark.unit
async def test_sod_on_bridge_ends_awaiting_human_authorization(monkeypatch):
    """Acceptance: with SoD on, the path ends in ``awaiting_human_authorization`` and no
    authorisation or execution call is made. Negative control: the old bridge called
    ``authorize_dispatch`` as its own reviewer and ended in ``authorization_failed``."""
    _arm_auto(monkeypatch)
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "true")
    service = _SodDecisionService()
    with patch.multiple("api.decision_service_client", **service.mods()):
        out = await process_water_deficit(
            tenant_id="11111111-1111-1111-1111-111111111111",
            field_id="f",
            season_id="s",
            ledger_date=date(2026, 11, 16),
            entry={
                "deficit_mm": 30.0,
                "depletion_mm": 70,
                "raw_mm": 40,
                "taw_mm": 100,
                "confidence": 0.8,
                "applied_water_status": "recorded",
            },
        )
    assert out["status"] == "awaiting_human_authorization", out
    assert service.authorize_calls == [], f"bridge called authorize: {service.authorize_calls}"
    assert service.execute_calls == [], f"bridge requested execution: {service.execute_calls}"
    assert out["execution_plan_id"] == f"plan:{out['decision_id']}", out
    assert out["review_id"] == f"rev:{out['decision_id']}", out
    assert out["reviewed_by"] == "water-deficit-policy", out


@pytest.mark.unit
async def test_human_authoriser_completes_the_plan_the_bridge_left(monkeypatch):
    """The ids the bridge returns are what the existing authorise path needs: a human other
    than the policy reviewer is authorised; the policy actor itself is refused (which is why
    the bridge must stop)."""
    _arm_auto(monkeypatch)
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "true")
    service = _SodDecisionService()
    with patch.multiple("api.decision_service_client", **service.mods()):
        out = await process_water_deficit(
            tenant_id="11111111-1111-1111-1111-111111111111",
            field_id="f",
            season_id="s",
            ledger_date=date(2026, 11, 16),
            entry={
                "deficit_mm": 30.0,
                "depletion_mm": 70,
                "raw_mm": 40,
                "taw_mm": 100,
                "confidence": 0.8,
                "applied_water_status": "recorded",
            },
        )
    plan_id = out["execution_plan_id"]
    by_policy = await service.authorize(
        plan_id, {}, tenant_id="t", authorized_by=out["reviewed_by"]
    )
    assert by_policy.get("reason") == "separation_of_duties_violation", by_policy
    by_human = await service.authorize(plan_id, {}, tenant_id="t", authorized_by="farm-manager-1")
    assert by_human.get("dispatch_authorization_id") == f"auth:{plan_id}", by_human


@pytest.mark.unit
async def test_unknown_applied_water_still_holds_for_review_under_sod(monkeypatch):
    """W2-04 keeps the earlier hold: unknown applied water never reaches review or plan."""
    _arm_auto(monkeypatch)
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "true")
    service = _SodDecisionService()
    with patch.multiple("api.decision_service_client", **service.mods()):
        out = await process_water_deficit(
            tenant_id="11111111-1111-1111-1111-111111111111",
            field_id="f",
            season_id="s",
            ledger_date=date(2026, 11, 16),
            entry={"deficit_mm": 30.0, "notes": ["irrigation_unobserved"]},
        )
    assert out["status"] == "held_for_review_applied_water_unknown", out
    assert service.reviews == {} and service.plans == {}, (service.reviews, service.plans)
    assert service.authorize_calls == [] and service.execute_calls == [], "no dispatch"


# ── the version of the ledger row a proposal was read from ──────────────────────────────────
_ROW = {
    "deficit_mm": 20.0,
    "depletion_mm": 80.0,
    "taw_mm": 120.0,
    "raw_mm": 60.0,
    "confidence": 0.7,
    "applied_water_status": "recorded",
}


def _candidate(after=None, **figures):
    return build_candidate(
        tenant_id="t",
        field_id="f",
        season_id="s",
        ledger_date=date(2026, 12, 26),
        entry={**_ROW, **figures},
        policy_version="v1",
        after=after,
    )


@pytest.mark.unit
def test_a_proposal_keeps_the_version_of_its_row_and_its_id_is_of_that_version():
    decision_id, lineage, payload = _candidate()
    version = payload["decision_value"]["ledger_version"]
    assert version["figures"] == {
        **_ROW,
        "tenant_id": "t",
        "field_id": "f",
        "ledger_date": "2026-12-26",
    }
    # A label is not the balance.
    assert _candidate(notes=["root_zone_texture_fallback"])[0] == decision_id
    for name, other in {**dict.fromkeys(_ROW, 1.0), "applied_water_status": "unrecorded"}.items():
        moved = _candidate(**{name: other})
        assert moved[0] != decision_id and moved[1] != lineage, name
    assert _candidate(after=decision_id)[0] != decision_id


@pytest.mark.unit
@pytest.mark.parametrize(
    ("figures", "previous", "again"),
    [
        ({}, {}, False),
        ({"depletion_mm": 80.01, "deficit_mm": 20.01}, {}, False),
        ({"depletion_mm": 80.02, "deficit_mm": 20.02}, {}, True),
        ({"applied_water_status": "unrecorded"}, {}, True),
        ({"confidence": 0.4}, {}, True),
        ({"taw_mm": None}, {}, True),
        ({}, {"stated_since": True}, True),
        ({}, {"policy_version": "older"}, True),
    ],
)
async def test_the_same_balance_is_proposed_once_and_a_moved_one_again(
    monkeypatch, figures, previous, again
):
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_POLICY_VERSION", "v1")
    decision_id, _, payload = _candidate()
    recorder = AsyncMock(return_value={"persisted": True, "authoritative": True})
    with patch("api.decision_service_client.record_decision", recorder):
        out = await process_water_deficit(
            tenant_id="t",
            field_id="f",
            season_id="s",
            ledger_date=date(2026, 12, 26),
            entry={**_ROW, **figures},
            previous={
                "decision_id": decision_id,
                "policy_version": "v1",
                "ledger_version": payload["decision_value"]["ledger_version"],
                "stated_since": False,
                **previous,
            },
        )
    if not again:
        assert out == {"status": "already_proposed", "decision_id": decision_id}
        recorder.assert_not_awaited()
        return
    assert out["status"] == "candidate_created" and out["decision_id"] != decision_id, out
    recorded = recorder.await_args.args[0]
    assert recorded["decision_id"] == out["decision_id"]
    assert recorded["decision_value"]["ledger_version"] == out["ledger_version"]


@pytest.mark.unit
def test_every_proposal_of_a_day_has_an_event_of_its_own():
    from api.phase_runtime_workers import _water_deficit_dedup_key

    keys = {
        _water_deficit_dedup_key("t", "f", "2026-12-26", {**result, "status": "candidate_created"})
        for result in (
            {"decision_id": "a", "ledger_version": {}},
            {"decision_id": "b", "ledger_version": {}},
            {},
        )
    }
    assert len(keys) == 3


@pytest.mark.unit
async def test_only_an_opening_of_a_ledger_proposal_is_checked_and_no_answer_is_no_yes(monkeypatch):
    from types import SimpleNamespace

    from api.water_decision_bridge import checked_ledger_version
    from fastapi import HTTPException

    monkeypatch.setenv("DECISION_SERVICE_URL", "http://127.0.0.1:1")  # nobody answers there
    user = SimpleNamespace(tenant_id="11111111-1111-1111-1111-111111111111", user_id="u")

    async def checked(decision_id, command, target="equipment"):
        request = {
            "decision_id": decision_id,
            "target_type": target,
            "execution_plan_id": "p",
            "target_id": "valve",
            "command_payload": command,
        }
        return await checked_ledger_version("a", request, user=user)

    assert await checked("dec_1", {"command": "open"}) is None
    assert await checked("wtrdec_1", {"command": "close"}) is None
    assert await checked("wtrdec_1", {"cmd": "stop"}) is None
    for asked in (
        ({"command": "open"},),
        ({"command": "close", "payload": {"cmd": "open"}},),
        ({},),
        ({"command": "close", "instruction": "irrigate"}, "task"),
    ):
        with pytest.raises(HTTPException) as refused:
            await checked("wtrdec_1", *asked)
        assert refused.value.status_code == 503
        assert refused.value.detail["code"] == "water_ledger_check_unavailable"


@pytest.mark.unit
@pytest.mark.parametrize("authorization", ["a", None])
async def test_an_opening_nobody_can_answer_for_waits(monkeypatch, authorization):
    from types import SimpleNamespace

    from api.water_decision_bridge import ledger_opening_blocker
    from fastapi import HTTPException

    monkeypatch.setenv("DECISION_SERVICE_URL", "http://127.0.0.1:1")  # nobody answers there
    with pytest.raises(HTTPException) as unknown:
        await ledger_opening_blocker(
            actor=SimpleNamespace(tenant_id="11111111-1111-1111-1111-111111111111", user_id="u"),
            field_id="f",
            device_id="valve",
            dispatch_authorization_id=authorization,
            execution_plan_id="p",
        )
    assert (unknown.value.status_code, unknown.value.detail) == (503, "water_preopen_unavailable")


def _owner_says(monkeypatch, **changed) -> None:
    """decision-service's answer about a plan of a ledger proposal; "absent" takes a key out."""
    plan = {
        "decision_id": "wtrdec_1",
        "field_id": "f",
        "decided_at": "2026-12-26T06:00:00+00:00",
        "dispatch_authorization_id": "a",
        "execution_plan_id": "p",
        "execution_request": None,
        "ledger_version": _candidate()[2]["decision_value"]["ledger_version"],
        "ledger_day": {"newer_decision_id": None, "requested_decision_id": None},
        **changed,
    }
    plan = {key: value for key, value in plan.items() if value != "absent"}

    async def state(_plan_id, *, tenant_id):
        return plan

    monkeypatch.setattr("api.decision_service_client.get_execution_plan_state", state)


def _unusable(refused) -> bool:
    """The answer itself was no use. (No ledger to ask is a 503 as well, for another reason.)"""
    from api.irrigation_automatic_reservation import AutomaticReservationRefused

    return isinstance(refused.value.__cause__, AutomaticReservationRefused)


async def _asked_to_execute(**changed):
    from types import SimpleNamespace

    from api.water_decision_bridge import checked_ledger_version

    request = {
        "decision_id": "wtrdec_1",
        "execution_plan_id": "p",
        "target_type": "equipment",
        "target_id": "valve",
        "command_payload": {"command": "open"},
        **changed,
    }
    return await checked_ledger_version(
        "a", request, user=SimpleNamespace(tenant_id="t", user_id="u")
    )


async def _asked_to_open(authorization="a"):
    from types import SimpleNamespace

    from api.water_decision_bridge import ledger_opening_blocker

    return await ledger_opening_blocker(
        actor=SimpleNamespace(tenant_id="t", user_id="u"),
        field_id="f",
        device_id="valve",
        dispatch_authorization_id=authorization,
        execution_plan_id="p",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "said",
    [{"ledger_version": "absent"}, {"ledger_day": "absent"}, {"ledger_day": None}]
    + [{"decided_at": "absent"}],
)
async def test_an_older_decision_service_leaves_the_question_open(monkeypatch, said):
    from fastapi import HTTPException

    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "k" * 48)
    _owner_says(monkeypatch, **said)
    with pytest.raises(HTTPException) as refused:
        await _asked_to_execute()
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "water_ledger_check_unavailable" and _unusable(refused)
    with pytest.raises(HTTPException) as unknown:
        await _asked_to_open()
    assert (unknown.value.status_code, unknown.value.detail) == (503, "water_preopen_unavailable")
    assert _unusable(unknown)


@pytest.mark.unit
@pytest.mark.parametrize("operation", ["stop_irrigation", " Close_Valve ", "irrigation", None])
async def test_a_person_is_sent_to_stop_without_asking_the_ledger(monkeypatch, operation):
    from fastapi import HTTPException

    _owner_says(monkeypatch, operation_type=operation, target_zone_ids=["North block", "7"])
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "short")  # nothing here could vouch for a row
    stops = operation not in ("irrigation", None)
    for command, waits in (
        ({}, not stops),
        ({"command": "close"}, not stops),
        ({"command": "close", "zone_id": "North block"}, not stops),
        ({"action": "close", "field_id": "North block"}, not stops),
        ({"command": "close", "zone_id": 7}, not stops),
        ({"command": "close", "payload": {"field_id": "7"}}, not stops),
        # A place the plan does not name. The owner of the plan refuses it as another zone's.
        ({"command": "close", "zone_id": "South block"}, True),
        ({"action": "close", "field_id": "f1"}, True),
        ({"command": "close", "zone_id": 8}, True),
        ({"command": {"name": "close"}}, True),
        ({"instruction": "go and stop"}, True),
        ({"action": "open_valve"}, True),
        ({"payload": {"payload": {"command": "open"}}}, True),
        ({"amount_mm": 20}, True),
        ({"command": "open"}, True),
        ({"cmd": "open"}, True),
        ({"payload": {"command": "open"}}, True),
        ({"command": "close", "payload": {"cmd": "open"}}, True),
    ):
        asked = _asked_to_execute(target_type="task", command_payload=command)
        if not waits:
            assert await asked is None
            continue
        with pytest.raises(HTTPException) as refused:
            await asked
        if stops:  # no question to the ledger could let it pass: it is told how it does
            assert refused.value.status_code == 409
            assert refused.value.detail["code"] == "water_ledger_stop_task_says_more"
            assert "بأمر الإيقاف وحده" in refused.value.detail["message_ar"]
            assert "انتظِر" not in refused.value.detail["message_ar"]
        else:
            assert refused.value.detail["code"] == "water_ledger_check_unavailable"


@pytest.mark.unit
async def test_a_credential_too_short_to_sign_vouches_for_nothing(monkeypatch):
    from fastapi import HTTPException

    _owner_says(monkeypatch)
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "k" * 31)
    with pytest.raises(HTTPException) as refused:
        await _asked_to_execute()
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "water_ledger_check_unavailable" and _unusable(refused)


@pytest.mark.unit
async def test_an_opening_is_known_by_its_plan_and_its_authorization(monkeypatch):
    from fastapi import HTTPException

    # No proposal of the bridge: an older decision-service is answered about it as well.
    ordinary = {"decision_id": "dec_1", "ledger_version": None, "ledger_day": "absent"}
    _owner_says(monkeypatch, **ordinary)
    assert await _asked_to_open() is None
    with pytest.raises(HTTPException) as unknown:  # the plan is not the authorized one
        await _asked_to_open("another")
    assert unknown.value.status_code == 503
    for nobody in (None, ""):  # a plan of no decision is nobody's
        _owner_says(monkeypatch, **ordinary | {"decision_id": nobody})
        with pytest.raises(HTTPException) as unknown:
            await _asked_to_open()
        assert unknown.value.status_code == 503 and _unusable(unknown)
    for mismatch in ({"field_id": "another"}, {"dispatch_authorization_id": "another"}):
        _owner_says(monkeypatch, **mismatch)
        assert await _asked_to_open() == "water_ledger_decision_not_current", mismatch
    # The owner says that the depth is a ledger's, whatever the decision is called.
    _owner_says(monkeypatch, decision_id="dec_1", field_id="another")
    assert await _asked_to_open() == "water_ledger_decision_not_current"


@pytest.mark.unit
@pytest.mark.parametrize("figure", [float("nan"), float("inf")])
async def test_a_row_that_holds_no_number_is_not_proposed(monkeypatch, figure):
    """Named, so that the event says why. (The worker already skipped such a field alone.)"""
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
    recorder = AsyncMock()
    with patch("api.decision_service_client.record_decision", recorder):
        for column in ("deficit_mm", "taw_mm"):
            out = await process_water_deficit(
                tenant_id="t",
                field_id="f",
                season_id="s",
                ledger_date=date(2026, 12, 26),
                entry={**_ROW, column: figure},
            )
            assert out == {"status": "blocked:water_ledger_row_unreadable"}
    recorder.assert_not_awaited()


@pytest.mark.parametrize(
    "status, reason, reworded",
    [
        (409, "water_ledger_proposal_superseded", True),
        (503, "water_ledger_proposal_superseded", False),
        (409, "execution_plan_id_mismatch", False),
    ],
)
def test_only_the_owners_named_conflict_of_the_day_is_put_in_words(status, reason, reworded):
    from api.water_decision_bridge import refused_meanwhile
    from fastapi import HTTPException

    answer = HTTPException(status, reason)
    said = refused_meanwhile(answer)
    assert (said is not answer) is reworded
    assert said.status_code == status
    if reworded:
        assert said.detail["code"] == reason and "إن تعذّرت إعادته" in said.detail["message_ar"]


def test_a_balance_written_ahead_is_not_answered_by_waiting():
    from api import water_decision_bridge as bridge

    for code, way_out in ((bridge.AHEAD_BALANCE, "امسح"), (bridge.AHEAD_WATER, "صفراً")):
        words = bridge._refusal(code).detail["message_ar"]
        assert way_out in words and "انتظِر" not in words


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {"ledger_date": "not-a-date"},
        {"ledger_date": "20261226"},
        {"deficit_mm": "20"},
        {"depletion_mm": "80"},
        {"confidence": "0.8"},
        {"deficit_mm": True},
        {"deficit_mm": -1},
        {"confidence": 1.1},
        {"applied_water_status": "unknown-spelling"},
        {"field_id": ""},
    ],
)
def test_a_rehashed_but_semantically_invalid_version_is_not_readable(change):
    from shared import water_ledger_version as versions

    version = _candidate()[2]["decision_value"][versions.KEY]
    figures = version["figures"] | change
    corrupted = {**version, "figures": figures, "digest": versions._digest(figures)}
    assert versions.readable_version(corrupted) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {"deficit_mm": "20"},
        {"depletion_mm": "80"},
        {"confidence": "0.8"},
        {"deficit_mm": True},
        {"deficit_mm": -1},
        {"confidence": 1.1},
    ],
)
def test_a_version_never_promotes_malformed_owner_figures(change):
    with pytest.raises(ValueError):
        _candidate(**change)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("constraints", "expected"),
    [
        ({}, "water_ledger_plan_depth_unproven"),
        (None, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": True}, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": "20"}, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": 0}, "water_ledger_plan_depth_unproven"),
        ({"max_amount_mm": "20"}, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": 3, "max_amount_mm": "3"}, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": float("inf")}, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": 20, "max_amount_mm": None}, "water_ledger_plan_depth_unproven"),
        ({"max_irrigation_mm": 500}, "water_ledger_plan_depth_exceeds_deficit"),
        ({"max_amount_mm": 21}, "water_ledger_plan_depth_exceeds_deficit"),
    ],
)
async def test_a_current_ledger_digest_cannot_vouch_for_an_unbound_plan_depth(
    constraints, expected
):
    from datetime import UTC, datetime

    from api.irrigation_automatic_reservation import AutomaticReservationRefused
    from api.water_decision_bridge import _require_current_row

    plan = {
        "field_id": "f",
        "ledger_version": _candidate()[2]["decision_value"]["ledger_version"],
        "constraints": constraints,
    }
    with pytest.raises(AutomaticReservationRefused) as refused:
        await _require_current_row(
            None,  # refused on the plan alone, before the ledger is asked
            tenant_id="t",
            authorization_id="a",
            plan=plan,
            device_id="valve",
            now=datetime.now(UTC),
        )
    assert refused.value.detail["code"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {"depletion_mm": None},
        {"taw_mm": None},
        {"raw_mm": None},
        {"taw_mm": 0},
        {"depletion_mm": 121},
        {"raw_mm": 121},
        {"depletion_mm": 50},
        {"deficit_mm": 25},
        {"deficit_mm": 20.001},
    ],
)
async def test_plan_depth_requires_a_complete_physically_possible_balance(change):
    from datetime import UTC, datetime

    from api.irrigation_automatic_reservation import AutomaticReservationRefused
    from api.water_decision_bridge import _require_current_row

    from shared import water_ledger_version as versions

    version = _candidate(**change)[2]["decision_value"][versions.KEY]
    assert versions.readable_version(version)  # old/partial metadata remains inspectable
    plan = {"field_id": "f", "ledger_version": version, "constraints": {"max_irrigation_mm": 3}}
    with pytest.raises(AutomaticReservationRefused) as refused:
        await _require_current_row(
            None,  # refused on the plan alone, before the ledger is asked
            tenant_id="t",
            authorization_id="a",
            plan=plan,
            device_id="valve",
            now=datetime.now(UTC),
        )
    assert refused.value.detail["code"] == versions.PLAN_DEPTH_UNPROVEN


@pytest.mark.unit
def test_plan_depth_can_be_conservative_and_compares_rounded_physical_depths():
    from shared import water_ledger_version as versions

    for change in (
        {"deficit_mm": 19},  # conservative report
        {"depletion_mm": 80.001, "raw_mm": 60.001},  # decimal difference equals 20
    ):
        version = _candidate(**change)[2]["decision_value"][versions.KEY]
        assert versions.plan_depth_refusal(version, {"max_irrigation_mm": 3}) is None


def _real_daily_entry(raw):
    from api.water_ledger_auto import compute_daily_ledger_entry

    return {
        **compute_daily_ledger_entry(
            prev_depletion_mm=50.0,
            taw_mm=100.0,
            raw_mm=raw,
            et0_mm=0.0,
            kc=1.0,
            rain_mm=0.0,
            irrigation_mm=0.0,
        ),
        "taw_mm": 100.0,
        "raw_mm": raw,
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "reported", "safe"),
    [(29.994, 20.01, 20.006), (29.996, 20.0, 20.0), (29.9944, 20.01, 20.006)],
)
async def test_real_daily_owner_rounding_cannot_inflate_candidate_or_plan(
    monkeypatch, raw, reported, safe
):
    from shared import water_ledger_version as versions

    entry = _real_daily_entry(raw)
    assert entry["deficit_mm"] == reported
    _arm_auto(monkeypatch)
    mods = _auto_mods()
    with patch.multiple("api.decision_service_client", **mods):
        result = await process_water_deficit(
            tenant_id="t", field_id="f", season_id="s", ledger_date=date.today(), entry=entry
        )
    assert result["status"] == "awaiting_human_authorization", result
    value = mods["record_decision"].await_args.args[0]["decision_value"]
    assert value["deficit_mm"] == reported  # preserve the actual owner's observation
    assert value["recommended_irrigation_mm"] == result["recommended_irrigation_mm"] == safe
    constraints = mods["create_execution_plan"].await_args.args[1]["constraints"]
    assert constraints == {"max_irrigation_mm": safe}
    assert versions.plan_depth_refusal(value[versions.KEY], constraints) is None
    assert versions.plan_depth_refusal(
        value[versions.KEY], {"max_irrigation_mm": safe + 0.001}
    ) == (versions.PLAN_DEPTH_EXCEEDS_DEFICIT)


@pytest.mark.unit
@pytest.mark.parametrize("change", [{"deficit_mm": 20.02}, {"raw_mm": None}])
async def test_missing_or_inflated_owner_depth_cannot_be_auto_planned(monkeypatch, change):
    entry = _real_daily_entry(29.994) | change
    _arm_auto(monkeypatch)
    mods = _auto_mods()
    with patch.multiple("api.decision_service_client", **mods):
        result = await process_water_deficit(
            tenant_id="t", field_id="f", season_id="s", ledger_date=date.today(), entry=entry
        )
    assert result["status"] == "held_for_review_ledger_depth_unproven", result
    value = mods["record_decision"].await_args.args[0]["decision_value"]
    assert value["recommended_irrigation_mm"] is None
    assert value["requires_human_review"] is True
    mods["review_decision"].assert_not_awaited()
    mods["create_execution_plan"].assert_not_awaited()


@pytest.mark.unit
async def test_true_cap_below_threshold_does_not_create_a_candidate(monkeypatch):
    entry = _real_daily_entry(40.004)  # reported 10.00, at version precision true cap 9.996
    assert entry["deficit_mm"] == 10.0
    _arm_auto(monkeypatch)
    monkeypatch.setenv("WATER_DEFICIT_DECISION_THRESHOLD_MM", "10")
    mods = _auto_mods()
    with patch.multiple("api.decision_service_client", **mods):
        result = await process_water_deficit(
            tenant_id="t", field_id="f", season_id="s", ledger_date=date.today(), entry=entry
        )
    assert result == {"status": "below_threshold"}
    mods["record_decision"].assert_not_awaited()
    mods["create_execution_plan"].assert_not_awaited()
