"""Owner-bound graph publication through real v168–v176/v214 PostgreSQL policies."""

import copy
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from api import persisted_canonical_repositories as repo
from api import platform_runtime
from api.canonical_energy_microgrid_capability import STANDARD_PRODUCT_VERSION
from api.canonical_hydraulic_capability import PRODUCT_VERSION as HYDRAULIC_VERSION
from api.canonical_irrigation_capability_graph import irrigation_capability_graph_to_mpc_constraints
from api.irrigation_runtime_orchestrator import _latest_capability_graph
from api.persisted_canonical_repositories import (
    CapabilityInputsUnavailable,
    load_certified_energy_loads,
    publish_irrigation_capability_graph,
    revalidate_persisted_irrigation_graph,
)
from api.routers import irrigation_engineering
from fastapi import FastAPI
from fastapi.routing import APIRoute
from test_canonical_energy_microgrid_capability import _synthetic_solar_grid
from test_canonical_irrigation_capability_graph import (
    _controller,
    _hydraulic,
    _machine,
    _sprinkler,
    _well,
)

_DSN = os.getenv("IRRIGATION_CAPABILITY_DISPOSABLE_PG_DSN")
_REQUIRED = os.getenv("IRRIGATION_CAPABILITY_PUBLICATION_CERTIFICATION_REQUIRED") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.skipif(
        not _DSN and not _REQUIRED, reason="requires a disposable PostgreSQL instance"
    ),
]


@pytest.mark.asyncio
async def test_owner_bound_publication_and_rls(monkeypatch):
    if not _DSN:
        pytest.fail("IRRIGATION_CAPABILITY_DISPOSABLE_PG_DSN is required for certification")
    schema = "graph_" + uuid4().hex
    role = schema + "_app"
    password = uuid4().hex + uuid4().hex
    db = await asyncpg.connect(_DSN)
    try:
        await db.execute(f"CREATE SCHEMA {schema}")
        await db.execute(
            f"CREATE ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT PASSWORD '{password}'"
        )
        await db.execute(f"SET search_path TO {schema}, public")
        # Field and season are pre-existing platform dependencies. The irrigation
        # tables, foreign keys and RLS policies below come from their migrations.
        await db.execute("""
            CREATE TABLE fields (field_id text PRIMARY KEY, tenant_id uuid, farm_id text);
            CREATE TABLE seasons (season_id text PRIMARY KEY, tenant_id uuid, field_id text, status text)
        """)
        root = Path(__file__).resolve().parents[1] / "migrations"
        for version in (168, 170, 171, 172, 173, 174, 175, 176, 214):
            await db.execute(next(root.glob(f"v{version}_*.sql")).read_text(encoding="utf-8"))
        await db.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        await db.execute(f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA {schema} TO {role}")

        tenant, foreign_tenant, project, wrong_project = (uuid4() for _ in range(4))
        water, well, pump, machine, controller, package, energy, pump_load, machine_load = (
            uuid4() for _ in range(9)
        )
        await db.execute("INSERT INTO fields VALUES ('field', $1, 'farm')", tenant)
        await db.execute("INSERT INTO seasons VALUES ('season', $1, 'field', 'active')", tenant)
        for project_id in (project, wrong_project):
            await db.execute(
                "INSERT INTO irrigation_projects(id,tenant_id,field_id,season_id,name) "
                "VALUES ($1,$2,'field','season','project')",
                project_id,
                tenant,
            )
        await db.execute(
            "INSERT INTO irrigation_water_sources(id,tenant_id,project_id,source_type,name) "
            "VALUES ($1,$2,$3,'well','water')",
            water,
            tenant,
            project,
        )
        await db.execute(
            "INSERT INTO irrigation_wells(id,tenant_id,water_source_id,name) VALUES ($1,$2,$3,'well')",
            well,
            tenant,
            water,
        )
        await db.execute(
            "INSERT INTO irrigation_pumps(id,tenant_id,project_id,water_source_id,well_id,name,pump_type) "
            "VALUES ($1,$2,$3,$4,$5,'pump','submersible')",
            pump,
            tenant,
            project,
            water,
            well,
        )
        await db.execute(
            "INSERT INTO irrigation_machines(id,tenant_id,project_id,field_id,name,machine_type) "
            "VALUES ($1,$2,$3,'field','machine','center_pivot')",
            machine,
            tenant,
            project,
        )
        await db.execute(
            "INSERT INTO irrigation_controllers(id,tenant_id,project_id,machine_id,name,provider) "
            "VALUES ($1,$2,$3,$4,'controller','synthetic')",
            controller,
            tenant,
            project,
            machine,
        )
        await db.execute(
            "INSERT INTO irrigation_sprinkler_packages(id,tenant_id,machine_id,name,application_mode,"
            "tested_peak_application_mm_h,test_quality) VALUES ($1,$2,$3,'package','spray',10,'certified')",
            package,
            tenant,
            machine,
        )
        await db.execute(
            "INSERT INTO irrigation_energy_systems(id,tenant_id,project_id,name,system_type) "
            "VALUES ($1,$2,$3,'energy','solar_grid_hybrid')",
            energy,
            tenant,
            project,
        )
        await db.executemany(
            "INSERT INTO irrigation_energy_loads(id,tenant_id,energy_system_id,asset_id,load_type,"
            "rated_kw,starting_kva,priority,certification_status,evidence_digest) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'certified',$9)",
            [
                (pump_load, tenant, energy, pump, "main_pump", 50, 60, 1, "a" * 64),
                (machine_load, tenant, energy, machine, "pivot_drive", 8, 10, 2, "b" * 64),
            ],
        )
        await db.execute(
            "INSERT INTO field_irrigation_source_assignments(tenant_id,field_id,water_source_id) "
            "VALUES ($1,'field',$2)",
            tenant,
            water,
        )
        now = datetime.now(UTC)
        owner = {"tenant_id": str(tenant), "project_id": str(project)}
        first_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        async with db.transaction():
            await db.execute(f"SET LOCAL ROLE {role}")
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
            energy_payload = await _synthetic_solar_grid(db, tenant, project, energy, first_hour, 2)
            # What was read stays as read until this publication ends.
            other = await asyncpg.connect(
                _DSN, server_settings={"search_path": f"{schema}, public", "lock_timeout": "300ms"}
            )
            try:
                for change in (
                    "UPDATE irrigation_energy_loads SET rated_kw=rated_kw",
                    "UPDATE irrigation_energy_systems SET name=name",
                ):
                    with pytest.raises(asyncpg.LockNotAvailableError):
                        await other.execute(change)
            finally:
                await other.close()
            # R07: another restricted owner connection must not lock a load for
            # modification while its certified inputs are being consumed.
            peer = await asyncpg.connect(
                _DSN,
                user=role,
                password=password,
                server_settings={"search_path": f"{schema}, public"},
            )
            try:
                with pytest.raises(asyncpg.LockNotAvailableError):
                    async with peer.transaction():
                        await peer.execute(
                            "SELECT set_config('app.current_tenant',$1,true)", str(tenant)
                        )
                        await peer.fetchval(
                            "SELECT id FROM irrigation_energy_loads WHERE id=$1 FOR UPDATE NOWAIT",
                            pump_load,
                        )
            finally:
                await peer.close()
            with pytest.raises(CapabilityInputsUnavailable):
                await _synthetic_solar_grid(db, tenant, wrong_project, energy, first_hour, 2)
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(foreign_tenant))
            with pytest.raises(CapabilityInputsUnavailable):
                await _synthetic_solar_grid(db, tenant, project, energy, first_hour, 2)
        # Positive control: the same lock succeeds after the producer transaction
        # ends, so a missing row or inaccessible tenant cannot explain the refusal.
        peer = await asyncpg.connect(
            _DSN,
            user=role,
            password=password,
            server_settings={"search_path": f"{schema}, public"},
        )
        try:
            async with peer.transaction():
                await peer.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
                assert (
                    await peer.fetchval(
                        "SELECT id FROM irrigation_energy_loads WHERE id=$1 FOR UPDATE NOWAIT",
                        pump_load,
                    )
                    == pump_load
                )
        finally:
            await peer.close()

        # R01: check the certified-load reader itself, before any product digest
        # comparison can mask the missing-evidence rejection.
        async with db.transaction():
            await db.execute(f"SET LOCAL ROLE {role}")
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
            scope = dict(tenant_id=tenant, project_id=project, energy_system_id=energy)
            assert len(await load_certified_energy_loads(db, **scope)) == 2
            assert (
                await db.execute(
                    "UPDATE irrigation_energy_loads SET evidence_digest=NULL WHERE id=$1",
                    machine_load,
                )
                == "UPDATE 1"
            )
            with pytest.raises(CapabilityInputsUnavailable):
                await load_certified_energy_loads(db, **scope)
            await db.execute(
                "UPDATE irrigation_energy_loads SET evidence_digest=$1 WHERE id=$2",
                "b" * 64,
                machine_load,
            )
            assert len(await load_certified_energy_loads(db, **scope)) == 2
        rows = [
            (
                "well",
                {"well_id": well, "water_source_id": water, "effective_at": now},
                _well(**owner, well_id=str(well), water_source_id=str(water)),
            ),
            (
                "hydraulic",
                {"well_id": well, "pump_id": pump, "target_asset_id": str(machine)},
                _hydraulic(
                    **owner, well_id=str(well), pump_id=str(pump), target_asset_id=str(machine)
                ),
            ),
            (
                "irrigation_machine",
                {"machine_id": machine},
                _machine(**owner, machine_id=str(machine)),
            ),
            (
                "sprinkler_runoff",
                {"machine_id": machine, "package_id": package},
                _sprinkler(**owner, machine_id=str(machine), package_id=str(package)),
            ),
            (
                "energy",
                {"energy_system_id": energy},
                energy_payload,
            ),
        ]
        for table, keys, payload in rows:
            values = {
                "capability_id": table,
                "tenant_id": tenant,
                "project_id": project,
                "status": "verified",
                "operational_eligible": True,
                "capability_digest": payload["capability_digest"],
                "payload": json.dumps(payload),
                **keys,
            }
            await db.execute(
                f"INSERT INTO canonical_{table}_capabilities ({', '.join(values)}) VALUES "
                f"({', '.join(f'${i}' for i in range(1, len(values) + 1))})",
                *values.values(),
            )
        snapshot = _controller(
            tenant_id=str(tenant),
            controller_id=str(controller),
            machine_id=str(machine),
            last_observed_at=now.isoformat(),
            telemetry_digest="1" * 64,
        )
        await db.execute(
            "INSERT INTO canonical_controller_capabilities(tenant_id,controller_id,machine_id,"
            "status,operational_eligible,snapshot,capability_digest) "
            "VALUES ($1,$2,$3,'verified',true,$4,$5)",
            tenant,
            controller,
            machine,
            json.dumps(snapshot),
            snapshot["capability_digest"],
        )
        await db.execute(
            "INSERT INTO irrigation_controller_telemetry(tenant_id,controller_id,machine_id,"
            "sequence_number,observed_at,received_at,source_message_id,normalized_payload,payload_digest) "
            "VALUES ($1,$2,$3,1,$4,$4,'event','{}',$5)",
            tenant,
            controller,
            machine,
            now,
            "1" * 64,
        )
        assets = dict(
            machine_id=machine,
            pump_id=pump,
            controller_id=controller,
            package_id=package,
            energy_system_id=energy,
        )
        # Use the actual runtime tenant transaction and a real restricted login.
        # This reduced migration fixture does not include v287; farm-scope
        # enforcement and JWT verification require the separate full-stack proof.
        monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "off")
        app = FastAPI()
        app.include_router(irrigation_engineering.router)
        endpoint = next(
            route
            for route in app.routes
            if isinstance(route, APIRoute) and route.name == "publish_capability_graph"
        )
        user = SimpleNamespace(tenant_id=tenant, user_id=uuid4(), role="owner")
        app.dependency_overrides[endpoint.dependant.dependencies[0].call] = lambda: user
        prefix = "/api/v1/irrigation/engineering/projects"
        body = {key: str(value) for key, value in assets.items()}
        pool = await asyncpg.create_pool(
            _DSN,
            user=role,
            password=password,
            server_settings={"search_path": f"{schema}, public"},
            min_size=1,
            max_size=1,
        )
        previous_pool = platform_runtime._DB_POOL
        platform_runtime._DB_POOL = pool
        try:
            async with pool.acquire() as conn:
                assert await conn.fetchval("SELECT current_user") == role
                assert not await conn.fetchval(
                    "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                denied = await client.post(f"{prefix}/{wrong_project}/capability-graph", json=body)
                assert denied.status_code == 404
                published = await client.post(f"{prefix}/{project}/capability-graph", json=body)
                assert published.status_code == 200, published.text
                user.tenant_id = foreign_tenant
                denied = await client.post(f"{prefix}/{project}/capability-graph", json=body)
                assert denied.status_code == 404
                user.tenant_id = tenant
            async with pool.acquire() as conn:
                assert not await conn.fetchval("SELECT current_setting('app.current_tenant', true)")
        finally:
            platform_runtime._DB_POOL = previous_pool
            await pool.close()

        async with db.transaction():
            await db.execute(f"SET LOCAL ROLE {role}")
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
            assert not await db.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            graph = published.json()
            assert graph["operational_eligible"], graph["blocking_reasons"]
            windows = graph["hourly_operating_windows"]
            assert [item["operational"] for item in windows] == [False, True]
            assert windows[0]["reason_codes"] == ["REQUIRED_ENERGY_LOAD_NOT_PERMITTED"]
            assert windows[0]["permitted_load_ids"] == [str(pump_load)]
            assert set(windows[1]["permitted_load_ids"]) == {str(pump_load), str(machine_load)}
            assert (
                graph["evidence"]["energy_capability_digest"] == energy_payload["capability_digest"]
            )
            assert (
                await db.fetchval(
                    "SELECT capability_digest FROM canonical_irrigation_capability_graphs"
                )
                == graph["capability_digest"]
            )
            persisted = await _latest_capability_graph(db, field_id="field", season_id="season")
            assert persisted["capability_digest"] == graph["capability_digest"]
            assert graph["evidence"]["well_water_source_id"] == str(water)
            assert graph["evidence"]["sprinkler_package_id"] == str(package)
            assert persisted["evidence"] == graph["evidence"]
            constraints = irrigation_capability_graph_to_mpc_constraints(persisted)
            assert constraints["status"] == "available"
            assert constraints["hourly_operating_windows"] == [windows[1]]
            assert constraints["irrigation_capability_digest"] == graph["capability_digest"]

            async def current(digest):
                return await revalidate_persisted_irrigation_graph(
                    db,
                    tenant_id=str(tenant),
                    field_id="field",
                    season_id="season",
                    capability_digest=digest,
                )

            assert await current(graph["capability_digest"])

            assert persisted["evidence"]["energy_product_version"] == STANDARD_PRODUCT_VERSION
            # A matching load ID does not authorize an old or edited energy snapshot.
            for modified in (
                {**energy_payload, "product_version": "energy-microgrid-capability/1.0.0"},
                {**energy_payload, "hourly_envelopes": energy_payload["hourly_envelopes"][1:]},
            ):
                await db.execute(
                    "UPDATE canonical_energy_capabilities SET payload=$1",
                    json.dumps(modified),
                )
                assert not await current(graph["capability_digest"])
                with pytest.raises(CapabilityInputsUnavailable):
                    await publish_irrigation_capability_graph(
                        db, tenant_id=str(tenant), project_id=project, **assets
                    )
            await db.execute(
                "UPDATE canonical_energy_capabilities SET payload=$1",
                json.dumps(energy_payload),
            )
            for rated, evidence in [(80, "b" * 64), (8, "f" * 64), (8, None)]:
                await db.execute(
                    "UPDATE irrigation_energy_loads SET rated_kw=$1,evidence_digest=$2 WHERE id=$3",
                    rated,
                    evidence,
                    machine_load,
                )
                assert not await current(graph["capability_digest"])
                with pytest.raises(CapabilityInputsUnavailable):
                    await publish_irrigation_capability_graph(
                        db, tenant_id=str(tenant), project_id=project, **assets
                    )
            with pytest.raises(CapabilityInputsUnavailable):  # a load without its evidence
                await _synthetic_solar_grid(db, tenant, project, energy, first_hour, 2)
            await db.execute(
                "UPDATE irrigation_energy_loads SET rated_kw=8, evidence_digest=$1 WHERE id=$2",
                "b" * 64,
                machine_load,
            )
            assert await current(graph["capability_digest"])

            # The energy product answers for every certified load of its source, not this field's.
            async def store_energy(payload):
                await db.execute(
                    "UPDATE canonical_energy_capabilities SET payload=$1,capability_digest=$2",
                    json.dumps(payload),
                    payload["capability_digest"],
                )

            async def publish():
                return await publish_irrigation_capability_graph(
                    db, tenant_id=str(tenant), project_id=project, **assets
                )

            neighbour = uuid4()
            await db.execute(
                "INSERT INTO irrigation_energy_loads(id,tenant_id,energy_system_id,asset_id,"
                "load_type,rated_kw,starting_kva,priority,certification_status,evidence_digest) "
                "VALUES ($1,$2,$3,$4,'booster_pump',80,90,3,'reviewed',$5)",
                neighbour,
                tenant,
                energy,
                uuid4(),
                "c" * 64,
            )
            assert await current(graph["capability_digest"]), "it is not certified yet"
            certify = "UPDATE irrigation_energy_loads SET certification_status=$1 WHERE id=$2"
            await db.execute(certify, "certified", neighbour)
            assert not await current(graph["capability_digest"])
            await store_energy(
                await _synthetic_solar_grid(db, tenant, project, energy, first_hour, 2)
            )
            # This field needs its own two loads; the neighbour's has no room and stops nothing.
            beside = await publish()
            assert [item["operational"] for item in beside.hourly_operating_windows] == [
                False,
                True,
            ]
            await db.execute(certify, "superseded", machine_load)
            await store_energy(
                await _synthetic_solar_grid(db, tenant, project, energy, first_hour, 2)
            )
            with pytest.raises(CapabilityInputsUnavailable):  # no certified drive for this pivot
                await publish()
            await db.execute(certify, "certified", machine_load)
            await db.execute(certify, "rejected", neighbour)
            await db.execute(
                "UPDATE canonical_irrigation_capability_graphs "
                "SET created_at=created_at - interval '1 day' WHERE capability_digest=$1",
                beside.capability_digest,
            )
            await store_energy(energy_payload)
            assert await current(graph["capability_digest"])

            async def set_hydraulic_version(version):
                await db.execute(
                    "UPDATE canonical_hydraulic_capabilities "
                    "SET payload=jsonb_set(payload, '{product_version}', to_jsonb($1::text)) "
                    "WHERE capability_id = 'hydraulic'",
                    version,
                )

            assert persisted["evidence"]["hydraulic_product_version"] == HYDRAULIC_VERSION
            await set_hydraulic_version("hydraulic-capability/1.0.0")
            assert not await current(graph["capability_digest"])
            await set_hydraulic_version(HYDRAULIC_VERSION)
            assert await current(graph["capability_digest"])
            # A second valid publication supersedes the first even with identical sources.
            newer = await publish_irrigation_capability_graph(
                db, tenant_id=str(tenant), project_id=project, **assets
            )
            assert newer.operational_eligible
            assert newer.capability_digest != graph["capability_digest"]
            await db.execute(
                "UPDATE canonical_irrigation_capability_graphs "
                "SET created_at=clock_timestamp() WHERE capability_digest=$1",
                newer.capability_digest,
            )
            assert not await current(graph["capability_digest"])
            assert await current(newer.capability_digest)
            # Keep an older, usable snapshot in the same owner scope. The newer
            # future-effective row must block publication instead of falling back.
            await db.execute(
                """
                INSERT INTO canonical_well_capabilities (
                    capability_id, tenant_id, project_id, water_source_id, well_id,
                    effective_at, status, operational_eligible, capability_digest, payload, created_at
                )
                SELECT 'older-well', tenant_id, project_id, water_source_id, well_id,
                    effective_at - interval '1 day', status, operational_eligible, $1::text,
                    jsonb_set(payload, '{capability_digest}', to_jsonb($1::text)),
                    created_at - interval '1 day'
                FROM canonical_well_capabilities WHERE capability_id = 'well'
                """,
                "7" * 64,
            )
            await db.execute(
                "UPDATE canonical_well_capabilities SET effective_at = now() + interval '1 day' "
                "WHERE capability_id = 'well'"
            )
            assert not await current(newer.capability_digest)
            with pytest.raises(CapabilityInputsUnavailable):
                await publish_irrigation_capability_graph(
                    db, tenant_id=str(tenant), project_id=project, **assets
                )
            assert (
                await db.fetchval("SELECT count(*) FROM canonical_irrigation_capability_graphs")
                == 3
            )
            await db.execute(
                "UPDATE canonical_well_capabilities SET effective_at=$1 WHERE capability_id = 'well'",
                now,
            )
            assert await current(newer.capability_digest)
            await db.execute(
                "UPDATE irrigation_controller_telemetry SET payload_digest=$1", "2" * 64
            )
            assert not await current(newer.capability_digest)
            blocked = await publish_irrigation_capability_graph(
                db, tenant_id=str(tenant), project_id=project, **assets
            )
            assert "CONTROLLER::CONTROLLER_TELEMETRY_STALE" in blocked.blocking_reasons

            await db.execute(
                "UPDATE canonical_irrigation_machine_capabilities "
                "SET payload=jsonb_set(payload, '{project_id}', to_jsonb($1::text))",
                str(wrong_project),
            )
            with pytest.raises(CapabilityInputsUnavailable):
                await publish_irrigation_capability_graph(
                    db, tenant_id=str(tenant), project_id=project, **assets
                )
            assert (
                await db.fetchval("SELECT count(*) FROM canonical_irrigation_capability_graphs")
                == 4
            )
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(foreign_tenant))
            assert not await current(newer.capability_digest)
            assert (
                await db.fetchval("SELECT count(*) FROM canonical_irrigation_capability_graphs")
                == 0
            )
            with pytest.raises(CapabilityInputsUnavailable):
                await publish_irrigation_capability_graph(
                    db, tenant_id=str(tenant), project_id=project, **assets
                )
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
            await _assert_shared_recommendation_revalidation(db, monkeypatch, blocked, newer)
    finally:
        await db.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}")
        await db.close()


async def _assert_shared_recommendation_revalidation(db, monkeypatch, blocked, newer):
    """Use migrated graph rows and the restricted connection for newest/stale readback."""
    blocker = "GRAPH_ENERGY::battery_shared_allocation_required"
    payload = {**blocked.to_dict(), "blocking_reasons": [blocker]}
    digest = payload["capability_digest"]
    current = copy.deepcopy(payload)
    calls = []

    async def resolve(conn, **kwargs):
        assert conn is db
        calls.append(kwargs)
        return SimpleNamespace(
            status=current["status"],
            operational_eligible=current["operational_eligible"],
            blocking_reasons=current["blocking_reasons"],
            evidence=current["evidence"],
            to_dict=lambda: current,
        ), current_well

    current_well = await db.fetchval(
        "SELECT well_id FROM canonical_irrigation_capability_graphs WHERE capability_digest=$1",
        digest,
    )
    monkeypatch.setattr(repo, "_resolve_irrigation_capability_graph", resolve)

    async def store_snapshot(snapshot_digest, facts):
        assert (
            await db.execute(
                """UPDATE canonical_irrigation_capability_graphs
               SET status='blocked', operational_eligible=false, payload=$2::jsonb,
                   created_at=clock_timestamp()
               WHERE capability_digest=$1""",
                snapshot_digest,
                json.dumps({**facts, "capability_digest": snapshot_digest}),
            )
            == "UPDATE 1"
        )

    async def validate(snapshot_digest=digest, recommend=True):
        return await revalidate_persisted_irrigation_graph(
            db,
            tenant_id=payload["tenant_id"],
            field_id=payload["field_id"],
            season_id=payload["season_id"],
            capability_digest=snapshot_digest,
            recommendation_only_shared_battery=recommend,
        )

    await store_snapshot(digest, payload)
    assert not await validate(recommend=False)
    assert not calls
    assert await validate()
    current["generated_at"] = "new-generated"
    current["capability_digest"] = "f" * 64
    assert await validate()  # Publication-time fields intentionally ignored.
    current["blocking_reasons"].append("SECOND_BLOCKER")
    assert not await validate()
    current["blocking_reasons"] = [blocker]
    current["maximum_flow_lps"] += 1
    assert not await validate()  # Stable fact drift.
    current["maximum_flow_lps"] = payload["maximum_flow_lps"]
    await store_snapshot(digest, {**payload, "blocking_reasons": [blocker, "SECOND_BLOCKER"]})
    assert not await validate()
    await store_snapshot(digest, payload)
    assert await validate()
    await store_snapshot(newer.capability_digest, payload)
    assert await validate(newer.capability_digest)
    before = len(calls)
    assert not await validate()
    assert len(calls) == before  # The newer snapshot does not fall back to an older digest.
