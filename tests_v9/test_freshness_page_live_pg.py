"""Compare batched freshness signals and the per-field reads on the migrated tenant schema."""

import asyncio
import json
import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

pytestmark = pytest.mark.integration


async def _seed(conn, tenant, other, prefix):
    await conn.execute(
        """INSERT INTO fields (field_id, name, tenant_id)
           SELECT $1 || lpad(n::text, 3, '0'), 'test ' || n::text, $2::uuid
           FROM generate_series(1, 205) n ORDER BY n DESC""",
        prefix,
        tenant,
    )
    await conn.execute(
        "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, 'foreign', $2)",
        prefix + "foreign",
        other,
    )
    await conn.executemany(
        """INSERT INTO imagery_automation_fields
           (field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north, last_ndvi_date)
           VALUES ($1, $2, 0, 0, 1, 1, '2025-01-01')""",
        [(prefix + "001", tenant), (prefix + "002", other)],
    )
    for key, field_id, lat, fetched in (
        ("old", "001", 1, "2025-01-01T20:00:00+03"),
        ("undated", "001", 2, None),
        ("new", "001", 3, "2025-01-02T01:00:00+03"),
        ("unknown", "002", 4, None),
        ("other-tenant", "foreign", 5, "2025-01-09T00:00:00+00"),
    ):
        # Registered before any of the fetches below (an earlier fetch does not count).
        await conn.execute(
            "INSERT INTO weather_automation_locations (location_key, lat, lon, field_id, "
            "registered_at) VALUES ($1, $3, 1, $2, '2024-12-31T00:00:00+00')",
            prefix + key,
            prefix + field_id,
            lat,
        )
        await conn.execute(
            "INSERT INTO weather_automation_cache (location_key, data_json, fetched_at) "
            "VALUES ($1, $3::jsonb, $2::text::timestamptz)",
            prefix + key,
            fetched,
            json.dumps({"location": key}),
        )

    # First field has newer invalid/non-sensor/rejected/foreign measurements. In the second
    # field the 50 newest eligible candidates are invalid, so even its older valid row is hidden.
    insert_soil = """
        INSERT INTO soil_observations (
            observation_id, idempotency_key, contract_version, tenant_id, field_id, property,
            value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,
            source_type, quality_status, confidence
        ) VALUES (
            $1, $1, 'soil-observation.v1', $2, $3, $4, $5::jsonb, $6, 0, 10,
            '2025-01-01 00:00:00+00'::timestamptz + $7::int * interval '1 hour', now(),
            $8, $9, 1
        )
    """
    observations = [
        (tenant, "001", "soil_moisture", "0.42", "m3/m3", 1, "sensor", "accepted"),
        (tenant, "001", "soil_moisture", "2", "m3/m3", 2, "sensor", "accepted"),
        (tenant, "001", "soil_moisture", "45", "%", 3, "lab", "accepted"),
        (tenant, "001", "soil_moisture", "45", "%", 4, "sensor", "rejected"),
        (tenant, "001", "soil_temperature", "45", "%", 5, "sensor", "accepted"),
        (other, "001", "soil_moisture", "45", "%", 6, "sensor", "accepted"),
        (tenant, "002", "soil_moisture", "44", "%", 1, "sensor", "accepted"),
        (tenant, "001", "soil_moisture", "45", "%", 8, "sensor", "accepted"),  # corrected below
    ]
    observations.extend(
        (tenant, "002", "soil_moisture", "101", "%", hour, "sensor", "accepted")
        for hour in range(2, 52)
    )
    await conn.executemany(
        insert_soil,
        [
            (prefix + str(index), tid, prefix + field, prop, value, unit, hour, source, quality)
            for index, (tid, field, prop, value, unit, hour, source, quality) in enumerate(
                observations
            )
        ],
    )
    await conn.execute(
        "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
        " replacement_observation_id, reason) VALUES ($1, $2, $3, 'corrected')",
        tenant,
        prefix + "7",
        prefix + "0",
    )


async def _per_field_rows(conn, tenant):
    from api.field_context import _latest_soil_moisture

    fields = await conn.fetch(
        "SELECT field_id FROM fields WHERE tenant_id=$1 ORDER BY field_id", tenant
    )
    rows = []
    for field in fields:
        field_id = field["field_id"]
        ndvi = await conn.fetchval(
            # The image's day begins at midnight UTC, whatever the session's time zone.
            "SELECT extract(epoch FROM last_ndvi_date::timestamp AT TIME ZONE 'UTC') "
            "FROM imagery_automation_fields WHERE field_id=$1",
            field_id,
        )
        soil = await _latest_soil_moisture(conn, field_id)
        weather = await conn.fetchval(
            "SELECT extract(epoch FROM max(c.fetched_at)) FROM weather_automation_cache c "
            "JOIN weather_automation_locations l USING (location_key) WHERE l.field_id=$1 "
            "AND (l.registered_at IS NULL OR c.fetched_at >= l.registered_at)",
            field_id,
        )
        rows.append(
            (
                field_id,
                float(ndvi) if ndvi is not None else None,
                soil.recorded_at.timestamp() if soil else None,
                float(weather) if weather is not None else None,
            )
        )
    return rows


@pytest.fixture
def database_urls():
    admin_url = os.getenv("TEST_DATABASE_ADMIN_URL")
    app_url = os.getenv("TEST_DATABASE_URL")
    if not admin_url or not app_url:
        reason = "requires migrated PostgreSQL and both admin and restricted application URLs"
        if os.getenv("FRESHNESS_CERTIFICATION_REQUIRED") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return admin_url, app_url


@pytest.fixture
async def weather_rows(database_urls):
    import asyncpg

    admin_url, app_url = database_urls
    app = await asyncpg.connect(app_url)
    try:
        role = await app.fetchval(
            "SELECT quote_ident(rolname) FROM pg_roles "
            "WHERE rolname = current_user AND NOT (rolsuper OR rolbypassrls)"
        )
        assert role, "the freshness comparison requires a restricted application role"
    finally:
        await app.close()

    conn = await asyncpg.connect(admin_url)
    transaction = conn.transaction()
    await transaction.start()
    try:
        tenant, other = uuid4(), uuid4()
        prefix = uuid4().hex[:16]
        await _seed(conn, tenant, other, prefix)
        yield conn, tenant, prefix, role
    finally:
        await transaction.rollback()
        await conn.close()


async def test_a_busy_surface_sensor_does_not_hide_a_dry_deeper_layer(weather_rows):
    """The newest 50 readings of a field were all of one depth; irrigation advice read those."""
    from api.field_context import _latest_soil_moisture

    conn, tenant, prefix, role = weather_rows
    field = prefix + "001"
    insert = """INSERT INTO soil_observations (
            observation_id, idempotency_key, contract_version, tenant_id, field_id, property,
            value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,
            source_type, quality_status, confidence
        ) SELECT k, k, 'soil-observation.v1', $1, $2, 'soil_moisture', to_jsonb($3::float8), '%',
            $4::float8, $4::float8 + 20,
            '2025-06-01 12:00+00'::timestamptz - n * $5::float8 * interval '1 minute', now(),
            'sensor', 'accepted', 1
        FROM (SELECT n, gen_random_uuid()::text AS k FROM generate_series($6::int, $7::int) n) i"""
    await conn.execute(insert, tenant, field, 38.0, 0.0, 1.0, 0, 59)  # each minute for an hour
    await conn.execute(insert, tenant, field, 14.0, 40.0, 60.0, 2, 3)  # two and three hours old
    await conn.execute(insert, tenant, field, 9.0, 60.0, 60.0, 5, 6)  # past the sensor's age
    await conn.execute(f"SET LOCAL ROLE {role}")
    await conn.execute("SELECT set_config('app.current_tenant', $1::text, true)", str(tenant))
    reading = await _latest_soil_moisture(conn, field, root_zone=True)
    assert (reading.value_pct, reading.depth_from_cm) == (14.0, 40.0)
    assert (await _latest_soil_moisture(conn, field)).value_pct == 38.0
    # A device that named no depth stands in the default band: both readers say so.
    assert reading.depth_declared is None
    await conn.execute("RESET ROLE")
    await conn.execute(
        "UPDATE soil_observations SET provenance = provenance || '{\"depth_declared\": false}'"
        " WHERE field_id = $1",
        field,
    )
    await conn.execute(f"SET LOCAL ROLE {role}")
    for root_zone in (True, False):
        found = await _latest_soil_moisture(conn, field, root_zone=root_zone)
        assert found.as_dict()["depth_declared"] is False
    # Fifty newer readings nobody can use hide it no more than fifty good ones do; a rejected one
    # never counts.
    await conn.execute("RESET ROLE")
    await conn.execute(insert, tenant, field, 900.0, 0.0, 1.0, -60, -1)
    await conn.execute(insert, tenant, field, 2.0, 40.0, 1.0, -70, -70)
    await conn.execute(
        "UPDATE soil_observations SET quality_status = 'rejected'"
        " WHERE field_id = $1 AND value_json = '2'::jsonb",
        field,
    )
    await conn.execute(f"SET LOCAL ROLE {role}")
    reading = await _latest_soil_moisture(conn, field, root_zone=True)
    assert (reading.value_pct, reading.depth_from_cm) == (14.0, 40.0)
    await conn.execute("RESET ROLE")


async def test_the_driest_current_layer_is_read_from_the_readings_of_this_field(weather_rows):
    """More than fifty newer surface readings: every depth is asked for by itself."""
    from api.device_registry import get_device_type
    from api.field_context import _latest_soil_moisture

    conn, tenant, prefix, role = weather_rows
    limit = get_device_type("soil_moisture_sensor")["max_reading_age_s"] / 60
    await conn.execute("SELECT set_config('app.current_tenant', $1::text, true)", str(tenant))

    async def put(field, value, minutes, *, band=(40, 60), source="sensor", replaces=None):
        """Readings of one value, each so many minutes before noon; the key of the last one."""
        for minute in minutes:
            key = str(uuid4())
            await conn.execute(
                """INSERT INTO soil_observations (observation_id, idempotency_key,
                    contract_version, tenant_id, field_id, property, value_json, unit,
                    depth_from_cm, depth_to_cm, observed_at, received_at, source_type,
                    quality_status, confidence)
                VALUES ($1, $1, 'soil-observation.v1', $2, $3, 'soil_moisture',
                    to_jsonb($4::float8), '%', $5, $6, '2025-06-01 12:00+00'::timestamptz
                    - $7::float8 * interval '1 minute', now(), $8, 'accepted', 1)""",
                key,
                tenant,
                prefix + field,
                value,
                *band,
                minute,
                source,
            )
        if replaces:
            await conn.execute(
                "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
                " replacement_observation_id, reason) VALUES ($1, $2, $3, 'corrected')",
                tenant,
                replaces,
                key,
            )
        return key

    async def told(field):
        await conn.execute(f"SET LOCAL ROLE {role}")
        reading = await _latest_soil_moisture(conn, prefix + field, root_zone=True)
        await conn.execute("RESET ROLE")
        return reading and (reading.value_pct, reading.depth_from_cm, reading.depth_to_cm)

    top = (0, 20)
    for field in ("alone", "typed", "deep", "wide", "fixed"):
        await put(field, 38.0, range(60), band=top)
    # A dry layer of the neighbour, and a figure a person typed, are not this field's sensor.
    await put("neighbour", 5.0, [120])
    assert await told("alone") == (38.0, *top)
    await put("typed", 3.0, [120], source="manual")
    assert await told("typed") == (38.0, *top)
    # Of a busy deep layer the newest readings count, past one that cannot be read.
    await put("deep", 900.0, [100])
    await put("deep", 14.0, [101])
    await put("deep", 30.0, range(102, 160))
    assert await told("deep") == (14.0, 40.0, 60.0)
    # Two layers may begin at one depth.
    await put("wide", 12.0, [120], band=(0, 60))
    assert await told("wide") == (12.0, 0.0, 60.0)
    # No surface reading can be read: the layer is current beside the oldest of the fifty.
    await put("broken", 900.0, range(0, 100, 2), band=top)
    await put("broken", 16.0, [97 + limit])
    assert await told("broken") == (16.0, 40.0, 60.0)
    await put("broken", 11.0, [99 + limit], band=(60, 80))
    assert await told("broken") == (16.0, 40.0, 60.0)
    # A corrected reading is not a reading any more, neither here nor in the newest fifty.
    wrong = await put("fixed", 6.0, [120])
    assert await told("fixed") == (6.0, 40.0, 60.0)
    await put("fixed", 25.0, [120], replaces=wrong)
    assert await told("fixed") == (25.0, 40.0, 60.0)
    wrong = await put("few", 6.0, [0])
    await put("few", 25.0, [1], replaces=wrong)
    assert await told("few") == (25.0, 40.0, 60.0)
    assert await told("empty") is None


async def test_a_correction_of_another_tenant_hides_no_reading(weather_rows):
    """The queries say it themselves, for a connection that sees the rows of every tenant."""
    from api.field_context import _latest_soil_moisture
    from api.freshness_store import read_freshness_page

    conn, tenant, prefix, _ = weather_rows
    field = prefix + "001"
    insert = """INSERT INTO soil_observations (observation_id, idempotency_key, contract_version,
            tenant_id, field_id, property, value_json, unit, depth_from_cm, depth_to_cm,
            observed_at, received_at, source_type, quality_status, confidence)
        SELECT k, k, 'soil-observation.v1', $1, $2, 'soil_moisture', to_jsonb($3::float8), '%',
            $4::float8, $4::float8 + 20,
            '2025-06-01 12:00+00'::timestamptz - n * interval '1 minute', now(),
            'sensor', 'accepted', 1
        FROM (SELECT n, gen_random_uuid()::text AS k FROM generate_series(0, $5::int) n) i
        RETURNING observation_id, observed_at"""

    async def put(value, depth, last):
        rows = await conn.fetch(insert, tenant, field, value, depth, last)
        await conn.executemany(
            "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
            " replacement_observation_id) VALUES ($1, $2, $3)",
            [(uuid4(), row["observation_id"], prefix + "0") for row in rows],
        )

    async def told():
        reading = await _latest_soil_moisture(conn, field, root_zone=True)
        return reading.value_pct, reading.depth_from_cm

    await put(14.0, 40.0, 0)
    assert await told() == (14.0, 40.0)
    noon = datetime(2025, 6, 1, 12, tzinfo=UTC).timestamp()
    assert [row[2] for row in await read_freshness_page(conn, tenant, None) if row[0] == field] == [
        noon
    ]
    # With a busy depth every depth is asked for by itself, and that query says it too.
    await put(38.0, 0.0, 59)
    assert await told() == (14.0, 40.0)


async def test_batch_matches_scoped_per_field_reads_with_two_queries_per_page(weather_rows):
    from api.freshness_store import PAGE_SIZE, read_freshness_page

    conn, tenant, prefix, role = weather_rows
    # Explicit tenant predicates also protect inputs when the connection can see every row.
    privileged = await read_freshness_page(conn, tenant, None)
    assert privileged[0][2] == datetime(2025, 1, 1, 1, tzinfo=UTC).timestamp()
    assert privileged[1][1:] == (None, None, None)

    # Same transaction keeps both tenants' data private to this test, including on failure.
    await conn.execute(f"SET LOCAL ROLE {role}")
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
    await conn.execute("SET LOCAL TIME ZONE 'Asia/Riyadh'")
    old_queries, page_queries, empty_queries = [], [], []
    with conn.query_logger(old_queries.append):
        baseline = await _per_field_rows(conn, tenant)
    rows, sizes = [], []
    with conn.query_logger(page_queries.append):
        while True:
            page = await read_freshness_page(conn, tenant, rows[-1][0] if rows else None)
            rows.extend(page)
            sizes.append(len(page))
            if len(page) < PAGE_SIZE:
                break
    with conn.query_logger(empty_queries.append):
        assert await read_freshness_page(conn, tenant, rows[-1][0]) == []
    await asyncio.sleep(0)  # asyncpg schedules synchronous query loggers with call_soon.

    assert sizes == [100, 100, 5]
    assert len(old_queries) == 616  # One field list + three reads per field.
    assert len(page_queries) == 6
    assert len(empty_queries) == 1
    assert rows == baseline
    assert [row[0] for row in rows] == [prefix + f"{i:03}" for i in range(1, 206)]
    assert rows[0][1:] == (
        datetime(2025, 1, 1, tzinfo=UTC).timestamp(),  # its own day, not the session's
        datetime(2025, 1, 1, 1, tzinfo=UTC).timestamp(),
        datetime(2025, 1, 1, 22, tzinfo=UTC).timestamp(),
    )
    assert all(row[1:] == (None, None, None) for row in rows[1:])


async def test_projection_uses_only_dated_weather_for_age_and_et0(weather_rows, monkeypatch):
    from api import field_state_projection

    conn, tenant, prefix, role = weather_rows
    payloads = []

    async def capture_et0(payload, *args, **kwargs):
        payloads.append(json.loads(payload)["location"])
        return None

    monkeypatch.setattr(field_state_projection, "_et0_from_weather_payload", capture_et0)
    await conn.execute(f"SET LOCAL ROLE {role}")
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
    now = await conn.fetchval("SELECT now()")
    latest = datetime(2025, 1, 1, 22, tzinfo=UTC)
    ages = []
    for field in ("001", "002", "foreign"):
        result = await field_state_projection.recompute_field_state(conn, prefix + field)
        ages.append(result["state"]["inputs"]["weather_age_hours"])
    assert (ages, payloads) == (
        [pytest.approx((now - latest).total_seconds() / 3600), None, None],
        ["new"],
    )


async def test_dual_etc_uses_owned_ndvi_date_under_rls(weather_rows, monkeypatch):
    """Actual owner reads and FAO-56; weather/initial agronomy are synthetic inputs."""
    from datetime import date

    from api import field_state_projection as projection
    from core.season_phenology import resolve_crop_id

    conn, tenant, prefix, role = weather_rows
    today = date.today()
    planted = today - timedelta(days=60)
    cases = [
        (0, 0.62),
        (14, 0.62),
        (15, 0.62),
        (40, 0.85),
        (-1, 0.62),  # one day ahead: accepted, for a difference of clocks
        (-2, 0.62),
        (None, 0.62),
        (0, None),
        (0, 0.0),
    ]
    rows = []
    for index, (age, mean) in enumerate(cases, start=3):
        field_id = prefix + f"{index:03d}"
        observed = today - timedelta(days=age) if age is not None else None
        await conn.execute(
            "UPDATE fields SET crop='قمح', planting_date=$2, lat=15.5, lon=44,"
            " elevation_m=1200 WHERE field_id=$1",
            field_id,
            planted,
        )
        rows.append((field_id, tenant, today, observed, mean))
    foreign = prefix + "foreign"
    foreign_tenant = await conn.fetchval("SELECT tenant_id FROM fields WHERE field_id=$1", foreign)
    assert foreign_tenant != tenant
    await conn.executemany(
        "INSERT INTO imagery_automation_fields"
        " (field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north,"
        " last_image_date, last_ndvi_date, last_ndvi_mean)"
        " VALUES ($1, $2, 44, 15, 44.1, 15.1, $3, $4, $5)",
        [*rows, (foreign, foreign_tenant, today, today, 0.91)],
    )
    # Non-vacuous RLS control: the foreign measurement exists before role switch.
    assert await conn.fetchval(
        "SELECT last_ndvi_mean FROM imagery_automation_fields WHERE field_id=$1", foreign
    ) == pytest.approx(0.91)
    await conn.execute(f"SET LOCAL ROLE {role}")
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))

    payload = {
        "temp_max_c": 34.0,
        "temp_min_c": 18.0,
        "rh_mean_pct": 30.0,
        "wind_mean_10m_ms": 4.0,
        "solar_radiation_mj_m2": 25.0,
    }
    truths = {"et0_mm": 7.5, "etc_mm": 6.0, "etc_demand_class": "medium", "kc": 0.8}
    dates = []

    async def weather(*args, **kwargs):
        assert kwargs["tenant_id"] == tenant
        dates.append(kwargs["as_of"])
        return payload, 7.5

    monkeypatch.setattr(projection, "_dual_weather_inputs", weather)
    monkeypatch.setattr(
        projection, "_compose_agronomic", lambda *a, **kw: {"operational_truths": truths}
    )
    monkeypatch.setenv("FEATURE_CANONICAL_ETC_DUAL", "1")
    for field_id, _, _, observed, mean in rows:
        dates.clear()
        state = (await projection.recompute_field_state(conn, field_id, persist=False))["state"]
        assert len(dates) == 1
        as_of = dates[0]
        expected = mean if observed is not None and -1 <= (as_of - observed).days <= 14 else None
        reference = projection.canonical_water(truths)
        projection._apply_canonical_etc_dual(
            reference,
            resolve_crop_id("قمح"),
            (as_of - planted).days,
            7.5,
            payload,
            15.5,
            expected,
            day_of_year=as_of.timetuple().tm_yday,
        )
        water = state["water"]
        assert water["etc_source"] == reference["etc_source"] == "dual_kc"
        for key in ("kcb", "ke", "etc_mm", "dual_assumptions"):
            assert water[key] == reference[key], field_id
        assert state["remote_sensing"]["ndvi_mean"] == mean
        assert state["remote_sensing"]["ndvi_date"] == (
            observed.isoformat() if observed is not None else None
        )

    dates.clear()
    denied = (await projection.recompute_field_state(conn, foreign, persist=False))["state"]
    assert denied["remote_sensing"]["available"] is False
    assert "water" not in denied
    assert dates == []


async def test_cache_restart_restores_dated_locations_and_keeps_undated_tracked(
    weather_rows, caplog
):
    from api.weather_automation import WeatherAutomation

    conn, tenant, _, role = weather_rows
    await conn.execute(f"SET LOCAL ROLE {role}")
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    weather = WeatherAutomation()
    weather.set_pool(pool)
    with caplog.at_level(logging.WARNING, logger="sahool.weather_automation"):
        await weather.load_from_db()

    assert caplog.messages == []
    assert weather.registered_count() == 4
    assert weather.get_cached(1, 1).data == {"location": "old"}
    assert weather.get_cached(3, 1).data == {"location": "new"}
    assert weather.get_cached(3, 1).fetched_at == datetime(2025, 1, 1, 22, tzinfo=UTC).timestamp()
    assert weather.get_cached(2, 1) is None
    assert weather.get_cached(4, 1) is None
    assert weather.get_cached(5, 1) is None


async def test_scheduler_records_partial_run_and_resumes_with_next_tenant(
    database_urls, monkeypatch, caplog
):
    import asyncpg
    from api import freshness_store, main, scheduler
    from core import automation_ledger

    _, app_url = database_urls
    tenants = [str(uuid4()), str(uuid4())]
    calls = []
    tasks = {}
    ledger = automation_ledger.RunLedger()

    async def list_tenants(_pool, *, sweep):
        return tenants

    async def read_page(conn, tenant, after):
        actual_tenant = await conn.fetchval("SELECT current_setting('app.current_tenant')")
        assert actual_tenant == tenant
        calls.append((tenant, after))
        if tenant == tenants[0]:
            # Abort the first transaction on the server; the pool must recover for tenant two.
            await conn.fetchval("SELECT 1 / 0")
        if after is None:
            return [(f"f{i:03}", None, None, None) for i in range(freshness_store.PAGE_SIZE)]
        return [("f100", 1.0, None, 1.0)]

    monkeypatch.setattr(automation_ledger, "LEDGER", ledger)
    monkeypatch.setattr(scheduler, "list_sweep_tenant_ids", list_tenants)
    monkeypatch.setattr(
        scheduler, "register_default_tasks", lambda **registered: tasks.update(registered)
    )
    monkeypatch.setattr(scheduler, "cluster_singleton", lambda callback, **_kwargs: callback)
    monkeypatch.setattr(scheduler.scheduler, "start", lambda: None)
    monkeypatch.setattr(freshness_store, "read_freshness_page", read_page)
    monkeypatch.setattr(main, "_DB_POOL", None)
    await main._start_scheduler()
    async with asyncpg.create_pool(app_url, min_size=1, max_size=1) as pool:
        monkeypatch.setattr(main, "_DB_POOL", pool)
        with caplog.at_level(logging.WARNING):
            await tasks["check_decision_freshness"]()

    assert calls == [(tenants[0], None), (tenants[1], None), (tenants[1], "f099")]
    record = ledger.recent()[0]
    assert record["status"] == "partial"
    assert record["fields_total"] == record["evaluated"] == 101
    assert record["errored"] == 0
    assert record["errors"] == [{"tenant_id": tenants[0], "error": "division by zero"}]
    assert any("f100" in line and "stale_ndvi, stale_weather" in line for line in caplog.messages)


async def test_weather_age_counts_from_the_observation_not_the_refetch(database_urls):
    """R-DX02: a re-fetch of an old reading must not read as fresh in either SQL reader.

    ``fetched_at`` is now, the payload's ``observed_at_epoch`` is 696 h ago. Both the field-state
    projection and the batched freshness page take the older instant; a row without a
    usable epoch keeps the fetch age (and a malformed or out-of-range one never errors).
    """
    import asyncpg
    from api.field_state_projection import gather_field_freshness
    from api.freshness_store import read_freshness_page

    admin_url, _ = database_urls
    conn = await asyncpg.connect(admin_url)
    transaction = conn.transaction()
    await transaction.start()
    try:
        tenant = uuid4()
        prefix = uuid4().hex[:16]
        now = await conn.fetchval("SELECT now()")
        observed = (now - timedelta(hours=696)).timestamp()
        payloads = {
            "a-old": json.dumps({"observed_at_epoch": observed, "quality_status": "degraded"}),
            "b-legacy": json.dumps({"location": "legacy"}),
            "c-malformed": json.dumps({"observed_at_epoch": "2026-13-45T99:00:00+00:00"}),
            "d-out-of-range": '{"observed_at_epoch": 1e400}',
            "e-future": json.dumps({"observed_at_epoch": now.timestamp() + 3600}),
            "f-boolean": json.dumps({"observed_at_epoch": True}),
        }
        for lat, (suffix, payload) in enumerate(payloads.items(), start=1):
            await conn.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2)",
                prefix + suffix,
                tenant,
            )
            await conn.execute(
                "INSERT INTO weather_automation_locations (location_key, lat, lon, field_id, registered_at) "
                "VALUES ($1, $2, 1, $1, now())",
                prefix + suffix,
                lat,
            )
            await conn.execute(
                "INSERT INTO weather_automation_cache (location_key, data_json, fetched_at) "
                "VALUES ($1, $2::jsonb, now())",
                prefix + suffix,
                payload,
            )

        old = await gather_field_freshness(conn, prefix + "a-old")
        assert old["weather_age_hours"] == pytest.approx(696, abs=1e-6)
        assert old["weather_quality_status"] == "degraded"
        assert old["weather_age_basis"] == "observation"
        assert old["weather_observation_age_hours"] == pytest.approx(696)
        assert old["weather_fetch_age_hours"] == pytest.approx(0)
        for suffix in ("b-legacy", "c-malformed", "d-out-of-range", "e-future", "f-boolean"):
            fresh = await gather_field_freshness(conn, prefix + suffix)
            assert fresh["weather_age_hours"] == pytest.approx(0, abs=1e-6)
            assert fresh["weather_quality_status"] is None
            assert fresh["weather_age_basis"] == "fetch_only"
            assert fresh["weather_observation_age_hours"] is None
            assert fresh["weather_fetch_age_hours"] == pytest.approx(0)

        page = await read_freshness_page(conn, str(tenant), None)
        weather_at = {row[0]: row[3] for row in page}
        assert weather_at[prefix + "a-old"] == pytest.approx(observed)
        for suffix in ("b-legacy", "c-malformed", "d-out-of-range", "e-future", "f-boolean"):
            assert weather_at[prefix + suffix] == pytest.approx(now.timestamp())
    finally:
        await transaction.rollback()
        await conn.close()


async def test_shared_cell_weather_fetched_before_a_fields_registration_is_not_its_weather(
    database_urls, monkeypatch
):
    """v309: tenants registered in one cell share its cache. A reading fetched before a
    field's own registration exists only because another tenant held the cell, so neither
    SQL freshness reader nor the cached-weather gate counts it: the late field sees what a
    free cell would give it until the next fetch, and then the shared reading. That holds for
    every reader of the row: its age, its quality declaration, and the payload the projection
    derives ET0 from.
    """
    import api.main  # noqa: F401 - resolves the router import cycle
    import asyncpg
    from api import field_state_projection
    from api.field_state_projection import gather_field_freshness
    from api.freshness_store import read_freshness_page
    from api.routers.automation import _tenant_tracks_location_on

    admin_url, _ = database_urls
    conn = await asyncpg.connect(admin_url)
    transaction = conn.transaction()
    await transaction.start()
    try:
        early, late = uuid4(), uuid4()
        prefix = uuid4().hex[:16]
        lat, lon = round(20 + early.int % 5000 / 1000, 3), round(50 + late.int % 5000 / 1000, 3)
        key = f"{lat},{lon}"
        assert not await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM weather_automation_cache WHERE location_key = $1)", key
        ), "synthetic location collision"
        fetched = await conn.fetchval("SELECT now() - interval '2 hours'")
        for suffix, tenant, registered in (
            ("early", early, 3),
            ("late", late, 1),
        ):
            await conn.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2)",
                prefix + suffix,
                tenant,
            )
            await conn.execute(
                "INSERT INTO weather_automation_locations "
                "(location_key, lat, lon, field_id, registered_at) "
                "VALUES ($1, $2, $3, $4, now() - make_interval(hours => $5))",
                key,
                lat,
                lon,
                prefix + suffix,
                registered,
            )
        await conn.execute(
            "INSERT INTO weather_automation_cache (location_key, data_json, fetched_at) "
            "VALUES ($1, $3::jsonb, $2)",
            key,
            fetched,
            json.dumps({"quality_status": "degraded", "reading": "shared"}),
        )
        et0_payloads: list[str] = []

        async def capture_et0(payload, *args, **kwargs):
            et0_payloads.append(json.loads(payload)["reading"])
            return None

        monkeypatch.setattr(field_state_projection, "_et0_from_weather_payload", capture_et0)

        async def projected_et0_reads(suffix):
            et0_payloads.clear()
            await field_state_projection.recompute_field_state(conn, prefix + suffix, persist=False)
            return list(et0_payloads)

        async def seen(tenant, suffix, fetched_epoch):
            state = await gather_field_freshness(conn, prefix + suffix)
            page = {row[0]: row[3] for row in await read_freshness_page(conn, str(tenant), None)}
            gate = await _tenant_tracks_location_on(conn, str(tenant), lat, lon, fetched_epoch)
            return state["weather_age_hours"], page[prefix + suffix], gate

        age, weather_at, gate = await seen(early, "early", fetched.timestamp())
        assert age == pytest.approx(2, abs=1e-3)
        assert weather_at == pytest.approx(fetched.timestamp())
        assert gate is True
        assert await seen(late, "late", fetched.timestamp()) == (None, None, False)
        quality = {
            suffix: (await gather_field_freshness(conn, prefix + suffix))["weather_quality_status"]
            for suffix in ("early", "late")
        }
        assert quality == {"early": "degraded", "late": None}
        assert await projected_et0_reads("early") == ["shared"]
        assert await projected_et0_reads("late") == []
        assert await _tenant_tracks_location_on(conn, str(late), lat, lon) is True

        refetched = await conn.fetchval(
            "UPDATE weather_automation_cache SET fetched_at = now() WHERE location_key = $1 "
            "RETURNING fetched_at",
            key,
        )
        age, weather_at, gate = await seen(late, "late", refetched.timestamp())
        assert age == pytest.approx(0, abs=1e-3)
        assert weather_at == pytest.approx(refetched.timestamp())
        assert gate is True
        late_fresh = await gather_field_freshness(conn, prefix + "late")
        assert late_fresh["weather_quality_status"] == "degraded"
        assert await projected_et0_reads("late") == ["shared"]
    finally:
        await transaction.rollback()
        await conn.close()


async def test_cached_weather_is_served_only_for_a_cell_the_callers_tenant_tracks():
    """GET /automation/weather/cached read the process-wide cache keyed by lat/lon alone, so
    tenant B read tenant A's field weather and a 200/404 revealed where A has fields. The
    route now asks this reader first: a location registered for a field of the caller's
    tenant. A location with no field (visible to every tenant under the v73 policy) and one
    bound to another tenant's field do not count. Run as a throwaway NOBYPASSRLS role.
    """
    asyncpg = pytest.importorskip("asyncpg")
    dsn = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
        "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
    )
    try:
        conn = await asyncpg.connect(dsn, timeout=5)
    except Exception as exc:  # noqa: BLE001 - no database here is a declared skip
        pytest.skip(f"declared skip (not a pass): {type(exc).__name__}")
    import api.main  # noqa: F401 - resolves the router import cycle
    from api.routers.automation import _tenant_tracks_location_on

    transaction = conn.transaction()
    await transaction.start()
    try:
        tenant_a, tenant_b = str(uuid4()), str(uuid4())
        prefix = uuid4().hex[:12]
        role = f"dx01_{prefix}"
        for field_id, tenant in ((prefix + "a", tenant_a), (prefix + "b", tenant_b)):
            await conn.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field_id,
                tenant,
            )
        cells = {"a": (15.111, 44.111, prefix + "a"), "null": (15.222, 44.222, None)}
        for lat, lon, field_id in cells.values():
            await conn.execute(
                "INSERT INTO weather_automation_locations (location_key, lat, lon, field_id) "
                "VALUES ($1, $2, $3, $4)",
                f"{round(lat, 3)},{round(lon, 3)}",
                lat,
                lon,
                field_id,
            )
        await conn.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT SELECT ON fields, weather_automation_locations TO "{role}";'
            f'SET LOCAL ROLE "{role}"'
        )

        async def tracks(tenant, lat, lon):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            return await _tenant_tracks_location_on(conn, tenant, lat, lon)

        assert await tracks(tenant_a, 15.1112, 44.1109) is True  # same rounded cell
        assert await tracks(tenant_b, 15.111, 44.111) is False  # A's field cell
        # NULL-field rows are visible to B under RLS but are no tenant's registration
        assert await tracks(tenant_b, 15.222, 44.222) is False
        assert await tracks(tenant_a, 15.222, 44.222) is False
        assert await tracks(tenant_b, 10.0, 40.0) is False
    finally:
        await transaction.rollback()
        await conn.close()


async def test_weather_registration_proves_persisted_field_on_real_pg(database_urls, monkeypatch):
    """Exercise the actual tenant transaction using a restricted asyncpg pool.

    Lab receipt 1875-v2: registrations were unique per rounded cell across tenants, so the
    answer (``registered`` and ``total_registered``) told a caller whether another tenant
    already held the cell. Since v309 a registration is unique per (cell, field): each
    tenant's answer depends on its own rows only, and a neighbour's rows stay invisible.

    Auth uses the test dependency, not JWT. Only uniquely seeded synthetic rows
    are committed and cleaned up. No live weather provider is contacted.
    """
    import asyncpg
    import httpx
    from api import main
    from api.routers import automation
    from api.weather_automation import CachedWeather, WeatherAutomation
    from core.canonical_schemas import UserRole, UserSchema

    admin_url, app_url = database_urls
    tenants = [uuid4() for _ in range(5)]
    tenant_a, tenant_b, tenant_c, tenant_d, tenant_e = tenants
    prefix = uuid4().hex[:16]
    first, peer, foreign, lone, racer_d, racer_e = (
        prefix + suffix for suffix in ("a", "peer", "b", "c", "d", "e")
    )
    owners = {
        first: tenant_a,
        peer: tenant_a,
        foreign: tenant_b,
        lone: tenant_c,
        racer_d: tenant_d,
        racer_e: tenant_e,
    }
    weather = WeatherAutomation()
    monkeypatch.setattr(automation, "weather_automation", weather)
    lat = round(10 + (tenant_a.int % 5000) / 1000, 3)
    lon = round(40 + (tenant_b.int % 5000) / 1000, 3)
    key = weather._key_str(lat, lon)
    null_key = weather._key_str(lat + 0.01, lon)
    lone_lat, race_lat = lat + 0.02, lat + 0.03
    lone_key, race_key = weather._key_str(lone_lat, lon), weather._key_str(race_lat, lon)
    keys = [key, null_key, lone_key, race_key]
    admin = await asyncpg.connect(admin_url)
    seeded = False
    try:
        async with admin.transaction():
            assert not await admin.fetchval(
                "SELECT EXISTS (SELECT 1 FROM weather_automation_locations "
                "WHERE location_key = ANY($1::varchar[]))",
                keys,
            ), "synthetic location collision"
            for field_id, tenant in owners.items():
                await admin.execute(
                    "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2)",
                    field_id,
                    tenant,
                )
            await admin.execute(
                "INSERT INTO weather_automation_locations (location_key, lat, lon, field_id) "
                "VALUES ($1, $2, $3, NULL)",
                null_key,
                lat + 0.01,
                lon,
            )
        seeded = True
        async with asyncpg.create_pool(app_url, min_size=2, max_size=3) as pool:
            async with pool.acquire() as conn:
                assert await conn.fetchval(
                    "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles "
                    "WHERE rolname = current_user"
                )
                assert await conn.fetchval("SELECT row_security_active('fields')")
                assert await conn.fetchval(
                    "SELECT row_security_active('weather_automation_locations')"
                )
            saved_pool = main._DB_POOL
            main._DB_POOL = pool
            try:
                users = {
                    tenant: UserSchema(
                        tenant_id=str(tenant),
                        user_id=uuid4().hex,
                        role=UserRole.OWNER,
                        name_ar="اختبار",
                    )
                    for tenant in tenants
                }
                user = users[tenant_a]
                monkeypatch.setitem(
                    main.app.dependency_overrides, main.get_current_user, lambda: user
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:

                    async def register(field_id, latitude=lat):
                        response = await client.post(
                            "/api/v1/automation/weather/register",
                            params={"field_id": field_id, "lat": latitude, "lon": lon},
                        )
                        assert response.status_code == 200, response.text
                        return response.json()

                    def shape(body):
                        return {k: v for k, v in body.items() if k not in {"lat", "field_id"}}

                    assert (await register(first))["registered"] is True
                    again = await register(first, lat + 0.0001)
                    assert again["registered"] is True and again["total_registered"] == 1
                    body = await register(peer)
                    assert body["registered"] is True and body["total_registered"] == 2
                    body = await register(first, lat + 0.01)
                    assert body["registered"] is True and body["total_registered"] == 3

                    user = users[tenant_b]
                    beside = await register(foreign)
                    user = users[tenant_c]
                    alone = await register(lone, lone_lat)
                    assert beside["registered"] is True
                    assert beside["total_registered"] == 1
                    assert shape(beside) == shape(alone)
                    assert first not in str(beside) and peer not in str(beside)

                    user = users[tenant_b]
                    async with main.tenant_connection(user) as conn:
                        visible = await conn.fetch(
                            "SELECT field_id FROM weather_automation_locations "
                            "WHERE location_key = $1",
                            key,
                        )
                    assert [row["field_id"] for row in visible] == [foreign]

                    await admin.execute(
                        "INSERT INTO weather_automation_cache (location_key, data_json, fetched_at) "
                        "VALUES ($1, $2::jsonb, statement_timestamp() - interval '1 hour')",
                        key,
                        '{"temperature_c": 30}',
                    )
                    async with main.tenant_connection(user) as conn:
                        assert (
                            await conn.fetchval(
                                "SELECT data_json FROM weather_automation_cache "
                                "WHERE location_key = $1",
                                key,
                            )
                            is None
                        )
                        for field_id, hours in ((foreign, 2), (None, 0)):
                            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                                async with conn.transaction():
                                    await conn.execute(
                                        "INSERT INTO weather_automation_locations "
                                        "(location_key, lat, lon, field_id, registered_at) "
                                        "VALUES ($1, $2, $3, $4, statement_timestamp() - make_interval(hours => $5))",
                                        null_key,
                                        lat,
                                        lon,
                                        field_id,
                                        hours,
                                    )
                        assert (
                            await conn.execute(
                                "UPDATE weather_automation_locations SET registered_at = "
                                "statement_timestamp() - interval '2 hours' WHERE field_id = $1",
                                foreign,
                            )
                            == "UPDATE 0"
                        )

                    response = await client.post(
                        "/api/v1/automation/weather/register",
                        params={"field_id": first, "lat": lat, "lon": lon},
                    )
                    assert response.status_code == 404

                await admin.execute(
                    "UPDATE weather_automation_locations SET registered_at = now() - "
                    "interval '3 hours' WHERE location_key = $1 AND field_id = $2",
                    key,
                    first,
                )
                weather._cache[weather._key(lat, lon)] = CachedWeather(
                    lat, lon, {"temperature_c": 30}, time.time() - 3600
                )

                async def cached(tenant, latitude):
                    out = await automation.weather_cached_endpoint(
                        lat=latitude, lon=lon, user=users[tenant]
                    )
                    return getattr(out, "status_code", 200), getattr(out, "body", None)

                owner_read = await automation.weather_cached_endpoint(
                    lat=lat, lon=lon, user=users[tenant_a]
                )
                assert owner_read["found"] is True
                beside_read = await cached(tenant_b, lat)
                assert beside_read[0] == 404
                assert beside_read == await cached(tenant_c, lone_lat)

                raced = await asyncio.gather(
                    automation.weather_register_endpoint(
                        lat=race_lat, lon=lon, field_id=racer_d, user=users[tenant_d]
                    ),
                    automation.weather_register_endpoint(
                        lat=race_lat, lon=lon, field_id=racer_e, user=users[tenant_e]
                    ),
                )
                assert [body["registered"] for body in raced] == [True, True]
                assert [body["total_registered"] for body in raced] == [1, 1]
                assert shape(raced[0]) == shape(raced[1])

                assert weather.registered_count() == 4
                assert weather._key(lat, lon) in weather._locations
                rows = await admin.fetch(
                    "SELECT location_key, field_id FROM weather_automation_locations "
                    "WHERE location_key = ANY($1::varchar[])",
                    keys,
                )
                assert sorted(
                    (row["location_key"], row["field_id"] or "") for row in rows
                ) == sorted(
                    [
                        (key, first),
                        (key, peer),
                        (key, foreign),
                        (null_key, ""),
                        (null_key, first),
                        (lone_key, lone),
                        (race_key, racer_d),
                        (race_key, racer_e),
                    ]
                )
            finally:
                main._DB_POOL = saved_pool
    finally:
        try:
            if seeded:
                async with admin.transaction():
                    await admin.execute(
                        "DELETE FROM weather_automation_cache WHERE location_key = $1", key
                    )
                    await admin.execute(
                        "DELETE FROM weather_automation_locations "
                        "WHERE (location_key = ANY($1::varchar[]) AND field_id = ANY($2::varchar[])) "
                        "OR (location_key = $3 AND field_id IS NULL)",
                        keys,
                        list(owners),
                        null_key,
                    )
                    await admin.execute(
                        "DELETE FROM fields WHERE field_id = ANY($1::varchar[]) "
                        "AND tenant_id = ANY($2::uuid[])",
                        list(owners),
                        tenants,
                    )
        finally:
            await admin.close()


@pytest.mark.parametrize("reverse", [False, True])
async def test_imagery_registration_committed_tenant_intent_pg(database_urls, monkeypatch, reverse):
    """Real ASGI and PostgreSQL tenant transactions, not a connection substitute."""
    from urllib.parse import urlparse, urlunparse

    import asyncpg
    import httpx
    from api import main
    from api.imagery_automation import ImageryAutomation
    from api.routers import automation
    from core.canonical_schemas import UserRole, UserSchema

    admin_url, _ = database_urls
    parsed = urlparse(admin_url)
    db_name = parsed.path.lstrip("/")
    asgi_role = f"r29_asgi_{uuid4().hex[:10]}"
    asgi_pw = f"pw_{uuid4().hex}"
    host = parsed.hostname or "localhost"
    port = f":{parsed.port}" if parsed.port else ""
    asgi_url = urlunparse(parsed._replace(netloc=f"{asgi_role}:{asgi_pw}@{host}{port}"))
    tenants = [uuid4(), uuid4()]
    if reverse:
        tenants.reverse()
    tenant, peer = tenants
    prefix = uuid4().hex[:16]
    own, existing, foreign, legacy, failed = [
        prefix + suffix for suffix in ("own", "existing", "peer", "legacy", "failed")
    ]
    field_ids = [own, existing, foreign, legacy, failed]
    bbox = [44.0, 15.0, 44.1, 15.1]
    tracker = ImageryAutomation()
    monkeypatch.setattr(automation, "imagery_automation", tracker)
    original_register = tracker.register_on_connection
    admin = await asyncpg.connect(admin_url)
    try:
        async with admin.transaction():
            for field_id in field_ids:
                owner = peer if field_id == foreign else tenant
                await admin.execute(
                    "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2)",
                    field_id,
                    owner,
                )
        await admin.execute(
            f"CREATE ROLE \"{asgi_role}\" LOGIN PASSWORD '{asgi_pw}' "
            "NOSUPERUSER NOBYPASSRLS NOINHERIT;"
            f'GRANT CONNECT ON DATABASE "{db_name}" TO "{asgi_role}";'
            f'GRANT USAGE ON SCHEMA public TO "{asgi_role}";'
            f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{asgi_role}";'
            f'GRANT sahool_r27_call_platform TO "{asgi_role}";'
        )
        async with asyncpg.create_pool(asgi_url, min_size=1, max_size=2) as pool:
            async with pool.acquire() as conn:
                assert await conn.fetchval(
                    "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles "
                    "WHERE rolname = current_user"
                )
                assert await conn.fetchval("SELECT row_security_active('fields')")
                assert await conn.fetchval(
                    "SELECT row_security_active('imagery_automation_fields')"
                )
            saved_pool = main._DB_POOL
            main._DB_POOL = pool
            try:
                users = [
                    UserSchema(
                        tenant_id=str(tid),
                        user_id=uuid4().hex,
                        role=UserRole.OWNER,
                        name_ar="اختبار",
                    )
                    for tid in tenants
                ]
                user = users[0]
                monkeypatch.setitem(
                    main.app.dependency_overrides, main.get_current_user, lambda: user
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:

                    async def register(field_id, bounds=bbox):
                        return await client.post(
                            "/api/v1/automation/imagery/register-field",
                            json={"field_id": field_id, "bbox": bounds},
                        )

                    async def persisted(field_id):
                        return await admin.fetchrow(
                            "SELECT tenant_id, bbox_west, bbox_south, bbox_east, bbox_north "
                            "FROM imagery_automation_fields WHERE field_id = $1",
                            field_id,
                        )

                    response = await register(existing)
                    assert response.status_code == 200, response.text
                    assert response.json()["total_tracked"] == 1
                    first = await register(own)
                    assert first.status_code == 200, first.text
                    assert first.json()["registered"] is True
                    assert first.json()["total_tracked"] == 2
                    assert tuple(await persisted(own)) == (tenant, *bbox)

                    user = users[1]
                    response = await register(foreign)
                    assert response.status_code == 200, response.text
                    assert response.json()["total_tracked"] == 1
                    assert (await register(own)).status_code == 404
                    async with main.tenant_connection(user) as conn:
                        assert (
                            await conn.fetchval(
                                "SELECT COUNT(*) FROM imagery_automation_fields WHERE field_id=$1",
                                own,
                            )
                            == 0
                        )
                    user = users[0]
                    assert (await register(own)).json() == first.json()
                    assert (await register(foreign)).status_code == 404
                    conflict = await register(own, [45.0, 16.0, 45.1, 16.1])
                    assert conflict.status_code == 409, conflict.text
                    assert tuple(await persisted(own)) == (tenant, *bbox)

                    await admin.execute(
                        "INSERT INTO imagery_automation_fields "
                        "(field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north) "
                        "VALUES ($1, NULL, $2, $3, $4, $5)",
                        legacy,
                        *bbox,
                    )
                    assert (await register(legacy)).status_code == 503
                    assert tuple(await persisted(legacy)) == (None, *bbox)
                    assert (await register(own)).json() == first.json()

                    for failure in ("insert", "missing", "commit"):
                        injected = []

                        async def inject_failure(
                            conn, *, failure=failure, injected=injected, **kwargs
                        ):
                            if failure == "missing":
                                injected.append("missing")
                                return
                            if failure == "insert":
                                try:
                                    await original_register(
                                        conn, **{**kwargs, "bbox": [None, *bbox[1:]]}
                                    )
                                except asyncpg.NotNullViolationError:
                                    injected.append("insert")
                                    raise
                                pytest.fail("database accepted a NULL bounding coordinate")
                            await original_register(conn, **kwargs)
                            # Actual deferred uniqueness violation at transaction commit.
                            await conn.execute(
                                "CREATE TEMP TABLE imagery_test_commit_guard "
                                "(n integer UNIQUE DEFERRABLE INITIALLY DEFERRED) "
                                "ON COMMIT DROP"
                            )
                            await conn.execute(
                                "INSERT INTO imagery_test_commit_guard VALUES (1), (1)"
                            )
                            injected.append("commit")

                        with monkeypatch.context() as patch:
                            patch.setattr(tracker, "register_on_connection", inject_failure)
                            response = await register(failed)
                            assert response.status_code == 503, (failure, response.text)
                        assert injected == [failure], "failure must occur at the intended boundary"
                        assert await persisted(failed) is None
                        assert tracker.tracked_count() == 0

                    retry = await register(failed)
                    assert retry.status_code == 200, retry.text
                    assert retry.json()["total_tracked"] == 3
                    assert tuple(await persisted(failed)) == (tenant, *bbox)
                    assert tracker.tracked_count() == 0
            finally:
                main._DB_POOL = saved_pool
    finally:
        try:
            async with admin.transaction():
                await admin.execute(
                    "DELETE FROM imagery_automation_fields WHERE field_id = ANY($1::varchar[]) "
                    "AND (tenant_id IS NULL OR tenant_id = ANY($2::uuid[]))",
                    field_ids,
                    tenants,
                )
                await admin.execute(
                    "DELETE FROM fields WHERE field_id = ANY($1::varchar[]) "
                    "AND tenant_id = ANY($2::uuid[])",
                    field_ids,
                    tenants,
                )
            await admin.execute(f'REVOKE ALL ON DATABASE "{db_name}" FROM "{asgi_role}"')
            await admin.execute(f'REVOKE ALL ON SCHEMA public FROM "{asgi_role}"')
            await admin.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{asgi_role}"')
            await admin.execute(f'DROP ROLE IF EXISTS "{asgi_role}"')
        finally:
            await admin.close()


async def test_imagery_registration_uses_restricted_owner_writer(database_urls):
    """Prove the R29/v307 writer contract on real LOGIN roles (no superuser session_user).

    - An unauthorized restricted app role (no direct table write, no sahool_r27_call_platform)
      cannot INSERT directly and cannot invoke register_on_connection (fail-closed).
    - A restricted NOINHERIT writer role granted ONLY sahool_r27_call_platform (and SELECT,
      with NO direct INSERT/UPDATE/DELETE on imagery_automation_fields):
      1) still fails on direct INSERT,
      2) succeeds via register_on_connection inside a tenant transaction and restores
         current_user back to itself immediately afterward,
      3) is rejected by FORCE RLS when tenant_id does not match app.current_tenant.
    """
    from urllib.parse import urlparse, urlunparse

    import asyncpg
    from api.imagery_automation import ImageryAutomation

    admin_url, _ = database_urls
    parsed = urlparse(admin_url)
    db_name = parsed.path.lstrip("/")
    tag = uuid4().hex[:10]
    unauth_role = f"r29_unauth_{tag}"
    writer_role = f"r29_writer_{tag}"
    pw = f"pw_{uuid4().hex}"
    tenant, other = uuid4(), uuid4()
    field_id = f"owner-{tag}"
    foreign_field_id = f"foreign-{tag}"
    bbox = [-1.25, 12.5, -1.0, 12.75]

    def role_dsn(role_name: str) -> str:
        host = parsed.hostname or "localhost"
        port = f":{parsed.port}" if parsed.port else ""
        return urlunparse(parsed._replace(netloc=f"{role_name}:{pw}@{host}{port}"))

    admin = await asyncpg.connect(admin_url)
    try:
        for role_name in (unauth_role, writer_role):
            await admin.execute(
                f"CREATE ROLE \"{role_name}\" LOGIN PASSWORD '{pw}' "
                "NOSUPERUSER NOBYPASSRLS NOINHERIT;"
                f'GRANT CONNECT ON DATABASE "{db_name}" TO "{role_name}";'
                f'GRANT USAGE ON SCHEMA public TO "{role_name}";'
                f'GRANT SELECT ON TABLE public.imagery_automation_fields TO "{role_name}";'
            )
        await admin.execute(f'GRANT sahool_r27_call_platform TO "{writer_role}"')
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, 'own', $2), ($3, 'other', $4)",
            field_id,
            tenant,
            foreign_field_id,
            other,
        )

        automation = ImageryAutomation()

        # 1) Negative control: unauthorized role fails on direct INSERT and register_on_connection.
        unauth_conn = await asyncpg.connect(role_dsn(unauth_role))
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with unauth_conn.transaction():
                    await unauth_conn.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", str(tenant)
                    )
                    await unauth_conn.execute(
                        "INSERT INTO imagery_automation_fields "
                        "(field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north) "
                        "VALUES ($1, $2::uuid, $3, $4, $5, $6)",
                        field_id,
                        str(tenant),
                        *bbox,
                    )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with unauth_conn.transaction():
                    await unauth_conn.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", str(tenant)
                    )
                    await automation.register_on_connection(
                        unauth_conn, field_id=field_id, tenant_id=str(tenant), bbox=bbox
                    )
        finally:
            await unauth_conn.close()

        # 2) Authorized caller role: direct INSERT still denied; owner writer succeeds + RLS holds.
        writer_conn = await asyncpg.connect(role_dsn(writer_role))
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with writer_conn.transaction():
                    await writer_conn.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", str(tenant)
                    )
                    await writer_conn.execute(
                        "INSERT INTO imagery_automation_fields "
                        "(field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north) "
                        "VALUES ($1, $2::uuid, $3, $4, $5, $6)",
                        field_id,
                        str(tenant),
                        *bbox,
                    )

            async with writer_conn.transaction():
                await writer_conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant)
                )
                await automation.register_on_connection(
                    writer_conn, field_id=field_id, tenant_id=str(tenant), bbox=bbox
                )
                assert await writer_conn.fetchval("SELECT current_user") == writer_role
                row = await writer_conn.fetchrow(
                    "SELECT field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north "
                    "FROM imagery_automation_fields WHERE field_id=$1 AND tenant_id=$2",
                    field_id,
                    tenant,
                )
                assert row is not None
                assert row["field_id"] == field_id
                assert str(row["tenant_id"]) == str(tenant)
                assert [
                    row["bbox_west"],
                    row["bbox_south"],
                    row["bbox_east"],
                    row["bbox_north"],
                ] == bbox

            # 3) Cross-tenant write rejected by FORCE RLS even through SECURITY DEFINER writer.
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with writer_conn.transaction():
                    await writer_conn.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", str(tenant)
                    )
                    await automation.register_on_connection(
                        writer_conn,
                        field_id=foreign_field_id,
                        tenant_id=str(other),
                        bbox=bbox,
                    )
        finally:
            await writer_conn.close()
    finally:
        await admin.execute(
            "DELETE FROM imagery_automation_fields WHERE field_id = ANY($1::varchar[])",
            [field_id, foreign_field_id],
        )
        await admin.execute(
            "DELETE FROM fields WHERE field_id = ANY($1::varchar[])",
            [field_id, foreign_field_id],
        )
        for role_name in (unauth_role, writer_role):
            await admin.execute(f'REVOKE ALL ON DATABASE "{db_name}" FROM "{role_name}"')
            await admin.execute(f'REVOKE ALL ON SCHEMA public FROM "{role_name}"')
            await admin.execute(
                f'REVOKE ALL ON TABLE public.imagery_automation_fields FROM "{role_name}"'
            )
            await admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        await admin.close()


async def test_imagery_persist_writers_use_restricted_owner_functions(database_urls):
    """Exercise the guarded snapshot and the two v307 metric writers under FORCE RLS.

    The unprivileged login cannot write directly or execute the owner functions.
    The restricted writer uses explicit snapshot permission and the metric caller role.
    A cross-tenant snapshot conflicts before writing any indicator values.
    """
    from datetime import date
    from urllib.parse import urlparse, urlunparse

    import asyncpg
    from api.imagery_automation import ImageryAutomation, ImageryTrackingConflict, TrackedField

    admin_url, _ = database_urls
    parsed = urlparse(admin_url)
    db_name = parsed.path.lstrip("/")
    tag = uuid4().hex[:10]
    tenant_a = uuid4()
    tenant_b = uuid4()
    field_id = f"f-persist-a-{tag}"
    bbox = [44.0, 15.0, 44.1, 15.1]
    unauth_role = f"r29_punauth_{tag}"
    writer_role = f"r29_pwriter_{tag}"
    pw = f"pw_{uuid4().hex}"

    def _role_url(role_name: str) -> str:
        host = parsed.hostname or "localhost"
        port = f":{parsed.port}" if parsed.port else ""
        return urlunparse(parsed._replace(netloc=f"{role_name}:{pw}@{host}{port}"))

    signature = (
        "public.write_imagery_tracking_snapshot(varchar,uuid,bigint,bigint,"
        "double precision[],varchar,date,varchar,integer,integer)"
    )
    admin = await asyncpg.connect(admin_url)
    try:
        geometry_version = await admin.fetchval(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2) "
            "RETURNING geometry_version",
            field_id,
            tenant_a,
        )
        for role_name in (unauth_role, writer_role):
            await admin.execute(
                f"CREATE ROLE \"{role_name}\" LOGIN PASSWORD '{pw}' "
                "NOSUPERUSER NOBYPASSRLS NOINHERIT;"
                f'GRANT CONNECT ON DATABASE "{db_name}" TO "{role_name}";'
                f'GRANT USAGE ON SCHEMA public TO "{role_name}";'
                f'GRANT SELECT ON TABLE public.imagery_automation_fields TO "{role_name}";'
            )
        await admin.execute(f'GRANT sahool_r27_call_platform TO "{writer_role}"')
        await admin.execute(f'GRANT EXECUTE ON FUNCTION {signature} TO "{writer_role}"')

        def _make_tf(
            tid: str,
            *,
            image_id: str,
            day: str,
            job_id: str,
            veg: float,
            moisture: float,
            stress: float,
            found: int,
            errors: int,
        ) -> TrackedField:
            return TrackedField(
                field_id=field_id,
                bbox=bbox,
                tenant_id=tid,
                geometry_version=geometry_version,
                last_image_id=image_id,
                last_image_date=day,
                last_indicator_job=job_id,
                last_ndvi_mean=veg,
                last_ndvi_date=day[:10],
                last_ndmi_mean=moisture,
                last_ndmi_date=day[:10],
                last_msi_mean=stress,
                last_msi_date=day[:10],
                new_images_found=found,
                check_errors=errors,
            )

        async def _read_row():
            return await admin.fetchrow(
                "SELECT * FROM imagery_automation_fields WHERE field_id = $1",
                field_id,
            )

        # 1) The unauthorized role cannot write the snapshot or its measurements.
        async with asyncpg.create_pool(_role_url(unauth_role), min_size=1, max_size=2) as upool:
            async with upool.acquire() as uconn:
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with uconn.transaction():
                        await uconn.execute(
                            "SELECT set_config('app.current_tenant', $1, true)", str(tenant_a)
                        )
                        await uconn.execute(
                            "INSERT INTO imagery_automation_fields "
                            "(field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north) "
                            "VALUES ($1, $2, $3, $4, $5, $6)",
                            field_id,
                            tenant_a,
                            *bbox,
                        )
            unauth_auto = ImageryAutomation()
            unauth_auto.set_pool(upool)
            tf_unauth = _make_tf(
                str(tenant_a),
                image_id="S2A_UNAUTH",
                day="2026-04-01",
                job_id="job-unauth",
                veg=0.45,
                moisture=0.12,
                stress=0.88,
                found=1,
                errors=0,
            )
            assert await unauth_auto._persist_field(tf_unauth) is False
            assert unauth_auto.status()["persist_failures"] == 1
            assert unauth_auto.status()["last_persist_error"] is not None
            assert (
                await admin.fetchval(
                    "SELECT COUNT(*) FROM imagery_automation_fields WHERE field_id = $1",
                    field_id,
                )
                == 0
            )

        # 2) The snapshot and both metric writes succeed through their owner functions.
        async with asyncpg.create_pool(_role_url(writer_role), min_size=1, max_size=2) as wpool:
            async with wpool.acquire() as wconn:
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with wconn.transaction():
                        await wconn.execute(
                            "SELECT set_config('app.current_tenant', $1, true)", str(tenant_a)
                        )
                        await wconn.execute(
                            "INSERT INTO imagery_automation_fields "
                            "(field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north) "
                            "VALUES ($1, $2, $3, $4, $5, $6)",
                            field_id,
                            tenant_a,
                            *bbox,
                        )

            writer_auto = ImageryAutomation()
            writer_auto.set_pool(wpool)
            tf_ok = _make_tf(
                str(tenant_a),
                image_id="S2A_OK_001",
                day="2026-04-02T10:15:00Z",
                job_id="job-ok-1",
                veg=0.62,
                moisture=0.21,
                stress=0.74,
                found=2,
                errors=1,
            )
            assert await writer_auto._persist_field(tf_ok) is True
            assert writer_auto.status()["persist_failures"] == 0

            async with wpool.acquire() as wconn:
                assert await wconn.fetchval("SELECT current_user") == writer_role
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with wconn.transaction():
                        await wconn.execute(
                            "SELECT set_config('app.current_tenant', $1, true)", str(tenant_a)
                        )
                        await wconn.execute(
                            "UPDATE imagery_automation_fields SET check_errors = 99 WHERE field_id = $1",
                            field_id,
                        )

            row = await _read_row()
            assert row is not None
            assert row["tenant_id"] == tenant_a
            assert row["last_image_id"] == "S2A_OK_001"
            assert row["last_image_date"] == date(2026, 4, 2)
            assert row["last_indicator_job"] == "job-ok-1"
            assert row["new_images_found"] == 2
            assert row["check_errors"] == 1
            assert row["last_ndvi_mean"] == pytest.approx(0.62)
            assert row["last_ndvi_date"] == date(2026, 4, 2)
            assert row["last_ndmi_mean"] == pytest.approx(0.21)
            assert row["last_ndmi_date"] == date(2026, 4, 2)
            assert row["last_msi_mean"] == pytest.approx(0.74)
            assert row["last_msi_date"] == date(2026, 4, 2)

            # 3) Cross-tenant isolation under FORCE RLS: tenant B cannot mutate tenant A's row.
            tf_foreign = _make_tf(
                str(tenant_b),
                image_id="S2A_HIJACK",
                day="2026-04-09",
                job_id="job-hijack",
                veg=0.99,
                moisture=0.99,
                stress=0.99,
                found=99,
                errors=99,
            )
            with pytest.raises(ImageryTrackingConflict):
                await writer_auto._persist_field(tf_foreign)
            assert writer_auto.status()["persist_failures"] == 0

            after = await _read_row()
            assert tuple(after) == tuple(row)
    finally:
        await admin.execute(
            "DELETE FROM imagery_automation_fields WHERE field_id = $1",
            field_id,
        )
        await admin.execute(
            "DELETE FROM fields WHERE field_id = $1",
            field_id,
        )
        await admin.execute(f'REVOKE EXECUTE ON FUNCTION {signature} FROM "{writer_role}"')
        for role_name in (unauth_role, writer_role):
            await admin.execute(f'REVOKE ALL ON DATABASE "{db_name}" FROM "{role_name}"')
            await admin.execute(f'REVOKE ALL ON SCHEMA public FROM "{role_name}"')
            await admin.execute(
                f'REVOKE ALL ON TABLE public.imagery_automation_fields FROM "{role_name}"'
            )
            await admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        await admin.close()


async def test_scheduler_cold_start_preserves_live_pg_capacity(database_urls):
    """Real advisory sessions and a spare query; not a full outbox or Farm180 replay."""
    import asyncpg
    from api.scheduler import cluster_singleton

    _, app_url = database_urls
    async with asyncpg.create_pool(app_url, min_size=4, max_size=4) as pool:
        started = asyncio.Event()
        all_started = asyncio.Event()
        release = asyncio.Event()
        count = 0
        prefix = uuid4().hex

        async def sweep():
            nonlocal count
            count += 1
            started.set()
            if count == 4:
                all_started.set()
            await release.wait()
            async with pool.acquire() as conn:
                assert await conn.fetchval("SELECT 1") == 1

        tasks = [
            asyncio.create_task(
                cluster_singleton(sweep, task_name=f"{prefix}-{i}", pool_getter=lambda: pool)()
            )
            for i in range(4)
        ]
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            try:
                await asyncio.wait_for(all_started.wait(), timeout=1)
            except TimeoutError:
                pass
            async with pool.acquire(timeout=2) as conn:
                assert await conn.fetchval("SELECT 1") == 1
            assert count == 1
        finally:
            release.set()
            try:
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        assert count == 4
