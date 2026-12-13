"""Who reads and writes a scouting-draft receipt, on migrated PostgreSQL (v305).

The unit suite models the receipt policy in a mock. Here the migrated policy itself
decides, through a NOSUPERUSER NOBYPASSRLS login role:

- the reviewer appends the receipt; the reviewer and the requester each read it;
- another user of the tenant, the same requester id in another tenant, and a
  connection with no user read nothing;
- the requester cannot append a receipt it did not review;
- nobody updates or deletes a receipt, including the requester who can now see it (the
  append-only trigger refuses a role that holds the privilege, the privilege refuses one
  that does not);
- the field owner's request path (``_stored_draft``) answers the requester from that
  receipt, refuses another request body, and refuses a requester whose farm grant ended.

Rows that auth and the platform would write (users, farm, field, farm grant) are seeded
by the schema owner and removed afterwards.

Run: ``TEST_DATABASE_ADMIN_URL=... TEST_DATABASE_URL=... pytest -m integration``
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

asyncpg = pytest.importorskip("asyncpg")
pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
FIELD_MGMT = ROOT / "services" / "field-management-service"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
_TABLE = "scouting_task_drafts"
_INSERT = f"""
    INSERT INTO {_TABLE} (
        tenant_id, approval_id, field_id, season_id, anomaly_ref, anomaly_version,
        snapshot_digest, geometry_version, requested_by, reviewed_by, input_hash,
        grant_digest, decided_at, resumed_at
    ) VALUES ($1::uuid,$2,$3,'season-a',$4,1,$5,1,$6,$7,$5,$5,$8,$8)
    RETURNING draft_id
"""
_ANOMALY = "urn:sahool:anomaly:receipt-rls"


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in (_TABLE, "users", "farms", "fields", "farm_access_grants"):
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
        if not await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            return "TEST_DATABASE_ADMIN_URL must name the schema owner (it seeds and removes rows)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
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
        forced = await self.admin.fetchrow(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = $1::regclass",
            f"public.{_TABLE}",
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
                await self.admin.execute(
                    f"DELETE FROM {_TABLE} WHERE tenant_id = $1::uuid", self.tenant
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

    async def sees(self, conn, approval_id: str) -> int:
        return await conn.fetchval(
            f"SELECT count(*) FROM {_TABLE} WHERE approval_id = $1", approval_id
        )


async def _refused(conn, sqlstate: str, statement: str, *args) -> None:
    """The statement fails with this SQLSTATE; the savepoint keeps the transaction usable."""
    with pytest.raises(asyncpg.PostgresError) as caught:
        async with conn.transaction():
            await conn.execute(statement, *args)
    assert caught.value.sqlstate == sqlstate, caught.value


async def test_the_reviewer_and_the_requester_read_a_receipt_and_nobody_else():
    async with Receipts() as live:
        approval_id = f"apr_{uuid.uuid4().hex}"
        transaction = live.app.transaction()
        await transaction.start()
        try:
            await live.acting(live.app, "reviewer")
            draft_id = await live.app.fetchval(
                _INSERT, *live.row(approval_id, requested_by="requester", reviewed_by="reviewer")
            )
            assert draft_id is not None
            # The row exists, so a zero below measures the policy and not an empty table.
            assert await live.sees(live.app, approval_id) == 1

            await live.acting(live.app, "requester")
            assert await live.sees(live.app, approval_id) == 1
            await live.acting(live.app, "bystander")
            assert await live.sees(live.app, approval_id) == 0
            await live.acting(live.app, "requester", tenant=live.other_tenant)
            assert await live.sees(live.app, approval_id) == 0
            await live.acting(live.app, None)
            assert await live.sees(live.app, approval_id) == 0

            # Reading its own request's receipt does not let the requester write one.
            await live.acting(live.app, "requester")
            await _refused(
                live.app,
                "42501",
                _INSERT,
                *live.row(
                    f"apr_{uuid.uuid4().hex}", requested_by="requester", reviewed_by="reviewer"
                ),
            )
            # A runtime role bootstrapped by apply_in_compose.sh has UPDATE and DELETE revoked,
            # so the privilege refuses (42501). A role that holds them reaches the append-only
            # trigger (55000). Which layer answered is read from the role, not assumed.
            for user in ("requester", "reviewer"):
                await live.acting(live.app, user)
                for privilege, statement in (
                    (
                        "UPDATE",
                        f"UPDATE {_TABLE} SET season_id = 'season-b' WHERE approval_id = $1",
                    ),
                    ("DELETE", f"DELETE FROM {_TABLE} WHERE approval_id = $1"),
                ):
                    held = await live.app.fetchval(
                        "SELECT has_table_privilege(current_user, $1, $2)", _TABLE, privilege
                    )
                    await _refused(live.app, "55000" if held else "42501", statement, approval_id)
            await live.acting(live.app, "reviewer")
            assert (
                await live.app.fetchval(
                    f"SELECT season_id FROM {_TABLE} WHERE approval_id = $1", approval_id
                )
                == "season-a"
            )
        finally:
            await transaction.rollback()
        assert (
            await live.admin.fetchval(
                f"SELECT count(*) FROM {_TABLE} WHERE tenant_id = $1::uuid", live.tenant
            )
            == 0
        )


async def test_the_request_path_answers_the_requester_from_the_stored_receipt(monkeypatch):
    monkeypatch.syspath_prepend(str(FIELD_MGMT))
    for name in ("fm_scouting_drafts", "fm_gateway"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import fm_scouting_drafts as owner
    from fastapi import HTTPException
    from fm_gateway import Caller

    async with Receipts() as live:
        monkeypatch.setenv("DATABASE_URL", live.app_dsn)
        requester = Caller(live.tenant, live.users["requester"], "agronomist")
        reviewer = Caller(live.tenant, live.users["reviewer"], "agronomist")
        key = uuid.uuid4().hex
        approval_id = owner._approval_id(requester, key)
        body = owner.ScoutingDraftRequest(
            field_id=live.field, anomaly_ref=_ANOMALY, anomaly_version=1
        )

        assert await owner._stored_draft(requester, approval_id, body) is None

        async with owner._draft_connection(reviewer) as conn:
            await conn.fetchval(
                _INSERT, *live.row(approval_id, requested_by="requester", reviewed_by="reviewer")
            )

        assert await owner._stored_draft(requester, approval_id, body) == {
            "approval_id": approval_id,
            "status": "resumed",
            "replayed": True,
        }
        # The same key under another user is another approval id, and no receipt is found.
        other_id = owner._approval_id(reviewer, key)
        assert other_id != approval_id
        assert await owner._stored_draft(reviewer, other_id, body) is None
        # The reviewer can read the receipt, but it is not the reviewer's request.
        with pytest.raises(HTTPException) as not_theirs:
            await owner._stored_draft(reviewer, approval_id, body)
        assert not_theirs.value.status_code == 409

        changed = body.model_copy(update={"anomaly_version": 2})
        with pytest.raises(HTTPException) as other_body:
            await owner._stored_draft(requester, approval_id, changed)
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
            await owner._stored_draft(requester, approval_id, body)
        assert (no_grant.value.status_code, no_grant.value.detail) == (
            403,
            "verification_farm_grant_required",
        )
        assert (
            await live.admin.fetchval(
                f"SELECT count(*) FROM {_TABLE} WHERE tenant_id = $1::uuid", live.tenant
            )
            == 1
        )
