"""New cross-service cases for the integration settings, on disposable RLS PostgreSQL."""

import json
from uuid import UUID

import pytest

from tests_v9.test_crop_stress_source_to_snapshot_live_pg import _journey
from tests_v9.test_water_source_assignment_journey_live_pg import _bound, _run, _sample, post_sample

pytestmark = pytest.mark.integration


def test_farm_choices_and_version_gate_real_producer(monkeypatch):
    monkeypatch.setenv("SAHOOL_WATER_QUALITY_PROJECTIONS", "1")

    async def case(client, db, fields, actor):
        from api.routers import fields as field_router
        from api.routers import settings

        app = client._transport.app
        app.include_router(field_router.router)
        app.include_router(settings.router)
        field = fields[0]
        farm = await db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", field)
        path = f"/api/v1/fields/{field}?view=integrations"
        before = await client.get(path)
        assert before.status_code == 200, before.text
        assert before.json()["links"]["salinity"]
        assert not before.json()["links"]["leases"]
        payload = dict(
            scope="farm",
            farm_id=farm,
            key="links.salinity",
            expected_version=0,
            value=dict(value=0, decided_by="field owner"),
        )
        result = await client.put("/api/v1/settings", json=payload)
        assert result.status_code == 200, result.text
        assert (await client.put("/api/v1/settings", json=payload)).status_code == 409
        payload["value"]["value"] = 0.5
        assert (await client.put("/api/v1/settings", json=payload)).status_code == 422
        assert not (await client.get(path)).json()["links"]["salinity"]
        saved = (await client.get("/api/v1/settings", params={"farm_id": farm})).json()
        assert saved["history"][0]["key"] == "links.salinity"
        url, params, _ = await _bound(client, field)
        sample = await post_sample(client, url, params, {**_sample(), "ec_ds_m": "0.6"})
        assert sample.json()["projection"]["reason"] == "farm_link_disabled", sample.text
        assert not await db.fetchval(
            "SELECT 1 FROM canonical_projection_requests WHERE field_id=$1", field
        )
        actor[:] = [0, 1, "manager"]
        for other in fields[1:]:
            assert (
                await client.get(f"/api/v1/fields/{other}?view=integrations")
            ).status_code == 404

    _run(case)


def test_memory_approval_revocation_hides_previously_visible_zero(tmp_path, monkeypatch):
    async def scenario(product, submit, read, totals):
        from api.crop_stress_memory_service import reviewed_memory
        from api.platform_runtime import get_pool

        raw = product("zero-review", 0)
        await submit(raw)
        data = json.loads(raw)
        args = (data["tenant_id"], data["field_id"], data["season_id"])
        async with get_pool().acquire() as conn, conn.transaction(readonly=True):
            await conn.execute(
                "SELECT set_config('app.current_tenant',$1,true)", str(UUID(args[0]))
            )
            actual = await reviewed_memory(conn, *args)
            assert actual["burden"] == 0 and actual["observations"] == 1
            assert actual["sources"] == ["test-reviewed"]
            (tmp_path / "review.json").write_text("{}", encoding="utf-8")
            assert await reviewed_memory(conn, *args) is None
        assert await totals() == (1, 1, 1)

    _journey(monkeypatch, tmp_path, scenario)


def test_mobile_manual_permission_follows_role_with_same_farm():
    async def case(client, db, fields, actor):
        from api.routers import fields as field_router
        from api.routers import settings

        app = client._transport.app
        app.include_router(field_router.router)
        app.include_router(settings.router)
        field = fields[0]
        farm = await db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", field)
        save = await client.put(
            "/api/v1/settings",
            json=dict(
                scope="farm",
                farm_id=farm,
                key="links.manual",
                expected_version=0,
                value=dict(value=1, decided_by="owner"),
            ),
        )
        assert save.is_success
        for role, allowed in (("manager", True), ("worker", False), ("viewer", False)):
            actor[:] = [0, 1, role]
            access = await client.get(f"/api/v1/fields/{field}?view=integrations")
            assert access.status_code == 200
            assert access.json()["links"]["manual"] is True
            assert access.json()["can_confirm_manual"] is allowed

    _run(case)
