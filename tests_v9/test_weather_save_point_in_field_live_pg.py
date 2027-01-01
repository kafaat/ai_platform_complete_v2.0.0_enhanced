"""A weather task or recommendation is saved only for a point inside the field (live PG, G1).

In the map weather window the point comes from the click and field_id from the selected field;
nothing tied them, so a window probed outside the field was saved against it. The save paths
now check the point against the tenant's stored field geometry (PostGIS ST_Covers) before
any insert. This file drives the real routes over HTTP into the platform app, against a
migrated Postgres through a NOBYPASSRLS role:

  - a point outside the field is refused (422 point_outside_field) on both save paths, and
    nothing is stored;
  - a field of another tenant answers 404 field_not_found;
  - a field with no stored geometry is refused (422 field_geometry_missing);
  - a point inside the field is saved (the positive control);
  - a retry, a replay or six requests at once are one task, one event and one decision record,
    also when decision-service owns the record; another Idempotency-Key is another request.

Only the weather plan is fixed (a recommended, safe spraying window); the database is real.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unusable database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("WEATHER_SAVE_POINT_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    """Import ``module``; under the certification switch a missing one fails the run."""
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
# The module connects as the schema owner and creates its own throwaway NOBYPASSRLS role for the
# request path. On its certifying CI step the owner comes from TEST_DATABASE_ADMIN_URL, so the
# step's TEST_DATABASE_URL never names a privileged role.
DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
RING = [[44.200, 15.300], [44.204, 15.300], [44.204, 15.304], [44.200, 15.304], [44.200, 15.300]]
INSIDE = {"lat": 15.302, "lon": 44.202}
OUTSIDE = {"lat": 15.402, "lon": 44.302}
# Every gate api.decision_sor_mode needs before decision-service owns the decision record.
STRICT_GATES = (
    "DECISION_SERVICE_SOR_ENABLED",
    "DECISION_SERVICE_MIGRATIONS_VERIFIED",
    "DECISION_SERVICE_BACKFILL_VERIFIED",
    "DECISION_SERVICE_TENANT_ISOLATION_VERIFIED",
    "DECISION_SERVICE_OUTBOX_VERIFIED",
    "DECISION_SERVICE_STAGING_CUTOVER_APPROVED",
    "DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED",
)


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in ("field_tasks", "fields", "farms", "users", "recommendations"):
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"WEATHER_SAVE_POINT_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api.routers import fields as fields_router
    from api.routers import weather as weather_router

    return main, fields_router, weather_router


async def _journey(monkeypatch) -> dict:
    main, fields_router, weather_router = _platform()
    from core.canonical_schemas import UserRole, UserSchema

    tenant = str(uuid.uuid4())
    other_tenant = str(uuid.uuid4())
    owner = await asyncpg.connect(DSN)
    role = None
    if await owner.fetchval(
        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ):
        role = f"wx_rls_{uuid.uuid4().hex[:10]}"
        await owner.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}";'
            f'GRANT sahool_r27_call_platform TO "{role}";'
        )

    async def setup(conn):
        if role:
            await conn.execute(f'SET ROLE "{role}"')

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4, setup=setup)
    monkeypatch.setattr(main, "_DB_POOL", pool)
    # DATA-01 PR-2: the task is written by its owner, field-management-service.
    from tests_v9.field_task_owner_inprocess import install as _owner_in_process

    _owner_in_process(monkeypatch, DSN, role)
    # The per-client minute window is shared by every test in the process; this journey
    # must not spend it for the live tests that follow (as test_farm_access_scope_live_pg).
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)

    async def no_imagery(**_kwargs):
        return None

    monkeypatch.setattr(fields_router, "_kick_imagery_processing", no_imagery)

    window = {
        "operation": "spraying",
        "recommended": True,
        "priority": 0.9,
        "best": {
            "time": "+3h",
            "hour_offset": 3,
            "operation": {
                "operation": "spraying",
                "score": 0.9,
                "suitability": "optimal",
                "safe": True,
                "limiting_factors": [],
            },
        },
    }

    def plan_at(hour):
        # Move the evidence with the forecast, including the following day on keyed retries.
        frames = [
            {
                **window["best"],
                "time": f"+{offset}h",
                "hour_offset": offset,
                "weather_time": f"2026-11-{16 + offset // 24:02d}T{offset % 24:02d}:00",
                "operation": dict(window["best"]["operation"]),
            }
            for offset in (hour, hour + 1)
        ]
        top = {**window, "best": frames[0], "frames": frames}
        return {"operations": [top], "recommended_now": [top], "top_recommendation": top}

    async def fixed_plan(**_kwargs):
        return plan_at(window["best"]["hour_offset"])

    class ForecastClock(datetime):
        @classmethod
        def now(cls, tz=None):
            anchor = cls(2026, 11, 16, tzinfo=UTC)
            return anchor.astimezone(tz) if tz is not None else anchor.replace(tzinfo=None)

    # Match plan_at's UTC origin. Unkeyed saves use the recommended day, so +3..+8
    # must stay on one date while the keyed +28 retry must still cross midnight.
    monkeypatch.setattr(weather_router, "datetime", ForecastClock)
    assert (
        len({weather_router._recommended_date_from_frame({"hour_offset": h}) for h in range(3, 9)})
        == 1
    )
    assert weather_router._recommended_date_from_frame({"hour_offset": 28}) == "2026-11-17"
    monkeypatch.setattr(weather_router, "weather_operation_plan", fixed_plan)
    manager = await owner.fetchval(
        "INSERT INTO users (email, password_hash, full_name, role, tenant_id, active)"
        " VALUES ($1, 'x', 'manager', 'manager', $2::uuid, true) RETURNING id",
        f"manager.{uuid.uuid4().hex[:8]}@example.org",
        tenant,
    )
    # A field of another tenant, and a field of this tenant with no stored geometry.
    foreign_field = f"wx-foreign-{uuid.uuid4().hex[:8]}"
    bare_field = f"wx-bare-{uuid.uuid4().hex[:8]}"
    await owner.execute(
        "INSERT INTO fields (field_id, name, tenant_id, geom) VALUES"
        " ($1, 'foreign', $2::uuid, ST_SetSRID(ST_GeomFromGeoJSON($3), 4326))",
        foreign_field,
        other_tenant,
        json.dumps({"type": "Polygon", "coordinates": [RING]}),
    )
    await owner.execute(
        "INSERT INTO fields (field_id, name, tenant_id, lat, lon) VALUES"
        " ($1, 'bare', $2::uuid, 15.302, 44.202)",
        bare_field,
        tenant,
    )
    acting = {"user": None}
    main.app.dependency_overrides[main.get_current_user] = lambda: acting["user"]

    def as_(user_id, user_role: UserRole):
        acting["user"] = UserSchema(
            user_id=str(user_id), tenant_id=tenant, role=user_role, name_ar="u"
        )

    async def counts():
        return (
            await owner.fetchval(
                "SELECT count(*) FROM field_tasks WHERE tenant_id = $1::uuid", tenant
            ),
            await owner.fetchval(
                "SELECT count(*) FROM recommendations WHERE tenant_id = $1::uuid", tenant
            ),
        )

    async def stored(notes: str):
        """Tasks and platform events of the requests that carried ``notes``, and all decisions."""
        tasks = await owner.fetch(
            "SELECT task_id::text AS id FROM field_tasks WHERE tenant_id = $1::uuid"
            " AND notes LIKE '%' || $2 || '%'",
            tenant,
            notes,
        )
        ids = [r["id"] for r in tasks]
        return (
            ids,
            await owner.fetchval(
                "SELECT count(*) FROM events WHERE entity_type = 'task' AND entity_id = ANY($1)",
                ids,
            ),
            await owner.fetchval(
                "SELECT count(*) FROM decision_record WHERE tenant_id = $1::uuid", tenant
            ),
        )

    async def _lost_reply_then_retry(header, field_id):
        """The owner commits and its answer is lost; the client retries on a newer forecast."""
        from api.routers import tasks as task_client

        notes = f"retry-{uuid.uuid4().hex[:8]}"
        body = {"field_id": field_id, **INSIDE, "operation": "spraying", "notes": notes}
        headers = {} if header is None else {"Idempotency-Key": header.encode()}
        path = "/api/v1/weather/tasks/from-operation-plan"
        decisions = (await stored(notes))[2]
        answer, scores = task_client._owner_call, window["best"]["operation"]

        async def lose_the_answer(method, owner_path, tenant_id, **kwargs):
            await answer(method, owner_path, tenant_id, **kwargs)
            raise task_client.TaskOwnerUnavailable("the answer is lost")

        with monkeypatch.context() as patch:
            patch.setattr(task_client, "_owner_call", lose_the_answer)
            lost = await client.post(path, json=body, headers=headers)
        after_loss = await stored(notes)
        with monkeypatch.context() as patch:
            patch.setitem(scores, "limiting_factors", ["wind"])  # the notes change with it
            retry = await client.post(path, json=body, headers=headers)
        again = await client.post(path, json=body, headers=headers)
        other = await client.post(path, json={**body, "notes": notes + " b"}, headers=headers)
        ids, events, after = await stored(notes)
        return {
            "statuses": [r.status_code for r in (lost, retry, again, other)],
            "after_loss": (len(after_loss[0]), after_loss[2] - decisions),
            "ids": [r.json().get("task", {}).get("task_id") for r in (retry, again, other)],
            "replayed": [r.json().get("replayed") for r in (retry, again, other)],
            "stored": (sorted(ids), events),
            "decisions": after - decisions,
            "decision_ids": [r.json().get("weather_decision_id") for r in (retry, again, other)],
            "why": [r.json().get("weather_decision_why_ar") for r in (retry, again)],
        }

    async def _decision_events(ids):
        """The payloads of the DECISION_RECORDED events of ``ids``."""
        rows = await owner.fetch(
            "SELECT payload::text AS payload FROM events WHERE entity_type = 'decision_record'"
            " AND entity_id = ANY($1)",
            ids,
        )
        return [json.loads(r["payload"]) for r in rows]

    def _decision_service(patch, *, owns_the_record: bool):
        """decision-service stood in for at the platform's client, by its own contract.

        One row per decision_id and 409 ``decision_id_payload_mismatch`` for another version of it
        (services/decision-service/persistence.py ``persist_decision_record``). Returns its rows
        and the ids it was called with.
        """
        from api import decision_service_client
        from fastapi import HTTPException

        rows: dict[str, dict] = {}
        sent: list[str] = []

        async def record_decision(payload, *, tenant_id=None):
            sent.append(payload["decision_id"])
            value = json.loads(json.dumps(payload["decision_value"]))
            if rows.setdefault(payload["decision_id"], value) != value:
                raise HTTPException(409, {"detail": "decision_id_payload_mismatch"})
            return {"authoritative": True, "persisted": True, "decision_id": sent[-1]}

        patch.setattr(decision_service_client, "record_decision", record_decision)
        if owns_the_record:
            patch.setenv("SAHOOL_DECISION_WRITE_MODE", "decision_service_sor")
            for gate in STRICT_GATES:
                patch.setenv(gate, "true")
        return rows, sent

    async def _at_once_and_by_key(field_id):
        """Six equal requests at once, each on a forecast of its own; then the same body under two
        client keys, one sent twice."""
        hours = iter(range(3, 9))

        async def moving_plan(**_kwargs):
            return plan_at(next(hours))

        path, notes = "/api/v1/weather/tasks/from-operation-plan", f"many-{uuid.uuid4().hex[:8]}"
        body = {"field_id": field_id, **INSIDE, "operation": "spraying", "notes": notes}
        before = (await stored(notes))[2]
        with monkeypatch.context() as patch:
            _rows, mirrored = _decision_service(patch, owns_the_record=False)
            patch.setattr(weather_router, "weather_operation_plan", moving_plan)
            six = await asyncio.gather(*(client.post(path, json=body) for _ in range(6)))
        ids, events, after = await stored(notes)
        decisions = {r.json().get("weather_decision_id") for r in six}
        at_once = (
            [r.status_code for r in six],
            len(ids),
            events,
            after - before,
            len(decisions),
            [
                (e.get("source"), e.get("confidence"), e.get("field_id") == field_id)
                for e in await _decision_events(list(decisions))
            ],
            len(mirrored),
        )
        keyed = [
            (await client.post(path, json=body, headers={"Idempotency-Key": key})).json()
            for key in ("wx-key-1", "wx-key-2", "wx-key-1")
        ]
        named = [(r["task"]["task_id"], r["weather_decision_id"]) for r in keyed]
        # Exercise the UTC boundary without consuming extra HTTP rate-limit slots.
        from api.routers.tasks import weather_task_key

        request = weather_router.WeatherTaskFromPlanRequest(**body)
        today, tomorrow = (
            weather_router._recommended_date_from_frame(plan_at(hour)["top_recommendation"]["best"])
            for hour in (23, 24)
        )
        assert (today, tomorrow) == ("2026-11-16", "2026-11-17")
        assert weather_task_key(request, None, today) != weather_task_key(request, None, tomorrow)
        assert weather_task_key(request, "k", today) == weather_task_key(request, "k", tomorrow)
        return at_once, named, len((await stored(notes))[0])

    async def _decision_service_owns_the_record(field_id):
        """Strict mode: a task, its replay, and its replay on a newer forecast."""
        path, notes = "/api/v1/weather/tasks/from-operation-plan", f"strict-{uuid.uuid4().hex[:8]}"
        body = {"field_id": field_id, **INSIDE, "operation": "spraying", "notes": notes}
        platform_rows = (await stored(notes))[2]
        with monkeypatch.context() as patch:
            rows, sent = _decision_service(patch, owns_the_record=True)
            answers = [await client.post(path, json=body), await client.post(path, json=body)]
            patch.setitem(window["best"]["operation"], "limiting_factors", ["wind"])
            answers.append(await client.post(path, json=body))
        ids, events, after = await stored(notes)
        return {
            "statuses": [r.status_code for r in answers],
            "replayed": [r.json().get("replayed") for r in answers],
            "one_decision": {r.json().get("weather_decision_id") for r in answers} == set(rows),
            "service_rows": len(rows),
            "tasks": (len(ids), events),
            "platform_rows": after - platform_rows,
            "why": [r.json().get("weather_decision_why_ar") for r in answers],
        }

    async def _forecast_moves_before_the_task(field_id, *, strict: bool, key: str | None):
        """The owner is down, the forecast moves (with a client key: to another day), a retry
        creates the task, and the same request comes once more."""
        from api.routers import tasks as task_client

        async def down(*_args, **_kwargs):
            raise task_client.TaskOwnerUnavailable("field_task_owner_unreachable")

        path, notes = "/api/v1/weather/tasks/from-operation-plan", f"moved-{uuid.uuid4().hex[:8]}"
        body = {"field_id": field_id, **INSIDE, "operation": "spraying", "notes": notes}
        headers = {"Idempotency-Key": key} if key else {}
        with monkeypatch.context() as patch:
            rows, sent = _decision_service(patch, owns_the_record=strict)
            with monkeypatch.context() as owner_down:
                owner_down.setattr(task_client, "_owner_call", down)
                lost = await client.post(path, json=body, headers=headers)
            patch.setitem(window["best"], "hour_offset", 28 if key else 4)
            retry = await client.post(path, json=body, headers=headers)
            calls = len(sent)
            again = await client.post(path, json=body, headers=headers)
        answer = retry.json()
        decision_id = answer.get("weather_decision_id")
        platform = {
            r["decision_id"]: json.loads(r["value"])
            for r in await owner.fetch(
                "SELECT decision_id, decision_value::text AS value FROM decision_record"
                " WHERE decision_id = ANY($1)",
                list({decision_id, *rows}),
            )
        }
        task = await owner.fetchrow(
            "SELECT t.notes, o.payload->>'decision_id' AS made_from FROM field_tasks t"
            " JOIN field_task_event_outbox o ON o.task_id = t.task_id"
            " WHERE t.tenant_id = $1::uuid AND t.notes LIKE '%' || $2 || '%'",
            tenant,
            notes,
        )
        return {
            "statuses": [r.status_code for r in (lost, retry, again)],
            "why": answer.get("weather_decision_why_ar"),
            "same_task_and_decision": (
                again.json().get("replayed"),
                again.json()["task"]["task_id"] == answer["task"]["task_id"],
                again.json()["weather_decision_id"] == decision_id,
                again.json()["weather_decision_why_ar"],
            ),
            "made_from": task["made_from"] == decision_id,
            "notes": task["notes"],
            "decision": (rows if strict else platform).get(decision_id),
            "mirrored": rows.get(decision_id),
            "platform_ids": set(platform) == (set() if strict else {decision_id}),
            "calls_of_the_replay": len(sent) - calls,
        }

    async def _the_id_is_taken(field_id):
        """The record's id already names another row: another field, type or value, or a tenant."""
        path, notes = "/api/v1/weather/tasks/from-operation-plan", f"taken-{uuid.uuid4().hex[:8]}"
        body = {"field_id": field_id, **INSIDE, "operation": "spraying", "notes": notes}
        first = (await client.post(path, json={**body, "notes": "taken"})).json()
        value = await owner.fetchval(
            "SELECT decision_value::text FROM decision_record WHERE decision_id = $1",
            first["weather_decision_id"],
        )
        plan = "weather_operation_plan"
        # Each row differs from the request's own record in one thing; the last one is that record.
        kinds = {
            "field": (tenant, bare_field, plan, value),
            "type": (tenant, field_id, "irrigation", value),
            "value": (tenant, field_id, plan, '{"other": true}'),
            "tenant": (other_tenant, field_id, plan, value),
            "same": (tenant, field_id, plan, value),
        }
        got = {}
        for kind, row in kinds.items():
            taken = f"weather-taken-{uuid.uuid4().hex[:12]}"
            await owner.execute(
                "INSERT INTO decision_record (decision_id, tenant_id, field_id, decision_type,"
                " stage, decision_value) VALUES ($1, $2::uuid, $3, $4, 'decision', $5::jsonb)",
                taken,
                *row,
            )
            with monkeypatch.context() as patch:
                patch.setattr(weather_router, "weather_task_decision_id", lambda *_a, t=taken: t)
                res = await client.post(path, json=body)
            tasks = len((await stored(notes))[0])
            got[kind] = (res.status_code, res.json().get("detail"), tasks)
        return got

    async def _decision_store_down(field_id):
        """The platform's own write fails: the owner must not have been asked for a task."""

        async def down(*_args):
            raise RuntimeError("the decision store is down")

        notes = f"down-{uuid.uuid4().hex[:8]}"
        with monkeypatch.context() as patch:
            patch.setattr(weather_router, "_persist_weather_decision_record", down)
            res = await client.post(
                "/api/v1/weather/tasks/from-operation-plan",
                json={"field_id": field_id, **INSIDE, "operation": "spraying", "notes": notes},
            )
        return res.status_code, (await stored(notes))[0]

    out: dict = {}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
            timeout=60,
        ) as client:
            as_(0, UserRole.OWNER)
            farm = await client.post("/api/v1/farms", json={"name": "مزرعة"})
            out["farm"] = farm.status_code, farm.text[:300]
            as_(manager, UserRole.MANAGER)
            field = await client.post(
                "/api/v1/fields",
                json={
                    "name": "حقل",
                    "crop": "wheat",
                    "farm_id": farm.json().get("farm_id"),
                    "geometry": {"type": "Polygon", "coordinates": [RING]},
                },
            )
            out["field"] = field.status_code, field.text[:300]
            field_id = field.json().get("field_id")

            async def post(path, fid, point, **extra):
                res = await client.post(path, json={"field_id": fid, **point, **extra})
                body = (
                    res.json()
                    if res.headers.get("content-type", "").startswith("application/json")
                    else {}
                )
                detail = body.get("detail") if isinstance(body, dict) else None
                code = detail.get("reason_code") if isinstance(detail, dict) else None
                return res.status_code, code, res.text[:300]

            task = "/api/v1/weather/tasks/from-operation-plan"
            rec = "/api/v1/weather/recommendations/from-operation-plan"
            out["task_outside"] = await post(task, field_id, OUTSIDE, operation="spraying")
            out["rec_outside"] = await post(rec, field_id, OUTSIDE)
            out["counts_after_outside"] = await counts()
            out["task_foreign"] = await post(task, foreign_field, INSIDE, operation="spraying")
            out["rec_foreign"] = await post(rec, foreign_field, INSIDE)
            out["task_bare"] = await post(task, bare_field, INSIDE, operation="spraying")
            out["counts_after_refusals"] = await counts()
            out["task_inside"] = await post(task, field_id, INSIDE, operation="spraying")
            out["stored_task"] = await owner.fetchrow(
                "SELECT task_id::text AS task_id, field_id, status FROM field_tasks"
                " WHERE tenant_id = $1::uuid",
                tenant,
            )
            # DATA-01 B1: the weather save relays the owner's TASK_CREATED into events itself.
            out["task_events"] = [
                r["event_type"]
                for r in await owner.fetch(
                    "SELECT event_type FROM events WHERE entity_type = 'task' AND entity_id = $1",
                    out["stored_task"]["task_id"] if out["stored_task"] else "",
                )
            ]
            out["field_id"] = field_id
            out["retries"] = {
                header: await _lost_reply_then_retry(header, field_id)
                for header in (None, "wx-task:مفتاح:1")
            }
            out["decision_down"] = await _decision_store_down(field_id)
            out["at_once"], out["keyed"], out["keyed_tasks"] = await _at_once_and_by_key(field_id)
            out["strict"] = await _decision_service_owns_the_record(field_id)
            out["moved"] = {
                (strict, key): await _forecast_moves_before_the_task(
                    field_id, strict=strict, key=key
                )
                for strict, key in ((s, k) for s in (False, True) for k in (None, f"day-{s}"))
            }
            out["taken"] = await _the_id_is_taken(field_id)
    finally:
        main.app.dependency_overrides.pop(main.get_current_user, None)
        await pool.close()
        try:
            # `recommendations` is append-only: a row a regression wrote stays (under a random
            # tenant) rather than hiding the assertion that names the regression.
            for table in ("decision_record", "field_tasks", "fields", "farms", "users"):
                try:
                    await owner.execute(
                        f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])",
                        [tenant, other_tenant],
                    )
                except asyncpg.PostgresError:
                    pass
        finally:
            if role:
                await owner.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
            await owner.close()
    return out


def test_weather_saves_check_the_point_against_the_field_geometry(monkeypatch):
    out = asyncio.run(_journey(monkeypatch))
    assert out["farm"][0] == 201, out["farm"]
    assert out["field"][0] == 201, out["field"]

    # A point outside the field is refused on both save paths, and nothing is stored.
    assert out["task_outside"][:2] == (422, "point_outside_field"), out["task_outside"]
    assert out["rec_outside"][:2] == (422, "point_outside_field"), out["rec_outside"]
    assert out["counts_after_outside"] == (0, 0)

    # Another tenant's field is not found; a field with no stored geometry cannot be verified.
    assert out["task_foreign"][:2] == (404, "field_not_found"), out["task_foreign"]
    assert out["rec_foreign"][:2] == (404, "field_not_found"), out["rec_foreign"]
    assert out["task_bare"][:2] == (422, "field_geometry_missing"), out["task_bare"]
    assert out["counts_after_refusals"] == (0, 0)

    # Positive control: the same window, a point inside the field, is saved as a pending task.
    assert out["task_inside"][0] == 200, out["task_inside"]
    assert out["stored_task"]["field_id"] == out["field_id"]
    assert out["stored_task"]["status"] == "pending"
    assert out["task_events"] == ["task.created"]

    # A retry after a lost answer is the same task, with the client's key or without one, even
    # when the forecast (and so the task's notes) moved in between; another request is another.
    for header, got in out["retries"].items():
        assert got["statuses"] == [503, 200, 200, 200], (header, got)
        assert got["after_loss"] == (1, 0), "the 503 kept the platform's decision record"
        retry, again, other = got["ids"]
        assert retry == again != other, (header, got)
        assert got["replayed"] == [True, True, False]
        assert got["stored"] == (sorted([retry, other]), 2), (header, got)
        # The task was made from the lost request's decision, whose row went with the 503. A retry
        # on a newer forecast does not record its own in that place: no decision is named. The
        # same forecast again is that decision, recorded then. One record per task.
        assert got["decisions"] == 2, (header, got)
        newer, same, another = got["decision_ids"]
        assert newer is None and got["why"][0] is None, (header, got)
        assert same and another and same != another and got["why"][1], (header, got)
    assert out["decision_down"] == (503, []), "a failed request left a task behind"

    # Six equal requests at once, on six forecasts, are one task, one task event, one decision, its
    # one event (with where it came from and how sure it is) and one call to the mirror.
    event = ("weather_operation_plan", 0.9, True)
    assert out["at_once"] == ([200] * 6, 1, 1, 1, 1, [event], 1), out["at_once"]
    # The client's Idempotency-Key tells two equal bodies apart, and only its repeat is a replay.
    one, two, again = out["keyed"]
    assert one == again and one[0] != two[0] and one[1] != two[1], out["keyed"]
    assert out["keyed_tasks"] == 3, "the unkeyed request and the two keys"

    # decision-service as the record's owner: one record for the task and its replays. The platform
    # does not hold its reason, so a replay on a newer forecast gives none rather than its own.
    strict = out["strict"]
    assert strict["statuses"] == [200, 200, 200], strict
    assert strict["replayed"] == [False, True, True], strict
    assert strict["one_decision"] and strict["service_rows"] == 1, strict
    assert strict["tasks"] == (1, 1) and strict["platform_rows"] == 0, strict
    first, replay, newer = strict["why"]
    assert first and first == replay and newer is None, strict

    # The task's owner was down and the forecast moved before a task existed: the task that is then
    # created has its own decision, in both modes, also under one client key on a later day.
    for (is_strict, key), got in out["moved"].items():
        case, when = (is_strict, key, got), "+28h" if key else "+4h"
        assert got["statuses"] == [503, 200, 200], case
        assert when in got["notes"] and "+3h" not in got["notes"], case
        assert got["made_from"], case
        assert got["decision"]["why_ar"] == got["why"] and when in got["why"], case
        assert got["mirrored"] == got["decision"] and got["platform_ids"], case
        assert got["same_task_and_decision"] == (True, True, True, got["why"]), case
        # Asking the record's owner again for the same record is its own replay; the mirror is not
        # asked again.
        assert got["calls_of_the_replay"] == (1 if is_strict else 0), case

    # An id that names another row is not this request's replay: refused, and no task.
    assert out["taken"].pop("same") == (200, None, 1)
    for kind, got in out["taken"].items():
        assert got == (409, {"reason_code": "decision_id_conflict"}, 0), (kind, got)


def test_the_strict_stand_in_answers_what_decision_service_answers():
    """The stand-in refuses another version of a record with the owner's own literal."""
    source = (ROOT / "services/decision-service/persistence.py").read_text(encoding="utf-8")
    assert source.count('return "decision_id_payload_mismatch"') == 2
