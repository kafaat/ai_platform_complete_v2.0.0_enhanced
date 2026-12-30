"""GEO-O03 through the farm settings API, a non-bypass role and PostGIS v114."""

from uuid import uuid4

import pytest

from tests_v9.test_water_source_assignment_journey_live_pg import _run

ROOT = "/api/v1/gis/cloud-native"
pytestmark = pytest.mark.integration


def _gis(case):
    async def exercise(client, db, fields, actor):
        from api.routers import fields as lookup
        from api.routers import gis_cloud_native as gis
        from api.routers import settings

        for routes in (gis, lookup, settings):
            client._transport.app.include_router(routes.router)
        field = fields[0]
        farm, tenant = await db.fetchrow(
            "SELECT farm_id,tenant_id FROM fields WHERE field_id=$1",
            field,
        )

        async def enable(link, value=1, version=0):
            setting = dict(
                scope="farm",
                farm_id=farm,
                key="links.gis_" + link,
                expected_version=version,
                value=dict(value=value, decided_by="owner"),
            )
            reply = await client.put("/api/v1/settings", json=setting)
            assert reply.is_success, reply.text

        async def call(path, body=None, *, status=200, workspace=field, method=None, **params):
            if workspace is not None:
                params["workspace_field"] = workspace
            reply = await client.request(
                method or ("POST" if body is not None else "GET"),
                ROOT + path,
                params=params,
                json=body,
            )
            assert reply.status_code == status, (path, reply.text[:300])
            return reply

        try:
            await case(client, db, fields, actor, enable, call)
        finally:
            for table in (
                "geometry_locks",
                "geometry_editing_sessions",
                "raster_registry",
                "settings",
            ):
                await db.execute(f"DELETE FROM {table} WHERE tenant_id=$1", tenant)

    _run(exercise)


def test_catalog_tiles_and_download_use_the_selected_field(monkeypatch):
    async def case(client, db, fields, actor, enable, call):
        from unittest.mock import AsyncMock

        from api.routers import gis_cloud_native as gis

        field, other, alien = fields
        tile = AsyncMock(return_value=b"png-stub")
        monkeypatch.setattr(gis, "fetch_registered_cog_tile", tile)
        await call("/stac/conformance", status=403)
        await enable("catalog")
        assert (await call("/stac/conformance")).json()["conformsTo"]
        assert "index_type" in (await call("/stac/queryables")).json()["properties"]
        assert (await call("/ogc")).json()["links"]
        await db.execute(
            "UPDATE fields SET geom=ST_MakeEnvelope(44,15,44.1,15.1,4326) WHERE field_id=$1", field
        )
        path = "/ogc/collections/fields/items"
        await call(path, field_id=other, status=422)
        await call(path, status=422)
        (feature,) = (await call(path, field_id=field)).json()["features"]
        assert feature["id"] == field and feature["geometry"]["type"] == "Polygon"
        ids = []
        for item in (field, other):
            ids.append(
                str(
                    await db.fetchval(
                        """
                INSERT INTO raster_registry(id,tenant_id,field_id,scene_id,product_date,index_type,cog_url,bbox)
                SELECT $1,tenant_id,field_id,field_id,current_date,'ndvi','https://cdn.example/r.tif',
                       '[44,15,44.1,15.1]' FROM fields WHERE field_id=$2 RETURNING id
            """,
                        uuid4(),
                        item,
                    )
                )
            )
        for url in (
            "/stac/collections/sahool-ndvi",
            "/mosaicjson",
            "/scene-ranking",
            "/scene-processing-plan",
        ):
            response = await call(url, field_id=field)
            assert other not in response.text
            if url == "/scene-ranking":
                assert response.json()["ranked"][0]["record"]["id"] == ids[0]
        for suffix in ("tilejson.json", "tiles/10/637/468.png"):
            await call(f"/rasters/{ids[1]}/{suffix}", status=404)
            reply = await call(f"/rasters/{ids[0]}/{suffix}")
            if suffix.endswith(".png"):
                assert reply.content == b"png-stub"
                assert "no-store" in reply.headers["cache-control"]
            else:
                assert reply.json()["bounds"] == [44, 15, 44.1, 15.1]
        assert tile.await_count == 1
        export = "/geoparquet/export"
        await call(export, {}, status=403, field_id=field, download=True)
        await enable("export")
        await call(export, {}, status=422, workspace=None)
        data = await call(export, {}, field_id=field, download=True)
        assert "no-store" in data.headers["cache-control"]
        if data.headers["content-type"] == "application/x-ndjson":
            assert data.json()["geometry"] == feature["geometry"]
            assert data.json()["field_id"] == field and other not in data.text
        else:
            assert data.content.startswith(b"PAR1")
        actor[:] = [0, 1, "manager"]
        for denied in (other, alien):
            await call(path, field_id=denied, workspace=denied, status=404)
        await db.execute(
            "UPDATE farm_access_grants SET is_active=false WHERE farm_id="
            "(SELECT farm_id FROM fields WHERE field_id=$1)",
            field,
        )
        await call(export, {}, field_id=field, status=404, download=True)

    _gis(case)


def test_only_tenant_owner_can_export_a_legacy_field_without_a_workspace(monkeypatch, tmp_path):
    async def case(client, db, fields, actor, enable, call):
        field, legacy, alien = fields
        await db.execute(
            "UPDATE fields SET farm_id=NULL,geom=ST_MakeEnvelope(44,15,44.1,15.1,4326) "
            "WHERE field_id=$1",
            legacy,
        )
        monkeypatch.setenv("GEOEXPORT_DIR", str(tmp_path))
        path = "/geoparquet/export"
        # A bound field cannot bypass the farm setting through the direct client.
        await call(path, {}, field_id=field, workspace=None, status=403)
        await call(path, {}, field_id=legacy, workspace=legacy, status=404)
        await call(path, {}, field_id=legacy, workspace=field, status=422)
        for missing in (alien, "missing"):
            await call(path, {}, field_id=missing, workspace=None, status=404)
        direct = await call(path, {}, field_id=legacy, workspace=None)
        assert direct.json()["rows"] == 1
        data = await call(path, {}, field_id=legacy, workspace=None, download=True)
        if data.headers["content-type"] == "application/x-ndjson":
            assert data.json()["field_id"] == legacy and "farm_id" not in data.json()
        else:
            assert data.content.startswith(b"PAR1")
        actor[:] = [0, 1, "manager"]
        for flag in ("0", "1"):
            monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", flag)
            await call(path, {}, field_id=legacy, workspace=None, status=404)
            await call(path, {}, field_id=legacy, workspace=None, download=True, status=404)

    _gis(case)


def test_session_lock_conflict_history_and_disable():
    async def case(client, db, fields, actor, enable, call):
        field = fields[0]
        base = {"field_id": field}
        session = "/editing-sessions"
        history = session + "/undo-redo"
        await call("/locks", base, status=403)
        await enable("edit")
        await call(session, base, status=409)
        assert (await call("/locks", base)).json()["locked"]
        actor[:] = [0, 1, "manager"]
        await call("/locks", base, status=409)
        await call(session, base, workspace=None, status=409)
        assert not (await call("/locks/" + field, method="DELETE")).json()["released"]
        actor[:] = [0, 0, "owner"]
        await call(history, dict(base, action="push"), status=422)
        for note in ("one", "two"):
            await call(history, dict(base, action="push", event={"note": note}))
        await call(session, dict(base, enabled_layers=["ndvi"]))
        step = (await call(history, dict(base, action="undo"))).json()
        assert step["undo_stack"][0]["note"] == "one" and step["redo_stack"][0]["note"] == "two"
        assert len((await call(history, dict(base, action="redo"))).json()["undo_stack"]) == 2
        await db.execute(
            "UPDATE geometry_locks SET expires_at=now()-interval '1 second' WHERE field_id=$1",
            field,
        )
        await call(session, base, status=409)
        await call("/locks", base)
        await enable("edit", 0, 1)
        await call(session, base, workspace=None, status=403)
        assert (await call("/locks/" + field, method="DELETE")).json()["released"]

    _gis(case)


def test_history_needs_the_lock_and_an_unreadable_setting_opens_nothing():
    async def case(client, db, fields, actor, enable, call):
        base = {"field_id": fields[0]}
        session, history = "/editing-sessions", "/editing-sessions/undo-redo"
        await enable("edit")
        await call("/locks", base)
        await call(session, base)
        push = dict(base, action="push", event={"note": "one"})
        await call(history, push)
        # The person's own session outlives the lock: the lock alone must refuse.
        await db.execute(
            "UPDATE geometry_locks SET expires_at=now()-interval '1 second' WHERE field_id=$1",
            fields[0],
        )
        refused = await call(history, push, status=409)
        assert refused.json()["detail"] == "An active lock is required"
        changed = await db.execute(
            "UPDATE settings SET value='{\"value\": 7}'::jsonb "
            "WHERE key LIKE '%gis_edit%' "
            "AND tenant_id=(SELECT tenant_id FROM fields WHERE field_id=$1)",
            fields[0],
        )
        assert changed != "UPDATE 0"
        await call(session, base, workspace=None, status=403)

    _gis(case)


def test_cog_authority_precedes_owner_command(monkeypatch):
    async def case(client, db, fields, actor, enable, call):
        from unittest.mock import AsyncMock

        from api.routers import gis_cloud_native as gis

        field = fields[0]
        body = dict(
            field_id=field,
            product_date="2026-01-03",
            index_type="ndvi",
            cog_url="https://cdn.example/scene.tif",
        )
        path = "/cog-registry"
        monkeypatch.setenv("COG_TILE_ALLOWED_HOSTS", "cdn.example")

        async def register(tenant_id, payload):
            return {
                "registered": True,
                "entry": dict(payload, id=str(uuid4()), tenant_id=tenant_id),
            }

        owner = AsyncMock(side_effect=register)
        monkeypatch.setattr(gis, "register_cog_asset", owner)
        await call(path, body, status=403, workspace=None)
        await enable("cog")
        actor[:] = [0, 1, "worker"]
        links = (await client.get(f"/api/v1/fields/{field}?view=integrations")).json()["links"]
        assert links["gis_cog"] is False
        await call(path, body, status=403)
        actor[:] = [0, 1, "manager"]
        for url in ("https://other.example/x", body["cog_url"] + "?token=x"):
            await call(path, dict(body, cog_url=url), status=422)
        await call(path, body, workspace=fields[1], status=422)
        assert not owner.called
        item = (await call(path, body)).json()["stac_item"]
        assert item["properties"]["sahool:field_id"] == field
        assert owner.await_count == 1
        owner.side_effect = None
        owner.return_value = {"entry": dict(body, tenant_id=str(uuid4()))}
        await call(path, body, status=502)

    _gis(case)


def test_analysis_is_a_scoped_preview():
    async def case(client, db, fields, actor, enable, call):
        field = fields[0]
        await call("/ai-boundary/plan", dict(field_id=field), status=403)
        await enable("analysis")
        await call("/ai-boundary/plan", dict(field_id=fields[1]), status=422)
        assert (await call("/ai-boundary/plan", dict(field_id=field))).json()[
            "requires_human_review"
        ]
        result = await call(
            "/phase6/boundaries/extract", dict(field_id=field, imagery_bbox=[44, 15, 44.1, 15.1])
        )
        assert "human_review_required_before_commit" in result.json()["warnings"]

        async def preview(kind, coordinates):
            seed = {"type": kind, "coordinates": coordinates}
            body = {"field_id": field, "seed_geometry": seed}
            data = (await call("/phase6/boundaries/extract", body)).json()
            assert data["topology"]["valid"] and data["topology"]["area_ha"] == data["area_ha"]
            return data["area_ha"]

        shell = [[44, 15], [44.04, 15], [44.04, 15.04], [44, 15.04], [44, 15]]
        hole = [[44.01, 15.01], [44.03, 15.01], [44.03, 15.03], [44.01, 15.03], [44.01, 15.01]]
        gross = await preview("Polygon", [shell])
        assert await preview("Polygon", [shell, hole]) == pytest.approx(gross * 0.75)
        second = [[x + 0.1, y] for x, y in shell]
        multi = await preview("MultiPolygon", [[shell, hole[::-1]], [second]])
        assert multi == pytest.approx(gross * 1.75)
        zones = await call("/management-zones/summary", dict(values=[0, 1, 2, 3], n_zones=2))
        assert len(zones.json()["zones"]) == 2
        prescription = await call(
            "/phase6/prescriptions/generate",
            dict(
                zone_features=[dict(zone=1, rate_multiplier=0)],
                crop="wheat",
                prescription_type="seed",
            ),
        )
        assert prescription.json()["features"][0]["properties"]["rate"] == 0
        stability = await call("/phase6/yield-stability", dict(history={"1": [2, 3, 4]}))
        assert stability.json()["classes"][0]["mean_yield"] == 3
        profit = await call(
            "/phase6/profitability-map",
            dict(
                zones=[dict(zone=1, mean_yield=3)],
                market_price_per_t=50,
                variable_costs_per_ha={"total": 100},
            ),
        )
        assert profit.json()["features"][0]["profit_per_ha"] == 50
        twin = (
            await call(
                "/phase6/digital-twin/snapshot", dict(farm={}, fields=[dict(field_id=field)])
            )
        ).json()
        assert twin["preview_only"] and not twin["decision_eligible"]

    _gis(case)


def test_real_platform_openapi_describes_scoped_web_operations():
    import json
    from pathlib import Path

    from api.main import app

    operations = json.loads(
        (Path(__file__).parents[1] / "config/platform_http_operations.json").read_text(
            encoding="utf-8"
        )
    )
    paths = app.openapi()["paths"]
    found = {}
    for key, evidence in operations["review"].items():
        if evidence.get("call_chain", [None])[0] != "services/api/gisWorkspace.ts":
            continue
        method, path = key.split()
        spec = paths[path][method.lower()]
        params = {p["name"]: p for p in spec["parameters"]}
        assert params["workspace_field"]["in"] == "query"
        if path.endswith("export"):
            assert params["field_id"]["required"] and not params["download"]["required"]
        found[path] = spec["responses"]["200"]["content"]
    assert len(found) == 23
    assert {"application/x-ndjson", "application/vnd.apache.parquet", "application/json"} <= set(
        found[ROOT + "/geoparquet/export"]
    )
    assert set(found[ROOT + "/rasters/{raster_id}/tiles/{z}/{x}/{y}.png"]) == {"image/png"}


def test_workspace_previews_exclude_private_provider_locations():
    async def case(client, db, fields, actor, enable, call):
        await enable("catalog")
        field = fields[0]
        await db.execute(
            """
            INSERT INTO raster_registry(tenant_id,field_id,product_date,index_type,cog_url,metadata)
            SELECT tenant_id,field_id,current_date,'ndvi','https://private.example/image?key=example',
                   '{"provider":"private.example"}' FROM fields WHERE field_id=$1
        """,
            field,
        )
        for path in ("/scene-ranking", "/scene-processing-plan", "/mosaicjson"):
            preview = await call(path, field_id=field)
            assert "private.example" not in preview.text
            if path == "/mosaicjson":
                assert "/tiles/" in preview.text
            else:
                assert preview.json()["ranked"][0]["record"]["field_id"] == field

    _gis(case)
