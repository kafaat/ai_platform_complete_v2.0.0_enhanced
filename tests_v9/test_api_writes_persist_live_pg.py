"""Writes that answered 200 while storing nothing — proven on a migrated PostgreSQL.

Each case drives the real platform code (handler or persistence function, real asyncpg pool or
connection, real schema from the manifest) under a NOBYPASSRLS role, because test doubles accept
any parameter type and any ON CONFLICT target:

* S-H2 — ``POST /api/v1/fields/{id}/pins`` passed the ISO ``created_at`` string to a timestamptz
  parameter; asyncpg rejects a ``str`` there at execute time, the best-effort ``except`` swallowed
  it, and every pin answered ``persisted: false``. The same class dropped every recommendation
  (``issued_at``) behind ``delivered: true``. Pins must also land on the caller's own field and
  inside its boundary (with a GPS tolerance).
* R-H6 — ``PUT /api/v1/notifications/preferences`` used ``ON CONFLICT (tenant_id, user_ref)``
  while the only unique index on those columns is partial; Postgres infers no arbiter and every
  call failed with 42P10 (503), so preferences were never saved.

Runs in the Integration job (``TEST_DATABASE_URL``, migrated by the manifest). Without a reachable
database the module is skipped, and the skip says so.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

asyncpg = pytest.importorskip("asyncpg")
pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)

# A ~1.1 km square near Sana'a: lon 44.200..44.210, lat 15.350..15.360.
FIELD_GEOMETRY = {
    "type": "Polygon",
    "coordinates": [
        [[44.200, 15.350], [44.210, 15.350], [44.210, 15.360], [44.200, 15.360], [44.200, 15.350]]
    ],
}


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.scouting_pins')") is None:
            return "schema not migrated (scouting_pins missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api.routers import fields, notifications, recommendations

    return main, fields, notifications, recommendations


def _user(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{tenant[:8]}", tenant_id=tenant, role=UserRole.MANAGER, name_ar="مدير"
    )


class Live:
    """Owner connection for setup/measurement + a pool that runs as a NOBYPASSRLS role.

    The CI database user is a superuser, which bypasses RLS even with FORCE; a pin on another
    tenant's field would then be "found". When the DSN user can bypass RLS, a throwaway
    NOLOGIN NOBYPASSRLS role is created and every pooled connection ``SET ROLE``s to it.
    """

    def __init__(self):
        self.tenant_a = str(uuid.uuid4())
        self.tenant_b = str(uuid.uuid4())
        self.field_id = f"hb-{uuid.uuid4().hex[:12]}"
        self.role: str | None = None

    async def __aenter__(self):
        self.owner = await asyncpg.connect(DSN)
        bypass = await self.owner.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        if bypass:
            self.role = f"hb_rls_{uuid.uuid4().hex[:10]}"
            await self.owner.execute(
                f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
            )

        role = self.role

        async def setup(conn):
            if role:
                await conn.execute(f'SET ROLE "{role}"')

        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3, setup=setup)
        await self.owner.execute(
            "INSERT INTO fields (field_id, name, tenant_id, geometry) VALUES ($1, $2, $3::uuid, $4::jsonb)",
            self.field_id,
            "حقل اختبار الإدامة",
            self.tenant_a,
            json.dumps(FIELD_GEOMETRY),
        )
        return self

    async def __aexit__(self, *exc):
        try:
            await self.owner.execute(
                "DELETE FROM scouting_pins WHERE tenant_id = ANY($1::uuid[])",
                [self.tenant_a, self.tenant_b],
            )
            await self.owner.execute(
                "DELETE FROM notification_preferences WHERE tenant_id = ANY($1::uuid[])",
                [self.tenant_a, self.tenant_b],
            )
            await self.owner.execute("DELETE FROM fields WHERE field_id = $1", self.field_id)
        finally:
            await self.pool.close()
            if self.role:
                await self.owner.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await self.owner.close()


def _run(coro_fn):
    async def body():
        async with Live() as live:
            await coro_fn(live)

    asyncio.run(body())


def _pin(field_id: str, lat: float, lng: float):
    from api.main import PinCreateRequest

    return PinCreateRequest(
        pin_id=f"pin-{uuid.uuid4().hex[:12]}",
        field_id=field_id,
        lat=lat,
        lng=lng,
        issue_category="pest",
        severity="high",
    )


# ── S-H2: scouting pins ────────────────────────────────────────────────────


def test_a_pin_inside_the_callers_field_is_stored_and_reported_persisted(monkeypatch):
    main, fields, _, _ = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        req = _pin(live.field_id, 15.355, 44.205)
        out = await fields.create_pin(live.field_id, req, user=_user(live.tenant_a))
        row = await live.owner.fetchrow(
            "SELECT field_id, created_at FROM scouting_pins WHERE pin_id = $1", req.pin_id
        )
        assert out["persisted"] is True, out
        assert row is not None and row["field_id"] == live.field_id
        assert isinstance(row["created_at"], datetime)

    _run(case)


def test_a_pin_on_another_tenants_field_is_404_and_writes_nothing(monkeypatch):
    from fastapi import HTTPException

    main, fields, _, _ = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        req = _pin(live.field_id, 15.355, 44.205)
        with pytest.raises(HTTPException) as caught:
            await fields.create_pin(live.field_id, req, user=_user(live.tenant_b))
        assert caught.value.status_code == 404
        assert not await live.owner.fetchval(
            "SELECT count(*) FROM scouting_pins WHERE pin_id = $1", req.pin_id
        )

    _run(case)


def test_a_pin_outside_the_field_boundary_is_422_and_writes_nothing(monkeypatch):
    from fastapi import HTTPException

    main, fields, _, _ = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        # 0.0005 deg west of the boundary at lat 15.355 is ~54 m: beyond the GPS tolerance.
        req = _pin(live.field_id, 15.355, 44.1995)
        with pytest.raises(HTTPException) as caught:
            await fields.create_pin(live.field_id, req, user=_user(live.tenant_a))
        assert caught.value.status_code == 422
        assert not await live.owner.fetchval(
            "SELECT count(*) FROM scouting_pins WHERE pin_id = $1", req.pin_id
        )

    _run(case)


def test_a_pin_a_few_metres_past_the_boundary_is_within_gps_tolerance(monkeypatch):
    main, fields, _, _ = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        # 0.0001 deg east of the boundary at lat 15.355 is ~11 m, under the 25 m tolerance.
        req = _pin(live.field_id, 15.355, 44.2101)
        out = await fields.create_pin(live.field_id, req, user=_user(live.tenant_a))
        assert out["persisted"] is True, out

    _run(case)


# ── S-H2: recommendations ──────────────────────────────────────────────────


def test_a_faithful_resend_survives_a_later_boundary_revision(monkeypatch):
    """The boundary judges a new observation; a stored pin's resend is settled by comparison."""
    from fastapi import HTTPException

    main, fields, _, _ = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        req = _pin(live.field_id, 15.355, 44.205)
        first = await fields.create_pin(live.field_id, req, user=_user(live.tenant_a))
        assert first["persisted"] is True
        far = {
            "type": "Polygon",
            "coordinates": [
                [
                    [44.300, 15.450],
                    [44.310, 15.450],
                    [44.310, 15.460],
                    [44.300, 15.460],
                    [44.300, 15.450],
                ]
            ],
        }
        await live.owner.execute(
            "UPDATE fields SET geometry = $2::jsonb WHERE field_id = $1",
            live.field_id,
            json.dumps(far),
        )
        assert await live.owner.fetchval(
            "SELECT NOT ST_DWithin(geom::geography,"
            " ST_SetSRID(ST_MakePoint(44.205, 15.355), 4326)::geography, 25)"
            " FROM fields WHERE field_id = $1",
            live.field_id,
        ), "the revised boundary must exclude the stored pin"
        again = await fields.create_pin(live.field_id, req, user=_user(live.tenant_a))
        assert again["persisted"] is True
        with pytest.raises(HTTPException) as caught:
            await fields.create_pin(
                live.field_id, _pin(live.field_id, 15.355, 44.205), user=_user(live.tenant_a)
            )
        assert caught.value.status_code == 422

    _run(case)


def test_a_recommendation_with_the_engines_iso_timestamp_is_written(monkeypatch):
    """The engine stamps ``datetime.now().isoformat()``; that string must reach the row.

    Run on the caller-supplied connection inside a transaction that is rolled back, because
    governed recommendation rows are immutable (no DELETE) and must not outlive the test.
    """
    main, _, _, recommendations = _platform()

    async def case(live):
        # The event bus shares the transaction and now requires a real pool.
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        user = _user(live.tenant_a)
        req = main.RecommendationRequest(
            tenant_id=live.tenant_a,
            farm_id="farm-hb",
            field_id=live.field_id,
            crop="tomato",
            validation={},
        )
        rec_id = f"rec-{uuid.uuid4().hex[:12]}"
        enriched = {
            "rec_id": rec_id,
            "delivered": True,
            "reason_ar": "اختبار",
            "base_recommendation": {"action": "irrigate"},
            "cross_reference": {"count": 0},
            "provenance": {"model_versions": {}},
            "timestamp": datetime.now().isoformat(),
        }
        async with live.pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true), "
                    "set_config('app.current_user_id', $2, true)",
                    live.tenant_a,
                    user.user_id,
                )
                persisted = await recommendations._persist_recommendation(
                    user, req, enriched, conn=conn
                )
                issued_at = await conn.fetchval(
                    "SELECT issued_at FROM recommendations WHERE rec_id = $1", rec_id
                )
            finally:
                await tx.rollback()
        assert persisted is True
        assert isinstance(issued_at, datetime)

    _run(case)


def test_the_recommendation_endpoint_reports_persisted_only_for_a_stored_row(monkeypatch):
    """The reviewer's symptom: ``delivered: true`` with an empty table. Now the body says.

    Governed recommendation rows reject DELETE by trigger, so the row this writes is removed
    afterwards with triggers suspended (``session_replication_role``, superuser only); under a
    non-superuser DSN it stays behind under its throwaway tenant.
    """
    main, _, _, recommendations = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        farm = f"farm-hb-{live.tenant_a[:8]}"
        user = _user(live.tenant_a)
        req = main.RecommendationRequest(
            tenant_id=live.tenant_a,
            farm_id=farm,
            field_id=live.field_id,
            crop="tomato",
            validation={},
        )
        # F180-N06: the farm comes from the server's grants; without one the core refuses
        # (and the refusal is recorded as a row that is not delivered).
        denied = await recommendations.recommendations(req, user=user)
        assert json.loads(denied.body)["delivered"] is False
        await live.owner.execute(
            "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, 'مزرعة اختبار', $2::uuid)",
            farm,
            live.tenant_a,
        )
        await live.owner.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
            " VALUES ($1::uuid, $2, $3, 'test')",
            live.tenant_a,
            user.user_id,
            farm,
        )
        user = _user(live.tenant_a)
        try:
            resp = await recommendations.recommendations(req, user=user)
            body = json.loads(resp.body)
            stored = await live.owner.fetchval(
                "SELECT count(*) FROM recommendations WHERE rec_id = $1 AND delivered",
                body.get("rec_id"),
            )
        finally:
            await live.owner.execute("DELETE FROM farm_access_grants WHERE farm_id = $1", farm)
            await live.owner.execute("DELETE FROM farms WHERE farm_id = $1", farm)
            if await live.owner.fetchval(
                "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
            ):
                async with live.owner.transaction():
                    await live.owner.execute("SET LOCAL session_replication_role = replica")
                    await live.owner.execute(
                        "DELETE FROM event_outbox WHERE event_id IN "
                        "(SELECT event_id FROM events WHERE tenant_id::text = $1)",
                        live.tenant_a,
                    )
                    await live.owner.execute(
                        "DELETE FROM events WHERE tenant_id::text = $1", live.tenant_a
                    )
                    await live.owner.execute(
                        "DELETE FROM recommendations WHERE tenant_id = $1::uuid", live.tenant_a
                    )
        assert body["delivered"] is True, body
        assert body["persisted"] is True, body
        assert stored == 1

    _run(case)


@pytest.mark.parametrize("route", ["base", "for-field"])
def test_a_recommendation_is_decided_on_the_stored_farm_of_its_field(monkeypatch, route):
    """F180-N06: the caller names the field; the server says which farm it is on.

    A farm left out, or another farm the caller does hold, never opens the field of a farm the
    caller was not granted.
    """
    main, _, _, recommendations = _platform()
    from fastapi import HTTPException

    async def ask(live, field_id, farm_id, role=None):
        from core.canonical_schemas import UserRole

        user = _user(live.tenant_a)
        if role:
            user = replace(user, role=UserRole(role))
        try:
            if route == "base":
                resp = await recommendations.recommendations(
                    main.RecommendationRequest(
                        tenant_id=live.tenant_a,
                        farm_id=farm_id,
                        field_id=field_id,
                        crop="tomato",
                        validation={},
                    ),
                    user=user,
                )
            else:
                resp = await recommendations.recommendations_for_field(
                    recommendations.FieldRecommendationRequest(
                        field_id=field_id, farm_id=farm_id, crop="tomato"
                    ),
                    user=user,
                )
        except HTTPException as exc:
            return exc.status_code, exc.detail
        return resp.status_code, json.loads(resp.body).get("delivered")

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
        stored: list[str | None] = []

        async def record(_user, req, _enriched, *, conn=None):
            stored.append(req.farm_id)
            return True

        # Governed rows reject DELETE, so the write is recorded instead of made.
        monkeypatch.setattr(recommendations, "_persist_recommendation", record)
        mine, theirs = f"mine-{live.tenant_a[:8]}", f"theirs-{live.tenant_a[:8]}"
        their_field = f"{live.field_id}-t"
        try:
            for farm in (mine, theirs):
                await live.owner.execute(
                    "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, 'x', $2::uuid)",
                    farm,
                    live.tenant_a,
                )
            await live.owner.execute(
                "UPDATE fields SET farm_id = $2 WHERE field_id = $1", live.field_id, mine
            )
            await live.owner.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry, farm_id)"
                " SELECT $1, name, tenant_id, geometry, $2 FROM fields WHERE field_id = $3",
                their_field,
                theirs,
                live.field_id,
            )
            # No grant at all, and the farm left out: refused, not "every farm".
            assert await ask(live, live.field_id, "") == (403, "farm_access_denied")
            await live.owner.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                " VALUES ($1::uuid, $2, $3, 'test')",
                live.tenant_a,
                _user(live.tenant_a).user_id,
                mine,
            )
            # Another farm's field, under the farm the caller holds, its own farm, or none.
            for claimed in (mine, theirs, ""):
                assert await ask(live, their_field, claimed) == (403, "farm_access_denied")
            assert await ask(live, "no-such-field", mine) == (404, "field_not_found")
            assert await ask(live, live.field_id, theirs) == (422, "field_not_in_farm")
            assert stored == []
            # The caller's own field, with or without its farm: the stored farm is recorded.
            assert await ask(live, live.field_id, mine) == (200, True)
            assert await ask(live, live.field_id, "") == (200, True)
            assert await ask(live, their_field, "", role="owner") == (200, True)
            assert stored == [mine, mine, theirs]
            # ADR-0053 states it: an unknown field is refused for everyone but the owner.
            assert await ask(live, "no-such-field", "") == (404, "field_not_found")
            assert await ask(live, "no-such-field", "", role="owner") == (200, True)
        finally:
            await live.owner.execute("DELETE FROM farm_access_grants WHERE farm_id = $1", mine)
            await live.owner.execute(
                "DELETE FROM fields WHERE field_id = ANY($1::text[])", [their_field, live.field_id]
            )
            await live.owner.execute(
                "DELETE FROM farms WHERE farm_id = ANY($1::text[])", [mine, theirs]
            )

    _run(case)


# ── R-H6: notification preferences ─────────────────────────────────────────


def test_notification_preferences_are_saved_and_then_updated_in_place(monkeypatch):
    main, _, notifications, _ = _platform()

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        user = _user(live.tenant_a)
        first = main.NotificationPreferences(email_enabled=True, email_address="a@example.org")
        second = main.NotificationPreferences(email_enabled=True, email_address="b@example.org")
        await notifications.update_notification_preferences(first, user=user)
        out = await notifications.update_notification_preferences(second, user=user)
        rows = await live.owner.fetch(
            "SELECT email_address FROM notification_preferences "
            "WHERE tenant_id = $1::uuid AND user_ref = $2",
            live.tenant_a,
            user.user_id,
        )
        assert out.email_address == "b@example.org"
        assert [r["email_address"] for r in rows] == ["b@example.org"]

    _run(case)


# ── ISOXML packages: one stored package for requests that arrive together ──


def test_three_exports_at_once_store_one_package(monkeypatch):
    """The table is held against inserts until every request waits, so the race is not left to luck.

    Without the lock in ``export_prescription`` all three read «no package yet» and then wait to
    insert their own; with it one waits to insert and the others wait for that one.
    A later change of profile must produce a distinct immutable package (lab K5).
    """
    main, *_ = _platform()
    from api.routers import prescriptions

    waiting = """
        WITH RECURSIVE held(pid) AS (
            SELECT pg_backend_pid()
            UNION
            SELECT l.pid FROM pg_locks l, held h
            WHERE NOT l.granted AND h.pid = ANY(pg_blocking_pids(l.pid))
        ) SELECT count(*) - 1 FROM held
    """

    async def case(live):
        monkeypatch.setattr(main, "_DB_POOL", live.pool)
        user = _user(live.tenant_a)
        profile, prescription = f"tc-{uuid.uuid4().hex[:12]}", f"rx-{uuid.uuid4().hex[:12]}"
        zone = {"geometry": FIELD_GEOMETRY, "rate": 25.0, "unit": "kg/ha"}
        zone |= {"rate_basis": "product", "product_ref": "Urea 46"}
        await live.owner.execute(
            "INSERT INTO machine_control_profiles (profile_id, tenant_id, vendor, controller_model,"
            " task_controller_version, supported_units, created_by)"
            " VALUES ($1, $2::uuid, 'V', 'M', '4', '[\"kg/ha\"]', 'test')",
            profile,
            live.tenant_a,
        )
        await live.owner.execute(
            "INSERT INTO prescriptions (prescription_id, tenant_id, field_id, name, product_type,"
            " zones, created_by) VALUES ($1, $2::uuid, $3, 'r', 'fertility', $4::jsonb, 'test')",
            prescription,
            live.tenant_a,
            live.field_id,
            json.dumps([zone]),
        )

        def export():
            return prescriptions.export_prescription(
                field_id=live.field_id,
                prescription_id=prescription,
                fmt="isoxml",
                machine_profile_id=profile,
                artifact_id=None,
                crop=None,
                user=user,
            )

        requests = []
        try:
            async with live.owner.transaction():
                await live.owner.execute(
                    "LOCK TABLE machinery_export_artifacts IN SHARE ROW EXCLUSIVE MODE"
                )
                requests = [asyncio.create_task(export()) for _ in range(3)]
                for _ in range(200):
                    if await live.owner.fetchval(waiting) == 3 or any(r.done() for r in requests):
                        break
                    await asyncio.sleep(0.05)
                assert await live.owner.fetchval(waiting) == 3
            answers = await asyncio.wait_for(asyncio.gather(*requests), 30)
            stored = await live.owner.fetch(
                "SELECT artifact_id::text AS id FROM machinery_export_artifacts"
                " WHERE prescription_id = $1",
                prescription,
            )
            assert len(stored) == 1
            assert {a.headers["x-artifact-id"] for a in answers} == {stored[0]["id"]}

            # K5: a changed controller profile produces new content, not a
            # second alias for the original immutable package.
            first = answers[0]
            await live.owner.execute(
                "UPDATE machine_control_profiles SET controller_model = 'M2' WHERE profile_id = $1",
                profile,
            )
            second = await export()
            assert first.status_code == second.status_code == 200
            assert first.headers["x-package-sha256"] != second.headers["x-package-sha256"]
            assert first.headers["x-artifact-id"] != second.headers["x-artifact-id"]
            assert first.body != second.body
            stored = await live.owner.fetch(
                "SELECT artifact_id::text AS id, package_sha256, package_bytes"
                " FROM machinery_export_artifacts WHERE prescription_id = $1",
                prescription,
            )
            assert len(stored) == 2
            by_id = {row["id"]: row for row in stored}
            for answer in (first, second):
                artifact_id = answer.headers["x-artifact-id"]
                assert by_id[artifact_id]["package_sha256"] == answer.headers["x-package-sha256"]
                assert bytes(by_id[artifact_id]["package_bytes"]) == answer.body
                downloaded = await prescriptions.export_prescription(
                    field_id=live.field_id,
                    prescription_id=prescription,
                    fmt="isoxml",
                    machine_profile_id=None,
                    artifact_id=artifact_id,
                    crop=None,
                    user=user,
                )
                assert downloaded.status_code == 200
                assert downloaded.headers["x-package-sha256"] == answer.headers["x-package-sha256"]
                assert downloaded.body == answer.body
            repeated = await export()
            assert repeated.headers["x-artifact-id"] == second.headers["x-artifact-id"]
            assert repeated.body == second.body
            package_count = await live.owner.fetchval(
                "SELECT count(*) FROM machinery_export_artifacts WHERE prescription_id = $1",
                prescription,
            )
            assert package_count == 2
        finally:
            await asyncio.gather(*requests, return_exceptions=True)
            async with live.owner.transaction():
                # The packages are immutable, so their trigger is off for the test's own rows.
                await live.owner.execute("SET LOCAL session_replication_role = replica")
                for table in (
                    "machinery_export_artifacts",
                    "prescriptions",
                    "machine_control_profiles",
                ):
                    await live.owner.execute(
                        f"DELETE FROM {table} WHERE tenant_id = $1::uuid", live.tenant_a
                    )

    _run(case)
