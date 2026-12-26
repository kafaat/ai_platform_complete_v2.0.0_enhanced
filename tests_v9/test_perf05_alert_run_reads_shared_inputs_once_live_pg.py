"""PERF-05 — an all-fields alert run reads the tenant policy and the NDVI means once.

Each field used to re-read the same tenant-wide policy row and its own NDVI row. The run now
reads both in one statement each. The reads carry no tenant predicate of their own, so this
runs them as the restricted application role against the real schema: row security alone
must keep another tenant's rows out.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

ADMIN = (os.getenv("TEST_DATABASE_ADMIN_URL") or "").strip()
APP = (os.getenv("TEST_DATABASE_URL") or "").strip()


@pytest.mark.unit
def test_the_run_passes_its_shared_context_to_every_field_and_the_single_field_path_does_not():
    from api import platform_runtime
    from api.routers import automation, fields

    run = inspect.getsource(automation.automation_run_alerts_endpoint)
    assert "run_context = await alert_run_context(conn)" in run
    assert "_evaluate_field_alerts_persist(user, fid, run_context)" in run
    assert "_evaluate_field_alerts_persist(user, field_id)" in inspect.getsource(fields)
    evaluate = inspect.getsource(platform_runtime._evaluate_field_alerts_persist)
    shared, per_field = evaluate.split("else:", 1)[0], evaluate.split("else:", 1)[1]
    assert 'run_context["ndvi"].get(field_id)' in shared and "conn.fetch" not in shared[-200:]
    assert "FROM imagery_automation_fields WHERE field_id = $1" in per_field
    assert "{_CURRENT_NDVI}" in per_field and "last_ndvi_mean" not in per_field.split('"""')[0]


@pytest.mark.integration
def test_the_shared_context_holds_only_the_callers_tenant_under_row_security():
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        asyncpg = None
    if asyncpg is None or not ADMIN or not APP:
        pytest.skip("declared skip (not a pass): no live PostgreSQL admin and app DSNs")

    from api.platform_runtime import alert_run_context

    mine, other = str(uuid.uuid4()), str(uuid.uuid4())
    tag = uuid.uuid4().hex[:10]
    # (field, tenant, NDVI, days since its image); the limit is the platform's own.
    rows = [
        (f"p5_{tag}_a", mine, 0.61, 14),
        (f"p5_{tag}_b", mine, None, 0),
        (f"p5_{tag}_old", mine, 0.3, 15),
        (f"p5_{tag}_undated", mine, 0.3, None),
        (f"p5_{tag}_x", other, 0.2, 0),
    ]

    async def as_tenant(conn, tenant):
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)

    async def scenario():
        admin = await asyncpg.connect(ADMIN)
        app = await asyncpg.connect(APP)
        try:
            for field_id, tenant, ndvi, age in rows:
                async with admin.transaction():
                    await as_tenant(admin, tenant)
                    await admin.execute(
                        "INSERT INTO imagery_automation_fields (field_id, tenant_id, bbox_west,"
                        " bbox_south, bbox_east, bbox_north, last_ndvi_mean, last_ndvi_date)"
                        " VALUES ($1, $2::uuid, 44, 15, 44.1, 15.1, $3, CURRENT_DATE - $4::int)",
                        field_id,
                        tenant,
                        ndvi,
                        age,
                    )
            for tenant, value in (
                (mine, {"low_moisture_pct": 20}),
                (other, {"low_moisture_pct": 99}),
            ):
                async with admin.transaction():
                    await as_tenant(admin, tenant)
                    await admin.execute(
                        "INSERT INTO settings (setting_id, tenant_id, scope, key, value)"
                        " VALUES ($1, $2::uuid, 'platform', 'alert_thresholds', $3::jsonb)",
                        f"p5_{tag}_{tenant[:8]}",
                        tenant,
                        json.dumps(value),
                    )
            role = await app.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            assert not role["rolsuper"] and not role["rolbypassrls"]
            async with app.transaction():
                await as_tenant(app, mine)
                return await alert_run_context(app)
        finally:
            await admin.execute(
                "DELETE FROM imagery_automation_fields WHERE field_id LIKE $1", f"p5_{tag}_%"
            )
            await admin.execute("DELETE FROM settings WHERE setting_id LIKE $1", f"p5_{tag}_%")
            await admin.close()
            await app.close()

    context = asyncio.run(scenario())
    assert context["policy"] == {"low_moisture_pct": 20}
    # An NDVI of another stage of the crop, or of an unknown day, is not the current one.
    assert context["ndvi"] == {
        f"p5_{tag}_a": 0.61,
        f"p5_{tag}_b": None,
        f"p5_{tag}_old": None,
        f"p5_{tag}_undated": None,
    }
