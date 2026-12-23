"""WAT-11 live: the authorized writer records a sample over HTTP under RLS, and the source
binding reader the salinity gate uses reads exactly what was written.

Needs PostgreSQL with all migrations (v312 included):
  TEST_DATABASE_URL        — a NOSUPERUSER/NOBYPASSRLS application role
  TEST_DATABASE_ADMIN_URL  — owner DSN, only to seed the project, the source and the binding.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
APP_URL = os.getenv("TEST_DATABASE_URL", "").strip()
ADMIN_URL = os.getenv("TEST_DATABASE_ADMIN_URL", "").strip() or APP_URL

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
CERTIFICATION_REQUIRED = os.getenv("WATER_QUALITY_WRITER_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import httpx
except ImportError:
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")


def _skip_or_fail(reason: str) -> None:
    """With the certification flag (CI), an environment that cannot run these tests fails
    instead of skipping green (lab receipt 2001-v1)."""
    if CERTIFICATION_REQUIRED:
        pytest.fail(f"water quality writer certification required: {reason}")
    pytest.skip(reason)


@pytest.fixture(autouse=True)
def _require_live_database():
    if not APP_URL:
        _skip_or_fail("TEST_DATABASE_URL not set")


def _run(case):
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as platform_main
    from core.canonical_schemas import UserRole, UserSchema

    async def body():
        admin = await asyncpg.connect(ADMIN_URL, statement_cache_size=0)
        pool = await asyncpg.create_pool(APP_URL, min_size=1, max_size=4)
        flags = await pool.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        if flags["rolsuper"] or flags["rolbypassrls"]:
            _skip_or_fail("application role bypasses RLS")
        saved = platform_main._DB_POOL
        platform_main._DB_POOL = pool
        # The DoS limiter would answer 429 to a test module's burst; it is not under test here.
        saved_rate = platform_main._RATE_LIMIT_PER_MIN
        platform_main._RATE_LIMIT_PER_MIN = 0
        acting = {}
        platform_main.app.dependency_overrides[platform_main.get_current_user] = lambda: acting[
            "user"
        ]
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=platform_main.app), base_url="http://platform"
        )

        def act(tenant, role="agronomist", user_id=None):
            acting["user"] = UserSchema(
                user_id=user_id or str(uuid.uuid4()),
                tenant_id=tenant,
                role=UserRole(role),
                name_ar="u",
            )
            return acting["user"].user_id

        async def seed(tenant):
            project, source, field = uuid.uuid4(), uuid.uuid4(), f"wat11-{uuid.uuid4().hex[:8]}"
            await admin.execute(
                "INSERT INTO irrigation_projects (id, tenant_id, name) VALUES ($1,$2,'wat11')",
                project,
                tenant,
            )
            await admin.execute(
                "INSERT INTO irrigation_water_sources"
                " (id, tenant_id, project_id, source_type, name, maximum_allowed_ec_ds_m)"
                " VALUES ($1,$2,$3,'well','wat11-src',3)",
                source,
                tenant,
                project,
            )
            await admin.execute(
                "INSERT INTO field_irrigation_source_assignments"
                " (tenant_id, field_id, water_source_id, status, priority, valid_from)"
                " VALUES ($1,$2,$3,'active',1,$4)",
                tenant,
                field,
                source,
                datetime.now(UTC) - timedelta(days=30),
            )
            return str(source), field

        async def read(tenant, field, at=None):
            from api.irrigation_source_binding import resolve_active_bindings

            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                return await resolve_active_bindings(conn, field, now=at or datetime.now(UTC))

        try:
            await case(client, admin, act, seed, read)
        finally:
            platform_main.app.dependency_overrides.pop(platform_main.get_current_user, None)
            platform_main._DB_POOL = saved
            platform_main._RATE_LIMIT_PER_MIN = saved_rate
            await client.aclose()
            await pool.close()
            await admin.close()

    asyncio.run(body())


def _post(client, source, body, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(
        f"/api/v1/irrigation/water-sources/{source}/quality-samples", json=body, headers=headers
    )


def test_a_certified_sample_with_ions_reaches_the_binding_reader():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        sampled = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        body = {
            "sampled_at": sampled,
            "quality": "certified",
            "ec_ds_m": "1.8",
            "sar": "5.0",
            "sodium_meq_l": "10",
            "calcium_meq_l": "3",
            "magnesium_meq_l": "5",
            "laboratory": "Synthetic Lab",
            "report_ref": "WQ-2026-0001",
        }
        resp = await _post(client, source, body)
        assert resp.status_code == 201, resp.text
        out = resp.json()
        assert out["decision_grade"] is True and out["water_source_id"] == source
        [binding] = await read(tenant, field)
        quality = binding["water_quality"]
        assert str(binding["water_source_id"]) == source
        assert quality is not None, binding
        stored = await admin.fetchrow(
            "SELECT tenant_id, quality, sodium_meq_l, calcium_meq_l, magnesium_meq_l, sar,"
            " ph, chloride_mg_l, evidence FROM irrigation_water_quality_samples WHERE id = $1",
            uuid.UUID(out["sample_id"]),
        )
        assert str(stored["tenant_id"]) == tenant and stored["quality"] == "certified"
        assert (stored["sodium_meq_l"], stored["calcium_meq_l"], stored["magnesium_meq_l"]) == (
            Decimal(10),
            Decimal(3),
            Decimal(5),
        )
        assert stored["ph"] is None and stored["chloride_mg_l"] is None  # unknown stays unknown
        assert '"report_ref": "WQ-2026-0001"' in stored["evidence"]

    _run(case)


def test_another_tenant_cannot_record_on_the_source_and_a_retry_records_once():
    async def case(client, admin, act, seed, read):
        tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
        source, field = await seed(tenant)
        body = {"sampled_at": datetime.now(UTC).isoformat(), "ec_ds_m": "2.2"}
        act(other)
        assert (await _post(client, source, body)).status_code == 404
        act(tenant)
        key = str(uuid.uuid4())
        first = await _post(client, source, body, key)
        again = await _post(client, source, body, key)
        assert first.status_code == 201 and again.status_code in (200, 201)
        assert again.json()["sample_id"] == first.json()["sample_id"]
        count = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1",
            uuid.UUID(source),
        )
        assert count == 1
        # A measured sample is recorded but is not decision grade: the reader keeps it out.
        [binding] = await read(tenant, field)
        assert binding["water_quality"] is None
        assert binding["non_decision_grade_sample_present"] is True

    _run(case)


def test_refusals_write_nothing():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        act(tenant)
        now = datetime.now(UTC)
        cases = [
            ({"sampled_at": now.isoformat(), "quality": "certified", "ec_ds_m": "1"}, 422),
            (
                {
                    "sampled_at": now.isoformat(),
                    "sar": "9",
                    "sodium_meq_l": "10",
                    "calcium_meq_l": "3",
                    "magnesium_meq_l": "5",
                },
                422,
            ),
            ({"sampled_at": (now + timedelta(hours=1)).isoformat(), "ec_ds_m": "1"}, 422),
            ({"sampled_at": now.isoformat()}, 422),
        ]
        for body, status in cases:
            resp = await _post(client, source, body)
            assert resp.status_code == status, (body, resp.text)
        act(tenant, role="worker")
        assert (
            await _post(client, source, {"sampled_at": now.isoformat(), "ec_ds_m": "1"})
        ).status_code == 403
        assert (
            await _post(client, str(uuid.uuid4()), {"sampled_at": now.isoformat(), "ec_ds_m": "1"})
        ).status_code in (403,)
        act(tenant)
        assert (
            await _post(client, str(uuid.uuid4()), {"sampled_at": now.isoformat(), "ec_ds_m": "1"})
        ).status_code == 404
        count = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1",
            uuid.UUID(source),
        )
        assert count == 0

    _run(case)


def test_one_key_reused_on_another_source_is_a_conflict_not_the_first_sample():
    """Review of #2001: the request digest is scoped by the source in the path."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source_a, _ = await seed(tenant)
        source_b, _ = await seed(tenant)
        act(tenant)
        body = {"sampled_at": datetime.now(UTC).isoformat(), "ec_ds_m": "1.4"}
        key = str(uuid.uuid4())
        first = await _post(client, source_a, body, key)
        again = await _post(client, source_b, body, key)
        assert first.status_code == 201
        assert again.status_code == 409, again.text
        on_b = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id = $1",
            uuid.UUID(source_b),
        )
        assert on_b == 0

    _run(case)


def test_a_decision_grade_sample_needs_decision_approve(monkeypatch):
    """No current role holds IRRIGATION_MANAGE without DECISION_APPROVE, so the check is
    defensive today; this proves it holds if a role ever separates the two."""
    import core.authorization as authorization

    real = authorization.has_permission
    monkeypatch.setattr(
        authorization,
        "has_permission",
        lambda user, perm: (
            False if perm == authorization.Permission.DECISION_APPROVE else real(user, perm)
        ),
    )

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        act(tenant)
        body = {
            "sampled_at": datetime.now(UTC).isoformat(),
            "quality": "certified",
            "ec_ds_m": "1",
            "laboratory": "Synthetic Lab",
            "report_ref": "R-1",
        }
        resp = await _post(client, source, body)
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == {
            "error": "water_quality_decision_grade_needs_decision_approve"
        }

    _run(case)


# ── DECISION-02: approval by risk (docs/adr/ADR-0045). The seeded source's limit is 3 dS/m. ──


def _certified(sampled, ec, **extra):
    return {
        "sampled_at": sampled.isoformat(),
        "quality": "certified",
        "ec_ds_m": str(ec),
        "laboratory": "Synthetic Lab",
        "report_ref": f"WQ-{uuid.uuid4().hex[:8]}",
        **extra,
    }


def _gate(binding, at=None):
    from api.canonical_well_capability import evaluate_water_salinity_gate

    return evaluate_water_salinity_gate(
        now=at,
        maximum_allowed_ec_ds_m=binding["maximum_allowed_ec_ds_m"],
        water_quality=binding["water_quality"],
        require_decision_grade=True,
        non_decision_grade_sample_present=binding["non_decision_grade_sample_present"],
        pending_hazard_present=binding["pending_hazard_present"],
        unvalidated_hazard_present=binding["unvalidated_hazard_present"],
        late_hazard_present=binding["late_hazard_present"],
        stop_review_recorders=binding["stop_review_recorders"],
    )


async def _decision_grade_count(admin, source):
    return await admin.fetchval(
        "SELECT count(*) FROM irrigation_water_quality_samples"
        " WHERE water_source_id = $1 AND quality IN ('certified', 'field_validated')",
        uuid.UUID(source),
    )


def test_in_limit_needs_one_specialist_out_of_limit_waits_and_blocks_at_once():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        first = act(tenant)
        now = datetime.now(UTC)
        routine = await _post(client, source, _certified(now - timedelta(days=3), "1.8"))
        assert routine.status_code == 201, routine.text
        assert routine.json()["decision_grade"] is True
        assert routine.json()["pending_second_approval"] is False
        [binding] = await read(tenant, field)
        assert binding["water_quality_sample_id"] == routine.json()["sample_id"]
        assert _gate(binding)["status"] == "clear"

        hazard = await _post(client, source, _certified(now - timedelta(days=1), "4.5"))
        assert hazard.status_code == 201, hazard.text
        out = hazard.json()
        assert out["decision_grade"] is False and out["quality"] == "measured"
        assert out["pending_second_approval"] is True
        assert out["risk_reasons"] == ["result_outside_approved_limits"]
        [binding] = await read(tenant, field)
        # Not decision-grade: the reader still selects the older in-limit sample ...
        assert binding["water_quality_sample_id"] == routine.json()["sample_id"]
        assert binding["pending_hazard_present"] is True
        # ... but the preventive stop does not wait for the second approval.
        verdict = _gate(binding)
        assert verdict["status"] == "blocked"
        assert verdict["blocking_reasons"] == ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]

        # The first specialist cannot give the second approval, under any role.
        approval = {"approves_sample_id": out["sample_id"]}
        for role in ("agronomist", "manager", "owner"):
            act(tenant, role=role, user_id=first)
            same = await _post(client, source, approval)
            assert same.status_code == 403, same.text
            assert same.json()["detail"] == {"error": "water_quality_second_approver_must_differ"}
        assert await _decision_grade_count(admin, source) == 1

        second = act(tenant)
        approved = await _post(client, source, approval)
        assert approved.status_code == 201, approved.text
        body = approved.json()
        assert body["decision_grade"] is True and body["already_approved"] is False
        assert (body["first_approver"], body["second_approver"]) == (first, second)
        assert body["approves_sample_id"] == out["sample_id"]
        assert body["observed"] == ["ec_ds_m"]
        [binding] = await read(tenant, field)
        assert binding["water_quality_sample_id"] == body["sample_id"]
        assert binding["water_quality"]["ec_ds_m"] == 4.5
        assert binding["pending_hazard_present"] is False
        assert _gate(binding)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]

        # Idempotent: approving again, by the same or a third specialist, writes nothing.
        for user in (second, None):
            act(tenant, user_id=user)
            again = await _post(client, source, approval)
            assert again.status_code == 201, again.text
            assert again.json()["sample_id"] == body["sample_id"]
            assert again.json()["already_approved"] is True
        assert await _decision_grade_count(admin, source) == 2

    _run(case)


def test_approval_is_refused_across_tenants_sources_and_for_a_routine_sample():
    async def case(client, admin, act, seed, read):
        tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
        source, _ = await seed(tenant)
        sibling, _ = await seed(tenant)
        foreign, _ = await seed(other)
        act(tenant)
        now = datetime.now(UTC)
        routine = (await _post(client, source, _certified(now - timedelta(hours=1), "1"))).json()
        pending = (await _post(client, source, _certified(now, "6"))).json()
        assert routine["decision_grade"] is True and pending["pending_second_approval"] is True
        approval = {"approves_sample_id": pending["sample_id"]}
        act(other)
        # The other tenant sees neither the source nor, through its own source, the sample.
        assert (await _post(client, source, approval)).status_code == 404
        resp = await _post(client, foreign, approval)
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == {"error": "water_quality_sample_not_found"}
        act(tenant)
        resp = await _post(client, sibling, approval)
        assert resp.json()["detail"] == {"error": "water_quality_sample_not_found"}
        resp = await _post(client, source, {"approves_sample_id": routine["sample_id"]})
        assert resp.status_code == 409, resp.text
        resp = await _post(client, source, {**approval, "ec_ds_m": "1"})
        assert resp.status_code == 422, resp.text
        assert await _decision_grade_count(admin, source) == 1  # the routine one only

    _run(case)


def test_a_second_approval_waits_for_the_first_under_the_source_lock():
    """Deterministic race: approval A has written but not committed; approval B must wait on
    the per-source lock and then return A's row, never insert a second decision-grade row."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        act(tenant)
        pending = (await _post(client, source, _certified(datetime.now(UTC), "7"))).json()
        req = WaterQualitySampleRequest(approves_sample_id=pending["sample_id"])
        a, b = await asyncpg.connect(APP_URL), await asyncpg.connect(APP_URL)
        try:
            ta, tb = a.transaction(), b.transaction()
            await ta.start()
            await tb.start()
            for conn in (a, b):
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)

            async def approve(conn, user):
                return await record_water_quality(
                    conn,
                    req,
                    tenant_id=tenant,
                    source_id=source,
                    actor_id=user,
                    now=datetime.now(UTC),
                )

            first = await approve(a, str(uuid.uuid4()))
            racing = asyncio.create_task(approve(b, str(uuid.uuid4())))
            await asyncio.sleep(0.5)
            assert not racing.done(), "the second approval did not wait for the source lock"
            await ta.commit()
            second = await asyncio.wait_for(racing, 10)
            await tb.commit()
        finally:
            await a.close()
            await b.close()
        assert first["already_approved"] is False and second["already_approved"] is True
        assert second["sample_id"] == first["sample_id"]
        assert await _decision_grade_count(admin, source) == 1

    _run(case)


def test_lifting_a_salinity_block_needs_a_second_specialist():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        now = datetime.now(UTC)
        hazard = (await _post(client, source, _certified(now - timedelta(days=2), "5"))).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": hazard["sample_id"]})
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]

        act(tenant)
        lift = await _post(client, source, _certified(now - timedelta(days=1), "1.1"))
        assert lift.json()["risk_reasons"] == ["lifts_salinity_block"], lift.text
        assert lift.json()["decision_grade"] is False
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"  # one specialist does not lift it

        act(tenant)
        await _post(client, source, {"approves_sample_id": lift.json()["sample_id"]})
        [binding] = await read(tenant, field)
        assert binding["water_quality"]["ec_ds_m"] == 1.1
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_a_correction_replaces_the_approved_result_only_after_two_approvals():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        sampled = datetime.now(UTC) - timedelta(days=1)
        original = (await _post(client, source, _certified(sampled, "2.5"))).json()
        target = {"corrects_sample_id": original["sample_id"]}

        moved = await _post(client, source, _certified(sampled - timedelta(hours=1), "2", **target))
        assert moved.status_code == 422, moved.text

        worse = await _post(client, source, _certified(sampled, "5", **target))
        assert worse.json()["risk_reasons"] == [
            "corrects_approved_result",
            "result_outside_approved_limits",
        ]
        [binding] = await read(tenant, field)
        # A correction that raises the risk above the limit blocks at once.
        assert binding["water_quality_sample_id"] == original["sample_id"]
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]

        lower = await _post(client, source, _certified(sampled, "1.2", **target))
        # The pending worse correction blocks the source, so this one also lifts a block.
        assert lower.json()["risk_reasons"] == ["corrects_approved_result", "lifts_salinity_block"]
        act(tenant)
        resp = await _post(client, source, {"approves_sample_id": lower.json()["sample_id"]})
        assert resp.status_code == 201, resp.text
        [binding] = await read(tenant, field)
        assert binding["water_quality_sample_id"] == resp.json()["sample_id"]
        assert binding["water_quality"]["ec_ds_m"] == 1.2
        # The worse correction still awaits its second approval and is not older: still blocked.
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]

        again = await _post(client, source, _certified(sampled, "1.0", **target))
        assert again.status_code == 409, again.text
        assert again.json()["detail"] == {"error": "water_quality_sample_already_corrected"}

    _run(case)


def test_an_unvalidated_reading_above_the_limit_stops_use_until_a_specialist_validates():
    """Owner decision (DECISION-02 follow-up): a bare measured reading above the limit blocks;
    one specialist's newer in-limit certified result clears it (no ban to lift)."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        now = datetime.now(UTC)
        base = (await _post(client, source, _certified(now - timedelta(days=3), "1.5"))).json()
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"

        act(tenant, role="manager")
        reading = await _post(
            client, source, {"sampled_at": (now - timedelta(days=2)).isoformat(), "ec_ds_m": "4.2"}
        )
        assert reading.status_code == 201 and reading.json()["decision_grade"] is False
        [binding] = await read(tenant, field)
        assert binding["water_quality_sample_id"] == base["sample_id"]
        assert binding["unvalidated_hazard_present"] is True
        assert binding["pending_hazard_present"] is False
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_UNVALIDATED_HAZARD"]

        # An in-limit reading does not block; an older decision-grade one does not clear it.
        act(tenant)
        older = await _post(client, source, _certified(now - timedelta(days=2, hours=1), "1.4"))
        assert older.json()["decision_grade"] is True, older.text
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"

        # One specialist's newer in-limit result validates the source: not a lift of a ban.
        act(tenant)
        newer = await _post(client, source, _certified(now - timedelta(days=1), "1.6"))
        assert newer.json()["decision_grade"] is True and newer.json()["risk_reasons"] == []
        [binding] = await read(tenant, field)
        assert binding["unvalidated_hazard_present"] is False
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_an_ec_less_certified_sample_neither_lifts_a_block_nor_validates_a_reading():
    """Review of #2003 (finding 1): one specialist must not lift a validated salinity block in
    two posts by first certifying a sample without EC."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        first = act(tenant)
        hazard = (await _post(client, source, _certified(now - timedelta(days=3), "5"))).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": hazard["sample_id"]})
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]

        act(tenant, user_id=first)
        ph_only = {**_certified(now - timedelta(days=2), "0"), "ph": "7.2"}
        del ph_only["ec_ds_m"]
        resp = await _post(client, source, ph_only)
        assert resp.status_code == 201, resp.text
        assert resp.json()["decision_grade"] is True  # decision-grade for its pH
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"

        lift = await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        assert lift.status_code == 201, lift.text
        assert lift.json()["decision_grade"] is False
        assert lift.json()["risk_reasons"] == ["lifts_salinity_block"]
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"
        approval = {"approves_sample_id": lift.json()["sample_id"]}
        assert (await _post(client, source, approval)).status_code == 403  # same user
        act(tenant)
        assert (await _post(client, source, approval)).status_code == 201
        [binding] = await read(tenant, field)
        assert binding["water_quality"]["ec_ds_m"] == 1.2
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_an_ec_less_certified_sample_does_not_validate_an_unvalidated_reading():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        now = datetime.now(UTC)
        await _post(client, source, _certified(now - timedelta(days=3), "1.5"))
        reading = {"sampled_at": (now - timedelta(days=2)).isoformat(), "ec_ds_m": "4.4"}
        assert (await _post(client, source, reading)).status_code == 201
        ph_only = {**_certified(now - timedelta(days=1), "0"), "ph": "7.0"}
        del ph_only["ec_ds_m"]
        assert (await _post(client, source, ph_only)).json()["decision_grade"] is True
        [binding] = await read(tenant, field)
        assert binding["unvalidated_hazard_present"] is True
        assert "WATER_QUALITY_UNVALIDATED_HAZARD" in _gate(binding)["blocking_reasons"]

        # WQ-02, the specialist's temporary warning too: a pending certified result above the
        # limit is not cleared by a later certified sample without EC.
        other_source, other_field = await seed(tenant)
        await _post(client, other_source, _certified(now - timedelta(days=3), "1.5"))
        pending = await _post(client, other_source, _certified(now - timedelta(days=2), "4.8"))
        assert pending.json()["pending_second_approval"] is True
        assert (await _post(client, other_source, ph_only)).json()["decision_grade"] is True
        [binding] = await read(tenant, other_field)
        assert binding["pending_hazard_present"] is True
        assert "WATER_QUALITY_HAZARD_PENDING_APPROVAL" in _gate(binding)["blocking_reasons"]

    _run(case)


def test_a_result_recorded_late_with_an_older_time_does_not_drop_the_block():
    """WQ-05: a validated EC 5 block sampled at T2; an in-limit EC 1.0 recorded afterwards but
    sampled at T1 < T2 cannot lift it, with one specialist or with two."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        t1, t2 = now - timedelta(days=3), now - timedelta(days=1)
        act(tenant)
        hazard = (await _post(client, source, _certified(t2, "5"))).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": hazard["sample_id"]})
        act(tenant)
        late = await _post(client, source, _certified(t1, "1.0"))
        assert late.json()["decision_grade"] is False, late.text
        assert late.json()["risk_reasons"] == ["lifts_salinity_block"]
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]
        act(tenant)
        await _post(client, source, {"approves_sample_id": late.json()["sample_id"]})
        [binding] = await read(tenant, field)
        assert binding["water_quality"]["ec_ds_m"] == 5.0  # the newest evidence still rules
        assert _gate(binding)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]
        # The block is still the writer's state: one more in-limit result sampled before T2
        # still needs two specialists, whatever order the rows were inserted in.
        act(tenant)
        again = await _post(client, source, _certified(t2 - timedelta(hours=1), "1.1"))
        assert again.json()["risk_reasons"] == ["lifts_salinity_block"], again.text
        # A late unvalidated reading older than the validated block changes nothing either.
        await _post(client, source, {"sampled_at": t1.isoformat(), "ec_ds_m": "0.5"})
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"

    _run(case)


def test_the_block_reaches_the_daily_mpc_route_and_the_runtime_orchestrator():
    """WQ-07: the blocks recorded through the writer stop the served irrigation paths: the
    daily MPC recommendation route and the runtime orchestrator's salinity proof, both reading
    resolve_active_bindings under RLS."""

    async def case(client, admin, act, seed, read):
        from api import irrigation_runtime_orchestrator as runtime

        tenant = str(uuid.uuid4())
        now = datetime.now(UTC)
        cases = {}
        for kind in ("pending", "unvalidated", "validated", "clear"):
            source, field = await seed(tenant)
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field,
                tenant,
            )
            act(tenant)
            await _post(client, source, _certified(now - timedelta(days=3), "1.5"))
            if kind == "pending":
                await _post(client, source, _certified(now - timedelta(days=1), "4.6"))
            elif kind == "unvalidated":
                await _post(
                    client,
                    source,
                    {"sampled_at": (now - timedelta(days=1)).isoformat(), "ec_ds_m": "4.6"},
                )
            elif kind == "validated":
                pending = (
                    await _post(client, source, _certified(now - timedelta(days=1), "4.6"))
                ).json()
                act(tenant)
                await _post(client, source, {"approves_sample_id": pending["sample_id"]})
            cases[kind] = field
        expected = {
            "pending": "WATER_QUALITY_HAZARD_PENDING_APPROVAL",
            "unvalidated": "WATER_QUALITY_UNVALIDATED_HAZARD",
            "validated": "WATER_SALINITY_LIMIT_EXCEEDED",
        }
        for kind, field in cases.items():
            resp = await client.post(
                f"/api/v1/fields/{field}/irrigation/mpc/recommendation", json={}
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            from api.platform_runtime import get_pool

            async with get_pool().acquire() as conn, conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                proof = await runtime._current_salinity_proof(conn, field_id=field, now=now)
            if kind == "clear":
                assert body.get("reason") != "water_salinity_gate_blocked", body
                assert runtime._salinity_blocker(proof) is None
                continue
            assert body["status"] == "blocked" and body["reason"] == "water_salinity_gate_blocked"
            [verdict] = body["source_verdicts"]
            assert expected[kind] in verdict["blocking_reasons"], (kind, verdict)
            assert "decision" not in body
            assert runtime._salinity_blocker(proof) is not None
            [proof_verdict] = proof["source_verdicts"]
            assert expected[kind] in proof_verdict["blocking_reasons"], (kind, proof_verdict)

    _run(case)


def test_a_specialist_result_taken_with_the_reading_validates_it():
    """Owner: the reading blocks "until a specialist validates it"; a decision-grade result with
    EC taken at the same time as the reading (or later) validates it, an earlier one does not."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        act(tenant)
        taken = datetime.now(UTC) - timedelta(days=1)
        await _post(client, source, _certified(taken - timedelta(days=2), "1.5"))
        assert (
            await _post(client, source, {"sampled_at": taken.isoformat(), "ec_ds_m": "4.4"})
        ).status_code == 201
        [binding] = await read(tenant, field)
        assert binding["unvalidated_hazard_present"] is True
        same_time = await _post(client, source, _certified(taken, "1.6"))
        assert same_time.json()["decision_grade"] is True, same_time.text
        [binding] = await read(tenant, field)
        assert binding["unvalidated_hazard_present"] is False
        assert _gate(binding)["status"] == "clear"

    _run(case)


def test_a_second_approval_needs_decision_approve(monkeypatch):
    import core.authorization as authorization

    real = authorization.has_permission
    denied = {"on": False}
    monkeypatch.setattr(
        authorization,
        "has_permission",
        lambda user, perm: (
            False
            if denied["on"] and perm == authorization.Permission.DECISION_APPROVE
            else real(user, perm)
        ),
    )

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        act(tenant)
        pending = (await _post(client, source, _certified(datetime.now(UTC), "6"))).json()
        act(tenant)
        denied["on"] = True
        resp = await _post(client, source, {"approves_sample_id": pending["sample_id"]})
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == {
            "error": "water_quality_decision_grade_needs_decision_approve"
        }
        assert await _decision_grade_count(admin, source) == 0

    _run(case)


# ── Re-review of #2003 at 0a4f4ff3: F1 (future-dated hazards), M4 (ties), note (a) ──────────


# ── Re-review of #2003 at 0a4f4ff3: F1 (future-dated hazards), M4 (ties), note (a) ──────────


@pytest.mark.parametrize("approve_first", [False, True])
def test_a_hazard_dated_within_the_clock_skew_is_not_lifted_by_one_specialist(approve_first):
    """F1: X certifies EC 6 at now+2min; Z certifies EC 1 at now+4min. Z must wait for a second
    specialist, and at now+5min the gate still blocks, whether or not X was already approved."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=2), "1.5"))
        x = await _post(client, source, _certified(now + timedelta(minutes=2), "6"))
        assert x.status_code == 201 and x.json()["pending_second_approval"] is True, x.text
        if approve_first:
            act(tenant)
            approved = await _post(client, source, {"approves_sample_id": x.json()["sample_id"]})
            assert approved.status_code == 201, approved.text
        act(tenant)
        z = await _post(client, source, _certified(now + timedelta(minutes=4), "1"))
        assert z.status_code == 201, z.text
        assert z.json()["decision_grade"] is False
        assert z.json()["risk_reasons"] == ["lifts_salinity_block"]
        later = now + timedelta(minutes=5)
        [binding] = await read(tenant, field, at=later)
        assert _gate(binding, at=later)["status"] == "blocked", binding

    _run(case)


def test_the_highest_ec_wins_at_equal_times_in_the_writer_and_the_reader():
    """M4: a validated block at T and a two-person in-limit result also at T: the block stays in
    the reader, and one specialist's later in-limit result is still a lift."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        t = datetime.now(UTC) - timedelta(days=2)
        act(tenant)
        block = (await _post(client, source, _certified(t, "5"))).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": block["sample_id"]})
        act(tenant)
        same = (await _post(client, source, _certified(t, "1"))).json()
        assert same["risk_reasons"] == ["lifts_salinity_block"]
        act(tenant)
        await _post(client, source, {"approves_sample_id": same["sample_id"]})
        [binding] = await read(tenant, field)
        assert binding["water_quality"]["ec_ds_m"] == 5.0
        assert _gate(binding)["status"] == "blocked"
        act(tenant)
        later = await _post(client, source, _certified(t + timedelta(days=1), "1.2"))
        assert later.json()["risk_reasons"] == ["lifts_salinity_block"], later.text
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"

    _run(case)


def test_an_approved_late_result_above_the_limit_blocks_until_reconciled():
    """Note (a): a lab result above the limit sampled before a newer one-person in-limit result,
    but approved after it, blocks until a decision-grade EC result recorded after it (two
    specialists, since it is a lift) reconciles it."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=5), "1.5"))
        newer = (await _post(client, source, _certified(now - timedelta(days=1), "1.2"))).json()
        assert newer["decision_grade"] is True and newer["risk_reasons"] == []
        # The lab result arrives afterwards, sampled before the newer result: it waits for its
        # second approval and blocks at once, since no evidence was written after it
        # (re-review of #2003, N1: evidence written before a hazard never clears it).
        act(tenant)
        old_lab = (await _post(client, source, _certified(now - timedelta(days=3), "5.5"))).json()
        assert old_lab["pending_second_approval"] is True
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]
        act(tenant)
        await _post(client, source, {"approves_sample_id": old_lab["sample_id"]})
        [binding] = await read(tenant, field)
        assert binding["water_quality"]["ec_ds_m"] == 1.2  # still the newest evidence
        assert binding["late_hazard_present"] is True
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_LATE_RESULT_UNRECONCILED"]
        first = act(tenant)
        # Reconciled by a result sampled between the two, so it never becomes the newest
        # evidence: only its recording after the late result clears the block.
        fresh = await _post(client, source, _certified(now - timedelta(days=2), "1.1"))
        assert fresh.json()["risk_reasons"] == ["lifts_salinity_block"], fresh.text
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"
        act(tenant, user_id=first)
        same = await _post(client, source, {"approves_sample_id": fresh.json()["sample_id"]})
        assert same.status_code == 403
        act(tenant)
        await _post(client, source, {"approves_sample_id": fresh.json()["sample_id"]})
        [binding] = await read(tenant, field)
        assert binding["late_hazard_present"] is False
        assert binding["water_quality"]["ec_ds_m"] == 1.2
        assert _gate(binding)["status"] == "clear"

    _run(case)


# ── Third re-review of #2003 at 3f398727: N1, N2, M6, M7 (attacks A1, A1b, A2, A5) ───────────


def _instants(now, *minutes):
    return [now + timedelta(minutes=m) for m in minutes]


def test_a1_a_future_dated_sample_cannot_let_one_specialist_lift_a_pending_hazard():
    """A1: A certifies in-limit F at now+5min while the source is clear; B certifies EC 6 at now
    (pending). A alone then certifies in-limit X at now+1min: X is a lift, and the reader stays
    blocked at now, now+2, now+6 and now+60 until a second specialist approves."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        a = act(tenant)
        await _post(client, source, _certified(now - timedelta(days=2), "1.5"))
        f = (await _post(client, source, _certified(now + timedelta(minutes=5), "1.0"))).json()
        assert f["decision_grade"] is True and f["risk_reasons"] == []
        act(tenant)
        b = (await _post(client, source, _certified(now, "6"))).json()
        assert b["pending_second_approval"] is True
        act(tenant, user_id=a)
        x = (await _post(client, source, _certified(now + timedelta(minutes=1), "1.1"))).json()
        assert x["decision_grade"] is False
        assert x["risk_reasons"] == ["lifts_salinity_block"]
        for at in _instants(now, 0, 2, 6, 60):
            [binding] = await read(tenant, field, at=at)
            verdict = _gate(binding, at=at)
            assert "WATER_QUALITY_HAZARD_PENDING_APPROVAL" in verdict["blocking_reasons"], (
                at,
                verdict,
            )

    _run(case)


def test_a1b_a_future_dated_sample_cannot_hide_a_hazard_written_after_it():
    """A1b: F (in-limit, now+5min) is written first; a hazard dated now+1min is written after
    it. The preventive stop does not lapse when F's time arrives, and after the second approval
    the approved result blocks until two specialists reconcile it."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=2), "1.5"))
        await _post(client, source, _certified(now + timedelta(minutes=5), "1.0"))
        act(tenant)
        b = (await _post(client, source, _certified(now + timedelta(minutes=1), "6"))).json()
        assert b["pending_second_approval"] is True
        for at in _instants(now, 2, 6, 60):
            [binding] = await read(tenant, field, at=at)
            assert _gate(binding, at=at)["blocking_reasons"] == [
                "WATER_QUALITY_HAZARD_PENDING_APPROVAL"
            ], at
        act(tenant)
        await _post(client, source, {"approves_sample_id": b["sample_id"]})
        for at in _instants(now, 2, 6, 60):
            [binding] = await read(tenant, field, at=at)
            assert _gate(binding, at=at)["status"] == "blocked", at

    _run(case)


def test_the_writer_is_never_looser_than_the_reader_at_any_instant_up_to_the_horizon():
    """N1 rule (b): the writer checks the block at now, at the horizon, and at every sample
    dated between. Here the source is blocked only between now+2min (a pending hazard) and
    now+4min (two specialists' in-limit result), clear at now and at the horizon; one
    specialist's in-limit result is still a lift, as is one when the block starts at now, also
    when that result is dated after the block ends (blocked at now is enough)."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        now = datetime.now(UTC)
        for start, end, x_at in ((2, 4, 1), (0, 3, 1), (0, 3, 4)):
            source, field = await seed(tenant)
            act(tenant)
            await _post(client, source, _certified(now - timedelta(days=2), "1.5"))
            act(tenant)
            await _post(client, source, _certified(now + timedelta(minutes=start), "6"))
            act(tenant)
            r = (
                await _post(client, source, _certified(now + timedelta(minutes=end), "1.0"))
            ).json()
            assert r["risk_reasons"] == ["lifts_salinity_block"]
            act(tenant)
            await _post(client, source, {"approves_sample_id": r["sample_id"]})
            middle = now + timedelta(minutes=(start + end) / 2)
            [binding] = await read(tenant, field, at=middle)
            assert _gate(binding, at=middle)["status"] == "blocked"
            act(tenant)
            x = await _post(client, source, _certified(now + timedelta(minutes=x_at), "1.1"))
            assert x.json()["risk_reasons"] == ["lifts_salinity_block"], (start, x.text)

    _run(case)


def test_a2_control_without_a_future_sample_the_in_limit_result_is_a_lift():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        now = datetime.now(UTC)
        a = act(tenant)
        await _post(client, source, _certified(now - timedelta(days=2), "1.5"))
        act(tenant)
        await _post(client, source, _certified(now, "6"))
        act(tenant, user_id=a)
        x = (await _post(client, source, _certified(now + timedelta(minutes=1), "1.1"))).json()
        assert x["risk_reasons"] == ["lifts_salinity_block"]

    _run(case)


def test_a5_a_result_written_before_an_approval_never_reconciles_it():
    """A5 (N2): the approval of an above-limit result starts its transaction first (so its
    created_at, the transaction start, is earlier); the approval of an in-limit result is
    written and committed in between; then the first approval writes and commits. Its two
    approvers never saw the above-limit result, so it must not reconcile it: write order comes
    from the stamp taken under the source lock, not from created_at, and the gate blocks."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        act(tenant)
        lab = (await _post(client, source, _certified(now - timedelta(days=3), "5.5"))).json()
        act(tenant)
        lift = (await _post(client, source, _certified(now - timedelta(days=2), "1.1"))).json()
        assert lift["risk_reasons"] == ["lifts_salinity_block"]
        c1, c2 = await asyncpg.connect(APP_URL), await asyncpg.connect(APP_URL)
        try:
            t1 = c1.transaction()
            await t1.start()
            await c1.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            await asyncio.sleep(0.05)
            t2 = c2.transaction()
            await t2.start()
            await c2.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)

            async def approve(conn, sample_id):
                return await record_water_quality(
                    conn,
                    WaterQualitySampleRequest(approves_sample_id=sample_id),
                    tenant_id=tenant,
                    source_id=source,
                    actor_id=str(uuid.uuid4()),
                    now=datetime.now(UTC),
                )

            in_limit = await approve(c2, lift["sample_id"])
            await t2.commit()
            above = await approve(c1, lab["sample_id"])
            await t1.commit()
        finally:
            await c1.close()
            await c2.close()
        assert in_limit["decision_grade"] is True and above["decision_grade"] is True
        assert above["created_at"] < in_limit["created_at"]  # the transaction-start trap
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_LATE_RESULT_UNRECONCILED"]

    _run(case)


def test_m6_an_ec_less_result_never_reconciles_an_approved_late_result():
    """M6: only evidence carrying EC reconciles. An EC-less decision-grade row written after
    the approved late result (here inserted directly, as the route would classify it routine)
    leaves the block in place in the reader."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        act(tenant)
        lab = (await _post(client, source, _certified(now - timedelta(days=3), "5.5"))).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": lab["sample_id"]})
        act(tenant)
        ph_only = {**_certified(now - timedelta(days=2), "0"), "ph": "7.1"}
        del ph_only["ec_ds_m"]
        resp = await _post(client, source, ph_only)
        assert resp.status_code == 201 and resp.json()["decision_grade"] is True
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_LATE_RESULT_UNRECONCILED"]
        act(tenant)
        lift = await _post(client, source, _certified(now - timedelta(hours=1), "1.0"))
        assert lift.json()["risk_reasons"] == ["lifts_salinity_block"], lift.text

    _run(case)


def test_m7_a_corrected_late_result_no_longer_blocks():
    """M7: a two-person correction of the approved late result removes its block; until the
    correction is approved, the block stands."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        act(tenant)
        lab = (await _post(client, source, _certified(now - timedelta(days=3), "5.5"))).json()
        act(tenant)
        approved = (await _post(client, source, {"approves_sample_id": lab["sample_id"]})).json()
        act(tenant)
        corr = await _post(
            client,
            source,
            {
                **_certified(now - timedelta(days=3), "0"),
                "ph": "7",
                "corrects_sample_id": approved["sample_id"],
            }
            | {"ec_ds_m": None},
        )
        assert corr.status_code == 201, corr.text
        assert corr.json()["pending_second_approval"] is True
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_LATE_RESULT_UNRECONCILED"]
        act(tenant)
        done = await _post(client, source, {"approves_sample_id": corr.json()["sample_id"]})
        assert done.status_code == 201, done.text
        [binding] = await read(tenant, field)
        assert binding["late_hazard_present"] is False, (binding, done.json())
        assert _gate(binding)["status"] == "clear"

    _run(case)


# ── Fourth review of #2003 at c39bee6e: N-a (stale `now`), N-b (cost of the instants) ─────────


def test_s1_a_stale_caller_clock_cannot_hide_a_hazard_from_the_writer():
    """N-a (attack S1): L in-limit at b+5min, a hazard at b+4m59s approved by two specialists
    (the reader blocks LATE_RESULT_UNRECONCILED). One specialist's in-limit R is then classified
    with a caller clock 2 s stale: the writer reads the database clock under the lock and
    counts every row dated after its start, so R is a lift and the reader stays blocked."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        b = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(b - timedelta(days=2), "1.5"))
        act(tenant)
        ahead = await _post(client, source, _certified(b + timedelta(minutes=5), "1.0"))
        assert ahead.json()["risk_reasons"] == [], ahead.text
        act(tenant)
        p = (
            await _post(client, source, _certified(b + timedelta(minutes=4, seconds=59), "6"))
        ).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": p["sample_id"]})
        at = b + timedelta(minutes=6)
        [binding] = await read(tenant, field, at=at)
        assert _gate(binding, at=at)["blocking_reasons"] == [
            "WATER_QUALITY_LATE_RESULT_UNRECONCILED"
        ]
        conn = await asyncpg.connect(APP_URL)
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                r = await record_water_quality(
                    conn,
                    WaterQualitySampleRequest(**_certified(b - timedelta(minutes=1), "1.1")),
                    tenant_id=tenant,
                    source_id=source,
                    actor_id=str(uuid.uuid4()),
                    now=b - timedelta(seconds=2),
                )
        finally:
            await conn.close()
        assert r["decision_grade"] is False and r["risk_reasons"] == ["lifts_salinity_block"]
        [binding] = await read(tenant, field, at=at)
        assert _gate(binding, at=at)["status"] == "blocked"

    _run(case)


def test_a_flood_of_readings_in_the_window_does_not_slow_the_writer():
    """N-b: 4000 unvalidated readings dated inside the skew window (anyone with
    IRRIGATION_MANAGE can write them) add no instants to the writer's classification, so one
    certified write stays well under half a second, and the reader stays under it too."""
    import json
    import time

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        n = datetime.now(UTC)
        rows = [
            (
                uuid.UUID(tenant),
                uuid.UUID(source),
                n + timedelta(microseconds=62_500 * i + 1),
                "measured",
                json.dumps({"writer": "flood", "recorded_by": "m"}),
                1.0 + (i % 5),
            )
            for i in range(4000)
        ]
        await admin.executemany(
            "INSERT INTO irrigation_water_quality_samples"
            " (tenant_id, water_source_id, sampled_at, quality, evidence, ec_ds_m)"
            " VALUES ($1, $2, $3, $4, $5::jsonb, $6)",
            rows,
        )
        act(tenant)
        started = time.perf_counter()
        resp = await _post(client, source, _certified(n - timedelta(hours=1), "1"))
        elapsed = time.perf_counter() - started
        assert resp.status_code == 201, resp.text
        assert elapsed < 0.5, elapsed
        # The reader, with its abuse monitor, also reads the flood in one pass: a specialist's
        # later in-limit result clears every reading and flags the recorder.
        act(tenant)
        later = await _post(client, source, _certified(n + timedelta(minutes=4, seconds=30), "1"))
        assert later.json()["decision_grade"] is True, later.text
        at = n + timedelta(minutes=5)
        started = time.perf_counter()
        [binding] = await read(tenant, field, at=at)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.5, elapsed
        assert binding["stop_review_recorders"] == ["m"]
        assert _gate(binding, at=at)["status"] == "clear"

    _run(case)


# ── Owner decisions of 2026-12-23: rejection of late results by two; stop-abuse review ──────


async def _make_late(client, act, tenant, source, now):
    """A late approved above-limit result behind a newer in-limit one: the reader blocks
    LATE_RESULT_UNRECONCILED."""
    act(tenant)
    await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
    act(tenant)
    lab = (await _post(client, source, _certified(now - timedelta(days=3), "5.5"))).json()
    act(tenant)
    approved = (await _post(client, source, {"approves_sample_id": lab["sample_id"]})).json()
    return lab, approved


def test_two_specialists_reject_a_late_result_and_nothing_else_is_lifted():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        _, late = await _make_late(client, act, tenant, source, now)
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_LATE_RESULT_UNRECONCILED"]
        before = await admin.fetchrow(
            "SELECT to_jsonb(q) AS row FROM irrigation_water_quality_samples q WHERE id = $1",
            uuid.UUID(late["sample_id"]),
        )
        reject = {"rejects_sample_id": late["sample_id"], "reason": "vial mislabelled at lab"}
        first = act(tenant)
        resp = await _post(client, source, reject)
        assert resp.status_code == 201, resp.text
        assert resp.json()["rejection_confirmed"] is False
        assert resp.json()["decision_grade"] is False
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "blocked"  # one rejection lifts nothing
        for role in ("agronomist", "manager", "owner"):
            act(tenant, role=role, user_id=first)
            again = await _post(client, source, reject)
            assert again.status_code == 403, again.text
            assert again.json()["detail"] == {"error": "water_quality_second_rejecter_must_differ"}
        second = act(tenant)
        resp = await _post(client, source, {**reject, "reason": "confirmed with the lab"})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["rejection_confirmed"] is True and body["already_rejected"] is False
        assert (body["first_rejecter"], body["second_rejecter"]) == (first, second)
        [binding] = await read(tenant, field)
        assert binding["late_hazard_present"] is False
        assert _gate(binding)["status"] == "clear"
        after = await admin.fetchrow(
            "SELECT to_jsonb(q) AS row FROM irrigation_water_quality_samples q WHERE id = $1",
            uuid.UUID(late["sample_id"]),
        )
        assert after["row"] == before["row"]  # the original record is untouched
        for user in (second, None):
            act(tenant, user_id=user)
            idem = await _post(client, source, reject)
            assert idem.status_code == 201 and idem.json()["already_rejected"] is True
            assert idem.json()["sample_id"] == body["sample_id"]
        count = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples"
            " WHERE evidence->>'rejects_sample_id' = $1",
            late["sample_id"],
        )
        assert count == 2

    _run(case)


def test_a_rejection_lifts_only_its_own_result():
    """Another hazard on the same source (an unvalidated reading above the limit, then a
    pending certified result) still blocks after the late result is rejected."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        _, late = await _make_late(client, act, tenant, source, now)
        act(tenant, role="manager")
        await _post(client, source, {"sampled_at": now.isoformat(), "ec_ds_m": "4.4"})
        reject = {"rejects_sample_id": late["sample_id"], "reason": "wrong source label"}
        act(tenant)
        await _post(client, source, reject)
        act(tenant)
        assert (await _post(client, source, reject)).json()["rejection_confirmed"] is True
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_UNVALIDATED_HAZARD"]

    _run(case)


def test_a_rejection_is_refused_outside_its_scope():
    import core.authorization as authorization

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        other, _ = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        block = (await _post(client, source, _certified(now - timedelta(days=1), "5"))).json()
        act(tenant)
        validated = (await _post(client, source, {"approves_sample_id": block["sample_id"]})).json()
        reason = "should not be rejectable"
        # A validated block that is the latest evidence is not late.
        resp = await _post(
            client, source, {"rejects_sample_id": validated["sample_id"], "reason": reason}
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {"error": "water_quality_rejection_target_not_late"}
        resp = await _post(
            client, other, {"rejects_sample_id": validated["sample_id"], "reason": reason}
        )
        assert resp.status_code == 404
        resp = await _post(client, source, {"rejects_sample_id": validated["sample_id"]})
        assert resp.status_code == 422
        act(tenant, role="worker")
        resp = await _post(
            client, source, {"rejects_sample_id": validated["sample_id"], "reason": reason}
        )
        assert resp.status_code == 403
        real = authorization.has_permission
        authorization.has_permission = lambda user, perm: (
            False if perm == authorization.Permission.DECISION_APPROVE else real(user, perm)
        )
        try:
            act(tenant)
            resp = await _post(
                client, source, {"rejects_sample_id": validated["sample_id"], "reason": reason}
            )
            assert resp.status_code == 403
            assert resp.json()["detail"] == {
                "error": "water_quality_decision_grade_needs_decision_approve"
            }
        finally:
            authorization.has_permission = real
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_SALINITY_LIMIT_EXCEEDED"]

    _run(case)


def test_a_rejected_pending_late_result_stops_blocking_and_cannot_be_approved():
    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(days=1), "1.2"))
        act(tenant)
        lab = (await _post(client, source, _certified(now - timedelta(days=3), "5.5"))).json()
        [binding] = await read(tenant, field)
        assert _gate(binding)["blocking_reasons"] == ["WATER_QUALITY_HAZARD_PENDING_APPROVAL"]
        reject = {"rejects_sample_id": lab["sample_id"], "reason": "sample from another well"}
        act(tenant)
        await _post(client, source, reject)
        act(tenant)
        assert (await _post(client, source, reject)).json()["rejection_confirmed"] is True
        [binding] = await read(tenant, field)
        assert _gate(binding)["status"] == "clear"
        act(tenant)
        resp = await _post(client, source, {"approves_sample_id": lab["sample_id"]})
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {"error": "water_quality_sample_rejected"}

    _run(case)


def test_two_concurrent_confirmations_write_one_rejection():
    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, _ = await seed(tenant)
        now = datetime.now(UTC)
        _, late = await _make_late(client, act, tenant, source, now)
        act(tenant)
        reject = {"rejects_sample_id": late["sample_id"], "reason": "duplicate lab entry"}
        await _post(client, source, reject)
        a, b = await asyncpg.connect(APP_URL), await asyncpg.connect(APP_URL)
        try:
            ta, tb = a.transaction(), b.transaction()
            await ta.start()
            await tb.start()
            for conn in (a, b):
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)

            async def confirm(conn):
                return await record_water_quality(
                    conn,
                    WaterQualitySampleRequest(**reject),
                    tenant_id=tenant,
                    source_id=source,
                    actor_id=str(uuid.uuid4()),
                    now=datetime.now(UTC),
                )

            first = await confirm(a)
            racing = asyncio.create_task(confirm(b))
            await asyncio.sleep(0.5)
            assert not racing.done(), "the second confirmation did not wait for the lock"
            await ta.commit()
            second = await asyncio.wait_for(racing, 10)
            await tb.commit()
        finally:
            await a.close()
            await b.close()
        assert first["already_rejected"] is False and second["already_rejected"] is True
        assert second["sample_id"] == first["sample_id"]
        confirmations = await admin.fetchval(
            "SELECT count(*) FROM irrigation_water_quality_samples"
            " WHERE evidence->>'rejects_sample_id' = $1"
            " AND (evidence->>'second_rejecter') IS NOT NULL",
            late["sample_id"],
        )
        assert confirmations == 1

    _run(case)


def test_repeated_cleared_stops_flag_the_recorder_and_every_stop_still_applies():
    """Abuse monitoring: the same recorder's unvalidated above-limit readings on one source,
    each cleared by a specialist's in-limit result, flag the recorder at the third within 24
    hours. Every reading stops the source at once, flagged or not."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        now = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(now - timedelta(hours=40), "1.5"))
        recorder = str(uuid.uuid4())
        # Two cleared stops dated more than 24 hours ago do not count toward the window.
        for hours in (32, 28):
            act(tenant, role="manager", user_id=recorder)
            old = now - timedelta(hours=hours)
            await _post(client, source, {"sampled_at": old.isoformat(), "ec_ds_m": "4.8"})
            act(tenant)
            await _post(client, source, _certified(old + timedelta(minutes=30), "1.4"))
        for i in range(4):
            taken = now - timedelta(hours=18 - 4 * i)
            act(tenant, role="manager", user_id=recorder)
            resp = await _post(client, source, {"sampled_at": taken.isoformat(), "ec_ds_m": "4.8"})
            assert resp.status_code == 201, resp.text
            [binding] = await read(tenant, field)
            verdict = _gate(binding)
            assert "WATER_QUALITY_UNVALIDATED_HAZARD" in verdict["blocking_reasons"], i
            assert verdict["stop_review_recorders"] == ([recorder] if i >= 3 else []), i
            act(tenant)
            cleared = await _post(client, source, _certified(taken + timedelta(minutes=30), "1.4"))
            assert cleared.json()["decision_grade"] is True, cleared.text
            [binding] = await read(tenant, field)
            verdict = _gate(binding)
            assert verdict["status"] == "clear"
            assert verdict["stop_review_recorders"] == ([recorder] if i >= 2 else []), i
        # The flag is readable on the served path and changes no verdict.
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            field,
            tenant,
        )
        resp = await client.post(f"/api/v1/fields/{field}/irrigation/mpc/recommendation", json={})
        assert resp.json().get("reason") != "water_salinity_gate_blocked", resp.text

    _run(case)


def test_a_caller_clock_running_ahead_cannot_skip_a_block_between():
    """N-a, the other direction: a pending hazard at db+1min cleared by two specialists at
    db+2min. One specialist's in-limit result classified with a caller clock 3 minutes ahead
    still sees the block at db+1min (the start is the earlier clock), so it is a lift."""

    async def case(client, admin, act, seed, read):
        from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

        tenant = str(uuid.uuid4())
        source, field = await seed(tenant)
        b = datetime.now(UTC)
        act(tenant)
        await _post(client, source, _certified(b - timedelta(days=2), "1.5"))
        act(tenant)
        await _post(client, source, _certified(b + timedelta(minutes=1), "6"))
        act(tenant)
        clear = (await _post(client, source, _certified(b + timedelta(minutes=2), "1.0"))).json()
        act(tenant)
        await _post(client, source, {"approves_sample_id": clear["sample_id"]})
        middle = b + timedelta(minutes=1, seconds=30)
        [binding] = await read(tenant, field, at=middle)
        assert _gate(binding, at=middle)["status"] == "blocked"
        conn = await asyncpg.connect(APP_URL)
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                x = await record_water_quality(
                    conn,
                    WaterQualitySampleRequest(**_certified(b + timedelta(minutes=4), "1.1")),
                    tenant_id=tenant,
                    source_id=source,
                    actor_id=str(uuid.uuid4()),
                    now=b + timedelta(minutes=3),
                )
        finally:
            await conn.close()
        assert x["risk_reasons"] == ["lifts_salinity_block"], x

    _run(case)


def test_a_source_id_that_is_not_a_uuid_is_404_and_writes_nothing():
    """Lab receipt 2001-v1, W12: a malformed source id never reaches the database."""

    async def case(client, admin, act, seed, read):
        tenant = str(uuid.uuid4())
        act(tenant)
        resp = await _post(
            client, "not-a-uuid", {"sampled_at": datetime.now(UTC).isoformat(), "ec_ds_m": "1"}
        )
        assert resp.status_code == 404, resp.text

    _run(case)
