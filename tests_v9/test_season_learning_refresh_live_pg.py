"""Late and corrected yield labels produce governed revisions, without another season.closed."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]


def test_late_outcome_refresh_is_transactional_and_review_is_bound_to_the_head():
    required = os.getenv("GOVERNED_LEARNING_REVIEW_CERTIFICATION_REQUIRED") == "1"
    if not os.getenv("TEST_DATABASE_URL") and not required:
        pytest.skip("needs migrated TEST_DATABASE_URL with a tenant-restricted role")
    asyncpg = importlib.import_module("asyncpg") if required else pytest.importorskip("asyncpg")
    platform = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
    if str(platform) not in sys.path:
        sys.path.insert(0, str(platform))
    asyncio.run(_scenario(asyncpg))


async def _scenario(asyncpg):
    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    transaction = conn.transaction()
    try:
        await transaction.start()
        if await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"refresh_{uuid.uuid4().hex}"
            await conn.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'SET LOCAL ROLE "{role}"'
            )
        tenant = str(uuid.uuid4())
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await _exercise_refresh(conn, tenant)
    finally:
        await transaction.rollback()
        await conn.close()


async def _exercise_refresh(conn, tenant):
    from api.learning_feedback import (
        list_pending_learning_proposals,
        process_pending_season_refresh,
        process_season_closed_event,
        record_learning_proposal_review,
    )

    async def close(event_id):
        return await process_season_closed_event(
            conn,
            event_id=event_id,
            tenant_id=tenant,
            field_id="f1",
            season_id="s1",
            minimum_outcomes=2,
        )

    async def claim():
        return await process_pending_season_refresh(conn, tenant_id=tenant)

    async def pending():
        items = await list_pending_learning_proposals(conn, kind="model_promotion", limit=20)
        return [item["proposal_id"] for item in items]

    async def review(candidate):
        return await record_learning_proposal_review(
            conn,
            kind="model_promotion",
            proposal_id=candidate["candidate_id"],
            decision="accept",
            reason="reviewed pool",
            reviewed_by="owner-1",
            tenant_id=tenant,
            reviewed_pool_digest=candidate["evidence"]["pool_digest"],
        )

    async def add(n):
        await conn.execute(
            """INSERT INTO recommendation_outcomes
               (tenant_id,field_id,farm_id,season_id,crop,recommendation_id,
                predicted_yield_t_ha,actual_yield_t_ha,accepted,matured_within_lag)
               VALUES($1,$2,$3,$4,'wheat',$5,4,4.2,true,true)""",
            tenant,
            f"f{n}",
            f"farm{n}",
            f"s{n}",
            f"r{n}",
        )

    async def correct(value):
        await conn.execute(
            """UPDATE recommendation_outcomes SET actual_yield_t_ha=$2
               WHERE tenant_id=$1 AND recommendation_id='r1'""",
            tenant,
            value,
        )

    await add(2)
    assert await claim() is None
    with pytest.raises(ValueError, match="RESERVED_SEASON_REFRESH_EVENT_ID"):
        await close("season-refresh:" + str(uuid.uuid4()))
    original = str(uuid.uuid4())
    blocked = await close(original)
    assert blocked["status"] == "blocked"
    # E2 had the same evidence as E1. Redelivery of either event after a
    # correction must return its original snapshot and leave the queue untouched.
    duplicate = str(uuid.uuid4())
    assert (await close(duplicate))["replay_reason"] == "LEARNING_DIGEST_ALREADY_RECORDED"
    await add(1)
    pending_sql = """SELECT request_id FROM season_learning_refresh_requests
                     WHERE tenant_id=$1 AND field_id='f1' AND season_id='s1'"""
    request = await conn.fetchval(pending_sql, tenant)
    assert request is not None
    assert (await close(original))["evaluation"] == blocked["evaluation"]
    assert (await close(duplicate))["evaluation"] == blocked["evaluation"]
    assert await conn.fetchval(pending_sql, tenant) == request
    assert await process_pending_season_refresh(conn, tenant_id=str(uuid.uuid4())) is None
    assert await pending() == []
    # Losing a worker between projection and commit must preserve the same request.
    savepoint = conn.transaction()
    await savepoint.start()
    transient = await claim()
    await savepoint.rollback()
    ready = await claim()
    current = ready["promotion_candidate"]
    assert current == transient["promotion_candidate"]
    assert (await close(duplicate))["evaluation"] == blocked["evaluation"]
    assert ready["status"] == "review_ready"
    assert ready["evaluation"]["minimum_outcomes"] == 2
    assert ready["evaluation"]["independent_units"] == 2
    assert current["auto_promote"] is False
    assert await pending() == [current["candidate_id"]]
    assert await claim() is None
    await correct(4.2)
    assert await claim() is None
    await correct(4.4)
    await correct(4.5)
    with pytest.raises(ValueError, match="LEARNING_PROPOSAL_SUPERSEDED"):
        await review(current)
    corrected = (await claim())["promotion_candidate"]
    assert corrected["candidate_id"] != current["candidate_id"]
    assert await claim() is None
    with pytest.raises(ValueError, match="LEARNING_PROPOSAL_SUPERSEDED"):
        await review(current)
    assert (await review(corrected))["applied"] is False
    await correct(4.2)
    reverted = (await claim())["promotion_candidate"]
    assert reverted["candidate_id"] not in (current["candidate_id"], corrected["candidate_id"])
    assert await pending() == [reverted["candidate_id"]]
    assert (await review(corrected))["idempotent_replay"] is True
    assert (await close(str(uuid.uuid4())))["idempotent_replay"] is True
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM decision_learning_runs WHERE tenant_id=$1", tenant
        )
        == 4
    )

    # A peer farm disqualifies its sole outcome. The first field loses quorum
    # immediately, even though no local outcome row changed.
    await conn.execute(
        """UPDATE recommendation_outcomes SET matured_within_lag=false
           WHERE tenant_id=$1 AND recommendation_id='r2'""",
        tenant,
    )
    with pytest.raises(ValueError, match="LEARNING_PROPOSAL_SUPERSEDED"):
        await review(reverted)
    assert await pending() == []
    disqualified = await claim()
    assert disqualified["status"] == "blocked"
    assert disqualified["evaluation"]["independent_units"] == 1
    assert await claim() is None
    # A new raw crop alias for the paired peer must also be discovered.
    await conn.execute(
        """UPDATE recommendation_outcomes SET crop='قمح', matured_within_lag=true
           WHERE tenant_id=$1 AND recommendation_id='r2'""",
        tenant,
    )
    assert (await claim())["status"] == "review_ready"
    assert await claim() is None
