"""Feasibility derives annual quantities from a STORED hourly schedule, under RLS.

The chain this certifies: a schedule the platform solved and persisted
(``hourly_irrigation_mpc_schedules``, v179, written by the real orchestrator writer)
is referenced in a lifecycle scenario by its ``schedule_digest`` only; the tenant predicate
the economics route's reader builds on (``_STORED_MPC_SCHEDULES_SQL``) returns that record for
its tenant, the derivation uses it with custody ``stored_tenant_record``, and another tenant
cannot resolve the same digest. (The route's reader itself, ``load_stored_mpc_schedules``, adds
the caller-visible field predicate and is measured by the route half below.)

Measured through a NOSUPERUSER / NOBYPASSRLS role inside one transaction with
``app.current_tenant`` set (the shape ``tenant_connection`` gives the route). Everything
is rolled back at the end; nothing is left in the database and nothing executes irrigation.

The route half drives ``POST /api/v1/economics/feasibility`` over HTTP into the platform app,
whose ``tenant_connection`` runs on a real pool of the same restricted role (no stand-in
connection): a schedule the caller's tenant stored is read and costed; a digest it has not
stored and another tenant's stored schedule both answer 422 "no stored schedule"; and with
the store unavailable (the real pool closed, or a pool aimed at a port nothing listens on) a
stored reference answers 503 while inline and manual scenarios still answer 200, because they
never open a connection. With farm scope on (``SAHOOL_FARM_SCOPE_ENFORCE``, v287), a
same-tenant schedule of a field outside the caller's farms answers 422 like an unknown digest
(the hourly route's field check), the owner still resolves it, and a negative control shows the
same request answering 200 once that check is bypassed. Those schedules are committed by the
real writer under the restricted role, so the schema owner (``TEST_DATABASE_ADMIN_URL``)
deletes this file's own random tenants afterwards, with the fields, farms and grants it seeds
for them.

Run: ``TEST_DATABASE_URL=<restricted role DSN> TEST_DATABASE_ADMIN_URL=<owner DSN> pytest -m
integration <this file>``. CI runs it as ``sahool_app_test`` with
``FEASIBILITY_STORED_SCHEDULE_CERTIFICATION_REQUIRED=1``, where a missing driver, a missing
DSN or a privileged role is a failure, not a skip.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

pytestmark = [pytest.mark.integration, pytest.mark.security]

CERTIFICATION_REQUIRED = os.getenv("FEASIBILITY_STORED_SCHEDULE_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import httpx
except ImportError:
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")
    httpx = pytest.importorskip("httpx", reason="httpx is not installed")

_DSN = os.getenv("TEST_DATABASE_URL") or ""
_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
if CERTIFICATION_REQUIRED and not (_DSN and _ADMIN_DSN):
    raise RuntimeError(
        "FEASIBILITY_STORED_SCHEDULE_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL"
        " and TEST_DATABASE_ADMIN_URL"
    )
pytestmark.append(
    pytest.mark.skipif(not _DSN, reason="needs TEST_DATABASE_URL (a restricted application role)")
)
_needs_owner = pytest.mark.skipif(
    not _ADMIN_DSN, reason="needs TEST_DATABASE_ADMIN_URL (cleans the committed route rows)"
)

_TENANT_A = "aaaaaaaa-0000-4000-8000-0000000fea5a"
_TENANT_B = "bbbbbbbb-0000-4000-8000-0000000fea5b"
_START = datetime(2026, 7, 13, 6, tzinfo=UTC)


def _solved_schedule(tenant_id: str = _TENANT_A, field_id: str = "field-feasibility") -> dict:
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    schedule = solve_hourly_energy_aware_mpc(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id="season-feasibility",
        canonical_water_state={
            "operational_eligible": True,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "depletion_mm": 70.0,
            "water_state_digest": "a" * 64,
            "weather_snapshot_digest": "b" * 64,
            "soil_profile_digest": "c" * 64,
            "season_state_digest": "d" * 64,
        },
        irrigation_capability={
            "status": "verified",
            "maximum_flow_lps": 50.0,
            "maximum_daily_depth_mm": 15.0,
            "maximum_safe_depth_mm_event": 10.0,
            "specific_energy_kwh_m3": 0.3,
            "irrigation_capability_digest": "e" * 64,
        },
        commissioning_gate={
            "status": "executable",
            "execution_allowed": True,
            "executability_digest": "f" * 64,
        },
        hourly_forecast=[
            {
                "hour": (_START + timedelta(hours=i)).isoformat(),
                "etc_mm": 0.2,
                "effective_rain_mm": 0.0,
                "maximum_available_power_kw": 100.0,
                "maximum_starting_kva": 100.0,
                "energy_cost_per_kwh": 0.2,
                "renewable_fraction": 0.5,
                "energy_window_digest": str(i % 10) * 64,
            }
            for i in range(24)
        ],
        area_ha=50.0,
    ).to_dict()
    assert schedule["scheduled_volume_m3"] > 0
    return schedule


def _scenario_referencing(digest: str) -> dict:
    def option(kind, capital, price, **quantities):
        return {
            "source": kind,
            "source_ref": "synthetic quote",
            "boq": [
                {
                    "item": "equipment",
                    "unit": "set",
                    "quantity": 1,
                    "unit_price": capital,
                    "service_life_years": 10,
                }
            ],
            "annual_maintenance": 10,
            "energy_price_per_kwh": price,
            **quantities,
        }

    stored_reference = {
        "method": "representative_period_scaling.v1",
        "periods": [
            {
                "source_kind": "hourly_energy_aware_mpc",
                "source_digest": digest,
                "source_ref": "stored summer schedule",
                "represented_hours_per_year": 2160,
            }
        ],
    }
    return {
        "currency": "YER",
        "horizon_years": 2,
        "discount_rate": 0,
        "baseline": "grid",
        "options": [
            option("grid", 100, 2, derived_from=stored_reference),
            option("diesel", 200, 3, annual_delivered_m3=1000, annual_energy_kwh=100),
            option("solar", 400, 0, annual_delivered_m3=1000, annual_energy_kwh=100),
        ],
    }


async def _require_restricted_role(conn) -> None:
    role = await conn.fetchrow(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if role["rolsuper"] or role["rolbypassrls"]:
        message = "the RLS half needs a NOSUPERUSER NOBYPASSRLS role in TEST_DATABASE_URL"
        if CERTIFICATION_REQUIRED:
            pytest.fail(message)
        pytest.skip(message)


async def _tenant_only_schedules(conn, tenant_id: str, digests: list[str]) -> dict:
    """The tenant predicate alone (persistence certification), read through the SQL constant.

    The production reader has no tenant-only mode; this measures the RLS + tenant half
    without seeding a visible field row.
    """
    from api.routers.economics import _STORED_MPC_SCHEDULES_SQL

    rows = await conn.fetch(_STORED_MPC_SCHEDULES_SQL, tenant_id, digests)
    return {
        str(row["schedule_digest"]).strip(): (
            json.loads(row["payload"]) if isinstance(row["payload"], str) else dict(row["payload"])
        )
        for row in rows
    }


async def test_stored_schedule_resolves_for_its_tenant_only():
    import api.main  # noqa: F401 — main first: it registers the routers it imports last
    from api.feasibility_models import LifecycleScenario
    from api.irrigation_runtime_orchestrator import _persist_schedule

    conn = await asyncpg.connect(_DSN)
    try:
        await _require_restricted_role(conn)
        transaction = conn.transaction()
        await transaction.start()
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", _TENANT_A)
            schedule = _solved_schedule()
            digest = schedule["schedule_digest"]
            await _persist_schedule(conn, schedule)

            stored = await _tenant_only_schedules(conn, _TENANT_A, [digest, "0" * 64])
            assert list(stored) == [digest]
            assert stored[digest] == json.loads(json.dumps(schedule, default=str))

            scenario = LifecycleScenario.model_validate(_scenario_referencing(digest))
            assert scenario.stored_schedule_digests() == [digest]
            scenario.attach_stored_schedules(stored)
            grid = scenario.evaluate()["options"][0]
            period = grid["quantity_provenance"]["derivation"]["periods"][0]
            assert period["source_custody"] == "stored_tenant_record"
            assert period["source_digest"] == digest
            # Storage-corrected net demand: 24 h × 0.2 mm/h over 50 ha at 0.3 kWh/m³.
            assert grid["assumptions"]["annual_energy_kwh"] == pytest.approx(
                4.8 * 500 * 0.3 * 2160 / 24
            )

            # Another tenant's context cannot see the record, whichever tenant it names.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", _TENANT_B)
            assert await _tenant_only_schedules(conn, _TENANT_B, [digest]) == {}
            assert await _tenant_only_schedules(conn, _TENANT_A, [digest]) == {}
            other = LifecycleScenario.model_validate(_scenario_referencing(digest))
            with pytest.raises(ValueError, match="no stored schedule"):
                other.attach_stored_schedules({})
        finally:
            await transaction.rollback()
    finally:
        await conn.close()


# ── the route, over HTTP, on the real tenant_connection ───────────────────────────────


class _Platform:
    """The platform app with ``_DB_POOL`` = a real pool of the restricted role.

    Two random tenants per use; the schedules the real writer commits for them are deleted by
    the schema owner afterwards (the restricted role holds no DELETE on v179).
    """

    def __init__(self):
        self.tenant = str(uuid.uuid4())
        self.other_tenant = str(uuid.uuid4())
        self.scope_key = uuid.uuid4().hex[:12]

    async def __aenter__(self):
        import api.main as main
        import api.routers.economics  # noqa: F401 — registers the route (main imports it last)

        self.main = main
        self.admin = await asyncpg.connect(_ADMIN_DSN)
        self.pool = await asyncpg.create_pool(_DSN, min_size=1, max_size=2)
        async with self.pool.acquire() as conn:
            await _require_restricted_role(conn)
        self._saved_pool = main._DB_POOL
        main._DB_POOL = self.pool
        self.acting = {"user": None}
        main.app.dependency_overrides[main.get_current_user] = lambda: self.acting["user"]
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
            timeout=60,
        )
        return self

    async def __aexit__(self, *exc):
        try:
            await self.http.aclose()
            self.main.app.dependency_overrides.pop(self.main.get_current_user, None)
            self.main._DB_POOL = self._saved_pool
            await self.pool.close()
        finally:
            try:
                tenants = [self.tenant, self.other_tenant]
                for table in (
                    "hourly_irrigation_mpc_actions",
                    "hourly_irrigation_mpc_schedules",
                    "farm_access_grants",
                    "fields",
                    "farms",
                ):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", tenants
                    )
            finally:
                await self.admin.close()

    async def store(self, tenant: str, field_id: str | None = None) -> str:
        """Commit a schedule solved for ``tenant`` through the real writer; return its digest.

        Without ``field_id`` the schedule belongs to a farm-less field of ``tenant`` that the
        schema owner seeds here: the platform only solves for a field the tenant can see (the
        hourly route checks it first), and the feasibility lookup applies the same check.
        """
        from api.irrigation_runtime_orchestrator import _persist_schedule

        if field_id is None:
            field_id = f"fs-feas-{self.scope_key}-{tenant[:8]}"
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry) "
                "VALUES ($1, $1, $2::uuid, $3::jsonb) ON CONFLICT (field_id) DO NOTHING",
                field_id,
                tenant,
                _GEOMETRY,
            )
        schedule = _solved_schedule(tenant, field_id)
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            await _persist_schedule(conn, schedule)
        return schedule["schedule_digest"]

    async def seed_farm_scope(self) -> tuple[str, str]:
        """Two farms of ``self.tenant`` with one field each; ``_SCOPED_READER`` is granted the
        first farm only. Seeded by the schema owner (grants are owner-written, v287)."""
        visible, hidden = (f"fs-feas-{self.scope_key}-{side}" for side in ("vis", "hid"))
        for name in (visible, hidden):
            await self.admin.execute(
                "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
                name,
                self.tenant,
            )
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, farm_id, geometry) "
                "VALUES ($1, $1, $2::uuid, $1, $3::jsonb)",
                name,
                self.tenant,
                _GEOMETRY,
            )
        await self.admin.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by) "
            "VALUES ($1::uuid, $2, $3, 'test')",
            self.tenant,
            _SCOPED_READER,
            visible,
        )
        return visible, hidden

    async def feasibility(
        self,
        tenant: str,
        scenario: dict | None = None,
        *,
        role: str = "manager",
        user_id: str | None = None,
        **inputs,
    ):
        from core.canonical_schemas import UserRole, UserSchema

        self.acting["user"] = UserSchema(
            user_id=user_id or "feasibility-reader",
            tenant_id=tenant,
            role=UserRole(role),
            name_ar="مدير",
        )
        payload = {"area_ha": 50, "yield_t_per_ha": 1, "price_per_t": 10, **inputs}
        if scenario is not None:
            payload["lifecycle_scenario"] = scenario
        return await self.http.post("/api/v1/economics/feasibility", json=payload)


_SCOPED_READER = "feasibility-farm-scoped-reader"
_GEOMETRY = json.dumps(
    {
        "type": "Polygon",
        "coordinates": [
            [[44.40, 15.55], [44.41, 15.55], [44.41, 15.56], [44.40, 15.56], [44.40, 15.55]]
        ],
    }
)


@pytest.fixture
def farm_scope_on(monkeypatch):
    """``SAHOOL_FARM_SCOPE_ENFORCE`` on, so ``tenant_connection`` sets app.enforce_farm_scope."""
    from api import farm_scope

    monkeypatch.setenv(farm_scope.FLAG, "on")
    return monkeypatch


async def _farm_scoped_lookups(live) -> dict[str, int]:
    """Status of the feasibility lookup for each (field, reader) pair under farm scope."""
    visible, hidden = await live.seed_farm_scope()
    digests = {"vis": await live.store(live.tenant, visible)}
    digests["hid"] = await live.store(live.tenant, hidden)
    statuses = {}
    for label, digest in digests.items():
        for role, user_id in (("manager", _SCOPED_READER), ("owner", "feasibility-owner")):
            response = await live.feasibility(
                live.tenant, _scenario_referencing(digest), role=role, user_id=user_id
            )
            statuses[f"{label}:{role}"] = response.status_code
            if response.status_code == 422:
                assert "no stored schedule" in response.text, response.text
    return statuses


@_needs_owner
async def test_route_withholds_a_stored_schedule_of_a_field_the_caller_cannot_see(farm_scope_on):
    """Same tenant, farm scope on: a schedule of a field outside the caller's farms is an
    unknown digest (422 "no stored schedule"), the rule the hourly route applies before it
    solves (a visible field row); the owner, who sees every farm, still resolves it."""
    async with _Platform() as live:
        assert await _farm_scoped_lookups(live) == {
            "vis:manager": 200,
            "vis:owner": 200,
            "hid:manager": 422,  # exists, same tenant, but its field is not visible
            "hid:owner": 200,  # positive control: the record is there
        }


@_needs_owner
async def test_negative_control_without_the_field_check_the_hidden_schedule_leaks(
    farm_scope_on,
):
    """Remove the visibility check and the same request answers 200: the 422 above is the
    check's doing, not an artefact of the seed (the RLS on v179 is tenant-only)."""
    from api.routers import economics

    # Drop the caller-visible field predicate: the reader then answers by tenant alone.
    farm_scope_on.setattr(
        economics, "_VISIBLE_MPC_SCHEDULES_SQL", economics._STORED_MPC_SCHEDULES_SQL
    )
    async with _Platform() as live:
        assert (await _farm_scoped_lookups(live))["hid:manager"] == 200


@_needs_owner
@pytest.mark.parametrize("payload_is_visible", [True, False])
async def test_route_rejects_mismatched_stored_field_identity(farm_scope_on, payload_is_visible):
    """Exercise a real inconsistent persisted row, not a patched connection.

    The owner must reject it too: farm visibility cannot repair broken custody.
    """
    async with _Platform() as live:
        visible, hidden = await live.seed_farm_scope()
        payload_field, row_field = (visible, hidden) if payload_is_visible else (hidden, visible)
        digest = await live.store(live.tenant, payload_field)
        owner = await live.feasibility(live.tenant, _scenario_referencing(digest), role="owner")
        assert owner.status_code == 200, owner.text
        # Synthetic corruption by the test schema owner only; keep the digest-covered
        # payload intact so the mismatch cannot be dismissed as an invalid digest.
        changed = await live.admin.execute(
            "UPDATE hourly_irrigation_mpc_schedules SET field_id = $1 "
            "WHERE tenant_id = $2::uuid AND schedule_digest = $3",
            row_field,
            live.tenant,
            digest,
        )
        assert changed == "UPDATE 1"
        for role, user_id in (("manager", _SCOPED_READER), ("owner", "feasibility-owner")):
            response = await live.feasibility(
                live.tenant, _scenario_referencing(digest), role=role, user_id=user_id
            )
            assert response.status_code == 422, response.text
            assert "no stored schedule" in response.text


@_needs_owner
async def test_route_rejects_mismatched_stored_season_identity(farm_scope_on):
    """The owning row and digest-covered payload must name the same season.

    A valid schedule must price normally, but changing only its row's season
    must make its reference unknown even to the owner. Restoring the row must
    restore the original result. No change to the payload or digest.
    """
    async with _Platform() as live:
        visible, _ = await live.seed_farm_scope()
        digest = await live.store(live.tenant, visible)
        payload = _scenario_referencing(digest)
        readers = (("manager", _SCOPED_READER), ("owner", "feasibility-owner"))
        for role, user_id in readers:
            response = await live.feasibility(live.tenant, payload, role=role, user_id=user_id)
            assert response.status_code == 200, response.text
        changed = await live.admin.execute(
            "UPDATE hourly_irrigation_mpc_schedules SET season_id = $1 "
            "WHERE tenant_id = $2::uuid AND schedule_digest = $3",
            "season-feasibility-next",
            live.tenant,
            digest,
        )
        assert changed == "UPDATE 1"
        for role, user_id in readers:
            response = await live.feasibility(live.tenant, payload, role=role, user_id=user_id)
            assert response.status_code == 422, response.text
            assert "no stored schedule" in response.text
        restored = await live.admin.execute(
            "UPDATE hourly_irrigation_mpc_schedules SET season_id = $1 "
            "WHERE tenant_id = $2::uuid AND schedule_digest = $3",
            "season-feasibility",
            live.tenant,
            digest,
        )
        assert restored == "UPDATE 1"
        for role, user_id in readers:
            response = await live.feasibility(live.tenant, payload, role=role, user_id=user_id)
            assert response.status_code == 200, response.text


def _manual_scenario() -> dict:
    scenario = _scenario_referencing("0" * 64)
    grid = scenario["options"][0]
    del grid["derived_from"]
    grid.update(annual_delivered_m3=1000, annual_energy_kwh=100)
    return scenario


def _inline_scenario(tenant: str) -> dict:
    schedule = _solved_schedule(tenant)
    scenario = _scenario_referencing(schedule["schedule_digest"])
    scenario["options"][0]["derived_from"]["periods"][0]["result"] = schedule
    return scenario


@_needs_owner
async def test_route_costs_a_schedule_the_callers_tenant_stored():
    async with _Platform() as live:
        digest = await live.store(live.tenant)
        response = await live.feasibility(live.tenant, _scenario_referencing(digest))
        assert response.status_code == 200, response.text
        grid = response.json()["lifecycle_scenario"]["options"][0]
        period = grid["quantity_provenance"]["derivation"]["periods"][0]
        assert period["source_custody"] == "stored_tenant_record"
        assert period["source_digest"] == digest
        assert grid["quantity_provenance"]["annual_energy_kwh"]["source_digests"] == [digest]
        assert grid["assumptions"]["annual_energy_kwh"] == pytest.approx(
            4.8 * 500 * 0.3 * 2160 / 24
        )


@_needs_owner
async def test_route_refuses_mixed_visible_field_schedules_in_one_comparison(farm_scope_on):
    """Both stored schedules are visible to the owner, but not one water service."""
    async with _Platform() as live:
        north, south = await live.seed_farm_scope()
        first = await live.store(live.tenant, north)
        second = await live.store(live.tenant, south)
        for digest in (first, second):
            response = await live.feasibility(
                live.tenant, _scenario_referencing(digest), role="owner"
            )
            assert response.status_code == 200, response.text
        scenario = _scenario_referencing(first)
        diesel = scenario["options"][1]
        diesel.pop("annual_delivered_m3")
        diesel.pop("annual_energy_kwh")
        diesel["derived_from"] = _scenario_referencing(second)["options"][0]["derived_from"]
        response = await live.feasibility(live.tenant, scenario, role="owner")
        assert response.status_code == 422, response.text
        assert "one tenant and one field across lifecycle options" in response.text

        # The same two power alternatives referencing one visible field are still valid.
        diesel["derived_from"] = _scenario_referencing(first)["options"][0]["derived_from"]
        response = await live.feasibility(live.tenant, scenario, role="owner")
        assert response.status_code == 200, response.text
        grid, diesel_row, _ = response.json()["lifecycle_scenario"]["options"]
        assert grid["comparable_water_service"] and diesel_row["comparable_water_service"]


@_needs_owner
async def test_route_refuses_a_digest_the_tenant_has_not_stored():
    async with _Platform() as live:
        response = await live.feasibility(live.tenant, _scenario_referencing("7" * 64))
        assert response.status_code == 422, response.text
        assert "no stored schedule" in response.text


@_needs_owner
async def test_route_cannot_resolve_another_tenants_stored_schedule():
    async with _Platform() as live:
        digest = await live.store(live.other_tenant)
        # Positive control: the record is there and resolves for the tenant that stored it.
        owner = await live.feasibility(live.other_tenant, _scenario_referencing(digest))
        assert owner.status_code == 200, owner.text
        response = await live.feasibility(live.tenant, _scenario_referencing(digest))
        assert response.status_code == 422, response.text
        assert "no stored schedule" in response.text


def _port_nothing_listens_on() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@_needs_owner
@pytest.mark.parametrize("outage", ["closed_pool", "unreachable_server"])
async def test_an_unavailable_store_is_503_and_inline_or_manual_scenarios_never_touch_it(outage):
    """No stand-in: the app's own pool is closed, or a real pool aims at a dead port."""
    async with _Platform() as live:
        if outage == "closed_pool":
            await live.pool.close()
        else:
            dead = await asyncpg.create_pool(
                f"postgresql://nobody@127.0.0.1:{_port_nothing_listens_on()}/none",
                min_size=0,
                max_size=1,
                timeout=5,
            )
            live.main._DB_POOL = dead
        try:
            stored = await live.feasibility(live.tenant, _scenario_referencing("7" * 64))
            assert stored.status_code == 503, stored.text
            # Same app, same dead store: these answer because they never open a connection.
            for scenario in (_manual_scenario(), _inline_scenario(live.tenant)):
                response = await live.feasibility(live.tenant, scenario)
                assert response.status_code == 200, response.text
        finally:
            if outage != "closed_pool":
                live.main._DB_POOL = live.pool
                await dead.close()


@_needs_owner
async def test_route_explicit_field_binding_checks_single_visible_stored_schedule(farm_scope_on):
    """Both pivots are visible; a single wrong pivot must not size the selected field."""
    async with _Platform() as live:
        north, south = await live.seed_farm_scope()
        for field in (north, south):
            digest = await live.store(live.tenant, field)
            scenario = _scenario_referencing(digest)
            scenario["expected_mpc_field_id"] = field
            response = await live.feasibility(live.tenant, scenario, role="owner")
            assert response.status_code == 200, response.text
            period = response.json()["lifecycle_scenario"]["options"][0]["quantity_provenance"][
                "derivation"
            ]["periods"][0]
            assert period["subject"]["field_id"] == field
            scenario["expected_mpc_field_id"] = south if field == north else north
            response = await live.feasibility(live.tenant, scenario, role="owner")
            assert response.status_code == 422, response.text
            assert "MPC periods do not belong to expected_mpc_field_id" in response.text


@asynccontextmanager
async def _economics_evidence(live: _Platform):
    try:
        yield
    finally:
        # Only these two tests seed immutable rows. Use the owner session for tenant-scoped
        # teardown, with normal triggers restored automatically at the end of the transaction.
        async with live.admin.transaction():
            await live.admin.execute("SET LOCAL session_replication_role = replica")
            for table in (
                "task_expense_links",
                "farm_ledger_entries",
                "task_cost_history",
                "field_tasks",
                "canonical_nutrient_ledgers",
                "seasons",
            ):
                await live.admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id=$1::uuid", live.tenant
                )


async def _seed_expense(live, field, season, suffix, amount, *, historical=False):
    entry = f"{live.scope_key}-{suffix}"
    await live.admin.execute(
        """INSERT INTO farm_ledger_entries
           (entry_id, tenant_id, client_operation_id, request_digest, entry_type,
            direction, payment_method, category, amount, currency, occurred_on,
            farm_id, field_id, season_id, sync_status)
           VALUES ($1, $2::uuid, $1, repeat('a', 64), 'expense', 'outflow', 'cash',
                   'labor', $3, 'YER', DATE '2025-08-01', $4, $5, $6, 'synced')""",
        entry,
        live.tenant,
        Decimal(amount),
        field,
        None if historical else field,
        season,
    )
    if historical:
        task = await live.admin.fetchval(
            """INSERT INTO field_tasks (tenant_id, field_id, task_type, status)
               VALUES ($1::uuid, $2, 'weeding', 'pending') RETURNING task_id""",
            live.tenant,
            field,
        )
        await live.admin.execute(
            """INSERT INTO task_expense_links (tenant_id, entry_id, task_id, field_id, linked_by)
               VALUES ($1::uuid, $2, $3, $4, $5)""",
            live.tenant,
            entry,
            task,
            field,
            _SCOPED_READER,
        )


@_needs_owner
async def test_actuals_match_farm_book_and_revalidate_when_a_historical_link_is_added(
    farm_scope_on,
):
    async with _Platform() as live, _economics_evidence(live):
        visible, hidden = await live.seed_farm_scope()
        season = f"season-{live.scope_key}"
        hidden_season = f"hidden-{live.scope_key}"
        for field_id, season_id in ((visible, season), (hidden, hidden_season)):
            await live.admin.execute(
                "INSERT INTO seasons (season_id, tenant_id, field_id) VALUES ($1, $2::uuid, $3)",
                season_id,
                live.tenant,
                field_id,
            )
        await _seed_expense(live, visible, season, "direct", "20.00")
        await _seed_expense(live, visible, season, "linked", "80.00", historical=True)
        await _seed_expense(live, hidden, hidden_season, "hidden", "90.00", historical=True)
        policy = json.dumps(
            {
                live.tenant: {
                    "reference": "synthetic",
                    "revision": "R1",
                    "valid_from": "2025-01-01",
                    "valid_through": "2025-12-31",
                    "categories": {"labor": "OPEX"},
                }
            }
        )
        farm_scope_on.setenv("SAHOOL_BOOK_POLICY_JSON", policy)
        farm_scope_on.setenv(
            "SAHOOL_BOOK_POLICY_SHA256", hashlib.sha256(policy.encode()).hexdigest()
        )

        scope = {"field_id": visible, "season_id": season}
        requested = {
            "user_id": _SCOPED_READER,
            "expense_scope": scope,
            "total_cost": 50,
        }
        response = await live.feasibility(live.tenant, include_feasibility_digest=True, **requested)
        assert response.status_code == 200, response.text
        initial = response.json()
        assert initial["net_profit"] == 450
        actual = initial["season_expenses"]
        book = await live.http.get("/api/v1/farm-book/entries", params=scope)
        assert book.status_code == 200, book.text
        book_total = sum(Decimal(str(row["amount"])) for row in book.json()["items"])
        assert book_total == Decimal("100.00")
        assert actual["totals"] == [{"currency": "YER", "entries": 2, "amount": "100.00"}]
        assert actual["classification"]["status"] == "classified"
        assert actual["classification"]["rows"][0]["opex"] == "100.00"

        pin = {"expected_feasibility_digest": initial["feasibility_digest"]}
        same = await live.feasibility(live.tenant, **requested, **pin)
        assert same.status_code == 200, same.text
        await _seed_expense(live, visible, season, "late-link", "5.00", historical=True)
        stale = await live.feasibility(live.tenant, **requested, **pin)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "feasibility_evaluation_changed"
        refreshed = await live.feasibility(live.tenant, **requested)
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["season_expenses"]["totals"] == [
            {"currency": "YER", "entries": 3, "amount": "105.00"}
        ]
        hidden_quote = await live.feasibility(
            live.tenant,
            user_id=_SCOPED_READER,
            expense_scope={"field_id": hidden, "season_id": hidden_season},
        )
        assert hidden_quote.status_code == 200, hidden_quote.text
        assert hidden_quote.json()["season_expenses"]["totals"] == []


@_needs_owner
async def test_nutrient_comparison_uses_calendar_order_after_a_prior_season_is_reprojected(
    farm_scope_on,
):
    from api.canonical_nutrient_ledger import (
        CropNutrientDemand,
        SoilNutrientEvidence,
        build_canonical_nutrient_ledger,
    )
    from api.persisted_canonical_repositories import persist_nutrient_ledger

    async with _Platform() as live, _economics_evidence(live):
        field, _ = await live.seed_farm_scope()
        winter, summer = (f"{phase}-{live.scope_key}" for phase in ("winter", "summer"))
        for season, month in ((winter, 1), (summer, 7)):
            await live.admin.execute(
                """INSERT INTO seasons (season_id, tenant_id, field_id, sowing_date, season_end, status)
                   VALUES ($1, $2::uuid, $3, $4, $5, 'closed')""",
                season,
                live.tenant,
                field,
                date(2025, month, 1),
                date(2025, month + 2, 1),
            )
        for season, sowing_month, snapshot_month, soil_n in (
            (winter, 1, 12, 120),
            (summer, 7, 7, 30),
            (summer, 7, 8, 20),
        ):
            snapshot = datetime(2025, snapshot_month, 15, tzinfo=UTC)
            ledger = build_canonical_nutrient_ledger(
                tenant_id=live.tenant,
                field_id=field,
                season_id=season,
                crop_id="wheat",
                cultivar_id=None,
                phenology_stage="mid",
                as_of=snapshot,
                season_start=datetime(2025, sowing_month, 1, tzinfo=UTC),
                soil=SoilNutrientEvidence(snapshot, "a" * 64, soil_n, 1, 1),
                demand=CropNutrientDemand("b" * 64, 100, 10, 10),
                applications=(),
            )
            assert await persist_nutrient_ledger(live.admin, ledger)
        response = await live.feasibility(
            live.tenant,
            user_id=_SCOPED_READER,
            nutrient_scope={"field_id": field, "season_ids": [summer, winter]},
        )
        assert response.status_code == 200, response.text
        older, newer = response.json()["nutrient_comparison"]["seasons"]
        assert [older["season_id"], newer["season_id"]] == [winter, summer]
        assert older["as_of"] > newer["as_of"]
        assert newer["as_of"].startswith("2025-08-15")
        assert older["remaining_change_kg_ha"]["N"] is None
        assert newer["remaining_change_kg_ha"]["N"] == 80


@_needs_owner
async def test_current_field_area_must_match_stored_irrigation_volume(farm_scope_on):
    """The same digest stops pricing a stored schedule after its field changes size."""
    async with _Platform() as live:
        visible, _ = await live.seed_farm_scope()
        digest = await live.store(live.tenant, visible)
        payload = _scenario_referencing(digest)
        for area, expected in ((50, 200), (51, 422), (50, 200)):
            assert (
                await live.admin.execute(
                    "UPDATE fields SET area_ha=$1 WHERE tenant_id=$2::uuid AND field_id=$3",
                    area,
                    live.tenant,
                    visible,
                )
                == "UPDATE 1"
            )
            response = await live.feasibility(live.tenant, payload, role="owner")
            assert response.status_code == expected, response.text
            if expected == 422:
                assert "no stored schedule" in response.text
