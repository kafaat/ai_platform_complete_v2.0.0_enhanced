"""Drawing saves run their PostGIS topology SQL on a real server, under the restricted role.

``_validate_topology_postgis`` guards POST /api/v1/drawing-features, POST .../validate and
PATCH .../{feature_id}. Its statement named a CTE ``overlaps``, a reserved word in PostgreSQL
(``42601 syntax error at or near "overlaps"``), so every save and every validation returned 503
while the static tests, which only read the SQL text, stayed green. This test sends the three
requests through the real app to PostgreSQL 16 + PostGIS and checks what the statement computes:
containment in the parent field, and overlap with a saved management zone.

Runs in the Integration Tests job with the restricted application DSN
(``DRAWING_TOPOLOGY_CERTIFICATION_REQUIRED=1``); any dependency, schema, permission or
connection failure in that step fails the test.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration


def _square(lon: float, lat: float, size: float) -> dict:
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [lon, lat],
                [lon + size, lat],
                [lon + size, lat + size],
                [lon, lat + size],
                [lon, lat],
            ]
        ],
    }


class _OneConnectionPool:
    """Lends the one real connection to every request, so one outer rollback undoes them."""

    def __init__(self, conn):
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


def test_drawing_topology_runs_on_postgis_with_rls(monkeypatch):
    if os.getenv("DRAWING_TOPOLOGY_CERTIFICATION_REQUIRED") != "1":
        pytest.skip("requires the restricted-role drawing topology certification step")
    asyncio.run(_exercise_http(monkeypatch, os.environ["TEST_DATABASE_URL"]))


async def _exercise_http(monkeypatch, dsn):
    import asyncpg
    import httpx
    from api import main
    from core.canonical_schemas import UserRole, UserSchema

    conn = await asyncpg.connect(dsn, timeout=5)
    try:
        assert await conn.fetchval(
            "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
        ), "drawing topology requires a restricted application role"
        assert await conn.fetchval("SELECT row_security_active('drawing_features')")
        assert await conn.fetchval("SELECT postgis_lib_version() IS NOT NULL")

        monkeypatch.setattr(main, "_DB_POOL", _OneConnectionPool(conn))
        user = UserSchema(
            user_id=uuid4().hex, tenant_id=str(uuid4()), role=UserRole.OWNER, name_ar="مالك"
        )
        other = UserSchema(
            user_id=uuid4().hex, tenant_id=str(uuid4()), role=UserRole.OWNER, name_ar="مالك آخر"
        )
        caller = {"user": user}
        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: caller["user"]
        )
        field_id = f"draw-{uuid4().hex}"
        second_field_id = f"draw-{uuid4().hex}"
        other_field_id = f"draw-{uuid4().hex}"
        zone_id = f"draw_{uuid4().hex[:16]}"
        other_zone_id = f"draw_{uuid4().hex[:16]}"

        def zone(geometry: dict, feature_id: str | None = None, parent: str | None = None) -> dict:
            body = {
                "kind": "management-zone",
                "geometry": geometry,
                "properties": {
                    "fieldId": parent or field_id,
                    "workflow": "create-management-zone",
                },
            }
            if feature_id:
                body["id"] = feature_id
            return body

        # One outer rollback removes every row the requests write.
        outer = conn.transaction()
        await outer.start()
        try:
            for owner, fid, square in (
                (user, field_id, _square(44.0, 15.0, 0.01)),
                (user, second_field_id, _square(44.02, 15.02, 0.01)),
                (other, other_field_id, _square(44.0, 15.0, 0.01)),
            ):
                async with main.tenant_connection(owner) as scoped:
                    await scoped.execute(
                        "INSERT INTO fields (field_id, name, tenant_id, geometry)"
                        " VALUES ($1, $1, $2::uuid, $3::jsonb)",
                        fid,
                        str(owner.tenant_id),
                        json.dumps(square),
                    )

            async def stored(owner, feature_id: str):
                async with main.tenant_connection(owner) as scoped:
                    return await scoped.fetchrow(
                        "SELECT field_id, geometry, version FROM drawing_features"
                        " WHERE feature_id = $1",
                        feature_id,
                    )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://platform"
            ) as client:
                inside = _square(44.001, 15.001, 0.004)
                response = await client.post(
                    "/api/v1/drawing-features/validate", json={"feature": zone(inside)}
                )
                assert response.status_code == 200, response.text
                checked = response.json()
                assert checked["valid"] is True, checked
                assert checked["withinField"] is True
                assert checked["overlapCount"] == 0
                assert checked["areaHa"] > 0

                response = await client.post("/api/v1/drawing-features", json=zone(inside, zone_id))
                assert response.status_code == 201, response.text
                assert response.json()["id"] == zone_id

                # A second zone over half of the saved one: the overlap CTE must find it.
                overlapping = _square(44.003, 15.001, 0.004)
                response = await client.post(
                    "/api/v1/drawing-features/validate", json={"feature": zone(overlapping)}
                )
                assert response.status_code == 200, response.text
                checked = response.json()
                assert checked["valid"] is False, checked
                assert checked["overlapCount"] == 1
                assert checked["overlapAreaHa"] > 0
                assert "postgis-zone-overlap" in {issue["code"] for issue in checked["issues"]}

                # Outside the parent field: refused by the containment part of the statement.
                outside = _square(44.02, 15.02, 0.002)
                response = await client.post("/api/v1/drawing-features", json=zone(outside))
                assert response.status_code == 422, response.text
                codes = {
                    issue["code"] for issue in response.json()["detail"]["validation"]["issues"]
                }
                assert "postgis-outside-parent-field" in codes

                # PATCH re-validates the new geometry, excluding the feature itself.
                moved = _square(44.002, 15.002, 0.004)
                response = await client.patch(
                    f"/api/v1/drawing-features/{zone_id}", json={"geometry": moved}
                )
                assert response.status_code == 200, response.text
                assert response.json()["geometry"]["coordinates"] == moved["coordinates"]

                # A re-POST of the same id under another field of the tenant is refused: the
                # row would keep field A while its geometry moved into field A2's area.
                before = await stored(user, zone_id)
                in_second = _square(44.022, 15.022, 0.004)
                response = await client.post(
                    "/api/v1/drawing-features", json=zone(in_second, zone_id, second_field_id)
                )
                assert response.status_code == 409, response.text
                field_conflict = response.json()
                assert await stored(user, zone_id) == before

                # A re-POST under the same field still updates the stored row.
                again = _square(44.001, 15.003, 0.003)
                response = await client.post("/api/v1/drawing-features", json=zone(again, zone_id))
                assert response.status_code == 201, response.text
                assert response.json()["geometry"]["coordinates"] == again["coordinates"]
                after = await stored(user, zone_id)
                assert after["field_id"] == field_id
                assert after["version"] == before["version"] + 1

                # Another tenant's id: the same 409, nothing about who holds it, row unchanged.
                caller["user"] = other
                response = await client.post(
                    "/api/v1/drawing-features",
                    json=zone(_square(44.005, 15.005, 0.002), other_zone_id, other_field_id),
                )
                assert response.status_code == 201, response.text
                caller["user"] = user
                held = await stored(other, other_zone_id)
                clear = _square(44.006, 15.006, 0.002)  # inside field A, clear of its zone
                response = await client.post(
                    "/api/v1/drawing-features", json=zone(clear, other_zone_id)
                )
                assert response.status_code == 409, response.text
                assert response.json() == field_conflict
                assert await stored(other, other_zone_id) == held
                assert await stored(user, other_zone_id) is None
        finally:
            await outer.rollback()
    finally:
        await conn.close()


def test_the_sowing_depth_map_reads_the_seasons_own_drawings_and_stays_advisory(monkeypatch):
    """The same route that draws management zones, in its read-only mode (SD-R2)."""
    if os.getenv("DRAWING_TOPOLOGY_CERTIFICATION_REQUIRED") != "1":
        pytest.skip("requires the restricted-role drawing topology certification step")
    asyncio.run(_exercise_sowing_depth(monkeypatch, os.environ["TEST_DATABASE_URL"]))


async def _exercise_sowing_depth(monkeypatch, dsn):
    import asyncpg
    import httpx
    from api import main
    from core.canonical_schemas import UserRole, UserSchema

    conn = await asyncpg.connect(dsn, timeout=5)
    outer = conn.transaction()
    await outer.start()  # one rollback removes every row
    try:
        monkeypatch.setattr(main, "_DB_POOL", _OneConnectionPool(conn))
        owner, other = (
            UserSchema(user_id=uuid4().hex, tenant_id=str(uuid4()), role=UserRole.OWNER, name_ar=n)
            for n in ("مالك", "مالك آخر")
        )
        caller = {"user": owner}
        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: caller["user"]
        )
        tag = uuid4().hex[:12]
        field, season, closed = f"sow-{tag}", f"s-{tag}", f"old-{tag}"
        async with main.tenant_connection(owner) as scoped:
            await scoped.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry, crop)"
                " VALUES ($1, $1, $2::uuid, $3::jsonb, 'wheat')",
                field,
                str(owner.tenant_id),
                json.dumps(_square(44.0, 15.0, 0.01)),
            )
            for sid, status in ((season, "active"), (closed, "closed")):
                await scoped.execute(
                    "INSERT INTO seasons (season_id, tenant_id, field_id, crops, status)"
                    " VALUES ($1, $2::uuid, $3, '[\"wheat\"]'::jsonb, $4)",
                    sid,
                    str(owner.tenant_id),
                    field,
                    status,
                )
            whole, half = _square(44.0, 15.0, 0.01), _square(43.995, 15.0, 0.01)
            for name, sid, kind, shape, draft, deleted in (
                ("zone", season, "management-zone", half, False, False),
                ("hole", season, "exclusion-zone", _square(44.001, 15.001, 0.002), False, False),
                ("draft", season, "management-zone", whole, True, False),
                ("deleted", season, "management-zone", whole, False, True),
                ("old", closed, "management-zone", whole, False, False),
                ("loose", None, "management-zone", whole, False, False),
                ("shut", closed, "exclusion-zone", whole, False, False),
                ("rate", None, "prescription-zone", whole, False, False),
                ("pivot", None, "pivot", whole, False, False),
            ):
                await scoped.execute(
                    "INSERT INTO drawing_features (feature_id, tenant_id, field_id, season_id, kind,"
                    " geometry, draft, version, deleted_at) VALUES ($1, $2::uuid, $3, $4, $5,"
                    " $6::jsonb, $7, 1, CASE WHEN $8 THEN now() END)",
                    f"{name}-{tag}",
                    str(owner.tenant_id),
                    field,
                    sid,
                    kind,
                    json.dumps(shape),
                    draft,
                    deleted,
                )

        seen = {
            "zone_id": f"zone-{tag}",
            "zone_version": 1,
            "moisture_from_mm": 22,
            "moisture_to_mm": 35,
            "seedbed_risk": "clear",
        }
        body = {
            "mode": "sowing-depth-advisory",
            "field_id": field,
            "season_id": season,
            "assessments": [seen],
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://platform"
        ) as client:

            async def ask(**changes):
                return await client.post(
                    "/api/v1/gis/cloud-native/phase6/management-zones/generate",
                    json={**body, **changes},
                )

            answer = await ask()
            assert answer.status_code == 200, answer.text
            told = answer.json()
            assert told["operational_eligible"] is False
            parts = {x["properties"]["kind"]: x["properties"] for x in told["features"]}
            assert set(parts) == {"management-zone", "exclusion-zone", "unassigned"}, told
            assert len(told["features"]) == 3, "a draft, a deleted or an older drawing was read"
            for part in parts.values():
                assert part["recommended_depth_mm"] is None, part
                assert part["operational_eligible"] is False, part
            assert told["zones_outside_season"] == 4  # each of them also stops a new zone
            assert parts["management-zone"]["candidate_range_mm"] == {"min": 22, "max": 35}

            ended = await ask(season_id=closed, assessments=[])
            assert (ended.status_code, ended.json()["status"]) == (200, "hold"), ended.text
            for refused in (
                {"assessments": [seen, seen]},
                {"assessments": [{**seen, "zone_version": 2}]},
                {"assessments": [{**seen, "moisture_from_mm": 40}]},
                {"assessments": [{**seen, "zone_id": f"draft-{tag}"}]},
                {"samples": []},
            ):
                bad = await ask(**refused)
                assert bad.status_code == 422, (refused, bad.text)
            assert (await ask(season_id="none")).status_code == 404
            caller["user"] = other
            assert (await ask()).status_code == 404
    finally:
        await outer.rollback()
        await conn.close()
