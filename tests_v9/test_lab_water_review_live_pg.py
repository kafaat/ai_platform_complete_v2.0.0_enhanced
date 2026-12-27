"""Water lab review binds to explicit ids (live PG, v258).

These replace the connection stand-ins of the former unit tests (a tenant_connection that
yielded ``object()`` around patched store functions). The lab routes run over HTTP into the
platform app, on a migrated Postgres, through a NOBYPASSRLS role. Adapted from the delivery's
PG proof (v258).

The same set again replays; a different set without ``supersedes_result_id`` is 409; approval
needs the ids the reviewer was shown (absent or stale: 409; the author: 403); approval seals
exactly the named set; a correction is a revision linked by supersedes.

(The delivery's plan-origin half, resolved from stored soil-sampling plan copies, is held back
with the chain's task routes: owner decision 2026-11-13, the plan copies belong to soil-service.)
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

asyncpg = pytest.importorskip("asyncpg")
httpx = pytest.importorskip("httpx")
pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
_TABLES = ("lab_samples", "water_lab_result_sets", "fields")
WATER = {"na": 4, "ca": 3, "mg": 3, "hco3": 1, "co3": 0, "ec_dsm": 0.5, "ph": 7.4}


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in _TABLES:
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import api.main as main

    return main


async def _scenario(monkeypatch) -> dict:
    main = _platform()
    from core.canonical_schemas import UserRole, UserSchema

    tenant = str(uuid.uuid4())
    field = f"lw-field-{uuid.uuid4().hex[:8]}"
    owner = await asyncpg.connect(DSN)
    role = None
    if await owner.fetchval(
        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ):
        role = f"lw_rls_{uuid.uuid4().hex[:10]}"
        await owner.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}";'
        )

    async def setup(conn):
        if role:
            await conn.execute(f'SET ROLE "{role}"')

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4, setup=setup)
    monkeypatch.setattr(main, "_DB_POOL", pool)
    await owner.execute(
        "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)", field, tenant
    )
    acting = {"user": None}
    main.app.dependency_overrides[main.get_current_user] = lambda: acting["user"]
    out: dict = {}

    async def rows(sample_id):
        return await owner.fetchval(
            "SELECT count(*) FROM water_lab_result_sets WHERE sample_id=$1", sample_id
        )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
            timeout=60,
        ) as client:

            async def post(path, body, actor="lab-tech"):
                acting["user"] = UserSchema(
                    user_id=actor, tenant_id=tenant, role=UserRole.MANAGER, name_ar="مختبر"
                )
                return await client.post(f"/api/v1/lab/{path}", json=body)

            # ── water results and review ────────────────────────────────────────
            created = await post(
                "samples",
                {
                    "field_id": field,
                    "kind": "water",
                    "latitude": 15.3,
                    "longitude": 44.2,
                    "source": "well",
                },
            )
            assert created.status_code == 200, created.text
            sid = created.json()["sample_id"]
            first = await post("water-results", {"sample_id": sid, **WATER})
            assert first.status_code == 200, first.text
            rid = first.json()["result_id"]
            again = await post("water-results", {"sample_id": sid, **WATER})
            out["replay"] = again.status_code, again.json().get("result_id") == rid
            other = await post("water-results", {"sample_id": sid, **WATER, "na": 5})
            out["other_body"] = other.status_code, await rows(sid)
            transition = f"samples/{sid}/transition"
            out["approve_without_ids"] = (
                await post(transition, {"target_status": "approved"}, actor="reviewer")
            ).status_code
            out["approve_stale_ids"] = (
                await post(
                    transition,
                    {"target_status": "approved", "reviewed_result_ids": [str(uuid.uuid4())]},
                    actor="reviewer",
                )
            ).status_code
            out["approve_by_author"] = (
                await post(transition, {"target_status": "approved", "reviewed_result_ids": [rid]})
            ).status_code
            approved = await post(
                transition,
                {"target_status": "approved", "reviewed_result_ids": [rid]},
                actor="reviewer",
            )
            out["approve_named"] = approved.status_code
            sealed = await owner.fetchrow(
                "SELECT quality_status, approved_by FROM water_lab_result_sets"
                " WHERE result_set_id=$1::uuid",
                rid,
            )
            out["sealed"] = sealed["quality_status"], sealed["approved_by"]
            corrected = await post(
                "water-results",
                {
                    "sample_id": sid,
                    **WATER,
                    "na": 5,
                    "supersedes_result_id": rid,
                    "correction_reason": "dilution error",
                },
            )
            out["correction"] = (
                corrected.status_code,
                corrected.json().get("supersedes_result_id") == rid,
                await rows(sid),
            )

            # ── the newest analysis, and a mistyped year ────────────────────────
            from api import lab_store

            async def newest():
                found = await lab_store.latest_water_analysis(
                    owner, tenant_id=tenant, field_id=field
                )
                return found is not None

            future = {"sample_id": sid, **WATER, "sampled_at": "2099-01-01T00:00:00+00:00"}
            refused = await post("water-results", {**future, "supersedes_result_id": rid})
            out["future_year"] = refused.status_code, "future" in refused.text
            await post(
                transition,
                {
                    "target_status": "approved",
                    "reviewed_result_ids": [corrected.json()["result_id"]],
                },
                actor="reviewer",
            )
            # Tomorrow's date is a farm east of Greenwich just after its midnight.
            out["newest"] = []
            for ahead in ("20 hours", "70 years"):
                await owner.execute(
                    "UPDATE water_lab_result_sets SET observed_at = now() + $2::text::interval"
                    " WHERE result_set_id = $1::uuid",
                    corrected.json()["result_id"],
                    ahead,
                )
                out["newest"].append(await newest())
    finally:
        main.app.dependency_overrides.pop(main.get_current_user, None)
        await pool.close()
        try:
            if await owner.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
                async with owner.transaction():
                    await owner.execute("SET LOCAL session_replication_role = replica")
                    for table in (
                        "lab_sample_custody_events",
                        "water_lab_result_sets",
                        "lab_samples",
                        "fields",
                    ):
                        await owner.execute(
                            f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant
                        )
        finally:
            if role:
                await owner.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
            await owner.close()
    return out


@pytest.fixture(scope="module")
def scenario():
    mp = pytest.MonkeyPatch()
    try:
        yield asyncio.run(_scenario(mp))
    finally:
        mp.undo()


def test_the_same_set_replays_and_another_set_needs_supersedes(scenario):
    assert scenario["replay"] == (200, True)
    assert scenario["other_body"] == (409, 1)


def test_water_approval_without_the_shown_ids_is_refused(scenario):
    assert scenario["approve_without_ids"] == 409
    assert scenario["approve_stale_ids"] == 409
    assert scenario["approve_by_author"] == 403


def test_water_approval_seals_exactly_the_named_set(scenario):
    assert scenario["approve_named"] == 200
    assert scenario["sealed"] == ("approved", "reviewer")


def test_a_correction_is_a_linked_revision(scenario):
    assert scenario["correction"] == (200, True, 2)


def test_a_mistyped_year_is_refused_and_a_stored_one_is_not_the_newest(scenario):
    assert scenario["future_year"] == (422, True)
    assert scenario["newest"] == [True, False]
