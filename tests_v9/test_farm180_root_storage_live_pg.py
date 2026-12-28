"""C → D on PostgreSQL. Temporary tables use the production column definitions."""

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sahool_platform_path import ensure_platform_path

ensure_platform_path()
pytestmark = pytest.mark.integration


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="requires TEST_DATABASE_URL")
async def test_probe_channels_to_wheat_storage_and_withdrawal(monkeypatch):
    from api import canonical_root_zone_profile as root
    from api.soil_evidence_bridge import build_observation
    from api.water_ledger_inputs import PRODUCT_TYPE, measured_root_storage

    from tests_v9.test_canonical_root_zone_profile import _soil

    asyncpg = pytest.importorskip("asyncpg")
    tenant = str(uuid.uuid4())
    now = datetime.now(UTC)
    observed = now - timedelta(minutes=5)
    field = "Farm180"
    pool = await asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=1)
    conn = await pool.acquire()
    try:
        # Only the DDL of the three tables used here. No writes to shared tenant data.
        migrations = Path(__file__).resolve().parents[1] / "migrations"
        for version, table in [
            (155, "soil_observations"),
            (159, "soil_observation_supersessions"),
            (165, "soil_regional_calibrations"),
        ]:
            migration = next(migrations.glob(f"v{version}_*.sql")).read_text(encoding="utf-8")
            ddl = migration.split(f"CREATE TABLE IF NOT EXISTS {table} ", 1)[1].split(";", 1)[0]
            await conn.execute(f"CREATE TEMP TABLE {table} {ddl}")

        for channel, top, end, value in [("A", 0, 20, 20), ("B", 20, 80, 30)]:
            payload = build_observation(
                tenant_id=tenant,
                field_id=field,
                device_id="probe-7",
                property_name="soil_moisture",
                unit="%",
                value=value,
                observed_at=observed,
                telemetry_received_at=now,
                depth_from_cm=top,
                depth_to_cm=end,
                calibration_id=channel,
                channel_id=channel,
            )
            await conn.execute(
                """
                INSERT INTO soil_observations
                (observation_id, contract_version, tenant_id, field_id, property, value_json, unit,
                 depth_from_cm, depth_to_cm, observed_at, received_at, source_type, source_id,
                 calibration_id, quality_status, confidence, idempotency_key, provenance)
                VALUES ($1,'soil-observation.v1',$2::uuid,$3,$4,$5::jsonb,$6,$7,$8,$9,$10,$11,
                        $12,$13,'uncalibrated',$14,$1,$15::jsonb)
                """,
                payload["idempotency_key"],
                tenant,
                field,
                payload["property"],
                json.dumps(payload["value"]),
                payload["unit"],
                payload["depth_from_cm"],
                payload["depth_to_cm"],
                observed,
                now,
                payload["source_type"],
                payload["source_id"],
                payload["calibration_id"],
                payload["confidence"],
                json.dumps(payload["provenance"]),
            )
            cal = dict(
                slope=0.9,
                intercept=-2,
                unit="vwc_pct",
                rmse_vwc_pct=1.7,
                sample_count=6,
                reference_method="gravimetric_105C",
                source_ids=["probe-7"],
                depth_from_cm=top,
                depth_to_cm=end,
                valid_from=(now - timedelta(days=5)).isoformat(),
                valid_until=(now + timedelta(days=5)).isoformat(),
                approved_by="reviewer",
            )
            await conn.execute(
                """INSERT INTO soil_regional_calibrations
                (calibration_id,tenant_id,field_id,governorate,product_type,status,payload)
                VALUES ($1,$2,$3,'sanaa',$4,'approved',$5::jsonb)""",
                channel,
                tenant,
                field,
                PRODUCT_TYPE,
                json.dumps(cal),
            )

        await conn.execute("""
            CREATE TEMP TABLE crop_root_policies(
             tenant_id uuid,crop_id text,variety text,status text,valid_from timestamptz,valid_to timestamptz,
             policy_id text,initial_depth_m float, maximum_depth_m float, effective_fraction float,
             policy_version text, evidence_ids jsonb)
        """)
        await conn.execute(
            """INSERT INTO crop_root_policies VALUES
            ($1,'wheat','','validated',now(),NULL,'11111111-1111-1111-1111-111111111111',
             0.2,1.0,0.8,'wheat-test','["evidence-1"]')""",
            tenant,
        )

        async def hydraulics(**kwargs):
            return _soil() | kwargs

        async def salinity(*args, **kwargs):
            return {"layers": []}

        saved = []

        async def persist(conn, profile):
            saved.append(profile)

        monkeypatch.setattr(root, "get_soil_hydraulic_profile", hydraulics)
        monkeypatch.setattr(root, "soil_ece_evidence", salinity)
        monkeypatch.setattr(root, "persist_canonical_root_zone_profile", persist)
        result = await root.resolve_canonical_root_zone_profile(
            conn,
            tenant_id=tenant,
            field_id=field,
            season_id="winter",
            crop="wheat",
            phenology_progress=0.5,
            raw_fraction=0.5,
        )
        assert saved == [result]
        sample = result.evidence["measured_storage"]
        assert [layer["channel_id"] for layer in sample["layers"]] == ["A", "B"]
        # 0-20 cm @16% + only 20-60 cm @25%.
        assert sample["storage_mm"] == 132
        assert not sample["operational_eligible"]
        assert result.taw_mm == pytest.approx(97.2)

        async def storage(at=now, owner=tenant, depth=60):
            return await measured_root_storage(
                conn, tenant_id=owner, field_id=field, now=at, root_depth_cm=depth
            )

        assert (await storage(depth=10))["storage_mm"] == 16
        assert (await storage(depth=90))["storage_mm"] is None
        assert (await storage(owner=str(uuid.uuid4())))["storage_mm"] is None
        assert (await storage(now + timedelta(hours=4)))["storage_mm"] is None
        assert (await storage(observed - timedelta(seconds=1)))["storage_mm"] is None
        # A negative corrected reading and a gap above a valid deep probe must
        # both withhold the integral, even when the calibration itself is valid.
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(
                "UPDATE pg_temp.soil_observations SET value_json='1'::jsonb WHERE calibration_id='A'"
            )
            assert await storage() == {
                "available": False,
                "reason": "corrected_reading_out_of_range",
                "storage_mm": None,
            }
            await conn.execute("DELETE FROM pg_temp.soil_observations WHERE calibration_id='A'")
            assert await storage() == {
                "available": False,
                "reason": "root_sample_gap_or_overlap",
                "storage_mm": None,
            }
        finally:
            await tx.rollback()
        for change in (
            "provenance=provenance-'depth_declared'",
            "provenance=provenance-'telemetry_received_at'",
            "provenance=jsonb_set(provenance,'{depth_declared}','false')",
            "provenance=jsonb_set(provenance,'{telemetry_received_at}',to_jsonb(observed_at-interval '1 second'))",
            "source_id='other'",
            "quality_status='suspect'",
            "unit='m3/m3'",
            "observed_at=observed_at - interval '1 minute'",
            "calibration_id='other'",
            """provenance='{"observed_at_source":"server_receipt"}'""",
        ):
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(
                    f"UPDATE pg_temp.soil_observations SET {change} WHERE calibration_id='B'"
                )
                assert (await storage())["storage_mm"] is None
            finally:
                await tx.rollback()
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(
                """INSERT INTO pg_temp.soil_observation_supersessions
                   (tenant_id, superseded_observation_id, replacement_observation_id)
                   VALUES ($1::uuid, $2, $3)""",
                tenant,
                sample["layers"][1]["observation_id"],
                sample["layers"][0]["observation_id"],
            )
            assert (await storage())["storage_mm"] is None
        finally:
            await tx.rollback()
        assert (await storage())["storage_mm"] == 132
        await conn.execute(
            "UPDATE pg_temp.soil_regional_calibrations SET status='withdrawn' WHERE calibration_id='B'"
        )
        assert (await storage())["storage_mm"] is None
        # Reuse the same PostgreSQL session (including its temporary tables) through the route.
        from api import platform_runtime
        from api.routers import fields
        from core.canonical_schemas import UserRole, UserSchema
        from fastapi import HTTPException

        await conn.execute("CREATE TEMP TABLE fields(field_id text PRIMARY KEY)")
        await conn.execute("INSERT INTO pg_temp.fields VALUES ($1)", field)
        await conn.execute(
            "UPDATE pg_temp.soil_observations SET quality_status='accepted', received_at=observed_at, unit='vwc_pct'"
        )
        # A correction linked at the next UTC midnight must not rewrite this historical view.
        past = observed - timedelta(days=2)
        await conn.execute(
            "UPDATE pg_temp.soil_observations SET observed_at=$1, received_at=$1", past
        )
        await conn.execute("""
            INSERT INTO pg_temp.soil_observations
            SELECT (jsonb_populate_record(o, '{"observation_id":"revised","idempotency_key":"revised"}')).*
            FROM pg_temp.soil_observations o WHERE calibration_id='A'
        """)
        cutoff = datetime.combine(past.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        await conn.execute(
            """INSERT INTO pg_temp.soil_observation_supersessions
               (tenant_id, superseded_observation_id, replacement_observation_id, created_at)
               VALUES ($1::uuid, $2, 'revised', $3)""",
            tenant,
            sample["layers"][0]["observation_id"],
            cutoff,
        )
        await pool.release(conn)
        conn = None
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        viewer = UserSchema(
            user_id=str(uuid.uuid4()), tenant_id=tenant, role=UserRole.VIEWER, name_ar="قارئ"
        )
        day = past.date()
        series = await fields.field_soil_moisture(field, viewer, day)
        assert series["day"] == day.isoformat()
        assert series["tenant_id"] == tenant
        assert {point["channel_id"] for point in series["samples"]} == {"A", "B"}
        assert all(point["depth_declared"] for point in series["samples"])
        assert {point["observation_id"] for point in series["samples"]} == {
            layer["observation_id"] for layer in sample["layers"]
        }
        await pool.execute(
            "UPDATE pg_temp.soil_observation_supersessions SET created_at=$1",
            cutoff - timedelta(microseconds=1),
        )
        corrected = await fields.field_soil_moisture(field, viewer, day)
        assert {point["observation_id"] for point in corrected["samples"]} == {
            "revised",
            sample["layers"][1]["observation_id"],
        }
        with pytest.raises(HTTPException) as missing:
            await fields.field_soil_moisture("absent", viewer, day)
        assert missing.value.status_code == 404
    finally:
        if conn is not None:
            await pool.release(conn)
        await pool.close()
