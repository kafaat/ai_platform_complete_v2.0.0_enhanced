"""The new publication caller cannot change the field, farm or retry payload."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from tests_v9.test_water_source_assignment_journey_live_pg import _run


@pytest.mark.integration
def test_browser_capability_graph_is_bound_to_the_live_project(monkeypatch):
    async def case(client, db, fields, actor):
        from api.routers import fields as lookup
        from api.routers import irrigation_engineering as router
        from api.routers import settings

        for routes in (router, lookup, settings):
            client._transport.app.include_router(routes.router)
        field, other = fields[:2]
        farm = await db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", field)
        project = await db.fetchval(
            """
            INSERT INTO irrigation_projects (tenant_id,field_id,farm_id,name)
            SELECT tenant_id,field_id,farm_id,'integration' FROM fields WHERE field_id=$1 RETURNING id
        """,
            field,
        )
        receipt = {"field_id": field, "capability_digest": "a" * 64}
        publisher = AsyncMock(return_value=SimpleNamespace(to_dict=lambda: receipt))
        monkeypatch.setattr(router, "publish_irrigation_capability_graph", publisher)
        path = f"/api/v1/irrigation/engineering/projects/{project}/capability-graph"
        headers = {"Idempotency-Key": str(uuid4())}
        assets = {
            name + "_id": str(uuid4())
            for name in ("pump", "machine", "controller", "energy_system", "package")
        }

        async def publish(target=field, data=assets):
            return await client.post(path, params={"field_id": target}, json=data, headers=headers)

        assert (await publish()).status_code == 403
        setting = dict(
            scope="farm",
            farm_id=farm,
            key="links.graph",
            expected_version=0,
            value=dict(value=1, decided_by="owner"),
        )
        assert (await client.put("/api/v1/settings", json=setting)).is_success
        assert (await client.get(f"/api/v1/fields/{field}?view=integrations")).json()["links"][
            "graph"
        ]
        assert (await publish(other)).status_code == 404
        # The project's farm and the person's farm are both checked on every publication.
        owned = "UPDATE irrigation_projects SET farm_id=(SELECT farm_id FROM fields WHERE field_id=$2) WHERE id=$1"
        await db.execute(owned, project, other)
        assert (await publish()).status_code == 404
        await db.execute(owned, project, field)
        grants = "UPDATE farm_access_grants SET is_active=$2 WHERE farm_id=$1"
        actor[:] = [0, 1, "manager"]
        await db.execute(grants, farm, False)
        assert (await publish()).status_code == 404
        await db.execute(grants, farm, True)
        actor[:] = [0, 0, "owner"]
        assert publisher.await_count == 0
        assert (await publish()).json() == (await publish()).json() == receipt
        assert (await publish(data={**assets, "pump_id": str(uuid4())})).status_code == 409
        await db.execute(
            "UPDATE irrigation_projects SET lifecycle_state='retired' WHERE id=$1", project
        )
        assert (await publish()).status_code == 404
        assert publisher.await_count == 1

    _run(case)


@pytest.mark.integration
def test_web_and_mobile_command_sources_stay_distinct():
    async def case(client, db, fields, actor):
        from api.command_store import CommandSource, CommandStore
        from api.idempotency import _idempotent

        tenant = str(await db.fetchval("SELECT tenant_id FROM fields WHERE field_id=$1", fields[0]))
        for kwargs, expected in (({"source": CommandSource.WEB}, "web"), ({}, "mobile")):
            key = str(uuid4())
            async with db.transaction():
                await _idempotent(
                    CommandStore(None, conn=db),
                    key,
                    AsyncMock(return_value={"ok": True}),
                    command_type="irrigation.graph.publish",
                    actor_id=str(uuid4()),
                    tenant_id=tenant,
                    payload={},
                    request_digest="b" * 64,
                    **kwargs,
                )
                assert (
                    await db.fetchval("SELECT source FROM commands WHERE command_id=$1", key)
                    == expected
                )

    _run(case)
