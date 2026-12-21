"""P4 learning attribution must read the owner execution, outcome and original profile."""

import asyncio
import copy
import json
from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi import HTTPException
from p4_measurement_fixtures import verified_pair
from routers.p4_workflow import create_learning

from shared.contracts.soil import SoilProfileSnapshot
from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord


@pytest.mark.unit
@pytest.mark.parametrize(
    "case,expected",
    [
        ("owner", 201),
        ("exact_profile", 201),
        ("no_verification", 201),
        ("null_only", 503),
        ("unpaired", 201),
        ("altered_profile", 409),
        ("altered_execution", 409),
        ("altered_outcome", 409),
        ("other_field", 403),
        ("wrong_execution", 409),
        ("missing", 404),
        ("broken", 503),
        ("unowned", 403),
        ("malformed", 422),
        ("write_conflict", 409),
        ("outcome_changed", 503),
    ],
)
def test_learning_uses_owner_records(monkeypatch, case, expected):
    tenant, field = "tenant-a", "pivot-a"
    profile = SoilProfileSnapshot.model_validate(
        dict(
            profile_id="profile-a",
            profile_hash="a" * 64,
            tenant_id=tenant,
            field_id=field,
            effective_at="2026-12-10T00:00:00Z",
            data_available_at="2026-12-10T00:00:00Z",
            status="verified",
            evidence_level="lab_verified",
            layers=[{"depth_from_cm": 0, "depth_to_cm": 30}],
            completeness_score=0.2,
            quality_gate={"passed": True},
            selection_policy_version="synthetic-test",
        )
    ).model_dump(mode="json")
    ek, vk, ok, obs = verified_pair(tenant, field)
    execution = SoilExecutionRecord(
        **ek,
        tenant_id=tenant,
        field_id=field,
        decision_id="decision-a",
        action_type="gypsum_rate",
        profile_hash=profile["profile_hash"],
        approved_by=["synthetic-reviewer"],
    ).model_dump(mode="json")
    verification = SoilVerificationRecord(
        **vk,
        tenant_id=tenant,
        field_id=field,
        execution_id=execution["execution_id"],
        before={"ec": 5.0},
        after={"ec": 4.0},
    ).model_dump(mode="json")
    outcome = SoilOutcomeRecord(
        **ok,
        tenant_id=tenant,
        field_id=field,
        execution_id=execution["execution_id"],
        verification_id=None if case == "no_verification" else verification["verification_id"],
        effectiveness_score=0.6,
        metrics={"effectiveness_score": 0.99},
    ).model_dump(mode="json")
    records = {"observations": obs, "execution": execution, "outcome": outcome, "profile": profile}
    if case != "no_verification":
        records["verification"] = verification
    payload = {"execution": copy.deepcopy(execution), "outcome": copy.deepcopy(outcome)}
    if case == "null_only":
        verification.update(before={"ec": None}, after={})
    if case == "unpaired":
        verification.update(after={"ph": 7.0})
    if case == "exact_profile":
        payload["soil_profile"] = copy.deepcopy(profile)
    elif case == "altered_profile":
        payload["soil_profile"] = {"profile_hash": profile["profile_hash"]}
    elif case == "altered_execution":
        payload["execution"]["action_type"] = "fertilizer_rate"
    elif case == "altered_outcome":
        payload["outcome"]["effectiveness_score"] = 0.99
    elif case == "other_field":
        payload["outcome"]["field_id"] = "pivot-b"
    elif case == "wrong_execution":
        payload["outcome"]["execution_id"] = "different-execution"
    elif case == "malformed":
        payload.pop("outcome")
    read = AsyncMock(return_value=None if case == "missing" else records)
    if case == "broken":
        read.side_effect = p4_store.LearningSourceMismatch("invalid stored evidence")
    write = AsyncMock(side_effect=lambda *args, **kwargs: kwargs["payload"])
    if case == "write_conflict":
        write.side_effect = p4_store.P4EvidenceWriteConflict("historical attribution conflict")
    elif case == "outcome_changed":
        write.side_effect = p4_store.LearningSourceMismatch("outcome changed")
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(
        main, "_require_field_tenant", AsyncMock(return_value=None if case == "unowned" else tenant)
    )
    monkeypatch.setattr(p4_store, "get_p4_learning_inputs", read)
    monkeypatch.setattr(p4_store, "save_learning_attribution", write)
    token = main._REQ_TENANT.set(tenant)
    try:
        command = create_learning(field, payload, "synthetic-token")
        if expected == 201:
            result = asyncio.run(command)
            assert result["feature_snapshot"]["layers"] == profile["layers"]
            assert result["feature_snapshot"]["profile_hash"] == profile["profile_hash"]
            assert result["target_metrics"]["effectiveness_score"] == 0.6
            assert result["eligible_for_training"] is (case not in {"no_verification", "unpaired"})
            read.assert_awaited_once()
            write.assert_awaited_once()
            assert write.await_args.kwargs["outcome_snapshot"] == outcome
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(command)
            assert exc.value.status_code == expected
            if case in {"write_conflict", "outcome_changed"}:
                write.assert_awaited_once()
            else:
                write.assert_not_awaited()
    finally:
        main._REQ_TENANT.reset(token)


@pytest.mark.integration
@pytest.mark.parametrize(
    "case", ["new", "replay", "duplicate", "changed", "owner_changed", "bad_time", "concurrent"]
)
async def test_learning_writer_serializes_and_preserves_history(soil_db, case):
    tenant = soil_db.tenant
    payload = {
        "learning_id": f"{tenant}-new",
        "tenant_id": tenant,
        "field_id": "pivot-a",
        "outcome_id": f"{tenant}-outcome",
        "execution_id": f"{tenant}-execution",
        "source_profile_hash": "hash-a",
        "eligible_for_training": False,
        "created_at": "2026-12-10T00:00:00Z",
    }
    outcome = {"outcome_id": payload["outcome_id"], "effectiveness_score": 0.6}
    saved = {**payload, "learning_id": f"{tenant}-old", "created_at": "2026-12-09T00:00:00Z"}
    if case == "bad_time":
        saved.pop("created_at")
    if case == "changed":
        saved["eligible_for_training"] = True
    historical = (
        [saved, {**saved, "learning_id": f"{tenant}-duplicate"}]
        if case == "duplicate"
        else [saved]
        if case in {"replay", "changed", "bad_time"}
        else []
    )
    async with soil_db.scope() as conn:
        await conn.execute(
            """INSERT INTO soil_execution_records
            (execution_id,tenant_id,field_id,decision_id,action_type,profile_hash,payload)
            VALUES ($1,$2,$3,$4,'gypsum_rate','hash-a','{}')""",
            payload["execution_id"],
            tenant,
            payload["field_id"],
            f"{tenant}-decision",
        )
        await conn.execute(
            """INSERT INTO soil_outcome_records
            (outcome_id,tenant_id,field_id,execution_id,payload) VALUES ($1,$2,$3,$4,$5::jsonb)""",
            payload["outcome_id"],
            tenant,
            payload["field_id"],
            payload["execution_id"],
            json.dumps(
                {**outcome, "effectiveness_score": 0.5} if case == "owner_changed" else outcome
            ),
        )
        for previous in historical:
            await conn.execute(
                """INSERT INTO soil_learning_attributions
                (learning_id,tenant_id,field_id,outcome_id,execution_id,profile_hash,
                 eligible_for_training,payload) VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)""",
                previous["learning_id"],
                tenant,
                payload["field_id"],
                payload["outcome_id"],
                payload["execution_id"],
                payload["source_profile_hash"],
                previous["eligible_for_training"],
                json.dumps(previous),
            )

    async def write(candidate):
        return await p4_store.save_learning_attribution(
            soil_db.pool, payload=candidate, outcome_snapshot=outcome
        )

    expected = historical
    if case == "owner_changed":
        with pytest.raises(p4_store.LearningSourceMismatch):
            await write(payload)
    elif case in {"duplicate", "changed", "bad_time"}:
        with pytest.raises(p4_store.P4EvidenceWriteConflict):
            await write(payload)
    elif case == "concurrent":
        contender = {**payload, "learning_id": f"{tenant}-contender"}
        first, second = await asyncio.gather(write(payload), write(contender))
        assert first == second and first in (payload, contender)
        expected = [first]
    else:
        assert await write(payload) == (payload if case == "new" else saved)
        if case == "new":
            expected = [payload]

    async with soil_db.scope() as conn:
        rows = await conn.fetch(
            """SELECT payload FROM soil_learning_attributions
               WHERE tenant_id=$1 AND outcome_id=$2 ORDER BY learning_id""",
            tenant,
            payload["outcome_id"],
        )
    assert [json.loads(row["payload"]) for row in rows] == sorted(
        expected, key=lambda data: data["learning_id"]
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value,expected",
    [
        (None, 422),
        (True, 422),
        ("5", 422),
        (float("nan"), 422),
        (float("inf"), 422),
        (-float("inf"), 422),
        (0, 201),
        (4.2, 201),
    ],
)
def test_verification_http_measurements(monkeypatch, value, expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import p4_workflow

    app = FastAPI()
    app.include_router(p4_workflow.router)
    save = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(p4_workflow, "_ctx", AsyncMock(return_value="t"))
    monkeypatch.setattr(p4_workflow, "_save_evidence", save)
    body = {"tenant_id": "t", "field_id": "f", "execution_id": "e", "before": {"ec": value}}
    with TestClient(app) as client:
        response = client.post(
            "/v1/fields/f/soil/verifications",
            content=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == expected
    assert save.await_count == int(expected == 201)
