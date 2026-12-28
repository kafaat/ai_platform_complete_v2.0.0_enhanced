"""R-H7: soil P1/P2/P3 stores decode jsonb as asyncpg actually returns it — on a migrated PG.

asyncpg returns ``jsonb`` as ``str`` (the soil service registers no codec). ``dict(row["payload"])``
on that string raised ``ValueError``: most P1/P2/P3 endpoints answered 500, and
``/hydraulic-profile/rebuild`` always did (it also handed the stored snapshot, a dict, to a builder
that reads attributes). Observation values reached the composed profile as ``"0.31"`` instead of
``0.31``, so the pedotransfer-free hydraulic layer saw no measured field capacity at all.

Real soil-service code on a real pool; the schema is the manifest's. Integration job
(``TEST_DATABASE_URL``); skipped, and saying so, without a reachable migrated database.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import secrets
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests_v9.service_module import load_service_main
from tests_v9.test_agronomic_settings_live_pg import farm_of, store

pytestmark = [pytest.mark.integration, pytest.mark.slow]

asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
SOIL = ROOT / "services" / "soil-service"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
TOKEN = secrets.token_hex(20)
_SOIL_MODULES = (
    "main",
    "router_registry",
    "routers",
    "soil_store",
    "seed_placement",
    "p1_store",
    "p2_store",
    "p3_store",
    "p1_products",
    "profile_composer",
    "jsonb_values",
)


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.soil_hydraulic_profiles')") is None:
            return "schema not migrated (soil_hydraulic_profiles missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _owned(name: str) -> bool:
    return any(name == n or name.startswith(n + ".") for n in _SOIL_MODULES)


@pytest.fixture(scope="module")
def soil():
    """The soil service's own import graph, isolated and restored afterwards."""
    previous = {k: v for k, v in sys.modules.items() if _owned(k)}
    for key in previous:
        del sys.modules[key]
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.syspath_prepend(str(SOIL))
            mp.setenv("DATABASE_URL", "")
            mp.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
            main = load_service_main(str(SOIL), required_attrs=("_REQ_TENANT", "_pool"))
            yield {
                "main": main,
                "soil_store": importlib.import_module("soil_store"),
                "p1_store": importlib.import_module("p1_store"),
                "p2_store": importlib.import_module("p2_store"),
                "p3_store": importlib.import_module("p3_store"),
                "p1_router": importlib.import_module("routers.p1_products"),
            }
    finally:
        for key in [k for k in sys.modules if _owned(k)]:
            del sys.modules[key]
        sys.modules.update(previous)


def _observation(tenant: str, field_id: str, prop: str, value: float, unit: str):
    from shared.contracts.soil import SoilObservation

    return SoilObservation(
        tenant_id=tenant,
        field_id=field_id,
        property=prop,
        value=value,
        unit=unit,
        depth_from_cm=0,
        depth_to_cm=30,
        observed_at=datetime.now(UTC),
        source_type="laboratory",
        source_id=f"lab-{prop}",
        idempotency_key=f"hb-{uuid.uuid4().hex}",
    )


def _run(case):
    async def body():
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3)
        tenant, field_id = str(uuid.uuid4()), f"hb-soil-{uuid.uuid4().hex[:10]}"
        try:
            await case(pool, tenant, field_id)
        finally:
            # Observation writes enqueue a projection job for the field. The database is shared
            # with the other integration tests, and the projection worker's claim takes the
            # oldest pending job of any tenant, so a job left here is claimed in place of the
            # one a later test inserted (test_soil_p6_runtime_integration).
            try:
                async with pool.acquire() as conn, conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                    await conn.execute(
                        """DELETE FROM soil_profile_projection_jobs
                           WHERE tenant_id=$1::uuid AND field_id=$2""",
                        tenant,
                        field_id,
                    )
            finally:
                await pool.close()

    asyncio.run(body())


def test_hydraulic_rebuild_returns_the_stored_profile_built_from_numeric_values(soil, monkeypatch):
    main, soil_store, p1_store = soil["main"], soil["soil_store"], soil["p1_store"]

    async def case(pool, tenant, field_id):
        for prop, value, unit in (
            ("field_capacity", 0.31, "m3/m3"),
            ("wilting_point", 0.12, "m3/m3"),
            ("bulk_density", 1.35, "g/cm3"),
        ):
            await soil_store.persist_observation(
                pool, _observation(tenant, field_id, prop, value, unit)
            )
        snapshot = await soil_store.rebuild_snapshot_locked(
            pool, tenant_id=tenant, field_id=field_id
        )
        assert snapshot.layers[0].properties["field_capacity"].value == 0.31

        listed = await soil_store.list_observations(pool, tenant_id=tenant, field_id=field_id)
        assert {r["property"]: r["value_json"] for r in listed}["wilting_point"] == 0.12

        monkeypatch.setattr(main, "_pool", pool)
        token = main._REQ_TENANT.set(tenant)
        try:
            out = await soil["p1_router"].rebuild_hydraulic(field_id, x_agent_token=TOKEN)
        finally:
            main._REQ_TENANT.reset(token)
        assert isinstance(out, dict), type(out)
        layer = out["layers"][0]
        assert layer["field_capacity"]["value"] == 0.31
        assert layer["field_capacity"]["origin"] == "measured"
        latest = await p1_store.get_latest(
            pool, tenant, "soil_hydraulic_profiles", "field_id", field_id
        )
        assert latest == out

    _run(case)


def test_the_farms_accepted_difference_settles_two_probes_of_one_depth(soil):
    """ADR-0064: read with the observations, for the farm the field is on and no other."""
    from shared.contracts.soil import SoilObservation

    soil_store = soil["soil_store"]

    async def case(pool, tenant, field_id):
        async with soil_store.tenant_transaction(pool, tenant) as conn:
            await conn.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field_id,
                tenant,
            )
        for probe, value in (("one", 21.0), ("two", 24.0)):
            made = _observation(tenant, field_id, "soil_moisture", value, "%")
            made = made.model_dump() | {"source_type": "sensor", "source_id": probe}
            await soil_store.persist_observation(pool, SoilObservation.model_validate(made))

        async def accept(value, on=None):
            async with soil_store.tenant_transaction(pool, tenant) as conn:
                farm = on or await farm_of(conn, tenant, field_id)
                await store(conn, tenant, farm, "soil_moisture_accepted_difference", value)

        async def disputed():
            snapshot = await soil_store.rebuild_snapshot_locked(
                pool, tenant_id=tenant, field_id=field_id
            )
            (conflict,) = snapshot.conflicts
            return conflict["simultaneous"]

        by = {"decided_by": "Dr A., report 12"}
        assert await disputed()
        await accept({"value": 5, **by}, on="fm-another")
        assert await disputed(), "another farm's setting, and the field is on none"
        for value, settled in (
            ({"value": 3, **by}, True),
            ({"value": 2, **by}, False),
            ({"value": 900, **by}, False),  # not a value the route would store
            ({}, False),
        ):
            await accept(value)
            assert await disputed() is not settled, value
        async with soil_store.tenant_transaction(pool, tenant) as conn:
            for table in ("settings", "fields", "farms"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant)  # noqa: S608

    _run(case)


def test_p2_and_p3_products_round_trip_as_objects(soil):
    p2_store, p3_store = soil["p2_store"], soil["p3_store"]

    async def case(pool, tenant, field_id):
        payload = {"product": "texture", "sand_pct": 55.0, "layers": [{"depth_cm": 30}]}
        product_id = f"tx-{uuid.uuid4().hex[:10]}"
        saved = await p2_store.save_product(
            pool,
            table="soil_texture_products",
            id_column="texture_product_id",
            product_id=product_id,
            tenant_id=tenant,
            field_id=field_id,
            product_type="texture",
            version="v1",
            geometry_hash="g" * 16,
            payload=payload,
        )
        # The v26 soil delivery stamps the server-owned processing revision and returns the
        # stored product id; the stored jsonb still comes back as an object.
        expected = payload | {
            "provenance": {"processing_revision": "texture-fractions-v2"},
            "product_id": product_id,
        }
        assert saved == expected
        assert (
            await p2_store.get_latest(
                pool, table="soil_texture_products", tenant_id=tenant, field_id=field_id
            )
            == expected
        )

        drainage_id = f"dr-{uuid.uuid4().hex[:10]}"
        p3_payload = {"drainage_need": "moderate", "score": 0.4, "product_id": drainage_id}
        saved3 = await p3_store.save(
            pool,
            table="soil_drainage_assessments",
            id_column="drainage_assessment_id",
            product_id=drainage_id,
            tenant_id=tenant,
            field_id=field_id,
            product_type="drainage",
            version="v1",
            identity_hash="h" * 16,
            payload=p3_payload,
        )
        assert saved3 == p3_payload
        assert (
            await p3_store.latest(
                pool, table="soil_drainage_assessments", tenant_id=tenant, field_id=field_id
            )
            == p3_payload
        )

    _run(case)


@pytest.mark.parametrize(
    ("table", "column", "key"),
    [
        ("soil_visual_observations", "visual_observation_id", "visual_observation_id"),
        ("soil_analog_products", "analog_product_id", "product_id"),
        ("soil_drainage_assessments", "drainage_assessment_id", "product_id"),
        ("soil_reclamation_assessments", "reclamation_assessment_id", "product_id"),
        ("soil_reclamation_economics", "economics_product_id", "product_id"),
    ],
)
def test_p3_replay_preserves_persisted_identity(soil, table, column, key):
    store = soil["p3_store"]

    async def case(pool, tenant, field_id):
        other = str(uuid.uuid4())
        original, replay, other_id = (uuid.uuid4().hex for _ in range(3))

        async def save(owner, product_id, score):
            return await store.save(
                pool,
                table=table,
                id_column=column,
                product_id=product_id,
                tenant_id=owner,
                field_id=field_id,
                product_type="identity-witness",
                version="v1",
                identity_hash="same",
                payload={key: product_id, "score": score},
            )

        try:
            assert await save(tenant, original, 1) == {key: original, "score": 1}
            assert await save(tenant, replay, 2) == {key: original, "score": 2}
            assert await save(other, other_id, 3) == {key: other_id, "score": 3}
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant)
                row = await conn.fetchrow(
                    f"SELECT {column}, payload->>$3 AS payload_id FROM {table} "
                    "WHERE tenant_id=$1 AND field_id=$2",
                    tenant,
                    field_id,
                    key,
                )
                assert row[column] == row["payload_id"] == original
                # Simulate the legacy inconsistent JSON without changing its primary key.
                await conn.execute(
                    f"UPDATE {table} SET payload=jsonb_set(payload,ARRAY[$3::text],to_jsonb($4::text)) "
                    "WHERE tenant_id=$1 AND field_id=$2",
                    tenant,
                    field_id,
                    key,
                    replay,
                )
            assert await store.latest(pool, table=table, tenant_id=tenant, field_id=field_id) == {
                key: original,
                "score": 2,
            }
            assert await store.latest(pool, table=table, tenant_id=other, field_id=field_id) == {
                key: other_id,
                "score": 3,
            }
        finally:
            for owner in (tenant, other):
                async with pool.acquire() as conn, conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", owner)
                    await conn.execute(
                        f"DELETE FROM {table} WHERE tenant_id=$1 AND field_id=$2", owner, field_id
                    )

    _run(case)


def test_a_season_of_sensor_rows_does_not_push_a_laboratory_reading_out_of_the_profile(soil):
    """One page of the newest 5,000 rows held both: a sensor's months emptied it of the older
    laboratory readings, and a critical salinity left the profile without anyone answering it."""
    store = soil["soil_store"]

    async def case(pool, tenant, field_id):
        lab = _observation(tenant, field_id, "ec", 12.0, "dS/m")
        lab = lab.model_copy(update={"observed_at": datetime.now(UTC) - timedelta(days=100)})
        assert await store.persist_observation(pool, lab) is True
        async with store.tenant_transaction(pool, tenant) as conn:
            await conn.execute(
                """
                INSERT INTO soil_observations (
                    observation_id, contract_version, tenant_id, field_id, property, value_json,
                    unit, depth_from_cm, depth_to_cm, observed_at, received_at, source_type,
                    source_id, quality_status, confidence, idempotency_key)
                SELECT 'obs-' || gen_random_uuid(), contract_version, tenant_id, field_id,
                       'soil_moisture', to_jsonb(0.2), 'm3/m3', depth_from_cm, depth_to_cm,
                       now() - n * interval '20 minutes', now(), 'sensor', 'probe-1',
                       'accepted', 0.8, field_id || '-' || n
                FROM soil_observations, generate_series(1, 5200) AS n
                WHERE tenant_id = $1::uuid AND field_id = $2
                """,
                tenant,
                field_id,
            )
        for days in range(12):  # nor do the laboratory's own newer analyses
            ph = _observation(tenant, field_id, "ph", 7.0 + days / 100, None)
            ph = ph.model_copy(update={"observed_at": datetime.now(UTC) - timedelta(days=days)})
            assert await store.persist_observation(pool, ph) is True
        snapshot = await store.rebuild_snapshot_locked(pool, tenant_id=tenant, field_id=field_id)
        (layer,) = snapshot.model_dump(mode="json")["layers"]
        ec = layer["properties"]["ec"]
        assert (ec["value"], ec["selected_source"]) == (12.0, "laboratory"), ec
        assert "soil_moisture" in layer["properties"], "the sensor's rows are read as before"

    _run(case)


def test_a_soil_property_is_corrected_only_at_its_own_depth(soil):
    """Only a seed's band may differ: a soil reading of another layer replaces nothing."""
    store = soil["soil_store"]

    async def case(pool, tenant, field_id):
        for prop, unit in (("ph", None), ("ec", "dS/m")):
            old = _observation(tenant, field_id, prop, 7.0, unit)
            assert await store.persist_observation(pool, old) is True
            for band in ({"depth_to_cm": 60}, {"depth_from_cm": 10}):
                new = _observation(tenant, field_id, prop, 7.5, unit).model_copy(
                    update={
                        "supersedes_observation_id": old.observation_id,
                        "supersession_reason": "misread",
                        **band,
                    }
                )
                with pytest.raises(store.SoilIngestConflict, match="target_invalid"):
                    await store.persist_observation(pool, new)
            same = new.model_copy(update={"depth_from_cm": 0.0, "depth_to_cm": 30.0})
            assert await store.persist_observation(pool, same) is True

    _run(case)


def test_a_measured_seed_depth_is_kept_once_and_never_becomes_a_soil_property(soil, monkeypatch):
    """The same sample twice is one row, another content under it is a conflict, a correction names
    what it replaces in its own season, and the soil profile never hears of any of it."""
    from fastapi import HTTPException

    from shared.contracts.soil import SoilObservation

    main, soil_store = soil["main"], soil["soil_store"]
    canonical = importlib.import_module("routers.canonical")
    at = datetime.now(UTC) - timedelta(hours=2)

    async def case(pool, tenant, field_id):
        async def send(
            value=32, *, sample="row 4", season="s-1", actor="u-1", dug_cm=10, field=None, **more
        ):
            return await canonical.create_observation(
                SoilObservation(
                    tenant_id=tenant,
                    field_id=field or field_id,
                    property="sowing_depth",
                    value=value,
                    unit="mm",
                    depth_from_cm=0,
                    depth_to_cm=dug_cm,
                    observed_at=at,
                    source_type="field",
                    source_id=sample,
                    procedure_id="manual-seed-placement.v1",
                    idempotency_key=uuid.uuid4().hex,
                    provenance={
                        "season_id": season,
                        "surface_reference": "finished_mineral_soil_surface",
                    },
                    **more,
                ),
                x_agent_token=TOKEN,
                x_actor_id=actor,
            )

        async def refusal(**call):
            with pytest.raises(HTTPException) as caught:
                await send(**call)
            return caught.value.status_code, caught.value.detail

        async def rows():
            async with soil_store.tenant_transaction(pool, tenant) as conn:
                return await conn.fetch(
                    "SELECT value_json::text AS value, provenance->>'observer_id' AS observer"
                    " FROM soil_observations WHERE tenant_id=$1::uuid AND property='sowing_depth'"
                    " ORDER BY received_at",
                    tenant,
                )

        async def jobs():
            async with soil_store.tenant_transaction(pool, tenant) as conn:
                return await conn.fetchval(
                    "SELECT count(*) FROM soil_profile_projection_jobs WHERE tenant_id=$1::uuid",
                    tenant,
                )

        monkeypatch.setattr(main, "_pool", pool)
        token = main._REQ_TENANT.set(tenant)
        try:
            first = await send()
            again = await send()
            assert (first["status"], again["status"]) == ("created", "duplicate")
            assert first["observation_id"] == again["observation_id"]
            taken = (409, "placement_sample_already_recorded")
            assert await refusal(value=33) == await refusal(actor="u-2") == taken
            for nobody in (None, " "):
                assert await refusal(actor=nobody) == (403, "placement_signed_in_person_required")
            assert (await refusal(sample=" "))[0] == 422
            correction = {
                "supersedes_observation_id": first["observation_id"],
                "supersession_reason": "misread",
            }
            assert await refusal(sample="row 5", season="s-2", **correction) == (
                409,
                "placement_correction_of_another_season",
            )
            # The new sample was dug to its own depth, and sent twice it is still one correction.
            fixed = {"sample": "row 5", "dug_cm": 8, **correction}
            assert (await send(41, **fixed))["status"] == "created"
            assert (await send(41, **fixed))["status"] == "duplicate"
            assert await refusal(value=42, sample="row 6", **correction) == (
                409,
                "soil_observation_supersession_target_invalid_or_already_replaced",
            )
            assert [(float(v), who) for v, who in await rows()] == [(32, "u-1"), (41, "u-1")]
            # A sample that is already recorded does not become a correction by being sent again.
            other = await send(50, sample="x" * 160)
            late = {**correction, "supersedes_observation_id": other["observation_id"]}
            assert await refusal(value=41, sample="row 5", dug_cm=8, **late) == taken
            listed = await soil_store.list_observations(pool, tenant_id=tenant, field_id=field_id)
            assert {r["value_json"]: r["is_superseded"] for r in listed} == {
                32: True,
                41: False,
                50: False,
            }

            # Sent several times at the same moment, one sample is one row and every send is told so.
            for n in range(80):
                at_once = await asyncio.gather(*(send(20, sample=f"plant {n}") for _ in range(3)))
                assert sorted(a["status"] for a in at_once) == ["created", "duplicate", "duplicate"]
            assert len(await rows()) == 3 + 80

            batch = canonical.EvidenceBatchIn(
                source_type="field", source_id="x", properties={"sowing_depth": 30}
            )
            with pytest.raises(HTTPException) as caught:
                await canonical.ingest_typed_evidence(field_id, batch, x_agent_token=TOKEN)
            assert caught.value.status_code == 422
        finally:
            main._REQ_TENANT.reset(token)

        assert await jobs() == 0
        with pytest.raises(ValueError, match="no_usable_observations"):
            await soil_store.rebuild_snapshot_locked(pool, tenant_id=tenant, field_id=field_id)
        await soil_store.persist_observation(
            pool, _observation(tenant, field_id, "field_capacity", 0.31, "m3/m3")
        )
        snapshot = await soil_store.rebuild_snapshot_locked(
            pool, tenant_id=tenant, field_id=field_id
        )
        assert {p for layer in snapshot.layers for p in layer.properties} == {"field_capacity"}
        ready = await soil_store.get_cutover_readiness(pool, tenant_id=tenant)
        # A second field with nothing but a seed depth has no soil evidence to wait for.
        token = main._REQ_TENANT.set(tenant)
        try:
            await send(30, field=f"{field_id}-b")
        finally:
            main._REQ_TENANT.reset(token)
        assert ready["fields_total"] == ready["profiles_ready"] == 1
        assert await soil_store.get_cutover_readiness(pool, tenant_id=tenant) == ready

    _run(case)
