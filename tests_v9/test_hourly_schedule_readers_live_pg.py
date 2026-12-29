"""Every reader of a stored hourly schedule accepts what the hourly route stores, on live PostgreSQL.

The schedule's depths are net and its volumes pumped. The route solves and stores one for a real
field in its active season: ledger, root policy, published capability graph, executability gate
and approved aquifer budget are rows, and every connection is the platform's own pool of the
restricted role. The economics reader, F8's reader and ``POST /api/v1/economics/feasibility``
then read it back. A row that contradicts itself is hidden from all three and named in the log.

Simulated, at the owners' HTTP edge only: weather-service and soil-service. The canonical asset
products the graph is published from are synthetic rows. Nothing executes irrigation. Budget and
schedule rows stay with their random tenant, as in the aquifer certification.

Requires TEST_DATABASE_URL (restricted role) and TEST_DATABASE_ADMIN_URL.
HOURLY_SCHEDULE_READERS_CERTIFICATION_REQUIRED=1 turns every skip into a failure.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace

import pytest

# Switch read before any import (test_certification_switch_precedes_importorskip).
_CERTIFICATION_REQUIRED = os.getenv("HOURLY_SCHEDULE_READERS_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

from tests_v9.test_aquifer_budget_live_pg import (  # noqa: E402
    _drop_approver_login,
    _insert_budget,
    _provision_approver_login,
    _with_credentials,
)
from tests_v9.test_canonical_energy_microgrid_capability import _synthetic_solar_grid  # noqa: E402
from tests_v9.test_canonical_irrigation_capability_graph import (  # noqa: E402
    _controller,
    _hydraulic,
    _machine,
    _sprinkler,
    _well,
)
from tests_v9.test_feasibility_stored_schedule_live_pg import _scenario_referencing  # noqa: E402
from tests_v9.test_irrigation_measured_evidence_journey_live_pg import (  # noqa: E402
    _WHY,
    ADMIN_DSN,
    AREA_HA,
    UTC,
    _Farm,
)

if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        "HOURLY_SCHEDULE_READERS_CERTIFICATION_REQUIRED=1 but the live database is unusable: "
        + _WHY
    )
pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]

FLOW_LPS = 42.0  # the hydraulic product's; the weakest of the chain
M3_PER_MM = AREA_HA * 10
_LOG = "api.persisted_canonical_repositories"


def _this_hour() -> dt.datetime:
    return dt.datetime.now(UTC).replace(minute=0, second=0, microsecond=0)


async def _hourly_etc(first_hour, **kw):
    """weather-service's native hourly ETc product from the current hour on."""
    return {
        "status": "verified",
        "quality_status": "provider_native",
        "content_digest": "9" * 64,
        "hours": [
            {
                "hour": (first_hour + dt.timedelta(hours=k)).isoformat(),
                "et0_mm": 0.25,
                "kc": 1.0,
                "etc_mm": 0.25,
                "effective_rain_mm": 0.0,
                "net_crop_demand_mm": 0.25,
                "content_digest": f"{k:064x}",
            }
            for k in range(kw["horizon_hours"])
        ],
    }


async def _insert(conn, table, **values):
    await conn.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES "  # noqa: S608
        f"({', '.join(f'${i}' for i in range(1, len(values) + 1))})",
        *values.values(),
    )


async def _well_chain(farm, field, first_hour) -> None:
    """The field's well, pump, pivot, controller and power, and the graph published from them."""
    from api.persisted_canonical_repositories import publish_irrigation_capability_graph

    admin, now = farm.admin, dt.datetime.now(UTC)
    tenant = uuid.UUID(farm.tenant)
    project, water, well, pump, machine, controller, package, energy = (
        uuid.uuid4() for _ in range(8)
    )
    loads = {"main_pump": (uuid.uuid4(), pump), "pivot_drive": (uuid.uuid4(), machine)}
    own = {"tenant_id": tenant, "project_id": project}
    await _insert(
        admin,
        "irrigation_projects",
        id=project,
        tenant_id=tenant,
        field_id=field,
        season_id=f"s-{field}",
        name="readers",
    )
    await _insert(
        admin, "irrigation_water_sources", id=water, **own, source_type="well", name="well"
    )
    await _insert(
        admin, "irrigation_wells", id=well, tenant_id=tenant, water_source_id=water, name="well"
    )
    await _insert(
        admin,
        "irrigation_pumps",
        id=pump,
        **own,
        water_source_id=water,
        well_id=well,
        name="pump",
        pump_type="submersible",
    )
    await _insert(
        admin,
        "irrigation_machines",
        id=machine,
        **own,
        field_id=field,
        name="pivot",
        machine_type="center_pivot",
    )
    await _insert(
        admin,
        "irrigation_controllers",
        id=controller,
        **own,
        machine_id=machine,
        name="controller",
        provider="synthetic",
    )
    await _insert(
        admin,
        "irrigation_sprinkler_packages",
        id=package,
        tenant_id=tenant,
        machine_id=machine,
        name="package",
        application_mode="spray",
        tested_peak_application_mm_h=10,
        test_quality="certified",
    )
    await _insert(
        admin,
        "irrigation_energy_systems",
        id=energy,
        **own,
        name="hybrid",
        system_type="solar_grid_hybrid",
    )
    for load_type, (load, asset) in loads.items():
        await _insert(
            admin,
            "irrigation_energy_loads",
            id=load,
            tenant_id=tenant,
            energy_system_id=energy,
            asset_id=asset,
            load_type=load_type,
            rated_kw=48 if load_type == "main_pump" else 8,
            starting_kva=60 if load_type == "main_pump" else 10,
            priority=1 if load_type == "main_pump" else 2,
            evidence_digest=load.hex * 2,
            certification_status="certified",
        )
    await _insert(
        admin,
        "field_irrigation_source_assignments",
        tenant_id=tenant,
        field_id=field,
        water_source_id=water,
        valid_from=now - dt.timedelta(days=1),
    )

    owner = {key: str(value) for key, value in own.items()}
    async with farm.app_pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", farm.tenant)
        energy_payload = await _synthetic_solar_grid(conn, tenant, project, energy, first_hour, 24)
    products = {
        "well": (
            {"well_id": well, "water_source_id": water, "effective_at": now},
            _well(**owner, well_id=str(well), water_source_id=str(water)),
        ),
        "hydraulic": (
            {"well_id": well, "pump_id": pump, "target_asset_id": str(machine)},
            _hydraulic(
                **owner,
                well_id=str(well),
                pump_id=str(pump),
                target_asset_id=str(machine),
                maximum_deliverable_flow_lps=FLOW_LPS,
            ),
        ),
        "irrigation_machine": (
            {"machine_id": machine},
            _machine(**owner, machine_id=str(machine)),
        ),
        "sprinkler_runoff": (
            {"machine_id": machine, "package_id": package},
            _sprinkler(**owner, machine_id=str(machine), package_id=str(package)),
        ),
        "energy": (
            {"energy_system_id": energy},
            energy_payload,
        ),
    }
    for name, (keys, payload) in products.items():
        await _insert(
            admin,
            f"canonical_{name}_capabilities",
            capability_id=str(uuid.uuid4()),
            **own,
            status="verified",
            operational_eligible=True,
            capability_digest=payload["capability_digest"],
            payload=json.dumps(payload),
            **keys,
        )
    telemetry = uuid.uuid4().hex * 2
    snapshot = _controller(
        tenant_id=farm.tenant,
        controller_id=str(controller),
        machine_id=str(machine),
        last_observed_at=now.isoformat(),
        telemetry_digest=telemetry,
    )
    await _insert(
        admin,
        "canonical_controller_capabilities",
        tenant_id=tenant,
        controller_id=controller,
        machine_id=machine,
        status="verified",
        operational_eligible=True,
        snapshot=json.dumps(snapshot),
        capability_digest=snapshot["capability_digest"],
    )
    await _insert(
        admin,
        "irrigation_controller_telemetry",
        tenant_id=tenant,
        controller_id=controller,
        machine_id=machine,
        sequence_number=1,
        observed_at=now,
        received_at=now,
        source_message_id="event",
        normalized_payload="{}",
        payload_digest=telemetry,
    )
    async with farm.app_pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", farm.tenant)
        graph = await publish_irrigation_capability_graph(
            conn,
            tenant_id=farm.tenant,
            project_id=project,
            machine_id=machine,
            pump_id=pump,
            controller_id=controller,
            package_id=package,
            energy_system_id=energy,
        )
    assert graph.operational_eligible, graph.blocking_reasons
    assert graph.evidence["energy_capability_digest"] == energy_payload["capability_digest"]
    assert [w["operational"] for w in graph.hourly_operating_windows] == [False] + [True] * 23
    # Synthetic gate is downstream of the published graph and never authorizes hardware.
    await _insert(
        admin,
        "irrigation_executability_gates",
        **own,
        field_id=field,
        season_id=f"s-{field}",
        machine_id=machine,
        irrigation_capability_digest=graph.capability_digest,
        commissioning_certification_digest=uuid.uuid4().hex * 2,
        execution_allowed=True,
        valid_until=now + dt.timedelta(days=30),
        blocking_reasons="[]",
        executability_digest=uuid.uuid4().hex * 2,
        snapshot="{}",
    )

    # The well's approved share of its aquifer over the days the plan touches.
    login = f"aquifer_approver_{uuid.uuid4().hex[:12]}"
    dbname = await admin.fetchval("SELECT current_database()")
    password = await _provision_approver_login(admin, login, dbname)
    try:
        approver = await asyncpg.connect(_with_credentials(ADMIN_DSN, login, password))
        try:
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            for day in range(3):
                start = midnight + dt.timedelta(days=day)
                await _insert_budget(
                    approver,
                    {"tenant": tenant, "source": water},
                    share="50000",
                    kind="approved",
                    aquifer="cert-fixture:schedule-readers",
                    authority="cert-fixture:no-real-authority",
                    version=f"v{day}",
                    valid_to=midnight + dt.timedelta(days=5),
                    period=(start, start + dt.timedelta(days=1)),
                )
        finally:
            await approver.close()
    finally:
        await _drop_approver_login(admin, login, dbname)


@asynccontextmanager
async def _stored_run(monkeypatch, recorded):
    """One schedule solved and stored by the real route for a field in its active season."""
    from api import irrigation_runtime_orchestrator

    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "off")
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "true")
    first_hour = _this_hour()
    monkeypatch.setattr(
        irrigation_runtime_orchestrator, "get_hourly_etc_product", partial(_hourly_etc, first_hour)
    )
    async with _Farm(monkeypatch) as farm:
        await farm.root_policy()
        field = await farm.watered_field(efficiency=recorded)
        await _well_chain(farm, field, first_hour)
        out = await farm.call(
            "POST",
            f"/api/v1/fields/{field}/irrigation/mpc/hourly-recommendation",
            {"horizon_hours": 24, "persist": True},
        )
        assert out.get("persistence_status") == "persisted" and out["actions"], out
        assert out["execution_allowed"] is False and out["recommendation_only"] is True
        assert out["horizon_start"] == first_hour.isoformat().replace("+00:00", "Z")
        assert all(dt.datetime.fromisoformat(a["hour"]) > first_hour for a in out["actions"])
        yield farm, field, out


async def _read_back(farm, field, digest):
    """What each reader makes of the stored schedule."""
    from api.routers.economics import load_stored_mpc_schedules
    from api.routers.internal_service import load_stored_engine_proposals

    async with farm.app_pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", farm.tenant)
        rows = await load_stored_mpc_schedules(conn, tenant_id=farm.tenant, digests=[digest])
        review = await load_stored_engine_proposals(conn, tenant_id=farm.tenant, field_id=field)
    costed = await farm.platform.post(
        "/api/v1/economics/feasibility",
        json={
            "area_ha": 1,
            "yield_t_per_ha": 2,
            "price_per_t": 100,
            "total_cost": 50,
            "lifecycle_scenario": _scenario_referencing(digest),
        },
    )
    return SimpleNamespace(rows=rows, proposals=review["proposals"], costed=costed)


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [80, None, 0.8], ids=["80-percent", "unknown", "a-fraction"])
async def test_hourly_volumes_are_what_the_pump_must_give(monkeypatch, recorded):
    """The solver's depths refill the root zone; its volumes and runtimes are pumped.

    56 ha at 42 L/s: a full hour pumps 151.2 m3, 0.27 mm. At 0.80 it stores 0.216 mm.
    """
    async with _stored_run(monkeypatch, recorded) as (farm, field, out):
        usable = recorded == 80
        efficiency = 0.8 if usable else 1.0
        for action in out["actions"]:
            pumped = action["irrigation_depth_mm"] * M3_PER_MM / efficiency
            assert action["irrigation_volume_m3"] == pytest.approx(pumped, rel=1e-4)
            assert action["runtime_minutes"] == pytest.approx(pumped / (FLOW_LPS * 0.06), rel=1e-4)
            assert action["irrigation_volume_m3"] <= FLOW_LPS * 3.6 + 1e-6
        named = [n for n in out["limitations"] if n.startswith("application_efficiency_")]
        problem = "unknown" if recorded is None else "implausible"
        assert [n.split(" ")[0] for n in named] == (
            [] if usable else [f"application_efficiency_{problem}"]
        )
        assert out["application"]["depth_basis"] == "net"
        stored = await farm.admin.fetchrow(
            "SELECT status, scheduled_volume_m3, payload::jsonb -> 'limitations' AS limitations"
            " FROM hourly_irrigation_mpc_schedules WHERE tenant_id=$1::uuid AND field_id=$2",
            farm.tenant,
            field,
        )
        assert float(stored["scheduled_volume_m3"]) == pytest.approx(out["scheduled_volume_m3"])
        assert stored["status"] == out["status"]
        assert usable or (stored["status"] == "degraded" and named[0][:30] in stored["limitations"])


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [80, 95, 100, None])
async def test_every_reader_accepts_the_schedule_the_route_stored(monkeypatch, caplog, recorded):
    """The stored depth is net and the volume pumped: the readers join them at the gross depth."""
    async with _stored_run(monkeypatch, recorded) as (farm, field, out):
        efficiency = 1.0 if recorded is None else recorded / 100
        net, pumped = out["scheduled_irrigation_mm"], out["scheduled_volume_m3"]
        assert pumped == pytest.approx(net / efficiency * M3_PER_MM, rel=1e-4)
        read = await _read_back(farm, field, out["schedule_digest"])

        assert list(read.rows) == [out["schedule_digest"]]
        assert read.rows[out["schedule_digest"]]["application"] == {
            "application_efficiency": None if recorded is None else efficiency,
            "depth_basis": "net",
            "volume_basis": "net" if recorded is None else "pumped",
            "gross_irrigation_mm": None
            if recorded is None
            else pytest.approx(net / efficiency, abs=1e-6),
        }

        [proposal] = read.proposals
        assert proposal["amounts"]["scheduled_volume_m3"] == pytest.approx(pumped)
        if recorded is None:
            assert "gross_irrigation_mm" not in proposal["amounts"]
        else:
            assert proposal["amounts"]["gross_irrigation_mm"] == pytest.approx(net / efficiency)
            assert proposal["units"]["gross_irrigation_mm"] == "mm"
            assert proposal["input_snapshot"]["application_efficiency"] == efficiency

        assert read.costed.status_code == 200, read.costed.text
        grid = read.costed.json()["lifecycle_scenario"]["options"][0]
        [period] = grid["quantity_provenance"]["derivation"]["periods"]
        assert period["simulated_water_m3"] == pytest.approx(pumped)
        storage = period["soil_storage_correction"]
        assert storage["implied_area_ha"] == pytest.approx(AREA_HA, rel=1e-5)
        # The cost is of the water pumped for the window's net demand, not of the net demand.
        assert storage["net_demand_water_m3"] == pytest.approx(
            storage["net_demand_mm"] / efficiency * M3_PER_MM, rel=1e-5
        )
        assert not [r for r in caplog.records if r.name == _LOG]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "seen"),
    [
        ("payload #- '{application}'", True),
        ("jsonb_set(payload, '{application}', 'null')", True),
        ("jsonb_set(payload, '{application,gross_irrigation_mm}', '9')", False),
        ("jsonb_set(payload, '{application,gross_irrigation_mm}', '\"9\"')", False),
        # The gross depth still fills the volume; it is no longer the net depth over 50 %.
        ("jsonb_set(payload, '{application,application_efficiency}', '0.5')", False),
        ("payload #- '{application,application_efficiency}'", False),
        # At 100 % the volume also fills the net depth: only the shape gives these away.
        ("jsonb_set(payload, '{application}', '\"net\"')", False),
        ("jsonb_set(payload, '{application}', '[]')", False),
        # The record names its bases: volumes called pumped need the gross depth, volumes called
        # net have none, and the scheduled depth is always net.
        ("jsonb_set(payload, '{application,gross_irrigation_mm}', 'null')", False),
        ("jsonb_set(payload, '{application,volume_basis}', '\"net\"')", False),
        ("jsonb_set(payload, '{application,depth_basis}', '\"gross\"')", False),
        ("payload #- '{application,volume_basis}'", False),
        ("payload #- '{application,depth_basis}'", False),
    ],
    ids=[
        "stored-before",
        "null",
        "another-depth",
        "text-depth",
        "another-efficiency",
        "no-efficiency",
        "text-application",
        "list-application",
        "pumped-without-gross",
        "net-with-gross",
        "gross-depth-basis",
        "no-volume-basis",
        "no-depth-basis",
    ],
)
async def test_an_older_row_still_reads_and_a_contradiction_is_hidden_and_logged(
    monkeypatch, caplog, change, seen
):
    """A row from before the change has net volumes; a row that contradicts itself is hidden."""
    async with _stored_run(monkeypatch, 100) as (farm, field, out):
        changed = await farm.admin.execute(
            f"UPDATE hourly_irrigation_mpc_schedules SET payload = {change}"  # noqa: S608
            " WHERE tenant_id = $1::uuid AND schedule_digest = $2",
            farm.tenant,
            out["schedule_digest"],
        )
        assert changed == "UPDATE 1"
        read = await _read_back(farm, field, out["schedule_digest"])
        assert (len(read.rows), len(read.proposals)) == ((1, 1) if seen else (0, 0))
        assert read.costed.status_code == (200 if seen else 422), read.costed.text
        logged = [r.getMessage() for r in caplog.records if r.name == _LOG]
        # Each of the three reads names the row; the answer says only that it is not stored.
        assert len(logged) == (0 if seen else 3), logged
        assert all(out["schedule_digest"] in line and farm.tenant in line for line in logged)
        assert seen or "no stored schedule" in read.costed.text


@pytest.mark.asyncio
async def test_a_failed_log_lookup_never_fails_the_read(monkeypatch, caplog):
    """The lookup only feeds the log: when it breaks, each reader answers as it did before."""
    from api import persisted_canonical_repositories as repositories

    async with _stored_run(monkeypatch, 80) as (farm, field, out):
        # Three parameters, as the real query, and an error raised inside PostgreSQL.
        monkeypatch.setattr(
            repositories,
            "_CONTRADICTING_SCHEDULES_SQL",
            "SELECT 1 / 0 AS schedule_digest WHERE $1::text IS NOT NULL"
            " AND ($2::text[] IS NULL OR true) AND ($3::text IS NULL OR true)",
        )
        digest = out["schedule_digest"]
        read = await _read_back(farm, field, digest)
        assert list(read.rows) == [digest]
        assert len(read.proposals) == 1
        assert read.costed.status_code == 200, read.costed.text

        unknown = await _read_back(farm, field, "f" * 64)
        assert unknown.rows == {}
        assert unknown.costed.status_code == 422, unknown.costed.text
        assert "no stored schedule" in unknown.costed.text
        assert any(
            "could not be looked up" in r.getMessage() for r in caplog.records if r.name == _LOG
        )

        # The caller's own transaction survives the failure.
        async with farm.app_pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", farm.tenant)
            await repositories.log_contradicting_schedules(
                conn, tenant_id=farm.tenant, field_id=field
            )
            assert await conn.fetchval("SELECT 1") == 1


@pytest.mark.asyncio
async def test_the_log_names_only_the_schedules_asked_for(monkeypatch, caplog):
    """Tenant, digest and field each narrow the lookup, even on a role that bypasses RLS."""
    from api.persisted_canonical_repositories import log_contradicting_schedules

    async with _stored_run(monkeypatch, 100) as (farm, field, out):
        digest = out["schedule_digest"]
        changed = await farm.admin.execute(
            "UPDATE hourly_irrigation_mpc_schedules"
            " SET payload = jsonb_set(payload, '{application,gross_irrigation_mm}', '9')"
            " WHERE tenant_id = $1::uuid AND schedule_digest = $2",
            farm.tenant,
            digest,
        )
        assert changed == "UPDATE 1"

        async def named(**scope) -> int:
            caplog.clear()
            await log_contradicting_schedules(farm.admin, **{"tenant_id": farm.tenant, **scope})
            return len([r for r in caplog.records if r.name == _LOG])

        assert await named(digests=[digest]) == 1
        assert await named(field_id=field) == 1
        assert await named(digests=["f" * 64]) == 0
        assert await named(field_id="another-field") == 0
        assert await named(digests=[digest], tenant_id=str(uuid.uuid4())) == 0
