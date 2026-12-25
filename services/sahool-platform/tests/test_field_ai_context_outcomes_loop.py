"""Closed loop, platform side (CL-01): past outcomes reach the advisor's context pack.

The pack carried the field's past recommendations but not what happened after them, so the
advisor wrote its next recommendation without knowing whether the previous ones worked.
``_optional_outcomes`` reads decision-service's reconciled outcomes through the owner's client,
binds them to the tenant and field, and says absence as absence.
"""

import asyncio

import pytest
from api import field_context as reader
from api.routers import field_ai_context as ctx
from fastapi import HTTPException

pytestmark = pytest.mark.unit

RECON = {
    "enabled": True,
    "sample_count": 5,
    "unique_decisions": 4,
    "evaluated_count": 3,
    "success_count": 2,
    "success_rate": 0.667,
    "by_source": {"outcome_record": 3, "recommendation_outcomes": 2},
    "by_kind": {"success": 2, "failure": 1, "unknown": 1},
    "source": "store",
}


def _install(monkeypatch, payload=None, error=None, calls=None):
    import api.decision_service_client as client

    async def fake_get(path, *, tenant_id=None, params=None, **_):
        if calls is not None:
            calls.append((path, tenant_id, params))
        if error:
            raise error
        return payload

    monkeypatch.setattr(client, "decision_get_json", fake_get)


def _run(field="f1", tenant="t1"):
    return asyncio.run(ctx._optional_outcomes(field, tenant))


def test_bound_outcomes_reach_the_pack_from_the_owner_unchanged(monkeypatch):
    calls = []
    _install(
        monkeypatch,
        {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": RECON},
        calls=calls,
    )
    block, warn = _run()
    assert warn is None and block["available"] is True and block["total"] == 5
    assert calls == [("/v1/outcomes/reconciled", "t1", {"field_id": "f1"})], (
        "read through the owner"
    )
    assert block["summary"]["success_rate"] == 0.667, "the owner's rate, not a recomputed one"
    assert block["summary"]["by_kind"] == {"success": 2, "failure": 1, "unknown": 1}
    assert block["source_authority"] == "decision-service"
    assert (
        block["causal_claim_permitted"] is False
        and block["learning_auto_adjust_permitted"] is False
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"tenant_id": "other", "field_id": "f1", "outcome_reconciliation": RECON},
        {"tenant_id": "t1", "field_id": "f2", "outcome_reconciliation": RECON},
        {"tenant_id": "t1", "field_id": "f1"},
        None,
    ],
)
def test_outcomes_not_bound_to_this_tenant_and_field_are_not_used(monkeypatch, payload):
    _install(monkeypatch, payload)
    block, warn = _run()
    assert block["available"] is False and "summary" not in block
    assert block["unavailable_reason"] == "outcome_payload_not_bound" and warn


def test_an_unreachable_owner_is_said_not_hidden(monkeypatch):
    _install(monkeypatch, error=HTTPException(502, "decision-service غير متاح"))
    block, warn = _run()
    assert (
        block["available"] is False and block["unavailable_reason"] == "outcome_owner_unreachable"
    )
    assert warn and "نتائج التوصيات السابقة" in warn


def test_an_owner_without_a_store_gives_no_numbers(monkeypatch):
    recon = {**RECON, "source": "unavailable", "sample_count": 0, "success_rate": None}
    _install(monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": recon})
    block, _ = _run()
    assert (
        block["available"] is False and block["unavailable_reason"] == "outcome_store_unavailable"
    )


def test_the_pack_model_and_payload_carry_the_outcomes_block():
    import inspect

    assert "outcomes_context" in ctx.FieldAiContextPack.model_fields
    src = inspect.getsource(ctx.field_ai_context_pack)
    assert '"outcomes_context": outcomes' in src
    assert "_optional_outcomes(field_id, tenant_id)" in inspect.getsource(ctx._owner_reads)


def test_the_outcome_set_has_a_fingerprint_that_changes_with_its_content(monkeypatch):
    def block(by_kind):
        recon = {
            **RECON,
            "by_kind": by_kind,
            "success_count": by_kind["success"],
            "success_rate": round(by_kind["success"] / RECON["evaluated_count"], 3),
        }
        _install(
            monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": recon}
        )
        return _run()[0]

    a = block({"success": 2, "failure": 1, "unknown": 1})
    b = block({"success": 1, "failure": 2, "unknown": 1})
    assert a["total"] == b["total"], "same count"
    assert a["evidence_fingerprint"] != b["evidence_fingerprint"], (
        "different sets, different fingerprints"
    )
    assert (
        a["evidence_fingerprint"]
        == block({"success": 2, "failure": 1, "unknown": 1})["evidence_fingerprint"]
    )


def _fingerprint(monkeypatch, field="f1", **recon_changes):
    recon = {**RECON, **recon_changes}
    _install(monkeypatch, {"tenant_id": "t1", "field_id": field, "outcome_reconciliation": recon})
    return _run(field=field)[0]["evidence_fingerprint"]


def test_the_fingerprint_covers_by_source(monkeypatch):
    base = _fingerprint(monkeypatch)
    moved = _fingerprint(monkeypatch, by_source={"outcome_record": 2, "recommendation_outcomes": 3})
    assert base != moved, "same summary, different sources: a different outcome set"


def test_the_fingerprint_covers_the_field(monkeypatch):
    assert _fingerprint(monkeypatch, field="f1") != _fingerprint(monkeypatch, field="f2")


@pytest.mark.parametrize(
    "change",
    [
        {"sample_count": "abc"},
        {"sample_count": -1},
        {"success_count": 1.5},
        {"success_rate": "high"},
        {"success_rate": 7},
        {"success_rate": True},
        {"by_kind": ["success", "failure"]},
        {"by_kind": {"success": "two"}},
        {"success_rate": None},
        {"success_rate": 0.1},
        {"sample_count": 2},
        {"unique_decisions": 5},
        {"evaluated_count": 0},
        {"success_count": 1},
        {
            "sample_count": 5,
            "unique_decisions": 0,
            "evaluated_count": 0,
            "success_count": 0,
            "success_rate": None,
            "by_kind": {"success": 0, "failure": 0, "unknown": 0},
        },
    ],
)
def test_a_malformed_owner_payload_degrades_only_the_outcomes_block(monkeypatch, change):
    recon = {**RECON, **change}
    _install(monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": recon})
    block, warn = _run()
    assert block["available"] is False and "summary" not in block
    assert block["unavailable_reason"] == "outcome_payload_malformed" and warn


def test_a_stalled_owner_times_out_as_its_own_reason(monkeypatch):
    import api.decision_service_client as client

    seen = {}

    async def stalled(path, *, tenant_id=None, params=None, timeout_s=None, **_):
        seen["timeout_s"] = timeout_s
        await asyncio.sleep(3600)

    monkeypatch.setattr(client, "decision_get_json", stalled)
    monkeypatch.setattr(reader, "_OUTCOMES_READ_TIMEOUT_S", 0.05)

    async def bounded():
        return await asyncio.wait_for(ctx._optional_outcomes("f1", "t1"), timeout=2)

    block, warn = asyncio.run(bounded())
    assert block["available"] is False and block["unavailable_reason"] == "outcome_owner_timeout"
    assert warn and seen["timeout_s"] == 0.05, "the client's own bound is the short one too"


def test_the_outcomes_bound_is_short_against_the_advisor_budget():
    assert 0 < reader._OUTCOMES_READ_TIMEOUT_S <= 5


def test_the_pack_reads_outcomes_beside_imagery_and_weather(monkeypatch):
    """A slow outcome owner adds no time beyond the slowest of the imagery and weather reads."""
    import inspect

    log = []

    async def imagery(*_a, **_k):
        log.append("imagery-start")
        await asyncio.sleep(0.2)
        log.append("imagery-end")
        return {"available": False, "per_indicator": {}, "total_dates": 0}, None

    async def outcomes(field_id, tenant_id):
        log.append(("outcomes-start", field_id, tenant_id))
        await asyncio.sleep(0.2)
        return {"available": False, "total": 0, "unavailable_reason": "outcome_owner_timeout"}, (
            "timeout"
        )

    monkeypatch.setattr(ctx, "_optional_imagery_timeline", imagery)
    monkeypatch.setattr(ctx, "_optional_outcomes", outcomes)
    warnings: list[str] = []
    *_, block = asyncio.run(
        ctx._owner_reads(
            "f1", "t1", 730, None, {}, warnings, include_imagery=True, include_weather=False
        )
    )
    assert log.index(("outcomes-start", "f1", "t1")) < log.index("imagery-end"), log
    assert block["unavailable_reason"] == "outcome_owner_timeout"
    assert warnings == ["timeout"]
    # The handler takes the block, and the warnings, from this one function.
    assert "outcomes = await _owner_reads(" in inspect.getsource(ctx.field_ai_context_pack)


def test_the_outcomes_block_is_redacted_with_the_pack_and_its_evidence_survives():
    """The final budget redacts outcomes_context deliberately (as the CL-01 commit says) and keeps
    the owner's summary and the CL-04 fingerprint, which the advisor's evidence id needs."""
    from api import field_context

    outcomes = {
        "available": True,
        "total": 5,
        "summary": {"success_rate": 0.667, "by_kind": {"success": 2, "failure": 1}},
        "evidence_fingerprint": "abc123def4567890",
        "source_authority": "decision-service",
        "owner_email": "someone@example.invalid",
    }
    payload = {
        "field_id": "f1",
        "tenant_id": "t1",
        "outcomes_context": dict(outcomes),
        "approved_soil_lab": {},
        "imagery_timeline": {},
        "weather_history": {},
        "readiness": {"warnings": []},
    }
    out, _, _ = field_context.apply_final_context_budget(payload)
    block = out["outcomes_context"]
    assert block["owner_email"] == "[redacted]", "redacted with the pack, not left raw"
    assert block["summary"] == outcomes["summary"]
    assert block["evidence_fingerprint"] == "abc123def4567890"
    assert block["available"] is True and block["total"] == 5


@pytest.mark.parametrize(
    "recon",
    [
        {"source": "store"},
        {k: v for k, v in RECON.items() if k != "sample_count"},
        {k: v for k, v in RECON.items() if k != "success_rate"},
        {**RECON, "by_kind": None},
        {**RECON, "enabled": False},
    ],
)
def test_incomplete_or_disabled_store_is_not_evidence(monkeypatch, recon):
    _install(monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": recon})
    block, warn = _run()
    assert block["available"] is False
    assert block["unavailable_reason"] == "outcome_payload_malformed"
    assert "evidence_fingerprint" not in block and "provenance" not in block
    assert warn


def test_explicit_empty_owner_store_is_distinct_from_absence(monkeypatch):
    empty = {
        "enabled": True,
        "source": "store",
        "sample_count": 0,
        "unique_decisions": 0,
        "evaluated_count": 0,
        "success_count": 0,
        "success_rate": None,
        "by_kind": {"success": 0, "failure": 0, "unknown": 0},
        "by_source": {
            "outcome_record": {"count": 0, "success": 0, "failure": 0, "unknown": 0},
            "recommendation_outcomes": {"count": 0, "success": 0, "failure": 0, "unknown": 0},
        },
    }
    _install(monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": empty})
    block, warn = _run()
    assert block["available"] is True and block["total"] == 0
    assert block["summary"]["success_rate"] is None and warn is None


def test_outcome_owner_and_imagery_reads_must_overlap(monkeypatch):
    """Both owner reads must start before either can finish; no sleep-based ordering."""

    async def run():
        imagery_started = asyncio.Event()
        outcomes_started = asyncio.Event()

        async def imagery(*_a, **_k):
            imagery_started.set()
            await asyncio.wait_for(outcomes_started.wait(), timeout=1)
            return {"available": False, "per_indicator": {}, "total_dates": 0}, None

        async def outcomes(field_id, tenant_id):
            assert (field_id, tenant_id) == ("f1", "t1")
            outcomes_started.set()
            await asyncio.wait_for(imagery_started.wait(), timeout=1)
            return {
                "available": False,
                "total": 0,
                "unavailable_reason": "outcome_owner_timeout",
            }, ("timeout")

        monkeypatch.setattr(ctx, "_optional_imagery_timeline", imagery, raising=False)
        monkeypatch.setattr(ctx, "_optional_outcomes", outcomes, raising=False)
        warnings = []
        *_, block = await ctx._owner_reads(
            "f1", "t1", 730, None, {}, warnings, include_imagery=True, include_weather=False
        )
        assert block["unavailable_reason"] == "outcome_owner_timeout"
        assert warnings == ["timeout"]

    asyncio.run(run())


def test_the_pack_reads_the_owners_for_the_signed_in_tenant():
    """The route hands the owner reads the signed-in user's tenant, and nothing else."""
    import ast
    import inspect

    route = ast.parse(inspect.getsource(ctx.field_ai_context_pack))
    calls = [
        node
        for node in ast.walk(route)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_owner_reads"
    ]
    assert [[ast.unparse(arg) for arg in call.args[:2]] for call in calls] == [
        ["field_id", "str(user.tenant_id)"]
    ]
