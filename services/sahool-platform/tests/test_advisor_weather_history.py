"""ADV-04: owner view contract, DB readback, and an opt-in disposable PostgreSQL test."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from api import freshness_store as archive

ROOT = Path(__file__).resolve().parents[3]
GEOMETRY = {"type": "Polygon", "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15]]]}
POINT = {"lat": 15.005, "lon": 44.005}
GRID = {
    "requested_location": POINT,
    "source_grid_location": {"lat": 15.125, "lon": 44.125},
    "source_elevation_m": 1280,
    "source_kind": "model_grid_cell",
    "utc_offset_seconds": 10800,
}
DIGEST = archive._geometry(GEOMETRY)[1]


def owner_view(start, end, *, omitted=(), incomplete=()):
    """Use actual weather-service normalization contract on deterministic observations."""
    import canonical_weather_state as canonical

    days = [
        {
            "date": d.isoformat(),
            "temp_max_c": 24,
            "temp_min_c": 14,
            "precipitation_mm": None if d in incomplete else 0,
            "et0_mm": 4.5,
            "wind_max_ms": 3.2,
            "weather_code": 0,
        }
        for d in archive._dates(start, end)
        if d not in omitted
    ]
    state = canonical.build_canonical_weather_state(
        lat_deg=POINT["lat"],
        valid_time=start.isoformat(),
        historical_series={"days": days, "location": POINT, "source": "synthetic", **GRID},
    )
    return canonical.historical_view(
        state, requested_start=start.isoformat(), requested_end=end.isoformat()
    )


@pytest.fixture
def canonical_owner(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/weather-service"))
    return owner_view


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_centroid",
        "wrong_request",
        "foreign_day",
        "duplicate_day",
        "absent_id",
        "coverage",
        "no_owner",
        "future",
    ],
)
def test_owner_scope_and_dates_are_checked(canonical_owner, fault):
    start, end = date(2026, 1, 1), date(2026, 1, 2)
    view = canonical_owner(start, end)
    if fault == "wrong_centroid":
        view["location"] = {"lat": 15, "lon": 44}
    elif fault == "wrong_request":
        view["requested_location"] = GRID["source_grid_location"]
    elif fault == "foreign_day":
        view["days"][1]["date"] = "2026-01-03"
    elif fault == "duplicate_day":
        view["days"][1] = view["days"][0]
    elif fault == "absent_id":
        view["canonical_state_id"] = ""
    elif fault == "coverage":
        view["coverage"]["observed_days"] = 1
    elif fault == "no_owner":
        view["derived_from"] = "unknown"
    else:
        with pytest.raises(ValueError, match="closed_days"):
            archive._dates(start, datetime.now(UTC).date())
        return
    with pytest.raises(ValueError, match="history_"):
        archive._day_rows(view, start, end, POINT, DIGEST, str(uuid4()), "field")


def test_missing_days_and_readings_are_never_persisted_as_dry(canonical_owner):
    start, end = date(2026, 1, 1), date(2026, 1, 2)
    delayed = canonical_owner(start, end, omitted=(start, end))
    partial = canonical_owner(start, end, incomplete=(start,))
    args = start, end, POINT, DIGEST, str(uuid4()), "f"
    assert archive._day_rows(delayed, *args) == []
    rows = archive._day_rows(partial, *args)
    assert len(rows) == 1 and rows[0][3] == end
    assert json.loads(rows[0][8])["precipitation_mm"] == 0


def test_one_late_day_does_not_mark_the_days_that_arrived(canonical_owner):
    start, late, end = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    args = start, end, POINT, DIGEST, str(uuid4()), "f"
    whole = archive._day_rows(canonical_owner(start, end), *args)
    kept = json.loads(whole[0][8])["provider_metadata"]["limitations"]
    assert kept, "the owner's remark on its optional fields belongs to every day"
    for view in (
        canonical_owner(start, end, omitted=(late,)),
        canonical_owner(start, end, incomplete=(late,)),
        canonical_owner(start, date(2026, 1, 3), omitted=(start,), incomplete=(late,)),
    ):
        rows = archive._day_rows(view, *args)
        assert rows and late not in {row[3] for row in rows}
        for row in rows:
            meta = json.loads(row[8])["provider_metadata"]
            assert row[7] == "validated" and meta["quality_status"] == "validated"
            assert meta["limitations"] == kept


def test_a_day_is_provisional_when_the_owner_faults_it_or_gives_no_reason(canonical_owner):
    start, end = date(2026, 1, 1), date(2026, 1, 2)
    args = start, end, POINT, DIGEST, str(uuid4()), "f"
    no_wind = canonical_owner(start, end)
    no_wind["days"][0]["wind_max_ms"] = None
    no_wind.update(quality_status="degraded", days_missing_fields=["wind_max_ms"])
    assert [row[7] for row in archive._day_rows(no_wind, *args)] == ["provisional", "validated"]
    unexplained = canonical_owner(start, end)
    unexplained.update(quality_status="degraded", limitations=["owner: sensor under review"])
    rows = archive._day_rows(unexplained, *args)
    assert {row[7] for row in rows} == {"provisional"}
    assert "sensor under review" in rows[0][8]


@pytest.mark.asyncio
async def test_opt_in_is_tenant_scoped_and_actor_bound(monkeypatch):
    from api import main  # noqa: F401
    from api.routers import field_ai_context as ctx
    from core.canonical_schemas import UserRole, UserSchema

    tenant, other = str(uuid4()), str(uuid4())
    monkeypatch.setenv("ADVISOR_WEATHER_HISTORY_ENABLED", "true")
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", tenant)
    assert archive.history_enabled(tenant) and not archive.history_enabled(other)
    assert (await archive.refresh_subscribed_history(connection_factory=None, tenant_id=other))[
        "scanned"
    ] == 0
    actor = UserSchema(user_id="wx", tenant_id=other, role=UserRole.OWNER, name_ar="اختبار")
    block, warn = await ctx._pack_weather(POINT, 3, tenant, actor, "f", {"geometry": GEOMETRY})
    assert not block["available"] and warn
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", "")
    assert not archive.history_enabled(tenant)


@pytest.mark.asyncio
async def test_off_does_not_call_upstream_or_connect(monkeypatch):
    monkeypatch.delenv("ADVISOR_WEATHER_HISTORY_ENABLED", raising=False)
    assert not archive.history_enabled()
    counts = await archive.refresh_subscribed_history(connection_factory=None, tenant_id="t")
    assert counts["scanned"] == 0
    with pytest.raises(RuntimeError, match="disabled"):
        await archive.sync_weather_history(
            connection_factory=None,
            tenant_id="t",
            field_id="f",
            geometry_digest=DIGEST,
            start_date="2026-01-01",
            end_date="2026-01-02",
        )


@pytest.mark.asyncio
async def test_public_write_cannot_claim_reserved_owner():
    from api import main  # noqa: F401
    from api.routers import operational_truth as router
    from fastapi import HTTPException

    req = router.HistoricalWeatherIn(
        field_id="f",
        observed_on=date(2026, 1, 1),
        available_at=datetime.now(UTC),
        source=archive.SOURCE,
        source_record_id="m",
        payload={"precipitation_mm": 2},
    )
    with pytest.raises(HTTPException) as refused:
        await router.ingest_historical_weather(req, user=None)
    assert refused.value.status_code == 403


@asynccontextmanager
async def isolated_db(dsn):
    import asyncpg

    assert urlparse(dsn).hostname in ("127.0.0.1", "localhost", "::1")
    admin = await asyncpg.connect(dsn)
    schema = "advwx_" + uuid4().hex
    role = schema + "_app"
    try:
        await admin.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
        await admin.execute((ROOT / "migrations/v209_historical_weather_sor.sql").read_text())
        await admin.execute(f"""
            CREATE TABLE fields (tenant_id uuid, field_id text, geometry jsonb, lat numeric(10,6), lon numeric(10,6), PRIMARY KEY (tenant_id,field_id));
            CREATE TABLE weather_automation_locations(field_id text);
            CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS;
            GRANT USAGE ON SCHEMA {schema} TO {role};
            GRANT SELECT, INSERT ON historical_weather_daily TO {role};
            GRANT SELECT, UPDATE ON fields TO {role};
            GRANT SELECT ON weather_automation_locations TO {role};
        """)
        active = set()

        @asynccontextmanager
        async def connect(tenant, *, read_only=False):
            conn = await asyncpg.connect(dsn)
            active.add(conn)
            try:
                async with conn.transaction(readonly=read_only):
                    await conn.execute(f"SET LOCAL ROLE {role}; SET LOCAL search_path TO {schema}")
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                    assert await conn.fetchval(
                        "SELECT row_security_active('historical_weather_daily')"
                    )
                    yield conn
            finally:
                active.remove(conn)
                await conn.close()

        yield admin, connect, active
    finally:
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}")
        await admin.close()


def _live_dsn():
    dsn = os.getenv("ADVISOR_WEATHER_TEST_DATABASE_URL")
    if not dsn:
        if os.getenv("M4_REQUIRE_PG16") == "1":
            pytest.fail("M4_REQUIRE_PG16=1 requires ADVISOR_WEATHER_TEST_DATABASE_URL")
        pytest.skip("requires a disposable local ADVISOR_WEATHER_TEST_DATABASE_URL")
    return dsn


def test_few_gaps_are_all_fetched_newest_first():
    days = [date(2026, 1, d) for d in (1, 2, 5, 9)]
    assert archive._ranges_for_pass(days) == [
        (days[3], days[3]),
        (days[2], days[2]),
        (days[0], days[1]),
    ]
    assert archive._ranges_for_pass([]) == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gaps_that_never_fill_do_not_stop_the_recent_days_live_pg(
    monkeypatch, canonical_owner
):
    """Nine days the owner never has. Yesterday is asked every pass, and every gap in time."""
    from api import main  # noqa: F401

    tenant = str(uuid4())
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    never = [yesterday - timedelta(days=2 * n) for n in range(9)]
    monkeypatch.setenv("ADVISOR_WEATHER_HISTORY_ENABLED", "true")
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", tenant)
    async with isolated_db(_live_dsn()) as (admin, connect, _):
        await admin.execute(
            "INSERT INTO fields VALUES ($1::uuid,'f',$2::jsonb,15.005,44.005)",
            tenant,
            json.dumps(GEOMETRY),
        )
        calls = []

        async def owner(lat, lon, *, tenant_id, start_date, end_date):
            calls.append(date.fromisoformat(start_date))
            return canonical_owner(calls[-1], date.fromisoformat(end_date), omitted=never)

        monkeypatch.setattr(archive.weather, "get_weather_historical", owner)

        async def one_pass():
            calls.clear()
            return await archive.sync_weather_history(
                connection_factory=connect,
                tenant_id=tenant,
                field_id="f",
                geometry_digest=DIGEST,
                start_date=(never[-1] - timedelta(days=1)).isoformat(),
                end_date=yesterday.isoformat(),
            )

        receipt = await one_pass()
        assert len(calls) == 1 and len(receipt["coverage"]["gaps"]) == 9
        asked = set()
        for _ in range(60):
            assert (await one_pass())["status"] == "partial"
            assert calls[0] == yesterday and len(calls) == len(set(calls)) == 4
            asked.update(calls)
            if asked == set(never):
                break
        assert asked == set(never)

        # The owner fails for yesterday alone: an older day it does have is stored all the same.
        async def stored():
            return await admin.fetchval("SELECT count(*) FROM historical_weather_daily")

        async def fails_for_yesterday(lat, lon, *, tenant_id, start_date, end_date):
            if end_date == yesterday.isoformat():
                raise RuntimeError("owner_502")
            return canonical_owner(date.fromisoformat(start_date), date.fromisoformat(end_date))

        before = await stored()
        monkeypatch.setattr(archive.weather, "get_weather_historical", fails_for_yesterday)
        with pytest.raises(RuntimeError, match="owner_502"):
            await one_pass()
        assert await stored() == before + 3

        # It fails for everything: two questions, not one for every range.
        async def down(*args, **kwargs):
            calls.append(kwargs["end_date"])
            raise RuntimeError("owner_502")

        monkeypatch.setattr(archive.weather, "get_weather_historical", down)
        with pytest.raises(RuntimeError, match="owner_502"):
            await one_pass()
        assert len(calls) == 2

        # It does not answer: one question, so that the step ends as a wait within its own limit.
        from fastapi import HTTPException

        from shared.field_bootstrap import HANDLER_TIMEOUT_SECONDS

        async def hangs(*args, **kwargs):
            calls.append(kwargs["end_date"])
            raise HTTPException(504, "weather-service timeout")

        monkeypatch.setattr(archive.weather, "get_weather_historical", hangs)
        with pytest.raises(HTTPException, match="weather-service timeout"):
            await one_pass()
        assert len(calls) == 1

        # It refuses late, or answers late, and is then silent: all the ranges share one limit that
        # ends before the step's, and what was answered is kept.
        assert archive._ASK_SECONDS <= HANDLER_TIMEOUT_SECONDS - 5
        monkeypatch.setattr(archive, "_ASK_SECONDS", 1.0)

        async def bad_then_busy(lat, lon, *, tenant_id, start_date, end_date):
            calls.append(end_date)
            if len(calls) == bad:
                return {"days": "none"}
            raise HTTPException(busy, "the owner or its client's own limit")

        # The bad answer is told, whether it came first or after a wait. 504 first ends the pass.
        for bad, busy in ((1, 429), (1, 502), (1, 503), (1, 504), (2, 429), (2, 502), (2, 503)):
            calls.clear()
            monkeypatch.setattr(archive.weather, "get_weather_historical", bad_then_busy)
            with pytest.raises(ValueError):
                await one_pass()
            assert len(calls) == 2, (bad, busy)

        for first in ("refuses", "answers", "answers badly"):

            async def then_silent(lat, lon, *, tenant_id, start_date, end_date, first=first):
                calls.append(end_date)
                if len(calls) > 1:
                    await asyncio.Event().wait()
                await asyncio.sleep(0.8)
                if first == "refuses":
                    raise HTTPException(502, "bad gateway")
                if first == "answers badly":
                    return {"days": "none"}
                return canonical_owner(date.fromisoformat(start_date), date.fromisoformat(end_date))

            before = await stored()
            monkeypatch.setattr(archive.weather, "get_weather_historical", then_silent)
            began = asyncio.get_running_loop().time()
            with pytest.raises((HTTPException, ValueError)) as late:
                await one_pass()
            # One limit for both: a limit for each range would take 1.8 s.
            assert asyncio.get_running_loop().time() - began < 1.6, first
            status = {"refuses": 502, "answers": 504}.get(first)
            assert getattr(late.value, "status_code", None) == status and len(calls) == 2, first
            assert await stored() == before + (first == "answers")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_boundary_does_not_change_while_its_days_are_stored_live_pg(
    monkeypatch, canonical_owner
):
    """The days carry the outline they were asked for. Its edit waits until they are in."""
    import asyncpg

    tenant = str(uuid4())
    day = datetime.now(UTC).date() - timedelta(days=1)
    monkeypatch.setenv("ADVISOR_WEATHER_HISTORY_ENABLED", "true")
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", tenant)
    refused = []

    async with isolated_db(_live_dsn()) as (admin, connect, _):
        await admin.execute(
            "INSERT INTO fields VALUES ($1::uuid,'f',$2::jsonb,15.005,44.005)",
            tenant,
            json.dumps(GEOMETRY),
        )
        await admin.execute("SET lock_timeout='200ms'")

        async def edit():
            await admin.execute("UPDATE fields SET geometry='{}' WHERE field_id='f'")

        @asynccontextmanager
        async def edited_before_the_commit(tid):
            async with connect(tid) as conn:
                yield conn
                if await conn.fetchval(
                    "SELECT count(*) FROM historical_weather_daily"
                    " WHERE xmin = pg_current_xact_id()::xid"
                ):
                    with pytest.raises(asyncpg.LockNotAvailableError):
                        await edit()
                    refused.append(True)

        async def owner(lat, lon, *, tenant_id, start_date, end_date):
            return canonical_owner(date.fromisoformat(start_date), date.fromisoformat(end_date))

        monkeypatch.setattr(archive.weather, "get_weather_historical", owner)
        receipt = await archive.sync_weather_history(
            connection_factory=edited_before_the_commit,
            tenant_id=tenant,
            field_id="f",
            geometry_digest=DIGEST,
            start_date=day.isoformat(),
            end_date=day.isoformat(),
        )
        assert receipt["status"] == "completed" and refused == [True]
        await edit()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_archive_roundtrip_and_retry_live_pg(monkeypatch, canonical_owner):
    dsn = _live_dsn()
    from api import main, platform_runtime  # noqa: F401
    from api.routers import field_ai_context as ctx
    from core.canonical_schemas import UserRole, UserSchema

    from services.ai_agronomist.tool_executor import weather_history

    tenant, other = str(uuid4()), str(uuid4())
    actor = UserSchema(user_id="wx", tenant_id=tenant, role=UserRole.OWNER, name_ar="اختبار")
    today = datetime.now(UTC).date()
    d1, d2, d3 = [today - timedelta(days=i) for i in [3, 2, 1]]
    monkeypatch.setenv("ADVISOR_WEATHER_HISTORY_ENABLED", "true")
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", tenant)
    async with isolated_db(dsn) as (admin, connect, active):
        for tid, field in [(tenant, "f"), (tenant, "x"), (other, "f")]:
            await admin.execute(
                "INSERT INTO fields VALUES ($1::uuid,$2,$3::jsonb,15.005,44.005)",
                tid,
                field,
                json.dumps(GEOMETRY),
            )
        kwargs = dict(
            connection_factory=connect,
            tenant_id=tenant,
            field_id="f",
            geometry_digest=DIGEST,
            start_date=d1.isoformat(),
            end_date=d3.isoformat(),
        )
        calls = []

        async def owner(lat, lon, *, tenant_id, start_date, end_date):
            assert tenant_id == tenant and (lat, lon) == (POINT["lat"], POINT["lon"])
            assert not active, "HTTP must not hold any tenant lease"
            calls.append((start_date, end_date))
            return canonical_owner(
                date.fromisoformat(start_date),
                date.fromisoformat(end_date),
                omitted=[d2] if len(calls) == 1 else [],
            )

        monkeypatch.setattr(archive.weather, "get_weather_historical", owner)
        monkeypatch.setattr(
            platform_runtime,
            "tenant_connection",
            lambda user, read_only: connect(user.tenant_id, read_only=read_only),
        )

        async def ask(field="f", geometry=GEOMETRY):
            return await ctx._pack_weather(POINT, 3, tenant, actor, field, {"geometry": geometry})

        await admin.execute("UPDATE fields SET lat=15.0025 WHERE field_id='f'")
        with pytest.raises(ValueError, match="history_centroid_mismatch"):
            await archive.sync_weather_history(**kwargs)
        assert not calls
        await admin.execute("UPDATE fields SET lat=15.005 WHERE field_id='f'")
        receipt = await archive.sync_weather_history(**kwargs)
        assert receipt["status"] == "partial" and receipt["coverage"]["gaps"] == [d2.isoformat()]
        pack, warn = await ask()
        assert warn and pack["coverage"]["observed_days"] == 2
        assert all(pack[key] == value for key, value in GRID.items())
        assert pack["product"] == "historical"
        assert pack["coverage"]["grid_provenance"] == [
            dict(GRID, source="synthetic", model=None, timezone=None, product="historical")
        ]
        assert pack["summary"]["total_precipitation_mm"] is None
        assert pack["summary"]["observed_precipitation_mm"] == 0
        assert not (await ask("x"))[0]["available"]
        async with connect(other) as conn:
            assert await conn.fetchval("SELECT count(*) FROM historical_weather_daily") == 0
        receipt = await archive.sync_weather_history(**kwargs)
        assert receipt["status"] == "completed" and receipt["coverage"]["sample_count"] == 3
        assert calls == [(d1.isoformat(), d3.isoformat()), (d2.isoformat(), d2.isoformat())]
        assert receipt == await archive.sync_weather_history(**kwargs)
        pack, warn = await ask()
        assert pack["coverage"]["evidence_id"] == receipt["evidence_id"]
        assert pack["summary"]["total_et0_mm"] == 13.5
        assert pack["summary"]["total_precipitation_mm"] == 0
        assert pack["quality_status"] == "validated" and warn is None
        assert weather_history({"weather_history": pack}, "f", 3)["available"]
        assert not weather_history({"weather_history": pack}, "f", 2)["available"]
        assert len(calls) == 2, "reads and retries must not refetch persisted days"
        # Concurrent admission for the other field. One day means one ledger row.
        rendezvous = asyncio.Barrier(2)

        async def concurrent(*args, **params):
            await asyncio.wait_for(rendezvous.wait(), timeout=5)
            return canonical_owner(d3, d3)

        monkeypatch.setattr(archive.weather, "get_weather_historical", concurrent)
        arg2 = {**kwargs, "field_id": "x", "start_date": d3.isoformat()}
        a, b = await asyncio.gather(
            archive.sync_weather_history(**arg2), archive.sync_weather_history(**arg2)
        )
        assert a == b
        assert await admin.fetchval("SELECT count(*) FROM historical_weather_daily") == 4
        # The daily pass operates on subscriptions only, and fills the older gap only.
        await admin.execute("INSERT INTO weather_automation_locations VALUES ('f')")
        monkeypatch.setattr(archive.weather, "get_weather_historical", owner)
        counts = await archive.refresh_subscribed_history(
            connection_factory=connect, tenant_id=tenant
        )
        assert counts == dict(scanned=1, completed=1, partial=0, failed=0)
        assert calls[-1] == (
            (today - timedelta(days=730)).isoformat(),
            (d1 - timedelta(days=1)).isoformat(),
        )
        assert (
            await admin.fetchval("SELECT count(*) FROM historical_weather_daily WHERE field_id='f'")
            == 730
        )
        # Use the same handler as the scheduler for the frozen weather-history step.
        from api.onboarding import Owners

        from shared.field_bootstrap import new_journal, request_key, validate_receipt

        job = new_journal(
            tenant_id=tenant, field_id="f", geometry=GEOMETRY, created_at=datetime.now(UTC)
        )
        req = {
            **job["scope"],
            "step": "weather_history",
            "scope_key": job["scope_key"],
            "request_key": request_key(job, "weather_history"),
        }
        proof = await Owners(connect).handle(req, None)
        assert validate_receipt(proof, job, "weather_history")["status"] == "completed"
        assert proof["coverage"]["sample_count"] in (730, 731)
        # Changing the boundary during I/O cannot publish the old geometry's measurements.
        changed = dict(GEOMETRY, coordinates=[list(reversed(GEOMETRY["coordinates"][0]))])

        async def move(*args, **params):
            await admin.execute(
                "UPDATE fields SET geometry=$1::jsonb WHERE field_id='x'", json.dumps(changed)
            )
            return canonical_owner(d1, d2)

        monkeypatch.setattr(archive.weather, "get_weather_historical", move)
        with pytest.raises(ValueError, match="history_geometry_changed"):
            await archive.sync_weather_history(**{**kwargs, "field_id": "x"})
        assert not (await ask("x", changed))[0]["available"]
        assert (
            await admin.fetchval("SELECT count(*) FROM historical_weather_daily WHERE field_id='x'")
            == 1
        )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("product", "forecast"),
        ("source", None),
        ("source_kind", "measured"),
        ("source_grid_location", {"lat": 98, "lon": 12}),
        ("source_elevation_m", float("inf")),
        ("utc_offset_seconds", True),
        ("utc_offset_seconds", 99999),
    ],
)
def test_bad_provenance_is_not_admitted(canonical_owner, key, value):
    day = date(2026, 1, 1)
    view = canonical_owner(day, day)
    with pytest.raises(ValueError, match="history_"):
        archive._day_rows({**view, key: value}, day, day, POINT, DIGEST, str(uuid4()), "field")


def test_unknown_grid_is_not_replaced_by_requested_position(canonical_owner):
    day = date(2026, 1, 1)
    view = canonical_owner(day, day)
    view.update(source_grid_location=None, source_elevation_m=None, utc_offset_seconds=None)
    rows = archive._day_rows(view, day, day, POINT, DIGEST, str(uuid4()), "field")
    meta = json.loads(rows[0][8])["provider_metadata"]
    assert meta["requested_location"] == POINT
    assert meta["source_grid_location"] is None and meta["utc_offset_seconds"] is None
