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
        monkeypatch.setitem(main.app.dependency_overrides, main.get_current_user, lambda: user)
        field_id = f"draw-{uuid4().hex}"
        zone_id = f"draw_{uuid4().hex[:16]}"

        def zone(geometry: dict, feature_id: str | None = None) -> dict:
            body = {
                "kind": "management-zone",
                "geometry": geometry,
                "properties": {"fieldId": field_id, "workflow": "create-management-zone"},
            }
            if feature_id:
                body["id"] = feature_id
            return body

        # One outer rollback removes every row the requests write.
        outer = conn.transaction()
        await outer.start()
        try:
            async with main.tenant_connection(user) as scoped:
                await scoped.execute(
                    "INSERT INTO fields (field_id, name, tenant_id, geometry)"
                    " VALUES ($1, $1, $2::uuid, $3::jsonb)",
                    field_id,
                    str(user.tenant_id),
                    json.dumps(_square(44.0, 15.0, 0.01)),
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
        finally:
            await outer.rollback()
    finally:
        await conn.close()
