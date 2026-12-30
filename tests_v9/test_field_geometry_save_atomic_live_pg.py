"""A field-geometry save is atomic with its history row — proven on a migrated PostgreSQL.

Three handlers change ``fields.geometry`` and then append a ``field_geometry_history`` row on
the same ``tenant_connection`` transaction: create, ``PATCH /api/v1/fields/{id}`` and
``POST /api/v1/fields/{id}/geometry/revert/{revision}``. The append used to sit in a bare
``try/except Exception: return None`` ("best effort") with no savepoint. When the INSERT
failed, PostgreSQL aborted the whole transaction; the swallowed error left every later
statement failing (the raster intent and the domain event swallow theirs too), and the final
COMMIT on an aborted transaction rolls back without raising. The handler then answered
success with the new geometry while nothing was stored.

These cases drive the real handlers under a NOBYPASSRLS role and make PostgreSQL itself refuse
the history INSERT, two ways: the INSERT privilege is revoked from the role, or a RESTRICTIVE
row-level-security policy scoped to that role rejects every new row. Both raise SQLSTATE 42501
(insufficient_privilege) and cannot be told apart by the driver; either one is a server-side
fault for a request whose tenant comes from the caller's own token, so the answer is 503.

Runs in the shared Integration step (``TEST_DATABASE_URL``, migrated by the manifest; the
test owner in TEST_DATABASE_ADMIN_URL creates the throwaway restricted role). That step sets
``FIELD_GEOMETRY_CERTIFICATION_REQUIRED=1``, so an unreachable or unmigrated database fails the
module instead of turning it into a green skip. Without the switch (a developer machine with no
database) every case is skipped, and the skip says why.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
_REQUIRED = os.getenv("FIELD_GEOMETRY_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import fastapi  # noqa: F401
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)


ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)


def _square(lon0: float, lat0: float, side: float = 0.01) -> dict:
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [lon0, lat0],
                [lon0 + side, lat0],
                [lon0 + side, lat0 + side],
                [lon0, lat0 + side],
                [lon0, lat0],
            ]
        ],
    }


# Two non-overlapping ~1.1 km squares near Sana'a.
ORIGINAL = _square(44.300, 15.450)
MOVED = _square(44.302, 15.452)


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.field_geometry_history')") is None:
            return "schema not migrated (field_geometry_history missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())


@pytest.fixture(autouse=True)
def _database_or_declared_skip():
    if _WHY:
        message = f"field-geometry live certification has no database: {_WHY}"
        if _REQUIRED:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"declared skip (not a pass): {message}")


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.platform_runtime as main
    from api.routers import fields

    return main, fields


def _user(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{tenant[:8]}", tenant_id=tenant, role=UserRole.MANAGER, name_ar="مدير"
    )


class Live:
    """Owner connection for setup/measurement + a pool that runs as a NOBYPASSRLS role."""

    def __init__(self):
        self.tenant_a = str(uuid.uuid4())
        self.tenant_b = str(uuid.uuid4())
        self.field_id = f"ga-{uuid.uuid4().hex[:12]}"
        self.role = f"ga_rls_{uuid.uuid4().hex[:10]}"

    async def __aenter__(self):
        self.owner = await asyncpg.connect(ADMIN_DSN)
        await self.owner.execute(
            f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
            f'GRANT EXECUTE ON FUNCTION public.weather_register_cell(text,float8,float8,text) TO "{self.role}";'
            f'GRANT sahool_r27_call_platform TO "{self.role}";'
        )
        role = self.role

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')
            assert await conn.fetchval("SELECT row_security_active('field_geometry_history')")

        self.pool = await asyncpg.create_pool(ADMIN_DSN, min_size=1, max_size=3, setup=setup)
        await self.owner.execute(
            "INSERT INTO fields (field_id, name, tenant_id, geometry) "
            "VALUES ($1, $2, $3::uuid, $4::jsonb)",
            self.field_id,
            "حقل اختبار ذرّيّة الحدود",
            self.tenant_a,
            json.dumps(ORIGINAL),
        )
        return self

    async def refuse_history_insert(self, how: str = "privilege"):
        if how == "privilege":
            await self.owner.execute(f'REVOKE INSERT ON field_geometry_history FROM "{self.role}"')
        else:  # row-level security, scoped to this throwaway role only
            await self.owner.execute(
                f'CREATE POLICY "{self.role}_deny" ON field_geometry_history '
                f'AS RESTRICTIVE FOR INSERT TO "{self.role}" WITH CHECK (false)'
            )

    async def field_state(self) -> tuple[dict, int]:
        row = await self.owner.fetchrow(
            "SELECT geometry, geometry_version FROM fields WHERE field_id = $1", self.field_id
        )
        geometry = row["geometry"]
        if isinstance(geometry, str):
            geometry = json.loads(geometry)
        return geometry, int(row["geometry_version"])

    async def history(self) -> list[dict]:
        rows = await self.owner.fetch(
            "SELECT revision, geometry FROM field_geometry_history "
            "WHERE field_id = $1 ORDER BY revision",
            self.field_id,
        )
        out = []
        for r in rows:
            g = r["geometry"]
            out.append(
                {"revision": r["revision"], "geometry": json.loads(g) if isinstance(g, str) else g}
            )
        return out

    async def __aexit__(self, *exc):
        try:
            # field_geometry_history is append-only (v139); the owner session lifts the trigger
            # for its own cleanup only.
            await self.owner.execute("SET session_replication_role = replica")
            await self.owner.execute(
                "DELETE FROM field_geometry_history WHERE field_id = $1", self.field_id
            )
            await self.owner.execute("SET session_replication_role = origin")
            await self.owner.execute("DELETE FROM fields WHERE field_id = $1", self.field_id)
        finally:
            await self.pool.close()
            await self.owner.execute(
                f'DROP POLICY IF EXISTS "{self.role}_deny" ON field_geometry_history'
            )
            await self.owner.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await self.owner.close()


def _run(coro_fn):
    async def body():
        async with Live() as live:
            await coro_fn(live)

    asyncio.run(body())


def _patch(fields, live, user, geometry: dict):
    from api.field_models import FieldUpdateRequest
    from fastapi import BackgroundTasks

    return fields.update_field(
        live.field_id,
        FieldUpdateRequest(geometry=geometry),
        BackgroundTasks(),
        user=user,
        idem=None,
    )


def _ring(geometry: dict) -> list:
    return geometry["coordinates"][0]


# ── geometry save is atomic with its history row ──────────────────────────────


def test_a_geometry_patch_stores_the_boundary_bumps_the_version_and_appends_history(monkeypatch):
    main, fields = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        await _patch(fields, live, _user(live.tenant_a), MOVED)
        geometry, version = await live.field_state()
        history = await live.history()
        assert _ring(geometry) == _ring(MOVED)
        assert version == 2
        assert history and _ring(history[-1]["geometry"]) == _ring(MOVED)

    _run(case)


@pytest.mark.parametrize("how", ["privilege", "row_level_security"])
def test_a_refused_history_insert_fails_the_patch_instead_of_dropping_it(monkeypatch, how):
    from fastapi import HTTPException

    main, fields = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        await live.refuse_history_insert(how)
        status = None
        answered = None
        try:
            answered = await _patch(fields, live, _user(live.tenant_a), MOVED)
        except HTTPException as exc:
            status = exc.status_code
        geometry, version = await live.field_state()
        stored = _ring(geometry) == _ring(MOVED)
        # A success answer must mean the boundary is stored; the pre-fix handler answered the
        # new boundary while the aborted transaction had rolled it back.
        assert answered is None, (
            f"answered success (boundary stored in DB: {stored}, version {version})"
        )
        assert status is not None and status >= 500
        # Nothing half-applied: the boundary, its version and its history move together.
        assert not stored and version == 1
        assert await live.history() == []

    _run(case)


def test_a_refused_history_insert_fails_the_revert_instead_of_dropping_it(monkeypatch):
    from fastapi import HTTPException

    main, fields = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        user = _user(live.tenant_a)
        await _patch(fields, live, user, MOVED)
        await _patch(fields, live, user, ORIGINAL)
        first = (await live.history())[0]["revision"]
        before_geometry, before_version = await live.field_state()
        await live.refuse_history_insert()
        with pytest.raises(HTTPException) as caught:
            from fastapi import BackgroundTasks

            await fields.revert_field_geometry(live.field_id, first, BackgroundTasks(), user=user)
        geometry, version = await live.field_state()
        assert caught.value.status_code >= 500
        assert _ring(geometry) == _ring(before_geometry) and version == before_version

    _run(case)


def test_geometry_patch_and_revert_reject_reversed_axes_for_a_stored_yemen_field(monkeypatch):
    from fastapi import BackgroundTasks, HTTPException

    main, fields = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        user = _user(live.tenant_a)
        await live.owner.execute(
            "UPDATE fields SET country = 'YE' WHERE field_id = $1", live.field_id
        )
        reversed_geometry = {
            "type": "Polygon",
            "coordinates": [[[lat, lon] for lon, lat in _ring(ORIGINAL)]],
        }
        legacy_revision = await fields.save_field_geometry_revision(
            live.owner,
            tenant_id=live.tenant_a,
            field_id=live.field_id,
            geometry=reversed_geometry,
            changed_by=None,
            reason="historical_test_boundary",
            source="test",
        )
        before = await live.field_state(), await live.history()

        with pytest.raises(HTTPException) as patch_error:
            await _patch(fields, live, user, reversed_geometry)
        assert patch_error.value.status_code == 422
        assert "reversed_coordinate_order" in patch_error.value.detail["issues"]

        with pytest.raises(HTTPException) as revert_error:
            await fields.revert_field_geometry(
                live.field_id, legacy_revision, BackgroundTasks(), user=user
            )
        assert revert_error.value.status_code == 409
        assert revert_error.value.detail == "stored_geometry_invalid"
        assert (await live.field_state(), await live.history()) == before

    _run(case)


# ── create and merge: the same refusal fails the whole write ─────────────────
# Review follow-up on #1447: create goes through ``_insert_field_within_tx`` directly, and merge
# inserts the merged field (with its history row) before it deletes the sources. A refused history
# INSERT must leave no new field, no history and, for merge, both sources intact.

EAST = _square(44.310, 15.450)  # shares the eastern edge of ORIGINAL
MERGED = {
    "type": "Polygon",
    "coordinates": [
        [[44.300, 15.450], [44.320, 15.450], [44.320, 15.460], [44.300, 15.460], [44.300, 15.450]]
    ],
}


async def _fields_named(live, name: str) -> int:
    return await live.owner.fetchval(
        "SELECT COUNT(*) FROM fields WHERE tenant_id = $1::uuid AND name = $2", live.tenant_a, name
    )


async def _history_rows(live, field_ids: list[str]) -> int:
    return await live.owner.fetchval(
        "SELECT COUNT(*) FROM field_geometry_history WHERE field_id = ANY($1::text[])", field_ids
    )


async def _drop_named(live, name: str) -> None:
    ids = [
        r["field_id"]
        for r in await live.owner.fetch(
            "SELECT field_id FROM fields WHERE tenant_id = $1::uuid AND name = $2",
            live.tenant_a,
            name,
        )
    ]
    if ids:
        await live.owner.execute("SET session_replication_role = replica")
        await live.owner.execute(
            "DELETE FROM field_geometry_history WHERE field_id = ANY($1::text[])", ids
        )
        await live.owner.execute("SET session_replication_role = origin")
        await live.owner.execute("DELETE FROM fields WHERE field_id = ANY($1::text[])", ids)


def test_a_refused_history_insert_fails_the_create_instead_of_dropping_it(monkeypatch):
    from api.field_models import FieldCreateRequest
    from fastapi import HTTPException

    main, fields = _platform()
    name = f"ga-create-{uuid.uuid4().hex[:8]}"

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        await live.refuse_history_insert()
        try:
            with pytest.raises(HTTPException) as caught:
                await fields._persist_field(
                    FieldCreateRequest(name=name, geometry=EAST), _user(live.tenant_a)
                )
            assert caught.value.status_code == 503
            # A different missing fixture grant must not satisfy this test.
            assert isinstance(caught.value.__cause__, asyncpg.InsufficientPrivilegeError)
            assert "field_geometry_history" in str(caught.value.__cause__)
            assert await _fields_named(live, name) == 0
        finally:
            await _drop_named(live, name)

    _run(case)


def test_a_refused_history_insert_fails_the_merge_and_keeps_both_sources(monkeypatch):
    from api.field_models import FieldMergeRequest
    from fastapi import BackgroundTasks, HTTPException

    main, fields = _platform()
    east_id = f"ga-{uuid.uuid4().hex[:12]}"
    name = f"ga-merged-{uuid.uuid4().hex[:8]}"

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        await live.owner.execute(
            "INSERT INTO fields (field_id, name, tenant_id, geometry) "
            "VALUES ($1, $2, $3::uuid, $4::jsonb)",
            east_id,
            "حقل مجاور شرقاً",
            live.tenant_a,
            json.dumps(EAST),
        )
        await live.refuse_history_insert()
        try:
            with pytest.raises(HTTPException) as caught:
                await fields.merge_fields(
                    FieldMergeRequest(
                        source_field_ids=[live.field_id, east_id], name=name, geometry=MERGED
                    ),
                    BackgroundTasks(),
                    user=_user(live.tenant_a),
                    idem=None,
                )
            assert caught.value.status_code == 503
            # A different missing fixture grant must not satisfy this test.
            assert isinstance(caught.value.__cause__, asyncpg.InsufficientPrivilegeError)
            assert "field_geometry_history" in str(caught.value.__cause__)
            sources = await live.owner.fetchval(
                "SELECT COUNT(*) FROM fields WHERE field_id = ANY($1::text[])",
                [live.field_id, east_id],
            )
            assert sources == 2, "a source field was deleted although the merge failed"
            assert await _fields_named(live, name) == 0, "the merged field was stored"
            assert await _history_rows(live, [live.field_id, east_id]) == 0
        finally:
            await _drop_named(live, name)
            await live.owner.execute("DELETE FROM fields WHERE field_id = $1", east_id)

    _run(case)


@pytest.mark.parametrize("assigned", [True, False], ids=["assigned", "unassigned"])
def test_split_children_keep_the_source_farm_under_scope(monkeypatch, assigned):
    from api import farm_scope
    from api.field_models import FieldSplitRequest
    from api.platform_runtime import tenant_connection
    from core.canonical_schemas import UserRole
    from fastapi import BackgroundTasks

    main, fields = _platform()
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
    monkeypatch.setattr(farm_scope, "_present", False)

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        owner = replace(_user(live.tenant_a), role=UserRole.OWNER)
        delegate = replace(owner, user_id="granted-manager", role=UserRole.MANAGER)
        ungranted = replace(delegate, user_id="ungranted-manager")
        farm_id = f"ga-farm-{uuid.uuid4().hex[:10]}" if assigned else None
        names = [f"ga-child-{uuid.uuid4().hex[:10]}" for _ in range(2)]
        children = [
            {"name": name, "geometry": geometry}
            for name, geometry in zip(names, (ORIGINAL, EAST), strict=True)
        ]
        try:
            if farm_id is not None:
                await live.owner.execute(
                    "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $3)",
                    farm_id,
                    live.tenant_a,
                    "Owner split test",
                )
                await live.owner.execute(
                    "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by) "
                    "VALUES ($1::uuid, $2, $3, $4)",
                    live.tenant_a,
                    delegate.user_id,
                    farm_id,
                    owner.user_id,
                )
            await live.owner.execute(
                "UPDATE fields SET geometry = $2::jsonb, farm_id = $3 WHERE field_id = $1",
                live.field_id,
                json.dumps(MERGED),
                farm_id,
            )
            request = FieldSplitRequest(source_field_id=live.field_id, children=children)
            key = str(uuid.uuid4())
            result = await fields.split_field(request, BackgroundTasks(), user=owner, idem=key)
            replay = await fields.split_field(request, BackgroundTasks(), user=owner, idem=key)
            assert result == replay
            child_ids = [child["field_id"] for child in result]
            child_rows = await live.owner.fetch(
                "SELECT tenant_id::text, farm_id FROM fields WHERE field_id = ANY($1::text[])",
                child_ids,
            )
            assert [(row["tenant_id"], row["farm_id"]) for row in child_rows] == [
                (live.tenant_a, farm_id),
                (live.tenant_a, farm_id),
            ]
            assert (
                await live.owner.fetchval(
                    "SELECT 1 FROM fields WHERE field_id = $1",
                    live.field_id,
                )
                is None
            )
            assert await _history_rows(live, child_ids) == 2
            if assigned:
                count_children = "SELECT count(*) FROM fields WHERE field_id = ANY($1::text[])"
                async with tenant_connection(delegate) as conn:
                    assert await conn.fetchval(count_children, child_ids) == 2
                async with tenant_connection(ungranted) as conn:
                    assert await conn.fetchval(count_children, child_ids) == 0
        finally:
            for name in names:
                await _drop_named(live, name)
            if farm_id is not None:
                await live.owner.execute(
                    "DELETE FROM farm_access_grants WHERE farm_id = $1", farm_id
                )
                await live.owner.execute(
                    "UPDATE fields SET farm_id = NULL WHERE field_id = $1", live.field_id
                )
                await live.owner.execute("DELETE FROM farms WHERE farm_id = $1", farm_id)

    _run(case)
