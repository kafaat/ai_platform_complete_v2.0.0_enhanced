"""Real PostgreSQL/ASGI boundary witness for hourly MPC farm-scope writes.

Synthetic inputs are reused from PERF-09; this is not a certification of the
soil, weather, commissioning, aquifer or power producers. The owner fields,
grants, tenant transactions, solver, HTTP route and schedule/action writes are
real. No irrigation is executed. Run only on a disposable migrated test DB.
"""

from contextlib import asynccontextmanager

import pytest
from test_feasibility_stored_schedule_live_pg import (
    _DSN,
    _SCOPED_READER,
    _needs_owner,
    _Platform,
    _scenario_referencing,
)
from test_perf09_irrigation_connection_released_during_upstream_calls import (
    Conn,
)
from test_perf09_irrigation_connection_released_during_upstream_calls import (
    harness as perf_harness,  # noqa: F401
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    _needs_owner,
    pytest.mark.skipif(not _DSN, reason="restricted application DSN required"),
]


class _OwnerBoundary(Conn):
    """Use synthetic reads only for unseeded producer facts; never mock the writer."""

    def __init__(self, real, domain):
        super().__init__(domain)
        self.real = real

    async def fetchval(self, sql, *args):
        if "app.enforce_farm_scope" in sql or "FROM fields" in sql:
            return await self.real.fetchval(sql, *args)
        return await super().fetchval(sql, *args)

    async def fetchrow(self, sql, *args):
        if "FROM fields" in sql or "INSERT INTO hourly_irrigation_mpc_schedules" in sql:
            return await self.real.fetchrow(sql, *args)
        return await super().fetchrow(sql, *args)

    async def execute(self, sql, *args):
        assert "INSERT INTO hourly_irrigation_mpc_actions" in sql, sql
        return await self.real.execute(sql, *args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "role", "enforced", "persist", "reason"),
    [
        ("farm-less", "manager", True, True, "field_write_scope_denied"),
        ("detached", "manager", True, True, "field_write_scope_denied"),
        ("granted", "manager", True, True, None),
        ("farm-less", "owner", True, True, None),
        ("farm-less", "manager", False, True, None),
        ("farm-less", "manager", True, False, None),
        ("hidden", "manager", True, True, "field_not_owned"),
        ("cross-tenant", "owner", True, True, "field_not_owned"),
    ],
    ids=[
        "farm-less-manager",
        "detached-during-hourly",
        "granted-manager",
        "owner",
        "flag-off",
        "preview",
        "hidden-manager",
        "cross-tenant",
    ],
)
async def test_hourly_mpc_owner_scope_on_real_pg(
    monkeypatch, perf_harness, case, role, enforced, persist, reason
):
    from api import farm_scope
    from api import irrigation_runtime_orchestrator as runtime
    from api.routers import irrigation_mpc as route
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv(farm_scope.FLAG, "on" if enforced else "off")
    async with _Platform() as live:
        granted, hidden = await live.seed_farm_scope()
        field = hidden if case == "hidden" else granted
        await live.admin.execute(
            "UPDATE fields SET area_ha=50, elevation_m=400, lat=$2, lon=$3 WHERE field_id=$1",
            field,
            perf_harness.domain.lat,
            perf_harness.domain.lon,
        )
        if case == "farm-less":
            await live.admin.execute("UPDATE fields SET farm_id=NULL WHERE field_id=$1", field)

        tenant = live.other_tenant if case == "cross-tenant" else live.tenant
        live.acting["user"] = UserSchema(
            user_id=_SCOPED_READER, tenant_id=tenant, role=UserRole(role), name_ar="اختبار"
        )
        actual_scope = route.tenant_connection
        scopes = []

        @asynccontextmanager
        async def scoped(user):
            async with actual_scope(user) as real:
                state = await real.fetchrow(
                    "SELECT current_setting('app.current_tenant') AS tenant, "
                    "current_setting('app.enforce_farm_scope', true) AS scope, "
                    "rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
                )
                assert state["tenant"] == tenant
                assert (state["scope"] == "on") == enforced
                assert not state["rolsuper"] and not state["rolbypassrls"]
                scopes.append(state)
                yield _OwnerBoundary(real, perf_harness.domain)

        monkeypatch.setattr(route, "tenant_connection", scoped)
        if case == "detached":
            actual_hourly = runtime.get_hourly_etc_product

            async def hourly_and_detach(**kwargs):
                await live.admin.execute("UPDATE fields SET farm_id=NULL WHERE field_id=$1", field)
                return await actual_hourly(**kwargs)

            monkeypatch.setattr(runtime, "get_hourly_etc_product", hourly_and_detach)

        response = await live.http.post(
            f"/api/v1/fields/{field}/irrigation/mpc/hourly-recommendation",
            json={"horizon_hours": 24, "persist": persist},
        )
        assert response.status_code == 200, response.text
        out = response.json()
        assert scopes, "actual tenant transaction was not entered"
        if reason == "field_not_owned":
            assert out == {"status": "blocked", "reason": reason, "field_id": field}
        else:
            assert out["execution_allowed"] is False
            assert out["recommendation_only"] is True

        rows = await live.admin.fetch(
            "SELECT tenant_id::text, field_id, schedule_id, execution_allowed, "
            "recommendation_only FROM hourly_irrigation_mpc_schedules "
            "WHERE tenant_id=ANY($1::uuid[])",
            [live.tenant, live.other_tenant],
        )
        actions = await live.admin.fetch(
            "SELECT tenant_id::text, schedule_id FROM hourly_irrigation_mpc_actions "
            "WHERE tenant_id=ANY($1::uuid[])",
            [live.tenant, live.other_tenant],
        )
        if reason is not None:
            # RED must witness a forbidden committed schedule, not merely a different reason.
            assert not rows and not actions, (
                f"unauthorized persisted rows: schedules={len(rows)} actions={len(actions)}"
            )
            assert out["status"] == "blocked" and out["reason"] == reason, out
        elif persist:
            assert out["persistence_status"] == "persisted", out
            assert len(rows) == 1
            row = rows[0]
            assert row["tenant_id"] == tenant and row["field_id"] == field
            assert row["recommendation_only"] and not row["execution_allowed"]
            assert out["actions"], "fixture must exercise the actual action writer"
            assert len(actions) == len(out["actions"])
            assert all(
                action["tenant_id"] == tenant and action["schedule_id"] == row["schedule_id"]
                for action in actions
            )
        else:
            assert out["persistence_status"] == "not_requested", out
            assert not rows and not actions
        if reason != "field_not_owned":
            assert len(scopes) > 2, "lease did not reopen around producer calls"


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [80, None, 0.8], ids=["80-percent", "unknown", "a-fraction"])
async def test_hourly_volumes_are_what_the_pump_must_give(monkeypatch, perf_harness, recorded):
    """The solver's depths refill the root zone; its volumes, runtimes and energy are pumped.

    50 ha at 40 L/s: a full hour pumps 144 m3, 0.288 mm. At 0.80 it stores 0.2304 mm.
    """
    from api import farm_scope
    from api.routers import irrigation_mpc as route
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv(farm_scope.FLAG, "off")
    async with _Platform() as live:
        field, _hidden = await live.seed_farm_scope()
        await live.admin.execute(
            "UPDATE fields SET area_ha=50, elevation_m=400, lat=$2, lon=$3,"
            " irrigation_efficiency_pct=$4 WHERE field_id=$1",
            field,
            perf_harness.domain.lat,
            perf_harness.domain.lon,
            recorded,
        )
        live.acting["user"] = UserSchema(
            user_id=_SCOPED_READER, tenant_id=live.tenant, role=UserRole("owner"), name_ar="اختبار"
        )
        actual_scope = route.tenant_connection

        @asynccontextmanager
        async def scoped(user):
            async with actual_scope(user) as real:
                yield _OwnerBoundary(real, perf_harness.domain)

        monkeypatch.setattr(route, "tenant_connection", scoped)
        response = await live.http.post(
            f"/api/v1/fields/{field}/irrigation/mpc/hourly-recommendation",
            json={"horizon_hours": 24, "persist": True},
        )
        assert response.status_code == 200, response.text
        out = response.json()
        assert out["actions"], out
        usable = recorded == 80
        efficiency = 0.8 if usable else 1.0
        for action in out["actions"]:
            pumped = action["irrigation_depth_mm"] * 50 * 10 / efficiency
            assert action["irrigation_volume_m3"] == pytest.approx(pumped, rel=1e-4)
            assert action["runtime_minutes"] == pytest.approx(pumped / (40 * 0.06), rel=1e-4)
            assert action["irrigation_volume_m3"] <= 144 + 1e-6
        named = [n for n in out["limitations"] if n.startswith("application_efficiency_")]
        problem = "unknown" if recorded is None else "implausible"
        assert [n.split(" ")[0] for n in named] == (
            [] if usable else [f"application_efficiency_{problem}"]
        )
        assert out["application"]["depth_basis"] == "net"
        stored = await live.admin.fetchrow(
            "SELECT status, scheduled_volume_m3, payload::jsonb -> 'limitations' AS limitations"
            " FROM hourly_irrigation_mpc_schedules WHERE tenant_id=$1::uuid AND field_id=$2",
            live.tenant,
            field,
        )
        assert float(stored["scheduled_volume_m3"]) == pytest.approx(out["scheduled_volume_m3"])
        assert stored["status"] == out["status"]
        assert usable or (stored["status"] == "degraded" and named[0][:30] in stored["limitations"])


@asynccontextmanager
async def _stored_run(monkeypatch, perf_harness, recorded):
    """One schedule solved and stored by the real route for a 50 ha field in its active season."""
    from api import farm_scope
    from api.routers import irrigation_mpc as route
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv(farm_scope.FLAG, "off")
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "true")
    async with _Platform() as live:
        field, _hidden = await live.seed_farm_scope()
        await live.admin.execute(
            "UPDATE fields SET area_ha=50, elevation_m=400, lat=$2, lon=$3,"
            " irrigation_efficiency_pct=$4 WHERE field_id=$1",
            field,
            perf_harness.domain.lat,
            perf_harness.domain.lon,
            recorded,
        )
        # The field's deletion removes its season (ON DELETE CASCADE).
        perf_harness.domain.season_id = f"s-{live.scope_key}"
        await live.admin.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, status)"
            " VALUES ($1, $2::uuid, $3, 'active')",
            perf_harness.domain.season_id,
            live.tenant,
            field,
        )
        live.acting["user"] = UserSchema(
            user_id=_SCOPED_READER, tenant_id=live.tenant, role=UserRole("owner"), name_ar="اختبار"
        )
        actual_scope = route.tenant_connection

        @asynccontextmanager
        async def scoped(user):
            async with actual_scope(user) as real:
                yield _OwnerBoundary(real, perf_harness.domain)

        monkeypatch.setattr(route, "tenant_connection", scoped)
        response = await live.http.post(
            f"/api/v1/fields/{field}/irrigation/mpc/hourly-recommendation",
            json={"horizon_hours": 24, "persist": True},
        )
        assert response.status_code == 200, response.text
        out = response.json()
        assert out["persistence_status"] == "persisted" and out["actions"], out
        yield live, field, out


async def _read_back(live, field, digest):
    """What each reader of the stored schedule makes of it: (economics rows, F8, feasibility)."""
    from api.routers.economics import load_stored_mpc_schedules
    from api.routers.internal_service import load_stored_engine_proposals

    async with live.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
        rows = await load_stored_mpc_schedules(conn, tenant_id=live.tenant, digests=[digest])
        review = await load_stored_engine_proposals(conn, tenant_id=live.tenant, field_id=field)
    costed = await live.feasibility(live.tenant, _scenario_referencing(digest), role="owner")
    return rows, review["proposals"], costed


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [80, 95, 100, None])
async def test_every_reader_accepts_the_schedule_the_route_stored(
    monkeypatch, perf_harness, recorded
):
    """The stored depth is net and the volume pumped: the readers join them at the gross depth."""
    async with _stored_run(monkeypatch, perf_harness, recorded) as (live, field, out):
        efficiency = 1.0 if recorded is None else recorded / 100
        net, pumped = out["scheduled_irrigation_mm"], out["scheduled_volume_m3"]
        assert pumped == pytest.approx(net / efficiency * 10 * 50, rel=1e-4)
        rows, proposals, costed = await _read_back(live, field, out["schedule_digest"])

        assert list(rows) == [out["schedule_digest"]]
        assert rows[out["schedule_digest"]]["application"] == {
            "application_efficiency": None if recorded is None else efficiency,
            "depth_basis": "net",
            "volume_basis": "net" if recorded is None else "pumped",
            "gross_irrigation_mm": None
            if recorded is None
            else pytest.approx(net / efficiency, abs=1e-6),
        }

        [proposal] = proposals
        assert proposal["amounts"]["scheduled_volume_m3"] == pytest.approx(pumped)
        if recorded is None:
            assert "gross_irrigation_mm" not in proposal["amounts"]
        else:
            assert proposal["amounts"]["gross_irrigation_mm"] == pytest.approx(net / efficiency)
            assert proposal["units"]["gross_irrigation_mm"] == "mm"
            assert proposal["input_snapshot"]["application_efficiency"] == efficiency

        assert costed.status_code == 200, costed.text
        grid = costed.json()["lifecycle_scenario"]["options"][0]
        [period] = grid["quantity_provenance"]["derivation"]["periods"]
        assert period["simulated_water_m3"] == pytest.approx(pumped)
        storage = period["soil_storage_correction"]
        assert storage["implied_area_ha"] == pytest.approx(50, rel=1e-5)
        # The cost is of the water pumped for the window's net demand, not of the net demand.
        assert storage["net_demand_water_m3"] == pytest.approx(
            storage["net_demand_mm"] / efficiency * 500, rel=1e-5
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "seen"),
    [
        ("payload #- '{application}'", True),
        ("jsonb_set(payload, '{application,gross_irrigation_mm}', '9')", False),
        ("jsonb_set(payload, '{application,gross_irrigation_mm}', '\"9\"')", False),
        # The gross depth still fills the volume; it is no longer the net depth over 50 %.
        ("jsonb_set(payload, '{application,application_efficiency}', '0.5')", False),
        ("payload #- '{application,application_efficiency}'", False),
    ],
    ids=["stored-before", "another-depth", "text-depth", "another-efficiency", "no-efficiency"],
)
async def test_a_stored_row_without_the_gross_depth_still_reads_and_a_contradiction_does_not(
    monkeypatch, perf_harness, change, seen
):
    """A row from before the change has net volumes; a row that contradicts itself is hidden."""
    async with _stored_run(monkeypatch, perf_harness, 100) as (live, field, out):
        changed = await live.admin.execute(
            f"UPDATE hourly_irrigation_mpc_schedules SET payload = {change}"  # noqa: S608
            " WHERE tenant_id = $1::uuid AND schedule_digest = $2",
            live.tenant,
            out["schedule_digest"],
        )
        assert changed == "UPDATE 1"
        rows, proposals, costed = await _read_back(live, field, out["schedule_digest"])
        assert (len(rows), len(proposals)) == ((1, 1) if seen else (0, 0))
        assert costed.status_code == (200 if seen else 422), costed.text
