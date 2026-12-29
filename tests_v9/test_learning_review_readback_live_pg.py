"""E04 review readback after a conflict, using the real event bus and RLS."""

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind", ["model_promotion", "irrigation"])
def test_e04_race_readback_is_bound_to_authorized_tenant_and_digest(kind, monkeypatch):
    if not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("requires disposable PostgreSQL")
    import asyncpg
    import httpx
    from api import platform_runtime
    from api.routers import learning
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    tenant, pid = str(uuid4()), uuid4().hex
    digest = uuid4().hex * 2
    actor = [tenant, "owner"]
    person = str(uuid4())
    app = FastAPI()
    app.include_router(learning.router)
    app.dependency_overrides[platform_runtime.get_current_user] = lambda: UserSchema(
        person, actor[0], UserRole(actor[1]), "review"
    )

    async def go():
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        pool = await asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=3)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        try:
            if kind == "irrigation":
                await admin.execute(
                    """INSERT INTO irrigation_learning_proposals
                       (tenant_id,field_id,season_id,proposal_id,status,source_lineage,evidence_digest,proposal_digest)
                       VALUES ($1,'field','season',$2,'review_ready','{}',$3,$3)""",
                    tenant,
                    pid,
                    digest,
                )
            else:
                await admin.execute(
                    """INSERT INTO governed_model_promotion_candidates
                       (tenant_id,season_id,candidate_id,task,status,evidence,candidate_digest)
                       VALUES ($1,'season',$2,'model','review_ready','{}',$3)""",
                    tenant,
                    pid,
                    digest,
                )
            path = "/api/v1/learning/governed-proposals"
            one = dict(kind=kind, proposal_id=pid)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            ) as c:

                async def submit(decision, expected=digest):
                    return await c.post(
                        f"{path}/{kind}/{pid}/review",
                        json={
                            "decision": decision,
                            "reason": decision + "-evidence",
                            "expected_digest": expected,
                        },
                    )

                actor[1] = "manager"
                assert (await c.get(path, params=one)).status_code == 403
                actor[1] = "owner"
                assert (await submit("accept", "0" * 64)).status_code == 409
                result = await asyncio.gather(submit("accept"), submit("reject"))
                assert sorted(r.status_code for r in result) == [200, 409], [r.text for r in result]
                winner = next(r.json() for r in result if r.status_code == 200)
                assert not (await c.get(path)).json()["items"]
                (record,) = (await c.get(path, params=one)).json()["items"]
                receipt = record["review_receipt"]
                assert receipt["reason"] == winner["reason"] and receipt["event_id"]
                assert record["status"] == winner["status"] and receipt["applied"] is False
                assert record["reviewed_by"] == person and record["digest"] == digest
                actor[0] = str(uuid4())
                assert (await c.get(path, params=one)).status_code == 404
                # The receipt must point to a persisted event in this tenant.
                assert (
                    await admin.fetchval(
                        "SELECT count(*) FROM events WHERE tenant_id=$1 AND event_id::text=$2",
                        tenant,
                        str(receipt["event_id"]),
                    )
                    == 1
                )
        finally:
            # Append-only audit records must survive until database teardown.
            try:
                await pool.close()
                await admin.execute(
                    "DELETE FROM event_outbox WHERE event_id IN "
                    "(SELECT event_id FROM events WHERE tenant_id=$1)",
                    tenant,
                )
                for table in (
                    "governed_model_promotion_candidates",
                    "irrigation_learning_proposals",
                ):
                    await admin.execute(f"DELETE FROM {table} WHERE tenant_id=$1", tenant)
            finally:
                await admin.close()

    asyncio.run(go())
