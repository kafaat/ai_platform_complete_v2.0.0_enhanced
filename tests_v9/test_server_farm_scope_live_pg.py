"""F180-N06 (ADR-0053): a reader's farm scope comes from the server, never from its absence (live PG).

``GET /api/v1/regional/bulletin`` aggregated over every farm of the tenant for any user whose
``farm_ids_access`` was empty, and ``get_current_user`` never fills it, so an absent scope meant
every farm (FARM-SCOPE-NO-SERVER-GRANT-01). The route now hydrates the scope from
``farm_access_grants`` (``api.farm_scope.require_server_farm_scope``) whatever
``SAHOOL_FARM_SCOPE_ENFORCE`` says. Proven here through the real FastAPI app (httpx ASGI, a
platform-minted JWT), on a migrated PostgreSQL, the pool running as a NOSUPERUSER NOBYPASSRLS
role (``TEST_DATABASE_URL``):

* a worker without a grant aggregates only the tenant's farm-less fields (it was every farm);
* a worker with an active grant on farm A gets farm A (and the farm-less fields), not B, and a
  revoked grant on B does not count;
* a grant held in another tenant does not open this tenant's farm;
* the owner keeps every farm without any grant;
* the same with the operator flag on, i.e. the flag no longer decides whether a scope exists.

Seeded with ``TEST_DATABASE_ADMIN_URL`` (rows of random tenants, removed afterwards).
``SERVER_FARM_SCOPE_CERTIFICATION_REQUIRED=1`` turns a missing dependency or database into a
failure; without it every case is a declared skip that says why.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Switch read before any import (certification-switch-before-importorskip): on the certifying
# CI step a missing dependency or an unusable database fails the run, not a green skip.
_CERTIFICATION_REQUIRED = os.getenv("SERVER_FARM_SCOPE_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")

if _CERTIFICATION_REQUIRED and not (DSN and ADMIN_DSN):
    raise RuntimeError(
        "SERVER_FARM_SCOPE_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL and "
        "TEST_DATABASE_ADMIN_URL"
    )

pytestmark.append(
    pytest.mark.skipif(
        not (DSN and ADMIN_DSN),
        reason="declared skip (not a pass): needs TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL",
    )
)

PER_GROUP = 5  # the bulletin's privacy floor: a smaller group is suppressed, not counted


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api import farm_scope

    return main, farm_scope


def _user(tenant: str, role: str, sub: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(user_id=sub, tenant_id=tenant, role=UserRole(role), name_ar="مستخدم")


class Live:
    def __init__(self):
        tag = uuid.uuid4().hex[:8]
        self.tag = tag
        self.tenant, self.other = str(uuid.uuid4()), str(uuid.uuid4())
        self.farm_a, self.farm_b = f"n06-a-{tag}", f"n06-b-{tag}"
        self.farm_other = f"n06-o-{tag}"
        self.gov = {"a": f"GA-{tag}", "b": f"GB-{tag}", "none": f"GN-{tag}"}

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        app = await asyncpg.connect(DSN)
        try:
            restricted = await app.fetchval(
                "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
            )
        finally:
            await app.close()
        assert restricted, "TEST_DATABASE_URL must be a NOBYPASSRLS role, or scope is not measured"
        a = self.admin
        for farm, tenant in (
            (self.farm_a, self.tenant),
            (self.farm_b, self.tenant),
            (self.farm_other, self.other),
        ):
            await a.execute(
                "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
                farm,
                tenant,
            )
        for key, farm in (("a", self.farm_a), ("b", self.farm_b), ("none", None)):
            for i in range(PER_GROUP):
                await a.execute(
                    "INSERT INTO fields (field_id, name, tenant_id, farm_id, gov)"
                    " VALUES ($1, $1, $2::uuid, $3, $4)",
                    f"n06-{key}-{i}-{self.tag}",
                    self.tenant,
                    farm,
                    self.gov[key],
                )
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        return self

    async def grant(self, sub: str, farm: str, *, tenant: str | None = None, active=True):
        await self.admin.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, is_active, granted_by)"
            " VALUES ($1::uuid, $2, $3, $4, 'test:f180-n06')",
            tenant or self.tenant,
            sub,
            farm,
            active,
        )

    async def __aexit__(self, *exc):
        try:
            for tenant in (self.tenant, self.other):
                for table in ("farm_access_grants", "fields", "farms"):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant
                    )
        finally:
            await self.pool.close()
            await self.admin.close()


async def _bulletin(main, user) -> tuple[int, object]:
    token = main.create_token(user)
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
        r = await client.get(
            "/api/v1/regional/bulletin", headers={"Authorization": f"Bearer {token}"}
        )
    if r.status_code != 200:
        return r.status_code, r.text[:300]
    body = r.json()
    return 200, sorted(g["governorate"] for g in body["governorates"])


def _run(monkeypatch, flag: str | None, case):
    main, farm_scope = _platform()
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
    monkeypatch.setattr(farm_scope, "_present", False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    if flag is None:
        monkeypatch.delenv(farm_scope.FLAG, raising=False)
    else:
        monkeypatch.setenv(farm_scope.FLAG, flag)

    async def body():
        async with Live() as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)
            await case(main, live)

    asyncio.run(body())


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_no_server_grant_means_no_farm_not_every_farm(monkeypatch, flag):
    async def case(main, live):
        worker = _user(live.tenant, "worker", f"w-{live.tag}")
        assert await _bulletin(main, worker) == (200, [live.gov["none"]])
        manager = _user(live.tenant, "manager", f"m-{live.tag}")
        assert await _bulletin(main, manager) == (200, [live.gov["none"]])

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_a_server_grant_is_exact_and_a_revoked_or_foreign_grant_opens_nothing(monkeypatch, flag):
    async def case(main, live):
        sub = f"w-{live.tag}"
        await live.grant(sub, live.farm_a)
        await live.grant(sub, live.farm_b, active=False)
        await live.grant(sub, live.farm_other, tenant=live.other)
        worker = _user(live.tenant, "worker", sub)
        assert await _bulletin(main, worker) == (200, sorted([live.gov["a"], live.gov["none"]]))
        # The same grants do not follow a different user of the tenant.
        other = _user(live.tenant, "worker", f"x-{live.tag}")
        assert await _bulletin(main, other) == (200, [live.gov["none"]])

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("flag", [None, "on"], ids=["flag-off", "flag-on"])
def test_the_owner_keeps_every_farm_without_a_grant(monkeypatch, flag):
    async def case(main, live):
        owner = _user(live.tenant, "owner", f"o-{live.tag}")
        assert await _bulletin(main, owner) == (200, sorted(live.gov.values()))

    _run(monkeypatch, flag, case)
