"""Reviewed DLQ updates are atomic, tenant-bound and immune to later arrivals."""

from __future__ import annotations

import asyncio
import os
import secrets
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs disposable PostgreSQL")
def test_only_reviewed_rows_or_transaction_rollback(monkeypatch):
    import asyncpg

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    monkeypatch.delenv("DENYLIST_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    from api import platform_runtime as runtime
    from api.routers import admin
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(admin.router)
    secret = secrets.token_hex(32)
    monkeypatch.setattr(runtime, "JWT_SECRET", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_KEY", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_ALGORITHM", "HS256")
    monkeypatch.setattr(runtime, "_DENYLIST", runtime.InMemoryDenylist())
    tenant = uuid4()
    token = runtime.create_token(UserSchema("reviewer", str(tenant), UserRole.OWNER, "reviewer"))
    path = "/api/v1/admin/events/dead-letter/requeue-all?require_review=true"

    async def case(pool):
        monkeypatch.setattr(runtime, "_DB_POOL", pool)
        # One session, temporary relations only. Closing the pool discards the entire fixture.
        await pool.execute("""
            CREATE TEMP TABLE events(event_id integer PRIMARY KEY, tenant_id uuid NOT NULL);
            CREATE TEMP TABLE event_outbox(
                outbox_id bigint PRIMARY KEY, event_id integer NOT NULL, status text,
                retry_count integer DEFAULT 8, last_error text DEFAULT 'unavailable'
            );
        """)
        await pool.execute("INSERT INTO events VALUES (1, $1), (2, $2)", tenant, uuid4())
        await pool.execute("""INSERT INTO event_outbox (outbox_id,event_id,status)
            VALUES (11,1,'failed'),(12,1,'failed'),(13,2,'failed'),(14,1,'sent')""")

        async def states():
            return [
                tuple(row)
                for row in await pool.fetch(
                    "SELECT outbox_id,status,retry_count,last_error FROM event_outbox ORDER BY outbox_id"
                )
            ]

        async with httpx.AsyncClient(
            base_url="https://platform.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            initial = await states()
            for selection, expected in (
                (None, 422),
                ([], 422),
                ([11, 11], 422),
                ([True], 422),
                ([11, 13], 409),
                ([11, 14], 409),
                ([11, 90], 409),
            ):
                payload = {"reviewed_outbox_ids": selection} if selection is not None else None
                response = await client.post(path, json=payload)
                assert response.status_code == expected, response.text
                assert await states() == initial
            reviewed = {"reviewed_outbox_ids": [12, 11]}
            await pool.execute(
                "INSERT INTO event_outbox (outbox_id,event_id,status) VALUES (15,1,'failed')"
            )
            result = await client.post(path, json=reviewed)
            assert result.status_code == 200, result.text
            assert result.json() == {"requeued_count": 2, "requeued_outbox_ids": [11, 12]}
            assert await states() == [
                (11, "pending", 0, None),
                (12, "pending", 0, None),
                *initial[2:],
                (15, "failed", 8, "unavailable"),
            ]
            assert (await client.post(path, json=reviewed)).status_code == 409

    async def run():
        async with asyncpg.create_pool(
            os.environ["TEST_DATABASE_URL"], min_size=1, max_size=1
        ) as pool:
            await case(pool)

    asyncio.run(run())
