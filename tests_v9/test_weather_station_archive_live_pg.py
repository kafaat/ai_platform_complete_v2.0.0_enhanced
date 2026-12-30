"""Station export authentication, scoped v8 persistence and the actual measurement workspace."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection
from test_field_measurement_events_live_pg import scenario, workspace

pytestmark = [pytest.mark.integration, pytest.mark.security]
station_scenario = partial(
    scenario, connection=partial(rolled_back_connection, restrict_session=True)
)


@pytest.fixture
def archive(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "weather-service")
    )
    import station_archive

    key = os.urandom(32)
    key_file = tmp_path / "station.bin"
    key_file.write_bytes(key)
    monkeypatch.setenv("STATION_HMAC_KEY_FILE", str(key_file))
    path, signature = tmp_path / "day.json", tmp_path / "day.sha256"

    def bind(tenant, field, station):
        monkeypatch.setenv("STATION_TENANT_ID", tenant)
        monkeypatch.setenv("STATION_FIELD_ID", field)
        monkeypatch.setenv("STATION_DEVICE_ID", station)
        return {
            "schema": "station_daily_v1",
            "timezone": "UTC",
            "tenant_id": tenant,
            "field_id": field,
            "station_id": station,
            "obs_date": (datetime.now(UTC).date() - timedelta(days=1)).isoformat(),
        }

    def sign(report):
        raw = report if isinstance(report, bytes) else json.dumps(report).encode("utf-8")
        signature.write_text(hmac.digest(key, raw, "sha256").hex() + "\n", encoding="ascii")
        path.write_bytes(raw)
        return path, signature

    return station_archive, bind, sign


@pytest.mark.parametrize("only_rain", [False, True])
def test_export_reaches_workspace_without_zero_filling_or_overwriting(
    monkeypatch, archive, only_rain
):
    async def run():
        importer, bind, sign = archive
        async with station_scenario(monkeypatch) as (client, db, actor, field, _):
            station = str(uuid4())
            report = {**bind(actor.tenant_id, field, station), "rainfall_mm": 0}
            if not only_rain:
                report.update(tmin_c=-2.25, tmax_c=26.75, solar_rad_mj_m2=18.275)
            await db.execute(
                """INSERT INTO iot_devices(device_id,tenant_id,field_id,type,name,created_at)
                VALUES($1,$2::uuid,$3,'weather_station','weather',clock_timestamp()-interval '3 days')""",
                station,
                actor.tenant_id,
                field,
            )
            first = await importer.import_station_archive(db, *sign(report))
            assert first["status"] == "created"
            assert await importer.import_station_archive(db, *sign(report)) == {
                **first,
                "status": "duplicate",
            }
            with pytest.raises(importer.ArchiveRejected, match="daily_conflict"):
                await importer.import_station_archive(db, *sign({**report, "rainfall_mm": 1.0}))
            assert await db.fetchval("SELECT count(*) FROM weather_observations") == 1
            facts = (await workspace(client, field))["facts"]
            assert facts["C5"]["source"] == "auto" and facts["C5"]["values"] == {"value": 0}
            assert facts["C5"]["source_ref"] == f"weather_observations:{first['id']}"
            if only_rain:
                assert all(facts[k]["status"] == "missing" for k in ("C1", "C4", "C7"))
            else:
                assert facts["C1"]["values"] == {"min": -2.25, "max": 26.75}
                assert facts["C4"]["source"] == "auto" and facts["C4"]["values"] == {
                    "value": 18.275
                }
                assert facts["C7"]["source"] == "derived" and facts["C7"]["values"] == {"value": 29}

    asyncio.run(run())


def test_export_is_bound_to_current_device_and_a_completed_day(monkeypatch, archive):
    async def run():
        importer, bind, sign = archive
        async with station_scenario(monkeypatch) as (_, db, actor, field, _):
            station = str(uuid4())
            base = {**bind(actor.tenant_id, field, station), "rainfall_mm": 4}

            async def refused(report):
                with pytest.raises(importer.ArchiveRejected):
                    await importer.import_station_archive(db, *sign(report))

            await refused(base)
            await db.execute(
                """INSERT INTO iot_devices(device_id,tenant_id,field_id,type,name)
                VALUES($1,$2::uuid,$3,'weather_station','late')""",
                station,
                actor.tenant_id,
                field,
            )
            await refused(base)
            await db.execute(
                "UPDATE iot_devices SET created_at=clock_timestamp()-interval '3 days' WHERE device_id=$1",
                station,
            )
            for offset in (0, 1):
                await refused(
                    {
                        **base,
                        "obs_date": (datetime.now(UTC).date() + timedelta(days=offset)).isoformat(),
                    }
                )
            await db.execute("UPDATE iot_devices SET type='other' WHERE device_id=$1", station)
            await refused(base)
            await db.execute(
                "UPDATE iot_devices SET type='weather_station',field_id=NULL WHERE device_id=$1",
                station,
            )
            await refused(base)
            await db.execute(
                "UPDATE iot_devices SET field_id=$1 WHERE device_id=$2", field, station
            )
            await refused({**bind(str(uuid4()), field, station), "rainfall_mm": 3})
            assert await db.fetchval("SELECT count(*) FROM weather_observations") == 0

    asyncio.run(run())


def test_signature_scope_shape_units_precision_and_file_bounds(archive):
    importer, bind, sign = archive
    base = bind(str(uuid4()), str(uuid4()), str(uuid4()))
    valid = {**base, "rainfall_mm": 3}
    path, signature = sign(valid)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(importer.ArchiveRejected, match="signature_mismatch"):
        importer._verified_report(path, signature)
    for data in [
        base,
        {**base, "tmin_c": 5},
        {**base, "tmin_c": 4, "tmax_c": 2},
        {**base, "rainfall_mm": True},
        {**base, "rainfall_mm": "2"},
        {**base, "rainfall_mm": -1},
        {**base, "rainfall_mm": 0.001},
        {**base, "solar_rad_mj_m2": -1},
        {**base, "solar_rad_mj_m2": float("inf")},
        {**base, "solar_rad_w_m2": 5},
        {**valid, "timezone": "+0300"},
        {**valid, "source": "station_daily_v1"},
        *({**valid, k: str(uuid4())} for k in ("tenant_id", "field_id", "station_id")),
        json.dumps(valid).encode()[:-1] + b',"rainfall_mm":5}',
        b" " * 8193,
    ]:
        with pytest.raises(importer.ArchiveRejected):
            importer._verified_report(*sign(data))
    Path(os.environ["STATION_HMAC_KEY_FILE"]).write_bytes(os.urandom(31))
    with pytest.raises(importer.ArchiveRejected, match="key_too_short"):
        importer._verified_report(*sign(valid))


def test_admin_session_cannot_be_reused_by_the_station_job(archive):
    async def run():
        if not os.getenv("TEST_DATABASE_ADMIN_URL"):
            pytest.skip("needs test database owner")
        asyncpg = pytest.importorskip("asyncpg")
        importer, bind, sign = archive
        valid = {**bind(str(uuid4()), str(uuid4()), str(uuid4())), "rainfall_mm": 0}
        conn = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        try:
            if not await conn.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            ):
                pytest.skip("admin role cannot bypass RLS")
            with pytest.raises(importer.ArchiveRejected, match="restricted_rls_role_required"):
                await importer.import_station_archive(conn, *sign(valid))
        finally:
            await conn.close()

    asyncio.run(run())
