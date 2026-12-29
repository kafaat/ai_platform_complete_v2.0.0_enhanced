from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_basic_outcome_replay_does_not_mutate_or_emit_second_event():
    src = (ROOT / "services/decision-service/persistence.py").read_text()
    s = src.index("async def persist_outcome_record(")
    e = src.index("def _recommendation_outcome_request_hash", s)
    b = src[s:e]
    assert "ON CONFLICT (tenant_id, idempotency_key)" in b
    assert "DO NOTHING" in b
    assert "DO UPDATE SET" not in b
    assert "RETURNING outcome_id" in b
    assert 'canonical_outcome_id = existing["outcome_id"]' in b
    assert "else:\n                await emit_outbox_event" in b
    assert '"replayed": replayed' in b


def test_basic_outcome_replay_acknowledges_original_receipt_live(monkeypatch):
    """Owner API, real migrated PostgreSQL: a retry cannot re-label a stored outcome."""
    import asyncio
    import os
    from uuid import uuid4

    import pytest

    if not os.getenv("DATABASE_URL"):
        pytest.skip("requires real migrated PostgreSQL (DATABASE_URL)")
    import asyncpg
    import httpx
    import main as api
    import persistence

    monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "true")
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "outcome-replay-test-token")
    tenant, other = str(uuid4()), str(uuid4())
    prefix = uuid4().hex[:20]
    original = {
        "outcome_id": "out_" + prefix,
        "decision_id": "dec_" + prefix,
        "field_id": "field_a",
        "planned": {"recommended_irrigation_mm": 12.0},
        "actual": {"actual_irrigation_mm": 12.0},
        "metrics": {"source": "first"},
        "success": True,
        "created_by": "original-actor",
        "idempotency_key": "idem_" + prefix,
    }

    async def case():
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app), base_url="http://test"
            ) as client:

                async def post(payload, tid):
                    answer = await client.post(
                        "/v1/outcomes/record",
                        json=payload,
                        headers={
                            "x-tenant-id": tid,
                            "authorization": "Bearer outcome-replay-test-token",
                        },
                    )
                    assert answer.status_code == 200, answer.text
                    return answer.json()

                first = await post(original, tenant)
                retry = {
                    **original,
                    "outcome_id": "out_retry_" + prefix,
                    "decision_id": "dec_other_" + prefix,
                    "metrics": {"source": "retry"},
                    "success": False,
                    "created_by": "retry-actor",
                }
                assert first["success"] is None and first["outcome"]["metrics"]["n_evaluated"] == 0
                replay = await client.post(
                    "/v1/outcomes/record",
                    json=retry,
                    headers={
                        "x-tenant-id": tenant,
                        "authorization": "Bearer outcome-replay-test-token",
                    },
                )
                assert replay.status_code == 409
                exact_direct = await post(original, tenant)
                assert exact_direct["replayed"] and exact_direct["outcome"] == first["outcome"]
                for changed in ({"field_id": "field_b"}, {"region": "Other"}):
                    answer = await client.post(
                        "/v1/outcomes/record",
                        json={**original, **changed},
                        headers={
                            "x-tenant-id": tenant,
                            "authorization": "Bearer outcome-replay-test-token",
                        },
                    )
                    assert answer.status_code == 409, answer.text
                second = await post({**retry, "outcome_id": "out_second_" + prefix}, other)
                assert second["outcome_id"] != first["outcome_id"] and not second["replayed"]
                assert second["decision_id"] == retry["decision_id"] and second["success"] is None
                # A marked standalone observation is durable but cannot settle learning.
                third = str(uuid4())
                provenance = {
                    "version": 1,
                    "requested_decision_id": None,
                    "field_id": "field_a",
                    "region": "R",
                    "decision_link_status": "unlinked",
                    "planned_sources": {"recommended_irrigation_mm": "client_unverified"},
                    "unverified_metrics": ["irrigation"],
                    "settlement": "unverified",
                }
                marked = {
                    **original,
                    "outcome_id": "out_marked_" + prefix,
                    "region": "R",
                    "metrics": {
                        "outcome_provenance": provenance,
                        "n_evaluated": 1,
                        "n_success": 1,
                        "success_flags": ["irrigation_followed"],
                    },
                }
                observation = await post(marked, third)
                assert observation["success"] is None
                assert observation["outcome"]["metrics"]["outcome_provenance"] == {
                    **provenance,
                    "owner_label_verification": "unverified",
                }
                assert observation["outcome"]["metrics"]["n_evaluated"] == 0
                assert observation["outcome"]["metrics"]["success_flags"] == []
                exact = await post(
                    {
                        **marked,
                        "decision_id": "dec_fresh_" + prefix,
                        "outcome_id": "out_marked_retry_" + prefix,
                    },
                    third,
                )
                assert exact["replayed"] and exact["outcome"] == observation["outcome"]
                for changed in (
                    {"field_id": "field_b"},
                    {"region": "Other"},
                    {
                        "requested_decision_id": original["decision_id"],
                        "decision_link_status": "linked",
                    },
                ):
                    changed_provenance = {**provenance, **changed}
                    bad = {
                        **marked,
                        **{k: v for k, v in changed.items() if k in ("field_id", "region")},
                        "outcome_id": "out_conflict_" + prefix,
                        "metrics": {"outcome_provenance": changed_provenance},
                    }
                    answer = await client.post(
                        "/v1/outcomes/record",
                        json=bad,
                        headers={
                            "x-tenant-id": third,
                            "authorization": "Bearer outcome-replay-test-token",
                        },
                    )
                    assert answer.status_code == 409, answer.text

            conn = await asyncpg.connect(os.environ["DATABASE_URL"])
            try:
                async with conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                    assert (
                        await conn.fetchval(
                            "SELECT count(*) FROM outcome_record WHERE tenant_id=$1::uuid", tenant
                        )
                        == 1
                    )
                    assert (
                        await conn.fetchval(
                            "SELECT count(*) FROM decision_outbox_events WHERE tenant_id=$1::uuid AND event_type='OUTCOME_RECORDED'",
                            tenant,
                        )
                        == 1
                    )
            finally:
                await conn.close()
        finally:
            await persistence.close_pools()

    asyncio.run(case())


def test_owner_checks_labels_and_historical_replay_live(monkeypatch):
    """Owner API real PG: prove labels at the source, without rewriting legacy outcomes."""
    import asyncio
    import os
    from uuid import uuid4

    import pytest

    if not os.getenv("DATABASE_URL"):
        pytest.skip("requires real migrated PostgreSQL (DATABASE_URL)")
    import asyncpg
    import httpx
    import main as api
    import persistence

    monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "true")
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "outcome-replay-test-token")
    tenant, prefix = str(uuid4()), uuid4().hex[:10]
    decision = "dec_" + prefix
    payload = {
        "decision_id": decision,
        "field_id": "field_a",
        "region": "R",
        "planned": {"recommended_irrigation_mm": 12.0},
        "actual": {"actual_irrigation_mm": 12.0},
        "success": True,
        "metrics": {
            "metrics": [
                {"key": "irrigation", "status": "followed", "planned": 12.0, "actual": 12.0}
            ],
            "n_evaluated": 1,
            "n_success": 1,
            "success_flags": ["irrigation_followed"],
        },
    }
    provenance = {
        "version": 1,
        "requested_decision_id": decision,
        "field_id": "field_a",
        "region": "R",
        "decision_link_status": "linked",
        "planned_sources": {"recommended_irrigation_mm": "decision_record"},
        "unverified_metrics": [],
        "settlement": "settled",
    }
    marked = {**payload, "metrics": {**payload["metrics"], "outcome_provenance": provenance}}
    headers = {"x-tenant-id": tenant, "authorization": "Bearer outcome-replay-test-token"}

    async def case():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                await conn.execute(
                    "INSERT INTO decision_record (decision_id, tenant_id, decision_type, field_id, decision_value, created_at) VALUES ($1,$2::uuid,'irrigation','field_a','{\"recommended_irrigation_mm\":12}',now()-interval '2 days')",
                    decision,
                    tenant,
                )
                await conn.execute(
                    "INSERT INTO outcome_record (outcome_id, tenant_id, decision_id, field_id, region, planned, actual, metrics, success, idempotency_key, created_at) VALUES ($1,$2::uuid,$3,'field_a','R','{}','{}','{\"historical\":true}',true,$4,now()-interval '1 day')",
                    "old_" + prefix,
                    tenant,
                    decision,
                    "old_" + prefix,
                )
                for name, value, field, whose in (
                    ("dec_recommended_irrigation_mm_", '{"recommended_irrigation_mm":-3}', "field_a", tenant),
                    ("dec_predicted_stress_days_", '{"predicted_stress_days":1.5}', "field_a", tenant),
                    ("dec_later_", '{"recommended_irrigation_mm":12}', "field_a", tenant),
                    ("dec_both_", '{"recommended_irrigation_mm":12,"season_budget_mm":100}', "field_a", tenant),
                    ("dec_theirs_", '{"recommended_irrigation_mm":12}', "field_a", str(uuid4())),
                ):  # fmt: skip
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", whose)
                    await conn.execute(
                        "INSERT INTO decision_record (decision_id, tenant_id, field_id,"
                        " decision_type, decision_value) VALUES ($1,$2::uuid,$3,'irrigation',$4::text::jsonb)",
                        name + prefix,
                        whose,
                        field,
                        value,
                    )
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                await conn.execute(
                    "INSERT INTO outcome_record (outcome_id, tenant_id, decision_id, field_id,"
                    " region, planned, actual, metrics, success, idempotency_key, created_at) VALUES"
                    " ($1::text,$2::uuid,$3,'field_a','R','{}','{}','{}',true,$1::text,now()-interval '1 day')",
                    "before_" + prefix,
                    tenant,
                    "dec_later_" + prefix,
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app), base_url="http://test"
            ) as client:

                async def post(body, key, status=200):
                    answer = await client.post(
                        "/v1/outcomes/record",
                        json={**body, "idempotency_key": key},
                        headers=headers,
                    )
                    assert answer.status_code == status, answer.text
                    return answer.json()

                direct = await post(payload, "direct_" + prefix)
                assert (
                    direct["success"] is None and direct["outcome"]["metrics"]["n_evaluated"] == 0
                )
                verified = await post(marked, "verified_" + prefix)
                assert verified["success"] is True
                assert (
                    verified["outcome"]["metrics"]["outcome_provenance"]["owner_label_verification"]
                    == "verified"
                )
                forged = {**marked, "planned": {"recommended_irrigation_mm": 99.0}}
                bad = await post(forged, "bad_" + prefix)
                assert bad["success"] is None and bad["outcome"]["metrics"]["n_evaluated"] == 0

                def about(**scope):
                    """The same claim about another decision, field or link."""
                    named = {
                        "decision_id": scope.get("requested_decision_id", decision),
                        "field_id": scope.get("field_id", "field_a"),
                    }
                    stated = {**marked["metrics"], "outcome_provenance": {**provenance, **scope}}
                    return {**marked, **named, "metrics": stated}

                # A decision on field A foretold nothing for field B, nor for another tenant.
                for i, scope in enumerate(
                    ({"field_id": "field_b"}, {"requested_decision_id": "dec_theirs_" + prefix})
                ):
                    unproven = await post(about(**scope), f"scope_{i}_{prefix}")
                    assert unproven["success"] is None, scope
                    assert unproven["outcome"]["metrics"]["n_evaluated"] == 0
                await post(about(decision_link_status="unlinked"), "verified_" + prefix, 409)
                # A comparison its own sender calls unproven stays without a verdict.
                for i, doubt in enumerate(
                    (
                        {"settlement": "unverified"},
                        {"unverified_metrics": ["irrigation"]},
                        {"planned_sources": {"recommended_irrigation_mm": "client_unverified"}},
                    )
                ):
                    assert (await post(about(**doubt), f"doubt_{i}_{prefix}"))["success"] is None
                # Every measurement the decision foretold is compared, named by the sender or not.
                both = about(requested_decision_id="dec_both_" + prefix)
                both["actual"] = {"actual_irrigation_mm": 12.0, "actual_water_used_mm": 900}
                assert (await post(both, "both_" + prefix))["success"] is None
                # The threshold is the decision's: a figure beside it cannot move it.
                near = about(
                    requested_decision_id="dec_both_" + prefix,
                    planned_sources={"season_budget_mm": "decision_record"},
                )
                near["planned"] = {"season_budget_mm": 100.0 + 8e-8}
                near["actual"] = {"actual_water_used_mm": 100.0 + 4e-8}
                assert (await post(near, "near_" + prefix))["success"] is False
                # No depth is below zero and no day of stress is half a day, stored or not.
                for name, actual_name, stored in (
                    ("recommended_irrigation_mm", "actual_irrigation_mm", -3),
                    ("predicted_stress_days", "observed_stress_days", 1.5),
                ):
                    odd = await post(
                        {
                            **about(
                                requested_decision_id=f"dec_{name}_{prefix}",
                                planned_sources={name: "decision_record"},
                            ),
                            "planned": {name: stored},
                            "actual": {actual_name: 0},
                        },
                        name + prefix,
                    )
                    assert odd["success"] is None, name
                forged_actual = {**marked, "actual": {"actual_irrigation_mm": 100.0}}
                actual = await post(forged_actual, "actual_" + prefix)
                assert actual["success"] is False
                actual_metrics = actual["outcome"]["metrics"]
                assert actual_metrics["metrics"][0]["status"] == "over"
                assert actual_metrics["metrics"][0]["actual"] == 100.0
                assert actual_metrics["n_success"] == 0 and actual_metrics["success_flags"] == []
                for i, malformed in enumerate((True, "12", -1, {}, [12], None)):
                    invalid = await post(
                        {**marked, "actual": {"actual_irrigation_mm": malformed}},
                        f"invalid_{i}_{prefix}",
                    )
                    assert (
                        invalid["success"] is None
                        and invalid["outcome"]["metrics"]["n_evaluated"] == 0
                    )
                import json

                for invalid_float in (float("nan"), float("inf"), -float("inf")):
                    rejected = await client.post(
                        "/v1/outcomes/record",
                        content=json.dumps(
                            {**marked, "actual": {"actual_irrigation_mm": invalid_float}}
                        ),
                        headers=headers,
                    )
                    assert rejected.status_code == 422, rejected.text
                missing = await post({**marked, "actual": {}}, "missing_" + prefix)
                assert (
                    missing["success"] is None and missing["outcome"]["metrics"]["n_evaluated"] == 0
                )
                altered_metrics = {
                    **marked["metrics"],
                    "metrics": [{"key": "irrigation", "status": "invented", "planned": 12.0}],
                    "n_success": 99,
                    "n_evaluated": 99,
                    "success_flags": ["invented"],
                    "owner_direct_scope": {"invented": True},
                }
                altered = await post({**marked, "metrics": altered_metrics}, "altered_" + prefix)
                assert altered["success"] is True
                assert "owner_direct_scope" not in altered["outcome"]["metrics"]
                canonical_metrics = altered["outcome"]["metrics"]
                assert canonical_metrics["metrics"][0]["status"] == "followed"
                assert canonical_metrics["n_evaluated"] == canonical_metrics["n_success"] == 1
                assert canonical_metrics["success_flags"] == ["irrigation_followed"]
                historical = await post(marked, "old_" + prefix)
                assert historical["replayed"] and historical["success"] is None
                # An outcome older than its decision was not measured against it.
                later = about(requested_decision_id="dec_later_" + prefix)
                await post(later, "before_" + prefix, 503)
                assert historical["outcome"]["historical_success"] is True
                assert historical["outcome"]["historical_metrics"] == {"historical": True}
                assert historical["outcome"]["metrics"]["data_completeness"] == 0.0
                assert all(
                    item["status"] == "needs_data"
                    for item in historical["outcome"]["metrics"]["metrics"]
                )
                await post(
                    {
                        **marked,
                        "region": "Other",
                        "metrics": {
                            **marked["metrics"],
                            "outcome_provenance": {**provenance, "region": "Other"},
                        },
                    },
                    "old_" + prefix,
                    409,
                )
                await post(
                    {
                        **marked,
                        "metrics": {
                            **marked["metrics"],
                            "outcome_provenance": {
                                **provenance,
                                "requested_decision_id": None,
                                "decision_link_status": "unlinked",
                            },
                        },
                    },
                    "old_" + prefix,
                    503,
                )
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                assert (
                    await conn.fetchval(
                        "SELECT success FROM outcome_record WHERE outcome_id=$1", "old_" + prefix
                    )
                    is True
                )
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM decision_outbox_events WHERE tenant_id=$1::uuid AND aggregate_id=$2",
                        tenant,
                        "old_" + prefix,
                    )
                    == 0
                )
                # Learning is told what the owner proved, not what the caller claimed.
                told = await conn.fetch(
                    "SELECT o.success, e.payload::jsonb -> 'success' AS told FROM outcome_record o"
                    " JOIN decision_outbox_events e ON e.tenant_id = o.tenant_id"
                    " AND e.aggregate_id = o.outcome_id WHERE o.tenant_id = $1::uuid",
                    tenant,
                )
                assert {(row["success"], row["told"]) for row in told} == {
                    (True, "true"),
                    (False, "false"),
                    (None, "null"),
                }
        finally:
            await conn.close()
            await persistence.close_pools()

    asyncio.run(case())
