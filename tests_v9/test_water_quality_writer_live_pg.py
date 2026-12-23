"""WAT-11 live: the authorized writer records a sample over HTTP under RLS, and the source
binding reader the salinity gate uses reads exactly what was written.

Needs PostgreSQL with all migrations (v312 included):
  TEST_DATABASE_URL        — a NOSUPERUSER/NOBYPASSRLS application role
  TEST_DATABASE_ADMIN_URL  — owner DSN, only to seed the project, the source and the binding.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
APP_URL = os.getenv("TEST_DATABASE_URL", "").strip()
ADMIN_URL = os.getenv("TEST_DATABASE_ADMIN_URL", "").strip() or APP_URL

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
CERTIFICATION_REQUIRED = os.getenv("WATER_QUALITY_WRITER_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import httpx
except ImportError:
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")


def _skip_or_fail(reason: str) -> None:
    """With the certification flag (CI), an environment that cannot run these tests fails
    instead of skipping green (lab receipt 2001-v1)."""
    if CERTIFICATION_REQUIRED:
        pytest.fail(f"water quality writer certification required: {reason}")
    pytest.skip(reason)


@pytest.fixture(autouse=True)
def _require_live_database():
    if not APP_URL:
        _skip_or_fail("TEST_DATABASE_URL not set")


def _run(case):
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as platform_main
    from core.canonical_schemas import UserRole, UserSchema

    async def body():
        admin = await asyncpg.connect(ADMIN_URL, statement_cache_size=0)
        pool = await asyncpg.create_pool(APP_URL, min_size=1, max_size=2)
        flags = await pool.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        if flags["rolsuper"] or flags["rolbypassrls"]:
            _skip_or_fail("application role bypasses RLS")
        saved = platform_main._DB_POOL
        platform_main._DB_POOL = pool
        acting = {}
        platform_main.app.dependency_overrides[platform_main.get_current_user] = lambda: acting[
            "user"
        ]
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=platform_main.app), base_url="http://platform"
        )

        def act(tenant, role="agronomist"):
            acting["user"] = UserSchema(
                user_id=str(uuid.uuid4()), tenant_id=tenant, role=UserRole(role), name_ar="u"
            )

        async def seed(tenant):
            project, source, field = uuid.uuid4(), uuid.uuid4(), f"wat11-{uuid.uuid4().hex[:8]}"
            await admin.execute(
                "INSERT INTO irrigation_projects (id, tenant_id, name) VALUES ($1,$2,'wat11')",
                project,
                tenant,
            )
            await admin.execute(
                "INSERT INTO irrigation_water_sources"
                " (id, tenant_id, project_id, source_type, name, maximum_allowed_ec_ds_m)"
                " VALUES ($1,$2,$3,'well','wat11-src',3)",
                source,
                tenant,
                project,
            )
            await admin.execute(
                "INSERT INTO field_irrigation_source_assignments"
                " (tenant_id, field_id, water_source_id, status, priority, valid_from)"
                " VALUES ($1,$2,$3,'active',1,$4)",
                tenant,
                field,
                source,
                datetime.now(UTC) - timedelta(days=30),
            )
            return str(source), field

        async def read(tenant, field):
            from api.irrigation_source_binding import resolve_active_bindings

            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                return await resolve_active_bindings(conn, field, now=datetime.now(UTC))

        try:
            await case(client, admin, act, seed, read)
        finally:
            platform_main.app.dependency_overrides.pop(platform_main.get_current_user, None)
            platform_main._DB_POOL = saved
            await client.aclose()
            await pool.close()
            await admin.close()

    asyncio.run(body())


def _post(client, source, body, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(
        f"/api/v1/irrigation/water-sources/{source}/quality-samples", json=body, headers=headers
    )


def test_a_certified_sample_with_ions_reaches_the_binding_reader():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        sampled = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        body = {
            "sampled_at": sampled,
            "quality": "certified",
            "ec_ds_m": "1.8",
            "sar": "5.0",
            "sodium_meq_l": "10",
            "calcium_meq_l": "3",
            "magnesium_meq_l": "5",
            "laboratory": "Synthetic Lab",
            "report_ref": "WQ-2026-0001",
        }
        resp = await _post(client, source, body)
        assert resp.status_code == 201, resp.text
        out = resp.json()
        assert out["decision_grade"] is True and out["water_source_id"] == source
        [binding] = await read(tenant, field)
        quality = binding["water_quality"]
        assert str(binding["water_source_id"]) == source
        assert quality is not None, binding
        stored = await admin.fetchrow(
            "SELECT tenant_id, quality, sodium_meq_l, calcium_meq_l, magnesium_meq_l, sar,"
            " ph, chloride_mg_l, evidence FROM irrigation_water_quality_samples WHERE id = $1",
            uuid.UUID(out["sample_id"]),
        )
        assert str(stored["tenant_id"]) == tenant and stored["quality"] == "certified"
        assert (stored["sodium_meq_l"], stored["calcium_meq_l"], stored["magnesium_meq_l"]) == (
            Decimal(10),
            Decimal(3),
            Decimal(5),
        )
        assert stored["ph"] is None and stored["chloride_mg_l"] is None  # unknown stays unknown
        assert '"report_ref": "WQ-2026-0001"' in stored["evidence"]

    _run(case)


def test_another_tenant_cannot_record_on_the_source_and_a_retry_records_once():
    async def case(client, admin, act, seed, read):
        tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
        source, field = await seed(tenant)
        body = {"sampled_at": datetime.now(UTC).isoformat(), "ec_ds_m": "2.2"}
        act(other)
        assert (await _post(client, source, body)).status_code == 404
        act(tenant)
        key = str(uuid.uuid4())
        first = await _post(client, source, body, key)
        again = await _post(client, source, body, key)
        assert first.status_code == 201 and again.status_code in (200, 201)
        assert again.json()["sample_id"] == first.json()["sample_id"]
        count = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1",
            uuid.UUID(source),
        )
        assert count == 1
        # A measured sample is recorded but is not decision grade: the reader keeps it out.
        [binding] = await read(tenant, field)
        assert binding["water_quality"] is None
        assert binding["non_decision_grade_sample_present"] is True

    _run(case)


def test_refusals_write_nothing():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        act(tenant)
        now = datetime.now(UTC)
        cases = [
            ({"sampled_at": now.isoformat(), "quality": "certified", "ec_ds_m": "1"}, 422),
            (
                {
                    "sampled_at": now.isoformat(),
                    "sar": "9",
                    "sodium_meq_l": "10",
                    "calcium_meq_l": "3",
                    "magnesium_meq_l": "5",
                },
                422,
            ),
            ({"sampled_at": (now + timedelta(hours=1)).isoformat(), "ec_ds_m": "1"}, 422),
            ({"sampled_at": now.isoformat()}, 422),
        ]
        for body, status in cases:
            resp = await _post(client, source, body)
            assert resp.status_code == status, (body, resp.text)
        act(tenant, role="worker")
        assert (
            await _post(client, source, {"sampled_at": now.isoformat(), "ec_ds_m": "1"})
        ).status_code == 403
        assert (
            await _post(client, str(uuid.uuid4()), {"sampled_at": now.isoformat(), "ec_ds_m": "1"})
        ).status_code in (403,)
        act(tenant)
        assert (
            await _post(client, str(uuid.uuid4()), {"sampled_at": now.isoformat(), "ec_ds_m": "1"})
        ).status_code == 404
        count = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1",
            uuid.UUID(source),
        )
        assert count == 0

    _run(case)


def test_one_key_reused_on_another_source_is_a_conflict_not_the_first_sample():
    """Review of #2001: the request digest is scoped by the source in the path."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source_a, _ = await seed(tenant)
        source_b, _ = await seed(tenant)
        act(tenant)
        body = {"sampled_at": datetime.now(UTC).isoformat(), "ec_ds_m": "1.4"}
        key = str(uuid.uuid4())
        first = await _post(client, source_a, body, key)
        again = await _post(client, source_b, body, key)
        assert first.status_code == 201
        assert again.status_code == 409, again.text
        on_b = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1",
            uuid.UUID(source_b),
        )
        assert on_b == 0

    _run(case)


def test_a_decision_grade_sample_needs_decision_approve(monkeypatch):
    """No current role holds IRRIGATION_MANAGE without DECISION_APPROVE, so the check is
    defensive today; this proves it holds if a role ever separates the two."""
    import core.authorization as authorization

    real = authorization.has_permission
    monkeypatch.setattr(
        authorization,
        "has_permission",
        lambda user, perm: (
            False if perm == authorization.Permission.DECISION_APPROVE else real(user, perm)
        ),
    )

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        act(tenant)
        body = {
            "sampled_at": datetime.now(UTC).isoformat(),
            "quality": "certified",
            "ec_ds_m": "1",
            "laboratory": "Synthetic Lab",
            "report_ref": "R-1",
        }
        resp = await _post(client, source, body)
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == {
            "error": "water_quality_decision_grade_needs_decision_approve"
        }

    _run(case)


def test_a_source_id_that_is_not_a_uuid_is_404_and_writes_nothing():
    """Lab receipt 2001-v1, W12: a malformed source id never reaches the database."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        act(tenant)
        resp = await _post(
            client, "not-a-uuid", {"sampled_at": datetime.now(UTC).isoformat(), "ec_ds_m": "1"}
        )
        assert resp.status_code == 404, resp.text

    _run(case)
