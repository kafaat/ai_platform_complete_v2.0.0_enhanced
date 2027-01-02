"""Two probe channels cross real ASGI services and the scoped PostgreSQL evidence store."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_field_measurement_events_live_pg import scenario, workspace

from tests_v9.platform_test_login import create_platform_test_login
from tests_v9.service_module import load_service_main

pytestmark = [pytest.mark.integration, pytest.mark.security]

_SOIL = Path(__file__).resolve().parents[1] / "services" / "soil-service"


@contextmanager
def _owner(monkeypatch, db, token):
    # soil-service imports main, routers and siblings as top-level modules. Keep
    # them separate from other independently deployed services in the same suite.
    names = {path.stem for path in _SOIL.glob("*.py")} | {"routers"}
    # Prometheus collectors are process-wide. Reimporting the same module in a
    # second soil test raises DuplicateTimeseries on the first forwarded reading.
    metrics = sys.modules.get("projection_observability")
    if metrics is None or getattr(metrics, "__file__", None) == str(
        _SOIL / "projection_observability.py"
    ):
        names.discard("projection_observability")
    previous = {k: mod for k, mod in sys.modules.items() if k.split(".")[0] in names}
    for key in previous:
        del sys.modules[key]
    try:
        monkeypatch.syspath_prepend(str(_SOIL))
        owner = load_service_main(str(_SOIL), required_attrs=("app",))
        persist = importlib.import_module("db_persist")
        owner._pool = db
        owner.AGENT_TOKEN = token
        persist.DATABASE_URL = os.environ["TEST_DATABASE_URL"]

        async def lease():
            # Owner lookup still goes through sahool_field_owner_tenant in PG.
            return db

        persist._connect = lease
        yield owner.app
    finally:
        for key in list(sys.modules):
            if key.split(".")[0] in names:
                del sys.modules[key]
        sys.modules.update(previous)


@pytest.fixture
def delegated_probe(monkeypatch):
    """Keep seed data and both services inside the scenario's rollback transaction."""
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    app_dsn, cleanup = asyncio.run(
        create_platform_test_login(os.environ["TEST_DATABASE_URL"], soil_lookup=True)
    )
    try:
        monkeypatch.setenv("TEST_DATABASE_URL", app_dsn)
        yield
    finally:
        asyncio.run(cleanup())


@pytest.mark.usefixtures("delegated_probe")
def test_dual_channel_probe_to_owner_and_reviewed_workspace(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            import httpx
            from api import platform_runtime
            from api import soil_evidence_bridge as bridge
            from api.routers import devices
            from fastapi import FastAPI

            for table in ("iot_devices", "device_telemetry"):
                assert not await db.fetchval(
                    "SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')", table
                )
            platform = FastAPI()
            platform.include_router(devices.router)
            platform.dependency_overrides[platform_runtime.get_current_user] = lambda: actor
            token = str(uuid4())
            monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", token)
            monkeypatch.setenv("SOIL_SERVICE_URL", "http://soil")
            now = datetime.now(UTC) - timedelta(minutes=8)
            with _owner(monkeypatch, db, token) as owner:

                def service_client(**kwargs):
                    return httpx.AsyncClient(transport=httpx.ASGITransport(app=owner), **kwargs)

                monkeypatch.setattr(
                    bridge,
                    "httpx",
                    SimpleNamespace(AsyncClient=service_client, HTTPError=httpx.HTTPError),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=platform), base_url="http://platform"
                ) as device:
                    registered = await device.post(
                        "/api/v1/devices",
                        json={
                            "field_id": field,
                            "type": "soil_moisture",
                            "name": "dual channel probe",
                        },
                    )
                    assert registered.status_code == 201, registered.text
                    identity = registered.json()["device_id"]

                    async def send(kind, value, unit, offset=0):
                        response = await device.post(
                            f"/api/v1/devices/{identity}/telemetry",
                            json={
                                "sensor_type": kind,
                                "value": value,
                                "unit": unit,
                                "recorded_at": (now + timedelta(seconds=offset)).isoformat(),
                                "depth_from_cm": 5,
                                "depth_to_cm": 20,
                                "channel_id": "root",
                                "calibration_id": "declared-by-device",
                            },
                        )
                        assert response.status_code == 201, response.text
                        return response.json()["agronomic_path"]

                    # Pings with a bad unit or an impossible value stay local.
                    assert (await send("soil_temperature", 25, "°F", 1)) == {
                        "reached": False,
                        "reason": "soil_temperature_unit_required",
                    }
                    assert (await send("soil_temperature", 120, "degC", 2)) == {
                        "reached": False,
                        "reason": "soil_temperature_invalid",
                    }
                    raw = {}
                    channels = {
                        "S2": ("soil_temperature", 24.5, "degC"),
                        "S1": ("soil_moisture", 19.0, "vwc_pct"),
                    }
                    for code, (kind, value, unit) in channels.items():
                        receipt = await send(kind, value, unit)
                        assert receipt["reached"] and receipt["status"] == "created", receipt
                        raw[code] = receipt["observation_id"]
                        retry = await send(kind, value, unit)
                        assert (
                            retry["status"] == "duplicate" and retry["observation_id"] == raw[code]
                        )

                    assert await db.fetchval("SELECT count(*) FROM device_telemetry") == 4
                    assert (
                        await db.fetchval(
                            """SELECT count(*) FROM soil_observations
                            WHERE source_id=$1 AND quality_status='uncalibrated'
                            AND calibration_id='declared-by-device'""",
                            identity,
                        )
                        == 2
                    )
                    first = await workspace(client, field)
                    assert all(first["facts"][k]["automatic_status"] == "invalid" for k in channels)

                # Only the authenticated soil owner can provide a separately
                # accepted replacement tied to this observation and depth.
                async with service_client(base_url="http://soil") as soil:
                    for code, (kind, value, unit) in channels.items():
                        reviewed = {
                            "field_id": field,
                            "tenant_id": actor.tenant_id,
                            "source_id": identity,
                            "source_type": "sensor",
                            "property": kind,
                            "observed_at": now.isoformat(),
                            "value": value,
                            "unit": unit,
                            "depth_from_cm": 5,
                            "depth_to_cm": 20,
                            "calibration_id": "owner-cal-" + code,
                            "quality_status": "accepted",
                            "supersedes_observation_id": raw[code],
                            "supersession_reason": "owner verified probe reference",
                            "idempotency_key": str(uuid4()),
                        }
                        response = await soil.post(
                            "/v1/soil/observations",
                            json=reviewed,
                            headers={"X-Agent-Token": token, "X-Tenant-Id": actor.tenant_id},
                        )
                        assert response.status_code == 201, response.text
                        facts = (await workspace(client, field))["facts"]
                        assert facts[code]["source"] == "auto"
                        assert facts[code]["values"] == {"value": value}
                        assert facts[code]["automatic_status"] == "available"
                        if code == "S2":
                            assert facts["S1"]["automatic_status"] == "invalid"

                    # Three simultaneous, explicitly declared depth bands must survive
                    # packet replay, separate owner review and S1 projection independently.
                    observed = (now + timedelta(minutes=2)).isoformat()
                    bands = [(0, 10, 31.0), (10, 20, 24.0), (20, 40, 18.0)]
                    packet = [
                        {
                            "sensor_type": "soil_moisture",
                            "value": v,
                            "unit": "vwc_pct",
                            "recorded_at": observed,
                            "depth_from_cm": top,
                            "depth_to_cm": bottom,
                            "calibration_id": "declared-by-device",
                        }
                        for top, bottom, v in bands
                    ]
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=platform), base_url="http://platform"
                    ) as device:
                        for retry in (False, True):
                            response = await device.post(
                                f"/api/v1/devices/{identity}/telemetry", json={"readings": packet}
                            )
                            assert response.status_code == 201, response.text
                            receipt = response.json()
                            assert receipt["inserted_count"] == (0 if retry else 3)
                            paths = receipt["agronomic_paths"]
                            assert len({r["observation_id"] for r in paths}) == 3
                            assert all(
                                r["status"] == ("duplicate" if retry else "created") for r in paths
                            )
                    assert (await workspace(client, field))["facts"]["S1"][
                        "automatic_status"
                    ] == "invalid"
                    for path in paths:
                        sample = packet[path["index"]]
                        review = {
                            "source_type": "sensor",
                            "source_id": identity,
                            "field_id": field,
                            "tenant_id": actor.tenant_id,
                            "property": sample["sensor_type"],
                            "unit": sample["unit"],
                            "quality_status": "accepted",
                            "calibration_id": "owner-cal-S1",
                            "supersession_reason": "owner verified probe reference and depth",
                            "observed_at": observed,
                            "value": sample["value"],
                            "depth_from_cm": sample["depth_from_cm"],
                            "depth_to_cm": sample["depth_to_cm"],
                            "supersedes_observation_id": path["observation_id"],
                            "idempotency_key": str(uuid4()),
                            "provenance": {"depth_declared": True},
                        }
                        response = await soil.post(
                            "/v1/soil/observations",
                            json=review,
                            headers={"X-Agent-Token": token, "X-Tenant-Id": actor.tenant_id},
                        )
                        assert response.status_code == 201, response.text
                    view = await workspace(client, field)
                    profile = view["facts"]["S1"]["depth_profile"]
                    assert profile["root_depth_cm"] is None
                    assert all(b["root_overlap_cm"] is None for b in profile["bands"])
                    assert [
                        (b["depth_from_cm"], b["depth_to_cm"], b["value"]) for b in profile["bands"]
                    ] == bands
                    policy = await db.fetchval(
                        """INSERT INTO crop_root_policies(
                        tenant_id,crop_id,initial_depth_m,maximum_depth_m,policy_version,status)
                        VALUES($1,'wheat',0.10,0.6,'test','validated') RETURNING policy_id""",
                        actor.tenant_id,
                    )
                    for season, depth in [(view["season_id"], 0.25), (str(uuid4()), 0.55)]:
                        await db.execute(
                            """INSERT INTO canonical_root_zone_profiles(
                            root_zone_profile_id,tenant_id,field_id,season_id,soil_hydraulic_profile_id,
                            source_soil_profile_hash,root_policy_id,effective_at,quality_status,
                            root_depth_m,profile_digest,payload)
                            VALUES($1,$2,$3,$4,'test','test',$5,now(),'verified',$6,repeat('a',64),'{}')""",
                            str(uuid4()),
                            actor.tenant_id,
                            field,
                            season,
                            policy,
                            depth,
                        )
                    profile = (await workspace(client, field))["facts"]["S1"]["depth_profile"]
                    assert profile["root_depth_cm"] == 25
                    assert [b["root_overlap_cm"] for b in profile["bands"]] == [10, 10, 5]

    asyncio.run(run())
