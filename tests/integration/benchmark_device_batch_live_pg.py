"""Opt-in synthetic throughput check for the migrated PostgreSQL device owner.

Point TEST_DATABASE_ADMIN_URL at a disposable v356 test DB on a local Unix socket.
From repo root run:

    PYTHONPATH=.:services/sahool-platform:tests_v9 BENCHMARK_LOCAL_ROLLBACK=yes python -m pytest -s tests/integration/benchmark_device_batch_live_pg.py

One sequential client, no HTTP, network, broker, commits or physical equipment.
The outer test transaction rolls back rows and temporary role grants. PostgreSQL
sequences still advance. Machine-dependent targets are reported, never asserted.
"""

import json
import math
import os
from datetime import UTC, datetime, timedelta
from time import perf_counter
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from test_device_owner_live_pg import caller, devices, register

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.asyncio]


def _p95_ms(samples):
    return 1000 * sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


async def test_ingest_and_read_rates(monkeypatch):
    if os.getenv("BENCHMARK_LOCAL_ROLLBACK") != "yes":
        pytest.skip("set BENCHMARK_LOCAL_ROLLBACK=yes for the disposable lab")
    dsn = os.environ["TEST_DATABASE_ADMIN_URL"]
    target = urlsplit(dsn)
    hosts = parse_qs(target.query).get("host", [unquote(target.hostname or "")])
    assert len(hosts) == 1 and hosts[0].startswith("/") and "," not in hosts[0]
    async with caller(monkeypatch) as (db, user):
        role = await db.fetchval("SELECT current_user")
        await db.execute("RESET SESSION AUTHORIZATION")
        await db.execute(
            f"GRANT SELECT ON fields,soil_observations,soil_observation_supersessions TO {role}"
        )
        await db.execute(f"SET LOCAL SESSION AUTHORIZATION {role}")
        ids = [await register(user) for _ in range(20)]
        start = datetime.now(UTC) - timedelta(seconds=500)
        writes, reads = [], []
        begin = perf_counter()
        for packet in range(100):
            tick = perf_counter()
            batch = devices.TelemetryBatch(
                readings=[
                    {
                        "sensor_type": "temperature",
                        "unit": "C",
                        "value": 22 + i % 13,
                        "recorded_at": (
                            start + timedelta(milliseconds=100 * (1000 * (packet // 20) + i))
                        ).isoformat(),
                    }
                    for i in range(1000)
                ]
            )
            result = await devices.ingest_telemetry(ids[packet % 20], batch, user)
            writes.append(perf_counter() - tick)
            assert result["inserted_count"] == 1000 and result["duplicate_count"] == 0
        elapsed = perf_counter() - begin
        replay = await devices.ingest_telemetry(ids[-1], batch, user)
        assert replay["inserted_count"] == 0 and replay["duplicate_count"] == 1000
        assert (
            await db.fetchval(
                "SELECT count(*) FROM iot_devices WHERE device_id=ANY($1::text[]) AND last_seen_at IS NOT NULL",
                ids,
            )
            == 20
        )
        stored = await db.fetchval(
            "SELECT count(*) FROM device_telemetry WHERE device_id=ANY($1::text[])", ids
        )
        assert stored == 100000
        for i in range(500):
            tick = perf_counter()
            latest = await devices.list_telemetry(ids[i % 20], 10, user)
            reads.append(perf_counter() - tick)
            assert len(latest) == 10 and latest[0]["device_id"] == ids[i % 20]
            assert latest[0]["recorded_at"] == (start + timedelta(milliseconds=499900)).isoformat()
        report = {
            "scope": "synthetic, sequential Python handlers, restricted login, no HTTP or commits",
            "postgresql": await db.fetchval("SHOW server_version"),
            "fsync": await db.fetchval("SHOW fsync"),
            "devices": len(ids),
            "rows": stored,
            "packets": len(writes),
            "packet_size": 1000,
            "elapsed_sec": round(elapsed, 5),
            "rows_per_second": round(stored / elapsed, 2),
            "packet_p95_ms": round(_p95_ms(writes), 4),
            "read_queries": len(reads),
            "read_p95_ms": round(_p95_ms(reads), 4),
            "write_target_100k_met": stored / elapsed >= 100000,
            "read_target_500ms_met": _p95_ms(reads) <= 500,
        }
    import asyncpg

    admin = await asyncpg.connect(dsn)
    try:
        report["residual_rows"] = await admin.fetchval(
            "SELECT count(*) FROM device_telemetry WHERE device_id=ANY($1::text[])", ids
        )
        assert report["residual_rows"] == 0
    finally:
        await admin.close()
    print(json.dumps(report, sort_keys=True))
