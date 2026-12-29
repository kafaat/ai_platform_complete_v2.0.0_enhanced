"""One day of soil moisture by depth, read by the real route on a migrated PostgreSQL.

``GET /api/v1/fields/{id}/soil-moisture?day=`` shows the accepted sensor readings of one UTC day.
What it leaves out (replaced, not accepted, arrived after the day, incomplete) is counted, so a
day of unaccepted readings is never told as a day without readings. Restricted role, real rows of
``soil_observations`` (v155) and ``soil_observation_supersessions`` (v159).

Run: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration <this file>``.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_CERTIFICATION_REQUIRED = os.getenv("SOIL_CALIBRATION_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
APP = os.getenv("TEST_DATABASE_URL") or ""
if not (ADMIN and APP) and _CERTIFICATION_REQUIRED:
    raise RuntimeError("SOIL_CALIBRATION_CERTIFICATION_REQUIRED=1 without the two test databases")
pytestmark.append(
    pytest.mark.skipif(not (ADMIN and APP), reason="declared skip (not a pass): no database")
)
DAY = date(2026, 12, 20)
NOON = datetime(2026, 12, 20, 12, tzinfo=UTC)


class _Field:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.tenant, self.id = str(uuid.uuid4()), f"f-{uuid.uuid4().hex[:10]}"

    async def __aenter__(self):
        if str(PLATFORM) not in sys.path:
            sys.path.insert(0, str(PLATFORM))
        from api import platform_runtime
        from api.routers import fields

        self.route = fields.field_soil_moisture
        self.admin = await asyncpg.connect(ADMIN)
        await self.admin.execute(
            "INSERT INTO fields (field_id, tenant_id, name) VALUES ($1, $2::uuid, 'n')",
            self.id,
            self.tenant,
        )
        self.pool = await asyncpg.create_pool(APP, min_size=1, max_size=1)
        self.monkeypatch.setattr(platform_runtime, "_DB_POOL", self.pool)
        return self

    async def __aexit__(self, *exc):
        await self.pool.close()
        await self.admin.close()

    async def reading(
        self,
        value=0.25,
        *,
        at=NOON,
        unit="m3/m3",
        quality="accepted",
        flags=(),
        calibration="cal",
        device="probe",
        depth=(10, 30),
        zone=None,
        arrives=timedelta(minutes=1),
        provenance=None,
        source="sensor",
        tenant=None,
        field=None,
        replaces=None,
    ):
        key = f"obs-{uuid.uuid4().hex[:12]}"
        await self.admin.execute(
            "INSERT INTO soil_observations (observation_id, contract_version, tenant_id, field_id,"
            " property, value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,"
            " source_type, source_id, calibration_id, quality_status, quality_flags, confidence,"
            " idempotency_key, zone_id, provenance) VALUES ($1, 'soil-observation.v1', $2::uuid,"
            " $3, 'soil_moisture', $4::jsonb, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb,"
            " 0.9, $1, $15, $16::jsonb)",
            key,
            tenant or self.tenant,
            field or self.id,
            json.dumps(value),
            unit,
            *depth,
            at,
            at + arrives,
            source,
            device,
            calibration,
            quality,
            json.dumps(list(flags)),
            zone,
            json.dumps(provenance or {}),
        )
        if replaces:
            await self.admin.execute(
                "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
                " replacement_observation_id, reason) VALUES ($1::uuid, $2, $3, 'correction')",
                self.tenant,
                replaces,
                key,
            )
        return key

    async def day(self, day=DAY, *, tenant=None):
        user = SimpleNamespace(tenant_id=tenant or self.tenant, user_id="u", role="manager")
        return await self.route(self.id, user=user, day=day)


async def test_the_readings_of_a_day_keep_their_depth_unit_place_and_zero(monkeypatch):
    async with _Field(monkeypatch) as field:
        first = await field.reading(0, at=datetime(2026, 12, 20, tzinfo=UTC), zone="north")
        await field.reading(40, unit="available_pct", depth=(50, 60))
        at = NOON + timedelta(hours=1)
        for channel in ("a", "b"):
            await field.reading(0.2, at=at, provenance={"channel_id": channel})
        last = datetime(2026, 12, 20, 23, 58, tzinfo=UTC)
        await field.reading(0.3, at=last, depth=(0, 30), provenance={"depth_declared": False})
        # Of another day, field, tenant or kind of source: not of this day's record at all.
        await field.reading(at=datetime(2026, 12, 21, tzinfo=UTC))
        await field.reading(at=datetime(2026, 12, 19, 23, 59, 59, tzinfo=UTC))
        await field.reading(field="other")
        await field.reading(tenant=str(uuid.uuid4()))
        await field.reading(source="laboratory")
        temperature = await field.reading(20)
        await field.admin.execute(
            "UPDATE soil_observations SET property = 'soil_temperature' WHERE observation_id = $1",
            temperature,
        )
        answer = await field.day()
        assert (answer["tenant_id"], answer["field_id"]) == (field.tenant, field.id)
        assert (answer["day"], answer["withheld"], answer["truncated"]) == ("2026-12-20", {}, False)
        told = ("soil_moisture_pct", "unit_kind", "depth_from_cm", "depth_to_cm", "depth_declared")
        assert [tuple(s[k] for k in told) for s in answer["samples"]] == [
            (0.0, "vwc_pct", 10.0, 30.0, None),
            (40.0, "available_pct", 50.0, 60.0, None),
            (20.0, "vwc_pct", 10.0, 30.0, None),
            (20.0, "vwc_pct", 10.0, 30.0, None),
            (30.0, "vwc_pct", 0.0, 30.0, False),
        ]
        channels = [s["channel_id"] for s in answer["samples"]]
        assert channels[:2] + sorted(channels[2:4]) + channels[4:] == [None, None, "a", "b", None]
        assert (answer["samples"][0]["observation_id"], answer["samples"][0]["zone_id"]) == (
            first,
            "north",
        )
        assert answer["samples"][0]["received_at"] == "2026-12-20T00:01:00+00:00"


async def test_what_the_day_leaves_out_is_counted_with_its_reason(monkeypatch):
    async with _Field(monkeypatch) as field:
        wrong = await field.reading(0.10)
        right = await field.reading(0.30, replaces=wrong)
        await field.reading(quality="uncalibrated", calibration=None)
        await field.reading(quality="suspect")
        await field.reading(flags=["stuck"])
        await field.reading(provenance={"observed_at_source": "server_receipt"})
        await field.reading(arrives=timedelta(days=1))
        await field.reading(at=NOON + timedelta(hours=11), arrives=timedelta(hours=1))
        for bad in (
            {"calibration": " "},
            {"calibration": None},
            {"device": None},
            {"unit": "%"},
            {"value": 1.2},
            {"value": True},
        ):
            await field.reading(**bad)
        answer = await field.day()
        assert [s["observation_id"] for s in answer["samples"]] == [right]
        assert answer["withheld"] == {
            "replaced": 1,
            "not_accepted": 3,
            "undated": 1,
            "received_after_the_day": 2,
            "incomplete": 6,
        }


async def test_a_long_day_shows_its_newest_readings_and_still_counts_the_rest(monkeypatch):
    async with _Field(monkeypatch) as field:
        from api import soil_telemetry

        monkeypatch.setattr(soil_telemetry, "DAY_SERIES_LIMIT", 3)
        keys = [await field.reading(at=NOON + timedelta(minutes=i)) for i in range(3)]
        assert (await field.day())["truncated"] is False
        keys.append(await field.reading(at=NOON + timedelta(minutes=3)))
        await field.reading(quality="suspect")
        await field.reading(quality="suspect")
        answer = await field.day()
        assert [s["observation_id"] for s in answer["samples"]] == keys[1:]
        assert answer["truncated"] is True and answer["withheld"] == {"not_accepted": 2}
        assert answer["accepted"] == 4


async def test_a_reading_corrected_after_the_day_is_gone_from_it_and_counted(monkeypatch):
    async with _Field(monkeypatch) as field:
        wrong = await field.reading(0.10)
        await field.reading(0.30, replaces=wrong, arrives=timedelta(days=3))
        answer = await field.day()
        assert answer["samples"] == []
        assert answer["withheld"] == {"replaced": 1, "received_after_the_day": 1}


async def test_another_tenant_and_a_day_to_come_get_nothing(monkeypatch):
    from fastapi import HTTPException

    async with _Field(monkeypatch) as field:
        await field.reading()
        ahead = datetime.now(UTC) + timedelta(hours=2)
        await field.reading(at=ahead)
        with pytest.raises(HTTPException) as refused:
            await field.day(tenant=str(uuid.uuid4()))
        assert refused.value.status_code == 404
        for day in (ahead.date(), date.max):
            answer = await field.day(day)
            assert (answer["samples"], answer["withheld"]) == ([], {})
            assert (answer["accepted"], answer["truncated"]) == (0, False)


async def test_a_day_that_is_not_over_ends_at_the_instant_it_is_asked_for(monkeypatch):
    async with _Field(monkeypatch) as field:
        from api.soil_telemetry import soil_moisture_day

        early = await field.reading(at=NOON - timedelta(hours=1))
        late = await field.reading(at=NOON + timedelta(hours=1))

        async def shown(**asked):
            day = await soil_moisture_day(field.admin, field.tenant, field.id, DAY, **asked)
            return [s["observation_id"] for s in day["samples"]]

        assert await shown(now=NOON) == [early]
        assert await shown() == [early, late]


async def test_without_a_day_the_route_answers_as_before(monkeypatch):
    async with _Field(monkeypatch) as field:
        assert await field.day(None) == {"field_id": field.id, "reading": None}
        await field.reading(0.2)
        newest = await field.reading(0.22, at=NOON + timedelta(hours=1), quality="uncalibrated")
        reading = (await field.day(None))["reading"]
        assert (reading["observation_id"], reading["soil_moisture_pct"]) == (newest, 22.0)
