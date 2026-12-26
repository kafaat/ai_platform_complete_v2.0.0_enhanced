"""Limited-role PostgreSQL coverage for optional ASGI read connection reuse."""

import asyncio
import os
import uuid

import pytest
import raster_read_pool as reader


def test_off_or_other_loop_uses_original_connection(monkeypatch):
    async def run():
        calls = []

        async def direct():
            calls.append(True)
            return "direct"

        monkeypatch.setenv("RASTER_READ_POOL_SIZE", "0")
        async with reader.serve("unused"):
            assert await reader.connect("unused", direct) == "direct"
        assert calls == [True]
        monkeypatch.setenv("RASTER_READ_POOL_SIZE", "17")
        with pytest.raises(ValueError):
            async with reader.serve("unused"):
                pytest.fail("invalid limit was accepted")

    asyncio.run(run())


@pytest.mark.skipif(
    not os.getenv("RASTER_TEST_DATABASE_URL"), reason="restricted PostgreSQL required"
)
def test_real_reuse_resets_tenant_and_isolated_from_other_loops(monkeypatch):
    import asyncpg
    import db_persist

    dsn = os.environ["RASTER_TEST_DATABASE_URL"]
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    field = "fld_" + uuid.uuid4().hex[:12]

    async def run():
        monkeypatch.setenv("RASTER_READ_POOL_SIZE", "1")
        monkeypatch.setattr(db_persist, "DATABASE_URL", dsn)

        async def forbidden():
            raise AssertionError("unexpected direct connection")

        async def direct():
            return "direct"

        setup = await asyncpg.connect(dsn)
        try:
            safe = await setup.fetchval(
                "select not rolsuper and not rolbypassrls from pg_roles where rolname=current_user"
            )
            assert safe
            await setup.execute("select set_config('app.current_tenant',$1,false)", a)
            await setup.execute(
                "insert into fields(field_id,tenant_id,name) values($1,$2,$1)", field, a
            )
            async with reader.serve(dsn):
                lease = await reader.connect(dsn, forbidden)
                pid = await lease.fetchval("select pg_backend_pid()")
                try:
                    await lease.execute("select set_config('app.current_tenant',$1,false)", a)
                    assert (
                        await lease.fetchval("select count(*) from fields where field_id=$1", field)
                        == 1
                    )
                    with pytest.raises(asyncpg.DivisionByZeroError):
                        await lease.fetchval("select 1/0")
                finally:
                    await lease.close()
                again = await reader.connect(dsn, forbidden)
                try:
                    assert await again.fetchval("select pg_backend_pid()") == pid
                    assert not await again.fetchval(
                        "select current_setting('app.current_tenant',true)"
                    )
                    await again.execute("select set_config('app.current_tenant',$1,false)", b)
                    assert (
                        await again.fetchval("select count(*) from fields where field_id=$1", field)
                        == 0
                    )
                finally:
                    await again.close()
                # A query builder error must neither borrow nor strand the only pool slot.
                import ndvi_revision

                def broken_builder(**kwargs):
                    raise ValueError("builder_failed")

                with monkeypatch.context() as patch:
                    patch.setattr(ndvi_revision, "serveable_sql", broken_builder)
                    with pytest.raises(ValueError, match="builder_failed"):
                        await db_persist.fetch_latest_asset(
                            field, "ndvi", "2025-01-04", tenant_id=a
                        )
                spare = await asyncio.wait_for(reader.connect(dsn, forbidden), 1)
                try:
                    assert await spare.fetchval("select pg_backend_pid()") == pid
                finally:
                    await spare.close()
                # The disposable service-role fixture grants this function; shared
                # restricted suites may deliberately withhold it. Neither case
                # permits a missing proof of ownership to succeed.
                owner_granted = await setup.fetchval(
                    "select has_function_privilege(current_user,"
                    "'sahool_field_owner_tenant(text)','execute')"
                )
                if owner_granted:
                    assert await db_persist.field_owner_tenant(field) == a
                else:
                    with pytest.raises(db_persist.OwnerLookupUnavailable):
                        await db_persist.field_owner_tenant(field)
                assert await reader.connect("other-dsn", direct) == "direct"
                assert (
                    await asyncio.to_thread(lambda: asyncio.run(reader.connect(dsn, direct)))
                    == "direct"
                )
            assert await reader.connect(dsn, direct) == "direct"
        finally:
            await setup.execute("delete from fields where field_id=$1 and tenant_id=$2", field, a)
            await setup.close()

    asyncio.run(run())


def test_release_error_does_not_replace_owner_failure_or_cancellation():
    import db_persist

    class C:
        execute = fetchrow = fetchval = None

    class BrokenReset:
        async def release(self, conn, timeout):
            raise ConnectionResetError("reset failed")

    async def run():
        for reason in (db_persist.OwnerLookupUnavailable("no owner"), asyncio.CancelledError()):
            with pytest.raises(type(reason)) as caught:
                try:
                    raise reason
                finally:
                    await reader._ReadLease(BrokenReset(), C()).close()
            assert caught.value is reason

    asyncio.run(run())


@pytest.mark.skipif(
    not os.getenv("RASTER_TEST_DATABASE_URL"), reason="restricted PostgreSQL required"
)
def test_date_discovery_reuses_lease_without_leaking_tenant(monkeypatch):
    import asyncpg
    import db_persist

    dsn = os.environ["RASTER_TEST_DATABASE_URL"]
    first, other = str(uuid.uuid4()), str(uuid.uuid4())
    fid = "geo-" + uuid.uuid4().hex

    async def unused():
        pytest.fail("the lease must come from the pool")

    async def exercise():
        monkeypatch.setenv("RASTER_READ_POOL_SIZE", "1")
        monkeypatch.setattr(db_persist, "DATABASE_URL", dsn)
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("select set_config('app.current_tenant',$1,false)", first)
            await connection.execute(
                "insert into raster_assets(field_id,tenant_id,index_name,acquisition_date,"
                "asset_status,cog_uri,product_identity_key,scene_id) "
                "values($1::text,$2,'ndvi','2026-10-08','ready','file:///fixture',$1,$1)",
                fid,
                first,
            )
            async with reader.serve(dsn):
                # The only place in the pool is taken: a lookup that waits for it is using the pool.
                held = await reader.connect(dsn, unused)
                lookup = asyncio.create_task(db_persist.list_asset_dates(fid, "ndvi", first))
                try:
                    done, _ = await asyncio.wait({lookup}, timeout=1)
                    assert not done, "date discovery opened its own connection"
                finally:
                    await held.close()
                assert await lookup == ["2026-10-08"]
                assert await db_persist.list_asset_dates(fid, "ndvi", other) == []
                lease = await reader.connect(dsn, unused)
                try:
                    assert not await lease.fetchval(
                        "select current_setting('app.current_tenant',true)"
                    )
                finally:
                    await lease.close()
        finally:
            await connection.execute("delete from raster_assets where field_id=$1", fid)
            await connection.close()

    asyncio.run(exercise())
