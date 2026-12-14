"""Check canonical and requester scouting-draft receipts against migrated PostgreSQL.

The field owner writes both rows in one reviewer transaction. The canonical v305 receipt
is visible to the reviewer and the minimal v306 replay record is visible to the requester.
The restricted role also measures tenant separation, append-only enforcement, and the
field owner's stored-draft replay while checking the requester's current farm grant.

Run with ``FIELD_TASK_CERTIFICATION_REQUIRED=1 TEST_DATABASE_ADMIN_URL=... TEST_DATABASE_URL=...``.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

_CERTIFICATION_REQUIRED = os.getenv("FIELD_TASK_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
    from fastapi import HTTPException
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    HTTPException = pytest.importorskip("fastapi").HTTPException

ROOT = Path(__file__).resolve().parents[1]
FIELD_MGMT = ROOT / "services" / "field-management-service"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
_TABLE = "scouting_task_drafts"
_PROJECTION = "scouting_draft_replay_receipts"
_INSERT = f"""
    INSERT INTO {_TABLE} (
        tenant_id, approval_id, field_id, season_id, anomaly_ref, anomaly_version,
        snapshot_digest, geometry_version, requested_by, reviewed_by, input_hash,
        grant_digest, decided_at, resumed_at
    ) VALUES ($1::uuid,$2,$3,'season-a',$4,1,$5,1,$6,$7,$5,$5,$8,$8)
    RETURNING draft_id
"""
# A refused write must be judged by the INSERT policy alone. With RETURNING, PostgreSQL
# also checks the row against the SELECT policies, and the reviewer-only read policy
# refuses it even when `scouting_draft_actor_append` is missing, so the case below
# would keep passing without the policy it is meant to witness.
_INSERT_WITHOUT_RETURNING = _INSERT.replace("RETURNING draft_id", "")
assert "RETURNING" not in _INSERT_WITHOUT_RETURNING
_ANOMALY = "urn:sahool:anomaly:receipt-rls"


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in (_TABLE, _PROJECTION, "users", "farms", "fields", "farm_access_grants"):
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
        if not await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            return "TEST_DATABASE_ADMIN_URL must name the schema owner (it seeds and removes rows)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"FIELD_TASK_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _with_credentials(dsn: str, user: str, password: str) -> str:
    parts = urlsplit(dsn)
    netloc = f"{user}:{password}@{parts.hostname or '127.0.0.1'}" + (
        f":{parts.port}" if parts.port else ""
    )
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


class Receipts:
    """One tenant with a requester, a reviewer and a bystander, behind a restricted role."""

    def __init__(self):
        self.tenant, self.other_tenant = str(uuid.uuid4()), str(uuid.uuid4())
        self.tag = uuid.uuid4().hex[:10]
        self.farm, self.field = f"rcpt-farm-{self.tag}", f"rcpt-f-{self.tag}"
        self.role = None
        self.app_dsn = DSN
        self.users: dict[str, str] = {}

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        probe = await asyncpg.connect(DSN)
        try:
            bypass = await probe.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
        finally:
            await probe.close()
        if bypass:
            self.role, password = f"rcpt_{self.tag}", uuid.uuid4().hex
            await self.admin.execute(
                f"CREATE ROLE \"{self.role}\" LOGIN PASSWORD '{password}' "
                "NOSUPERUSER NOBYPASSRLS NOINHERIT;"
                f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
                f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{self.role}";'
            )
            self.app_dsn = _with_credentials(ADMIN_DSN, self.role, password)
        self.app = await asyncpg.connect(self.app_dsn)
        flags = await self.app.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        # The instrument is measured first: a role that bypasses RLS measures nothing.
        assert (flags["rolsuper"], flags["rolbypassrls"]) == (False, False)
        for table in (_TABLE, _PROJECTION):
            forced = await self.admin.fetchrow(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = $1::regclass",
                f"public.{table}",
            )
            assert (forced["relrowsecurity"], forced["relforcerowsecurity"]) == (True, True)
        for name, role in (("requester", "agronomist"), ("reviewer", "agronomist")):
            self.users[name] = str(
                await self.admin.fetchval(
                    "INSERT INTO users (email, password_hash, full_name, role, tenant_id, active)"
                    " VALUES ($1, 'x', $2, $3, $4::uuid, true) RETURNING id",
                    f"{name}.{self.tag}@example.org",
                    name,
                    role,
                    self.tenant,
                )
            )
        self.users["bystander"] = f"bystander-{self.tag}"
        await self.admin.execute(
            "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
            self.farm,
            self.tenant,
        )
        await self.admin.execute(
            "INSERT INTO fields (field_id, name, farm_id, tenant_id) VALUES ($1, $1, $2, $3::uuid)",
            self.field,
            self.farm,
            self.tenant,
        )
        for name in ("requester", "reviewer"):
            await self.admin.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by) "
                "VALUES ($1::uuid, $2, $3, 'fixture-owner')",
                self.tenant,
                self.users[name],
                self.farm,
            )
        return self

    async def __aexit__(self, *_exc):
        await self.app.close()
        try:
            async with self.admin.transaction():
                # Receipts are append-only by trigger; only the schema owner removes fixtures.
                await self.admin.execute("SET LOCAL session_replication_role = replica")
                for table in (_PROJECTION, _TABLE):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = $1::uuid", self.tenant
                    )
            await self.admin.execute(
                "DELETE FROM farm_access_grants WHERE tenant_id = $1::uuid", self.tenant
            )
            await self.admin.execute("DELETE FROM fields WHERE field_id = $1", self.field)
            await self.admin.execute("DELETE FROM farms WHERE farm_id = $1", self.farm)
            await self.admin.execute("DELETE FROM users WHERE tenant_id = $1::uuid", self.tenant)
            if self.role:
                await self.admin.execute(
                    f'DROP OWNED BY "{self.role}"; DROP ROLE IF EXISTS "{self.role}"'
                )
        finally:
            await self.admin.close()

    async def acting(self, conn, user: str | None, *, tenant: str | None = None):
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true), "
            "set_config('app.current_user_id', $2, true), "
            "set_config('app.current_role', 'agronomist', true)",
            tenant or self.tenant,
            self.users[user] if user else "",
        )

    def row(self, approval_id: str, *, requested_by: str, reviewed_by: str):
        return (
            self.tenant,
            approval_id,
            self.field,
            _ANOMALY,
            "a" * 64,
            self.users[requested_by],
            self.users[reviewed_by],
            datetime.now(UTC),
        )

    async def visible_rows(self, approval_id: str) -> tuple[int, int]:
        canonical = await self.app.fetchval(
            f"SELECT count(*) FROM {_TABLE} WHERE approval_id = $1", approval_id
        )
        requester = await self.app.fetchval(
            f"SELECT count(*) FROM {_PROJECTION} WHERE approval_id = $1", approval_id
        )
        return canonical, requester


async def _refused(conn, sqlstate: str, statement: str, *args) -> None:
    """The statement fails with this SQLSTATE; the savepoint keeps the transaction usable."""
    with pytest.raises(asyncpg.PostgresError) as caught:
        async with conn.transaction():
            await conn.execute(statement, *args)
    assert caught.value.sqlstate == sqlstate, caught.value


def _load_owner(monkeypatch):
    monkeypatch.syspath_prepend(str(FIELD_MGMT))
    for name in ("fm_scouting_drafts", "fm_gateway"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import fm_scouting_drafts as owner

    return owner


async def _write_receipt(conn, owner, live, reviewer, approval_id):
    field = await owner.require_actor(conn, reviewer, live.field, owner.INSPECTION_REVIEW)
    scope = owner.DraftScope(
        tenant_id=live.tenant,
        field_id=live.field,
        season_id="season-a",
        anomaly_ref=_ANOMALY,
        anomaly_version=1,
        snapshot_digest="a" * 64,
        geometry_version=field["geometry_version"],
    )
    request = owner.DraftApprovalRequest(
        approval_id=approval_id, requested_by=live.users["requester"], scope=scope
    )
    now = datetime.now(UTC)
    grant = owner.DraftApprovalGrant(
        request=request,
        input_hash=owner.draft_digest(request),
        reviewed_by=reviewer.user_id,
        decided_at=now,
        resumed_at=now,
    )
    await owner._lock_draft_request(conn, reviewer, approval_id)
    row, replayed = await owner._persist_receipt(conn, reviewer, grant)
    assert row["input_hash"] == grant.input_hash and replayed is False
    return grant.input_hash


async def test_the_reviewer_and_requester_have_distinct_receipt_views(monkeypatch):
    owner = _load_owner(monkeypatch)
    async with Receipts() as live:
        reviewer = owner.Caller(live.tenant, live.users["reviewer"], "agronomist")
        approval_id = f"apr_{uuid.uuid4().hex}"
        transaction = live.app.transaction()
        await transaction.start()
        try:
            await live.acting(live.app, "reviewer")
            input_hash = await _write_receipt(live.app, owner, live, reviewer, approval_id)
            assert await live.visible_rows(approval_id) == (1, 0)

            await live.acting(live.app, "requester")
            assert await live.visible_rows(approval_id) == (0, 1)
            projection = await live.app.fetchrow(
                f"SELECT * FROM {_PROJECTION} WHERE approval_id = $1", approval_id
            )
            assert set(projection.keys()) == {
                "tenant_id",
                "approval_id",
                "requested_by",
                "input_hash",
                "field_id",
                "anomaly_ref",
                "anomaly_version",
            }
            assert projection["input_hash"] == input_hash
            assert (
                projection["field_id"],
                projection["anomaly_ref"],
                projection["anomaly_version"],
            ) == (live.field, _ANOMALY, 1)
            await _refused(
                live.app,
                "42501",
                _INSERT_WITHOUT_RETURNING,
                *live.row(
                    f"apr_{uuid.uuid4().hex}", requested_by="requester", reviewed_by="reviewer"
                ),
            )
            await live.acting(live.app, "bystander")
            assert await live.visible_rows(approval_id) == (0, 0)
            await live.acting(live.app, "requester", tenant=live.other_tenant)
            assert await live.visible_rows(approval_id) == (0, 0)
            await live.acting(live.app, None)
            assert await live.visible_rows(approval_id) == (0, 0)

            await live.acting(live.app, "reviewer")
            await _refused(
                live.app,
                "42501",
                f"INSERT INTO {_PROJECTION} (tenant_id, approval_id, requested_by, input_hash, "
                "field_id, anomaly_ref, anomaly_version) VALUES ($1::uuid,$2,$3,$4,$5,$6,2)",
                live.tenant,
                approval_id,
                live.users["requester"],
                input_hash,
                live.field,
                _ANOMALY,
            )
            # Runtime role provisioning can refuse a write before the append-only trigger.
            for table, actor in ((_TABLE, "reviewer"), (_PROJECTION, "requester")):
                await live.acting(live.app, actor)
                for privilege, statement in (
                    (
                        "UPDATE",
                        f"UPDATE {table} SET input_hash = repeat('0',64) WHERE approval_id = $1",
                    ),
                    ("DELETE", f"DELETE FROM {table} WHERE approval_id = $1"),
                ):
                    held = await live.app.fetchval(
                        "SELECT has_table_privilege(current_user, $1, $2)", table, privilege
                    )
                    await _refused(live.app, "55000" if held else "42501", statement, approval_id)
        finally:
            await transaction.rollback()
        for table in (_TABLE, _PROJECTION):
            assert (
                await live.admin.fetchval(
                    f"SELECT count(*) FROM {table} WHERE tenant_id = $1::uuid", live.tenant
                )
                == 0
            )


async def test_the_request_path_answers_the_requester_from_the_stored_receipt(monkeypatch):
    owner = _load_owner(monkeypatch)
    async with Receipts() as live:
        monkeypatch.setenv("DATABASE_URL", live.app_dsn)
        requester = owner.Caller(live.tenant, live.users["requester"], "agronomist")
        reviewer = owner.Caller(live.tenant, live.users["reviewer"], "agronomist")
        key = uuid.uuid4().hex
        approval_id = owner._approval_id(requester, key)
        body = owner.ScoutingDraftRequest(
            field_id=live.field, anomaly_ref=_ANOMALY, anomaly_version=1
        )

        async def replay(caller, candidate, supplied=body):
            async with owner._draft_connection(caller) as conn:
                await owner._lock_draft_request(conn, caller, candidate)
                return await owner._stored_draft(conn, caller, candidate, supplied)

        assert await replay(requester, approval_id) is None
        async with owner._draft_connection(reviewer) as conn:
            await _write_receipt(conn, owner, live, reviewer, approval_id)

        assert await replay(requester, approval_id) == {
            "approval_id": approval_id,
            "status": "resumed",
            "replayed": True,
        }
        other_id = owner._approval_id(reviewer, key)
        assert other_id != approval_id
        assert await replay(reviewer, other_id) is None
        assert await replay(reviewer, approval_id) is None

        changed = body.model_copy(update={"anomaly_version": 2})
        with pytest.raises(HTTPException) as other_body:
            await replay(requester, approval_id, changed)
        assert (other_body.value.status_code, other_body.value.detail) == (
            409,
            "idempotency_key_reused_with_different_request",
        )

        await live.admin.execute(
            "UPDATE farm_access_grants SET is_active = false "
            "WHERE tenant_id = $1::uuid AND user_id = $2",
            live.tenant,
            live.users["requester"],
        )
        with pytest.raises(HTTPException) as no_grant:
            await replay(requester, approval_id)
        assert (no_grant.value.status_code, no_grant.value.detail) == (
            403,
            "verification_farm_grant_required",
        )
        for table in (_TABLE, _PROJECTION):
            assert (
                await live.admin.fetchval(
                    f"SELECT count(*) FROM {table} WHERE tenant_id = $1::uuid", live.tenant
                )
                == 1
            )
